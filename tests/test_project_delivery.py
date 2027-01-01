"""GitHub project snapshots, collection and durable delivery."""
import unittest
import sys
import tempfile
import base64
from contextlib import nullcontext
from hub.store import Store
from hub.projects import Projects
from fixtures import MockGitHub
import json
from pathlib import Path
import subprocess
from unittest.mock import patch
from starlette.testclient import TestClient
from fixture_app import H
from fixtures import archive
from fixtures import OfflineCLI
from hub import server
from hub import VERSION
from worker import runner
from worker.outbox import Outbox
from concurrent.futures import ThreadPoolExecutor
from fixtures import FakeBuddy
from hub.store import json_digest
from worker.outbox import MAX_PAYLOAD


class ProjectTests(unittest.TestCase):
    def test_streamed_archive_chunk_alignment_and_exact_size_limit(self):
        from hub.projects import encode_archive,ProjectError
        raw=bytes(range(256))*512+b"z"
        for width in (1,2,3,257,65536):
            with self.subTest(width=width):
                self.assertEqual(encode_archive(raw[i:i+width] for i in range(0,len(raw),width)),
                                 base64.b64encode(raw).decode("ascii"))
        with patch("hub.projects.MAX_TOTAL",len(raw)):
            self.assertEqual(encode_archive([raw]),base64.b64encode(raw).decode("ascii"))
            with self.assertRaises(ProjectError):
                encode_archive([raw,b"z"])

    def test_exact_git_branch_ref_rejects_prefix_and_malformed_identity(self):
        from hub.projects import ProjectError
        p=Projects(None)
        good={"ref":"refs/heads/topic/x","object":{"type":"commit","sha":"a"*40}}
        with patch.object(p,"api",return_value=good) as api:
            self.assertEqual(p.branch_sha(None,"owner/repo","topic/x"),"a"*40)
            api.assert_called_once_with(None,"GET","/repos/owner/repo/git/ref/heads/topic/x")
        for error in ([good],{**good,"ref":"refs/heads/topic/x2"},{**good,"object":{"type":"tag","sha":"a"*40}},
                      {**good,"object":{"type":"commit","sha":"not-sha"}}):
            with patch.object(p,"api",return_value=error),self.assertRaises(ProjectError):
                p.branch_sha(None,"owner/repo","topic/x")

    def test_blank_token_edit_preserves_concurrent_owner_rotation(self):
        from contextlib import contextmanager
        from threading import Event
        with tempfile.TemporaryDirectory() as d:
            s=Store(d+"/db");p=Projects(s)
            pid=p.save("before","owner/repo","main","fixture-old")
            writing=Event();original_db=s.db
            @contextmanager
            def observed_db(write=False,kind="new"):
                if write:writing.set()
                with original_db(write,kind) as c:yield c
            # Two legitimate owner edits overlap. The first is holding an
            # uncommitted rotation. The second leaves its token field blank.
            with ThreadPoolExecutor(1) as pool:
                with original_db(True) as c:
                    c.execute("UPDATE projects SET token=? WHERE id=?",("fixture-current",pid))
                    with patch.object(s,"db",observed_db):
                        pending=pool.submit(p.save,"after","owner/repo","main","",pid=pid)
                        self.assertTrue(writing.wait(3))
                    self.assertFalse(pending.done())
                self.assertEqual(pending.result(timeout=5),pid)
            live=p.get(pid)
            self.assertEqual((live["name"],live["token"]),("after","fixture-current"))
            self.assertTrue(p.web_get(pid)["name"]=="after")
            self.assertNotIn("token",p.web_get(pid))
            p.save("explicit","owner/repo","main","fixture-final",pid=pid)
            p.save("blank","owner/repo","main","",pid=pid)
            self.assertEqual(p.get(pid)["token"],"fixture-final")
            with self.assertRaises(ValueError):
                p.save("changed","owner/other","main","",pid=pid)
            self.assertEqual(p.get(pid)["token"],"fixture-final")

    def test_mock_draft_pr_only(self):
        with tempfile.TemporaryDirectory() as d:
            s=Store(d+"/db");p=MockGitHub(s)
            pid=p.save("test","owner/repo","main","test-token")
            t=s.submit("change","change","project",project_id=pid)
            t=s.claim("worker")
            with s.db(True) as c:c.execute("UPDATE tasks SET base_commit='base-sha' WHERE id=?",(t["id"],))
            with self.assertRaises(ValueError):p.save("test","owner/other","main","new-token",pid=pid)
            self.assertNotIn("token",p.list()[0])
            rejected=p.finish(t["id"],t["lease"],"worker",[{"path":".github/workflows/run.yml","base64":"YQ=="}],summary="bad")
            self.assertEqual(rejected["status"],"failed")
            self.assertIn("Protected",rejected["error"])
            self.assertEqual(p.calls,[])
            s.submit("change","change","project",project_id=pid)
            t=s.claim("worker")
            with s.db(True) as c:c.execute("UPDATE tasks SET base_commit='base-sha' WHERE id=?",(t["id"],))
            result=p.finish(t["id"],t["lease"],"worker",[{"path":"README.md","base64":"YQ=="}],summary="done")
            self.assertEqual(result["status"],"succeeded")
            pr=result["pr_url"]
            self.assertTrue(pr.endswith("/pull/1"))
            self.assertEqual(p.calls[-2][2]["ref"],"refs/heads/agent-hub/"+t["id"])
            self.assertEqual(p.calls[-1][2]["base"],"main")
            self.assertTrue(p.calls[-1][2]["draft"])
            self.assertEqual(s.get(t["id"])["pr_url"],pr)
            with self.assertRaises(ValueError):
                p.finish(t["id"],t["lease"],"worker",[],summary="duplicate")
            self.assertEqual(sum(path.endswith("/pulls") for _,path,_ in p.calls),1)


class PublicationTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.s = Store(temp.name + "/db")
        self.p = MockGitHub(self.s)
        pid = self.p.save("repo", "owner/repo", "main", "test-token")
        self.s.submit("change", "change", "project", project_id=pid)
        job = self.s.claim("worker")
        self.args = (job["id"], job["lease"], "worker")
        self.changes = [{"path": "README.md", "base64": "YQ=="}]
        with self.s.db(True) as db:
            db.execute("UPDATE tasks SET base_commit='original' WHERE id=?", (job["id"],))

    def test_late_invalid_change_prevents_all_git_writes(self):
        bad=self.changes+[{"path":".github/workflows/secret.yml","base64":"YQ=="}]
        r=self.p.finish(*self.args,bad)
        self.assertEqual(r["status"],"failed")
        self.assertEqual(self.p.calls,[])

    def test_noncanonical_base64_is_normalized_before_git_publication(self):
        r=self.p.finish(*self.args,[{"path":"file","base64":"AB=="}])
        self.assertEqual(r["status"],"succeeded")
        blob=[kwargs for method,path,kwargs in self.p.calls if path.endswith("/blobs")]
        self.assertEqual(blob,[{"content":"AA==","encoding":"base64"}])

    def test_publish_excludes_cancel_and_other_finishes_until_commit(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Event
        from unittest.mock import patch
        arrived, release = Event(), Event()
        real_finish = self.s.finish

        def before_commit(*args, **kwargs):
            arrived.set()
            if not release.wait(5):
                raise TimeoutError("test stalled")
            return real_finish(*args, **kwargs)

        with ThreadPoolExecutor(1) as pool, patch.object(self.s, "finish", before_commit):
            future = pool.submit(self.p.finish, *self.args, self.changes, summary="done", artifacts={"ok": b"ok"})
            try:
                self.assertTrue(arrived.wait(5))
                partial = self.s.get(self.args[0])
                self.assertEqual(partial["status"], "publishing")
                self.assertFalse(partial["pr_url"])
                self.assertEqual(partial["artifacts"], [])
                with self.assertRaises(ValueError):
                    self.s.cancel(self.args[0])
                with self.assertRaises(ValueError):
                    real_finish(*self.args, "failed")
                with self.assertRaises(ValueError):
                    self.p.finish(*self.args, self.changes, summary="duplicate")
            finally:
                release.set()
            result = future.result(timeout=5)
        self.assertEqual(result["status"], "succeeded")
        self.assertEqual(result["delivery_commit"], "new-commit")
        self.assertEqual(result["artifacts"][0]["name"], "ok")
        self.assertEqual(sum(path.endswith("/pulls") for _,path,_ in self.p.calls), 1)
        self.assertEqual([e["event"] for e in self.s.events()],
                         ["task.queued", "task.started", "task.publishing", "task.succeeded"])

    def test_no_change_no_pr(self):
        r = self.p.finish(*self.args, [], summary="unchanged")
        self.assertEqual(r["status"], "succeeded")
        self.assertFalse(r["pr_url"])
        self.assertEqual(self.p.calls, [])

    def test_archive_diagnostics_exclude_signed_urls(self):
        import httpx
        from hub.projects import project_error
        request=httpx.Request("GET","https://codeload.github.com/demo/?token=private-placeholder")
        response=httpx.Response(403,request=request)
        with self.assertRaises(httpx.HTTPStatusError) as exc:
            response.raise_for_status()
        self.assertEqual(project_error(exc.exception),"GitHub HTTP 403")

    def test_cancel_before_publication(self):
        self.s.cancel(self.args[0])
        r = self.p.finish(*self.args, self.changes, summary="cancelled")
        self.assertEqual(r["status"], "cancelled")
        self.assertEqual(self.p.calls, [])

    def test_publish_timeout_keeps_review_artifact_without_remote_retry(self):
        from unittest.mock import patch
        import httpx
        old_api = self.p.api

        def failure(c, method, path, **kwargs):
            if path.endswith("/pulls"):
                raise httpx.ReadTimeout("private-placeholder")
            return old_api(c, method, path, **kwargs)

        with patch.object(self.p, "api", failure):
            r = self.p.finish(*self.args, self.changes, artifacts={"review": b"A"}, summary="review")
        self.assertEqual(r["status"], "failed")
        self.assertIn("timed out", r["error"])
        self.assertNotIn("private-placeholder", r["error"])
        self.assertEqual(self.s.artifact(r["artifacts"][0]["id"])["data"], b"A")
        with self.assertRaises(ValueError):
            self.s.retry(r["id"])
        with self.assertRaises(ValueError):
            self.p.finish(*self.args, self.changes, summary="duplicate")
        self.assertEqual(sum(path.endswith("/refs") for _,path,_ in self.p.calls), 1)

    def test_bad_artifacts_stop_before_any_github_request(self):
        with self.assertRaises(ValueError):
            self.p.finish(*self.args, self.changes, summary="x", artifacts={"dir": b"x", "dir/f": b"y"})
        self.assertEqual(self.p.calls, [])
        self.assertEqual(self.s.get(self.args[0])["status"], "running")

    def test_expired_publication_cannot_update_branch(self):
        from unittest.mock import patch
        old_api = self.p.api

        def slow(c, method, path, **kwargs):
            if method == "POST" and path.endswith("/commits"):
                with self.s.db(True) as db:
                    db.execute("UPDATE tasks SET lease_until=1")
                self.s.reap()
            return old_api(c, method, path, **kwargs)

        with patch.object(self.p, "api", slow), self.assertRaises(ValueError):
            self.p.finish(*self.args, self.changes, summary="slow")
        self.assertEqual(self.s.get(self.args[0])["status"], "interrupted")
        self.assertFalse(any(path.endswith(("/refs","/pulls")) for _,path,_ in self.p.calls))


class ProjectCollection(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(runner, "ROOT", self.root))
        self.enterContext(patch.object(runner, "HOME", self.root))
        self.store = Store(self.root / "hub.db")
        # The existing 32/33 boundary cases exercise historical task limits;
        # fresh default64 and per-task snapshot behavior have separate tests.
        self.store.configure(git_change_limit=32)
        self.projects = MockGitHub(self.store)
        self.enterContext(patch.object(server, "store", self.store))
        self.enterContext(patch.object(server, "projects", self.projects))
        pid = self.projects.save("fixture", "owner/repo", "main", "fixture")
        self.store.submit("Edit", "Edit files", "project", project_id=pid)
        self.task = self.store.claim("worker", worker_version=VERSION)
        with self.store.db(True) as db:
            db.execute("UPDATE tasks SET base_commit='base' WHERE id=?", (self.task["id"],))
        self.task["project"] = {"archive": archive(), "rules": ""}

    def deliver(self, script):
        box = Outbox(self.root / "outbox")
        client = TestClient(server.app, base_url="https://localhost:8080")
        self.addCleanup(client.close)

        def persist(result):
            box.save({**result, **{k: self.task[k] for k in ("id", "lease", "worker")}})

        def api(action, body):
            reply = client.post("/worker/" + action, headers=H, json=body)
            self.assertEqual(reply.status_code, 200, reply.text[:200])
            return reply.json()

        runner.run_task(self.task, lambda: False, OfflineCLI(script), persist=persist)
        self.assertFalse(list(self.root.glob("job-*")))
        self.assertTrue(Outbox(box.root).reconcile(api))
        self.assertEqual(list(box.root.iterdir()), [])
        return self.store.get(self.task["id"])

    def test_rejected_changes_preserve_report_through_outbox_and_hub(self):
        task = self.deliver(r"""
from pathlib import Path
for i in range(33):
    Path(f'file{i}').write_text('new')
Path('../out/report.txt').write_bytes(b'report\x00\xff\r\n')
""")
        self.assertEqual(task["status"], "failed")
        self.assertIn("Git change count exceeds 32", task["error"])
        self.assertFalse(task["pr_url"])
        self.assertEqual(self.projects.calls, [])
        report, = task["artifacts"]
        self.assertEqual(report["name"], "report.txt")
        page = server.get_artifact(report["id"], encoding="base64")
        self.assertEqual(base64.b64decode(page["data"]), b"report\x00\xff\r\n")

    def test_failed_project_preserves_private_changes_without_publication(self):
        box=Outbox(self.root/'outbox')
        client=TestClient(server.app,base_url="https://localhost:8080")
        self.addCleanup(client.close)
        def persist(result):
            box.save({**result,**{k:self.task[k] for k in ("id","lease","worker")}})
        def api(action,body):
            reply=client.post("/worker/"+action,headers=H,json=body)
            self.assertEqual(reply.status_code,200,reply.text[:200])
            return reply.json()
        script="""from pathlib import Path
import json,sys
Path('README.md').write_text('partial change')
Path('../out/report.txt').write_bytes(b'partial report')
print(json.dumps({'type':'result','result':'failed','_meta':{'codebuddy.ai/sessionCost':{'totalCredits':0.4}}}),flush=True)
sys.exit(3)
"""
        result=runner.run_task(self.task,lambda:False,OfflineCLI(script),persist=persist)
        self.assertEqual(result['status'],'failed');self.assertEqual(result['error'],'CLI exited 3')
        self.assertEqual(result['usage']['credits'],0.4)
        self.assertTrue(result['changes'])
        self.assertTrue(Outbox(box.root).reconcile(api))
        pending,=box.root.glob('*.unresolved')
        body,_=box._read(pending)
        self.assertEqual(body['changes'],result['changes'])
        got=self.store.get(self.task['id'])
        self.assertEqual(got['status'],'failed');self.assertFalse(got['pr_url'])
        self.assertEqual(self.projects.calls,[])
        self.assertIn('report.txt',[x['name'] for x in got['artifacts']])

    def test_bad_ordinary_report_retains_failed_project_changes(self):
        from unittest.mock import patch
        box=Outbox(self.root/'outbox')
        def persist(result):
            box.save({**result,**{k:self.task[k] for k in ("id","lease","worker")}})
        script="""from pathlib import Path
import json,sys
Path('README.md').write_text('recoverable project changes')
with open('../out/oversized-report','wb') as f:f.truncate(8*1024*1024+1)
print(json.dumps({'type':'result','result':'failed','_meta':{'codebuddy.ai/sessionCost':{'totalCredits':0.4}}}),flush=True)
sys.exit(4)
"""
        result=runner.run_task(self.task,lambda:False,OfflineCLI(script),persist=persist)
        self.assertEqual(result['status'],'failed')
        self.assertTrue(result['error'].startswith('CLI exited 4'))
        self.assertIn('Incomplete result collection',result['error'])
        self.assertEqual(result['usage']['credits'],0.4);self.assertFalse(result['pause'])
        self.assertEqual(result['artifacts'],{})
        self.assertEqual([x['path'] for x in result['changes']],['README.md'])
        self.assertFalse(list(self.root.glob('job-*')))
        client=TestClient(server.app,base_url=server.BASE);self.addCleanup(client.close)
        def api(action,body):
            r=client.post('/worker/'+action,headers=H,json=body)
            self.assertEqual(r.status_code,200,r.text)
            return r.json()
        self.assertTrue(Outbox(box.root).reconcile(api))
        record,=box.root.glob('*.unresolved')
        body,_=box._read(record)
        self.assertEqual(body['changes'],result['changes'])
        self.assertEqual(self.projects.calls,[])
        for ordinary in ("Path('../out/repo-review.patch').touch()","\nfor i in range(33):Path('../out',str(i)).touch()"):
            script="from pathlib import Path\nPath('README.md').write_text('changed')\n"+ordinary
            result=runner.run_task(self.task,lambda:False,OfflineCLI(script))
            self.assertEqual(result['status'],'failed');self.assertTrue(result['changes']);self.assertFalse(result['pause'])
            self.assertNotIn('repo-review.patch',result['artifacts'])

    def test_partial_timeout_and_secondary_collection_preserve_primary_error(self):
        script="from pathlib import Path\nimport time\nPath('README.md').write_text('partial')\n"
        result=runner.run_task({**self.task,'timeout':0.5},lambda:False,OfflineCLI(script+"time.sleep(4)"))
        self.assertEqual(result['status'],'failed');self.assertIn('timed out',result['error']);self.assertTrue(result['changes'])
        class InvalidResultCLI:
            def command(self,task,prompt):
                return [sys.executable,"-c",script+"print('{\"type\":\"result\",\"is_error\":true,\"result\":\"failed\"}')"]
        invalid=runner.run_task(self.task,lambda:False,InvalidResultCLI())
        self.assertEqual(invalid['status'],'failed');self.assertIn('Invalid CLI result',invalid['error']);self.assertTrue(invalid['changes'])
        result=runner.run_task(self.task,lambda:True,OfflineCLI(script))
        self.assertEqual(result['status'],'cancelled');self.assertEqual(result['changes'],[])
        with patch.object(runner,'collect_results',return_value='Git change count exceeds 32'):
            failed=runner.run_task(self.task,lambda:False,OfflineCLI("import sys;sys.exit(7)"))
        self.assertEqual(failed['status'],'failed');self.assertTrue(failed['error'].startswith('CLI exited 7'))
        self.assertIn('Git change count',failed['error']);self.assertFalse(failed['pause'])
        with patch.object(runner,'collect_results',return_value='workspace storage failure'):
            failed=runner.run_task(self.task,lambda:False,OfflineCLI("import sys;sys.exit('login required')"))
        self.assertTrue(failed['pause']);self.assertNotIn('pause_reason',failed)
        self.assertTrue(failed['error'].startswith('CLI exited 1'));self.assertIn('storage failure',failed['error'])

    def test_change_boundary_and_unsafe_changes(self):
        result = runner.run_task(self.task, lambda: False, OfflineCLI("""
from pathlib import Path
for i in range(32):
    Path(f'file{i}').touch()
"""))
        self.assertEqual(result["status"], "succeeded", result["error"])
        self.assertEqual(len(result["changes"]), 32)
        for invalid in ("Path('link').symlink_to('README.md')",
                        "Path('bad\\nname').touch()",
                        "with open('large', 'wb') as f: f.truncate(8*1024*1024+1)"):
            with self.subTest(invalid=invalid):
                cli = OfflineCLI("from pathlib import Path\nPath('../out/report').write_bytes(b'ok')\n" + invalid)
                result = runner.run_task(self.task, lambda: False, cli)
                self.assertEqual(result["status"], "failed")
                self.assertFalse(result["pause"])
                self.assertEqual(result["changes"], [])
                self.assertEqual(result["artifacts"], {"report": "b2s="})

    def test_both_working_and_staged_sizes_are_bounded(self):
        repo = self.root / "repo"
        repo.mkdir()
        runner.git(repo, "init", "-q")
        (repo / ".gitattributes").write_text("*.txt text eol=lf\n")
        base = runner.stage_tree(repo)
        for name in ("a.txt", "b.txt"):
            (repo / name).write_bytes(b"x\r\n")
        tree = runner.stage_tree(repo)
        # Six working bytes, four staged. Neither budget may mask the other.
        with patch.object(runner, "MAX_TOTAL", 5), self.assertRaises(runner.ChangeLimitError):
            runner.changes(repo, base, tree)
        for name in ("a.txt", "b.txt"):
            (repo / name).write_bytes(b"")
        with patch.object(runner, "MAX_TOTAL", 3), self.assertRaises(runner.ChangeLimitError):
            runner.changes(repo, base, tree)
        with patch.object(runner, "MAX_FILE", 1), self.assertRaises(runner.ChangeLimitError):
            runner.changes(repo, base, tree)

    def test_storage_fault_takes_priority_and_git_timeout_preserves_files(self):
        def reply(**values):
            return subprocess.CompletedProcess([], 0, stdout=json.dumps(values))

        error = "workspace storage failure"
        for first, second in ((error, reply(collection_error="invalid Git changes")),
                              ("unreadable output", reply(collection_error=error)),
                              (None, subprocess.TimeoutExpired("git", 45))):
            files = reply(artifacts={"report": "b2s="}, collection_error=first, patch_budget=1)
            output = {}
            with patch.object(runner.subprocess, "run", side_effect=[files, second]):
                problem = runner.collect_results(self.root, "base", True, output)
            self.assertEqual(problem, error if first else "collector timed out")
            self.assertEqual(output, {"artifacts": {"report": "b2s="}, "changes": []})

    def source_archive(self, eol, *, raw=False, partial=False):
        # Apply the review patch to the actual source index, never a baseline
        # reconstructed by staging the archive a second time.
        repo = self.root / "source"
        repo.mkdir()
        runner.git(repo, "init", "-q")
        for name in ("edit.txt", "untouched.txt"):
            (repo / name).write_bytes(b"old\r\n" if raw else b"old\n")
        runner.git(repo, "add", "-A")
        attrs = f"*.txt text eol={eol}\n"
        if partial:
            attrs += "hidden export-ignore\n"
            (repo / "hidden").write_text("excluded from snapshots")
            runner.git(repo, "add", "hidden")
        (repo / ".gitattributes").write_text(attrs)
        runner.git(repo, "add", ".gitattributes")
        runner.git(repo, "commit", "-qm", "original")
        archive = runner.git(repo, "archive", "--format=tar.gz", "--prefix=source/", "HEAD")
        self.task["project"].update(archive=base64.b64encode(archive).decode(),
                                    tree=runner.git(repo, "write-tree").decode().strip())
        return repo

    def test_original_crlf_blobs_predate_lf_attributes(self):
        repo = self.source_archive("lf", raw=True)
        self.assertEqual(runner.git(repo, "show", "HEAD:edit.txt"), b"old\r\n")
        for new in (b"old\n", b"new\r\n"):
            with self.subTest(new=new):
                cli = OfflineCLI(f"""from pathlib import Path
import subprocess
Path('edit.txt').write_bytes({new!r})
subprocess.run(["git", "add", "--renormalize", "."], check=True)
""")
                result = runner.run_task(self.task, lambda: False, cli)
                self.assertEqual(result["status"], "succeeded", result["error"])
                self.assertEqual([f["path"] for f in result["changes"]], ["edit.txt"])
                review = self.root / "review.patch"
                review.write_bytes(base64.b64decode(result["artifacts"]["repo-review.patch"]))
                runner.git(repo, "read-tree", "HEAD")
                runner.git(repo, "apply", "--cached", str(review))
                expected = new.replace(b"\r\n", b"\n")
                self.assertEqual(runner.git(repo, "show", ":edit.txt"), expected)
                self.assertEqual(base64.b64decode(result["changes"][0]["base64"]), expected)
                self.assertEqual(runner.git(repo, "show", ":untouched.txt"), b"old\r\n")

    def test_crlf_archive_with_lf_source_blobs(self):
        repo = self.source_archive("crlf")
        cli = OfflineCLI(r"from pathlib import Path; Path('edit.txt').write_bytes(b'new\r\n')")
        result = runner.run_task(self.task, lambda: False, cli)
        self.assertEqual(result["status"], "succeeded", result["error"])
        self.assertEqual([f["path"] for f in result["changes"]], ["edit.txt"])
        review = self.root / "review.patch"
        review.write_bytes(base64.b64decode(result["artifacts"]["repo-review.patch"]))
        runner.git(repo, "apply", "--cached", str(review))
        self.assertEqual(runner.git(repo, "show", ":edit.txt"), b"new\n")

    def test_partial_archive_keeps_changes_but_omits_unverified_patch(self):
        self.source_archive("crlf", partial=True)
        cli = OfflineCLI(r"from pathlib import Path; Path('edit.txt').write_bytes(b'new\r\n')")
        result = runner.run_task(self.task, lambda: False, cli)
        self.assertEqual(result["status"], "succeeded", result["error"])
        self.assertEqual([f["path"] for f in result["changes"]], ["edit.txt"])
        self.assertEqual(base64.b64decode(result["changes"][0]["base64"]), b"new\n")
        self.assertNotIn("repo-review.patch", result["artifacts"])

    def test_patch_applies_to_exact_published_binary_text_and_modes(self):
        task = self.deliver(r"""
from pathlib import Path
Path('.gitattributes').write_bytes(b'*.txt text eol=lf\n')
Path('notes.txt').write_bytes(b'new\r\n')
Path('tool.bin').write_bytes(b'\0\xff\r\n')
Path('tool.bin').chmod(0o755)
Path('README.md').unlink()
""")
        self.assertEqual(task["status"], "succeeded", task["error"])
        artifact, = task["artifacts"]
        self.assertEqual(artifact["name"], "repo-review.patch")
        review = self.root / "review.patch"
        review.write_bytes(self.store.artifact(artifact["id"])["data"])

        repo = self.root / "base"
        repo.mkdir()
        runner.unpack(base64.b64decode(self.task["project"]["archive"]), repo)
        runner.git(repo, "init", "-q")
        runner.git(repo, "add", "-A")
        runner.git(repo, "apply", "--cached", str(review))
        # Compare the entire resulting tree against the Git Data API payload.
        applied = {}
        for line in runner.git(repo, "ls-files", "--stage").decode().splitlines():
            mode, oid, _, name = line.split()
            applied[name] = mode, runner.git(repo, "cat-file", "blob", oid)
        blobs = iter(base64.b64decode(body["content"]) for _, path, body in self.projects.calls
                     if path.endswith("/blobs"))
        tree, = [body["tree"] for _, path, body in self.projects.calls if path.endswith("/trees")]
        self.assertEqual([e["path"] for e in tree if e["sha"] is None], ["README.md"])
        published = {e["path"]: (e["mode"], next(blobs)) for e in tree if e["sha"] is not None}
        self.assertEqual(published, applied)
        self.assertEqual(published["notes.txt"], ("100644", b"new\n"))
        self.assertEqual(published["tool.bin"], ("100755", b"\0\xff\r\n"))


    def test_git_limit_snapshot_and_sixty_four_changes(self):
        self.store.configure(git_change_limit=64)
        self.store.submit("wide","wide","project",project_id=self.task["project_id"])
        self.store.configure(git_change_limit=1)
        with self.store.db(True) as conn:
            conn.execute("UPDATE tasks SET status='failed' WHERE id=?",(self.task["id"],))
        self.task=self.store.claim("worker",worker_version=VERSION)
        self.assertEqual(self.task["git_change_limit"],64)
        self.assertNotIn("git_change_limit",self.store.get(self.task["id"]))
        with self.store.db(True) as conn:
            conn.execute("UPDATE tasks SET base_commit='base' WHERE id=?",(self.task["id"],))
        self.task["project"]={"archive":archive(),"rules":""}
        script="from pathlib import Path\nfor i in range(64):Path(f'extra{i}').touch()"
        result=self.deliver(script)
        self.assertEqual(result["status"],"succeeded",result["error"])
        self.assertTrue(result["pr_url"])
        self.store.submit("narrow","narrow","project",project_id=self.task["project_id"])
        t=self.store.claim("worker",worker_version=VERSION)
        self.assertEqual(t["git_change_limit"],1)
        for limit in (0,65,True,"64"):
            from hub.limits import validate_git_change_limit
            with self.assertRaises(ValueError):validate_git_change_limit(limit)

    def test_legacy_database_task_keeps_32_change_limit(self):
        with tempfile.TemporaryDirectory() as d:
            path=Path(d)/"db"
            store=Store(path)
            t=store.submit("old","old")
            with store.db(True) as conn:
                conn.execute("ALTER TABLE tasks DROP COLUMN git_change_limit")
                conn.execute("DELETE FROM settings WHERE key='git_change_limit'")
            reopened=Store(path)
            self.assertEqual(reopened.settings()["git_change_limit"],64)
            self.assertEqual(reopened.claim("worker")["git_change_limit"],32)

    def test_sixty_five_worker_and_hub_bounds_and_recovery(self):
        import io,tarfile
        from worker.recovery import export_changes
        self.task["git_change_limit"]=64
        script="from pathlib import Path"+chr(10)+"for i in range(65):Path(f'extra{i}').touch()"
        result=runner.run_task(self.task,lambda:False,OfflineCLI(script))
        self.assertEqual(result["status"],"failed")
        self.assertIn("64",result["error"])
        # Raw and normalized collectors independently enforce the same cap.
        repo=self.root/"raw-bound";repo.mkdir()
        runner.git(repo,"init","-q");runner.git(repo,"commit","--allow-empty","-qm","base")
        baseline=runner.git(repo,"write-tree").decode().strip()
        for i in range(65):(repo/f"entry{i}").touch()
        with self.assertRaises(runner.ChangeLimitError):runner.stage_tree(repo,baseline,64)
        with self.assertRaises(runner.ChangeLimitError):runner.changes(repo,baseline,git_limit=64)
        with self.store.db(True) as conn:
            conn.execute("UPDATE tasks SET git_change_limit=64 WHERE id=?",(self.task["id"],))
        bogus=[{"path":f"wide{i}","mode":"100644","base64":"YQ=="} for i in range(65)]
        terminal=self.projects.finish(self.task["id"],self.task["lease"],self.task["worker"],bogus)
        self.assertEqual(terminal["status"],"failed")
        self.assertFalse(self.projects.calls)
        # Recovery is review-only and allows a previously legal wide result,
        # even when the new configured limit is lower.
        box=Outbox(self.root/"wide-recovery");aid="d"*32
        changes=[{"path":f"file{i}","mode":"100644","base64":"YQ=="} for i in range(64)]
        path=box.save({"id":aid,"worker":"fixture","lease":"fixture","changes":changes})
        path.rename(path.with_suffix(".unresolved"))
        out=io.BytesIO();export_changes(box.root,aid,out);out.seek(0)
        with tarfile.open(fileobj=out,mode="r:") as archive:
            manifest=json.load(archive.extractfile("manifest.json"))
            self.assertEqual(len(manifest["changes"]),64)
        aid="e"*32;path=box.save({"id":aid,"worker":"fixture","lease":"fixture","changes":changes+[{"path":"last","mode":"100644","base64":""}]})
        path.rename(path.with_suffix(".unresolved"))
        with self.assertRaises(ValueError):export_changes(box.root,aid,io.BytesIO())

class DeliveryV030(unittest.TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory();self.addCleanup(temp.cleanup)
        self.root=Path(temp.name)
        self.s=Store(self.root/"db")
        self.p=MockGitHub(self.s)
        self.box=Outbox(self.root/"outbox")
        self.enterContext(patch.object(server,"store",self.s))
        self.enterContext(patch.object(server,"projects",self.p))
        self.client=TestClient(server.app,base_url="https://localhost:8080")
        self.addCleanup(self.client.close)
    def call(self,action,payload):
        result=self.client.post("/worker/"+action,headers=H,json=payload)
        self.assertEqual(result.status_code,200,result.text)
        return result.json()
    def make_job(self,project=False):
        if project:
            pid=self.p.save("offline fixture","owner/repo","main","test-token")
            job=self.s.submit("change","change","project",project_id=pid,request_id="req-project")
        else:job=self.s.submit("job","offline fixture",request_id="req-job")
        claimed=self.s.claim("fixture-worker")
        self.assertEqual(claimed["id"],job["id"])
        if project:
            with self.s.db(True) as c:c.execute("UPDATE tasks SET base_commit='fixture-sha' WHERE id=?",(job["id"],))
        return claimed
    def output(self,task,project=False):
        return {"id":task["id"],"worker":task["worker"],"lease":task["lease"],"status":"succeeded",
                "summary":"verified","artifacts":{"report.txt":"b2s="},
                "changes":[{"path":"README.md","base64":"YQ=="}] if project else [],
                "usage":{"credits":0,"credit_status":"known","actual_models":["fixture-model"]}}
    def test_concurrent_request_replay_and_intentional_repeat(self):
        def submit(i):
            return self.s.submit("same","same",files={"a":b"fixture"},request_id="same-request")
        with ThreadPoolExecutor(8) as pool:results=list(pool.map(submit,range(8)))
        self.assertEqual(len({r["id"] for r in results}),1)
        self.assertEqual(sum(r.get("replayed",False) for r in results),7)
        with self.assertRaisesRegex(ValueError,"different content"):
            self.s.submit("same","same",files={"a":b"changed"},request_id="same-request")
        with ThreadPoolExecutor(4) as pool:
            claimed=list(pool.map(self.s.claim,["a","b","c","d"]))
        self.assertEqual(sum(x is not None for x in claimed),1)
        self.assertEqual(len(self.s.list()),1)
        self.assertNotEqual(results[0]["id"],self.s.submit("same","same",files={"a":b"fixture"},request_id="new-request")["id"])
    def test_replay_survives_default_changes_and_hub_reopen(self):
        job=self.s.submit("same","same",request_id="stable")
        self.s.configure(timeout=31,model="changed")
        restored=Store(self.root/"db")
        self.assertEqual(restored.submit("same","same",request_id="stable")["id"],job["id"])
        with self.assertRaisesRegex(ValueError,"different content"):
            restored.submit("same","same",execution={"model":"other"},request_id="stable")
    def test_recover_without_rerunning_cli_after_first_send_lost(self):
        job=self.make_job()
        calls=[]
        def persist(output):
            calls.append("persist")
            self.assertTrue(any(runner.ROOT.glob("job-*")))
            self.box.save({"id":job["id"],"worker":job["worker"],"lease":job["lease"],**output})
        out=runner.run_task(job,lambda:False,FakeBuddy(),persist=persist)
        self.assertEqual(out["status"],"succeeded")
        def lost(action,body):
            if action=="finish":raise TimeoutError("request not sent")
            return self.call(action,body)
        with self.assertRaises(TimeoutError):self.box.reconcile(lost)
        self.assertEqual(self.s.get(job["id"])["status"],"running")
        self.assertEqual(len(list(self.box.root.glob("*.pending"))),1)
        reopened=Outbox(self.box.root)
        self.assertTrue(reopened.reconcile(self.call))
        self.assertEqual(calls,["persist"])
        result=self.s.get(job["id"])
        self.assertEqual(result["status"],"succeeded")
        self.assertEqual(len(result["artifacts"]),1)
        self.assertEqual(self.s.artifact(result["artifacts"][0]["id"])["data"],b"verified artifact")
        self.assertEqual(len(list(reopened.root.glob("*.pending"))),0)
    def test_ack_lost_after_project_publication_no_second_pr(self):
        job=self.make_job(project=True)
        payload=self.output(job,project=True);self.box.save(payload)
        calls=[]
        def lost(action,body):
            answer=self.call(action,body)
            if action=="finish":
                calls.append(action)
                raise TimeoutError("HTTP response lost after commit")
            return answer
        with self.assertRaises(TimeoutError):self.box.reconcile(lost)
        self.assertEqual(self.s.get(job["id"])["status"],"succeeded")
        self.assertEqual(sum(path.endswith("/pulls") for _,path,_ in self.p.calls),1)
        self.assertTrue(Outbox(self.box.root).reconcile(self.call))
        self.assertEqual(calls,["finish"])
        self.assertEqual(sum(path.endswith("/pulls") for _,path,_ in self.p.calls),1)
        self.assertEqual(self.call("finish",payload)["state"],"acknowledged")
        conflict=self.client.post("/worker/finish",headers=H,json={**payload,"summary":"changed"})
        self.assertEqual(conflict.status_code,409)
        self.assertEqual(conflict.json()["state"],"conflict")
        self.assertEqual(sum(path.endswith("/pulls") for _,path,_ in self.p.calls),1)
        self.assertEqual(len(self.s.get(job["id"])["artifacts"]),1)
    def test_expired_lease_preserves_private_unresolved_without_overwrite(self):
        job=self.make_job();payload=self.output(job);self.box.save(payload)
        with self.s.db(True) as c:c.execute("UPDATE tasks SET lease_until=1 WHERE id=?",(job["id"],))
        self.s.reap()
        self.assertTrue(self.box.reconcile(self.call))
        self.assertEqual(self.s.get(job["id"])["status"],"interrupted")
        self.assertEqual(len(list(self.box.root.glob("*.unresolved"))),1)
        self.assertTrue((self.box.root/(job["id"]+".unresolved")).is_file())
        self.assertEqual(len(self.s.get(job["id"])["artifacts"]),0)
        self.assertEqual(self.box.root.stat().st_mode&0o777,0o700)
    def test_pending_publication_waits_without_resending(self):
        job=self.make_job(project=True);body=self.output(job,project=True);self.box.save(body)
        with self.s.db(True) as c:c.execute("UPDATE tasks SET status='publishing' WHERE id=?",(job["id"],))
        calls=[]
        def api(action,payload):calls.append(action);return self.call(action,payload)
        self.assertFalse(self.box.reconcile(api))
        self.assertEqual(calls,["receipt"])
        self.assertEqual(len(list(self.box.root.glob("*.pending"))),1)
        self.assertEqual(self.p.calls,[])
    def test_capacity_reservation_and_receipt_authorization(self):
        limited=Outbox(self.root/"limited",max_bytes=MAX_PAYLOAD,max_records=1)
        with limited.reserve() as a:
            self.assertTrue(a)
            with limited.reserve() as b:self.assertFalse(b)
        with limited.reserve() as c:self.assertTrue(c)
        task=self.make_job()
        receipt={k:self.output(task)[k] for k in ("id","lease","worker")}
        receipt["payload_hash"]=json_digest(self.output(task))
        denial=self.client.post("/worker/receipt",json=receipt);self.assertEqual(denial.status_code,401)
        self.assertEqual(self.call("receipt",receipt)["state"],"pending")
        self.assertEqual(self.call("receipt",{**receipt,"lease":"other"})["state"],"stale")

    def test_other_slot_delivers_while_first_publish_blocks(self):
        from threading import Event
        self.s.configure(concurrency=2)
        first=self.make_job()
        self.s.submit("second","second",request_id="second")
        second=self.s.claim("fixture-other")
        self.box.save(self.output(first));self.box.save(self.output(second))
        arrived,release=Event(),Event()
        def delayed(action,body):
            if action=="finish" and body["id"]==first["id"]:
                arrived.set()
                if not release.wait(5):raise TimeoutError("fixture stalled")
            return self.call(action,body)
        with ThreadPoolExecutor(2) as pool:
            a=pool.submit(self.box.reconcile,delayed,first["id"])
            try:
                self.assertTrue(arrived.wait(5))
                b=pool.submit(self.box.reconcile,delayed,second["id"])
                self.assertFalse(b.result(timeout=5))
                self.assertEqual(self.s.get(second["id"])["status"],"succeeded")
                self.assertEqual(self.s.get(first["id"])["status"],"running")
            finally:release.set()
            self.assertTrue(a.result(timeout=5))
        self.assertEqual(self.s.get(first["id"])["status"],"succeeded")
    def test_backup_gate_rejects_new_submission_but_replay_is_read_safe(self):
        from hub.maintenance import gate
        original=self.s.submit("original","original",request_id="original")
        token="a"*32
        gate(self.s.path,"acquire",token)
        self.assertTrue(self.s.status()["maintenance"])
        self.assertNotIn("backup_lock",self.s.status()["settings"])
        self.assertEqual(self.s.submit("original","original",request_id="original")["id"],original["id"])
        with self.assertRaisesRegex(ValueError,"maintenance"):
            self.s.submit("new","new",request_id="new")
        self.assertIsNone(self.s.claim("fixture"))
        gate(self.s.path,"release",token)
        self.assertIsNotNone(self.s.claim("fixture"))


if __name__ == "__main__":
    unittest.main()
