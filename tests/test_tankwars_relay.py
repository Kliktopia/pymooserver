"""Tank Wars hosting relay (mooapi.tankwars_relay) with its host agent.

The hosting game is played by a plain pymooserver MooServer (a Moo server that
greets first, like MooClick's built-in one); players and the master's clients
are the hand-built MooClick stand-in from test_tankwars.
"""

import asyncio
import contextlib
import itertools
import random
import socket
import tempfile

from mooapi import MooServer, ServerConfig
from mooapi.tankwars import ServerRegistry
from mooapi.tankwars_relay import RelaySettings, TankWarsRelay, placeholder, probe_moo_server
from mooapi.tankwars_relay_agent import AgentError, HostAgent
from pymooserver import cli
from test_tankwars import (
    HOST_B, _Client, _Clock, _free_port, _master, _second_loopback_works, _server_list,
)


def _settings(**overrides):
    values = dict(control_port=0, slot_base=0, slot_count=3, open_timeout=2.0,
                  greeting_timeout=2.0, first_line_timeout=2.0)
    values.update(overrides)
    return RelaySettings(**values)


@contextlib.asynccontextmanager
async def _relay(**overrides):
    relay = TankWarsRelay(_settings(**overrides), host="127.0.0.1")
    await relay.start()
    try:
        yield relay
    finally:
        await relay.close()


@contextlib.asynccontextmanager
async def _game_server():
    """The hosting game's own Moo server (MooClick 'Host server on port')."""
    server = MooServer(config=ServerConfig(ini_enabled=False), host="127.0.0.1", port=0, enable_udp=False)
    await server.start()
    try:
        yield server, server.tcp.server.sockets[0].getsockname()[1]
    finally:
        await server.close()


@contextlib.asynccontextmanager
async def _agent(relay, local_port, source=None):
    agent = HostAgent("127.0.0.1", relay.control_port, local_port)
    task = asyncio.create_task(agent.run())
    await asyncio.wait_for(agent.ready.wait(), 5)
    if task.done():
        task.result()  # raises the refusal
    try:
        yield agent
    finally:
        await agent.close()
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError, AgentError, OSError):
            await task


async def _line_exchange(port, line, source="127.0.0.1"):
    reader, writer = await asyncio.open_connection("127.0.0.1", port, local_addr=(source, 0))
    writer.write(line)
    await writer.drain()
    reply = await asyncio.wait_for(reader.readline(), 5)
    return reply, reader, writer


async def _closed_quickly(port, timeout=3.0):
    """True when a connection to the port is closed without a single byte."""
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    try:
        data = await asyncio.wait_for(reader.read(100), timeout)
    except (ConnectionError, OSError):
        data = b""
    finally:
        writer.close()
        with contextlib.suppress(Exception):
            await writer.wait_closed()
    return data == b""


async def _wait_for(predicate, timeout=3.0):
    for _ in range(int(timeout / 0.02)):
        if predicate():
            return True
        await asyncio.sleep(0.02)
    return predicate()


# -- the whole path ------------------------------------------------------------

def test_relay_player_reaches_the_hosts_game_and_the_master_lists_the_slot():
    async def scenario():
        async with _relay() as relay, _game_server() as (game, game_port):
            registry = ServerRegistry(address_for=relay.listed_address)
            async with _master(registry=registry) as (_master_server, connect), _agent(relay, game_port) as agent:
                assert agent.slot == 1 and agent.placeholder == "198.19.0.1"
                assert relay.slot_for("127.0.0.1") == 1
                host = await connect()
                await host.say(12, HOST_B)
                await asyncio.sleep(0.1)
                lister = await connect()
                assert await _server_list(lister) == (1, [b"0;198.19.0.1;Other; ;2;8;3;Oasis;Oasis.arr;5"])

                # A player joins through the slot's public port and is a player on the host's server.
                player = await _Client.connect(relay.slot_port(1))
                assert player.motd == game.config.motd
                assert await _wait_for(lambda: len(game.hub.connections) == 1)
                second = await _Client.connect(relay.slot_port(1))
                assert await _wait_for(lambda: len(game.hub.connections) == 2)
                await player.close()
                await second.close()
                assert await _wait_for(lambda: len(game.hub.connections) == 0)
                assert relay.stats["players_joined"] == 2

    asyncio.run(scenario())


def test_relay_without_a_slot_lists_the_real_address():
    async def scenario():
        async with _relay() as relay:
            registry = ServerRegistry(address_for=relay.listed_address)
            async with _master(registry=registry) as (_server, connect):
                host = await connect()
                await host.say(12, HOST_B)
                await asyncio.sleep(0.1)
                assert await _server_list(await connect()) == (
                    1, [b"0;127.0.0.1;Other; ;2;8;3;Oasis;Oasis.arr;5"])

    asyncio.run(scenario())


def test_relay_slot_dies_with_its_control_connection():
    async def scenario():
        async with _relay() as relay, _game_server() as (_game, game_port):
            async with _agent(relay, game_port) as agent:
                port = relay.slot_port(agent.slot)
                assert relay.listed_address("127.0.0.1") == "198.19.0.1"
            assert await _wait_for(lambda: len(relay) == 0)
            assert relay.listed_address("127.0.0.1") == "127.0.0.1"
            assert await _closed_quickly(port)

    asyncio.run(scenario())


# -- refusals -------------------------------------------------------------------

def test_relay_drops_a_host_side_that_is_not_a_moo_server():
    async def scenario():
        async def http_like(reader, writer):
            writer.write(b"HTTP/1.0 200 OK\r\n\r\nhello")
            await writer.drain()
            await asyncio.sleep(1)
            writer.close()

        other = await asyncio.start_server(http_like, "127.0.0.1", 0)
        other_port = other.sockets[0].getsockname()[1]
        try:
            async with _relay() as relay, _agent(relay, other_port) as agent:
                assert await _closed_quickly(relay.slot_port(agent.slot))
                assert relay.stats["players_joined"] == 0
        finally:
            other.close()
            await other.wait_closed()

    asyncio.run(scenario())


def test_relay_data_connection_needs_the_slot_token():
    async def scenario():
        async with _relay() as relay, _game_server() as (_game, game_port):
            async with _agent(relay, game_port):
                reply, _r, w = await _line_exchange(relay.control_port, b"TWRELAY 1 DATA 00112233 1\n")
                assert reply == b"ERR unknown connection\n"
                w.close()

    asyncio.run(scenario())


def test_relay_refuses_bad_requests():
    async def scenario():
        async with _relay() as relay:
            for line in (b"GET / HTTP/1.0\n", b"TWRELAY 2 HOST tankwars 1205\n",
                         b"TWRELAY 1 HOST othergame 1205\n", b"TWRELAY 1 HOST tankwars 0\n",
                         b"TWRELAY 1 HOST tankwars 70000\n", b"TWRELAY 1 FLY x 1\n"):
                reply, _r, w = await _line_exchange(relay.control_port, line)
                assert reply.startswith(b"ERR "), (line, reply)
                w.close()
            assert len(relay) == 0
            # an over-long line is dropped without a reply
            reply, _r, w = await _line_exchange(relay.control_port, b"TWRELAY " + b"x" * 300 + b"\n")
            assert reply == b""
            w.close()

    asyncio.run(scenario())


def test_relay_player_without_a_host_answer_is_dropped():
    async def scenario():
        async with _relay(open_timeout=0.3) as relay:
            # A host that takes a slot but never opens data connections.
            reply, reader, writer = await _line_exchange(relay.control_port, b"TWRELAY 1 HOST tankwars 1205\n")
            assert reply.startswith(b"OK 1 ")
            assert await _closed_quickly(relay.slot_port(1))
            assert (await asyncio.wait_for(reader.readline(), 2)).startswith(b"OPEN ")
            writer.close()

    asyncio.run(scenario())


def test_relay_unused_slot_port_closes_at_once():
    async def scenario():
        async with _relay() as relay:
            assert await _closed_quickly(relay.slot_port(2), timeout=1.0)
            assert relay.stats["players_refused"] == 1

    asyncio.run(scenario())


def test_relay_players_per_slot_limit():
    async def scenario():
        async with _relay(max_players_per_slot=1) as relay, _game_server() as (game, game_port):
            async with _agent(relay, game_port) as agent:
                first = await _Client.connect(relay.slot_port(agent.slot))
                assert await _closed_quickly(relay.slot_port(agent.slot))
                assert await _wait_for(lambda: len(game.hub.connections) == 1)
                await first.close()

    asyncio.run(scenario())


def test_relay_one_slot_per_address_new_host_takes_over():
    async def scenario():
        async with _relay(slot_count=2) as relay:
            reply, reader1, writer1 = await _line_exchange(relay.control_port, b"TWRELAY 1 HOST tankwars 1205\n")
            assert reply.startswith(b"OK 1 ")
            reply, _reader2, writer2 = await _line_exchange(relay.control_port, b"TWRELAY 1 HOST tankwars 1205\n")
            assert reply.startswith(b"OK 1 "), reply  # slot 1 freed and reused
            assert await asyncio.wait_for(reader1.read(), 2) == b""  # the old control connection is closed
            assert len(relay) == 1
            writer1.close()
            writer2.close()

    asyncio.run(scenario())


def test_relay_full():
    if not _second_loopback_works():
        return  # needs a second source address (Linux and Windows have 127.0.0.2)

    async def scenario():
        async with _relay(slot_count=1) as relay:
            reply, _r1, w1 = await _line_exchange(relay.control_port, b"TWRELAY 1 HOST tankwars 1205\n")
            assert reply.startswith(b"OK 1 ")
            reply, _r2, w2 = await _line_exchange(
                relay.control_port, b"TWRELAY 1 HOST tankwars 1205\n", source="127.0.0.2")
            assert reply == b"ERR full\n"
            w1.close()
            w2.close()

    asyncio.run(scenario())


def test_relay_total_connection_cap():
    async def scenario():
        async with _relay(max_connections=1) as relay:
            reply, _r1, w1 = await _line_exchange(relay.control_port, b"TWRELAY 1 HOST tankwars 1205\n")
            assert reply.startswith(b"OK 1 ")
            assert await _closed_quickly(relay.control_port)  # the second connection is cut at once
            assert await _closed_quickly(relay.slot_port(1))  # players count too
            w1.close()
            assert await _wait_for(lambda: relay._active_total == 0)

    asyncio.run(scenario())


def test_relay_closes_a_slot_with_no_listed_game():
    async def scenario():
        async with _relay(unlisted_grace=0.3) as relay:
            relay.has_game = lambda ip: False
            reply, reader, writer = await _line_exchange(relay.control_port, b"TWRELAY 1 HOST tankwars 1205\n")
            assert reply.startswith(b"OK 1 ")
            assert len(relay) == 1
            assert await _wait_for(lambda: len(relay) == 0, timeout=3)
            assert await asyncio.wait_for(reader.read(), 2) == b""  # the host is told by the close
            writer.close()

    asyncio.run(scenario())


def test_relay_keeps_a_listed_slot_and_forgives_a_short_gap():
    async def scenario():
        listed = {"now": True}
        async with _relay(unlisted_grace=0.4) as relay:
            relay.has_game = lambda ip: listed["now"]
            reply, _reader, writer = await _line_exchange(relay.control_port, b"TWRELAY 1 HOST tankwars 1205\n")
            assert reply.startswith(b"OK 1 ")
            await asyncio.sleep(0.8)           # listed: well past the grace
            assert len(relay) == 1
            listed["now"] = False              # a gap shorter than the grace
            await asyncio.sleep(0.2)
            listed["now"] = True
            await asyncio.sleep(0.6)
            assert len(relay) == 1
            listed["now"] = False              # unlisted for good
            assert await _wait_for(lambda: len(relay) == 0, timeout=3)
            writer.close()

    asyncio.run(scenario())


def test_relay_listing_check_failure_keeps_the_slot():
    async def scenario():
        def broken(ip):
            raise RuntimeError("registry trouble")

        async with _relay(unlisted_grace=0.2) as relay:
            relay.has_game = broken
            reply, _reader, writer = await _line_exchange(relay.control_port, b"TWRELAY 1 HOST tankwars 1205\n")
            assert reply.startswith(b"OK 1 ")
            await asyncio.sleep(0.6)
            assert len(relay) == 1
            writer.close()

    asyncio.run(scenario())


def test_registry_has_listing():
    clock = _Clock()
    registry = ServerRegistry(stale_after=100, clock=clock)
    registry.register("10.0.0.1", 1, "x")
    assert registry.has_listing("10.0.0.1") and not registry.has_listing("10.0.0.2")
    clock.now += 101
    assert not registry.has_listing("10.0.0.1")  # stale counts as not listed


def test_agent_pings_by_the_clock_while_players_keep_joining():
    """OPENs arriving more often than the ping interval must not starve the
    PINGs: the relay times out a control connection that sends nothing."""
    async def scenario():
        pings = []

        async def fake_relay(reader, writer):
            first = await reader.readline()
            if not first.startswith(b"TWRELAY 1 HOST"):
                writer.close()  # the agent's data connections: not needed here
                return
            writer.write(b"OK 1 00ff\n")
            await writer.drain()

            async def opens():
                for n in itertools.count(1):
                    writer.write(b"OPEN %d\n" % n)
                    await writer.drain()
                    await asyncio.sleep(0.05)

            feeder = asyncio.create_task(opens())
            try:
                while True:
                    line = await reader.readline()
                    if not line:
                        return
                    if line == b"PING\n":
                        pings.append(line)
            finally:
                feeder.cancel()

        relay = await asyncio.start_server(fake_relay, "127.0.0.1", 0)
        game = await asyncio.start_server(lambda r, w: w.close(), "127.0.0.1", 0)
        agent = HostAgent("127.0.0.1", relay.sockets[0].getsockname()[1],
                          game.sockets[0].getsockname()[1], ping_interval=0.25)
        task = asyncio.create_task(agent.run())
        try:
            await asyncio.wait_for(agent.ready.wait(), 5)
            await asyncio.sleep(1.2)
            assert len(pings) >= 3, pings
        finally:
            await agent.close()
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, AgentError, OSError):
                await task
            for srv in (relay, game):
                srv.close()
                await srv.wait_closed()

    asyncio.run(scenario())


def test_relay_keepalive_and_close():
    async def scenario():
        async with _relay() as relay:
            reply, reader, writer = await _line_exchange(relay.control_port, b"TWRELAY 1 HOST tankwars 1205\n")
            assert reply.startswith(b"OK 1 ")
            writer.write(b"PING\n")
            await writer.drain()
            assert await asyncio.wait_for(reader.readline(), 2) == b"PONG\n"
            writer.write(b"CLOSE\n")
            await writer.drain()
            assert await _wait_for(lambda: len(relay) == 0)
            writer.close()

    asyncio.run(scenario())


def test_relay_settings_validated():
    for bad in (dict(slot_count=0), dict(slot_count=255), dict(slot_base=65500, slot_count=64),
                dict(control_port=1210, slot_base=1206, slot_count=64), dict(open_timeout=0),
                dict(slot_byte_rate=-1), dict(max_players_per_slot=0)):
        try:
            RelaySettings(**bad).validate()
        except ValueError:
            continue
        raise AssertionError(f"accepted {bad}")
    assert placeholder(1) == "198.19.0.1" and placeholder(254) == "198.19.0.254"


# -- the launcher ------------------------------------------------------------------

def _free_range(count):
    """A run of free consecutive TCP ports on 127.0.0.1, below the ephemeral
    range (49152+ on Windows, 32768+ on Linux), so outgoing connections made
    meanwhile cannot take one."""
    rng = random.Random()
    for _ in range(50):
        base = rng.randrange(20000, 32000)
        socks = []
        try:
            for port in range(base, base + count):
                s = socket.socket()
                socks.append(s)
                s.bind(("127.0.0.1", port))
            return base
        except OSError:
            continue
        finally:
            for s in socks:
                s.close()
    raise RuntimeError("no free port range")


def test_relay_runs_in_the_unified_launcher():
    async def scenario(ini_root):
        moo12, mooapi, master, control = _free_port(), _free_port(), _free_port(), _free_port()
        base = _free_range(3)  # two slots, then the primary port
        args = cli.build_unified_parser().parse_args([
            "--host", "127.0.0.1",
            "--moo12-port", str(moo12), "--mooapi-port", str(mooapi), "--no-mooapi-udp",
            "--tankwars-master-port", str(master),
            "--tankwars-relay-port", str(control), "--tankwars-relay-slots", f"{base}-{base + 1}",
            "--tankwars-relay-unlisted-grace", "0.5",
            "--tankwars-relay-primary-port", str(base + 2), "--tankwars-relay-public-address", "203.0.113.9",
            "--ini-root", ini_root, "--no-backups", "--no-status", "--watchdog-interval", "0",
        ])
        task = asyncio.create_task(cli.run_unified(args))
        try:
            agent = None
            async with _game_server() as (_game, game_port):
                for _ in range(50):
                    try:
                        agent = HostAgent("127.0.0.1", control, game_port)
                        agent_task = asyncio.create_task(agent.run())
                        await asyncio.wait_for(agent.ready.wait(), 2)
                        if agent.slot is not None:
                            break
                    except (OSError, asyncio.TimeoutError):
                        pass
                    await asyncio.sleep(0.05)
                assert agent is not None and agent.slot == 1
                host = await _Client.connect(master)
                await host.say(12, HOST_B)
                await asyncio.sleep(0.1)
                # The only relayed game is the primary: listed by the public address.
                assert await _server_list(host) == (1, [b"0;203.0.113.9;Other; ;2;8;3;Oasis;Oasis.arr;5"])
                player = await _Client.connect(base)  # slot 1 is the first port of the range
                assert player.motd
                await player.close()
                plain = await _Client.connect(base + 2)  # the primary port: no MooRedirect needed
                assert plain.motd
                await plain.close()
                # Listed, so the slot outlives the 0.5 s grace ...
                await asyncio.sleep(1.2)
                assert not agent_task.done()
                assert await _server_list(host) == (1, [b"0;203.0.113.9;Other; ;2;8;3;Oasis;Oasis.arr;5"])
                # ... and once the game leaves the master, the relay closes the slot.
                await host.close()
                assert await _wait_for(agent_task.done, timeout=4)
                await agent.close()
                agent_task.cancel()
                with contextlib.suppress(asyncio.CancelledError, AgentError, OSError):
                    await agent_task
        finally:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    with tempfile.TemporaryDirectory() as ini_root:
        asyncio.run(scenario(ini_root))


def test_relay_needs_a_master_and_free_ports():
    parser = cli.build_unified_parser()
    for argv in (["--tankwars-relay-slots", "1269-1206"], ["--tankwars-relay-slots", "x"],
                 ["--tankwars-relay-slots", "1000-1300"]):
        try:
            parser.parse_args(argv)
        except SystemExit:
            continue
        raise AssertionError(f"accepted {argv}")

    async def refused(argv):
        args = parser.parse_args(argv + ["--no-backups", "--no-status", "--no-mooapi-udp"])
        try:
            await cli.run_unified(args)
        except ValueError:
            return True
        return False

    assert asyncio.run(refused(["--tankwars-relay-port", "5659"]))
    assert asyncio.run(refused(["--tankwars-master-port", "5658", "--tankwars-relay-port", "5659",
                                "--tankwars-relay-slots", "1200-1210"]))  # 1200 is the MOO1/2 realm
    relay = ["--tankwars-master-port", "5658", "--tankwars-relay-port", "5659"]
    assert asyncio.run(refused(relay + ["--tankwars-relay-primary-port", "1205"]))  # no public address
    assert asyncio.run(refused(relay + ["--tankwars-relay-primary-port", "1205",
                                        "--tankwars-relay-public-address", "kliktopia.org"]))  # not an IPv4 address
    assert asyncio.run(refused(relay + ["--tankwars-relay-primary-port", "1203",  # the MooAPI realm
                                        "--tankwars-relay-public-address", "203.0.113.9"]))
    assert asyncio.run(refused(relay + ["--tankwars-relay-primary-port", "1206",  # a slot port
                                        "--tankwars-relay-public-address", "203.0.113.9"]))


# -- the primary game (joining without MooRedirect) ---------------------------

def test_relay_primary_game_joinable_without_mooredirect():
    async def scenario():
        async with _relay(primary_port=0, public_address="203.0.113.9") as relay, \
                _game_server() as (game, game_port):
            registry = ServerRegistry(address_for=relay.listed_address)
            async with _master(registry=registry) as (_server, connect), _agent(relay, game_port):
                assert relay.listed_address("127.0.0.1") == "203.0.113.9"
                host = await connect()
                await host.say(12, HOST_B)
                await asyncio.sleep(0.1)
                assert await _server_list(await connect()) == (
                    1, [b"0;203.0.113.9;Other; ;2;8;3;Oasis;Oasis.arr;5"])
                player = await _Client.connect(relay.primary_port)
                assert player.motd == game.config.motd
                assert await _wait_for(lambda: len(game.hub.connections) == 1)
                await player.close()

    asyncio.run(scenario())


def test_relay_primary_is_the_oldest_and_moves_after_the_cooldown():
    if not _second_loopback_works():
        return  # needs a second source address (Linux and Windows have 127.0.0.2)

    async def scenario():
        async with _relay(primary_port=0, public_address="203.0.113.9", primary_cooldown=0.4) as relay:
            _, _r1, w1 = await _line_exchange(relay.control_port, b"TWRELAY 1 HOST tankwars 1205\n")
            _, _r2, w2 = await _line_exchange(relay.control_port, b"TWRELAY 1 HOST tankwars 1205\n",
                                              source="127.0.0.2")
            assert relay.listed_address("127.0.0.1") == "203.0.113.9"  # the oldest
            assert relay.listed_address("127.0.0.2") == "198.19.0.2"   # the others keep placeholders
            w1.write(b"CLOSE\n")
            await w1.drain()
            assert await _wait_for(lambda: len(relay) == 1)
            # During the cool-down nobody is primary: an old list's click is refused, not misrouted.
            assert relay.listed_address("127.0.0.2") == "198.19.0.2"
            assert await _closed_quickly(relay.primary_port, timeout=1.0)
            await asyncio.sleep(0.5)
            assert relay.listed_address("127.0.0.2") == "203.0.113.9"
            w1.close()
            w2.close()

    asyncio.run(scenario())


def test_relay_primary_off_by_default():
    async def scenario():
        async with _relay() as relay:
            _, _r, w = await _line_exchange(relay.control_port, b"TWRELAY 1 HOST tankwars 1205\n")
            assert relay.primary_port is None
            assert relay.listed_address("127.0.0.1") == "198.19.0.1"
            w.close()

    asyncio.run(scenario())


def test_relay_primary_settings_validated():
    for bad in (dict(primary_port=1205), dict(primary_port=1205, public_address="kliktopia.org"),
                dict(primary_port=5659, public_address="203.0.113.9"),
                dict(primary_port=1210, public_address="203.0.113.9", slot_base=1206),
                dict(primary_port=1205, public_address="203.0.113.9", primary_cooldown=-1)):
        try:
            RelaySettings(**bad).validate()
        except ValueError:
            continue
        raise AssertionError(f"accepted {bad}")
    RelaySettings(primary_port=1205, public_address="203.0.113.9").validate()


# -- direct probes (port-forwarded hosts skip the relay) -----------------------

@contextlib.asynccontextmanager
async def _raw_server(first=b"\x0c\x00", host="127.0.0.1", port=0):
    """A server that sends ``first`` (None: nothing) to each connection, then holds it."""
    async def handle(reader, writer):
        try:
            if first is not None:
                writer.write(first)
                await writer.drain()
            await reader.read()
        except (ConnectionError, OSError):
            pass
        finally:
            writer.close()

    server = await asyncio.start_server(handle, host, port)
    try:
        yield server.sockets[0].getsockname()[1]
    finally:
        server.close()
        with contextlib.suppress(Exception):
            await asyncio.wait_for(server.wait_closed(), 2)


def _probed(relay, ip="127.0.0.1"):
    slot = relay._by_ip.get(ip)
    return slot is not None and slot.probed


def test_probe_moo_server_needs_a_moo_greeting():
    async def scenario():
        async with _game_server() as (_game, game_port):
            assert await probe_moo_server("127.0.0.1", game_port, 2.0)
        async with _raw_server(b"\x0a") as port:
            assert await probe_moo_server("127.0.0.1", port, 2.0)
        async with _raw_server(b"HTTP/1.0 200 OK\r\n") as port:
            assert not await probe_moo_server("127.0.0.1", port, 2.0)
        async with _raw_server(None) as port:  # accepts, says nothing
            assert not await probe_moo_server("127.0.0.1", port, 0.3)
        assert not await probe_moo_server("127.0.0.1", _free_port(), 2.0)  # nothing listening

    asyncio.run(scenario())


def test_relay_lists_a_port_forwarded_host_by_its_own_address():
    async def scenario():
        async with _relay(probe_private_addresses=True) as relay, _game_server() as (game, game_port):
            registry = ServerRegistry(address_for=relay.listed_address)
            async with _master(registry=registry) as (_server, connect), _agent(relay, game_port) as agent:
                assert agent.slot == 1
                assert await _wait_for(lambda: _probed(relay))
                assert relay.listed_address("127.0.0.1") == "127.0.0.1"
                assert relay.slot_for("127.0.0.1") == 1  # the slot stays open as a standby
                assert relay.stats["direct_hosts"] == 1
                host = await connect()
                await host.say(12, HOST_B)
                await asyncio.sleep(0.1)
                assert await _server_list(await connect()) == (
                    1, [b"0;127.0.0.1;Other; ;2;8;3;Oasis;Oasis.arr;5"])
                # The probe looked like a connection that left: nobody is left on the host's server.
                assert await _wait_for(lambda: len(game.hub.connections) == 0)
                # The standby still relays a player who comes through the slot port.
                player = await _Client.connect(relay.slot_port(1))
                assert player.motd == game.config.motd
                await player.close()

    asyncio.run(scenario())


def test_relay_host_that_does_not_answer_directly_stays_relayed():
    async def scenario():
        async with _relay(probe_private_addresses=True, probe_timeout=0.3) as relay:
            dead = _free_port()
            _, _r, w = await _line_exchange(relay.control_port, b"TWRELAY 1 HOST tankwars %d\n" % dead)
            assert await _wait_for(lambda: _probed(relay))
            assert relay.listed_address("127.0.0.1") == "198.19.0.1"
            async with _raw_server(b"SSH-2.0-x\r\n") as port:  # something else answers: still relayed
                _, _r2, w2 = await _line_exchange(relay.control_port, b"TWRELAY 1 HOST tankwars %d\n" % port)
                assert await _wait_for(lambda: _probed(relay) and relay.slot_for("127.0.0.1") == 1)
                assert relay.listed_address("127.0.0.1") == "198.19.0.1"
                assert relay.stats["direct_hosts"] == 0
                w2.close()
            w.close()

    asyncio.run(scenario())


def test_relay_probes_again_and_switches_both_ways():
    async def scenario():
        async with _relay(probe_private_addresses=True, probe_interval=0.2, probe_timeout=0.3) as relay:
            port = _free_port()
            _, _r, w = await _line_exchange(relay.control_port, b"TWRELAY 1 HOST tankwars %d\n" % port)
            assert await _wait_for(lambda: _probed(relay))
            assert relay.listed_address("127.0.0.1") == "198.19.0.1"
            async with _raw_server(port=port):  # the host's forwarding starts working
                assert await _wait_for(lambda: relay.listed_address("127.0.0.1") == "127.0.0.1")
            # ... and stops: listed as relayed again, with no reconnect.
            assert await _wait_for(lambda: relay.listed_address("127.0.0.1") == "198.19.0.1")
            assert relay.slot_for("127.0.0.1") == 1
            w.close()

    asyncio.run(scenario())


def test_relay_port_forwarded_host_is_never_the_primary_game():
    if not _second_loopback_works():
        return  # needs a second source address (Linux and Windows have 127.0.0.2)

    async def scenario():
        async with _relay(primary_port=0, public_address="203.0.113.9", primary_cooldown=0.2,
                          probe_private_addresses=True, probe_interval=0.2, probe_timeout=0.3) as relay, \
                _raw_server() as direct_port:
            # The oldest host forwards its port; the second does not.
            _, _r1, w1 = await _line_exchange(relay.control_port, b"TWRELAY 1 HOST tankwars %d\n" % direct_port)
            dead = _free_port()
            _, _r2, w2 = await _line_exchange(relay.control_port, b"TWRELAY 1 HOST tankwars %d\n" % dead,
                                              source="127.0.0.2")
            # Until its first probe finishes, no host is primary.
            assert relay.listed_address("127.0.0.2") == "198.19.0.2"
            assert await _wait_for(lambda: _probed(relay) and _probed(relay, "127.0.0.2"))
            assert relay.listed_address("127.0.0.1") == "127.0.0.1"
            assert relay.listed_address("127.0.0.2") == "203.0.113.9"
            # The primary's host starts answering directly: it stops being primary.
            async with _raw_server(host="127.0.0.2", port=dead):
                assert await _wait_for(lambda: relay.listed_address("127.0.0.2") == "127.0.0.2")
                assert relay._current_primary() is None
            w1.close()
            w2.close()

    asyncio.run(scenario())


def test_relay_never_probes_private_addresses_unless_told():
    async def scenario():
        async with _relay() as relay, _game_server() as (_game, game_port):
            async with _agent(relay, game_port):
                slot = relay._by_ip["127.0.0.1"]
                assert slot.probed and not slot.direct and slot.probe_task is None
                assert relay.listed_address("127.0.0.1") == "198.19.0.1"
            for ip, probed in (("8.8.8.8", True), ("10.0.0.1", False), ("192.168.1.5", False),
                               ("127.0.0.1", False), ("::ffff:10.0.0.1", False), ("::ffff:8.8.8.8", True),
                               ("2001:4860:4860::8888", True), ("fe80::1", False), ("?", False)):
                assert relay._should_probe(ip) is probed, ip
        async with _relay(probe_interval=0) as relay:
            assert not relay._should_probe("8.8.8.8")

    asyncio.run(scenario())


def test_relay_probe_settings_validated():
    for bad in (dict(probe_interval=-1), dict(probe_timeout=0)):
        try:
            RelaySettings(**bad).validate()
        except ValueError:
            continue
        raise AssertionError(f"accepted {bad}")
    args = cli.build_unified_parser().parse_args([
        "--tankwars-master-port", "5658", "--tankwars-relay-port", "5659",
        "--tankwars-relay-probe-interval", "-1", "--no-backups", "--no-status", "--no-mooapi-udp"])
    try:
        asyncio.run(cli.run_unified(args))
    except ValueError:
        pass
    else:
        raise AssertionError("accepted a negative probe interval")
