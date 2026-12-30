"""Tank Wars Online master realm (mooapi.tankwars).

Packets are built and parsed here by hand, as the game's MooClick sends and
reads them, so the tests do not lean on the codec under test.
"""

import asyncio
import contextlib
import socket
import struct
import tempfile
import time

from mooapi.server import MooServer
from mooapi.tankwars import (
    RegistrationError,
    ServerRegistry,
    TankWarsMasterApplication,
    parse_registration,
    tankwars_master_config,
)
from pymooserver import cli

# What the 4.96 BETA host sends on subchannel 12/13.
GOOD = b"My Server;gogo;1;10;0;Wide Valley;Wide Valley.arr;5"
HOST_A = b"My Server;gogo;1;10;0;Wide Valley;C:\\Games\\TW\\maps\\Wide Valley.arr;5"
HOST_B = b"Other;;2;8;3;Oasis;Oasis.arr;5"


# -- wire helpers --------------------------------------------------------------

def _blob(data: bytes) -> bytes:
    return struct.pack("<I", len(data)) + data


def _hello(name: bytes) -> bytes:
    return b"\x0c\x03\x00" + _blob(name)


def _join(name: bytes) -> bytes:
    return b"\x04" + _blob(name)


def _to_server(subchannel: int, payload: bytes) -> bytes:
    return b"\x02" + struct.pack("<H", subchannel) + _blob(payload)


def _parse(data: bytes):
    def string_at(offset):
        if len(data) < offset + 4:
            return None
        length = struct.unpack_from("<I", data, offset)[0]
        if len(data) < offset + 4 + length:
            return None
        return data[offset + 4:offset + 4 + length], offset + 4 + length

    if not data:
        return None
    kind = data[0]
    if kind == 0x0A:
        text = string_at(1)
        return text and (("motd", text[0]), text[1])
    if kind == 0x0C:
        return (("id",), 7) if len(data) >= 7 else None
    if kind == 0x01:
        if len(data) < 11:
            return None
        subchannel = struct.unpack_from("<H", data, 1)[0]
        text = string_at(11)
        return text and (("msg", subchannel, text[0]), text[1])
    return ("other", kind), len(data)


class _Client:
    def __init__(self, reader, writer):
        self.reader, self.writer = reader, writer
        self.buffer = b""
        self.closed = False
        self.motd = b""

    @classmethod
    async def connect(cls, port, source="127.0.0.1"):
        reader, writer = await asyncio.open_connection("127.0.0.1", port, local_addr=(source, 0))
        client = cls(reader, writer)
        greeting = await client.packets(2)
        assert [p[0] for p in greeting] == ["motd", "id"], greeting
        client.motd = greeting[0][1]
        await client.send(_hello(b"Kliktopian"))
        return client

    async def send(self, data):
        self.writer.write(data)
        await self.writer.drain()

    async def say(self, subchannel, text):
        await self.send(_to_server(subchannel, text))

    async def packets(self, count=99, timeout=1.0):
        received = []
        deadline = time.monotonic() + timeout
        while len(received) < count:
            parsed = _parse(self.buffer)
            if parsed:
                received.append(parsed[0])
                self.buffer = self.buffer[parsed[1]:]
                continue
            remaining = deadline - time.monotonic()
            if remaining <= 0 or self.closed:
                break
            try:
                chunk = await asyncio.wait_for(self.reader.read(65536), remaining)
            except asyncio.TimeoutError:
                break
            except OSError:
                chunk = b""
            if not chunk:
                self.closed = True
                break
            self.buffer += chunk
        return received

    async def messages(self, count=99, timeout=1.0):
        return [(p[1], p[2]) for p in await self.packets(count, timeout) if p[0] == "msg"]

    async def close(self):
        self.writer.close()
        with contextlib.suppress(OSError):
            await self.writer.wait_closed()


@contextlib.asynccontextmanager
async def _master(**app_kwargs):
    registry = app_kwargs.pop("registry", None)
    app = TankWarsMasterApplication(registry, **app_kwargs)
    server = MooServer(app=app, config=tankwars_master_config(), host="127.0.0.1", port=0, enable_udp=False)
    await server.start()
    port = server.tcp.server.sockets[0].getsockname()[1]
    clients = []

    async def connect(source="127.0.0.1"):
        client = await _Client.connect(port, source)
        clients.append(client)
        return client

    try:
        yield server, connect
    finally:
        for client in clients:
            await client.close()
        await server.close()


async def _server_list(client):
    await client.say(4, b"1")
    first = await client.messages(1)
    assert len(first) == 1, "no count reply"
    sub, count = first[0]
    assert sub == 4
    lines = await client.messages(int(count)) if int(count) else []
    assert all(s == 5 for s, _ in lines)
    return int(count), [text for _, text in lines]


def _second_loopback_works() -> bool:
    try:
        with socket.socket() as s:
            s.bind(("127.0.0.2", 0))
        return True
    except OSError:
        return False


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class _Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def _raises(exc, fn, *args):
    try:
        fn(*args)
    except exc:
        return True
    return False


# -- registration parsing ------------------------------------------------------

def test_tankwars_password_is_masked():
    assert parse_registration(GOOD) == "My Server;*;1;10;0;Wide Valley;Wide Valley.arr;5"


def test_tankwars_no_password_sent_as_space():
    # " " is the game's own "no password"; the client draws "P" for anything else.
    for blank in (b"", b" "):
        assert parse_registration(GOOD.replace(b"gogo", blank)).split(";")[1] == " "


def test_tankwars_password_with_semicolons_is_listed_masked():
    for password in (b"go;go", b";", b"a;b;c;1;2;3", b";;"):
        assert parse_registration(GOOD.replace(b"gogo", password)) == (
            "My Server;*;1;10;0;Wide Valley;Wide Valley.arr;5"
        ), password


def test_tankwars_long_password_is_listed_masked():
    assert parse_registration(GOOD.replace(b"gogo", b"p" * 200)).split(";")[1] == "*"


def test_tankwars_name_with_semicolon_is_listed_cut():
    # The master cannot tell a ";" in the name from the separator: the name is
    # cut there and the rest is taken as (masked) password, never refused.
    assert parse_registration(GOOD.replace(b"My Server", b"Tanks; Fun")).split(";")[:2] == ["Tanks", "*"]


def test_tankwars_map_file_path_cut_to_its_name():
    for path in (b"C:\\Users\\someone\\Games\\TW\\maps\\Wide Valley.arr", b"maps/Wide Valley.arr"):
        assert parse_registration(GOOD.replace(b"Wide Valley.arr", path)).split(";")[6] == "Wide Valley.arr"


def test_tankwars_registration_refusals():
    bad = {
        "too few fields": b"My Server;gogo;1;10;0;Map;Map.arr",
        "too many fields": GOOD + b";extra",
        "players not a number": GOOD.replace(b";1;10;", b";x;10;"),
        "gametype not a number": GOOD.replace(b";10;0;", b";10;zz;"),
        "number too long": GOOD.replace(b";10;", b";1234567;"),
        "control byte": GOOD.replace(b"My Server", b"My\nServer"),
        "NUL inside": GOOD.replace(b"My Server", b"My\x00Server"),
        "empty name": GOOD.replace(b"My Server", b" "),
        "name too long": GOOD.replace(b"My Server", b"x" * 65),
        "map name too long": GOOD.replace(b"Wide Valley;", b"y" * 65 + b";"),
        "whole message too long": GOOD.replace(b"gogo", b"p" * 500),
        "gametype field missing after a ; password": b"My Server;go;go;1;10;Wide Valley;Wide Valley.arr;5",
        "empty": b"",
    }
    for why, data in bad.items():
        assert _raises(RegistrationError, parse_registration, data), why


# -- registry ------------------------------------------------------------------

def test_tankwars_registry_add_update_and_lines():
    reg = ServerRegistry(stale_after=100, max_servers=2, clock=_Clock())
    assert reg.register("1.2.3.4", 7, "A;;1;10;0;m;m.arr;5") == "added"
    assert reg.register("5.6.7.8", 8, "B;*;2;10;1;n;n.arr;5") == "added"
    assert reg.register("1.2.3.4", 7, "A;;3;10;0;m;m.arr;5") == "updated"
    assert reg.lines() == [b"0;1.2.3.4;A;;3;10;0;m;m.arr;5", b"1;5.6.7.8;B;*;2;10;1;n;n.arr;5"]


def test_tankwars_registry_one_listing_per_ip_taken_over_by_new_connection():
    reg = ServerRegistry(clock=_Clock())
    reg.register("1.2.3.4", 7, "A;;1;10;0;m;m.arr;5")
    reg.register("1.2.3.4", 9, "A2;;1;10;0;m;m.arr;5")
    assert len(reg) == 1
    assert reg.drop_connection(7) == []
    assert reg.drop_connection(9) == ["1.2.3.4"]


def test_tankwars_registry_full_refuses_new_but_updates_old():
    reg = ServerRegistry(max_servers=2, clock=_Clock())
    reg.register("1.1.1.1", 1, "A;;1;10;0;m;m.arr;5")
    reg.register("2.2.2.2", 2, "B;;1;10;0;m;m.arr;5")
    assert reg.register("3.3.3.3", 3, "C;;1;10;0;m;m.arr;5") == "full"
    assert reg.register("2.2.2.2", 2, "B;;2;10;0;m;m.arr;5") == "updated"


def test_tankwars_registry_stale_listings_expire_and_free_slots():
    clock = _Clock()
    reg = ServerRegistry(stale_after=100, max_servers=2, clock=clock)
    reg.register("1.1.1.1", 1, "A;;1;10;0;m;m.arr;5")
    clock.now += 60
    reg.register("2.2.2.2", 2, "B;;1;10;0;m;m.arr;5")
    clock.now += 50  # A is 110 s old, B 50 s
    assert reg.lines() == [b"0;2.2.2.2;B;;1;10;0;m;m.arr;5"]
    assert reg.register("3.3.3.3", 3, "C;;1;10;0;m;m.arr;5") == "added"


def test_tankwars_registry_bad_settings_refused():
    assert _raises(ValueError, lambda: ServerRegistry(stale_after=0))
    assert _raises(ValueError, lambda: ServerRegistry(max_servers=0))


def test_tankwars_empty_registry_is_kept():
    # An empty registry has len 0; the application must not swap it for a default.
    registry = ServerRegistry(max_servers=3)
    assert TankWarsMasterApplication(registry).registry is registry


# -- the realm over TCP --------------------------------------------------------

def test_tankwars_motd_version_check_and_empty_list():
    async def scenario():
        async with _master() as (_server, connect):
            client = await connect()
            assert client.motd == b"Kliktopia's Tank Wars Online Server List"
            await client.say(0, b"4.96;BETA")
            assert await client.messages(1) == [(0, b"2;Version OK!")]
            await client.say(0, b"4.95;BETA")
            assert await client.messages(1, timeout=0.3) == []
            assert await _server_list(client) == (0, [])

    asyncio.run(scenario())


def test_tankwars_host_registers_updates_and_players_see_it():
    async def scenario():
        async with _master() as (_server, connect):
            host = await connect()
            await host.say(12, HOST_A)
            await host.say(13, HOST_A.replace(b";1;10;", b";4;10;"))
            await asyncio.sleep(0.1)
            player = await connect()
            # password masked, map path cut to its name, update applied
            assert await _server_list(player) == (
                1, [b"0;127.0.0.1;My Server;*;4;10;0;Wide Valley;Wide Valley.arr;5"]
            )

    asyncio.run(scenario())


def test_tankwars_two_hosts_two_lines():
    if not _second_loopback_works():
        return  # no 127.0.0.2 on this machine

    async def scenario():
        async with _master() as (_server, connect):
            a = await connect("127.0.0.1")
            b = await connect("127.0.0.2")
            await a.say(12, HOST_A)
            await asyncio.sleep(0.05)
            await b.say(12, HOST_B)
            await asyncio.sleep(0.1)
            count, lines = await _server_list(a)
            assert count == 2
            assert lines[1] == b"1;127.0.0.2;Other; ;2;8;3;Oasis;Oasis.arr;5"

    asyncio.run(scenario())


def test_tankwars_max_servers_honoured():
    if not _second_loopback_works():
        return

    async def scenario():
        async with _master(registry=ServerRegistry(max_servers=1)) as (server, connect):
            a = await connect("127.0.0.1")
            b = await connect("127.0.0.2")
            await a.say(12, HOST_A)
            await asyncio.sleep(0.05)
            await b.say(12, HOST_B)
            await asyncio.sleep(0.1)
            assert len(server.app.registry) == 1

    asyncio.run(scenario())


def test_tankwars_host_leaving_the_master_leaves_the_list():
    async def scenario():
        async with _master() as (_server, connect):
            host = await connect()
            await host.say(12, HOST_A)
            await asyncio.sleep(0.1)
            await host.close()
            await asyncio.sleep(0.2)
            player = await connect()
            assert await _server_list(player) == (0, [])

    asyncio.run(scenario())


def test_tankwars_bad_registration_not_listed_and_joins_refused():
    async def scenario():
        async with _master() as (server, connect):
            client = await connect()
            await client.say(12, b"just some text")
            await client.send(_join(b"lobby"))
            await asyncio.sleep(0.1)
            assert len(server.hub.sessions) == 0
            assert await _server_list(client) == (0, [])

    asyncio.run(scenario())


def test_tankwars_list_requests_are_rate_limited():
    async def scenario():
        async with _master() as (_server, connect):
            client = await connect()
            for _ in range(20):
                await client.say(4, b"1")
            replies = await client.messages(timeout=0.5)
            assert 5 <= len(replies) <= 6  # burst of 5 (+1 refilled at most)

    asyncio.run(scenario())


def test_tankwars_garbage_flood_is_disconnected():
    async def scenario():
        async with _master() as (_server, connect):
            client = await connect()
            for i in range(30):
                await client.say(7, b"junk %d" % i)
            await client.packets(timeout=1.0)
            assert client.closed

    asyncio.run(scenario())


def test_tankwars_config_has_no_profiles_udp_or_sessions():
    config = tankwars_master_config()
    assert config.ini_enabled is False
    assert config.max_sessions == 1
    assert config.codec.max_message_bytes == 1024


# -- the unified launcher ------------------------------------------------------

def test_tankwars_master_is_off_by_default():
    args = cli.build_unified_parser().parse_args([])
    assert args.tankwars_master_ports is None
    assert args.tankwars_stale_after == 100
    assert args.tankwars_max_servers == 64


def test_tankwars_port_clash_is_refused():
    args = cli.build_unified_parser().parse_args([
        "--moo12-port", "15200", "--mooapi-port", "15203", "--tankwars-master-port", "15203",
        "--no-backups", "--no-status",
    ])
    try:
        asyncio.run(cli.run_unified(args))
    except ValueError as error:
        assert "Tank Wars" in str(error)
    else:
        raise AssertionError("port clash not refused")


def test_tankwars_realm_runs_in_the_unified_launcher():
    async def scenario(ini_root):
        moo12, mooapi, master = _free_port(), _free_port(), _free_port()
        args = cli.build_unified_parser().parse_args([
            "--host", "127.0.0.1",
            "--moo12-port", str(moo12), "--mooapi-port", str(mooapi), "--no-mooapi-udp",
            "--tankwars-master-port", str(master),
            "--tankwars-max-servers", "3", "--tankwars-accept-version", "4.97;BETA",
            "--ini-root", ini_root, "--no-backups", "--no-status", "--watchdog-interval", "0",
        ])
        task = asyncio.create_task(cli.run_unified(args))
        try:
            client = None
            for _ in range(50):
                try:
                    client = await _Client.connect(master)
                    break
                except OSError:
                    await asyncio.sleep(0.05)
            assert client is not None, "master realm never came up"
            await client.say(0, b"4.97;BETA")
            assert await client.messages(1) == [(0, b"2;Version OK!")]
            await client.say(12, HOST_B)
            await asyncio.sleep(0.1)
            assert await _server_list(client) == (1, [b"0;127.0.0.1;Other; ;2;8;3;Oasis;Oasis.arr;5"])
            await client.close()
        finally:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    with tempfile.TemporaryDirectory() as ini_root:
        asyncio.run(scenario(ini_root))
