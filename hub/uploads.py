"""Bound public request bodies and concurrent large MCP uploads."""
import asyncio
from .memory import release_heap

from mcp.server.auth.routes import REGISTRATION_PATH, TOKEN_PATH, REVOCATION_PATH
from starlette.datastructures import Headers
from starlette.exceptions import HTTPException
from starlette.requests import ClientDisconnect, Request
from starlette.responses import JSONResponse
from starlette.routing import get_route_path

LARGE_REQUEST = 1024 * 1024
REGISTRATION_LIMIT = 16 * 1024
OAUTH_FORM_LIMIT = 16 * 1024


async def bounded_body(req, limit, label):
    """Check the declared length and cap actual bytes before parsing."""
    lengths = req.headers.getlist("content-length")
    declared = None
    if lengths:
        value = lengths[0]
        if (len(lengths) != 1 or not value.isascii() or not value.isdecimal()
                or len(value) > 20 or req.headers.get("transfer-encoding")):
            raise HTTPException(400, "Invalid Content-Length")
        declared = int(value)
        if declared > limit:
            raise HTTPException(413, f"{label} too large")
    data = bytearray()
    try:
        async for chunk in req.stream():
            if len(chunk) > limit - len(data):
                raise HTTPException(413, f"{label} too large")
            data.extend(chunk)
    except ClientDisconnect as exc:
        raise HTTPException(400, f"Incomplete {label.lower()}") from exc
    if declared is not None and len(data) != declared:
        raise HTTPException(400, "Content-Length mismatch")
    return data


class UploadGate:
    def __init__(self, app):
        self.app = app
        self.slot = asyncio.Lock()

    async def oauth_body(self, scope, receive, send, *, limit, label, error):
        # Bound total bytes before the SDK parses JSON or form fields.
        try:
            body = await bounded_body(Request(scope, receive), limit, label)
        except HTTPException as exc:
            response = JSONResponse(
                {"error": error, "error_description": exc.detail},
                status_code=exc.status_code,
                headers={"Access-Control-Allow-Origin": "*"},
            )
            return await response(scope, receive, send)

        async def replay():
            nonlocal body
            if body is None:
                return await receive()
            payload, body = bytes(body), None
            return {"type": "http.request", "body": payload, "more_body": False}

        return await self.app(scope, replay, send)

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        path = get_route_path(scope)
        # Non-preflight OPTIONS can also reach the SDK registration handler.
        if path == REGISTRATION_PATH and scope["method"] in ("POST", "OPTIONS"):
            return await self.oauth_body(scope, receive, send, limit=REGISTRATION_LIMIT,
                                         label="Registration", error="invalid_client_metadata")
        if path in (TOKEN_PATH, REVOCATION_PATH) and scope["method"] in ("POST", "OPTIONS"):
            return await self.oauth_body(scope, receive, send, limit=OAUTH_FORM_LIMIT,
                                         label="OAuth form", error="invalid_request")
        if path != "/mcp" or scope["method"] != "POST":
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
                # The SDK has completed the request; release transient parser
                # and tool heap pages before another large public upload.
                try:await asyncio.to_thread(release_heap)
                finally:self.slot.release()
