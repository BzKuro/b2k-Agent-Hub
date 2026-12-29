"""Offline regressions for the deployment boundary, delivery queue and health checks."""
import asyncio
import base64
import json
import os
from pathlib import Path
import shlex
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

from starlette.testclient import TestClient

from test_hub import H
from hub import VERSION, server
from hub.check import inspect_database
from hub.maintenance import gate
from hub.store import Store
from worker.outbox import Outbox
from worker.runner import safe


ROOT = Path(__file__).resolve().parents[1]


class ReleaseTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name)
        self.s = Store(self.path / "hub.db")
        self.box = Outbox(self.path / "outbox")

    def test_worker_runs_with_only_the_packaged_files(self):
        app = self.path / "app"
        for line in (ROOT / "worker/Dockerfile").read_text().splitlines():
            if not line.startswith("COPY "):
                continue
            *sources, target = shlex.split(line)[1:]
            dest = app / target
            dest.mkdir(parents=True, exist_ok=True)
            for name in sources:
                src = ROOT / name
                if src.is_dir():
                    shutil.copytree(src, dest, dirs_exist_ok=True, ignore=shutil.ignore_patterns("__pycache__"))
                else:
                    shutil.copy(src, dest / src.name)
        self.assertIn("RUN python3 -m worker.selftest", (ROOT / "worker/Dockerfile").read_text())
        result = subprocess.run([sys.executable, "-S", "-m", "worker.selftest"], cwd=app,
                                env=dict(os.environ, PYTHONPATH="", PYTHONNOUSERSITE="1"),
                                capture_output=True, text=True, timeout=20)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(VERSION + " offline task OK", result.stdout)

    def test_cli_arguments_for_backup_and_restore(self):
        for name in ("scripts/backup.sh", "README.md"):
            lines = [line for line in (ROOT / name).read_text().splitlines() if "docker compose run " in line]
            self.assertTrue(lines)
            for line in lines:
                self.assertNotIn("--no-build", line)
                self.assertIn("--no-deps --pull never --entrypoint python hub -m hub.maintenance", line)

    def test_check_requires_current_worker_release_and_cli(self):
        self.s.observe_worker("other-0", "2.192.0", "ready", VERSION)
        def inspect(version="2.192.0"):
            return inspect_database(self.s.path, "local-0", version, timeout=0)
        with self.assertRaisesRegex(RuntimeError, "未上报"):
            inspect()
        self.s.observe_worker("local-0", "2.192.0", "ready", "0.3.0")
        with self.assertRaisesRegex(RuntimeError, "版本不一致"):
            inspect()
        self.s.observe_worker("local-0", "unavailable", "ready", VERSION)
        with self.assertRaisesRegex(RuntimeError, "未报告"):
            inspect()
        self.s.observe_worker("local-0", "v2.192.0 (CodeBuddy)", "ready", VERSION)
        self.assertEqual(inspect(), ("2.192.0", False))
        with self.assertRaisesRegex(RuntimeError, "配置"):
            inspect("2.192.1")
        gate(self.s.path, "acquire", "a" * 32)
        self.assertEqual(inspect("latest"), ("2.192.0", True))
        with patch("hub.check.time.time", return_value=int(time.time()) + 130):
            with self.assertRaisesRegex(RuntimeError, "未上报"):
                inspect()

    def test_check_refuses_uninitialized_db(self):
        path = self.path / "missing.db"
        with self.assertRaises(sqlite3.Error):
            inspect_database(path, "worker-0", "latest", timeout=0)
        self.assertFalse(path.exists())
        with self.s.db(True) as db:
            db.execute("DROP TABLE result_receipts")
        with self.assertRaises(sqlite3.Error):
            inspect_database(self.s.path, "worker-0", "latest", timeout=0)

    def test_expired_catalog_unblocks_backup_even_if_worker_is_offline(self):
        self.s.catalog_request()
        job = self.s.catalog_claim("old", "", "")
        with patch("hub.maintenance.time.time", return_value=job["expires"] + 1):
            gate(self.s.path, "acquire", "d" * 32)
        self.assertEqual(self.s.catalog_status()["refresh"]["status"], "failed")
        self.assertTrue(self.s.status()["maintenance"])
        with self.assertRaisesRegex(ValueError, "Stale"):
            self.s.catalog_finish("old", job["id"], job["lease"], [{"id": "m"}], "")

    def test_reaper_expires_catalog_only_after_deadline(self):
        self.s.submit("waiting", "test")
        self.s.catalog_request()
        job = self.s.catalog_claim("old", "", "")
        with patch("hub.store.now", return_value=job["expires"]):
            self.s.reap()
            self.assertIsNone(self.s.claim("another"))
        with patch("hub.store.now", return_value=job["expires"] + 1):
            self.s.reap()
            self.assertEqual(self.s.catalog_status()["refresh"]["status"], "failed")
            self.assertIsNotNone(self.s.claim("another"))

    def make_job(self, **fields):
        self.s.submit("one", "offline")
        self.s.submit("two", "offline")
        job = self.s.claim("w")
        payload = {key:job[key] for key in ("id", "lease", "worker")}
        path = self.box.save(dict(payload, status="succeeded", **fields))
        return job, path

    def api(self):
        self.enterContext(patch.object(server, "store", self.s))
        client = TestClient(server.app, base_url="http://localhost:8080")
        self.addCleanup(client.close)
        def request(action, body):
            r = client.post("/worker/" + action, headers={**H, "Content-Type":"application/json"},
                            content=json.dumps(body).encode())
            if r.status_code != 200:
                raise HTTPError(action, r.status_code, "private data", {}, None)
            return r.json()
        return request

    def test_unencodable_filename_rejected_before_persistence(self):
        with self.assertRaises(UnicodeEncodeError):
            safe(os.fsdecode(b"bad-\xff.txt"))

    def test_permanent_refusal_retains_original_and_next_job_can_run(self):
        # Existing 0.3.0 record which the Hub will never accept.
        job, path = self.make_job(artifacts={os.fsdecode(b"bad-\xff.txt"):"eA=="})
        original = path.read_bytes()
        api = self.api()
        self.assertTrue(self.box.reconcile(api))
        self.assertEqual(path.with_suffix(".unresolved").read_bytes(), original)
        self.assertIn("HTTP 400", self.box.info())
        self.assertNotIn("private data", self.box.info())
        self.assertIn("待核对 1", self.box.info())
        self.assertIn(f"{len(original):,} B", self.box.info())
        self.assertTrue(self.box.reconcile(lambda *_: self.fail("retried quarantined file")))
        with patch("hub.store.now", return_value=int(time.time()) + 100):
            self.s.reap()
            self.assertEqual(self.s.get(job["id"])["status"], "interrupted")
            self.assertEqual(self.s.claim("w")["title"], "two")

    def test_transient_finish_errors_stop_renewing_after_restart(self):
        job, path = self.make_job()
        original = path.read_bytes()
        api = self.api()
        calls = []
        def transient(action, body):
            calls.append(action)
            if action == "finish":
                raise HTTPError(action, 503, "private data", {}, None)
            return api(action, body)
        with self.assertRaises(HTTPError):
            self.box.reconcile(transient)
        self.assertEqual(original, path.read_bytes())
        self.assertIn("HTTP 503", self.box.info())
        self.assertNotIn("private data", self.box.info())
        os.utime(path, (time.time()-70,)*2)
        reopened = Outbox(self.box.root)
        for _ in range(2):
            with self.assertRaises(HTTPError):
                reopened.reconcile(transient)
        self.assertEqual(calls.count("heartbeat"), 1)
        self.assertIn("最近重试", reopened.info())
        with patch("hub.store.now", return_value=int(time.time()) + 100):
            self.s.reap()
            self.assertTrue(reopened.reconcile(transient))
            self.assertEqual(self.s.get(job["id"])["status"], "interrupted")
            self.assertEqual(self.s.claim("other")["title"], "two")
        self.assertEqual(path.with_suffix(".unresolved").read_bytes(), original)

    def test_isolate_bad_json_without_stopping_valid_delivery(self):
        job, path = self.make_job()
        corrupt = path.with_name("0" * 32 + ".pending")
        corrupt.write_bytes(b'{"id":')
        self.assertTrue(self.box.reconcile(self.api()))
        self.assertEqual(corrupt.with_suffix(".unresolved").read_bytes(), b'{"id":')
        self.assertEqual(self.s.get(job["id"])["status"], "succeeded")

    def test_bad_receipt_and_oversize_upload_are_isolated_only_on_permanent_refusal(self):
        for index, (action, code) in enumerate((("receipt", 400), ("finish", 413), ("finish", 422))):
            with self.subTest(action=action, code=code):
                path = self.box.save(dict(id=str(index)*32, lease="L", worker="W", status="failed"))
                def refused(endpoint, payload):
                    if endpoint == action:
                        raise HTTPError(endpoint, code, "private error", {}, None)
                    return {"state":"pending"}
                self.assertTrue(self.box.reconcile(refused))
                self.assertTrue(path.with_suffix(".unresolved").exists())
                self.assertNotIn("private error", self.box.info())

    def test_conflict_during_finish_rechecks_receipt(self):
        job, path = self.make_job()
        api = self.api()
        def race(action, body):
            result = api(action, body)
            if action == "finish":
                raise HTTPError(action, 409, "conflict", {}, None)
            return result
        with self.assertRaises(HTTPError):
            self.box.reconcile(race)
        self.assertTrue(path.exists())
        self.assertTrue(self.box.reconcile(api))
        self.assertFalse(path.exists())
        self.assertEqual(self.s.get(job["id"])["status"], "succeeded")

    def test_claim_chunking_and_http_integrity(self):
        data = bytes(range(256)) * 4096
        self.s.submit("项目 🧰", "中文", files={"数据.bin":data})
        # The shared FastMCP lifespan is exercised once by the OAuth suite.
        # This private HTTP route only needs the ASGI request, not a second lifespan.
        self.enterContext(patch.object(server, "store", self.s))
        client = TestClient(server.app, base_url="http://localhost:8080")
        self.addCleanup(client.close)
        response = client.post("/worker/claim", headers=H, json={"worker":"test","worker_version":VERSION})
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("content-length", response.headers)
        obj = response.json()["task"]
        self.assertEqual(obj["title"], "项目 🧰")
        self.assertEqual(base64.b64decode(obj["files"][0]["base64"]), data)
        obj["project"] = {"archive":base64.b64encode(data).decode(), "rules":"中文 🧰"}
        async def chunks():
            return [part async for part in server.claim_json(obj)]
        parts = asyncio.run(chunks())
        self.assertGreater(len(parts), 20)
        self.assertLessEqual(max(map(len, parts)), 128 * 1024)
        self.assertEqual(json.loads(b"".join(parts)), {"task":obj})


if __name__ == "__main__":
    unittest.main()
