import unittest,tempfile,base64
from contextlib import nullcontext
from hub.store import Store
from hub.projects import Projects

class MockGitHub(Projects):
    def __init__(self,s):
        super().__init__(s);self.calls=[]
    def client(self,p):return nullcontext(None)
    def api(self,c,method,path,**kwargs):
        self.calls.append((method,path,kwargs.get("json",{})))
        if "/git/commits/" in path:return {"tree":{"sha":"base-tree"}}
        if path.endswith("/blobs"):return {"sha":"blob"}
        if path.endswith("/trees"):return {"sha":"new-tree"}
        if path.endswith("/commits"):return {"sha":"new-commit"}
        if path.endswith("/refs"):return {"ref":"refs/heads/task"}
        if path.endswith("/pulls"):return {"html_url":"https://github.com/owner/repo/pull/1"}
        raise AssertionError(path)
class ProjectTests(unittest.TestCase):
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


if __name__=="__main__":unittest.main()
