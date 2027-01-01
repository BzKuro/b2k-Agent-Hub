"""Runtime reliability, upload limits, delivery and recovery regressions."""
import asyncio
import base64
from contextlib import nullcontext
import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tarfile
import tempfile
import time
import unittest
from unittest.mock import patch
import httpx
from starlette.testclient import TestClient
from fixture_app import H
from fixtures import OfflineCLI
from fixtures import archive
from hub import VERSION
from hub import server
from hub.projects import Projects
from hub.store import Store
from hub.uploads import UploadGate
from hub.uploads import LARGE_REQUEST
from worker import runner
from worker.outbox import Outbox
from worker.recovery import export_changes


BASE = "https://localhost:8080"






class Audit(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.enterContext(patch.object(runner, "ROOT", self.root))
        self.enterContext(patch.object(runner, "HOME", self.root))
        self.s = Store(self.root / "tasks.db")
        self.p = Projects(self.s)
        self.enterContext(patch.object(server, "store", self.s))
        self.enterContext(patch.object(server, "projects", self.p))
        self.enterContext(patch.object(self.p, "client", return_value=nullcontext(None)))
        self.web = TestClient(server.app, base_url=BASE)
        self.addCleanup(self.web.close)

    def new_project_task(self):
        pid = self.p.save("fixture", "demo/repo", "main", "fixture")
        self.s.submit("Edit", "Update README", "project", project_id=pid)
        job = self.s.claim("w", worker_version=VERSION)
        with self.s.db(True) as db:
            db.execute("UPDATE tasks SET base_commit='base' WHERE id=?", (job['id'],))
        job["project"] = {"rules": "", "archive": archive()}
        return job

    def worker_api(self, action, body):
        resp = self.web.post("/worker/" + action, json=body,
                             headers=H)
        self.assertEqual(resp.status_code, 200, resp.text[:200])
        return resp.json()

    def test_01_failed_publication_keeps_recoverable_changes(self):
        job = self.new_project_task()
        box = Outbox(self.root / "outbox")
        def persist(result):
            box.save({**result, **{k: job[k] for k in ("id", "worker", "lease")}})
        # All 32 result slots are used. The collector can send changes, but has
        # no space to attach its optional repo-review.patch.
        cli = OfflineCLI("""
from pathlib import Path
Path('README.md').write_text('new content')
for i in range(32):
    Path('../out', f'{i}.txt').write_text('small')
""")
        result = runner.run_task(job, lambda: False, cli, persist=persist)
        self.assertEqual(result["status"], "succeeded", result["error"])
        self.assertEqual(base64.b64decode(result["changes"][0]["base64"]), b"new content")
        self.assertFalse(list(self.root.glob("job-*")))
        with patch.object(self.p, "api", side_effect=httpx.ConnectError("offline")):
            box.reconcile(self.worker_api)
        task = self.s.get(job["id"])
        self.assertEqual(task["status"], "failed")
        self.assertFalse(task["pr_url"])
        saved = [f["name"] for f in task["artifacts"]]
        retained = [p.suffix for p in box.root.iterdir() if p.stat().st_size > 0]
        self.assertEqual(len(saved), 32)
        self.assertNotIn("repo-review.patch", saved)
        self.assertEqual(retained, [".unresolved"])
        recovery = io.BytesIO()
        export_changes(box.root, job["id"], recovery)
        with tarfile.open(fileobj=io.BytesIO(recovery.getvalue())) as tar:
            self.assertEqual(tar.extractfile("files/README.md").read(), b"new content")

    def test_02_expired_continuation_never_writes_branch(self):
        original = self.new_project_task()
        self.s.finish(original["id"], original["lease"], "w", "succeeded")
        with self.s.db(True) as db:
            db.execute("""UPDATE tasks SET delivery_repo='demo/repo',delivery_base='main',
                          delivery_branch='agent-hub/first',delivery_commit='old',
                          pr_url='https://github.com/demo/repo/pull/1' WHERE id=?""",
                       (original["id"],))
        self.s.follow_up(original["id"], "fix")
        job = self.s.claim("w", worker_version=VERSION)
        with self.s.db(True) as db:
            db.execute("UPDATE tasks SET base_commit='old' WHERE id=?", (job["id"],))
        checks, writes = [], []
        def api(client, method, path, **kwargs):
            if path.endswith("/pulls/1"):
                checks.append(1)
                if len(checks) == 2:
                    # Deterministically expire while the last PR read is in flight.
                    with self.s.db(True) as db:
                        db.execute("UPDATE tasks SET lease_until=1 WHERE id=?", (job["id"],))
                    self.s.reap()
                return {"state":"open","draft":True,"head":{"ref":"agent-hub/first",
                        "sha":"old","repo":{"full_name":"demo/repo"}},"base":{"ref":"main"}}
            if method == "PATCH":
                writes.append((method, self.s.get(job["id"])["status"]))
            if "/git/commits/" in path:
                return {"tree":{"sha":"oldtree"}}
            return {"sha":"new"}
        with patch.object(self.p, "api", side_effect=api):
            try:
                self.p.finish(job["id"], job["lease"], "w",
                              [{"path":"README.md","base64":"YQ=="}])
            except ValueError as exc:
                self.assertIn("lease", str(exc))
        self.assertEqual(len(checks), 2)
        self.assertEqual(self.s.get(job["id"])["status"], "interrupted")
        self.assertEqual(writes, [], "The branch update started after the Hub marked the task interrupted")

    def test_03_unreadable_subdirectory_cannot_silently_drop_a_file(self):
        self.s.submit("Files", "Return both a and b")
        job = self.s.claim("w", worker_version=VERSION)
        cli = OfflineCLI("""
from pathlib import Path
Path('../out/a').write_text('one')
d=Path('../out/folder')
d.mkdir()
(d/'b').write_text('two')
d.chmod(0)
""")
        result = runner.run_task(job, lambda: False, cli)
        self.assertEqual(result["status"], "failed")
        self.assertIn("unreadable", result["error"])
        self.assertEqual(result["artifacts"], {"a":"b25l"})

    def test_04_unrepresentable_repository_filename_only_fails_one_job(self):
        job = self.new_project_task()
        raw = io.BytesIO()
        with tarfile.open(fileobj=raw, mode="w:gz") as tar:
            info = tarfile.TarInfo("fixture/" + "文" * 86)
            info.size = 1
            tar.addfile(info, io.BytesIO(b"x"))
        job["project"]["archive"] = base64.b64encode(raw.getvalue()).decode()
        halted = []
        result = runner.run_task(job, lambda: False, OfflineCLI("pass"),
                                 workspace_failed=lambda: halted.append(True))
        self.assertEqual(result["status"], "failed")
        self.assertFalse(result["pause"] or halted,
                         f"One unsupported path halts the whole Worker. {result['error']}")

    def set_catalog(self, items):
        self.s.catalog_request()
        job = self.s.catalog_claim("w", "fixture", "ready", VERSION)
        self.s.catalog_finish("w", job["id"], job["lease"], items, "")

    def test_05_model_and_window_can_recover_after_catalog_change(self):
        # Web routes use the Store captured at application creation. Use a
        # fresh instance of the ASGI app backed by a separate temporary database.
        import importlib.util
        with patch.dict(os.environ, HUB_DB=str(self.root / "model.db")):
            spec = importlib.util.spec_from_file_location("hub._review_web", server.__file__)
            isolated = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(isolated)
            self.s = isolated.store
            self.set_catalog([{"id":"old", "windows":["64k"]}])
            self.s.configure(model="old", model_policy=True, enabled_models=["old"],
                             context_window="64k", paused=True)
            self.set_catalog([{"id":"new", "windows":["128k"]}])
            with TestClient(isolated.app, base_url=BASE) as c:
                response = c.post("/login", data={"password":os.environ["ADMIN_PASSWORD"]})
                self.assertEqual(response.status_code, 200)
                csrf = re.search(r'name="csrf" value="([^"]+)"', response.text)[1]

                page = c.get("/executors").text
                for field in ("model","context_window","effort","enabled_models"):
                    self.assertIn(f'name="{field}"', page)
                data = dict(csrf=csrf, do="models", enabled_models="new", model="new",
                            context_window="128k", model_policy="on", effort="")
                origin={"Origin":BASE}
                self.assertEqual(c.post("/action", headers=origin,data={**data, "effort":"high"},
                                        follow_redirects=False).status_code, 400)
                self.assertEqual(self.s.settings()["model"], "old")
                proposed=c.post("/action",headers=origin,data=data,follow_redirects=False)
                self.assertEqual(proposed.status_code,303)
                preview=c.get(proposed.headers['location'])
                self.assertEqual(preview.status_code,200)
                from html import unescape
                approved={k:unescape(re.search(r'name="'+k+r'" value="([^"]+)"',preview.text)[1]) for k in ('proposal_id','expires','effect_digest','signature')}
                self.assertEqual(c.post('/manage/action',headers=origin,data={**approved,'csrf':csrf,'do':'approve','password':os.environ['ADMIN_PASSWORD']},follow_redirects=False).status_code,303)
                self.assertTrue(self.s.settings()["model_policy"])
                self.assertTrue(self.s.settings()["paused"])
                self.assertIs(isolated.list_models()["default_available"], True)
                self.s.submit("test", "ok")

    def test_06_refresh_does_not_imply_usable_default(self):
        self.set_catalog([{"id":"old"},{"id":"new"}])
        self.s.configure(model="old", model_policy=True, enabled_models=["old","new"],
                         context_window="64k")
        self.s.submit("frozen","ok")
        self.set_catalog([{"id":"new", "windows":["128k"]}])
        listing = server.list_models()
        self.assertFalse(listing["default_available"])
        self.assertTrue(listing["warning"])
        self.assertEqual(listing["enabled"], ["new"])
        self.assertEqual(listing["configured_default"], "old")
        self.assertEqual(listing["default"], "")
        self.s.configure(context_window="default")
        with self.assertRaises(ValueError):
            self.s.submit("invalid","ok")
        self.s.configure(model="new", enabled_models=["new"])
        self.assertIsNone(self.s.claim("w"))
        self.assertEqual(self.s.list()[0]["status"], "failed")

    def test_07_timeout_stops_process_while_heartbeat_blocks(self):
        self.s.submit("timeout", "test")
        job = self.s.claim("w", worker_version=VERSION)
        job["timeout"] = 0.6
        marker = self.root / "overran"
        calls = []
        def heartbeat():
            calls.append(time.monotonic())
            if len(calls) > 1:
                time.sleep(1)
            return False
        cli = OfflineCLI(f"import time, pathlib; time.sleep(0.85); pathlib.Path({str(marker)!r}).touch()")
        with patch.object(runner, "HEARTBEAT_INTERVAL", 0.1):
            result = runner.run_task(job, heartbeat, cli)
        self.assertGreaterEqual(len(calls), 2)
        self.assertFalse(marker.exists())
        self.assertEqual(result["status"], "failed")
        self.assertIn("timed out", result["error"])

    def test_08_internal_git_storage_error_stops_subsequent_claims(self):
        # The same infrastructure condition is reported as CalledProcessError
        # rather than OSError when Git, not Python, writes the local index.
        job = self.new_project_task()
        stopped = []
        failure = subprocess.CalledProcessError(128, ["git","add","-f","-A"],
                                                stderr=b"fatal: unable to write index file: No space left on device")
        with patch.object(runner, "git", side_effect=[b"", failure]):
            result = runner.run_task(job, lambda: False, OfflineCLI("pass"),
                                     workspace_failed=lambda: stopped.append(True))
        self.assertEqual(result["status"],"failed")
        self.assertTrue(result["pause"] and stopped,
                        f"Simulated Git space exhaustion left claims enabled. {result['error']}")

    def test_09_ndjson_unicode_lines_and_usage(self):
        for sep in ("\u2028","\u2029","\u0085"):
            event = {"type":"result", "result":"一"+sep+"二",
                     "usage":{"output_tokens":6},
                     "_meta":{"codebuddy.ai/sessionCost":{"totalCredits":0.125}}}
            stream = '{"type":"system"}\r\n' + json.dumps(event, ensure_ascii=False) + "\r\n"
            self.assertEqual(runner.result_text(stream)[0], event["result"])
            self.assertEqual(runner.reported_usage(stream)["credits"], 0.125)
            self.assertEqual(runner.reported_usage(stream)["output_tokens"], 6)
            error = json.dumps({"type":"error", "message":"test"+sep+"积分不足"}, ensure_ascii=False)
            self.assertEqual(runner.account_problem(error, ""), "credits")

    def test_failed_publish_lost_ack_reopens_as_private_recovery(self):
        job = self.new_project_task()
        box = Outbox(self.root / "outbox")
        changes = [{"path":"src/工具","base64":"AP8=","mode":"100755"},
                   {"path":"gone","delete":True}]
        payload = {k:job[k] for k in ("id","worker","lease")}
        path = box.save({**payload, "status":"succeeded", "changes":changes, "log":"private-log"})
        actions = []
        def api(action, body):
            actions.append(action)
            reply = self.worker_api(action,body)
            if action=="finish":
                raise TimeoutError("lost acknowledgement")
            return reply
        with patch.object(self.p, "api", side_effect=httpx.ConnectError("offline")) as remote:
            with self.assertRaises(TimeoutError):
                box.reconcile(api)
            self.assertTrue(Outbox(box.root).reconcile(api))
            remote.assert_called_once()
        self.assertEqual(actions.count("finish"), 1)
        self.assertTrue(path.with_suffix(".unresolved").exists())
        exported = subprocess.run([sys.executable,"-m","worker.recovery",job["id"]],
                                  capture_output=True,env=dict(os.environ,OUTBOX_DIR=str(box.root)),
                                  check=True,timeout=10).stdout
        self.assertNotIn(job["lease"].encode(),exported)
        self.assertNotIn(b"private-log",exported)
        with tarfile.open(fileobj=io.BytesIO(exported)) as tar:
            self.assertEqual(tar.extractfile("files/src/工具").read(),b"\0\xff")
            self.assertEqual(tar.getmember("files/src/工具").mode,0o600)
            manifest=json.load(tar.extractfile("manifest.json"))
            self.assertEqual(manifest["changes"][0]["mode"],"100755")
            self.assertEqual(manifest["changes"][1],changes[1])
        path.with_suffix(".guard").touch()
        with self.assertRaises(ValueError):
            export_changes(box.root,job["id"],io.BytesIO())

    def test_large_change_without_patch_survives_and_does_not_republish(self):
        box = Outbox(self.root / "outbox")
        data = base64.b64encode(bytes(8*1024*1024)).decode()
        body = dict(worker="w", id="a"*32, lease="fixture", status="succeeded",
                    changes=[{"path":"large.bin","base64":data}])
        path = box.save(body)
        def failure(action, payload):
            return {"state":"acknowledged","status":"failed","pr_url":""}
        self.assertTrue(box.reconcile(failure))
        self.assertTrue(path.with_suffix(".unresolved").exists())
        self.assertTrue(box.reconcile(lambda *_: self.fail("unexpected retry")))

    def test_no_storage_pause_for_ordinary_git_error(self):
        job = self.new_project_task()
        failure = subprocess.CalledProcessError(128, ["git","add"], stderr=b"fixture-data")
        with patch.object(runner, "git", side_effect=failure):
            result=runner.run_task(job,lambda:False,OfflineCLI("pass"))
        self.assertEqual(result["status"],"failed")
        self.assertFalse(result["pause"])
        self.assertNotIn("fixture-data",result["error"])

    def test_missing_output_directory_fails(self):
        self.s.submit("test","file")
        result=runner.run_task(self.s.claim("w"),lambda:False,
                               OfflineCLI("import os; os.rmdir('../out')"))
        self.assertEqual(result["status"],"failed")

    def test_short_remaining_lease_forbids_new_ref(self):
        job=self.new_project_task()
        writes=[]
        def api(client,method,path,**kwargs):
            if "/git/commits/" in path:
                return {"tree":{"sha":"old"}}
            if path.endswith("/commits"):
                with self.s.db(True) as db:
                    db.execute("UPDATE tasks SET lease_until=?",(int(time.time())+5,))
            if path.endswith("/refs"):
                writes.append(path)
            return {"sha":"new"}
        with patch.object(self.p,"api",side_effect=api):
            task=self.p.finish(job["id"],job["lease"],"w",[{"path":"ok","base64":"YQ=="}])
        self.assertEqual(writes,[])
        self.assertIn("lease",task["error"])


class UploadTests(unittest.IsolatedAsyncioTestCase):
    async def test_private_json_encoding_size_and_canonical_digest(self):
        from starlette.requests import Request
        from hashlib import sha256
        from hub.store import json_digest
        x={"summary":"测试 🧰","artifacts":{"b":"YQ==","a":"AA=="}}
        async def load(raw,limit,headers=None):
            calls=[]
            async def receive():
                calls.append(1)
                return {"type":"http.request","body":raw,"more_body":False}
            req=Request({"type":"http","method":"POST","path":"/worker/finish",
                         "headers":headers or []},receive)
            return await server.read_json(req,limit),calls
        for encoding in ("utf-8","utf-8-sig","utf-16","utf-32"):
            raw=json.dumps(x,ensure_ascii=False).encode(encoding)
            actual,calls=await load(raw,len(raw))
            self.assertEqual(actual,x);self.assertEqual(len(calls),1)
            self.assertEqual(json_digest(actual),sha256(json.dumps(x,sort_keys=True,ensure_ascii=True,
                separators=(",",":"),allow_nan=False).encode("ascii")).hexdigest())
        with self.assertRaisesRegex(ValueError,"too large"):
            await load(b"{}",1,[(b"content-length",b"2")])
        with self.assertRaisesRegex(ValueError,"too large"):
            await load(b"{}",1)
        with self.assertRaisesRegex(ValueError,"mismatch"):
            await load(b"{}",10,[(b"content-length",b"3")])

    def test_private_finish_can_release_encoded_files_without_mutating_public_inputs(self):
        data={"a":"YQ==","b":"AA=="}
        self.assertEqual(server.decode_files(data),{"a":b"a","b":b"\0"})
        self.assertEqual(data,{"a":"YQ==","b":"AA=="})
        self.assertEqual(server.decode_files(data,consume=True),{"a":b"a","b":b"\0"})
        self.assertEqual(data,{})

    async def test_large_posts_serialize_small_calls_bypass_and_cancel_releases(self):
        entered = []
        done = asyncio.Event()
        async def target(scope, receive, send):
            while (await receive()).get("more_body"):
                pass
            entered.append(scope["name"])
            if scope["name"]=="large":
                await done.wait()
        gate = UploadGate(target)
        async def run(name, chunks, declared=True):
            headers=[(b"content-length",str(sum(chunks)).encode())] if declared else []
            async def receive():
                return {"type":"http.request","body":bytes(chunks.pop(0)),"more_body":bool(chunks)}
            await gate(dict(type="http",method="POST",path="/mcp",headers=headers,name=name),receive,None)
        first = asyncio.create_task(run("large",[LARGE_REQUEST]))
        await asyncio.sleep(0)
        second = asyncio.create_task(run("chunked",[LARGE_REQUEST//2,LARGE_REQUEST//2],False))
        await asyncio.sleep(0)
        await asyncio.wait_for(run("small",[32]),2)
        self.assertEqual(entered,["large","small"])
        first.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await first
        await asyncio.wait_for(second,2)
        self.assertEqual(entered,["large","small","chunked"])
        self.assertFalse(gate.slot.locked())
