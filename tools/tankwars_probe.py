"""Probe a Tank Wars Online master server the way the game's menu talks to it.

Standard library only; run it from any PC that can reach the master:

    py -3 tools/tankwars_probe.py kliktopia.org
    py -3 tools/tankwars_probe.py kliktopia.org --rounds 5 --register

It connects like MooClick (MOTD and id from the server, then the client's
hello), sends the version check ``4.96;BETA`` on subchannel 0, then asks for
the server list (``1`` on subchannel 4) every ``--every`` seconds, as the Get
Servers button does. Every packet is printed with its arrival time. A list
round passes when the count on subchannel 4 is followed by exactly that many
lines on subchannel 5: that is the only way the game re-enables its Get
Servers button.

It also flags what MooClick 1.23 (the game's mooclick.cox) cannot read:

* a packet type outside 1, 5, 6, 7, 8, 10, 11, 12 -- MooClick never removes it
  from its buffer, so every later message is stuck behind it;
* a message with no text -- MooClick waits for it forever, the same jam.

``--register`` also opens a second connection that lists a test game named
``PROBE - ignore`` for a few seconds, the way a hosting game does (subchannel
12), checks it shows in the list, then closes it and checks it is gone.
Other players can see it while it is listed.
"""

from __future__ import annotations

import argparse
import socket
import struct
import sys
import time

MOOCLICK_TYPES = {1, 5, 6, 7, 8, 10, 11, 12}
START = time.monotonic()


def stamp() -> str:
    return f"{time.monotonic() - START:7.2f}s"


def blob(data: bytes) -> bytes:
    return struct.pack("<I", len(data)) + data


class Conn:
    def __init__(self, host: str, port: int, name: bytes, label: str) -> None:
        self.label = label
        self.sock = socket.create_connection((host, port), timeout=10)
        self.sock.settimeout(0.2)
        self.buffer = b""
        self.problems: list[str] = []
        print(f"{stamp()} [{label}] TCP connected to {host}:{port}")
        greeting = self.packets(2, 10.0)
        kinds = [p[0] for p in greeting]
        if kinds != [10, 12]:
            self.problems.append(f"greeting was packet types {kinds}, expected MOTD (10) then id (12)")
        self.sock.sendall(b"\x0c\x03\x00" + blob(name))
        print(f"{stamp()} [{label}] sent hello {name!r}")

    def say(self, subchannel: int, text: bytes) -> None:
        self.sock.sendall(b"\x02" + struct.pack("<H", subchannel) + blob(text))
        print(f"{stamp()} [{self.label}] sent {text!r} on subchannel {subchannel}")

    def _one(self):
        data = self.buffer
        if not data:
            return None
        kind = data[0]

        def string_at(offset):
            if len(data) < offset + 4:
                return None
            n = struct.unpack_from("<I", data, offset)[0]
            if len(data) < offset + 4 + n:
                return None
            return data[offset + 4:offset + 4 + n], offset + 4 + n

        if kind == 0x01:
            if len(data) < 15:
                return None
            sub, chan, sender = struct.unpack_from("<HII", data, 1)
            got = string_at(11)
            if not got:
                return None
            text, end = got
            return (1, sub, chan, sender, text), end
        if kind == 0x0A:
            got = string_at(1)
            return got and ((10, got[0]), got[1])
        if kind == 0x0C:
            return ((12, data[1:7]), 7) if len(data) >= 7 else None
        # Anything else: show the rest raw; MooClick may not be able to read it.
        return (kind, data), len(data)

    def packets(self, count: int, timeout: float) -> list[tuple]:
        out: list[tuple] = []
        deadline = time.monotonic() + timeout
        while len(out) < count:
            parsed = self._one()
            if parsed:
                packet, end = parsed
                self.buffer = self.buffer[end:]
                self._show(packet)
                out.append(packet)
                continue
            if time.monotonic() >= deadline:
                break
            try:
                chunk = self.sock.recv(65536)
            except socket.timeout:
                continue
            except OSError as exc:
                print(f"{stamp()} [{self.label}] connection error: {exc}")
                break
            if not chunk:
                print(f"{stamp()} [{self.label}] the server closed the connection")
                self.problems.append("the server closed the connection")
                break
            self.buffer += chunk
        return out

    def _show(self, packet: tuple) -> None:
        kind = packet[0]
        if kind == 1:
            _, sub, chan, sender, text = packet
            print(f"{stamp()} [{self.label}]   <- sub {sub:2d}: {text!r}" + (
                f" (channel {chan}, sender {sender})" if chan or sender else ""))
            if not text:
                self.problems.append(f"empty message on subchannel {sub}: MooClick would jam on it")
        elif kind == 10:
            print(f"{stamp()} [{self.label}]   <- MOTD {packet[1]!r}")
        elif kind == 12:
            print(f"{stamp()} [{self.label}]   <- id {packet[1].hex()}")
        else:
            print(f"{stamp()} [{self.label}]   <- packet type {kind}: {packet[1][:64].hex()}")
            if kind not in MOOCLICK_TYPES:
                self.problems.append(f"packet type {kind}: MooClick cannot read it and would jam")

    def close(self) -> None:
        self.sock.close()
        print(f"{stamp()} [{self.label}] closed")


def list_round(conn: Conn, wait: float) -> tuple[bool, list[bytes]]:
    conn.say(4, b"1")
    got = [p for p in conn.packets(1, wait) if p[0] == 1]
    if not got:
        print(f"{stamp()} FAIL: no count within {wait:.0f}s (the game would stay on 'Requesting server list')")
        return False, []
    _, sub, _, _, text = got[0]
    if sub != 4:
        print(f"{stamp()} FAIL: first reply on subchannel {sub}, not 4")
        return False, []
    try:
        count = int(text.strip(b"\0 ") or b"x")
    except ValueError:
        print(f"{stamp()} FAIL: count {text!r} is not a number (the game reads it with Val)")
        return False, []
    lines = [p for p in conn.packets(count, wait) if p[0] == 1] if count else []
    texts = [p[4] for p in lines if p[1] == 5]
    if len(texts) != count or len(lines) != count:
        print(f"{stamp()} FAIL: count said {count}, got {len(texts)} lines on subchannel 5 "
              "(the game's Get Servers button would stay greyed out)")
        return False, texts
    print(f"{stamp()} OK: {count} game(s) listed")
    return True, texts


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("host", nargs="?", default="kliktopia.org")
    ap.add_argument("--port", type=int, default=5658)
    ap.add_argument("--version-text", default="4.96;BETA")
    ap.add_argument("--rounds", type=int, default=3, help="list requests to make (default 3)")
    ap.add_argument("--every", type=float, default=6.0, help="seconds between list requests (default 6)")
    ap.add_argument("--wait", type=float, default=8.0, help="seconds to wait for each reply (default 8)")
    ap.add_argument("--register", action="store_true", help="also list a test game for a few seconds")
    args = ap.parse_args()

    try:
        menu = Conn(args.host, args.port, b"Kliktopian", "menu")
    except OSError as exc:
        print(f"FAIL: cannot connect to {args.host}:{args.port}: {exc}")
        print("(a local firewall blocking Python gives this too; the game would show "
              "'Master server not responding')")
        return 2
    ok = True
    menu.say(0, args.version_text.encode("latin-1"))
    reply = [p for p in menu.packets(1, args.wait) if p[0] == 1]
    if not reply or not reply[0][4].startswith(b"2"):
        print(f"{stamp()} FAIL: no '2;...' version reply (the game would never enable its server list)")
        ok = False

    for index in range(args.rounds):
        if index:
            time.sleep(args.every)
        passed, _ = list_round(menu, args.wait)
        ok &= passed

    if args.register:
        host = Conn(args.host, args.port, b"Kliktopian", "host")
        host.say(12, b"PROBE - ignore; ;1;8;1;Probe;probe.map;0")
        time.sleep(1.0)
        passed, texts = list_round(menu, args.wait)
        listed = any(b"PROBE - ignore" in t for t in texts)
        print(f"{stamp()} {'OK' if listed else 'FAIL'}: test game {'is' if listed else 'is not'} listed")
        ok &= passed and listed
        host.close()
        time.sleep(1.5)
        passed, texts = list_round(menu, args.wait)
        gone = not any(b"PROBE - ignore" in t for t in texts)
        print(f"{stamp()} {'OK' if gone else 'FAIL'}: test game {'removed' if gone else 'still listed'} after its connection closed")
        ok &= passed and gone
        ok &= not host.problems
        for problem in host.problems:
            print(f"PROBLEM [host]: {problem}")

    for problem in menu.problems:
        print(f"PROBLEM [menu]: {problem}")
    ok &= not menu.problems
    menu.close()
    print("RESULT:", "every check passed" if ok else "something failed (see FAIL/PROBLEM lines)")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
