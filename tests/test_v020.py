"""v0.2 policy, accounting, migration and draft continuation regressions."""
import json, tempfile, unittest, sqlite3, time, pathlib, os
from contextlib import nullcontext
from hub.store import Store
from hub.projects import Projects
from worker.runner import WorkBuddy, result_text, reported_usage
from worker.catalog import discover

class Version020(unittest.TestCase):
    def setUp(self):
        self.d=tempfile.TemporaryDirectory()
        self.addCleanup(self.d.cleanup)
        self.s=Store(self.d.name+"/db")
    def catalog(self,items=None):
        self.s.catalog_request()
        job=self.s.catalog_claim("w","2.192.0","ready")
        self.assertIsNotNone(job)
        self.assertIsNone(self.s.claim("other"))
        self.assertIsNone(self.s.catalog_claim("other","",""))
        with self.assertRaises(ValueError):self.s.catalog_finish("other",job["id"],job["lease"],[],"")
        self.s.catalog_finish("w",job["id"],job["lease"],items or [{"id":"fast","name":"Fast","efforts":["low"]},{"id":"slow","name":"Slow"}],"")
        self.assertNotIn("lease",self.s.catalog_status()["refresh"])
    def test_models_snapshot_and_drift(self):
        self.catalog()
        self.s.configure(model_policy=True,enabled_models=["fast"],model="fast",max_turns=8,context_window="64k",effort="low")
        with self.assertRaises(ValueError):self.s.submit("x","x",execution={"model":"slow"})
        with self.assertRaises(ValueError):self.s.submit("x","x",execution={"context_window":"1k"})
        with self.assertRaises(ValueError):self.s.submit("x","x",execution={"effort":"high"})
        a=self.s.submit("x","x");self.s.configure(max_turns=12)
        t=self.s.claim("w")
        self.assertEqual(t["model"],"fast");self.assertEqual(t["max_turns"],8)
        self.assertEqual(t["context_window"],"64k")
        cmd=WorkBuddy().command(t,"brief");self.assertIn("stream-json",cmd);self.assertIn("--effort",cmd);self.assertIn("--context-window",cmd)
        self.s.finish(a["id"],t["lease"],"w","succeeded",reported_usage={"input_tokens":21976,"output_tokens":4,"credits":0,"garbage":"secret"})
        u=self.s.usage_totals();self.assertEqual(u["totals"]["credits"],0);self.assertEqual(u["totals"]["input_tokens"],21976);self.assertEqual(u["reported_tasks"],1)
        b=self.s.submit("y","y");self.catalog([{"id":"slow","name":"Slow"}]);self.assertIsNone(self.s.claim("w"));self.assertEqual(self.s.get(b["id"])["status"],"failed")
    def test_context_and_cross_project(self):
        p=Projects(self.s)
        a=p.save("A","o/a","main","token")
        b=p.save("B","o/b","main","token")
        task=self.s.submit("accepted","x","project",project_id=a);t=self.s.claim("w")
        r=self.s.finish(task["id"],t["lease"],"w","succeeded",summary="approved context",artifacts={"a.txt":b"file"})
        self.s.review(task["id"],"accepted")
        with self.assertRaises(ValueError):self.s.submit("other","x","project",project_id=b,artifact_ids=[r["artifacts"][0]["id"]])
        x=self.s.submit("next","x","project",project_id=a);t=self.s.claim("w")
        self.assertIn("approved context",t["handoff"])
        self.s.finish(x["id"],t["lease"],"w","failed")
        self.s.submit("independent","x","project",project_id=a,execution={"context_mode":"independent"});t=self.s.claim("w")
        self.assertEqual(t["handoff"],"")
        self.s.finish(t["id"],t["lease"],"w","failed")
        p.save("A","o/a","main","",pid=a,enabled=False)
        with self.assertRaises(ValueError):self.s.submit("disabled","x","project",project_id=a)
    def test_migration(self):
        d=self.s.path
        with self.s.db(True) as c:
            for col in ("options","handoff","usage","delivery_repo","delivery_branch","delivery_commit","delivery_base"):
                c.execute("ALTER TABLE tasks DROP COLUMN "+col)
            for col in ("options","enabled","last_check"):c.execute("ALTER TABLE projects DROP COLUMN "+col)
            c.execute("INSERT INTO tasks(id,title,instruction,mode,executor,origin,status,created,timeout) VALUES('old','old','old','text','workbuddy','web','succeeded',0,30)")
            c.execute("INSERT INTO projects VALUES('p','test','o/r','main','old-token','','')")
            c.execute("INSERT INTO files VALUES('f','old','output','a',X'31',1,'hash')")
            c.execute("INSERT INTO auth VALUES('client','old-client','{}',0)")
        migrated=Store(d)
        self.assertEqual(migrated.get("old")["options"],{})
        self.assertEqual(migrated.artifact("f")["data"],b"1")
        self.assertEqual(Projects(migrated).get("p")["token"],"old-token")
        self.assertIsNotNone(migrated.auth_get("client","old-client"))
        self.assertEqual(Store(d).get("old")["status"],"succeeded")
    def test_stream_and_missing_cost(self):
        raw='{"type":"system"}\n'+json.dumps({"type":"result","result":"B2K_OK","session_id":"fake","usage":{"input_tokens":21976,"output_tokens":4,"cache_read_input_tokens":1280},"_meta":{"codebuddy.ai/sessionCost":{"totalCredits":0.25}}})+"\n"
        self.assertEqual(result_text(raw),("B2K_OK","fake"))
        self.assertEqual(reported_usage(raw)["credits"],0.25)
        self.assertNotIn("credits",reported_usage('{"type":"result","result":"ok","usage":{"input_tokens":2}}'))
        self.assertEqual(reported_usage("not json"),{})
        with self.assertRaises(ValueError):result_text('{"type":"system"}\n{"type":"tool_result","result":"not final"}')
    def test_acp_probe(self):
        from worker import runner
        root=pathlib.Path(self.d.name);binary=root/"codebuddy"
        binary.write_text("""#!/usr/bin/env python3
import sys,json
for line in sys.stdin:
 m=json.loads(line)
 if m['method']=='initialize':r={'protocolVersion':1}
 elif m['method']=='session/new':r={'models':{'availableModels':[{'modelId':'verified','name':'Verified','credits':'x0.1','maxInputTokens':64000,'effortOptions':['low']}]}}
 else:raise SystemExit(99)
 print(json.dumps({'jsonrpc':'2.0','id':m['id'],'result':r}),flush=True)
""")
        binary.chmod(0o755)
        env=dict(os.environ,PATH=str(root)+":"+os.environ["PATH"])
        models=discover(root,env,{},lambda p:None,runner.kill)
        self.assertEqual(models[0]["id"],"verified")
    def test_draft_continuation(self):
        class Remote(Projects):
            head="old";draft=True
            def client(self,p):return nullcontext(None)
            def api(self,c,method,path,**kwargs):
                if path.endswith("/pulls/1"):return {"state":"open","draft":self.draft,"head":{"ref":"agent-hub/original","sha":self.head,"repo":{"full_name":"o/r"}},"base":{"ref":"main"}}
                if "/git/commits/" in path:return {"tree":{"sha":"tree"}}
                if path.endswith("/blobs"):return {"sha":"blob"}
                if path.endswith("/trees"):return {"sha":"tree2"}
                if path.endswith("/commits"):return {"sha":"new"}
                if method=="PATCH" and path.endswith("/agent-hub/original"):
                    assert kwargs["json"]["force"] is False
                    self.head=kwargs["json"]["sha"];return {}
                raise AssertionError((method,path))
        p=Remote(self.s);pid=p.save("repo","o/r","main","token")
        a=self.s.submit("original","x","project",project_id=pid);t=self.s.claim("w")
        self.s.finish(t["id"],t["lease"],"w","succeeded")
        with self.s.db(True) as c:c.execute("UPDATE tasks SET pr_url='https://github.com/o/r/pull/1',delivery_repo='o/r',delivery_branch='agent-hub/original',delivery_commit='old',delivery_base='main' WHERE id=?",(a["id"],))
        child=self.s.follow_up(a["id"],"fix",artifact_ids=[]);t=self.s.claim("w")
        with self.s.db(True) as c:c.execute("UPDATE tasks SET base_commit='old' WHERE id=?",(t["id"],))
        p.draft=False
        rejected=p.finish(t["id"],t["lease"],"w",[{"path":"README.md","base64":"YQ=="}],summary="fix")
        self.assertEqual(rejected["status"],"failed")
        self.assertIn("Draft PR changed",rejected["error"])
        self.assertEqual(p.head,"old")
        p.draft=True
        self.s.follow_up(a["id"],"fix",artifact_ids=[]);t=self.s.claim("w")
        with self.s.db(True) as c:c.execute("UPDATE tasks SET base_commit='old' WHERE id=?",(t["id"],))
        done=p.finish(t["id"],t["lease"],"w",[{"path":"README.md","base64":"YQ=="}],summary="fix")
        self.assertEqual(done["status"],"succeeded")
        self.assertEqual(done["pr_url"],"https://github.com/o/r/pull/1")
        self.assertEqual(p.head,"new")
        self.assertEqual(self.s.get(t["id"])["delivery_commit"],"new")
