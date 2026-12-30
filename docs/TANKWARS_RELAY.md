# Tank Wars Online hosting relay (design)

Status: **the relay side is built** in this repository: the relay
(`src/mooapi/tankwars_relay.py`), the master listing relayed games by
placeholder, the launcher options below, a Python host agent
(`src/mooapi/tankwars_relay_agent.py`) and `tests/test_tankwars_relay.py`.
**MooRedirect's side is not built yet**, and nothing has been tried with the real
game. This document describes how a player hosts a Tank Wars Online 4.96 BETA
game without forwarding a port, by tunnelling the game through kliktopia. It
touches three parts: the relay (next to the master, `docs/TANKWARS_MASTER.md`),
the master's list, and MooRedirect.

## The problem

When a player hosts, the game runs a Moo server inside itself (MooClick's *Host
server on port*, `settings.ini` `[Host] HostPort`, default 1205) and joins it at
`127.0.0.1` like any other player. The master lists the host's public IP, and a
joining player connects to that IP on **their own** `[Game] JoinPort`. For that
to work the host must forward the port on their router and allow it through the
firewall, and it cannot work at all behind carrier-grade NAT.

What the game itself tells us (frame-1 events of `TankWars BETA.exe`, and a
Ghidra reading of its `mooclick.cox`):

- **TCP only.** Every action the game uses is a *Send*; it never uses a MooClick
  *Blast* (UDP). A plain TCP tunnel carries the whole game.
- **One fixed channel, `TWOBattle`**, so one Moo server holds one game.
- **The host's game is the authority**, not a referee that can be replaced: it
  checks passwords and max players, balances teams, sends the map and its
  checksum, spawns powerups, and decides building destruction, flag captures
  and oil-barrel explosions from its own collision checks. The relay keeps all
  of that by keeping the host's game as the server; it only carries bytes.
- **MooClick's server** binds `0.0.0.0:HostPort` non-blocking (backlog 3), and
  each frame polls the listening socket with a zero-timeout `select()` and then
  `accept()`s. Any TCP connection that reaches the port, including one from
  `127.0.0.1`, is a new player to it.
- **The joining game** connects to the IP string from the server list (saved to
  `[Game] JoinServer`) on its JoinPort, in the menu and again when frame 1 starts.

## Overview

```text
 host PC                                  kliktopia                    joining PC
 ┌──────────────────────────┐            ┌──────────────────────┐     ┌─────────────────────┐
 │ TankWars BETA.exe        │            │ pymooserver           │     │ TankWars BETA.exe   │
 │  MooClick server :1205 ◄─┼─loopback─┐ │  master :5658         │     │  MooClick client    │
 │  MooRedirect host agent ─┼─control──┼►│  relay control :5659  │     │  MooRedirect rule   │
 │                          │─data─────┼►│  relay slots          │◄────┼─ 198.19.0.N:1205    │
 └──────────────────────────┘ (outgoing)│ │   :1205 + N           │     │  → kliktopia:1205+N │
                                         └──────────────────────┘     └─────────────────────┘
```

1. The host's game starts its MooClick server. MooRedirect, which already hooks
   `listen()` in MooClick, sees it and opens an **outgoing** control connection
   to the relay. The relay gives it slot *N*.
2. The host's game registers with the master as today. The master sees that the
   registering IP owns relay slot *N* and lists the game as `198.19.0.N` instead
   of the host's home IP.
3. A joining game connects to `198.19.0.N` on its JoinPort. A MooRedirect rule
   sends that connection to `kliktopia.org:1205+N`, the slot's public port
   (slot 1 is 1206).
4. The relay tells the host agent over the control connection that a player
   arrived. The agent opens an outgoing data connection to the relay and a
   loopback connection to the game's own port (`127.0.0.1:1205`), and copies
   bytes between them. To the host's MooClick server this is an ordinary new
   player.

Every connection the host makes is outgoing, so no router or firewall needs to
change on the host's side, and carrier-grade NAT does not matter. If anything in
the relay path is missing (no MooRedirect, relay down, setting off), hosting
works exactly as it does now and the master lists the real IP.

## The relay (this repository)

`mooapi/tankwars_relay.py`, run by the same pymooserver process as the master so
the two share the slot table:

```bash
pymooserver --tankwars-master-port 5658 \
            --tankwars-relay-port 5659 --tankwars-relay-slots 1206-1269
```

| Option | Default | |
|---|---|---|
| `--tankwars-relay-port` | off | the control port (agents connect here); needs `--tankwars-master-port` |
| `--tankwars-relay-slots` | `1206-1269` | public slot ports, `FIRST-LAST`, at most 254; slot *N* is port `FIRST + N - 1` and is listed as `198.19.0.N`. Must match MooRedirect's rules |
| `--tankwars-relay-max-players` | `16` | players connected through one slot at once |
| `--tankwars-relay-byte-rate` | `262144` | bytes per second one slot may carry, both directions together; `0` = no limit |
| `--tankwars-relay-unlisted-grace` | `120` | seconds a slot may go without a game listed on the master from its address before the relay closes it; `0` = never |
| `--tankwars-relay-primary-port` | off | also serve the primary relayed game on this port (use `1205`, the game's default JoinPort); see below |
| `--tankwars-relay-public-address` | none | this server's public IPv4 address, listed for the primary game; needed with the primary port |
| `--tankwars-relay-primary-cooldown` | `30` | seconds with no primary after the primary game ends |
| `--tankwars-relay-probe-interval` | `300` | probe each slot's host directly when the slot opens and this often after; a host that answers is listed by its own address (see below); `0` = never probe |

The launcher refuses relay ports that clash with another realm's TCP ports. The
other limits (timeouts, per-address connection caps and rates) are
`RelaySettings` fields with the values given below. The relay logs one line when
it starts and one per slot opened or closed, with addresses hidden.

It never parses the game's traffic past one sanity check (below); it is a
generic reverse TCP tunnel, so other MooClick games that host could use it later.

### Host agent in Python

`python -m mooapi.tankwars_relay_agent --relay kliktopia.org:5659 --local-port 1205`
does the host side described under MooRedirect below, from a separate process:
run it on the hosting PC while the game hosts. It is the reference for the
MooRedirect code and what the tests use; with it, the relay can be tried before
MooRedirect's part exists (players still need the joining rules).

### Control protocol (host agent ↔ relay, TCP 5659)

Line-based ASCII, one command per `\n`-terminated line, at most 128 bytes.

| Direction | Line | Meaning |
|---|---|---|
| agent → relay | `TWRELAY 1 HOST tankwars <local port>` | open a slot; first line of a control connection |
| relay → agent | `OK <slot> <token>` | slot number and a random 128-bit token (hex) |
| relay → agent | `ERR <reason>` | refused (full, one slot per IP already, bad version); the relay closes |
| relay → agent | `OPEN <conn id>` | a player connected to the slot's public port |
| agent → relay | `PING` / relay → agent `PONG` | every 30 s; the relay drops a control connection silent for 90 s |
| agent → relay | `CLOSE` | the game stopped hosting; the relay frees the slot |

A data connection (agent → relay, TCP 5659) starts with one line and then
carries raw bytes:

```text
TWRELAY 1 DATA <token> <conn id>
```

The relay matches it to the waiting player and splices the two sockets. A slot
dies when its control connection closes, which also happens if the game crashes
or quits.

### Public slot ports

Slot *N* (numbered from 1) listens on `FIRST + N - 1` (default 64 slots, 1206 to
1269). Every slot port listens from start-up; one with no host closes a
connection at once. A
player connecting there is held until the agent's data connection arrives (at
most 10 s), then spliced; if none arrives the player is dropped. MooAPI servers
speak first (MOTD, then the id), so the player sends nothing while waiting.

### Master integration

The master's list keeps one listing per public IP, as it does now. When it builds
the list, a listing whose IP owns a live relay slot *N* goes out as
`198.19.0.N` instead of its IP; any other listing goes out as before. The lookup
happens when the list is built, so it does not matter whether the slot or the
registration came first (the game opens its server before it registers, so the
slot is normally there first).

### Joining without MooRedirect: the primary game

With `--tankwars-relay-primary-port 1205 --tankwars-relay-public-address <IP>`,
one relayed game, the *primary*, can be joined by a plain copy of the game. The
relay also listens on 1205, the game's default JoinPort, and sends players
there to the primary game; the master lists the primary game by the given
public IPv4 address instead of a placeholder. A player clicking it in *Get
Servers* connects to `<IP>:1205` and is in, with no MooRedirect. Players who do
have the Tank Wars bundle reach it the same way (no rule matches the real
address), and every other relayed game still goes out as `198.19.0.N`.

Only one game can be primary, because the list carries no port and kliktopia
has one address. The primary is the oldest live slot. When it ends, no game is
primary for `--tankwars-relay-primary-cooldown` seconds (30): a player
clicking a list fetched while the old game was up is refused rather than put
into a different game. After that the next oldest slot becomes primary, and
the next *Get Servers* shows it by the public address. A player who joins by
typing a port (the menu's Join Port box) is unaffected.

### Port-forwarded hosts skip the relay

A host who forwards their port does not need the relay, but MooRedirect's host
mode asks for a slot whenever the game hosts. So the relay probes every new
slot's host directly: it connects from this server to the host's public
address, on the port given in the `HOST` line, and waits up to 5 seconds for the
first byte. A Moo server speaks first (MOTD `0x0A` or id `0x0C`), so a greeting
there means players can reach the host without the relay. The probe sends
nothing and closes at once; to the host's game it is a connection that leaves
without joining a channel.

When the probe succeeds the slot is marked *direct*, and the master lists the
host's own address, as for a host with no MooRedirect: players connect straight
to the host and no game traffic passes through this server. The slot stays open
as a standby, holding one of the slots and the agent's idle control connection.
Every `--tankwars-relay-probe-interval` seconds (300) the host is probed again:
if it stops answering (a router restart, a firewall change), the next *Get
Servers* lists the slot as relayed again, with no reconnect; if a relayed host
starts answering, it is listed directly.

- A slot is listed as relayed until its first probe finishes, so a list fetched
  in the first seconds of hosting shows the placeholder.
- A direct host is never the primary game, and neither is a slot whose first
  probe has not finished. A primary that starts answering directly stops being
  primary, with the usual cool-down.
- Only the address that asked for the slot is probed, on the one port it named,
  once per slot and then once per interval. Private, loopback and link-local
  addresses are never probed (`RelaySettings.probe_private_addresses` exists for
  tests), so the probe cannot be pointed at this server's own network.
- A host that hosts on a port other than the one joiners use (1205 unless they
  type another in Join Port) is judged on the port it hosts on: forwarding that
  port is what a direct join needs.

A later MooRedirect could be told `DIRECT` instead of a slot and stand down,
freeing the slot; the probe would stay the same.

`198.19.0.0/16` sits next to MooRedirect's own DNS placeholders
(`198.18.0.0/16`) in the range reserved for benchmarking, so it never belongs to
a real host.

### Limits and abuse

- **One slot per public IP**, as the master already allows one listing per IP;
  at most 64 slots (`--tankwars-relay-slots`).
- **A slot must host a game**: every few seconds the relay asks the master
  whether a fresh game is listed from the slot's address. A slot whose address
  has had none for `--tankwars-relay-unlisted-grace` seconds (120) is closed. A
  newly opened slot counts as listed, so the game has the grace to register
  (it opens its server before it registers); a short gap, such as the game's
  master connection reconnecting, is forgiven; and a game that leaves the master
  loses its slot soon after. If the check itself fails, the slot is kept. This
  stops slots being held without hosting, from one address or from many.
- **Players per slot**: 16 open spliced connections (the game's max is set by
  the host, default 10), new ones refused past that.
- **Token**: a data connection must carry its slot's token, so nobody else can
  attach to a waiting player.
- **Only Moo servers are tunnelled**: the relay checks that the first bytes the
  host side sends on each data connection are a MooAPI greeting packet (MOTD
  `0x0A` or id `0x0C`; pymooserver sends the MOTD first, and which one MooClick's
  own server sends first is still to be confirmed) and drops the connection
  otherwise. This stops the relay being a free public tunnel to some other
  service on someone's PC.
- **Rates**: per-IP connection rate limits on the control and slot ports, a byte
  rate per slot, and an idle limit per spliced connection (10 minutes; play is
  continuous).
- **Total connections**: 2048 at once across the relay, on top of the
  per-address caps (24 per address on the control port, 24 on the slot ports).
- **Lines and timeouts**: control lines are at most 128 bytes, the first line
  must arrive within 10 s, ten unknown lines close a control connection, and the
  host side must greet within 10 s.
- **Logging** hides addresses, like the rest of pymooserver.

Known gaps, not handled yet:

- **Fake games**: someone could still hold a slot by also registering a fake
  game with the master from the same address. That costs a real master
  connection per address, shows up in the list, and is bounded by one slot per
  address.
- **The greeting check is a deterrent, not a guarantee**: a program written to
  send a Moo greeting first could still tunnel other traffic through its own
  slot, within the slot's byte rate.
- The per-address rate table is cleared wholesale if it passes 10,000 addresses.

## MooRedirect

### Host agent (new code)

Enabled by a new section in the Tank Wars bundle's `MooRedirect.ini`:

```ini
[HostRelay]
Enabled=1
Host=kliktopia.org
Port=5659
```

- **Trigger**: `hooked_listen` (today it only logs) sees a successful TCP
  `listen()` from MooClick. The agent reads the bound port with
  `getsockname()`, remembers the listening socket, and starts the control
  connection on its own thread. The game thread never waits for the relay.
- **Per player**: on `OPEN <id>`, it connects to the relay with the `DATA` line
  and to `127.0.0.1:<port>`, and copies bytes both ways in one `select()` loop
  for all of the slot's connections. It calls the original Winsock functions it
  already resolves, so its own sockets never go through its hooks.
- **Only the port it saw**: the agent only ever connects to the loopback port
  MooClick listened on, never to a port the relay names, so a hostile relay
  cannot reach other services on the host's PC.
- **End**: a new `closesocket` hook (WSOCK32 ordinal 3, not hooked today) on the
  remembered listening socket sends `CLOSE` and tears the slot down. Process
  exit closes the control connection, which also frees the slot.
- **Failure**: if the relay cannot be reached, it logs once and does nothing
  more; the game hosts directly as it does now. If the relay closes a live slot
  (for example because the game dropped off the master), the agent may ask for a
  new one with a growing delay while MooClick still listens, and gives up when
  the listening socket closes.

What the host's game sees changes in one way: every relayed player connects from
`127.0.0.1`, so the IP in its kick message (`... IP: ... was kicked.`) shows
that address. Kicking still works, since it selects players by id.

### Joining side (configuration only)

The existing explicit rules already do what is needed, so the joining side needs
no new code: 64 generated rules in the bundle's `MooRedirect.ini`,

```ini
[Rule201]
Enabled=1
SourceHost=198.19.0.1
SourcePort=*
Protocol=TCP
TargetHost=kliktopia.org
TargetPort=1206
; ... through [Rule264], 198.19.0.64 -> 1269
```

Rules apply with `RedirectAll=0`, and the Tank Wars bundle should keep the
catch-all off, because directly hosted games still use real IPs. A player
without MooRedirect cannot join a relayed game other than the primary one
(above): the connection to `198.19.0.N` goes nowhere and the game reports its
usual connection timeout.

### Later: hand players straight to the game (option)

Instead of the loopback copy, the agent could return the relay data socket from
a hooked `accept()`, with the joining player's real address in `addr`. That
removes the copy loop and keeps real IPs in the host's log and kick message, but
MooClick only calls `accept()` after a zero-timeout `select()` says the
listening socket is readable, so MooRedirect would also have to hook `select()`
(WSOCK32 ordinal 18) and fake readability. Worth doing only if the loopback
version shows a real cost.

## Alternatives considered

- **Port forwarding by UPnP** from MooRedirect: small, but fails behind
  carrier-grade NAT and on routers with UPnP off.
- **A dedicated server in Python**: the host's game decides building
  destruction from shot and explosion collisions, flag captures from flag
  positions, and barrel explosions from collisions, so a server would have to
  re-create that simulation closely enough to agree with every player's screen.
  A deathmatch-only server (no buildings or flags) is smaller but still needs
  the map decryption and checksum, map rotation and powerups, and serves one
  game per port.
- **Ready-made tunnels** (frp, bore, ngrok): the same idea, but each host would
  have to install and configure a separate program; doing it in MooRedirect is
  what makes it automatic.
- **One public port with a slot preamble** instead of a port per slot: avoids
  opening a range, but the joining game's MooClick connects non-blocking and the
  server speaks first, so MooRedirect would have to block the game thread to
  write the preamble before MooClick's first read. A port range needs no code on
  the joining side.

## Testing

- **Relay and master** (here, no game needed; built): `tests/test_tankwars_relay.py`
  runs the Python host agent against a real pymooserver Moo server standing in
  for the hosting game, with the hand-built MooClick client from
  `tests/test_tankwars.py`: a host opens a slot and registers, the list shows
  `198.19.0.1`, two players join through the slot port and reach the host's
  server; the real address is listed without a slot; a slot dies with its
  control connection and its port then closes at once; a non-Moo host side, a
  wrong token, bad control lines, a host that never answers, a full slot, a full
  relay and a second host from the same address (which takes over) are all
  handled; a slot with no listed game is closed after the grace while a listed
  one is kept and a short gap is forgiven; and the launcher runs the relay,
  keeps a registered host's slot past the grace and closes it once the game
  leaves the master, and refuses clashing ports or a relay without a master.
- **MooRedirect**: its fake host and fake COX harnesses (`tests/runtime/`) for
  the listen trigger, the copy loop, the `closesocket` hook and the
  only-the-port-it-saw rule; the generated joining rules checked by the existing
  rule tests.
- **Real game** (needs the user; the agent never launches games): one PC can do
  it, since the joining copy goes out to kliktopia and back. Host in one copy,
  join from a second copy through Get Servers, play a round of each gametype.
  `tools/tankwars_probe.py` gains a `--relay` check for the slot port.

## Rollout

1. Relay and master listing in pymooserver-tankwars, off unless
   `--tankwars-relay-port` is given; tests. **Done.**
2. MooRedirect host agent, `closesocket` hook and generated rules; a Tank Wars
   bundle with `[HostRelay] Enabled=1`, the rules and the catch-all off.
3. On kliktopia: open TCP 5659 and 1206-1269 (and 1205 for the primary game),
   start pymooserver with the relay flags.
4. In-game test by the user, then publish the bundle.

## Open questions

- **Ports**: can kliktopia open a 64-port range, and are 1206-1269 (and 1205 for
  the primary game) free there?
- **Bandwidth**: Tank Wars traffic is small (positions as channel text), but it
  has not been measured; the per-slot byte rate should be set from a real game.
- **Windows Firewall on the host**: MooClick still binds `0.0.0.0`, so Windows
  may still ask once. Cancelling it is fine, since relayed players arrive over
  loopback.
- **LAN parties**: players on the same network as the host are relayed through
  kliktopia too. They can still use the game's *Connect to IP* box to join
  directly.
