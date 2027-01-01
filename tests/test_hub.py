"""Hub HTTP/MCP, worker protocol, workspace and contention regressions."""
import base64
import hashlib
import io
import json
import os
import pathlib
import tempfile
import tarfile
import time
import unittest
import sys
import re
from urllib.parse import urlsplit
from urllib.parse import parse_qs
from html import unescape
from starlette.testclient import TestClient
from fixture_app import app
from fixture_app import store
from fixture_app import projects
from fixture_app import TEMP
from fixture_app import H
from fixtures import FakeBuddy
from fixtures import FakeProjectBuddy
from hub import VERSION
from hub.projects import protected_path
from hub.store import Store
from worker import runner
import asyncio
import errno
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from threading import Event
from types import SimpleNamespace
from unittest.mock import patch
from starlette.applications import Starlette
from starlette.routing import Route
from hub import server
from hub.auth import OAuth
from hub.projects import Projects
from hub.store import json_digest
from hub.web import install_web
from hub.web import AUTH_FORM_LIMIT
from hub.web import ACTION_FORM_LIMIT
from worker.outbox import Outbox
import importlib.util
from threading import Semaphore


class HubTest(unittest.TestCase):
    def test_oauth_and_mcp_worker_roundtrip(self):
        # A restart must reconcile a lost Worker even before the first MCP or Web request.
        lost=store.submit("lost worker","offline")
        store.claim("offline")
        with store.db(True) as conn:
            conn.execute("UPDATE tasks SET lease_until=1 WHERE id=?",(lost["id"],))
        with TestClient(app,base_url="https://localhost:8080") as c:
            self.assertEqual(store.get(lost["id"])["status"],"interrupted")
            self.assertEqual(c.get("/healthz").status_code,200)
            self.assertEqual(c.post("/mcp",json={"jsonrpc":"2.0","id":1,"method":"tools/list"}).status_code,401)
            self.assertEqual(c.post("/worker/claim",json={"worker":"w"}).status_code,401)
            self.assertEqual(c.get("/.well-known/oauth-protected-resource/mcp").status_code,200)
            body={"client_name":"test","redirect_uris":["https://chatgpt.com/connector_platform_oauth_redirect"],"grant_types":["authorization_code","refresh_token"],"response_types":["code"],"token_endpoint_auth_method":"none","scope":"jobs offline_access"}
            bad=c.post("/register",json={**body,"redirect_uris":["https://untrusted.example/callback"]})
            self.assertGreaterEqual(bad.status_code,400)
            reg=c.post("/register",json=body);self.assertIn(reg.status_code,(200,201),reg.text)
            cid=reg.json()["client_id"];verifier="v"*64;challenge=base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
            res=c.get("/authorize",params={"client_id":cid,"redirect_uri":body["redirect_uris"][0],"response_type":"code","scope":"jobs offline_access","state":"xyz","code_challenge":challenge,"code_challenge_method":"S256","resource":"https://localhost:8080/mcp"},follow_redirects=False)
            self.assertIn(res.status_code,(302,303,307),res.text)
            rid=parse_qs(urlsplit(res.headers["location"]).query)["request"][0]
            # Same-origin browser form POSTs retain Origin under strict-origin;
            # null or cross-origin requests must still fail closed.
            origin={"Origin":"https://localhost:8080"}
            self.assertEqual(c.get("/login").headers["referrer-policy"],"strict-origin")
            self.assertEqual(c.get("/oauth/approve",params={"request":rid}).headers["referrer-policy"],"strict-origin")
            self.assertEqual(c.post("/oauth/approve",headers={"Origin":"null"},data={"request":rid,"password":"a"*24},follow_redirects=False).status_code,403)
            approved=c.post("/oauth/approve",headers=origin,data={"request":rid,"password":"a"*24},follow_redirects=False)
            # A browser must receive a NEW document, not a cross-origin 303
            # in a form-action 'self' navigation. The link is the fallback.
            self.assertEqual(approved.status_code,200,approved.text)
            self.assertNotIn("location",approved.headers)
            self.assertIn("授权已确认",approved.text)
            callback=unescape(re.search(r'id="oauth-return" href="([^"]+)"',approved.text)[1])
            nonce=re.search(r'<script nonce="([^"]+)"',approved.text)[1]
            self.assertIn("script-src 'nonce-"+nonce+"'",approved.headers["content-security-policy"])
            self.assertIn("form-action 'self'",approved.headers["content-security-policy"])
            self.assertIn("window.location.replace",approved.text)
            query=parse_qs(urlsplit(callback).query)
            self.assertTrue(callback.startswith(body["redirect_uris"][0]+"?"))
            self.assertEqual(query["state"],["xyz"])
            code=query["code"][0]
            pending_page=c.get("/oauth/approve",params={"request":rid})
            self.assertIn("此前已确认授权",pending_page.text)
            wrong_password=c.post("/oauth/approve",headers=origin,data={"request":rid,"password":"wrong"})
            self.assertEqual(wrong_password.status_code,401)
            self.assertNotIn(code,wrong_password.text)
            repeat=c.post("/oauth/approve",headers=origin,data={"request":rid,"password":"a"*24},follow_redirects=False)
            self.assertEqual(repeat.status_code,200)
            self.assertEqual(unescape(re.search(r'id="oauth-return" href="([^"]+)"',repeat.text)[1]),callback)
            payload={"client_id":cid,"grant_type":"authorization_code","code":code,"redirect_uri":body["redirect_uris"][0],"code_verifier":verifier}
            wrong=c.post("/token",data={**payload,"code_verifier":"x"*64});self.assertGreaterEqual(wrong.status_code,400)
            tok=c.post("/token",data=payload);self.assertEqual(tok.status_code,200,tok.text)
            self.assertGreaterEqual(c.post("/token",data=payload).status_code,400)
            finished=c.get("/oauth/approve",params={"request":rid})
            self.assertIn("授权码已被客户端使用",finished.text)
            self.assertNotIn(code,finished.text)
            headers={"Authorization":"Bearer "+tok.json()["access_token"],"Accept":"application/json, text/event-stream"}
            def rpc(method,params=None):
                res=c.post("/mcp",headers=headers,json={"jsonrpc":"2.0","id":1,"method":method,"params":params or {}})
                self.assertEqual(res.status_code,200,res.text);return res.json()["result"]
            init=rpc("initialize",{"protocolVersion":"2025-06-18","capabilities":{},"clientInfo":{"name":"test","version":"1"}})
            self.assertIn("serverInfo",init)
            # Real OAuth + MCP wire contract. Verify the schema actually sent to
            # clients, rather than relying on Python signatures or a local cache.
            tools={x["name"]:x for x in rpc("tools/list")["tools"]}
            reads={"get_task","list_tasks","wait_task","get_artifact","list_projects","list_models","get_usage"}
            writes={"submit_task","follow_up","cancel_task","review_task","get_worker_status","manage_workbuddy"}
            self.assertEqual(set(tools),reads|writes)
            self.assertEqual(len(tools),13)
            self.assertEqual(tools["manage_workbuddy"]["inputSchema"].get("additionalProperties"),False)
            baseline=json.loads((pathlib.Path(__file__).with_name("contract-v034-tools.json")).read_text())
            self.assertEqual({k:tools[k] for k in baseline},baseline)
            for name in reads:
                self.assertIs(tools[name]["annotations"]["readOnlyHint"],True,name)
            for name in writes:
                self.assertIs(tools[name]["annotations"]["readOnlyHint"],False,name)
            artifact_schema=tools["get_artifact"]["inputSchema"]["properties"]["encoding"]
            self.assertEqual(set(artifact_schema["enum"]),{"text","base64","utf8","utf-8"})
            self.assertEqual(artifact_schema["default"],"text")
            submit_schema=tools["submit_task"]["inputSchema"]
            self.assertEqual(set(submit_schema["required"]),{"title","instruction"})
            props=submit_schema["properties"]
            self.assertTrue({"model","context_window","max_turns","effort","context_mode","request_id"}<=set(props))
            self.assertNotIn("enum",json.dumps(props["model"]))
            self.assertEqual(props["mode"]["default"],"workspace")
            self.assertEqual(props["executor"]["default"],"workbuddy")
            self.assertEqual(props["origin"]["default"],"chatgpt")
            result=rpc("tools/call",{"name":"submit_task","arguments":{"title":"mock job","instruction":"generate file","mode":"workspace","request_id":"mcp-replay-fixture"}})
            self.assertFalse(result.get("isError",False),result)
            job=(result.get("structuredContent") or json.loads(result["content"][0]["text"]))["id"]
            replay=rpc("tools/call",{"name":"submit_task","arguments":{"title":"mock job","instruction":"generate file","mode":"workspace","request_id":"mcp-replay-fixture"}})
            replayed=replay.get("structuredContent") or json.loads(replay["content"][0]["text"])
            self.assertEqual(replayed["id"],job);self.assertTrue(replayed["replayed"])
            claim=c.post("/worker/claim",headers=H,json={"worker":"test","worker_version":VERSION,"version":"fixture-cli"}).json()["task"]
            self.assertEqual(claim["id"],job)
            args={"worker":"test","id":job,"lease":claim["lease"]}
            self.assertFalse(c.post("/worker/heartbeat",headers=H,json=args).json()["cancel"])
            out=runner.run_task(claim,lambda:False,FakeBuddy())
            self.assertEqual(out["status"],"succeeded",out)
            done=c.post("/worker/finish",headers=H,json={**out,**args});self.assertEqual(done.status_code,200,done.text)
            r=store.get(job);self.assertEqual(r["status"],"succeeded");self.assertEqual(store.artifact(r["artifacts"][0]["id"])["data"],b"verified artifact")
            get=rpc("tools/call",{"name":"get_task","arguments":{"task_id":job}})
            self.assertFalse(get.get("isError",False),get)
            def call(name,**arguments):
                result=rpc("tools/call",{"name":name,"arguments":arguments})
                self.assertFalse(result.get("isError",False),result)
                return result.get("structuredContent") or json.loads(result["content"][0]["text"])
            report=call("get_worker_status")
            self.assertEqual(report["hub_version"],VERSION)
            current=next(x for x in report["workers"] if x["id"]=="test")
            self.assertEqual((current["worker_version"],current["version"]),(VERSION,"fixture-cli"))
            artifact=r["artifacts"][0]["id"]
            part=call("get_artifact",artifact_id=artifact,length=8)
            self.assertEqual((part["data"],part["next_offset"]),("verified",8))
            for alias in ("text","utf8","utf-8"):
                self.assertEqual(call("get_artifact",artifact_id=artifact,length=8,encoding=alias),part)
            tail=call("get_artifact",artifact_id=artifact,offset=part["next_offset"],encoding="base64")
            data=part["data"].encode()+base64.b64decode(tail["data"])
            self.assertEqual(hashlib.sha256(data).hexdigest(),part["sha256"])
            self.assertIsNone(tail["next_offset"])
            self.assertTrue(store.events())
            new=c.post("/token",data={"grant_type":"refresh_token","client_id":cid,"refresh_token":tok.json()["refresh_token"]});self.assertEqual(new.status_code,200,new.text)
            self.assertEqual(c.post("/mcp",headers=headers,json={"jsonrpc":"2.0","id":1,"method":"tools/list"}).status_code,401)
            new_headers={**headers,"Authorization":"Bearer "+new.json()["access_token"]}
            headers=new_headers
            # Admin login/authenticated artifact download and CSRF protection.
            self.assertEqual(c.get("/",follow_redirects=False).status_code,303)
            denied_models=c.get("/executors",follow_redirects=False)
            self.assertEqual(denied_models.status_code,303)
            self.assertNotIn("积分倍率",denied_models.text)
            before_settings=store.settings()
            denied_save=c.post("/action",headers=origin,data={"do":"models","enabled_models":"fake-fast"},follow_redirects=False)
            self.assertEqual((denied_save.status_code,denied_save.headers["location"]),(303,"/login"))
            self.assertEqual(store.settings()["enabled_models"],before_settings["enabled_models"])
            self.assertEqual(c.post("/login",headers={"Origin":"null"},data={"password":"a"*24},follow_redirects=False).status_code,403)
            self.assertEqual(c.post("/login",headers={"Origin":"https://untrusted.example"},data={"password":"a"*24},follow_redirects=False).status_code,403)
            self.assertEqual(c.post("/login",headers=origin,data={"password":"wrong"},follow_redirects=False).status_code,401)
            self.assertEqual(c.post("/login",headers=origin,data={"password":"a"*24},follow_redirects=False).status_code,303)
            dash=c.get("/")
            self.assertIn("mock job",dash.text)
            self.assertEqual(dash.headers["referrer-policy"],"strict-origin")
            csrf=re.search(r'name="csrf" value="([^"]+)"',dash.text)[1]
            review={"csrf":csrf,"do":"review","id":job,"verdict":"accepted","note":"OK"}
            self.assertEqual(c.post("/action",headers={"Origin":"null"},data=review,follow_redirects=False).status_code,403)
            self.assertEqual(c.post("/action",headers=origin,data=review,follow_redirects=False).status_code,303)
            self.assertIn('value="accepted" selected',c.get("/task/"+job).text)
            self.assertEqual(c.post("/action",headers=origin,data={**review,"verdict":"changes_requested"},follow_redirects=False).status_code,303)
            self.assertIn('value="changes_requested" selected',c.get("/task/"+job).text)
            self.assertEqual(c.get("/artifact/"+r["artifacts"][0]["id"]).content,b"verified artifact")
            self.assertEqual(c.post("/action",data={"do":"cancel","id":job}).status_code,403)
            for path in ("/executors","/projects","/settings","/connect","/task/"+job,"/task/"+job+"?log=1","/?q=mock&status=succeeded"):
                self.assertEqual(c.get(path).status_code,200,path)
            self.assertEqual(c.post("/action",headers=origin,data={"csrf":csrf,"do":"catalog"},follow_redirects=False).status_code,303)
            catalog=c.post("/worker/claim",headers=H,json={"worker":"test","worker_version":VERSION,"version":"fixture-cli"}).json()["maintenance"]
            model_items=[
                {"id":"fake-fast","name":"DeepSeek Flash","max_input":64000,"credits":"x0.00","efforts":["low"]},
                {"id":"fake-fast-paid","name":"DeepSeek Flash","max_input":64000,"credits":"x0.03","efforts":["low"]},
                {"id":"fake-other","name":"Other","max_input":64000,"credits":"x0.08","efforts":["low"]},
                {"id":"fake-unknown","name":"Unknown","efforts":[]},
                {"id":"fake-zero","name":"Zero","max_input":64000,"credits":0,"efforts":[]},
            ]
            self.assertEqual(c.post("/worker/catalog",headers=H,json={"worker":"test","id":catalog["id"],"lease":catalog["lease"],"items":model_items}).status_code,200)
            page=c.get("/executors")
            self.assertEqual(page.status_code,200)
            self.assertIn('<th scope="col">积分倍率</th>',page.text)
            self.assertIn('刷新账户模型（不发起推理）',page.text)
            from hub.web import dt
            self.assertIn(dt(store.catalog_status()["refresh"]["finished"]),page.text)
            rows=re.findall(r"<tr>.*?</tr>",page.text,re.S)
            for item,rate in zip(model_items,("x0.00","x0.03","x0.08","未知","0")):
                with self.subTest(model=item["id"]):
                    row=next(r for r in rows if 'class="model-id">'+item["id"]+'</div>' in r)
                    self.assertIn('<td class="model-rate">'+rate+'</td>',row)
                    self.assertIn('<strong>'+item["name"]+'</strong>',row)
                    if item.get("max_input") is not None:self.assertIn("64000 token",row)
                    else:self.assertNotIn("未知 token",row);self.assertNotIn("未报告",row)
                    self.assertIn('name="enabled_models" type="checkbox" value="'+item["id"]+'"',row)
            save_models={"csrf":csrf,"do":"models","enabled_models":"fake-fast","model":"fake-fast","model_policy":"on","context_window":"64k","effort":"low"}
            self.assertEqual(c.post("/action",headers=origin,data={**save_models,"csrf":"wrong"},follow_redirects=False).status_code,403)
            proposed=c.post("/action",headers=origin,data=save_models,follow_redirects=False)
            self.assertEqual(proposed.status_code,303)
            self.assertTrue(proposed.headers['location'].startswith('/manage/approve/'))
            preview=c.get(proposed.headers['location']);self.assertEqual(preview.status_code,200)
            approved={k:unescape(re.search(r'name="'+k+r'" value="([^"]+)"',preview.text)[1]) for k in ('proposal_id','expires','effect_digest','signature')}
            self.assertEqual(c.post('/manage/action',headers=origin,data={**approved,'csrf':csrf,'do':'approve','password':'a'*24},follow_redirects=False).status_code,303)
            self.assertEqual((store.settings()["context_window"],store.settings()["effort"]),("64k","low"))
            rows=re.findall(r"<tr>.*?</tr>",c.get("/executors").text,re.S)
            for item in model_items:
                row=next(r for r in rows if 'class="model-id">'+item["id"]+'</div>' in r)
                enabled=item["id"]=="fake-fast"
                self.assertIn("已启用" if enabled else "未启用",row)
                self.assertEqual(' checked aria-label=' in row,enabled)
                self.assertIn('<td class="model-rate">',row)
            self.assertEqual(c.post("/action",headers=origin,data={"csrf":csrf,"do":"test"},follow_redirects=False).status_code,303)
            t=c.post("/worker/claim",headers=H,json={"worker":"test","worker_version":VERSION,"version":"fixture-cli"}).json()["task"]
            self.assertEqual(t["model"],"fake-fast")
            self.assertEqual(t["max_turns"],1)
            self.assertEqual(c.post("/worker/finish",headers=H,json={"worker":"test","id":t["id"],"lease":t["lease"],"status":"succeeded","summary":"B2K_OK","usage":{"input_tokens":2,"output_tokens":1}}).status_code,200)
            self.assertIn("B2K_OK",c.get("/task/"+t["id"]).text)
            self.assertIn('value="pending" selected',c.get("/task/"+t["id"]).text)
            models=call("list_models")
            self.assertEqual(models["enabled"],["fake-fast"])
            self.assertEqual(models["default"],"fake-fast")
            self.assertTrue(models["enforced"])
            self.assertEqual([m["id"] for m in models["models"]],["fake-fast"])
            before=len(store.list(100))
            denied=rpc("tools/call",{"name":"submit_task","arguments":{
                "title":"unapproved","instruction":"offline","model":"not-enabled"}})
            self.assertTrue(denied.get("isError"),denied)
            self.assertEqual(len(store.list(100)),before)
            self.assertEqual(call("get_usage")["totals"]["input_tokens"],2)
            self.assertEqual(c.post("/mcp",headers=new_headers,json={"jsonrpc":"2.0","id":1,"method":"tools/list"}).status_code,200)
            self.assertEqual(c.post("/action",headers=origin,data={"csrf":csrf,"do":"revoke_client","id":cid},follow_redirects=False).status_code,303)
            self.assertEqual(c.post("/mcp",headers=new_headers,json={"jsonrpc":"2.0","id":1,"method":"tools/list"}).status_code,401)

    def test_project_snapshot_and_diff(self):
        buf=io.BytesIO()
        with tarfile.open(fileobj=buf,mode="w:gz") as tf:
            data=b"old version";f=tarfile.TarInfo("repo-root/README.md");f.size=len(data);tf.addfile(f,io.BytesIO(data))
        t={"mode":"project","project":{"archive":base64.b64encode(buf.getvalue()).decode(),"rules":""},"executor":"workbuddy","instruction":"modify readme","timeout":30,"files":[]}
        r=runner.run_task(t,lambda:False,FakeProjectBuddy())
        self.assertEqual(r["status"],"succeeded",r)
        self.assertEqual(r["changes"][0]["path"],"README.md")
        self.assertEqual(base64.b64decode(r["changes"][0]["base64"]),b"new version")
        self.assertIn("repo-review.patch",r["artifacts"])
    def test_limits_cancel_and_restart(self):
        db=TEMP.name+"/other.sqlite";s=Store(db)
        a=s.submit("A","A");b=s.submit("B","B")
        t=s.claim("w");self.assertEqual(t["id"],a["id"])
        self.assertIsNone(s.claim("w2"));s.cancel(a["id"]);self.assertTrue(s.heartbeat(a["id"],t["lease"],"w")["cancel"])
        s.finish(a["id"],t["lease"],"w","succeeded");self.assertEqual(Store(db).get(a["id"])["status"],"cancelled")
        s.cancel(b["id"]);self.assertIsNone(s.claim("w"))
        with self.assertRaises(ValueError):s.submit("x","x",files={"../secret":b"x"})
        self.assertTrue(protected_path(".github/workflows/a.yml"))
        self.assertTrue(protected_path(".env"))
    def test_archive_path_rejected(self):
        buf=io.BytesIO()
        with tarfile.open(fileobj=buf,mode="w:gz") as tf:
            f=tarfile.TarInfo("root/../../bad");f.size=1;tf.addfile(f,io.BytesIO(b"x"))
        with self.assertRaises(ValueError):runner.unpack(buf.getvalue(),runner.ROOT)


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
        self.client=TestClient(server.app,base_url="https://localhost:8080")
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
        self.base="https://localhost:8080";self.password="a"*24
        class Routes:
            routes=[]
            def custom_route(self,path,methods):
                def add(func):
                    self.routes.append(Route(path,func,methods=methods));return func
                return add
        routes=Routes()
        install_web(routes,self.s,Projects(self.s),OAuth(self.s,self.base,self.password),self.base)
        self.app=Starlette(routes=routes.routes)
        self.c=TestClient(self.app,base_url=self.base)
        self.addCleanup(self.c.close)
        self.headers={"Origin":self.base,"Content-Type":"application/x-www-form-urlencoded"}

    def test_owner_git_limit_form_validation_and_csrf(self):
        self.assertEqual(self.c.post("/login",data={"password":self.password},follow_redirects=False).status_code,303)
        page=self.c.get("/settings").text
        csrf=re.search(r'name="csrf" value="([^"]+)"',page)[1]
        self.assertIn('name="git_change_limit"',page)
        body={"csrf":csrf,"do":"settings","concurrency":"1","daily_limit":"12","timeout":"1800",
              "log_retention_days":"14","initial_paused":"0","git_change_limit":"16"}
        denied=self.c.post("/action",data={**body,"csrf":"wrong"},follow_redirects=False)
        self.assertGreaterEqual(denied.status_code,400)
        self.assertEqual(self.s.settings()["git_change_limit"],64)
        self.assertEqual(self.c.post("/action",data=body,follow_redirects=False).status_code,303)
        self.assertEqual(self.s.settings()["git_change_limit"],16)
        self.assertEqual(self.c.post("/action",data={**body,"git_change_limit":"65"},follow_redirects=False).status_code,400)
        self.assertEqual(self.s.settings()["git_change_limit"],16)
        # A legacy form missing the new field must preserve the stored value.
        del body["git_change_limit"]
        self.assertEqual(self.c.post("/action",data=body,follow_redirects=False).status_code,303)
        self.assertEqual(self.s.settings()["git_change_limit"],16)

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

    def test_utf8_byte_limits_exact_and_server_preserves_rejected_draft(self):
        self.assertEqual(self.c.post("/login",data={"password":self.password},follow_redirects=False).status_code,303)
        csrf=re.search(r'name="csrf" value="([^"]+)"',self.c.get("/").text)[1]
        page=self.c.get("/task/new").text
        self.assertIn('data-byte-limit="240"',page)
        self.assertIn('data-byte-limit="32000"',page)
        self.assertIn('TextEncoder',page)
        for title,body in (("中"*80,"中"*10666),("a"*240,"a"*32000),("😀"*60,"😀"*8000)):
            got=self.c.post("/action",data={"csrf":csrf,"do":"submit","title":title,"instruction":body,"mode":"text"},follow_redirects=False)
            self.assertEqual(got.status_code,303)
        form={"csrf":csrf,"do":"submit","title":"中"*81,"instruction":"keep","mode":"text","request_id":"draft-byte-limit"}
        for field,value,limit in (("title","中"*81,240),("title","a"*241,240),("title","😀"*61,240),
                                  ("instruction","中"*10667,32000),("instruction","a"*32001,32000),("instruction","😀"*8001,32000)):
            data={**form,"title":"valid","instruction":"keep",field:value}
            got=self.c.post("/action",data=data,follow_redirects=False)
            self.assertEqual(got.status_code,400)
            self.assertIn(value,got.text)
            self.assertIn("draft-byte-limit",got.text)
            self.assertIn("UTF-8 最多 "+str(limit)+" 字节",got.text)
    def test_approved_management_callback_does_not_offer_wrong_password_retry(self):
        # Render the exact safe state through real HTTP while approval state
        # itself is verified by the OAuth integration tests.
        with patch.object(OAuth,"approval_status",return_value="approved_management"):
            reply=self.c.get("/oauth/approve",params={"request":"fixture-request"})
        self.assertEqual(reply.status_code,200)
        self.assertIn("管理授权已确认",reply.text)
        self.assertIn("重新发起连接",reply.text)
        self.assertNotIn('name="password"',reply.text)
        self.assertNotIn("重试回跳",reply.text)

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


class LockedWriterTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        # A separate app binds Web, OAuth, MCP and Worker to the same test DB.
        with patch.dict(os.environ, HUB_DB=str(Path(tmp.name) / "hub.sqlite3")):
            spec = importlib.util.spec_from_file_location("hub._locked", server.__file__)
            self.hub = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(self.hub)
        self.store = self.hub.store
        self.client = self.enterContext(TestClient(self.hub.app, base_url=self.hub.BASE))
        self.pool = self.enterContext(ThreadPoolExecutor(max_workers=3))

    def while_locked(self, *posts):
        # TestClient's context keeps all requests on one event loop. Signal an
        # actual write attempt before probing, and hold the lock until the probe
        # completes. Only the test thread owns and releases this connection.
        attempts = Semaphore(0)
        db = self.store.db

        def observed(write=False,kind='new'):
            if write:
                attempts.release()
            return db(write,kind=kind)

        with db(True), patch.object(self.store, "db", observed):
            pending = [self.pool.submit(post) for post in posts]
            for _ in pending:
                self.assertTrue(attempts.acquire(timeout=3), "No write attempt")
            health = self.pool.submit(self.client.get, "/healthz").result(timeout=3)
            self.assertEqual(health.status_code, 200)
            self.assertEqual(health.json()["version"], VERSION)
            self.assertFalse(any(f.done() for f in pending))
        return [f.result(timeout=5) for f in pending]

    def test_contending_claims_start_one_task_and_retain_its_lease(self):
        job = self.store.submit("one", "offline")

        def claim(worker):
            return self.client.post("/worker/claim", headers=H,
                                    json={"worker": worker, "worker_version": VERSION})

        responses = self.while_locked(lambda: claim("w1"), lambda: claim("w2"))
        self.assertEqual([r.status_code for r in responses], [200, 200])
        tasks = [r.json()["task"] for r in responses if r.json()["task"]]
        self.assertEqual([t["id"] for t in tasks], [job["id"]])
        identity = {k: tasks[0][k] for k in ("worker", "id", "lease")}
        self.assertEqual(self.store.get(job["id"])["status"], "running")
        heartbeat, = self.while_locked(lambda: self.client.post(
            "/worker/heartbeat", headers=H, json=identity))
        self.assertEqual(heartbeat.json(), {"cancel": False})
        for _ in range(2):
            done = self.client.post("/worker/finish", headers=H,
                                    json={**identity, "status": "succeeded"})
            self.assertEqual(done.json()["state"], "acknowledged")
        self.assertEqual(self.store.get(job["id"])["status"], "succeeded")
        self.assertEqual([e["event"] for e in self.store.events()].count("task.started"), 1)

    def test_login_oauth_and_mcp_writes_leave_health_responsive(self):
        login, = self.while_locked(lambda: self.client.post(
            "/login", data={"password": self.hub.PASSWORD}, follow_redirects=False))
        self.assertEqual(login.status_code, 303)
        register, = self.while_locked(lambda: self.client.post("/register", json={
            "redirect_uris": ["https://chatgpt.com/connector_platform_oauth_redirect"],
            "token_endpoint_auth_method": "none"}))
        self.assertEqual(register.status_code, 201, register.text)
        token = self.hub.oauth.issue(register.json()["client_id"], ["jobs"])
        result, = self.while_locked(lambda: self.client.post(
            "/mcp", headers={"Authorization": "Bearer " + token.access_token,
                             "Accept": "application/json, text/event-stream"},
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
                "name": "submit_task", "arguments": {"title": "test", "instruction": "offline"}}}))
        self.assertEqual(result.status_code, 200)
        self.assertFalse(result.json()["result"].get("isError"))
        self.assertEqual(len(self.store.list()), 1)



class WebV042LayoutTests(unittest.TestCase):
    def test_owner_pages_defer_project_forms_log_and_management_evidence(self):
        # Isolated actual HTTPS Web app, no model calls or external requests.
        import subprocess
        script=r'''
import json,time,sqlite3,threading
from starlette.testclient import TestClient
from hub.server import app,store
n=int(time.time());pid='a'*32;tid='b'*32;oid='c'*32
with store.db(True) as db:
    db.execute("INSERT INTO projects(id,name,repo,branch,token,rules,knowledge_bank,options,enabled,last_check) VALUES(?,?,?,?,?,?,?,?,?,?)",(pid,'Fixture project','example/project','main','FIXTURE_TOKEN_MUST_NOT_RENDER','FIXTURE_PROJECT_RULE','','{}',1,'{}'))
    db.execute("INSERT INTO tasks(id,title,instruction,mode,executor,origin,status,created,started,finished,timeout,summary,log,usage,options) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",(tid,'Fixture task','instruction','text','workbuddy','fixture','succeeded',n,n,n,1800,'FIXTURE_RESULT','FIXTURE_LOG_MUST_BE_ON_DEMAND','{"credits":0,"credit_status":"known"}','{}'))
    epoch=db.execute("SELECT restore_epoch FROM mgmt_meta").fetchone()[0]
    db.execute("INSERT INTO mgmt_ops(op_id,actor_kind,actor_key,request_id,fingerprint,operation,payload,expected_revision,catalog_generation,restore_epoch,state,created,deadline,result,finished) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",(oid,'owner','fixture','request-1','d'*64,'storage.inspect','{}',1,1,epoch,'committed_confirmed',n,n,json.dumps({'evidence':'FIXTURE_PRIVATE_EVIDENCE','cache_plan_id':'e'*64,'reclaimable_count':1}),n))
with TestClient(app,base_url='https://fixture.invalid') as c:
    for q in ('/projects?edit='+pid,'/task/'+tid+'?log=1','/manage/operation/'+oid):
        assert c.get(q,follow_redirects=False).status_code==303
    assert c.post('/login',headers={'Origin':'https://fixture.invalid'},data={'password':'f'*24},follow_redirects=False).status_code==303
    assert 'FIXTURE_PROJECT_RULE' not in c.get('/projects').text
    project=c.get('/projects?edit='+pid)
    assert project.status_code==200 and 'FIXTURE_PROJECT_RULE' in project.text and 'FIXTURE_TOKEN_MUST_NOT_RENDER' not in project.text
    assert c.get('/projects?edit='+'f'*32).status_code==404
    task=c.get('/task/'+tid).text
    assert task.index('FIXTURE_RESULT')<task.index('执行参数') and '已报告积分 0' in task and 'FIXTURE_LOG_MUST_BE_ON_DEMAND' not in task
    assert 'FIXTURE_LOG_MUST_BE_ON_DEMAND' in c.get('/task/'+tid+'?log=1').text
    main=c.get('/manage').text
    assert 'FIXTURE_PRIVATE_EVIDENCE' not in main and '/manage/operation/'+oid in main
    evidence=c.get('/manage/operation/'+oid)
    assert evidence.status_code==200 and 'FIXTURE_PRIVATE_EVIDENCE' in evidence.text and '申请清理可重建缓存' in evidence.text
    assert c.get('/manage/operation/'+'f'*32).status_code==404
    # Registered auth, CSP and no-store retained on newly lazy pages.
    assert evidence.headers['cache-control']=='no-store' and "form-action 'self'" in evidence.headers['content-security-policy']
    assert c.post('/manage/action',headers={'Origin':'https://bad.invalid'},data={'do':'request','operation':'storage.inspect'},follow_redirects=False).status_code==403
    ready=threading.Event();release=threading.Event()
    def writer():
        db=sqlite3.connect(store.path);db.execute('BEGIN IMMEDIATE');ready.set();release.wait(3);db.rollback();db.close()
    t=threading.Thread(target=writer);t.start();assert ready.wait(1)
    try:
        start=time.monotonic()
        for path in ('/','/executors','/projects','/manage','/task/'+tid):assert c.get(path).status_code==200,path
        assert time.monotonic()-start<2, 'owner GET blocked by writer'
    finally:release.set();t.join()
'''
        with tempfile.TemporaryDirectory() as d:
            env={**os.environ,"HUB_DB":str(Path(d)/"web-v042.sqlite3"),"HUB_MODE":"https","HUB_BASE_URL":"https://fixture.invalid","ADMIN_PASSWORD":"f"*24,"WORKER_TOKEN":"a"*40,"ALLOW_HTTP_DEV":"0","PYTHONDONTWRITEBYTECODE":"1"}
            p=subprocess.run([sys.executable,"-c",script],cwd=Path(__file__).resolve().parents[1],env=env,capture_output=True,text=True,timeout=30)
            self.assertEqual(p.returncode,0,p.stdout+"\n"+p.stderr)


class WebV043InteractionTests(unittest.TestCase):
    def test_owner_frontend_navigation_forms_accounting_and_confirmations(self):
        # Real isolated HTTPS owner endpoints, no external requests/inference.
        import subprocess
        script=r'''
import html,json,re,time
from unittest.mock import patch
from urllib.parse import urlsplit,parse_qs,unquote
from starlette.testclient import TestClient
from hub.server import app,store
from hub import VERSION
from hub.web import task_credits
n=int(time.time());pid='b'*32;origin={'Origin':'https://ui-fixture.invalid'}
with store.db(True) as db:
    for count in (49,50,51):
        for i in range(count):
            db.execute('INSERT INTO tasks(id,title,instruction,mode,executor,origin,status,created,finished,timeout,summary,usage,options) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)',(f'{count*100+i:032x}',f'g{count}-title-{i}','PROMPT_ONLY','text','workbuddy','web','succeeded',n-i,n,1800,'RESULT_ONLY','{}','{}'))
    for i,v in enumerate((0,0.4,0.73,0.21),1):
        db.execute('INSERT INTO tasks(id,title,instruction,mode,executor,origin,status,created,started,finished,timeout,summary,usage,options) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)',(f'{i:032x}',f'Credit-{i}','instructions','text','workbuddy','web','succeeded',n-i,n,n,1800,'ok',json.dumps({'credits':v,'credit_status':'known'}),'{}'))
    db.execute('INSERT INTO projects(id,name,repo,branch,token,rules,knowledge_bank,options,enabled,last_check) VALUES(?,?,?,?,?,?,?,?,?,?)',(pid,'Fixture','example/repo','main','TOKEN_MUST_NOT_RENDER','rules','bank','{}',1,'{}'))
    catalog=[{'id':'ds-free','name':'DeepSeek V4.1 Flash','credits':'x0.00','efforts':['low'],'windows':['64k'],'max_input':64000},{'id':'ds-paid','name':'DeepSeek V4.1 Flash','credits':'x0.03','efforts':['high'],'windows':['128k'],'max_input':128000}]
    db.execute("UPDATE settings SET value=? WHERE key='catalog'",(json.dumps(catalog),))
    db.execute('INSERT INTO workers VALUES(?,?,?,?)',('fixture',n,'2.192.0','heartbeat'))
    db.execute('INSERT INTO worker_builds VALUES(?,?)',('fixture',VERSION))
    db.execute('UPDATE mgmt_meta SET enabled=1')
    db.execute('DELETE FROM mgmt_audit')
    for i in range(30):db.execute('INSERT INTO mgmt_audit(created,actor_ref,effect,target,state,detail) VALUES(?,?,?,?,?,?)',(n,'fixture','owner.config','','committed','{}'))
with TestClient(app,base_url='https://ui-fixture.invalid') as c:
    denied=c.get('/executors',follow_redirects=False);assert denied.status_code==303 and parse_qs(urlsplit(denied.headers['location']).query)['next']==['/executors']
    login=c.post('/login',headers=origin,data={'password':'f'*24,'next':'//untrusted.invalid/path'},follow_redirects=False);assert login.headers['location']=='/'
    login=c.post('/login',headers=origin,data={'password':'f'*24,'next':'/executors'},follow_redirects=False);assert login.headers['location']=='/executors'
    dash=c.get('/').text;assert '1.34' in dash and '1.3399999999999999' not in dash
    assert task_credits({'credits':0,'credit_status':'partial'})=='0（部分）' and task_credits({'credits':5e-9})=='0.000000005' and task_credits({'credit_status':'unknown'})=='未知'
    csrf=re.search(r'name="csrf" value="([^"]+)"',dash)[1]
    def post(values,path='/action'):return c.post(path,headers=origin,data={'csrf':csrf,**values},follow_redirects=False)
    for count,expected in ((49,False),(50,False),(51,True)):
        page=c.get('/',params={'q':f'g{count}-title-'}).text
        assert ('href="/?q=g'+str(count)+'-title-&amp;offset=50"' in page)==expected,(count,page[-200:])
        assert len(re.findall(r'href="/task/[a-f0-9]{32}\?',page))==min(count,50)
    assert '没有匹配任务' in c.get('/?q=PROMPT_ONLY').text
    assert '部分筛选条件已失效' in c.get('/?status=bogus&project=bogus').text
    page=c.get('/?q=g51-title-&status=succeeded&offset=50').text
    task=html.unescape(re.search(r'href="(/task/[a-f0-9]{32}\?[^\"]+)"',page)[1]);detail=c.get(task).text
    assert 'href="/?q=g51-title-&amp;status=succeeded&amp;offset=50"' in detail
    assert 'log=1' in detail and 'aria-current="page">任务</a>' in detail
    assert 'href="/?q=g51-title-&amp;status=succeeded&amp;offset=50"' in page
    invalid=post({'do':'submit','title':'KEEP-TITLE','instruction':'KEEP-PROMPT <script>alert(1)</script>','mode':'text','project_id':pid,'request_id':'a'*32,'back':'/?q=keep'})
    assert invalid.status_code==400 and 'KEEP-TITLE' in invalid.text and 'KEEP-PROMPT &lt;script&gt;' in invalid.text and 'aria-invalid="true"' in invalid.text and 'href="/?q=keep"' in invalid.text
    project=post({'do':'project','name':'KEEP-PROJECT','repo':'not-a-repo','branch':'main','token':'TOKEN_NEVER_ECHO','rules':'KEEP-RULES','enabled':'on'});assert project.status_code==400 and 'KEEP-PROJECT' in project.text and 'KEEP-RULES' in project.text and 'TOKEN_NEVER_ECHO' not in project.text
    editor=c.get('/projects?edit='+pid).text;assert 'TOKEN_MUST_NOT_RENDER' not in editor and 'value="example/repo"' in editor and 'readonly' in editor
    settings=c.get('/settings').text;assert all('name="'+key+'"' in settings for key in ('concurrency','daily_limit','timeout','log_retention_days','max_turns','context_window','effort','context_mode','paused','initial_paused'))
    failed=post({'do':'settings','concurrency':'5','daily_limit':'17','timeout':'1800','log_retention_days':'14','context_window':'default','max_turns':'20','effort':'','context_mode':'project','initial_paused':'0'});assert failed.status_code==400 and 'value="17"' in failed.text and '并发上限为 1–4' in failed.text
    # An unchanged pause control must follow a newly asserted pause after a failed submit.
    with store.db(True) as db:db.execute("UPDATE settings SET value='true' WHERE key='paused'")
    stale=post({'do':'settings','concurrency':'5','daily_limit':'17','timeout':'1800','log_retention_days':'14','context_window':'default','max_turns':'20','effort':'','context_mode':'project','initial_paused':'0'})
    assert stale.status_code==400 and re.search(r'name="paused" checked',stale.text) and 'name="initial_paused" value="1"' in stale.text
    with store.db(True) as db:db.execute("UPDATE settings SET value='false' WHERE key='paused'")
    audit=c.get('/manage/audit').text;assert '下一页</button>' in audit and 'href="/manage/audit?cursor=' not in audit
    with store.db(True) as db:db.execute('INSERT INTO mgmt_audit(created,actor_ref,effect,target,state,detail) VALUES(?,?,?,?,?,?)',(n,'fixture','owner.config','','committed','{}'))
    audit=c.get('/manage/audit').text;assert re.search(r'href="/manage/audit\?cursor=\d+"[^>]*>下一页</a>',audit)
    exe=c.get('/executors').text;assert 'ds-free' in exe and 'ds-paid' in exe and 'x0.00' in exe and 'x0.03' in exe and not re.search(r'name="model_policy"[^>]*checked',exe)
    assert 'value="ds-free"' in c.get('/task/new').text and 'value="ds-paid"' in c.get('/task/new').text
    prop=post({'do':'models','enabled_models':'ds-free','model':'ds-free','model_policy':'on','context_window':'64k','effort':'low','request_id':'c'*32});assert prop.status_code==303 and prop.headers['location'].startswith('/manage/approve/')
    assert store.settings()['model']=='' and '变更待确认' in c.get('/executors').text
    confirmation=c.get('/manage/confirm?do=enable&enabled=0').text;nonce=re.search(r'name="nonce" value="([^"]+)"',confirmation)[1]
    assert 'name="nonce"' not in c.get('/manage').text
    with patch('hub.management.now',return_value=int(nonce.split('.')[0])+1):
        bad=post({'do':'enable','enabled':'0','nonce':nonce,'password':'f'*24},'/manage/action');assert bad.status_code==400 and '确认已过期' in bad.text and '重新核对' in bad.text
    # Audit pagination is bounded by presence of a real following record.
    end=c.get('/manage/audit?cursor=99999999').text;assert '暂无审计记录' in end and 'href="/manage/audit?cursor=99999999"' not in end
    with store.db(True) as db:
        db.execute("UPDATE mgmt_admission SET health_fence=?",(json.dumps({'time':n}),))
        db.execute("UPDATE settings SET value='true' WHERE key='paused'")
    dash=c.get('/').text;assert 'Worker 已连接' in dash and '队列已暂停' in dash and '独立健康锁' in dash
    assert 'form-action \'self\'' in c.get('/').headers['content-security-policy'] and "script-src 'nonce-" in c.get('/').headers['content-security-policy']
'''
        with tempfile.TemporaryDirectory() as d:
            env={**os.environ,'HUB_DB':str(Path(d)/'web-v043.sqlite3'),'HUB_MODE':'https','HUB_BASE_URL':'https://ui-fixture.invalid','ADMIN_PASSWORD':'f'*24,'WORKER_TOKEN':'a'*40,'ALLOW_HTTP_DEV':'0','PYTHONDONTWRITEBYTECODE':'1'}
            p=subprocess.run([sys.executable,'-B','-c',script],cwd=Path(__file__).resolve().parents[1],env=env,capture_output=True,text=True,timeout=30)
            self.assertEqual(p.returncode,0,p.stdout+'\n'+p.stderr)



class OwnerConfirmationAndOriginTests(unittest.TestCase):
    def test_canonical_origin_and_confirmation_windows(self):
        from hub.origin import canonical_origin,same_origin,same_host,origin_variants,host_variants,canonical_mcp_resource
        from hub.web import _PasswordBudget
        self.assertEqual(canonical_origin('https://Example.invalid:443'),'https://example.invalid')
        self.assertEqual(canonical_origin('http://192.0.2.10:80'),'http://192.0.2.10')
        self.assertEqual(canonical_origin('https://example.invalid:8443'),'https://example.invalid:8443')
        self.assertEqual(origin_variants('https://example.invalid:443'),['https://example.invalid','https://example.invalid:443'])
        self.assertEqual(host_variants('https://example.invalid:443'),['example.invalid','example.invalid:443'])
        self.assertEqual(origin_variants('https://example.invalid:8443'),['https://example.invalid:8443'])
        self.assertTrue(same_origin('https://example.invalid','https://example.invalid:443'))
        self.assertTrue(same_host('example.invalid:443','https://example.invalid'))
        self.assertFalse(same_origin('https://example.invalid:8443','https://example.invalid'))
        self.assertFalse(same_origin('http://example.invalid','https://example.invalid'))
        self.assertFalse(same_origin('https://other.invalid','https://example.invalid'))
        self.assertFalse(same_host('example.invalid:8443','https://example.invalid'))
        self.assertIsNone(canonical_origin('https://example.invalid/path'))
        self.assertIsNone(canonical_origin('https://example.invalid?'))
        self.assertIsNone(canonical_origin('null'))
        self.assertEqual(canonical_mcp_resource('https://example.invalid:443/mcp'),'https://example.invalid/mcp')
        self.assertIsNone(canonical_mcp_resource('https://example.invalid/another-resource'))
        self.assertEqual(canonical_mcp_resource('https://example.invalid:8443/mcp'),'https://example.invalid:8443/mcp')
        public,owner=_PasswordBudget(),_PasswordBudget()
        for t in range(10):self.assertTrue(public.take(t))
        self.assertFalse(public.take(10));self.assertTrue(owner.take(10))
        for t in range(11,20):self.assertTrue(owner.take(t))
        self.assertFalse(owner.take(20));self.assertTrue(public.take(61));self.assertTrue(owner.take(71))

    def test_normal_owner_confirmation_survives_public_budget_and_default_port(self):
        import subprocess
        script=r'''
import re,time,json
from starlette.testclient import TestClient
from hub.server import app,store
from hub.auth import hash_key
from hub.store import now
url='https://owner-fixture.invalid';normal={'Origin':url}
with TestClient(app,base_url=url) as c:
    # Normal successful sign-ins exercise the configured finite public window.
    for i in range(10):
        r=c.post('/login',headers=normal,data={'password':'f'*24},follow_redirects=False)
        assert r.status_code==303,(i,r.status_code,r.text)
    assert c.post('/login',headers=normal,data={'password':'f'*24},follow_redirects=False).status_code==429
    # Represents a valid existing administrator session from the previous release
    # that persisted the explicit default HTTPS port.
    key=hash_key(c.cookies.get('b2k_session'));session=store.auth_get('admin',key)
    session['origin']=url+':443';store.auth_put('admin',key,session,now()+86400)
    assert c.get('/settings').status_code==200
    with store.db(True) as db:db.execute('UPDATE mgmt_meta SET enabled=1')
    conf=c.get('/manage/confirm?do=enable&enabled=0');assert conf.status_code==200,conf.text
    csrf=re.search(r'name="csrf" value="([^"]+)"',conf.text)[1]
    nonce=re.search(r'name="nonce" value="([^"]+)"',conf.text)[1]
    form={'csrf':csrf,'do':'enable','enabled':'0','nonce':nonce,'password':'f'*24}
    # A distinct origin/port is rejected as before; an explicit default port
    # is equivalent to the normal serialized HTTPS browser origin.
    assert c.post('/manage/action',headers={'Origin':url+':8443'},data=form,follow_redirects=False).status_code==403
    assert c.post('/manage/action',headers={'Origin':url,'Host':'owner-fixture.invalid:8443'},data=form,follow_redirects=False).status_code==403
    assert c.post('/manage/action',headers={'Origin':url+':443','Host':'owner-fixture.invalid:443'},data={**form,'csrf':'invalid'},follow_redirects=False).status_code==403
    r=c.post('/manage/action',headers=normal,data=form,follow_redirects=False)
    assert r.status_code==303,r.text
    with store.db() as db:assert db.execute('SELECT enabled FROM mgmt_meta').fetchone()[0]==0
    # Ordinary same-origin form keeps canonical default-port compatibility.
    r=c.post('/action',headers={'Origin':url+':443','Host':'owner-fixture.invalid:443'},data={'csrf':csrf,'do':'catalog'},follow_redirects=False)
    assert r.status_code==303,r.text
'''
        with tempfile.TemporaryDirectory() as d:
            env={**os.environ,'HUB_DB':str(Path(d)/'owner-origin.sqlite3'),'HUB_MODE':'https','HUB_BASE_URL':'https://owner-fixture.invalid:443','ADMIN_PASSWORD':'f'*24,'WORKER_TOKEN':'a'*40,'ALLOW_HTTP_DEV':'0','PYTHONDONTWRITEBYTECODE':'1'}
            p=subprocess.run([sys.executable,'-B','-c',script],cwd=Path(__file__).resolve().parents[1],env=env,capture_output=True,text=True,timeout=30)
            self.assertEqual(p.returncode,0,p.stdout+'\n'+p.stderr)


    def test_setup_default_http_port_and_preserved_execution_setting(self):
        # The old public setup route is removed. A pre-existing context
        # default survives the HTTPS migration; HTTP sessions do not.
        import subprocess
        script=r'''
import re,os
from starlette.testclient import TestClient
from hub.store import Store,now
from hub.auth import hash_key
old=Store(os.environ["HUB_DB"])
old.configure(context_mode="project")
old.auth_put("admin",hash_key("old-http-session"),{"origin":"http://192.0.2.10","csrf":"fixture"},now()+3600)
from hub.server import app,store
url='https://owner-fixture.invalid';origin={'Origin':url}
with TestClient(app,base_url=url) as c:
    assert c.get('/healthz').json()['mode']=='https'
    c.cookies.set('b2k_session','old-http-session')
    assert c.get('/settings',follow_redirects=False).status_code==303
    c.cookies.clear()
    signed=c.post('/login',headers=origin,data={'password':'f'*24},follow_redirects=False)
    assert signed.status_code==303 and 'secure' in signed.headers['set-cookie'].lower()
    assert c.get('/task/new').status_code==200 and 'value="project"' in c.get('/task/new').text
    assert c.get('/manage',follow_redirects=False).status_code==200
    settings=c.get('/settings');assert settings.status_code==200,settings.text
    assert 'value="project" selected' in settings.text and store.settings()['context_mode']=='project'
    csrf=re.search(r'name="csrf" value="([^"]+)"',settings.text)[1]
    values={'csrf':csrf,'do':'settings','concurrency':'1','daily_limit':'11','timeout':'1800','log_retention_days':'14','max_turns':'20','context_window':'default','effort':'','context_mode':'project','initial_paused':'0'}
    r=c.post('/action',headers=origin,data=values,follow_redirects=False);assert r.status_code==303,r.text
    assert store.settings()['context_mode']=='project' and store.settings()['daily_limit']==11
'''
        with tempfile.TemporaryDirectory() as d:
            env={**os.environ,'HUB_DB':str(Path(d)/'owner-migrated.sqlite3'),'HUB_MODE':'https','HUB_BASE_URL':'https://owner-fixture.invalid:443','ADMIN_PASSWORD':'f'*24,'WORKER_TOKEN':'a'*40,'PYTHONDONTWRITEBYTECODE':'1'}
            p=subprocess.run([sys.executable,'-B','-c',script],cwd=Path(__file__).resolve().parents[1],env=env,capture_output=True,text=True,timeout=30)
            self.assertEqual(p.returncode,0,p.stdout+'\n'+p.stderr)

    def test_actual_web_effort_states_multiline_and_storage_reason(self):
        import subprocess
        script=r'''
import re,uuid
from unittest.mock import patch
from starlette.testclient import TestClient
from hub.server import app,store,BASE
from worker.runner import WorkBuddy
from hub.control_space import LOW_BYTES
store.catalog_request();j=store.catalog_claim('w','fixture','ready')
store.catalog_finish('w',j['id'],j['lease'],[{'id':'high-model','efforts':['high']},{'id':'no-effort'}],'')
store.configure(model='high-model',effort='high')
origin={'Origin':BASE}
with TestClient(app,base_url=BASE) as c:
    assert c.post('/login',headers=origin,data={'password':'f'*24},follow_redirects=False).status_code==303
    page=c.get('/task/new');csrf=re.search(r'name="csrf" value="([^"]+)"',page.text)[1]
    assert 'value="" selected>继承默认' in page.text and 'value="cli-default" >CLI 默认' in page.text
    def post(data):
        return c.post('/action',headers=origin,data={'csrf':csrf,**data},follow_redirects=False)
    def task(title,instruction='fixture',effort='',model='high-model',rid=None):
        rid=rid or uuid.uuid4().hex
        return post({'do':'submit','title':title,'instruction':instruction,'mode':'text','model':model,'effort':effort,'request_id':rid})
    def read(r):
        assert r.status_code==303,r.text
        return store.web_task_detail(r.headers['location'].split('?')[0].rsplit('/',1)[1])
    explicit=read(task('CLI default',effort='cli-default',model='no-effort'))
    assert explicit['options']['effort']=='' and '--effort' not in WorkBuddy().command(explicit['options'],'fixture')
    inherited=read(task('inherit'))
    assert inherited['options']['effort']=='high' and '--effort' in WorkBuddy().command(inherited['options'],'fixture')
    bad=task('unsupported',model='no-effort')
    assert bad.status_code==400 and '推理强度' in bad.text
    rid=uuid.uuid4().hex
    bad=task('',effort='cli-default',model='no-effort',rid=rid)
    assert bad.status_code==400 and 'value="cli-default" selected' in bad.text and rid in bad.text
    p=post({'do':'project','name':'fixture','repo':'owner/repo','branch':'main','token':'example-token','model':'no-effort','effort':'cli-default','enabled':'on'})
    assert p.status_code==303,p.text
    from hub.server import projects
    pid=projects.choices()[0]['id'];assert projects.web_get(pid)['options']['effort']==''
    assert 'value="cli-default" selected' in c.get('/projects?edit='+pid).text
    logical='文'*10660+'\n'+'😀'+'x'*15
    assert len(logical.encode())==32000
    rid=uuid.uuid4().hex
    a=read(task('multiline',logical.replace('\n','\r\n'),rid=rid))
    assert a['instruction']==logical
    b=read(task('multiline',logical,rid=rid));assert a['id']==b['id']
    bad=task('over',logical+'x',rid=rid+'x')
    assert bad.status_code==400 and '32000' in bad.text
    try:store.submit('MCP exact raw text',logical.replace('\n','\r\n'))
    except ValueError:pass
    else:raise AssertionError('MCP limit was widened')
    with store.db(True) as db:db.execute("UPDATE tasks SET status='succeeded' WHERE id=?",(a['id'],))
    continued=post({'do':'follow','id':a['id'],'instruction':logical.replace('\n','\r\n'),'request_id':uuid.uuid4().hex})
    assert read(continued)['instruction']==logical
    with patch.object(store.control,'pressure',return_value=(LOW_BYTES-1,100,0)):
        index=c.get('/');assert index.status_code==200 and 'Hub 磁盘或 inode 可用空间不足' in index.text
        assert 'Hub 未发现领取拦截' not in index.text
'''
        with tempfile.TemporaryDirectory() as d:
            env={**os.environ,'HUB_DB':str(Path(d)/'owner-p2.sqlite3'),'HUB_MODE':'https','HUB_BASE_URL':'https://owner-fixture.invalid','ADMIN_PASSWORD':'f'*24,'WORKER_TOKEN':'a'*40,'PYTHONDONTWRITEBYTECODE':'1'}
            p=subprocess.run([sys.executable,'-B','-c',script],cwd=Path(__file__).resolve().parents[1],env=env,capture_output=True,text=True,timeout=30)
            self.assertEqual(p.returncode,0,p.stdout+'\n'+p.stderr)


if __name__ == "__main__":
    unittest.main()
