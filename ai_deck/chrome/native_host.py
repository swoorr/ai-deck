"""Native messaging host started by the browser; relays socket requests to the extension.

Chrome talks to this process over stdin/stdout with 4-byte length-prefixed JSON.
Local MCP servers talk to it over one line of JSON on a private unix socket.
Uses only the standard library so the browser can start it from any Python.
"""

import asyncio
import json
import os
import struct
import sys
from itertools import count
from pathlib import Path

from . import RUN_ENV

BUFFER_LIMIT = 64 * 1024 * 1024
CHROME_INBOUND_LIMIT = 1024 * 1024  # Chrome rejects larger host-to-extension messages.
REQUEST_TIMEOUT = 90


class Relay:
    def __init__(self, output=None):
        self.output = output or sys.stdout.buffer
        self.pending: dict[int, asyncio.Future] = {}
        self.ids = count(1)

    def send_to_browser(self, message: dict) -> None:
        payload = json.dumps(message).encode()
        if len(payload) > CHROME_INBOUND_LIMIT:
            raise ValueError("Request is larger than the 1 MB native messaging limit")
        self.output.write(struct.pack("<I", len(payload)) + payload)
        self.output.flush()

    async def read_from_browser(self, reader: asyncio.StreamReader) -> None:
        while True:
            size = struct.unpack("<I", await reader.readexactly(4))[0]
            message = json.loads(await reader.readexactly(size))
            future = self.pending.pop(message.pop("id", None), None)
            if future and not future.done():
                future.set_result(message)

    async def handle_client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        request_id = next(self.ids)
        try:
            request = json.loads(await reader.readline())
            if not isinstance(request, dict) or not isinstance(request.get("cmd"), str):
                raise ValueError("Expected a JSON object with a cmd")
            future = asyncio.get_running_loop().create_future()
            self.pending[request_id] = future
            self.send_to_browser({"id": request_id, "cmd": request["cmd"],
                                  "args": request.get("args") or {}})
            reply = await asyncio.wait_for(future, REQUEST_TIMEOUT)
        except asyncio.TimeoutError:
            reply = {"error": "The browser did not answer in time"}
        except (ValueError, KeyError, TypeError) as error:
            reply = {"error": str(error)}
        finally:
            self.pending.pop(request_id, None)
        writer.write(json.dumps(reply).encode() + b"\n")
        try:
            await writer.drain()
        finally:
            writer.close()


async def main(run: Path) -> None:
    loop = asyncio.get_running_loop()
    stdin = asyncio.StreamReader(limit=BUFFER_LIMIT)
    await loop.connect_read_pipe(lambda: asyncio.StreamReaderProtocol(stdin), sys.stdin.buffer)
    run.mkdir(mode=0o700, parents=True, exist_ok=True)
    socket = run / f"host-{os.getpid()}.sock"  # One per browser profile.
    relay = Relay()
    previous = os.umask(0o177)
    try:
        server = await asyncio.start_unix_server(relay.handle_client, path=socket, limit=BUFFER_LIMIT)
    finally:
        os.umask(previous)
    try:
        async with server:
            await relay.read_from_browser(stdin)
    except asyncio.IncompleteReadError:
        pass  # The browser closed the port or quit.
    finally:
        socket.unlink(missing_ok=True)


if __name__ == "__main__":
    if not os.environ.get(RUN_ENV):
        sys.exit(f"{RUN_ENV} is not set. Run ai-deck chrome install.")
    asyncio.run(main(Path(os.environ[RUN_ENV])))
