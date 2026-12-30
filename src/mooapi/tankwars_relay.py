"""Tank Wars Online hosting relay: host a game without forwarding a port.

A hosting game runs a Moo server inside itself (MooClick *Host server on port*,
default 1205). Instead of players connecting to the host's home IP, which needs
port forwarding, a host agent on the host's PC (MooRedirect, or
:mod:`mooapi.tankwars_relay_agent`) opens an *outgoing* control connection to
this relay and gets a slot. The master lists the game as the slot's placeholder
address ``198.19.0.<slot>``; the joining player's MooRedirect sends that address
to the slot's public port; the relay asks the agent for a data connection and
splices the two. The host's game sees an ordinary new player on its own port.

The relay never parses the game's traffic beyond one check: the first bytes the
host side sends must be a MooAPI greeting, so the relay cannot be used as a
general tunnel to other services. Design: ``docs/TANKWARS_RELAY.md``.

A host that forwards its port does not need the relay, but MooRedirect asks for
a slot whenever the game hosts. So the relay probes each slot's host directly
(its own public address, on the port it said it hosts on): when a Moo server
answers there, the slot is *direct* and the master lists the host's own
address, so players connect straight to it. The slot stays open as a standby;
it is probed again every few minutes and listed as relayed again if the host
stops answering directly.

Control protocol (TCP, the control port), one ASCII line per command::

    agent -> relay   TWRELAY 1 HOST tankwars <local port>
    relay -> agent   OK <slot> <token>  |  ERR <reason>
    relay -> agent   OPEN <conn id>
    agent -> relay   PING   (relay -> agent PONG)
    agent -> relay   CLOSE

and a data connection (same port) starts ``TWRELAY 1 DATA <token> <conn id>``,
then carries raw bytes.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import ipaddress
import itertools
import logging
import secrets
from dataclasses import dataclass, field
from time import monotonic
from typing import Callable

from .limits import TokenBucket

LOG = logging.getLogger("mooapi.tankwars.relay")

DEFAULT_CONTROL_PORT = 5659
DEFAULT_SLOT_BASE = 1206
DEFAULT_SLOT_COUNT = 64
# Slot N (1-based) is listed as 198.19.0.N: 198.18.0.0/15 is reserved for
# benchmarking, so it is never a real host, and MooRedirect's own DNS
# placeholders use 198.18.0.0/16. .0 and .255 are avoided.
PLACEHOLDER_PREFIX = "198.19.0."
MAX_SLOTS = 254

PROTOCOL = b"TWRELAY"
PROTOCOL_VERSION = b"1"
GAME = b"tankwars"
MAX_LINE = 128
# A MooAPI server speaks first: an MOTD (0x0A) or id (0x0C) packet.
GREETING_TYPES = frozenset({0x0A, 0x0C})
MAX_BAD_CONTROL_LINES = 10
SPLICE_READ = 16 * 1024


class RelayError(Exception):
    """A relay connection that cannot go on."""


def placeholder(slot: int) -> str:
    return f"{PLACEHOLDER_PREFIX}{slot}"


@dataclass(slots=True)
class RelaySettings:
    control_port: int = DEFAULT_CONTROL_PORT
    # Slot N listens on slot_base + N - 1. 0 gives every slot an ephemeral
    # port (tests); MooRedirect's rules need the real, contiguous range.
    slot_base: int = DEFAULT_SLOT_BASE
    slot_count: int = DEFAULT_SLOT_COUNT
    max_players_per_slot: int = 16
    first_line_timeout: float = 10.0
    open_timeout: float = 10.0        # a player waits this long for the host's data connection
    greeting_timeout: float = 10.0    # the host side must greet within this
    control_timeout: float = 90.0     # a control connection silent this long is dead (agents PING every 30 s)
    idle_timeout: float = 600.0       # a spliced connection with no bytes either way
    slot_byte_rate: float = 256 * 1024.0   # bytes/s per slot, both directions; 0 = off
    slot_byte_burst: float = 1024 * 1024.0
    max_connections_per_ip: int = 24  # per port kind: a host holds 1 control + 1 data per player
    max_connections: int = 2048       # all relay connections at once, every kind and address
    connect_rate_per_ip_per_minute: float = 120.0
    # A slot whose address has no game listed on the master for this long is
    # closed, so slots cannot be held without hosting. 0 = never.
    unlisted_grace: float = 120.0
    # Joining without MooRedirect: one relayed game, the "primary", is also
    # reachable on primary_port (the game's default JoinPort, 1205) and the
    # master lists it by public_address (the relay's public IPv4 address)
    # instead of a placeholder, so a plain copy of the game can join it. None =
    # off; 0 = an ephemeral port (tests). After the primary game ends, no other
    # becomes primary for primary_cooldown seconds, so a player clicking a list
    # fetched before then is refused rather than put into a different game.
    primary_port: int | None = None
    public_address: str = ""
    primary_cooldown: float = 30.0
    # A slot's host is probed directly (its address, on the port it hosts on)
    # when the slot opens and every probe_interval seconds after; a host that
    # answers as a Moo server is reachable without the relay, so the master lists
    # its own address. 0 = never probe. Hosts on private or loopback addresses
    # are never probed unless probe_private_addresses (tests).
    probe_interval: float = 300.0
    probe_timeout: float = 5.0
    probe_private_addresses: bool = False
    log_addresses: bool = False

    def validate(self) -> None:
        if self.primary_port is not None:
            if not 0 <= self.primary_port <= 65535:
                raise ValueError("primary_port must be a TCP port")
            try:
                ipaddress.IPv4Address(self.public_address)
            except ValueError:
                raise ValueError("public_address must be the relay's public IPv4 address") from None
            if self.primary_port and (
                self.primary_port == self.control_port
                or (self.slot_base and self.slot_base <= self.primary_port < self.slot_base + self.slot_count)
            ):
                raise ValueError("the primary port clashes with the control or slot ports")
            if self.primary_cooldown < 0:
                raise ValueError("primary_cooldown must be 0 or more")
        if not 1 <= self.slot_count <= MAX_SLOTS:
            raise ValueError(f"slot count must be 1-{MAX_SLOTS}")
        if self.slot_base and not (1 <= self.slot_base and self.slot_base + self.slot_count - 1 <= 65535):
            raise ValueError("slot ports must lie within 1-65535")
        if self.slot_base and self.slot_base <= self.control_port < self.slot_base + self.slot_count:
            raise ValueError("the control port lies inside the slot port range")
        if self.max_players_per_slot < 1 or self.max_connections_per_ip < 1 or self.max_connections < 1:
            raise ValueError("player and connection limits must be at least 1")
        for name in ("first_line_timeout", "open_timeout", "greeting_timeout", "control_timeout", "idle_timeout"):
            if getattr(self, name) <= 0:
                raise ValueError(f"{name} must be positive")
        if self.unlisted_grace < 0:
            raise ValueError("unlisted_grace must be 0 or more")
        if self.probe_interval < 0:
            raise ValueError("probe_interval must be 0 or more")
        if self.probe_timeout <= 0:
            raise ValueError("probe_timeout must be positive")
        if self.slot_byte_rate < 0 or (self.slot_byte_rate and self.slot_byte_burst < SPLICE_READ):
            raise ValueError(f"slot byte rate must be 0 or more, with a burst of at least {SPLICE_READ}")


@dataclass(eq=False, slots=True)
class Slot:
    number: int
    ip: str
    token: str
    local_port: int
    writer: asyncio.StreamWriter
    bucket: TokenBucket
    pending: dict[int, asyncio.Future] = field(default_factory=dict)
    players: int = 0
    alive: bool = True
    last_listed: float = field(default_factory=monotonic)  # opening counts as listed
    serial: int = 0  # opening order: the oldest live slot becomes the primary
    direct: bool = False  # the host answered a direct probe: listed by its own address
    probed: bool = True   # False until the first probe of a slot that is probed has finished
    probe_task: asyncio.Task | None = None


@dataclass(eq=False, slots=True)
class _Handoff:
    """A host data connection handed to the waiting player."""
    reader: asyncio.StreamReader
    writer: asyncio.StreamWriter
    first: bytes
    done: asyncio.Event


class _LineError(Exception):
    pass


class TankWarsRelay:
    """The relay's listeners and slot table; one per process, shared with the master."""

    def __init__(
        self,
        settings: RelaySettings | None = None,
        *,
        host: str = "0.0.0.0",
        has_game: Callable[[str], bool] | None = None,
    ) -> None:
        self.settings = settings or RelaySettings()
        self.settings.validate()
        self.host = host
        # Whether the master lists a game for an address (ServerRegistry.has_listing);
        # slots are only checked against it when set. May be set after start().
        self.has_game = has_game
        self._housekeeping: asyncio.Task | None = None
        self._slots: dict[int, Slot] = {}
        self._by_ip: dict[str, Slot] = {}
        self._by_token: dict[str, Slot] = {}
        self._control_server: asyncio.base_events.Server | None = None
        self._slot_servers: dict[int, asyncio.base_events.Server] = {}
        self._primary_server: asyncio.base_events.Server | None = None
        self._primary: Slot | None = None
        self._primary_ended = float("-inf")
        self._serials = itertools.count(1)
        self._conn_ids = itertools.count(1)
        self._active: dict[tuple[str, str], int] = {}
        self._active_total = 0
        self._rates: dict[tuple[str, str], TokenBucket] = {}
        self._writers: set[asyncio.StreamWriter] = set()
        self.stats = {"slots_opened": 0, "players_joined": 0, "players_refused": 0, "bytes": 0,
                      "direct_hosts": 0}

    # -- lifecycle -----------------------------------------------------------

    async def start(self) -> None:
        s = self.settings
        try:
            self._control_server = await asyncio.start_server(
                self._on_control, self.host, s.control_port, limit=4096)
            for number in range(1, s.slot_count + 1):
                port = s.slot_base + number - 1 if s.slot_base else 0
                self._slot_servers[number] = await asyncio.start_server(
                    functools.partial(self._on_player, number), self.host, port, limit=4096)
            if s.primary_port is not None:
                self._primary_server = await asyncio.start_server(
                    self._on_primary, self.host, s.primary_port, limit=4096)
        except BaseException:
            await self.close()
            raise
        if s.unlisted_grace > 0:
            self._housekeeping = asyncio.create_task(self._close_unlisted_slots())

    async def _close_unlisted_slots(self) -> None:
        grace = self.settings.unlisted_grace
        while True:
            await asyncio.sleep(min(10.0, grace / 4))
            has_game = self.has_game
            if has_game is None:
                continue
            now = monotonic()
            for slot in list(self._slots.values()):
                try:
                    listed = has_game(slot.ip)
                except Exception:
                    LOG.exception("relay listing check failed")
                    listed = True  # fail open: never close a slot over our own error
                if listed:
                    slot.last_listed = now
                elif now - slot.last_listed > grace:
                    self._drop_slot(slot, f"no game listed from its address for {grace:g} s")

    @property
    def control_port(self) -> int:
        assert self._control_server is not None
        return int(self._control_server.sockets[0].getsockname()[1])

    def slot_port(self, number: int) -> int:
        return int(self._slot_servers[number].sockets[0].getsockname()[1])

    @property
    def slot_ports(self) -> tuple[int, int]:
        """(first, last) public slot port."""
        return self.slot_port(1), self.slot_port(self.settings.slot_count)

    @property
    def primary_port(self) -> int | None:
        if self._primary_server is None:
            return None
        return int(self._primary_server.sockets[0].getsockname()[1])

    def _servers(self) -> list:
        return [srv for srv in [self._control_server, *self._slot_servers.values(), self._primary_server]
                if srv is not None]

    async def serve_forever(self) -> None:
        await asyncio.gather(*(srv.serve_forever() for srv in self._servers()))

    async def close(self) -> None:
        if self._housekeeping is not None:
            self._housekeeping.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._housekeeping
            self._housekeeping = None
        servers = self._servers()
        for srv in servers:
            srv.close()
        for slot in list(self._slots.values()):
            self._drop_slot(slot, "relay shutting down")
        for writer in list(self._writers):
            writer.transport.abort()
        for srv in servers:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(srv.wait_closed(), 5)
        self._control_server = None
        self._primary_server = None
        self._slot_servers.clear()

    # -- what the master asks ------------------------------------------------

    def listed_address(self, ip: str) -> str:
        """The address the master lists for a game registered from ``ip``:
        the relay's public address for the primary game, the slot's placeholder
        for any other relayed game, else (no slot, or a host reachable directly)
        the IP itself."""
        slot = self._by_ip.get(ip)
        if slot is None or not slot.alive or slot.direct:
            return ip
        if self._current_primary() is slot:
            return self.settings.public_address
        return placeholder(slot.number)

    def _current_primary(self) -> Slot | None:
        """The primary slot, choosing the oldest live slot when there is none
        and the cool-down since the last primary ended has passed. A host
        reachable directly is never primary (it is listed by its own address),
        and neither is one whose first probe has not finished."""
        if self.settings.primary_port is None:
            return None
        primary = self._primary
        if primary is not None and primary.alive:
            return primary
        if monotonic() - self._primary_ended < self.settings.primary_cooldown:
            return None
        candidates = [slot for slot in self._slots.values() if slot.probed and not slot.direct]
        if not candidates:
            return None
        primary = self._primary = min(candidates, key=lambda slot: slot.serial)
        LOG.info("relay slot %d is now the primary game (port %s, listed as %s)",
                 primary.number, self.primary_port, self.settings.public_address)
        return primary

    def slot_for(self, ip: str) -> int | None:
        slot = self._by_ip.get(ip)
        return slot.number if slot is not None and slot.alive else None

    def __len__(self) -> int:
        return len(self._slots)

    # -- admission -----------------------------------------------------------

    def _admit(self, ip: str, kind: str) -> bool:
        s = self.settings
        key = (kind, ip)
        bucket = self._rates.get(key)
        if bucket is None:
            if len(self._rates) > 10000:
                self._rates.clear()
            rate = s.connect_rate_per_ip_per_minute
            bucket = self._rates[key] = TokenBucket(rate / 60.0, max(1.0, rate / 4.0))
        if (self._active_total >= s.max_connections or not bucket.consume(1)
                or self._active.get(key, 0) >= s.max_connections_per_ip):
            return False
        self._active[key] = self._active.get(key, 0) + 1
        self._active_total += 1
        return True

    def _release(self, ip: str, kind: str) -> None:
        self._active_total -= 1
        key = (kind, ip)
        left = self._active.get(key, 0) - 1
        if left > 0:
            self._active[key] = left
        else:
            self._active.pop(key, None)

    def _addr(self, ip: str) -> str:
        return ip if self.settings.log_addresses else "<address hidden>"

    # -- control port --------------------------------------------------------

    async def _on_control(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        ip = _peer_ip(writer)
        if not self._admit(ip, "control"):
            writer.transport.abort()
            return
        self._writers.add(writer)
        try:
            line = await asyncio.wait_for(_read_line(reader), self.settings.first_line_timeout)
            parts = line.split()
            if len(parts) != 5 or parts[0] != PROTOCOL or parts[1] != PROTOCOL_VERSION:
                await _send_line(writer, b"ERR bad request")
            elif parts[2] == b"HOST":
                await self._host(ip, reader, writer, parts[3], parts[4])
            elif parts[2] == b"DATA":
                await self._data(reader, writer, parts[3], parts[4])
            else:
                await _send_line(writer, b"ERR bad request")
        except (asyncio.TimeoutError, _LineError, asyncio.IncompleteReadError, ConnectionError, OSError):
            pass
        except Exception:
            LOG.exception("relay control connection failed")
        finally:
            self._release(ip, "control")
            self._writers.discard(writer)
            await _close(writer)

    async def _host(self, ip: str, reader, writer, game: bytes, port_text: bytes) -> None:
        if game != GAME:
            await _send_line(writer, b"ERR unknown game")
            return
        try:
            local_port = int(port_text)
        except ValueError:
            local_port = 0
        if not 1 <= local_port <= 65535:
            await _send_line(writer, b"ERR bad port")
            return
        old = self._by_ip.get(ip)
        if old is not None:
            # One game per public address, as the master lists one per address:
            # a new host there (often the same player restarting) takes over.
            self._drop_slot(old, "replaced by a new host from the same address")
        number = next((n for n in range(1, self.settings.slot_count + 1) if n not in self._slots), None)
        if number is None:
            LOG.warning("relay full (%d slots); host %s refused", len(self._slots), self._addr(ip))
            await _send_line(writer, b"ERR full")
            return
        token = secrets.token_hex(16)
        s = self.settings
        slot = Slot(number, ip, token, local_port, writer, TokenBucket(s.slot_byte_rate, s.slot_byte_burst),
                    serial=next(self._serials))
        self._slots[number] = slot
        self._by_ip[ip] = slot
        self._by_token[token] = slot
        self.stats["slots_opened"] += 1
        LOG.info("relay slot %d opened for host %s (%s, public port %d; %d slot(s) in use)",
                 number, self._addr(ip), placeholder(number), self.slot_port(number), len(self._slots))
        if self._should_probe(ip):
            slot.probed = False
            slot.probe_task = asyncio.create_task(self._probe_loop(slot), name=f"tankwars-relay-probe-{number}")
        bad = 0
        try:
            await _send_line(writer, b"OK %d %s" % (number, token.encode("ascii")))
            while slot.alive:
                line = await asyncio.wait_for(_read_line(reader), s.control_timeout)
                if line == b"PING":
                    await _send_line(writer, b"PONG")
                elif line == b"CLOSE":
                    break
                else:
                    bad += 1
                    if bad >= MAX_BAD_CONTROL_LINES:
                        break
        finally:
            self._drop_slot(slot, "host closed the slot")

    def _drop_slot(self, slot: Slot, why: str) -> None:
        if not slot.alive:
            return
        slot.alive = False
        self._slots.pop(slot.number, None)
        if self._by_ip.get(slot.ip) is slot:
            del self._by_ip[slot.ip]
        self._by_token.pop(slot.token, None)
        for future in slot.pending.values():
            if not future.done():
                future.set_exception(RelayError("slot closed"))
        slot.writer.close()  # ends the control handler if another task dropped the slot
        if slot.probe_task is not None and slot.probe_task is not asyncio.current_task():
            slot.probe_task.cancel()
        LOG.info("relay slot %d closed: %s", slot.number, why)
        if self._primary is slot:
            self._primary = None
            self._primary_ended = monotonic()
            LOG.info("relay has no primary game for %g s", self.settings.primary_cooldown)

    # -- direct probes -------------------------------------------------------

    def _should_probe(self, ip: str) -> bool:
        s = self.settings
        if s.probe_interval <= 0:
            return False
        try:
            address = ipaddress.ip_address(ip)
        except ValueError:
            return False
        if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
            address = address.ipv4_mapped
        # Only the host's own public address: never a private or loopback one,
        # which would point the probe at this server's own network.
        return s.probe_private_addresses or address.is_global

    async def _probe_loop(self, slot: Slot) -> None:
        """Probe the slot's host directly when the slot opens and every
        probe_interval seconds while it lives; list it by its own address while
        a Moo server answers there."""
        s = self.settings
        while slot.alive:
            try:
                direct = await probe_moo_server(slot.ip, slot.local_port, s.probe_timeout)
            except Exception:
                LOG.exception("relay slot %d: direct probe failed", slot.number)
                direct = False
            if not slot.alive:
                return
            if direct != slot.direct:
                slot.direct = direct
                if direct:
                    self.stats["direct_hosts"] += 1
                    LOG.info("relay slot %d: host answers directly on port %d; listed by its own address",
                             slot.number, slot.local_port)
                    if self._primary is slot:
                        self._primary = None
                        self._primary_ended = monotonic()
                        LOG.info("relay has no primary game for %g s", s.primary_cooldown)
                else:
                    LOG.info("relay slot %d: host no longer answers directly; listed as %s",
                             slot.number, placeholder(slot.number))
            slot.probed = True
            await asyncio.sleep(s.probe_interval)

    async def _data(self, reader, writer, token_text: bytes, conn_text: bytes) -> None:
        slot = self._by_token.get(token_text.decode("ascii", "replace"))
        try:
            conn_id = int(conn_text)
        except ValueError:
            conn_id = -1
        future = slot.pending.get(conn_id) if slot is not None else None
        if future is None or future.done():
            await _send_line(writer, b"ERR unknown connection")
            return
        try:
            first = await asyncio.wait_for(reader.read(4096), self.settings.greeting_timeout)
        except asyncio.TimeoutError:
            first = b""
        if not first or first[0] not in GREETING_TYPES:
            LOG.warning("relay slot %d: host side sent no Moo greeting; player dropped", slot.number)
            if not future.done():
                future.set_exception(RelayError("host side is not a Moo server"))
            return
        handoff = _Handoff(reader, writer, first, asyncio.Event())
        if future.done():  # the player gave up while we waited
            return
        future.set_result(handoff)
        await handoff.done.wait()  # the player's task owns the stream until the splice ends

    # -- public slot ports ---------------------------------------------------

    async def _on_player(self, number: int, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await self._serve_player(self._slots.get(number), reader, writer)

    async def _on_primary(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        """The primary port: a player with no MooRedirect joins the primary game."""
        await self._serve_player(self._current_primary(), reader, writer)

    async def _serve_player(self, slot: Slot | None, reader: asyncio.StreamReader,
                            writer: asyncio.StreamWriter) -> None:
        ip = _peer_ip(writer)
        if (slot is None or slot.players >= self.settings.max_players_per_slot
                or not self._admit(ip, "player")):
            self.stats["players_refused"] += 1
            writer.transport.abort()
            return
        self._writers.add(writer)
        conn_id = next(self._conn_ids)
        future: asyncio.Future = asyncio.get_running_loop().create_future()
        slot.pending[conn_id] = future
        slot.players += 1
        handoff: _Handoff | None = None
        try:
            slot.writer.write(b"OPEN %d\n" % conn_id)
            await asyncio.wait_for(slot.writer.drain(), self.settings.open_timeout)
            handoff = await asyncio.wait_for(future, self.settings.open_timeout)
            slot.pending.pop(conn_id, None)
            self.stats["players_joined"] += 1
            writer.write(handoff.first)
            await writer.drain()
            await self._splice(slot, reader, writer, handoff.reader, handoff.writer)
        except (asyncio.TimeoutError, RelayError, ConnectionError, OSError):
            pass
        except Exception:
            LOG.exception("relay player connection failed")
        finally:
            slot.pending.pop(conn_id, None)
            if not future.done():
                future.cancel()
            slot.players -= 1
            if handoff is not None:
                handoff.done.set()
            self._release(ip, "player")
            self._writers.discard(writer)
            await _close(writer)

    async def _splice(self, slot: Slot, a_reader, a_writer, b_reader, b_writer) -> None:
        last = [monotonic()]

        async def pump(src: asyncio.StreamReader, dst: asyncio.StreamWriter) -> None:
            while True:
                chunk = await src.read(SPLICE_READ)
                if not chunk:
                    return
                last[0] = monotonic()
                while not slot.bucket.consume(len(chunk)):
                    await asyncio.sleep(0.05)
                self.stats["bytes"] += len(chunk)
                dst.write(chunk)
                await dst.drain()

        tasks = {asyncio.create_task(pump(a_reader, b_writer)), asyncio.create_task(pump(b_reader, a_writer))}
        idle = self.settings.idle_timeout
        try:
            while True:
                done, _ = await asyncio.wait(tasks, timeout=min(30.0, idle), return_when=asyncio.FIRST_COMPLETED)
                if done or monotonic() - last[0] >= idle:
                    return
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)


# -- helpers -------------------------------------------------------------------

async def probe_moo_server(ip: str, port: int, timeout: float) -> bool:
    """True when a Moo server answers at ip:port: it accepts a connection and
    speaks first with a MooAPI greeting within ``timeout``. The connection is
    closed as soon as the first byte arrives; nothing is sent."""
    try:
        reader, writer = await asyncio.wait_for(asyncio.open_connection(ip, port), timeout)
    except (asyncio.TimeoutError, OSError):
        return False
    try:
        first = await asyncio.wait_for(reader.read(1), timeout)
    except (asyncio.TimeoutError, OSError):
        first = b""
    finally:
        await _close(writer)
    return bool(first) and first[0] in GREETING_TYPES


def _peer_ip(writer: asyncio.StreamWriter) -> str:
    peer = writer.get_extra_info("peername")
    return str(peer[0]) if peer else "?"


async def _read_line(reader: asyncio.StreamReader) -> bytes:
    try:
        line = await reader.readuntil(b"\n")
    except asyncio.LimitOverrunError as exc:
        raise _LineError("line too long") from exc
    if len(line) > MAX_LINE:
        raise _LineError("line too long")
    return line.rstrip(b"\r\n")


async def _send_line(writer: asyncio.StreamWriter, line: bytes) -> None:
    writer.write(line + b"\n")
    await writer.drain()


async def _close(writer: asyncio.StreamWriter) -> None:
    try:
        writer.close()
        await asyncio.wait_for(writer.wait_closed(), 2.0)
    except Exception:
        writer.transport.abort()
