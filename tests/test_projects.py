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
            with self.assertRaises(ValueError):p.publish(t["id"],t["lease"],"worker",[{"path":".github/workflows/run.yml","base64":"YQ=="}],"bad")
            self.assertEqual(p.calls,[])
            pr=p.publish(t["id"],t["lease"],"worker",[{"path":"README.md","base64":"YQ=="}],"done")
            self.assertTrue(pr.endswith("/pull/1"))
            self.assertEqual(p.calls[-2][2]["ref"],"refs/heads/agent-hub/"+t["id"])
            self.assertEqual(p.calls[-1][2]["base"],"main")
            self.assertTrue(p.calls[-1][2]["draft"])
            self.assertEqual(s.finish(t["id"],t["lease"],"worker","succeeded")["pr_url"],pr)
if __name__=="__main__":unittest.main()
