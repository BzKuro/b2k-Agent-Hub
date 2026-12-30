import base64,hashlib,io,json,os,pathlib,tempfile,tarfile,time,unittest,sys,re
from urllib.parse import urlsplit,parse_qs
from html import unescape
from starlette.testclient import TestClient

TEMP=tempfile.TemporaryDirectory()
os.environ.update(HUB_MODE="https",HUB_BASE_URL="http://localhost:8080",ALLOW_HTTP_DEV="1",ADMIN_PASSWORD="a"*24,WORKER_TOKEN="b"*40,
                  HUB_DB=TEMP.name+"/test.sqlite3",OAUTH_REDIRECT_ALLOWLIST="http://localhost:9999/callback")
from hub.server import app,store,projects
from hub import VERSION
from hub.projects import protected_path
from hub.store import Store
from worker import runner
runner.ROOT=pathlib.Path(TEMP.name)/"work";runner.ROOT.mkdir()
runner.HOME=pathlib.Path(TEMP.name)/"home";runner.HOME.mkdir()
H={"Authorization":"Bearer "+"b"*40}
class FakeBuddy:
    def command(self,t,prompt):
        # Explicit deterministic substitute; NOT an actual WorkBuddy request.
        out=prompt.split("Write deliverable files ONLY to ")[1].split(".\n")[0]
        return [sys.executable,"-c","from pathlib import Path;import json,sys;Path(sys.argv[1],'result.txt').write_text('verified artifact');print(json.dumps({'type':'result','result':'done','session_id':'fake'}))",out]
class FakeProjectBuddy:
    def command(self,t,prompt):
        return [sys.executable,"-c","from pathlib import Path;import json;Path('README.md').write_text('new version');print(json.dumps({'result':'changed README'}))"]
class HubTest(unittest.TestCase):
    def test_oauth_and_mcp_worker_roundtrip(self):
        # A restart must reconcile a lost Worker even before the first MCP or Web request.
        lost=store.submit("lost worker","offline")
        store.claim("offline")
        with store.db(True) as conn:
            conn.execute("UPDATE tasks SET lease_until=1 WHERE id=?",(lost["id"],))
        with TestClient(app,base_url="http://localhost:8080") as c:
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
            res=c.get("/authorize",params={"client_id":cid,"redirect_uri":body["redirect_uris"][0],"response_type":"code","scope":"jobs offline_access","state":"xyz","code_challenge":challenge,"code_challenge_method":"S256","resource":"http://localhost:8080/mcp"},follow_redirects=False)
            self.assertIn(res.status_code,(302,303,307),res.text)
            rid=parse_qs(urlsplit(res.headers["location"]).query)["request"][0]
            # Same-origin browser form POSTs retain Origin under strict-origin;
            # null or cross-origin requests must still fail closed.
            origin={"Origin":"http://localhost:8080"}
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
            self.assertEqual(c.post("/worker/catalog",headers=H,json={"worker":"test","id":catalog["id"],"lease":catalog["lease"],"items":[{"id":"fake-fast","name":"Fast","max_input":64000,"credits":"x0.1","efforts":["low"]}]}).status_code,200)
            self.assertIn("fake-fast",c.get("/executors").text)
            self.assertEqual(c.post("/action",headers=origin,data={"csrf":csrf,"do":"models","enabled_models":"fake-fast","model":"fake-fast","model_policy":"on"},follow_redirects=False).status_code,303)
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
if __name__=="__main__":unittest.main()
