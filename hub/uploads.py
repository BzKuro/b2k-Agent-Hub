"""Bound simultaneous large MCP request bodies in the single-process Hub."""
import asyncio

from starlette.datastructures import Headers

LARGE_REQUEST = 1024 * 1024


class UploadGate:
    def __init__(self, app):
        self.app = app
        self.slot = asyncio.Lock()

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["method"] != "POST" or scope["path"] != "/mcp":
            return await self.app(scope, receive, send)

        length = Headers(scope=scope).get("content-length", "")
        large = length.isascii() and length.isdecimal() and (len(length) > 9 or int(length) >= LARGE_REQUEST)
        received = 0
        held = False

        async def limited_receive():
            nonlocal received, held
            # Acquire lazily: requests rejected by auth never occupy a slot.
            # For streamed bodies the ASGI server supplies backpressure as soon
            # as we stop reading. Small calls (including wait_task) stay parallel.
            if large and not held:
                await self.slot.acquire()
                held = True
            message = await receive()
            if not held and message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received >= LARGE_REQUEST:
                    await self.slot.acquire()
                    held = True
            return message

        try:
            await self.app(scope, limited_receive, send)
        finally:
            # The SDK retains the body during validation and tool execution.
            if held:
                self.slot.release()
