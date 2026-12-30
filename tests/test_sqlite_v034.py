"""A locked writer must not stall unrelated requests on the same ASGI loop."""
from concurrent.futures import ThreadPoolExecutor
import importlib.util
import os
from pathlib import Path
import tempfile
from threading import Semaphore
import unittest
from unittest.mock import patch

from starlette.testclient import TestClient

from test_hub import H
from hub import VERSION, server


class LockedWriterTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        # A separate app binds Web, OAuth, MCP and Worker to the same test DB.
        with patch.dict(os.environ, HUB_DB=str(Path(tmp.name) / "hub.sqlite3")):
            spec = importlib.util.spec_from_file_location("hub._locked", server.__file__)
            self.hub = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(self.hub)
        self.store = self.hub.store
        self.client = self.enterContext(TestClient(self.hub.app, base_url=self.hub.BASE))
        self.pool = self.enterContext(ThreadPoolExecutor(max_workers=3))

    def while_locked(self, *posts):
        # TestClient's context keeps all requests on one event loop. Signal an
        # actual write attempt before probing, and hold the lock until the probe
        # completes. Only the test thread owns and releases this connection.
        attempts = Semaphore(0)
        db = self.store.db

        def observed(write=False,kind='new'):
            if write:
                attempts.release()
            return db(write,kind=kind)

        with db(True), patch.object(self.store, "db", observed):
            pending = [self.pool.submit(post) for post in posts]
            for _ in pending:
                self.assertTrue(attempts.acquire(timeout=3), "No write attempt")
            health = self.pool.submit(self.client.get, "/healthz").result(timeout=3)
            self.assertEqual(health.status_code, 200)
            self.assertEqual(health.json()["version"], VERSION)
            self.assertFalse(any(f.done() for f in pending))
        return [f.result(timeout=5) for f in pending]

    def test_contending_claims_start_one_task_and_retain_its_lease(self):
        job = self.store.submit("one", "offline")

        def claim(worker):
            return self.client.post("/worker/claim", headers=H,
                                    json={"worker": worker, "worker_version": VERSION})

        responses = self.while_locked(lambda: claim("w1"), lambda: claim("w2"))
        self.assertEqual([r.status_code for r in responses], [200, 200])
        tasks = [r.json()["task"] for r in responses if r.json()["task"]]
        self.assertEqual([t["id"] for t in tasks], [job["id"]])
        identity = {k: tasks[0][k] for k in ("worker", "id", "lease")}
        self.assertEqual(self.store.get(job["id"])["status"], "running")
        heartbeat, = self.while_locked(lambda: self.client.post(
            "/worker/heartbeat", headers=H, json=identity))
        self.assertEqual(heartbeat.json(), {"cancel": False})
        for _ in range(2):
            done = self.client.post("/worker/finish", headers=H,
                                    json={**identity, "status": "succeeded"})
            self.assertEqual(done.json()["state"], "acknowledged")
        self.assertEqual(self.store.get(job["id"])["status"], "succeeded")
        self.assertEqual([e["event"] for e in self.store.events()].count("task.started"), 1)

    def test_login_oauth_and_mcp_writes_leave_health_responsive(self):
        login, = self.while_locked(lambda: self.client.post(
            "/login", data={"password": self.hub.PASSWORD}, follow_redirects=False))
        self.assertEqual(login.status_code, 303)
        register, = self.while_locked(lambda: self.client.post("/register", json={
            "redirect_uris": ["https://chatgpt.com/connector_platform_oauth_redirect"],
            "token_endpoint_auth_method": "none"}))
        self.assertEqual(register.status_code, 201, register.text)
        token = self.hub.oauth.issue(register.json()["client_id"], ["jobs"])
        result, = self.while_locked(lambda: self.client.post(
            "/mcp", headers={"Authorization": "Bearer " + token.access_token,
                             "Accept": "application/json, text/event-stream"},
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
                "name": "submit_task", "arguments": {"title": "test", "instruction": "offline"}}}))
        self.assertEqual(result.status_code, 200)
        self.assertFalse(result.json()["result"].get("isError"))
        self.assertEqual(len(self.store.list()), 1)
