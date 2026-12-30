"""Real SQLite + deterministic protected Skill manager and private API fixtures.
No account, inference request, real project, or production credential.
"""
import asyncio
import contextlib
import hashlib
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from hub.store import Store
from hub import admin_protocol as P
from hub.management import Management,meta,admission,owner_nonce
from hub.admin_auth import create_family,downgrade_management
from worker.admin_store import SkillManager
from worker.admin_coordinator import Coordinator,DrainGate
from worker.outbox import Outbox

ROOT=pathlib.Path(__file__).resolve().parents[1]
IMAGE_H="sha256:"+"a"*64
IMAGE_W="sha256:"+"b"*64

class ManagementTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.path=pathlib.Path(self.tmp.name)
        self.s=Store(self.path/"hub.sqlite3");self.m=Management(self.s)
        self.m.set_expected_images(IMAGE_H,IMAGE_W)
        self.owner="1"*64;self.csrf="2"*64
        self.s.auth_put("admin",self.owner,{"csrf":self.csrf,"origin":"https://fixture.invalid"},int(time.time())+600)
        self.manager=SkillManager(self.path/"managed",model_probe_callback=lambda:[{"id":"fixture-flash","name":"Fixture Flash","credits":"x0.00","windows":[],"efforts":[]}])
        self.outbox=Outbox(self.path/"outbox")
        self.c=Coordinator(self.manager,self.outbox,self.api,lambda info:None,P.CLI_PIN,IMAGE_W,lambda:"")
        self.addCleanup(self.close)
        self.c.loop_once()
        self.m.owner_enable(self.owner,self.csrf,True,owner_nonce(self.csrf,"enable:1"))
        self.token=self.grant()
    def close(self):
        with contextlib.suppress(Exception):os.close(self.c.delivery.fd)
        with contextlib.suppress(Exception):self.manager.close()
    def grant(self,groups=P.GROUPS,scope=("jobs","offline_access","worker.manage")):
        t=int(time.time());cid=os.urandom(8).hex();token=os.urandom(32).hex()
        self.s.auth_put("client",cid,{"client_id":cid})
        with self.s.db(True) as c:
            family=create_family(c,cid,list(scope),t,groups=groups if "worker.manage" in scope else (),expires=t+600,approval_hash="a"*64 if "worker.manage" in scope else "")
            # Match the actual issuer's mutually linked, unique access and
            # refresh records, rather than fabricating an orphan family.
            access_key=hashlib.sha256(token.encode()).hexdigest()
            refresh_key=hashlib.sha256(os.urandom(32)).hexdigest()
            attrs={"client_id":cid,"scopes":list(scope),"family_id":family["family_id"],"restore_epoch":family["restore_epoch"],"grant_epoch":family["grant_epoch"],"subject":"owner","expires_at":t+600}
            record={**attrs,"resource":"https://fixture.invalid/mcp","paired":refresh_key}
            c.execute("INSERT INTO auth VALUES(?,?,?,?)",("access",access_key,json.dumps(record),t+600))
            c.execute("INSERT INTO auth VALUES(?,?,?,?)",("refresh",refresh_key,json.dumps({**attrs,"paired":access_key}),t+600))
        return token
    def api(self,action,body):
        f={"admin/observe":self.m.worker_observe,"admin/claim":self.m.worker_claim,"admin/begin":self.m.worker_begin,
            "admin/receipt":self.m.worker_receipt,"admin/finish":self.m.worker_finish,
            "admin/no-effect":self.m.worker_no_effect,"admin/abort":self.m.worker_abort}
        return f[action](body)
    def rev(self):
        with self.s.db() as c:return meta(c)["revision"]
    def status(self,oid):
        return self.m.call(self.token,"operation.status",{"operation_id":oid})
    def install(self,name="tdd",rid="install-1"):
        payload={"skill_id":name,"package_digest":P.PACKAGE_DIGESTS[name],"expected_generation":self.manager.snapshot()["generation"]}
        return self.m.call(self.token,"skills.install",payload,rid,self.rev()),payload
    def step(self):
        for _ in range(5):self.c.loop_once()
    def test_single_entry_install_verify_disable_and_idempotency(self):
        r,p=self.install();self.assertEqual(r["state"],"queued");self.assertFalse(self.manager.snapshot()["skills"][0]["enabled"])
        self.step()
        self.assertEqual(self.status(r["operation_id"])["state"],"succeeded")
        self.assertTrue(self.manager.snapshot()["skills"][0]["enabled"])
        same=self.m.call(self.token,"skills.install",p,"install-1",0)
        self.assertEqual(same["operation_id"],r["operation_id"])
        with self.assertRaises(ValueError):self.m.call(self.token,"skills.install",{**p,"expected_generation":"f"*64},"install-1",self.rev())
        q=self.m.call(self.token,"skills.verify",{}, "verify-1",self.rev())
        api=self.c.api
        def verify_api(action,body):
            reply=api(action,body)
            if action=="admin/finish":
                with self.s.db() as c:
                    self.assertEqual(admission(c)["worker_quiescent"],"{}")
                    self.assertEqual(c.execute("SELECT quiescent FROM mgmt_worker WHERE id=1").fetchone()[0],0)
            return reply
        self.c.api=verify_api;self.step();self.c.api=api
        result=self.status(q["operation_id"])["result"]
        self.assertEqual(result["invocation_evidence"],"not_tested")
        self.assertTrue(all(x["invocation_observed"]=="unknown" for x in result["skills"]))
        d=self.m.call(self.token,"skills.disable",{"skill_id":"tdd","expected_generation":self.manager.snapshot()["generation"]},"disable-1",self.rev());self.step()
        self.assertEqual(self.status(d["operation_id"])["state"],"succeeded")
        self.assertFalse(self.manager.snapshot()["skills"][0]["enabled"])
    def test_risk_proposal_exact_owner_approval_and_revision(self):
        q=self.m.call(self.token,"models.refresh",{},"catalog-1",self.rev());self.step()
        self.assertEqual(self.status(q["operation_id"])["state"],"succeeded")
        self.assertEqual(self.s.catalog_status()["models"][0]["id"],"fixture-flash")
        req=self.m.call(self.token,"models.configure",{"model":"fixture-flash","enabled_models":["fixture-flash"],"model_policy":True},"models-1",self.rev())
        self.assertTrue(req["approval_required"]);pid=req["proposal_id"]
        self.assertFalse(self.s.settings()["model_policy"])
        pre=self.m.owner_preview(self.owner,pid)
        with self.assertRaises(ValueError):self.m.owner_approve(self.owner,self.csrf,pid,pre["expires"],pre["effect_digest"],"f"*64)
        r=self.m.owner_approve(self.owner,self.csrf,pid,pre["expires"],pre["effect_digest"],pre["signature"])
        self.assertEqual(r["state"],"succeeded");self.assertTrue(self.s.settings()["model_policy"])
        # Exact same grant actor retains result after owner approval.
        self.assertEqual(self.status(r["operation_id"])["state"],"succeeded")
        self.assertEqual(self.m.owner_approve(self.owner,self.csrf,pid,pre["expires"],pre["effect_digest"],pre["signature"])["operation_id"],r["operation_id"])
        stale=self.m.call(self.token,"settings.update",{"daily_limit":50},"increase",self.rev())
        before=self.m.owner_preview(self.owner,stale["proposal_id"])
        self.s.configure(timeout=1700)
        with self.assertRaises(ValueError):self.m.owner_approve(self.owner,self.csrf,stale["proposal_id"],before["expires"],before["effect_digest"],before["signature"])
    def test_jobs_proposal_has_no_effect_or_private_revision(self):
        jobs=self.grant(groups=(),scope=("jobs","offline_access"))
        with self.assertRaises(ValueError):self.m.call(jobs,"settings.get",{})
        with self.assertRaises(ValueError):self.m.call(jobs,"queue.pause",{},"job-pause",self.rev())
        r=self.m.call(jobs,"queue.pause",{},"job-pause")
        self.assertEqual(set(r),{"proposal_id","state","approval_required"});self.assertFalse(self.s.settings()["paused"])
        status=self.m.call(jobs,"operation.status",{"operation_id":r["proposal_id"]})
        self.assertEqual(set(status),{"proposal_id","state","approval_required"})
        p=self.m.owner_preview(self.owner,r["proposal_id"])
        self.m.owner_approve(self.owner,self.csrf,r["proposal_id"],p["expires"],p["effect_digest"],p["signature"])
        self.assertTrue(self.s.settings()["paused"])
    def test_revocation_wins_before_H_and_no_effect(self):
        r,p=self.install()
        self.c.loop_once()   # first drain request
        # Observe quiescence manually to hold claim before begin.
        snap=self.manager.snapshot()
        reply=self.m.worker_observe({**self.c.identity(),"protocol":1,"release":__import__("hub").VERSION,"cli_version":P.CLI_PIN,"image_id":IMAGE_W,
           "epoch":self.c.epoch,"quiescent":True,"ordinary_outbox_empty":True,"management_unresolved":False,"inventory":snap})
        claim=self.m.worker_claim({**self.c.identity(),"epoch":self.c.epoch})["operation"]
        self.assertIsNotNone(claim);body=self.c.body(claim)
        intent=self.manager.prepare(claim["operation"],claim["payload"],claim["op_id"],claim["fingerprint"])
        with self.s.db(True) as c:downgrade_management(c)
        self.assertIsNone(self.m.worker_begin({**body,"before":intent["before"],"after":intent["after"]})["permit"])
        self.assertEqual(self.manager.snapshot()["generation"],snap["generation"])
        self.assertEqual(self.manager.reconcile(claim["op_id"])["outcome"],"failed_no_effect")
        with self.assertRaises(ValueError):self.m.call(self.token,"skills.list",{})
    def test_begin_ack_loss_never_applies(self):
        old=self.manager.snapshot()["generation"];r,_=self.install()
        original=self.c.api
        def fail(action,body):
            ans=original(action,body)
            if action=="admin/begin":raise TimeoutError("synthetic lost begin ACK")
            return ans
        self.c.api=fail
        with self.assertRaises(TimeoutError):
            for _ in range(5):self.c.loop_once()
        self.assertEqual(self.manager.snapshot()["generation"],old)
        self.c.api=original;self.step()
        self.assertEqual(self.status(r["operation_id"])["state"],"failed")
        self.assertEqual(self.manager.snapshot()["generation"],old)
        self.assertEqual(self.c.delivery.items(),[])
    def test_finish_ack_loss_reboot_receipt_not_reexecution(self):
        r,_=self.install();original=self.c.api
        def fail(action,body):
            ans=original(action,body)
            if action=="admin/finish":raise TimeoutError("synthetic lost finish ACK")
            return ans
        self.c.api=fail
        with self.assertRaises(TimeoutError):
            for _ in range(5):self.c.loop_once()
        generation=self.manager.snapshot()["generation"];instance=self.manager.instance_id;oldboot=self.manager.boot_id
        self.close()
        self.manager=SkillManager(self.path/"managed")
        self.c=Coordinator(self.manager,self.outbox,self.api,lambda info:None,P.CLI_PIN,IMAGE_W,lambda:"")
        self.assertEqual(self.manager.instance_id,instance);self.assertNotEqual(self.manager.boot_id,oldboot)
        self.step()
        self.assertEqual(self.status(r["operation_id"])["state"],"succeeded")
        self.assertEqual(self.manager.snapshot()["generation"],generation);self.assertEqual(self.c.delivery.items(),[])
    def test_drain_1_and_4_slots_release_ordinary_reserve(self):
        for slots in (1,4):
            with self.subTest(slots=slots):
                name="tdd" if slots==1 else "verification-before-completion"
                self.c.gate.set(False)
                before=self.manager.snapshot()["generation"]
                with contextlib.ExitStack() as stack:
                    for _ in range(slots):
                        self.assertTrue(stack.enter_context(self.c.gate.ordinary()))
                        self.assertTrue(stack.enter_context(self.outbox.reserve()))
                    r,_=self.install(name,"drain:"+str(slots))
                    self.c.loop_once();self.assertEqual(self.manager.snapshot()["generation"],before)
                    self.assertEqual(self.outbox.reserved,slots)
                    with self.c.gate.ordinary() as allowed:self.assertFalse(allowed)
                self.assertEqual(self.outbox.reserved,0)
                self.step();self.assertEqual(self.status(r["operation_id"])["state"],"succeeded")
    def test_bad_fields_size_unbound_worker_and_no_raw_proposal(self):
        with self.assertRaises(ValueError):P.strict_json(b'{"op":1,"op":2}')
        with self.assertRaises(ValueError):P.validate_payload("skills.install",{"skill_id":"tdd","package_digest":"f"*64,"expected_generation":"a"*64})
        with self.assertRaises(ValueError):P.validate_payload("status",{"shell":"x"})
        with self.assertRaises(ValueError):P.validate_payload("settings.update",{"daily_limit":True})
        with self.assertRaises(ValueError):P.validate_payload("skills.verify",{"skill_id":"../../x"})
        with self.assertRaises(ValueError):self.m.worker_claim({"instance_id":"0"*32,"boot_id":"0"*32,"epoch":self.c.epoch})
        with self.assertRaises(ValueError):self.m.call(self.token,"settings.update",{"max_turns":100},"x"*129,self.rev())
    def test_observed_model_price_change_stops_queued_and_claimed_jobs(self):
        def catalog(price):
            self.s.catalog_request()
            j=self.s.catalog_claim("fixture","","")
            self.s.catalog_finish("fixture",j["id"],j["lease"],[{"id":"fixture-flash","credits":price}],"")
        catalog("x0.00")
        self.s.configure(enabled_models=["fixture-flash"],model="fixture-flash",model_policy=True)
        queued=self.s.submit("queued","synthetic")
        catalog("x0.03")
        self.assertIsNone(self.s.claim("fixture"))
        self.assertEqual(self.s.get(queued["id"])["status"],"failed")
        job=self.s.submit("claimed","synthetic");task=self.s.claim("fixture")
        self.assertEqual(job["id"],task["id"])
        # Simulate a newly observable price change without any model request.
        with self.s.db(True) as c:
            catalog=self.s.settings(c)["catalog"];catalog[0]["credits"]="x0.04"
            c.execute("UPDATE settings SET value=? WHERE key='catalog'",(json.dumps(catalog),))
        self.assertFalse(self.s.authorize_launch(job["id"],task["lease"],"fixture")["allowed"])
    def test_freeze_blocks_external_stoploss_and_auth_but_local_stop_retained(self):
        from hub.maintenance import admission as admission_gate
        epoch="e"*32
        admission_gate(self.s.path,"begin",epoch)
        with self.assertRaises(ValueError):self.m.call(self.token,"queue.pause",{},"external-stop")
        with self.assertRaises(ValueError):self.s.configure(paused=True)
        with self.assertRaises(ValueError):self.s.auth_put("admin","3"*64,{"csrf":"x"},int(time.time())+30)
        admission_gate(self.s.path,"local-stop",epoch)
        self.assertTrue(self.s.settings()["paused"])
        with self.s.db() as c:self.assertEqual(admission(c)["mode"],"freezing")

    def test_physical_control_reserve_stops_new_and_preserves_stoploss(self):
        from unittest.mock import patch
        ctl=self.s.control
        self.assertTrue(ctl.valid())
        self.assertGreaterEqual(ctl.reserve.stat().st_blocks*512,16*1024*1024)
        self.assertGreaterEqual(ctl.receipt_reserve.stat().st_blocks*512,16*1024*1024)
        self.assertEqual(ctl.status()["reserved_inodes"],64)
        with patch.object(ctl,"available",return_value=(1024,16)):
            with self.assertRaises(ValueError):self.s.submit("no_space","synthetic")
            self.s.configure(paused=True)
        self.assertFalse(ctl.reserve.exists());self.assertTrue(ctl.spent.exists())
        self.assertTrue(self.s.settings()["paused"])
        # A restart does not automatically recreate the spent reserve.
        restarted=Store(self.s.path)
        self.assertFalse(restarted.control.valid())
        with self.assertRaises(ValueError):restarted.submit("still_stopped","synthetic")

    def test_low_space_four_large_results_cannot_consume_control_reserve(self):
        from unittest.mock import patch
        from hub.control_space import DeferredDelivery
        self.s.configure(concurrency=4)
        jobs=[self.s.submit("fixture","synthetic") for _ in range(4)]
        tasks=[self.s.claim("fixture-"+str(i)) for i in range(4)]
        self.assertTrue(all(tasks))
        ctl=self.s.control
        large={"a.bin":b"a"*(8*1024*1024),"b.bin":b"b"*(8*1024*1024)}
        with patch.object(ctl,"available",return_value=(1024,0)):
            for i,t in enumerate(tasks):
                with self.assertRaises(DeferredDelivery):
                    self.s.finish(t["id"],t["lease"],"fixture-"+str(i),"succeeded",artifacts=large)
            self.assertTrue(ctl.valid())
            self.s.configure(paused=True)
            self.m.owner_enable(self.owner,self.csrf,False,owner_nonce(self.csrf,"enable:0"))
        self.assertTrue(self.s.settings()["paused"])
        self.assertFalse(ctl.group_valid("stoploss"))
        self.assertTrue(ctl.group_valid("admin_reconcile"))
        with self.s.db() as c:
            self.assertEqual(c.execute("SELECT COUNT(*) FROM files WHERE kind='output'").fetchone()[0],0)
            self.assertEqual(c.execute("SELECT COUNT(*) FROM tasks WHERE status='running'").fetchone()[0],4)
            self.assertEqual(meta(c)["enabled"],0)
            from hub.admin_auth import resolve_actor
            self.assertEqual(resolve_actor(c,self.token)["kind"],"jobs")
    def test_ordinary_and_admin_reserve_separate_receipt_commit(self):
        from unittest.mock import patch
        from hub.control_space import DeferredDelivery
        r,_=self.install()
        # Keep H/F normal, force pressure only at exact management receipt.
        real=self.c.api
        ctl=self.s.control
        def api(action,b):
            if action=="admin/finish":
                with patch.object(ctl,"available",return_value=(1024,0)):
                    ans=real(action,b)
                    self.assertTrue(ctl.group_valid("stoploss"))
                    with self.s.db() as c:
                        self.assertEqual(admission(c)["worker_quiescent"],"{}")
                        self.assertEqual(c.execute("SELECT quiescent FROM mgmt_worker WHERE id=1").fetchone()[0],0)
                    return ans
            return real(action,b)
        self.c.api=api
        self.step()
        self.assertEqual(self.status(r["operation_id"])["state"],"succeeded")
        self.assertFalse(ctl.group_valid("admin_reconcile"))
        self.assertTrue(ctl.group_valid("stoploss"))
        with patch.object(ctl,"available",return_value=(1024,0)):self.s.configure(paused=True)
        self.assertTrue(self.s.settings()["paused"])
    def test_owner_management_summary_and_authorized_detail(self):
        oid="a"*32;stamp=int(time.time())
        with self.s.db(True) as c:
            m=meta(c)
            for op,b,r in (("skills.verify",oid,{"evidence":"private-detail"}),
                           ("storage.inspect","b"*32,{"cache_plan_id":"c"*64,"reclaimable_count":1,
                                                      "reclaimable_bytes":100,"private":"extra-detail"})):
                c.execute("""INSERT INTO mgmt_ops(op_id,actor_kind,actor_key,request_id,fingerprint,operation,payload,
                    expected_revision,catalog_generation,restore_epoch,state,created,deadline,result,finished)
                    VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (b,"owner","owner",b,"f"*64,op,"{}",m["revision"],m["catalog_generation"],
                     m["restore_epoch"],"committed_confirmed",stamp,stamp,json.dumps(r),stamp))
        full=self.m.owner_view(self.owner)["operations"]
        compact=self.m.owner_view(self.owner,summary=True)["operations"]
        self.assertEqual([x["operation_id"] for x in compact],[x["operation_id"] for x in full])
        self.assertEqual(compact[0]["result"],{"cache_plan_id":"c"*64,"reclaimable_count":1,"reclaimable_bytes":100})
        self.assertEqual(compact[1]["result"],{})
        self.assertEqual(self.m.owner_operation(self.owner,oid),full[1])
        self.s.auth_put("admin","expired",{"csrf":"fixture","origin":"https://fixture.invalid"},stamp-10)
        with self.assertRaises(ValueError):self.m.owner_operation("expired",oid)
        with self.assertRaises(ValueError):self.m.owner_operation(self.owner,"d"*32)

    def test_legacy_catalog_refresh_owner_even_management_disabled(self):
        self.m.owner_enable(self.owner,self.csrf,False,owner_nonce(self.csrf,"enable:0"))
        self.s.configure(paused=True)
        before=self.rev()
        with self.assertRaises(ValueError):self.m.owner_catalog_refresh("bad",self.csrf)
        self.m.owner_catalog_refresh(self.owner,self.csrf)
        self.assertGreater(self.rev(),before)
        j=self.s.catalog_claim("fixture","","")
        self.assertIsNotNone(j)
        self.assertIsNone(self.s.claim("fixture"))
        self.s.catalog_finish("fixture",j["id"],j["lease"],[{"id":"fixture-flash","credits":"x0.00"}],"")
        self.assertEqual(self.s.catalog_status()["models"][0]["id"],"fixture-flash")
    def test_old_health_evidence_cannot_clear_new_fence(self):
        from hub.management import health_stop
        self.step()
        with self.s.db() as c:old=admission(c)["epoch"]
        with self.s.db(True) as c:health_stop(c,"fixture")
        with self.assertRaisesRegex(ValueError,"Health recovery"):
            self.m.owner_catalog_refresh(self.owner,self.csrf)
        # Attempt to reuse a previously observed epoch, even same second.
        self.m.worker_observe({**self.c.identity(),"protocol":1,"release":__import__("hub").VERSION,"cli_version":P.CLI_PIN,"image_id":IMAGE_W,
            "epoch":old,"quiescent":True,"ordinary_outbox_empty":True,"management_unresolved":False,"inventory":self.manager.snapshot()})
        prop=self.m.owner_request(self.owner,self.csrf,"queue.clear_health",{},"old-proof")
        pre=self.m.owner_preview(self.owner,prop["proposal_id"])
        with self.assertRaises(ValueError):self.m.owner_approve(self.owner,self.csrf,prop["proposal_id"],pre["expires"],pre["effect_digest"],pre["signature"])
        self.step()
        pre=self.m.owner_preview(self.owner,prop["proposal_id"])
        result=self.m.owner_approve(self.owner,self.csrf,prop["proposal_id"],pre["expires"],pre["effect_digest"],pre["signature"])
        self.assertEqual(result["state"],"succeeded")
    def test_migrated_queued_price_baseline_and_single_launch_permit(self):
        self.s.catalog_request();j=self.s.catalog_claim("fixture","","")
        self.s.catalog_finish("fixture",j["id"],j["lease"],[{"id":"fixture-flash","credits":"x0.00"}],"")
        self.s.configure(model="fixture-flash",enabled_models=["fixture-flash"],model_policy=True)
        job=self.s.submit("old","synthetic")
        with self.s.db(True) as c:c.execute("DELETE FROM task_policy_snapshots WHERE task_id=?",(job["id"],))
        self.s=Store(self.s.path)
        with self.s.db() as c:self.assertEqual(c.execute("SELECT source FROM task_policy_snapshots WHERE task_id=?",(job["id"],)).fetchone()[0],"migration_baseline")
        task=self.s.claim("fixture")
        first=self.s.authorize_launch(task["id"],task["lease"],"fixture")
        self.assertTrue(first["allowed"]);self.assertRegex(first["permit_id"],P.ID)
        self.assertFalse(self.s.authorize_launch(task["id"],task["lease"],"fixture")["allowed"])
        self.s.configure(paused=True)
        self.assertFalse(self.s.authorize_launch(task["id"],task["lease"],"fixture")["allowed"])
        self.s.finish(task["id"],task["lease"],"fixture","failed",error="synthetic")
        self.s.configure(paused=False)
        t=self.s.claim("fixture")
        new=self.s.submit("new","synthetic");t=self.s.claim("fixture")
        self.s.configure(paused=True)
        self.assertFalse(self.s.authorize_launch(t["id"],t["lease"],"fixture")["allowed"])
        with self.s.db() as c:self.assertEqual(c.execute("SELECT COUNT(*) FROM task_launch_permits").fetchone()[0],1)
    def test_concurrent_launch_authorizations_single_winner_and_expiry_no_popen(self):
        from unittest.mock import patch
        job=self.s.submit("fixture","synthetic");task=self.s.claim("fixture")
        b=Barrier(4)
        def launch():
            b.wait();return self.s.authorize_launch(job["id"],task["lease"],"fixture")
        with ThreadPoolExecutor(max_workers=4) as pool:
            outcomes=list(pool.map(lambda _:launch(),range(4)))
        self.assertEqual(sum(bool(x["allowed"]) for x in outcomes),1)
        from worker import runner
        class Stub:
            def command(self,task,prompt):return [sys.executable,"-c","pass"]
        @contextlib.contextmanager
        def late_guard():
            # Model CLI must not launch if local guard delayed the Popen
            # until after the durable short permission window.
            clock.side_effect=None;clock.return_value=1000
            yield ""
        with tempfile.TemporaryDirectory() as d,patch.object(runner,"ROOT",pathlib.Path(d)),patch.object(runner.time,"monotonic",return_value=1) as clock,patch.object(runner.subprocess,"Popen") as proc:
            result=runner.run_task({"mode":"text","instruction":"fixture","timeout":5},lambda:False,Stub(),
                launch_guard=late_guard,authorize_launch=lambda:{"allowed":True,"permit_id":"a"*32,"expires_at":int(time.time())+3})
            proc.assert_not_called();self.assertIn("expired",result["error"])
    def test_unresolved_receipt_retries_do_not_grow_audit_or_release_reserve(self):
        r,_=self.install()
        self.c.loop_once()
        self.m.worker_observe({**self.c.identity(),"protocol":1,"release":__import__("hub").VERSION,"cli_version":P.CLI_PIN,"image_id":IMAGE_W,
            "epoch":self.c.epoch,"quiescent":True,"ordinary_outbox_empty":True,"management_unresolved":False,"inventory":self.manager.snapshot()})
        claim=self.m.worker_claim({**self.c.identity(),"epoch":self.c.epoch})["operation"]
        body=self.c.body(claim)
        intent=self.manager.prepare(claim["operation"],claim["payload"],claim["op_id"],claim["fingerprint"])
        permit=self.m.worker_begin({**body,"before":intent["before"],"after":intent["after"]})["permit"]
        # A synthetic uncertain report, no actual effect. Preserve first
        # unknown evidence and don't append audit records on retries.
        receipt={k:permit[k] for k in ("op_id","permit_id","fingerprint","instance_id","boot_id","before","after")}
        receipt.update(outcome="needs_recovery",journal_commitment="a"*64,result={"code":"synthetic_unknown"},observed=None,applied=False)
        self.assertEqual(self.m.worker_finish({**body,"receipt":receipt})["state"],"needs_recovery")
        with self.s.db() as c:before=c.execute("SELECT COUNT(*) FROM mgmt_audit").fetchone()[0]
        from unittest.mock import patch
        with patch.object(self.s.control,"available",return_value=(1024,0)):
            for commitment in ("a","b","c"):
                self.assertEqual(self.m.worker_finish({**body,"receipt":{**receipt,"journal_commitment":commitment*64}})["state"],"needs_recovery")
        with self.s.db() as c:
            self.assertEqual(c.execute("SELECT COUNT(*) FROM mgmt_audit").fetchone()[0],before)
            self.assertEqual(json.loads(c.execute("SELECT result FROM mgmt_ops WHERE op_id=?",(claim["op_id"],)).fetchone()[0])["commitment"],"a"*64)
        self.assertTrue(self.s.control.valid())
    def test_management_page_and_logical_budget(self):
        from hub.management import management_usage,ensure_management_budget
        from unittest.mock import patch
        with self.s.db() as c:
            usage=management_usage(c)
            self.assertGreater(usage["page_bytes"],0)
            self.assertGreater(usage["logical_bytes"],0)
        with patch("hub.management.management_usage",return_value={"logical_bytes":16*1024*1024,"page_bytes":0}):
            with self.assertRaises(ValueError):self.m.call(self.token,"settings.update",{"timeout":100},"no-budget",self.rev())
            self.assertTrue(self.m.call(self.token,"queue.pause",{},"control-budget")["result"])
            self.assertTrue(self.s.settings()["paused"])
    def test_disabled_management_token_jobs_survive_and_no_auto_regrant(self):
        self.m.owner_enable(self.owner,self.csrf,False,owner_nonce(self.csrf,"enable:0"))
        with self.assertRaises(ValueError):self.m.call(self.token,"status",{})
        from hub.admin_auth import resolve_actor
        with self.s.db() as c:self.assertEqual(resolve_actor(c,self.token)["kind"],"jobs")
        self.m.owner_enable(self.owner,self.csrf,True,owner_nonce(self.csrf,"enable:1"))
        # The old authority did not return. A valid jobs family may now
        # request a new pairing, but gets no private status/revision.
        challenge=self.m.call(self.token,"status",{})
        self.assertEqual(challenge["state"],"pairing_required")
        self.assertNotIn("revision",challenge)
        new=self.grant()
        self.assertTrue(self.m.call(new,"status",{})["enabled"])

    def pair(self,jobs,groups=P.GROUPS):
        r=self.m.call(jobs,"status",{})
        self.assertEqual(r["state"],"pairing_required")
        self.assertNotIn("revision",r)
        self.assertNotIn("worker",r)
        preview=self.m.owner_pair_preview(self.owner,self.csrf,r["challenge"])
        self.assertEqual(preview["details"]["family_id"],r["family_id"])
        with self.assertRaises(ValueError):self.m.owner_pair_approve(self.owner,self.csrf,r["challenge"],"invalid",groups,86400)
        self.m.owner_pair_approve(self.owner,self.csrf,r["challenge"],preview["nonce"],groups,86400)
        with self.assertRaises(ValueError):self.m.owner_pair_approve(self.owner,self.csrf,r["challenge"],preview["nonce"],groups,86400)
        return r["family_id"]

    def test_pair_revoke_before_h_and_regrant_never_replays_operation(self):
        jobs=self.grant(scope=("jobs","offline_access"))
        family=self.pair(jobs)
        other=self.grant(scope=("jobs","offline_access"))
        with self.assertRaises(ValueError):self.m.call(other,"skills.list",{})
        self.assertEqual(self.m.call(jobs,"status",{})["revision"],self.rev())
        old_generation=self.manager.snapshot()["generation"]
        payload={"skill_id":"tdd","package_digest":P.PACKAGE_DIGESTS["tdd"],"expected_generation":old_generation}
        r=self.m.call(jobs,"skills.install",payload,"paired-install",self.rev())
        self.c.loop_once()
        self.m.worker_observe({**self.c.identity(),"protocol":1,"release":__import__("hub").VERSION,"cli_version":P.CLI_PIN,"image_id":IMAGE_W,
           "epoch":self.c.epoch,"quiescent":True,"ordinary_outbox_empty":True,"management_unresolved":False,"inventory":self.manager.snapshot()})
        claim=self.m.worker_claim({**self.c.identity(),"epoch":self.c.epoch})["operation"]
        self.assertIsNotNone(claim)
        body=self.c.body(claim)
        intent=self.manager.prepare(claim["operation"],claim["payload"],claim["op_id"],claim["fingerprint"])
        self.m.owner_revoke(self.owner,self.csrf,family,owner_nonce(self.csrf,"revoke:"+family))
        self.assertIsNone(self.m.worker_begin({**body,"before":intent["before"],"after":intent["after"]})["permit"])
        self.assertEqual(self.manager.snapshot()["generation"],old_generation)
        self.assertEqual(self.manager.reconcile(claim["op_id"])["outcome"],"failed_no_effect")
        # New explicit pairing with same family, even same request ID,
        # cannot retrieve or reuse the earlier grant's operation identity.
        self.assertEqual(self.pair(jobs),family)
        with self.assertRaises(ValueError):self.m.call(jobs,"operation.status",{"operation_id":r["operation_id"]})
        proposal=self.m.call(jobs,"settings.update",{"daily_limit":100},"risk-1",self.rev())
        self.m.owner_revoke(self.owner,self.csrf,family,owner_nonce(self.csrf,"revoke:"+family))
        self.pair(jobs)
        pre=self.m.owner_preview(self.owner,proposal["proposal_id"])
        with self.assertRaises(ValueError):self.m.owner_approve(self.owner,self.csrf,proposal["proposal_id"],pre["expires"],pre["effect_digest"],pre["signature"])
        self.assertNotEqual(self.s.settings()["daily_limit"],100)

    def test_pair_h_already_committed_only_reconciles_after_revoke(self):
        jobs=self.grant(scope=("jobs","offline_access"))
        family=self.pair(jobs)
        generation=self.manager.snapshot()["generation"]
        r=self.m.call(jobs,"skills.install",{"skill_id":"tdd","package_digest":P.PACKAGE_DIGESTS["tdd"],"expected_generation":generation},"paired-install",self.rev())
        self.c.loop_once()
        self.m.worker_observe({**self.c.identity(),"protocol":1,"release":__import__("hub").VERSION,"cli_version":P.CLI_PIN,"image_id":IMAGE_W,
           "epoch":self.c.epoch,"quiescent":True,"ordinary_outbox_empty":True,"management_unresolved":False,"inventory":self.manager.snapshot()})
        claim=self.m.worker_claim({**self.c.identity(),"epoch":self.c.epoch})["operation"]
        body=self.c.body(claim)
        intent=self.manager.prepare(claim["operation"],claim["payload"],claim["op_id"],claim["fingerprint"])
        begin={**body,"before":intent["before"],"after":intent["after"]}
        permit=self.m.worker_begin(begin)["permit"]
        self.m.owner_revoke(self.owner,self.csrf,family,owner_nonce(self.csrf,"revoke:"+family))
        with self.assertRaises(ValueError):self.m.worker_begin(begin)
        receipt=self.manager.apply(intent,permit)
        fin=self.m.worker_finish({**body,"receipt":receipt})
        self.assertEqual(fin["state"],"committed_confirmed")
        self.assertEqual(self.m.worker_finish({**body,"receipt":receipt}),fin)
        self.assertNotEqual(self.manager.snapshot()["generation"],generation)
        with self.assertRaises(ValueError):self.m.call(jobs,"operation.status",{"operation_id":r["operation_id"]})

    def test_modern_maintenance_status_and_pairing_freeze(self):
        jobs=self.grant(scope=("jobs","offline_access"))
        self.assertFalse(self.s.status()["maintenance"])
        for mode in ("freezing","sealed","recovery","open"):
            with self.s.db() as c:
                c.execute("UPDATE mgmt_admission SET mode=? WHERE id=1",(mode,))
            self.assertEqual(self.s.status()["maintenance"],mode!="open")
            if mode!="open":
                with self.assertRaises(ValueError):self.m.call(jobs,"status",{})
        self.s.configure(paused=True)
        self.assertFalse(self.s.status()["maintenance"])
        with self.s.db(True) as c:c.execute("INSERT INTO settings VALUES('backup_lock',?)",(json.dumps("f"*32),))
        self.assertTrue(self.s.status()["maintenance"])

class WireTests(unittest.TestCase):
    def test_synthetic_https_oauth_and_mcp_management_wire(self):
        # Isolated subprocess to avoid global FastMCP environment from legacy tests.
        p=subprocess.run([sys.executable,str(ROOT/"tests"/"_wire_v040.py")],cwd=ROOT,
            env={**os.environ,"PYTHONPATH":str(ROOT),"PYTHONDONTWRITEBYTECODE":"1"},capture_output=True,text=True,timeout=60)
        self.assertEqual(p.returncode,0,p.stdout+"\n"+p.stderr)
        self.assertIn("wire:PASS",p.stdout)
    def test_synthetic_https_current_family_pairing_wire(self):
        p=subprocess.run([sys.executable,str(ROOT/"tests"/"_wire_v040.py"),"--pairing"],cwd=ROOT,
            env={**os.environ,"PYTHONPATH":str(ROOT),"PYTHONDONTWRITEBYTECODE":"1"},capture_output=True,text=True,timeout=60)
        self.assertEqual(p.returncode,0,p.stdout+"\n"+p.stderr)
        self.assertIn("pairing-wire:PASS",p.stdout)
