"""Tank Wars Online master server (game-server list) as a MooAPI application.

Replaces Kliktopia's Jamagic master (``TWOServer_v2``) for Tank Wars Online
4.96 BETA. The game reads the master's address from ``settings.ini``
(``[MasterServer] ServerIP=kliktopia.org``, ``Port=5658``) and talks to it with
MooClick over MooAPI TCP:

* ``4.96;BETA`` on any subchannel -> ``2;Version OK!`` on subchannel 0;
* ``1`` -> the server count on subchannel 4, then one ``<i>;<ip>;<details>``
  line per listed game server on subchannel 5;
* anything on subchannel 12 or 13 -> register or update the sender's game.

MooClick sends text as raw bytes with no terminator and NUL-terminates what it
receives, so every reply is plain text, the count included.
``docs/TANKWARS_MASTER.md`` has the protocol and the differences from the
original.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Callable

from .app import MooApplication
from .codec.primitives import CodecLimits
from .config import ServerConfig
from .limits import TokenBucket

if TYPE_CHECKING:
    from .server import Client, MooServer

LOG = logging.getLogger("mooapi.tankwars")

DEFAULT_PORT = 5658
DEFAULT_MOTD = "Kliktopia's Tank Wars Online Server List"
DEFAULT_VERSIONS = (b"4.96;BETA",)
DEFAULT_STALE_AFTER = 100.0
DEFAULT_MAX_SERVERS = 64

SUB_VERSION_REPLY = 0
SUB_LIST_COUNT = 4
SUB_LIST_LINE = 5
SUB_REGISTER = (12, 13)

LIST_REQUEST = b"1"
VERSION_OK = b"2;Version OK!"

# A registration is the eight fields Tank Wars Online 4.96 sends on subchannel
# 12 (first announce) and 13 (periodic update), joined with ";":
#   name;password;players;max_players;gametype;map_name;map_file;<number>
# The last field is another of the host's global values that the list never shows.
# The host sends its password as typed, so a password may itself hold ";"; the
# six fields after it never do, and are read from the right (parse_registration).
REGISTRATION_FIELDS = 8
TRAILING_FIELDS = 6
FIELD_NAME = 0
FIELD_PASSWORD = 1
FIELD_PLAYERS = 2
FIELD_MAX_PLAYERS = 3
FIELD_GAMETYPE = 4
FIELD_MAP_NAME = 5
FIELD_MAP_FILE = 6
FIELD_LAST = 7
NUMERIC_FIELDS = (FIELD_PLAYERS, FIELD_MAX_PLAYERS, FIELD_GAMETYPE, FIELD_LAST)
# No limit of its own for the password: it never reaches the list (PASSWORD_MASK).
MAX_FIELD_LENGTHS = {FIELD_NAME: 64, FIELD_MAP_NAME: 64, FIELD_MAP_FILE: 128}
MAX_REGISTRATION_BYTES = 512

# Shown instead of a real password. The client only tests the field against " "
# to draw its "P" marker, and the host itself checks the password on join.
PASSWORD_MASK = "*"
# What the game itself uses for "no password" (its join box turns "" into " ").
NO_PASSWORD = " "


class RegistrationError(ValueError):
    """A registration message the master refuses."""


def _is_number(text: str) -> bool:
    stripped = text.strip()
    if stripped.startswith("-"):
        stripped = stripped[1:]
    return stripped.isdigit() and len(stripped) <= 5


def _basename(path: str) -> str:
    """A map file's own name: the host may send its full local path."""
    return path.replace("\\", "/").rsplit("/", 1)[-1]


def parse_registration(data: bytes, *, max_bytes: int = MAX_REGISTRATION_BYTES) -> str:
    """Return the cleaned ``details`` text for a registration, or raise.

    The details are what follows ``<index>;<ip>;`` in a list line. The password
    is masked and the map file is cut to its base name, so neither a password
    nor a host's local path reaches other players. A password holding ";" is
    taken whole: the six fields after it are read from the right, and everything
    between the game name and them is the password. No password, "" or " ",
    goes out as " ".
    """
    if len(data) > max_bytes:
        raise RegistrationError(f"registration is {len(data)} bytes (limit {max_bytes})")
    if any(b < 0x20 or b == 0x7F for b in data):
        raise RegistrationError("registration contains control bytes")
    parts = data.decode("latin-1").split(";")
    if len(parts) < REGISTRATION_FIELDS:
        raise RegistrationError(
            f"registration has {len(parts)} fields (expected {REGISTRATION_FIELDS})"
        )
    head = parts[:-TRAILING_FIELDS]
    fields = [head[0], ";".join(head[1:]), *parts[-TRAILING_FIELDS:]]
    for index in NUMERIC_FIELDS:
        if not _is_number(fields[index]):
            raise RegistrationError(f"field {index + 1} is not a number")
    fields[FIELD_MAP_FILE] = _basename(fields[FIELD_MAP_FILE])
    for index, limit in MAX_FIELD_LENGTHS.items():
        if len(fields[index]) > limit:
            raise RegistrationError(f"field {index + 1} is longer than {limit}")
    if not fields[FIELD_NAME].strip():
        raise RegistrationError("game name is empty")
    fields[FIELD_PASSWORD] = NO_PASSWORD if fields[FIELD_PASSWORD] in ("", " ") else PASSWORD_MASK
    return ";".join(fields)


@dataclass(slots=True)
class Listing:
    ip: str
    details: str
    connection_id: int
    updated: float


class ServerRegistry:
    """Listed game servers, one per public IP, as the original master kept them.

    The game joins a listed server by IP and the player's own JoinPort, so a
    second server behind the same IP could never be reached through the list.
    """

    def __init__(
        self,
        *,
        stale_after: float = DEFAULT_STALE_AFTER,
        max_servers: int = DEFAULT_MAX_SERVERS,
        clock: Callable[[], float] = time.monotonic,
        address_for: Callable[[str], str] | None = None,
    ) -> None:
        if stale_after <= 0:
            raise ValueError("stale_after must be positive")
        if max_servers <= 0:
            raise ValueError("max_servers must be positive")
        self.stale_after = stale_after
        self.max_servers = max_servers
        self._clock = clock
        # The address listed for a registering IP: the hosting relay's
        # placeholder when that IP holds a relay slot (TankWarsRelay.listed_address),
        # else the IP itself. Asked when the list is built, so it does not
        # matter whether the slot or the registration came first.
        self.address_for = address_for
        self._by_ip: dict[str, Listing] = {}

    def __len__(self) -> int:
        return len(self._by_ip)

    def listings(self) -> tuple[Listing, ...]:
        return tuple(self._by_ip.values())

    def has_listing(self, ip: str) -> bool:
        """Whether a fresh (not stale) game is listed for ``ip``."""
        listing = self._by_ip.get(ip)
        return listing is not None and listing.updated >= self._clock() - self.stale_after

    def register(self, ip: str, connection_id: int, details: str) -> str:
        """Add or update the listing for ``ip``; returns "added", "updated" or "full"."""
        now = self._clock()
        listing = self._by_ip.get(ip)
        if listing is not None:
            listing.details = details
            listing.connection_id = connection_id
            listing.updated = now
            return "updated"
        self.prune()
        if len(self._by_ip) >= self.max_servers:
            return "full"
        self._by_ip[ip] = Listing(ip, details, connection_id, now)
        return "added"

    def drop_connection(self, connection_id: int) -> list[str]:
        """Remove the listings that connection owns (its game left the master)."""
        gone = [ip for ip, item in self._by_ip.items() if item.connection_id == connection_id]
        for ip in gone:
            del self._by_ip[ip]
        return gone

    def prune(self) -> list[str]:
        """Remove listings not updated within ``stale_after`` seconds."""
        cutoff = self._clock() - self.stale_after
        gone = [ip for ip, item in self._by_ip.items() if item.updated < cutoff]
        for ip in gone:
            del self._by_ip[ip]
        return gone

    def lines(self) -> list[bytes]:
        """The list reply's lines, ``<index>;<address>;<details>``, after pruning."""
        self.prune()
        address = self.address_for or (lambda ip: ip)
        return [
            f"{index};{address(item.ip)};{item.details}".encode("latin-1")
            for index, item in enumerate(self._by_ip.values())
        ]


class _Budget:
    """Per-connection message budgets."""

    __slots__ = ("lists", "registrations", "other", "invalid")

    def __init__(self, app: "TankWarsMasterApplication") -> None:
        self.lists = TokenBucket(app.list_rate, app.list_burst)
        self.registrations = TokenBucket(app.register_rate, app.register_burst)
        self.other = TokenBucket(app.other_rate, app.other_burst)
        self.invalid = 0


class TankWarsMasterApplication(MooApplication):
    """Answers version checks and server-list requests; keeps the list."""

    def __init__(
        self,
        registry: ServerRegistry | None = None,
        *,
        versions: tuple[bytes, ...] = DEFAULT_VERSIONS,
        list_rate: float = 1.0,
        list_burst: float = 5.0,
        register_rate: float = 0.5,
        register_burst: float = 4.0,
        other_rate: float = 2.0,
        other_burst: float = 10.0,
        max_invalid: int = 20,
        max_registration_bytes: int = MAX_REGISTRATION_BYTES,
        log_addresses: bool = False,
    ) -> None:
        # Not ``registry or ...``: an empty registry has len 0 and is falsy.
        self.registry = registry if registry is not None else ServerRegistry()
        self.versions = frozenset(versions)
        self.list_rate = list_rate
        self.list_burst = list_burst
        self.register_rate = register_rate
        self.register_burst = register_burst
        self.other_rate = other_rate
        self.other_burst = other_burst
        self.max_invalid = max_invalid
        self.max_registration_bytes = max_registration_bytes
        self.log_addresses = log_addresses
        self.runtime: MooServer | None = None
        self._budgets: dict[int, _Budget] = {}

    # -- lifecycle ---------------------------------------------------------

    def bind(self, server: "MooServer") -> None:
        self.runtime = server
        # The master is a directory, not a relay: no client ever joins a
        # session on it, so refuse every join before the Hub acts on it.
        server.hub.set_join_admission(lambda connection_id, name: False)

    def on_disconnect(self, client: "Client") -> None:
        self._budgets.pop(client.id, None)
        for ip in self.registry.drop_connection(client.id):
            LOG.info("game server %s left the list (master connection closed)", self._addr(ip))

    # -- messages ----------------------------------------------------------

    def on_udp_server_message(self, client: "Client", subchannel: int, data: bytes) -> None:
        # The client talks to the master over TCP only; unreliable datagrams
        # are never a registration or a request.
        return None

    async def on_server_message(self, client: "Client", subchannel: int, data: bytes) -> None:
        budget = self._budgets.get(client.id)
        if budget is None:
            budget = self._budgets[client.id] = _Budget(self)
        text = bytes(data).rstrip(b"\x00")

        if subchannel in SUB_REGISTER:
            if budget.registrations.consume(1):
                await self._register(client, budget, text)
            return

        if text in self.versions:
            if budget.other.consume(1):
                await client.send(VERSION_OK, subchannel=SUB_VERSION_REPLY)
            return

        if text == LIST_REQUEST:
            if budget.lists.consume(1):
                await self._send_list(client)
            return

        # The original answered nothing else (an unknown version included).
        if budget.other.consume(1):
            await self._invalid(client, budget, f"unknown message on subchannel {subchannel}")
        else:
            await self._invalid(client, budget, "message flood")

    async def _register(self, client: "Client", budget: _Budget, text: bytes) -> None:
        try:
            details = parse_registration(text, max_bytes=self.max_registration_bytes)
        except RegistrationError as error:
            await self._invalid(client, budget, f"registration refused: {error}")
            return
        ip = client.peer_ip.decode("latin-1")
        result = self.registry.register(ip, client.id, details)
        if result == "added":
            LOG.info(
                "game server %s listed: %s (%d listed)",
                self._addr(ip), details.split(";", 1)[0], len(self.registry),
            )
        elif result == "full":
            LOG.warning("list full (%d); game server %s not listed", len(self.registry), self._addr(ip))

    async def _send_list(self, client: "Client") -> None:
        lines = self.registry.lines()
        await client.send(str(len(lines)).encode("ascii"), subchannel=SUB_LIST_COUNT)
        for line in lines:
            await client.send(line, subchannel=SUB_LIST_LINE)

    async def _invalid(self, client: "Client", budget: _Budget, why: str) -> None:
        budget.invalid += 1
        if budget.invalid == 1:
            LOG.info("tankwars connection %d: %s", client.id, why)
        if budget.invalid >= self.max_invalid:
            LOG.warning("tankwars connection %d closed after %d invalid messages", client.id, budget.invalid)
            await client.disconnect("too many invalid messages")

    def _addr(self, ip: str) -> str:
        return ip if self.log_addresses else "<address hidden>"


def tankwars_master_config(
    *,
    motd: bytes = DEFAULT_MOTD.encode("latin-1"),
    max_connections: int = 256,
    max_connections_per_ip: int = 8,
    connect_rate_per_ip_per_minute: float = 10.0,
    identification_timeout: float = 10.0,
    idle_timeout: float = 0.0,
    log_peer_addresses: bool = False,
) -> ServerConfig:
    """A ServerConfig sized for the master: short text messages, no profiles.

    Every message the game sends the master is a short line of text, and the
    longest reply is the list (``max_servers`` lines of at most ~350 bytes).
    """
    return ServerConfig(
        motd=motd,
        codec=CodecLimits(max_message_bytes=1024, max_recv_buffer=16 * 1024),
        tcp_read_size=4096,
        max_send_queue=256 * 1024,
        packet_rate=50.0,
        packet_burst=100.0,
        byte_rate=16 * 1024.0,
        byte_burst=64 * 1024.0,
        ini_enabled=False,  # no server-side profiles: nothing is written to disk
        max_connections=max_connections,
        max_connections_per_ip=max_connections_per_ip,
        connect_rate_per_ip_per_minute=connect_rate_per_ip_per_minute,
        connect_burst_per_ip=max(1.0, connect_rate_per_ip_per_minute),
        max_sessions=1,  # joins are refused anyway (TankWarsMasterApplication.bind)
        max_sessions_per_connection=1,
        max_members_per_session=1,
        identification_timeout=identification_timeout,
        idle_timeout=idle_timeout,
        log_peer_addresses=log_peer_addresses,
    )
