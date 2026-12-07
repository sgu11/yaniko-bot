#!/usr/bin/env python3
"""Run Hermes beside a bounded loopback-to-Unix byte bridge.

The container retains network_mode=none. Authorization, request validation,
provider credentials and outbound TLS belong to the host proxy. This process
neither interprets HTTP nor logs request bodies, headers, or response content.
"""

import asyncio
import contextlib
import signal
import sys

SOCKET_PATH = "/run/opencode-go.sock"
LISTEN_HOST = "127.0.0.1"
LISTEN_PORT = 18080
MAX_CONNECTIONS = 16
IDLE_TIMEOUT = 300
CONNECTION_TIMEOUT = 900
HERMES = "/opt/hermes/.venv/bin/hermes"


async def close_writer(writer):
    writer.close()
    with contextlib.suppress(OSError, asyncio.TimeoutError):
        await asyncio.wait_for(writer.wait_closed(), 2)


async def copy_stream(reader, writer):
    while True:
        data = await asyncio.wait_for(reader.read(65536), IDLE_TIMEOUT)
        if not data:
            if writer.can_write_eof():
                writer.write_eof()
                await asyncio.wait_for(writer.drain(), IDLE_TIMEOUT)
            return
        writer.write(data)
        await asyncio.wait_for(writer.drain(), IDLE_TIMEOUT)


async def relay(client_reader, client_writer, *, usage_turn=None):
    upstream_writer = None
    pumps = []
    try:
        upstream_reader, upstream_writer = await asyncio.wait_for(
            asyncio.open_unix_connection(SOCKET_PATH), 5
        )
        if usage_turn is not None:
            upstream_writer.write(b'HERMES-TURN ' + usage_turn.encode('ascii') + b'\r\n')
        pumps = [
            asyncio.create_task(copy_stream(client_reader, upstream_writer)),
            asyncio.create_task(copy_stream(upstream_reader, client_writer)),
        ]
        await asyncio.gather(*pumps)
    finally:
        for task in pumps:
            task.cancel()
        if pumps:
            await asyncio.gather(*pumps, return_exceptions=True)
        if upstream_writer is not None:
            await close_writer(upstream_writer)
        await close_writer(client_writer)


async def main():
    connections = set()

    async def connected(reader, writer):
        if len(connections) >= MAX_CONNECTIONS:
            await close_writer(writer)
            return
        task = asyncio.current_task()
        connections.add(task)
        try:
            await asyncio.wait_for(relay(reader, writer), CONNECTION_TIMEOUT)
        except (OSError, asyncio.TimeoutError):
            print("yaniko-bot: model connection unavailable or timed out", file=sys.stderr)
        finally:
            connections.discard(task)

    server = await asyncio.start_server(
        connected, LISTEN_HOST, LISTEN_PORT, backlog=MAX_CONNECTIONS, limit=65536
    )
    child = None
    try:
        child = await asyncio.create_subprocess_exec(HERMES, *sys.argv[1:])
        loop = asyncio.get_running_loop()

        def forward(sig):
            if child.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    child.send_signal(sig)

        for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            loop.add_signal_handler(sig, forward, sig)
        result = await child.wait()
        return 128 - result if result < 0 else result
    finally:
        server.close()
        await server.wait_closed()
        pending = list(connections)
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        if child is not None and child.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                child.terminate()
            try:
                await asyncio.wait_for(child.wait(), 5)
            except asyncio.TimeoutError:
                with contextlib.suppress(ProcessLookupError):
                    child.kill()
                await child.wait()


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
