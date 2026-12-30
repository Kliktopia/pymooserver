"""Host side of the Tank Wars hosting relay (:mod:`mooapi.tankwars_relay`).

The reference for what MooRedirect's host mode does, and a way to host through
the relay before that exists: run it on the hosting PC while the game hosts.

    python -m mooapi.tankwars_relay_agent --relay kliktopia.org:5659 --local-port 1205

It opens an outgoing control connection to the relay and gets a slot. For each
player the relay announces (``OPEN <id>``) it connects to the game's own server
at ``127.0.0.1:<local port>`` and opens a data connection to the relay, then
copies bytes both ways. It only ever connects to the local port it was given,
never to one the relay names. Standard library only.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import logging
import sys

LOG = logging.getLogger("mooapi.tankwars.relay_agent")

PING_INTERVAL = 30.0
READ = 16 * 1024


class AgentError(Exception):
    """The relay refused the agent, or the control connection ended."""


class HostAgent:
    def __init__(
        self,
        relay_host: str,
        relay_port: int,
        local_port: int,
        *,
        local_host: str = "127.0.0.1",
        ping_interval: float = PING_INTERVAL,
        game: str = "tankwars",
    ) -> None:
        self.relay_host = relay_host
        self.relay_port = relay_port
        self.local_host = local_host
        self.local_port = local_port
        self.ping_interval = ping_interval
        self.game = game
        self.slot: int | None = None
        self.token: str | None = None
        self.ready = asyncio.Event()
        self._writer: asyncio.StreamWriter | None = None
        self._tasks: set[asyncio.Task] = set()

    @property
    def placeholder(self) -> str | None:
        return None if self.slot is None else f"198.19.0.{self.slot}"

    async def run(self) -> None:
        """Hold a slot until the relay or :meth:`close` ends it; raises AgentError if refused."""
        reader, writer = await asyncio.open_connection(self.relay_host, self.relay_port)
        self._writer = writer
        try:
            writer.write(f"TWRELAY 1 HOST {self.game} {self.local_port}\n".encode("ascii"))
            await writer.drain()
            reply = (await asyncio.wait_for(reader.readline(), 15)).strip().split()
            if len(reply) != 3 or reply[0] != b"OK":
                raise AgentError("relay refused: " + b" ".join(reply).decode("ascii", "replace"))
            self.slot, self.token = int(reply[1]), reply[2].decode("ascii")
            LOG.info("relay slot %d (players join %s)", self.slot, self.placeholder)
            self.ready.set()
            # PING by the clock, not on silence: the relay drops a control
            # connection that has *sent* nothing for 90 s, however many OPENs
            # it has sent us meanwhile.
            loop = asyncio.get_running_loop()
            next_ping = loop.time() + self.ping_interval
            while True:
                try:
                    line = await asyncio.wait_for(reader.readline(), max(0.0, next_ping - loop.time()))
                except asyncio.TimeoutError:
                    line = None
                if loop.time() >= next_ping:
                    writer.write(b"PING\n")
                    await writer.drain()
                    next_ping = loop.time() + self.ping_interval
                if line is None:
                    continue
                if not line:
                    raise AgentError("relay closed the control connection")
                parts = line.split()
                if len(parts) == 2 and parts[0] == b"OPEN" and parts[1].isdigit():
                    task = asyncio.create_task(self._player(int(parts[1])))
                    self._tasks.add(task)
                    task.add_done_callback(self._tasks.discard)
        finally:
            self.ready.set()
            for task in list(self._tasks):
                task.cancel()
            await asyncio.gather(*self._tasks, return_exceptions=True)
            await _close(writer)

    async def close(self) -> None:
        writer = self._writer
        if writer is not None and not writer.is_closing():
            with contextlib.suppress(Exception):
                writer.write(b"CLOSE\n")
                await writer.drain()
            await _close(writer)

    async def _player(self, conn_id: int) -> None:
        local_writer = data_writer = None
        try:
            # The game's server first, so its greeting is what the relay checks.
            local_reader, local_writer = await asyncio.open_connection(self.local_host, self.local_port)
            data_reader, data_writer = await asyncio.open_connection(self.relay_host, self.relay_port)
            data_writer.write(f"TWRELAY 1 DATA {self.token} {conn_id}\n".encode("ascii"))
            await data_writer.drain()
            await _splice(local_reader, local_writer, data_reader, data_writer)
        except (ConnectionError, OSError) as exc:
            LOG.info("relay player %d: %s", conn_id, exc)
        finally:
            for w in (local_writer, data_writer):
                if w is not None:
                    await _close(w)


async def _splice(a_reader, a_writer, b_reader, b_writer) -> None:
    async def pump(src, dst):
        while True:
            chunk = await src.read(READ)
            if not chunk:
                return
            dst.write(chunk)
            await dst.drain()

    tasks = {asyncio.create_task(pump(a_reader, b_writer)), asyncio.create_task(pump(b_reader, a_writer))}
    try:
        await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def _close(writer: asyncio.StreamWriter) -> None:
    try:
        writer.close()
        await asyncio.wait_for(writer.wait_closed(), 2.0)
    except Exception:
        writer.transport.abort()


def _host_port(text: str, default_port: int) -> tuple[str, int]:
    host, sep, port = text.rpartition(":")
    return (host, int(port)) if sep else (text, default_port)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--relay", default="kliktopia.org:5659", help="relay host[:port] (default kliktopia.org:5659)")
    ap.add_argument("--local-port", type=int, default=1205, help="the game's HostPort (default 1205)")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    host, port = _host_port(args.relay, 5659)
    agent = HostAgent(host, port, args.local_port)
    try:
        asyncio.run(agent.run())
    except KeyboardInterrupt:
        return 0
    except (AgentError, OSError) as exc:
        print(f"relay agent stopped: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
