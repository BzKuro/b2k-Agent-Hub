"""Offline regression for submission retries and durable delivery through HTTP."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from starlette.testclient import TestClient

from test_hub import FakeBuddy, H
from test_projects import MockGitHub
from hub import server
from hub.store import Store, json_digest
from worker.outbox import Outbox, MAX_PAYLOAD
from worker import runner

class DeliveryV030(unittest.TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory();self.addCleanup(temp.cleanup)
        self.root=Path(temp.name)
        self.s=Store(self.root/"db")
        self.p=MockGitHub(self.s)
        self.box=Outbox(self.root/"outbox")
        self.enterContext(patch.object(server,"store",self.s))
        self.enterContext(patch.object(server,"projects",self.p))
        self.client=TestClient(server.app,base_url="http://localhost:8080")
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
