"""Offline checks for the SDK's dynamic client registration endpoint."""
import base64
import hashlib
import json
import re
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import httpx
from starlette.requests import Request

from test_hub import app
from hub.server import BASE, oauth
from hub.store import Store
from hub.uploads import REGISTRATION_LIMIT


class RegistrationTests(unittest.IsolatedAsyncioTestCase):
    async def register(self, chunks, headers=(), method="POST"):
        scope = dict(type="http", method=method, path="/register", scheme="http",
                     query_string=b"", headers=[(b"host", b"localhost:8080"),
                                                (b"content-type", b"application/json"), *headers])
        sent = []
        reads = 0

        async def receive():
            nonlocal reads
            reads += 1
            return {"type": "http.request", "body": chunks[reads - 1], "more_body": reads < len(chunks)}

        async def send(message):
            sent.append(message)

        await app(scope, receive, send)
        return sent[0]["status"], reads, json.loads(sent[1]["body"])

    async def test_rejects_oversized_input_before_sdk_json_and_stops_reading(self):
        chunks = [b" " * REGISTRATION_LIMIT, b" ", b"never read"]
        with patch.object(Request, "json", side_effect=AssertionError("SDK parsed an oversized request")):
            for method, headers, reads in (
                ("POST", [(b"content-length", str(REGISTRATION_LIMIT + 1).encode())], 0),
                ("POST", [(b"transfer-encoding", b"chunked")], 2),
                ("POST", [], 2),
                ("POST", [(b"content-length", b"1")], 2),
                ("OPTIONS", [], 2),
            ):
                with self.subTest(method=method, headers=headers):
                    status, count, result = await self.register(chunks, headers, method)
                    self.assertEqual((status, count), (413, reads))
                    self.assertEqual(result["error"], "invalid_client_metadata")

    async def test_rejects_ambiguous_or_incomplete_lengths(self):
        length = (b"content-length", b"2")
        for headers, reads in (([length, length], 0), ([length, (b"transfer-encoding", b"chunked")], 0),
                               ([(b"content-length", b"-1")], 0), ([(b"content-length", b"3")], 1)):
            with self.subTest(headers=headers):
                self.assertEqual((await self.register([b"{}"], headers))[:2], (400, reads))

    async def test_chunked_registration_at_limit_and_reauthorization(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.object(oauth, "store", Store(Path(tmp) / "auth.db")))
        redirect = "https://chatgpt.com/connector_platform_oauth_redirect"
        metadata = dict(client_name="离线", redirect_uris=[redirect], token_endpoint_auth_method="none",
                        grant_types=["authorization_code", "refresh_token"], response_types=["code"])
        body = json.dumps(metadata, ensure_ascii=False).encode().ljust(REGISTRATION_LIMIT)
        split = body.index("离".encode()) + 1
        status, reads, info = await self.register([body[:split], body[split:]], [(b"transfer-encoding", b"chunked")])
        self.assertEqual((status, reads, info["client_name"]), (201, 2, "离线"))
        client_id = info["client_id"]
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=BASE) as client:
            preflight = await client.options("/register", headers={"Origin": BASE, "Access-Control-Request-Method": "POST"})
            self.assertEqual(preflight.status_code, 200)
            for verifier in ("v" * 64, "w" * 64):
                challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
                auth = await client.get("/authorize", params=dict(
                    client_id=client_id, redirect_uri=redirect, response_type="code", scope="jobs offline_access",
                    code_challenge=challenge, code_challenge_method="S256", resource=BASE + "/mcp"))
                request_id = parse_qs(urlsplit(auth.headers["location"]).query)["request"][0]
                approved = await client.post("/oauth/approve", data={"request": request_id, "password": oauth.password})
                self.assertEqual(approved.status_code, 200)
                code = re.search(r'id="oauth-return" href="[^"]+\?code=([^"&]+)', approved.text)[1]
                token = await client.post("/token", data=dict(client_id=client_id, grant_type="authorization_code",
                    redirect_uri=redirect, code=code, code_verifier=verifier))
                self.assertEqual(token.status_code, 200)
                self.assertTrue(token.json()["refresh_token"])

            # The separate 24 MiB SDK limit still applies to authenticated MCP uploads.
            response = await client.post("/mcp", headers={
                "Authorization": "Bearer " + token.json()["access_token"],
                "Content-Length": str(24 * 1024 * 1024 + 1),
            }, json={})
            self.assertEqual(response.status_code, 413)
