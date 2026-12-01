"""Bridge the sandbox's loopback HTTP client to Forge's model socket."""

import asyncio
import os
import sys

SOCKET = "/run/forge/model.sock"


async def _copy(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    while data := await reader.read(65536):
        writer.write(data)
        await writer.drain()
    writer.write_eof()


async def _bridge(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    try:
        upstream_reader, upstream_writer = await asyncio.open_unix_connection(SOCKET)
        try:
            async with asyncio.TaskGroup() as tasks:
                tasks.create_task(_copy(reader, upstream_writer))
                tasks.create_task(_copy(upstream_reader, writer))
        finally:
            upstream_writer.close()
    finally:
        writer.close()


async def _run() -> int:
    server = await asyncio.start_server(_bridge, "127.0.0.1", 0)
    async with server:
        port = server.sockets[0].getsockname()[1]
        environment = {**os.environ, "ANTHROPIC_BASE_URL": f"http://127.0.0.1:{port}"}
        process = await asyncio.create_subprocess_exec(*sys.argv[1:], env=environment)
        return await process.wait()


if __name__ == "__main__":
    sys.exit(asyncio.run(_run()))
