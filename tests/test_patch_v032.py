"""v0.3.2 regression: no network, account, VPS or model calls."""
import asyncio
import errno
import io
import json
import os
from pathlib import Path
import re
import tempfile
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from threading import Event
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from starlette.applications import Starlette
from starlette.routing import Route
from starlette.testclient import TestClient

from test_hub import H
from hub import VERSION, server
from hub.auth import OAuth
from hub.projects import Projects
from hub.store import Store, json_digest
from hub.web import install_web, AUTH_FORM_LIMIT, ACTION_FORM_LIMIT
from worker import runner
from worker.outbox import Outbox


class IdleManagementFixture:
    def __init__(self,*args,**kwargs):
        from worker.admin_coordinator import DrainGate
        self.gate=DrainGate();self.gate.set(False)
    def run(self):pass
    def snapshot_plugin(self):return None

class ClaimVersionTests(unittest.TestCase):
    def setUp(self):
        d=tempfile.TemporaryDirectory();self.addCleanup(d.cleanup)
        self.s=Store(Path(d.name)/"db")
        self.enterContext(patch.object(server,"store",self.s))
        self.client=TestClient(server.app,base_url="http://localhost:8080")
        self.addCleanup(self.client.close)

    def call(self,action,body):
        r=self.client.post("/worker/"+action,headers=H,json=body)
        self.assertEqual(r.status_code,200,r.text)
        return r.json()

    def test_mismatch_and_unknown_block_tasks_and_catalog(self):
        job=self.s.submit("fixture","offline")
        self.s.catalog_request()
        for extra in ({}, {"worker_version":""}, {"worker_version":"0.3.1"},
                      {"worker_version":"0.3.4"}):
            result=self.call("claim",{"worker":"old","version":"2.192.0",**extra})
            self.assertIsNone(result["task"])
            self.assertNotIn("maintenance",result)
            self.assertEqual(result["blocked"],"worker_version_mismatch")
            self.assertEqual(result["hub_version"],VERSION)
            self.assertEqual(self.s.get(job["id"])["status"],"queued")
            self.assertEqual(self.s.catalog_status()["refresh"]["status"],"queued")
            self.assertEqual(self.s.status()["today_started"],0)
            self.assertIn("版本不一致",self.s.status()["workers"][0]["info"])
        worker={"worker":"correct","version":"2.192.0","worker_version":VERSION}
        catalog=self.call("claim",worker)["maintenance"]
        self.call("catalog",{"worker":"correct","id":catalog["id"],"lease":catalog["lease"],
                             "items":[{"id":"fixture"}]})
        self.assertEqual(self.call("claim",worker)["task"]["id"],job["id"])

    def test_existing_old_worker_can_report_receipt_and_finish(self):
        original=self.s.submit("previous","offline")
        # Recreate an already-issued lease from the previously running release.
        old=self.s.claim("old","2.192.0","running","0.3.1")
        self.assertEqual(old["id"],original["id"])
        identity={k:old[k] for k in ("id","lease","worker")}
        body={**identity,"status":"succeeded","summary":"offline fixture",
              "artifacts":{"r.txt":"b2s="},"usage":{"credits":0,"credit_status":"known"}}
        receipt={**identity,"payload_hash":json_digest(body)}
        self.assertEqual(self.call("receipt",receipt)["state"],"pending")
        self.assertFalse(self.call("heartbeat",identity)["cancel"])
        self.assertEqual(self.call("finish",body)["state"],"acknowledged")
        self.assertEqual(self.call("receipt",receipt)["state"],"acknowledged")
        self.assertEqual(self.call("finish",body)["state"],"acknowledged")
        got=self.s.get(original["id"])
        self.assertEqual(got["status"],"succeeded")
        self.assertEqual(len(got["artifacts"]),1)
        self.assertEqual(self.s.artifact(got["artifacts"][0]["id"])["data"],b"ok")


class WaitTests(unittest.TestCase):
    def test_wait_is_bounded_and_terminal_returns_immediately(self):
        async def check():
            for requested,expected,terminal in ((1,1,False),(19,19,False),
                                                (999,20,False),(0,0,False),(19,0,True)):
                class Clock:
                    value=0
                    def time(self):return self.value
                clock=Clock();slept=[]
                async def sleep(seconds):
                    slept.append(seconds);clock.value+=seconds
                fake_store=SimpleNamespace(get=lambda _:{
                    "status":"succeeded" if terminal else "queued"})
                with patch.object(server,"store",fake_store), \
                     patch.object(server.asyncio,"get_running_loop",return_value=clock), \
                     patch.object(server.asyncio,"sleep",side_effect=sleep):
                    result=await server.wait_task("fixture",requested)
                self.assertEqual(sum(slept),expected)
                self.assertTrue(all(0<seconds<=2 for seconds in slept))
                self.assertEqual(result["status"],"succeeded" if terminal else "queued")
        asyncio.run(check())


class WorkspaceFailureTests(unittest.TestCase):
    def test_outbox_rename_without_durable_fsync_is_not_auto_sent(self):
        with tempfile.TemporaryDirectory() as d:
            box=Outbox(Path(d)/"outbox")
            body={"id":"f"*32,"worker":"fixture","lease":"fixture","status":"failed"}
            original_sync=box._sync_dir;calls=[]
            def sync():
                calls.append(True)
                if len(calls)==2:raise OSError(errno.EIO,"fixture")
                return original_sync()
            with patch.object(box,"_sync_dir",side_effect=sync):
                with self.assertRaises(OSError):box.save(body)
            self.assertEqual(list(box.root.glob("*.pending")),[])
            uncertain=box.root/(body["id"]+".unresolved")
            self.assertEqual(json.loads(uncertain.read_bytes()),body)
            self.assertTrue((box.root/(body["id"]+".guard")).exists())
            self.assertTrue(box.reconcile(lambda *_:self.fail("Sent unconfirmed result")))

    def test_guard_blocks_double_failure_concurrent_scan_and_restart(self):
        with tempfile.TemporaryDirectory() as d:
            box=Outbox(Path(d)/"outbox")
            body={"id":"e"*32,"worker":"fixture","lease":"fixture","status":"failed"}
            original_sync=box._sync_dir;calls=[];at_pending_sync=Event();release=Event();scan_started=Event()
            original_rename=Path.rename
            def sync():
                calls.append(True)
                if len(calls)==2:
                    at_pending_sync.set()
                    if not release.wait(5):raise AssertionError("fixture stalled")
                    raise OSError(errno.EIO,"pending directory sync failed")
                return original_sync()
            def rename(path,target):
                if path.suffix==".pending" and Path(target).suffix==".unresolved":
                    raise OSError(errno.EIO,"quarantine rename failed")
                return original_rename(path,target)
            def scanner():
                scan_started.set()
                return box.reconcile(lambda *_:self.fail("Concurrent send of unconfirmed record"))
            with patch.object(box,"_sync_dir",side_effect=sync),patch.object(Path,"rename",new=rename), \
                 ThreadPoolExecutor(2) as pool:
                write=pool.submit(box.save,body)
                try:
                    self.assertTrue(at_pending_sync.wait(5))
                    read=pool.submit(scanner)
                    self.assertTrue(scan_started.wait(5))
                finally:release.set()
                with self.assertRaises(OSError):write.result(timeout=5)
                self.assertTrue(read.result(timeout=5))
            pending=box.root/(body["id"]+".pending")
            self.assertEqual(json.loads(pending.read_bytes()),body)
            self.assertTrue((box.root/(body["id"]+".guard")).exists())
            self.assertIn("待回传 0 · 待核对 1",box.info())
            restarted=Outbox(box.root,max_records=1)
            self.assertTrue(restarted.reconcile(lambda *_:self.fail("Restart sent unconfirmed result")))
            self.assertTrue(pending.exists())
            with restarted.reserve() as available:self.assertFalse(available)

    def test_confirmed_guard_is_removed_and_result_sendable(self):
        with tempfile.TemporaryDirectory() as d:
            box=Outbox(Path(d)/"outbox")
            body={"id":"d"*32,"worker":"fixture","lease":"fixture","status":"failed"}
            path=box.save(body)
            self.assertTrue(path.exists())
            self.assertFalse((box.root/(body["id"]+".guard")).exists())
            calls=[]
            def api(action,value):
                calls.append(action)
                return {"state":"acknowledged"}
            self.assertTrue(box.reconcile(api))
            self.assertEqual(calls,["receipt"])
            self.assertFalse(path.exists())

    def test_workspace_mkdir_failure_persists_failed_result_without_cli(self):
        saved=[];stopped=[]
        with patch.object(runner.tempfile,"mkdtemp",side_effect=OSError(errno.ENOSPC,"private path")), \
             patch.object(runner.subprocess,"Popen",side_effect=AssertionError("CLI started")) as cli:
            result=runner.run_task({"mode":"text","instruction":"offline","timeout":1},
                                   lambda:False,persist=saved.append,
                                   workspace_failed=lambda:stopped.append(True))
        cli.assert_not_called()
        self.assertEqual(saved,[result])
        self.assertEqual(stopped,[True])
        self.assertEqual(result["status"],"failed")
        self.assertTrue(result["pause"])
        self.assertIn("Workspace initialization failed",result["error"])
        self.assertIn("errno 28",result["error"])
        self.assertNotIn("private path",result["error"])

    def test_second_stage_directory_failure_pauses_without_launch(self):
        for err in (errno.EIO,errno.ENOENT,errno.ENOTDIR):
            with tempfile.TemporaryDirectory() as d,self.subTest(err=err):
                root=Path(d);saved=[];stopped=[]
                original_mkdir=Path.mkdir
                def mkdir(path,*args,**kwargs):
                    if path.name=="out" and path.parent.parent==root:
                        raise OSError(err,"private workspace path")
                    return original_mkdir(path,*args,**kwargs)
                with patch.object(runner,"ROOT",root),patch.object(Path,"mkdir",new=mkdir), \
                     patch.object(runner.subprocess,"Popen",side_effect=AssertionError("CLI started")) as cli:
                    result=runner.run_task({"mode":"text","instruction":"offline","timeout":1},
                            lambda:False,persist=saved.append,workspace_failed=lambda:stopped.append(True))
                cli.assert_not_called()
                self.assertEqual(saved,[result])
                self.assertEqual(stopped,[True])
                self.assertEqual(result["status"],"failed")
                self.assertTrue(result["pause"])
                self.assertIn("Workspace initialization failed",result["error"])
                self.assertIn("errno "+str(err),result["error"])
                self.assertEqual(list(root.iterdir()),[])

    def test_invalid_input_is_not_a_workspace_infrastructure_halt(self):
        with tempfile.TemporaryDirectory() as d,patch.object(runner,"ROOT",Path(d)):
            stopped=[]
            result=runner.run_task({"mode":"text","instruction":"offline","timeout":1,
                         "files":[{"name":"../unsafe","base64":"eA=="}]},
                         lambda:False,workspace_failed=lambda:stopped.append(True))
            self.assertEqual(result["status"],"failed")
            self.assertFalse(result["pause"])
            self.assertEqual(stopped,[])

    def test_health_rechecked_after_preparation_and_heartbeat_at_launch(self):
        with tempfile.TemporaryDirectory() as d,patch.object(runner,"ROOT",Path(d)):
            checked=[];saved=[]
            def heartbeat():checked.append(True);return False
            @contextmanager
            def blocked():
                self.assertEqual(checked,[True])
                yield "fixture storage halt"
            fake=SimpleNamespace(command=lambda task,prompt:["never-start"])
            with patch.object(runner.subprocess,"Popen",side_effect=AssertionError("CLI started")) as cli:
                result=runner.run_task({"mode":"text","instruction":"offline","timeout":1},
                        heartbeat,executor=fake,persist=saved.append,launch_guard=blocked)
            cli.assert_not_called()
            self.assertEqual(saved,[result])
            self.assertEqual(result["status"],"failed")
            self.assertTrue(result["pause"])
            self.assertIn("halted before execution",result["error"])

    def run_supervisor(self,disk_also_failed):
        class StopLoop(BaseException):pass
        with tempfile.TemporaryDirectory() as d:
            path=Path(d);root=path/"work";home=path/"home";outbox=path/"outbox"
            claims=[];observations=[];finished=[]
            def http(request,timeout):
                action=request.full_url.rsplit("/",1)[-1]
                body=json.loads(request.data)
                if action=="claim":
                    claims.append(body)
                    if len(claims)>1:self.fail("Unhealthy Worker reclaimed work")
                    response={"task":{"id":"a"*32,"worker":"fixture-0","lease":"fixture-lease",
                                       "mode":"text","instruction":"offline","timeout":1}}
                elif action=="receipt":response={"state":"pending"}
                elif action=="heartbeat":response={"cancel":False}
                elif action=="finish":
                    finished.append(body);response={"state":"acknowledged"}
                elif action=="observe":
                    observations.append(body["info"]);response={"ok":True}
                else:self.fail(action)
                return io.BytesIO(json.dumps(response).encode())
            def sleep(seconds):
                if seconds==15:raise StopLoop()
            env={"WORKER_TOKEN":"fixture","HUB_INTERNAL_URL":"http://no-real-service",
                 "HOSTNAME":"fixture","OUTBOX_DIR":str(outbox),"WORKER_SLOTS":"1"}
            with patch.dict(os.environ,env),patch.object(runner,"ROOT",root), \
                 patch("worker.admin.SkillManager"),patch("worker.admin_coordinator.Coordinator",IdleManagementFixture), \
                 patch.object(runner,"HOME",home),patch.object(runner,"urlopen",side_effect=http), \
                 patch.object(runner.subprocess,"run",return_value=SimpleNamespace(stdout=b"2.192.0")), \
                 patch.object(runner.subprocess,"Popen",side_effect=AssertionError("CLI started")) as cli, \
                 patch.object(runner.tempfile,"mkdtemp",side_effect=OSError(errno.ENOSPC,"workspace full")), \
                 patch.object(runner.time,"sleep",side_effect=sleep):
                if disk_also_failed:
                    with patch.object(runner.Outbox,"save",side_effect=OSError(errno.ENOSPC,"outbox full")) as save:
                        with self.assertRaises(StopLoop):runner.main()
                        save.assert_called_once()
                else:
                    with self.assertRaises(StopLoop):runner.main()
                cli.assert_not_called()
            self.assertEqual(len(claims),1)
            self.assertTrue(any("已停止领取" in x for x in observations))
            if disk_also_failed:
                self.assertEqual(finished,[])
                self.assertTrue(any("落盘失败" in x for x in observations))
            else:
                self.assertEqual(len(finished),1)
                self.assertEqual(finished[0]["status"],"failed")
                self.assertTrue(finished[0]["pause"])
                self.assertTrue(any("工作区不可用" in x for x in observations))
                self.assertEqual(list(outbox.glob("*.pending")),[])

    def test_supervisor_drains_failed_result_then_stops_claiming(self):
        self.run_supervisor(False)

    def test_workspace_and_outbox_failure_no_false_ack_or_more_claims(self):
        self.run_supervisor(True)

    def run_claim_race(self,disk_also_failed):
        class StopLoop(BaseException):pass
        with tempfile.TemporaryDirectory() as d:
            root=Path(d)/"work";home=Path(d)/"home";outbox=Path(d)/"outbox"
            other_claim=Event();fault_committed=Event()
            claims=[];finished=[];saved=[];observations=[]
            original_save=Outbox.save
            def save(box,body):
                saved.append(body["worker"])
                if body["worker"].endswith("-0") and disk_also_failed:
                    raise OSError(errno.ENOSPC,"outbox full")
                result=original_save(box,body)
                if body["worker"].endswith("-0"):fault_committed.set()
                return result
            def http(request,timeout):
                action=request.full_url.rsplit("/",1)[-1];body=json.loads(request.data)
                worker=body.get("worker","")
                if action=="claim":
                    claims.append(worker)
                    if claims.count(worker)>1:raise StopLoop("unexpected reclaim")
                    if worker.endswith("-0"):
                        if not other_claim.wait(5):raise StopLoop("other claim did not arrive")
                        identifier="a"*32
                    else:
                        other_claim.set()
                        if not fault_committed.wait(5):raise StopLoop("fault did not arrive")
                        identifier="b"*32
                    response={"task":{"id":identifier,"worker":worker,"lease":"fixture-lease",
                                      "mode":"text","instruction":"offline","timeout":1}}
                elif action=="receipt":response={"state":"pending"}
                elif action=="heartbeat":response={"cancel":False}
                elif action=="finish":finished.append(body);response={"state":"acknowledged"}
                elif action=="observe":
                    observations.append(body["info"])
                    if disk_also_failed and "落盘失败" in body["info"]:fault_committed.set()
                    response={"ok":True}
                else:raise AssertionError(action)
                return io.BytesIO(json.dumps(response).encode())
            def sleep(seconds):
                if seconds==15:raise StopLoop()
            env={"WORKER_TOKEN":"fixture","HUB_INTERNAL_URL":"http://no-real-service",
                 "HOSTNAME":"fixture","OUTBOX_DIR":str(outbox),"WORKER_SLOTS":"2"}
            with patch.dict(os.environ,env),patch.object(runner,"ROOT",root), \
                 patch("worker.admin.SkillManager"),patch("worker.admin_coordinator.Coordinator",IdleManagementFixture), \
                 patch.object(runner,"HOME",home),patch.object(runner,"urlopen",side_effect=http), \
                 patch.object(runner.subprocess,"run",return_value=SimpleNamespace(stdout=b"2.192.0")), \
                 patch.object(runner.subprocess,"Popen",side_effect=AssertionError("CLI started")) as cli, \
                 patch.object(runner.tempfile,"mkdtemp",side_effect=OSError(errno.ENOSPC,"workspace full")) as mkdir, \
                 patch.object(runner.Outbox,"save",new=save),patch.object(runner.time,"sleep",side_effect=sleep):
                with self.assertRaises(StopLoop):runner.main()
            cli.assert_not_called()
            mkdir.assert_called_once()
            self.assertCountEqual(claims,["fixture-0","fixture-1"])
            if disk_also_failed:
                self.assertEqual(saved,["fixture-0"])
                self.assertEqual(finished,[])
                self.assertTrue(any("落盘失败" in x for x in observations))
            else:
                self.assertCountEqual(saved,["fixture-0","fixture-1"])
                self.assertCountEqual([x["worker"] for x in finished],["fixture-0","fixture-1"])
                self.assertTrue(all(x["status"]=="failed" and x["pause"] for x in finished))
                self.assertIn("before execution",next(x["error"] for x in finished if x["worker"]=="fixture-1"))

    def test_second_inflight_claim_is_fenced_after_workspace_fault(self):
        self.run_claim_race(False)

    def test_second_inflight_claim_is_fenced_after_fatal_outbox_fault(self):
        self.run_claim_race(True)


class WebFormTests(unittest.TestCase):
    def setUp(self):
        d=tempfile.TemporaryDirectory();self.addCleanup(d.cleanup)
        self.s=Store(Path(d.name)/"db")
        self.base="http://localhost:8080";self.password="a"*24
        class Routes:
            routes=[]
            def custom_route(self,path,methods):
                def add(func):
                    self.routes.append(Route(path,func,methods=methods));return func
                return add
        routes=Routes()
        install_web(routes,self.s,Projects(self.s),OAuth(self.s,self.base,self.password),self.base,True)
        self.app=Starlette(routes=routes.routes)
        self.c=TestClient(self.app,base_url=self.base)
        self.addCleanup(self.c.close)
        self.headers={"Origin":self.base,"Content-Type":"application/x-www-form-urlencoded"}

    def test_public_forms_reject_lengths_before_parsing(self):
        for path in ("/login","/oauth/approve"):
            with self.subTest(path=path):
                self.assertEqual(self.c.post(path,headers={**self.headers,
                    "Content-Length":str(AUTH_FORM_LIMIT+1)},content="password=x").status_code,413)
                for bad in ("-1","not-a-number","9"*30,"1"):
                    self.assertEqual(self.c.post(path,headers={**self.headers,"Content-Length":bad},
                        content="password=x").status_code,400)
                duplicate=[("Origin",self.base),("Content-Type","application/x-www-form-urlencoded"),
                           ("Content-Length","10"),("Content-Length","10")]
                self.assertEqual(self.c.post(path,headers=duplicate,content="password=x").status_code,400)
                for raw in ("password=%ZZ","password=%FF","not-a-form"):
                    self.assertEqual(self.c.post(path,headers=self.headers,content=raw).status_code,400)

    def test_actual_chunked_asgi_body_is_capped_incrementally(self):
        async def run_chunks(chunks,extra=()):
            calls=[];sent=[]
            scope={"type":"http","asgi":{"version":"3.0","spec_version":"2.4"},
                   "http_version":"1.1","method":"POST","scheme":"http","path":"/login",
                   "raw_path":b"/login","query_string":b"","root_path":"",
                   "headers":[(b"host",b"localhost:8080"),
                              (b"content-type",b"application/x-www-form-urlencoded"),
                              (b"transfer-encoding",b"chunked")]+list(extra),
                   "client":("127.0.0.1",10000),"server":("localhost",8080)}
            async def receive():
                i=len(calls);calls.append(i)
                return {"type":"http.request","body":chunks[i],"more_body":i+1<len(chunks)}
            async def send(message):sent.append(message)
            await self.app(scope,receive,send)
            return next(x["status"] for x in sent if x["type"]=="http.response.start"),len(calls)
        result=asyncio.run(run_chunks([b"password="+b"x"*(AUTH_FORM_LIMIT-9),b"y",b"never read"]))
        self.assertEqual(result,(413,2))
        self.assertEqual(asyncio.run(run_chunks([b"password=",self.password.encode()]))[0],303)
        result=asyncio.run(run_chunks([b"password=x"],[(b"content-length",b"10")]))
        self.assertEqual(result,(400,0))

    def test_owner_action_bound_and_normal_long_chinese_form(self):
        login=self.c.post("/login",data={"password":self.password},follow_redirects=False)
        self.assertEqual(login.status_code,303)
        csrf=re.search(r'name="csrf" value="([^"]+)"',self.c.get("/").text)[1]
        denied=self.c.post("/action",headers={**self.headers,"Content-Length":str(ACTION_FORM_LIMIT+1)},
                           content="do=submit",follow_redirects=False)
        self.assertEqual(denied.status_code,413)
        body="中"*10_000
        submitted=self.c.post("/action",data={"csrf":csrf,"do":"submit","title":"中文测试",
            "instruction":body,"mode":"text","max_turns":"1","context_mode":"independent"},follow_redirects=False)
        self.assertEqual(submitted.status_code,303,submitted.text)
        jid=submitted.headers["location"].rsplit("/",1)[-1]
        with self.s.db() as c:got=self.s._task(c,jid)
        self.assertEqual(got["instruction"],body)
        self.assertEqual(json.loads(got["options"])["max_turns"],1)

    def test_text_only_multipart_remains_compatible(self):
        r=self.c.post("/login",files={"password":(None,self.password)},follow_redirects=False)
        self.assertEqual(r.status_code,303,r.text)
        csrf=re.search(r'name="csrf" value="([^"]+)"',self.c.get("/").text)[1]
        submitted=self.c.post("/action",files={"csrf":(None,csrf),"do":(None,"submit"),
                "title":(None,"中文"),"instruction":(None,"正文 🧰"),"mode":(None,"text")},follow_redirects=False)
        self.assertEqual(submitted.status_code,303,submitted.text)
        with self.s.db() as c:
            self.assertEqual(self.s._task(c,submitted.headers["location"].rsplit("/",1)[-1])["instruction"],"正文 🧰")
        malformed=self.c.post("/login",headers={"Content-Type":"multipart/form-data"},
                              content=b"bad",follow_redirects=False)
        self.assertEqual(malformed.status_code,400)

    def test_multipart_cannot_authenticate_partial_or_invalid_utf8_body(self):
        boundary=b"fixture-boundary"
        headers={"Content-Type":"multipart/form-data; boundary="+boundary.decode()}
        prefix=b"--"+boundary+b'\r\nContent-Disposition: form-data; name="password"\r\n\r\n'+self.password.encode()
        next_part=b"\r\n--"+boundary+b'\r\nContent-Disposition: form-data; name="extra"\r\n\r\n'
        close=b"\r\n--"+boundary+b"--\r\n"
        # The password has been completed before the malformed second field.
        for raw in (prefix+next_part+b"truncated",
                    prefix+close+next_part+b"ignored trailing field"+close,
                    prefix+next_part+b"bad UTF-8: \xff"+close,
                    b""):
            response=self.c.post("/login",headers=headers,content=raw,follow_redirects=False)
            self.assertEqual(response.status_code,400,response.text)
            self.assertNotIn("set-cookie",response.headers)
        response=self.c.post("/login",headers={"Content-Type":headers["Content-Type"]+"; charset=latin-1"},
                             content=prefix+close,follow_redirects=False)
        self.assertEqual(response.status_code,400)
        # No final CRLF is also legal.
        valid=self.c.post("/login",headers=headers,content=prefix+close[:-2],follow_redirects=False)
        self.assertEqual(valid.status_code,303,valid.text)


if __name__=="__main__":unittest.main()
