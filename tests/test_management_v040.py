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
            record={"client_id":cid,"scopes":list(scope),"family_id":family["family_id"],"restore_epoch":family["restore_epoch"],"grant_epoch":family["grant_epoch"],"resource":"https://fixture.invalid/mcp","subject":"owner","expires_at":t+600}
            c.execute("INSERT INTO auth VALUES(?,?,?,?)",("access",hashlib.sha256(token.encode()).hexdigest(),json.dumps(record),t+600))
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
        q=self.m.call(self.token,"skills.verify",{}, "verify-1",self.rev());self.step()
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
        self.assertGreaterEqual(ctl.reserve.stat().st_blocks*512,32*1024*1024)
        with patch.object(ctl,"available",return_value=(1024,16)):
            with self.assertRaises(ValueError):self.s.submit("no_space","synthetic")
            self.s.configure(paused=True)
        self.assertFalse(ctl.reserve.exists());self.assertTrue(ctl.spent.exists())
        self.assertTrue(self.s.settings()["paused"])
        # A restart does not automatically recreate the spent reserve.
        restarted=Store(self.s.path)
        self.assertFalse(restarted.control.valid())
        with self.assertRaises(ValueError):restarted.submit("still_stopped","synthetic")

    def test_disabled_management_token_jobs_survive_and_no_auto_regrant(self):
        self.m.owner_enable(self.owner,self.csrf,False,owner_nonce(self.csrf,"enable:0"))
        with self.assertRaises(ValueError):self.m.call(self.token,"status",{})
        from hub.admin_auth import resolve_actor
        with self.s.db() as c:self.assertEqual(resolve_actor(c,self.token)["kind"],"jobs")
        self.m.owner_enable(self.owner,self.csrf,True,owner_nonce(self.csrf,"enable:1"))
        with self.assertRaises(ValueError):self.m.call(self.token,"status",{})
        new=self.grant()
        self.assertTrue(self.m.call(new,"status",{})["enabled"])

class WireTests(unittest.TestCase):
    def test_synthetic_https_oauth_and_mcp_management_wire(self):
        # Isolated subprocess to avoid global FastMCP environment from legacy tests.
        p=subprocess.run([sys.executable,str(ROOT/"tests"/"_wire_v040.py")],cwd=ROOT,
            env={**os.environ,"PYTHONPATH":str(ROOT),"PYTHONDONTWRITEBYTECODE":"1"},capture_output=True,text=True,timeout=60)
        self.assertEqual(p.returncode,0,p.stdout+"\n"+p.stderr)
        self.assertIn("wire:PASS",p.stdout)
