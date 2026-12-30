# Tank Wars Online master server

`pymooserver --tankwars-master-port 5658` adds a MooAPI realm that replaces
Kliktopia's Jamagic master server (`TWOServer_v2`) for **Tank Wars Online 4.96
BETA**: the list a player sees on *Get Servers*. The game needs no change; its
`settings.ini` already points at `kliktopia.org` port `5658`. The code is
`src/mooapi/tankwars.py`; the tests are `tests/test_tankwars.py`.

## Running it

```bash
pymooserver --tankwars-master-port 5658
```

| Option | Default | |
|---|---|---|
| `--tankwars-master-port` | off | TCP port; the game expects `5658`. Repeatable |
| `--tankwars-motd` | `Kliktopia's Tank Wars Online Server List` | shown above the list |
| `--tankwars-accept-version` | `4.96;BETA` | client version text answered with `2;Version OK!`; repeatable |
| `--tankwars-stale-after` | `100` | seconds before a silent game drops off the list |
| `--tankwars-max-servers` | `64` | games listed at once |

Open TCP 5658 in the firewall; the realm opens no UDP port. It shows in the
realm status log as `MooAPI TCP 5658`, is covered by the watchdog and orderly
shutdown, and has no profile folder or backups: the list lives in memory. A
restart empties it, and a game hosted before the restart does not come back
(when its master connection drops the game stops announcing and says "Game
removed from list"), so it has to be hosted again.

With `--tankwars-relay-port`, a game whose host holds a slot on the hosting
relay is listed at the slot's placeholder address `198.19.0.<slot>` instead
of the host's IP; see `docs/TANKWARS_RELAY.md`.

Tank Wars Online needs no MooRedirect, since its master address is already
`kliktopia.org`. Do not ship MooRedirect with `RedirectAll=1` in its folder:
players host games themselves on port 1205, and the catch-all would send every
join to the Moo server instead of to the host.

## Protocol (4.96 BETA)

Sources: Kliktopia's Jamagic master `TWOServer_v2_Jamagic.js`, and the 4.96 BETA
client's own events (`TankWars BETA.exe`, MooClick object), read with the
KlikBack event renderer. The MooClick wire details come from a Ghidra reading of
the game's own `mooclick.cox`.

### Transport

The master is a MooAPI server (MooClick talks MooAPI 1.23). The game reads where
it is from `settings.ini`:

```ini
[MasterServer]
Port=5658
ServerIP=kliktopia.org
```

All traffic is MooAPI packet `0x02` (message to server) from the client and
`0x01` (message from server: channel 0, sender 0) back, over TCP. UDP is not
used. No client joins a session (channel) on the master.

**Text on the wire.** MooClick's *Send text to server* sends the string's bytes
with no terminator (`strlen`, not `strlen + 1`) and no type byte. Its *message
text* expression copies the received length and adds a NUL. So every message
is raw text, and the server list count is sent as decimal text, which the
client reads with `Val()`.

### Two kinds of client connection

| Connection name (MooClick) | Who | Sends |
|---|---|---|
| `MasterClient` | a player in the menu | version check, list requests |
| `Server` | a player hosting a game | registration, then updates |

#### Version check

Client, on connect: `4.96;BETA` on subchannel 0.

Master: `2;Version OK!` on subchannel 0. The client reacts to a subchannel-0
message by its first character:

| First char | Client does |
|---|---|
| `0` | ends the application |
| `1` | "New version available. You should update"; the text after the first two characters is the new version |
| `2` | "Your version is up to date" |
| `3` | "You must update your version to play"; turns off the Get Servers button |

The original master answers only the exact text `4.96;BETA` and ignores any
other version.

#### Server list

Client: `1` on subchannel 4 (the *Get Servers* button; disabled for five timer
ticks after each request).

Master:

1. the number of listed servers, as text, on subchannel 4;
2. one line per server on subchannel 5: `<index>;<ip>;<registration fields>`.

The client splits each line on `;`. Elements (1-based, as the String Parser
counts):

| Element | Content | Shown as |
|---:|---|---|
| 1 | index | - |
| 2 | game server IP | hidden list; used to connect, with the player's own `JoinPort` |
| 3 | game name | name |
| 4 | password | `P` marker unless the field is `" "` |
| 5 | players | `players/max` |
| 6 | max players | |
| 7 | gametype 1-4 | `AVA`, `TVT`, `BTB`, `CTF` |
| 8 | map name | `MAP:` |
| 9 | map file | not shown |
| 10 | a host global value | not shown |

The joining client never reads the password from the list: it sends the
password the player typed to the host on subchannel 1, and the host answers `P`
when it is wrong ("Password incorrect"). The list's field only draws the `P`
marker, which the client shows for anything but `" "`; its join box itself turns
an empty password into `" "`.

#### Registration

A hosting game connects as `Server` and sends, on subchannel 12 once and then on
subchannel 13 on a timer:

```text
<game name>;<password>;<players>;<max players>;<gametype>;<map name>;<map file>;<number>
```

The host joins the fields with `;` and sends its game name and password as typed
(`settings.ini` `[Host] Session` and `Password`), so either may itself hold `;`.
The six fields after the password never do: numbers, and map names from the
game's own files. This master reads those six from the right and takes
everything between the first field and them as the password, so a password with
`;` is listed (masked) instead of refused. A `;` in the game name cannot be told
apart: the name is cut there and the rest is taken as the password.

The original master stores `<sender IP>;<message>` keyed by the sender's IP,
updates the entry on every message from that IP, and drops entries not updated
for 100 seconds when someone asks for the list. When the host's master
connection closes, the game prints "Disconnected from Master Server. Game
removed from list."

## Differences from the Jamagic original

| | Original (Jamagic) | This server |
|---|---|---|
| Registration check | none; any text on 12/13 is listed | the 8 fields (a password may hold `;`), numbers where the game sends numbers, no control bytes, at most 512 bytes, name not empty and at most 64 characters |
| Password in the list | sent to every player in clear | replaced by `*` (the `P` marker still shows); no password (`""` or `" "`) is sent as `" "`, so no `P` |
| Map file | as sent, possibly a full local path | cut to its file name |
| Host disconnects | listed until 100 s stale | removed at once, as the game's message says |
| Stale entries | pruned on a list request; the loop skips the entry after a removed one | pruned on every request and registration, all of them |
| List size | 99-slot arrays, shifted only to slot 95 | `--max-servers` (64), new servers refused when full |
| Rate limits | none | per connection: list requests, registrations and other messages; 20 invalid messages close the connection |
| Transport | Jamagic defaults | 1 KB messages, 16 KB receive buffer, lower packet and byte rates, 256 connections, 8 per address |
| Sessions | open | every join refused |
| Server-side profiles | n/a | disabled (nothing is written to disk) |
