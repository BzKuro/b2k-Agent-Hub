"""Synthetic HTTPS SDK + Web consent wire test. No network, model or credentials."""
import base64,hashlib,json,os,re,tempfile,sys
from urllib.parse import urlsplit,parse_qs
from html import unescape
from pathlib import Path
from starlette.testclient import TestClient
temp=tempfile.TemporaryDirectory()
base="https://fixture.invalid"
password="synthetic-password-0123456789"
worker_token="x"*40
os.environ.update(HUB_MODE="https",HUB_BASE_URL=base,ADMIN_PASSWORD=password,WORKER_TOKEN=worker_token,
    HUB_DB=temp.name+"/hub.sqlite3",HUB_IMAGE_ID="sha256:"+"a"*64,WORKER_IMAGE_ID="sha256:"+"b"*64)
os.environ.pop("ALLOW_HTTP_DEV",None)
from hub.server import app,store,management
from hub import VERSION
from hub import admin_protocol as P
from worker.admin_store import SkillManager
mgr=SkillManager(Path(temp.name)/"managed")
origin={"Origin":base}
private={"Authorization":"Bearer "+worker_token}
callback="https://chatgpt.com/connector_platform_oauth_redirect"
def hidden(page,n):
    v=re.search(r'name="'+re.escape(n)+r'" value="([^"]+)"',page)
    assert v,(n,page[:400])
    return unescape(v.group(1))
def rpc(c,token,method,params=None):
    r=c.post("/mcp",headers={"Authorization":"Bearer "+token,"Accept":"application/json, text/event-stream"},
      json={"jsonrpc":"2.0","id":1,"method":method,"params":params or {}})
    assert r.status_code==200,r.text
    return r.json()["result"]
def call(c,token,name,arguments,ok=True):
    r=rpc(c,token,"tools/call",{"name":name,"arguments":arguments})
    assert not r.get("isError",False) if ok else r.get("isError",False),r
    return r.get("structuredContent") or (json.loads(r["content"][0]["text"]) if ok else r)
def authorize(c,scope,manage=False,custom=False,cid=None):
    if not cid:
        reg=c.post("/register",json={"client_name":"synthetic-client","redirect_uris":[callback],
            "grant_types":["authorization_code","refresh_token"],"response_types":["code"],"token_endpoint_auth_method":"none","scope":scope})
        assert reg.status_code in (200,201),reg.text
        cid=reg.json()["client_id"]
    verifier="v"*64
    challenge=base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    r=c.get("/authorize",params={"client_id":cid,"redirect_uri":callback,"response_type":"code","scope":scope,"state":"fixture",
        "code_challenge":challenge,"code_challenge_method":"S256","resource":base+"/mcp"},follow_redirects=False)
    assert r.status_code in (302,303,307),r.text
    rid=parse_qs(urlsplit(r.headers["location"]).query)["request"][0]
    data={"request":rid,"password":password}
    if manage:
        page=c.get("/oauth/approve",params={"request":rid})
        assert 'name="manage_all"' in page.text,page.text
        assert "请求权限" in page.text and callback in page.text
        data.update(manage_all="yes",manage_nonce=hidden(page.text,"manage_nonce"))
        if custom:data.update(manage_mode="custom",manage_days="1",manage_group="admin.read")
        assert c.post("/oauth/approve",data=data,headers={"Origin":"https://other.invalid"}).status_code==403
        assert c.post("/oauth/approve",data={**data,"manage_nonce":"invalid"},headers=origin).status_code==403
    r=c.post("/oauth/approve",headers=origin,data=data)
    assert r.status_code==200,r.text
    url=unescape(re.search(r'id="oauth-return" href="([^"]+)"',r.text)[1])
    code=parse_qs(urlsplit(url).query)["code"][0]
    if manage:
        repeated=c.get("/oauth/approve",params={"request":rid})
        assert repeated.status_code==200 and "管理授权已确认" in repeated.text
        assert "重新发起连接" in repeated.text and 'name="password"' not in repeated.text
        assert code not in repeated.text and "oauth-return" not in repeated.text
    t=c.post("/token",data={"client_id":cid,"grant_type":"authorization_code","code":code,"redirect_uri":callback,"code_verifier":verifier})
    assert t.status_code==200,t.text
    return {**t.json(),"client_id":cid}

def pairing_wire():
    with TestClient(app,base_url=base) as c:
        a=authorize(c,"jobs offline_access");jobs=a["access_token"]
        b=authorize(c,"jobs offline_access",cid=a["client_id"]);other=b["access_token"]
        assert "worker.manage" not in a["scope"].split()
        assert c.get("/manage",follow_redirects=False).status_code==303
        assert c.post("/login",headers=origin,data={"password":password},follow_redirects=False).status_code==303
        ident={"instance_id":mgr.instance_id,"boot_id":mgr.boot_id}
        obs={"protocol":1,"release":VERSION,"cli_version":P.CLI_PIN,"image_id":"sha256:"+"b"*64,
             "epoch":"","quiescent":True,"ordinary_outbox_empty":True,"management_unresolved":False,"inventory":mgr.snapshot(),**ident}
        r=c.post("/worker/admin/observe",headers=private,json=obs);assert r.status_code==200
        obs["epoch"]=r.json()["epoch"];assert c.post("/worker/admin/observe",headers=private,json=obs).status_code==200
        page=c.get("/manage/confirm?do=enable&enabled=1")
        csrf=hidden(page.text,"csrf")
        assert c.post("/manage/action",headers=origin,data={"csrf":csrf,"do":"enable","enabled":"1","nonce":hidden(page.text,"nonce"),"password":password},follow_redirects=False).status_code==303
        pair=call(c,jobs,"manage_workbuddy",{"operation":"status"})
        assert pair["state"]=="pairing_required" and "revision" not in pair and "worker" not in pair
        call(c,jobs,"manage_workbuddy",{"operation":"settings.get"},ok=False)
        fields={"csrf":csrf,"do":"pair_preview","challenge":pair["challenge"]}
        assert c.post("/manage/action",headers={"Origin":"https://wrong.invalid"},data=fields).status_code==403
        assert c.post("/manage/action",headers=origin,data={**fields,"csrf":"wrong"}).status_code==403
        assert c.post("/manage/action",headers=origin,data={**fields,"challenge":"wrong"},follow_redirects=False).status_code==400
        preview=c.post("/manage/action",headers=origin,data=fields)
        assert preview.status_code==200 and pair["family_id"] in preview.text and pair["client_id"] in preview.text
        approve={"csrf":csrf,"do":"pair_approve","challenge":pair["challenge"],"nonce":hidden(preview.text,"nonce"),"password":password}
        assert c.post("/manage/action",headers=origin,data={**approve,"password":"bad"},follow_redirects=False).status_code==403
        assert c.post("/manage/action",headers=origin,data={**approve,"nonce":"bad"},follow_redirects=False).status_code==400
        assert c.post("/manage/action",headers=origin,data=approve,follow_redirects=False).status_code==303
        assert c.post("/manage/action",headers=origin,data=approve,follow_redirects=False).status_code==400
        assert "已配对" in c.get("/manage").text
        st=call(c,jobs,"manage_workbuddy",{"operation":"status"});assert st["enabled"]
        # Same OAuth client ID, different family: never inherits a local grant.
        call(c,other,"manage_workbuddy",{"operation":"settings.get"},ok=False)
        other_pair=call(c,other,"manage_workbuddy",{"operation":"status"})
        assert other_pair["state"]=="pairing_required" and other_pair["family_id"]!=pair["family_id"]
        # Pairing survives standard refresh with unchanged OAuth scope.
        refreshed=c.post("/token",data={"client_id":a["client_id"],"grant_type":"refresh_token","refresh_token":a["refresh_token"]})
        assert refreshed.status_code==200,refreshed.text
        assert "worker.manage" not in refreshed.json()["scope"].split()
        assert c.post("/mcp",headers={"Authorization":"Bearer "+jobs,"Accept":"application/json, text/event-stream"},json={"jsonrpc":"2.0","id":1,"method":"tools/list"}).status_code==401
        jobs=refreshed.json()["access_token"]
        st=call(c,jobs,"manage_workbuddy",{"operation":"status"})
        gen=mgr.snapshot()["generation"]
        r=call(c,jobs,"manage_workbuddy",{"operation":"skills.install","request_id":"paired-install","expected_revision":st["revision"],"skill_id":"tdd","package_digest":P.PACKAGE_DIGESTS["tdd"],"expected_generation":gen})
        assert r["state"]=="queued"
        assert c.post("/worker/admin/observe",headers=private,json=obs).status_code==200
        claim=c.post("/worker/admin/claim",headers=private,json={**ident,"epoch":obs["epoch"]}).json()["operation"]
        body={**ident,**{k:claim[k] for k in ("op_id","claim_id","fingerprint")}}
        intent=mgr.prepare(claim["operation"],claim["payload"],claim["op_id"],claim["fingerprint"])
        permit=c.post("/worker/admin/begin",headers=private,json={**body,"before":intent["before"],"after":intent["after"]}).json()["permit"]
        receipt=mgr.apply(intent,permit)
        assert c.post("/worker/admin/finish",headers=private,json={**body,"receipt":receipt}).json()["state"]=="committed_confirmed"
        assert call(c,jobs,"manage_workbuddy",{"operation":"operation.status","operation_id":r["operation_id"]})["state"]=="succeeded"
        view=c.get("/manage/confirm?do=revoke&family_id="+pair["family_id"]).text
        revoke_nonce=re.search(r'name="family_id" value="'+pair["family_id"]+r'"><input type="hidden" name="nonce" value="([^"]+)"',view)
        assert revoke_nonce
        revoke={"csrf":csrf,"do":"revoke","family_id":pair["family_id"],"nonce":unescape(revoke_nonce[1]),"password":password}
        assert c.post("/manage/action",headers=origin,data=revoke,follow_redirects=False).status_code==303
        call(c,jobs,"manage_workbuddy",{"operation":"skills.list"},ok=False)
        assert len(rpc(c,jobs,"tools/list")["tools"])==13
        job=call(c,jobs,"submit_task",{"title":"after revoke","instruction":"fixture only","request_id":"paired-after-revoke"})
        assert job["status"]=="queued"
        assert call(c,jobs,"manage_workbuddy",{"operation":"status"})["state"]=="pairing_required"
    mgr.close();temp.cleanup()
    print("pairing-wire:PASS")
if "--pairing" in sys.argv:
    pairing_wire();sys.exit(0)

with TestClient(app,base_url=base) as c:
    # New jobs-only authorization can never execute management. The original
    # twelve tools remain available irrespective of the new management grant.
    jobs=authorize(c,"jobs offline_access")["access_token"]
    tools={x["name"]:x for x in rpc(c,jobs,"tools/list")["tools"]}
    baseline=json.loads((Path(__file__).with_name("contract-v034-tools.json")).read_text())
    assert len(tools)==13 and set(tools)-set(baseline)=={"manage_workbuddy"}
    assert {k:tools[k] for k in baseline}==baseline,"old twelve MCP contracts drifted"
    assert tools["manage_workbuddy"]["inputSchema"]["additionalProperties"] is False
    call(c,jobs,"manage_workbuddy",{"operation":"status"},ok=False)
    assert c.get("/manage",follow_redirects=False).status_code==303
    login=c.post("/login",headers=origin,data={"password":password},follow_redirects=False)
    assert login.status_code==303
    # Private admin route authenticates before reading payload.
    assert c.post("/worker/admin/observe",content=b"x"*(P.WIRE_LIMIT+10)).status_code==401
    assert c.post("/worker/admin/observe",headers=private,content=b"x"*(P.WIRE_LIMIT+10)).status_code==413
    assert c.post("/worker/admin/observe",headers=private,content=b'{"x":1,"x":2}').status_code==400
    ident={"instance_id":mgr.instance_id,"boot_id":mgr.boot_id}
    inv=mgr.snapshot()
    obs={"protocol":1,"release":VERSION,"cli_version":P.CLI_PIN,"image_id":"sha256:"+"b"*64,
         "epoch":"","quiescent":True,"ordinary_outbox_empty":True,"management_unresolved":False,"inventory":inv,**ident}
    a=c.post("/worker/admin/observe",headers=private,json=obs);assert a.status_code==200,a.text
    obs["epoch"]=a.json()["epoch"];a=c.post("/worker/admin/observe",headers=private,json=obs);assert a.status_code==200,a.text
    page=c.get("/manage/confirm?do=enable&enabled=1");assert page.status_code==200,page.text
    csrf=hidden(page.text,"csrf");nonce=hidden(page.text,"nonce")
    toggle={"csrf":csrf,"do":"enable","enabled":"1","nonce":nonce,"password":password}
    assert c.post("/manage/action",data=toggle,follow_redirects=False).status_code==403
    assert c.post("/manage/action",data=toggle,headers={"Origin":"https://other.invalid"},follow_redirects=False).status_code==403
    q=c.post("/manage/action",data=toggle,headers=origin,follow_redirects=False);assert q.status_code==303,q.text
    # Old family still ordinary, can only create a proposal (not mutate).
    pr=call(c,jobs,"manage_workbuddy",{"operation":"queue.pause","request_id":"jobs-proposal"})
    assert set(pr)=={"proposal_id","state","approval_required"}
    assert not store.settings()["paused"]
    call(c,jobs,"manage_workbuddy",{"operation":"settings.get"},ok=False)
    # Explicitly requested scope + owner consent using same-origin one-time nonce.
    plain=authorize(c,"jobs offline_access worker.manage")
    assert "worker.manage" not in plain["scope"].split()
    small=authorize(c,"jobs offline_access worker.manage",True,custom=True)["access_token"]
    assert call(c,small,"manage_workbuddy",{"operation":"status"})["enabled"]
    call(c,small,"manage_workbuddy",{"operation":"skills.list"},ok=False)
    grant=authorize(c,"jobs offline_access worker.manage",True)
    assert "worker.manage" in grant["scope"].split()
    token=grant["access_token"]
    st=call(c,token,"manage_workbuddy",{"operation":"status"});assert st["enabled"]
    # User supplied fields cannot forge identity or bypass the strict argument model.
    call(c,token,"manage_workbuddy",{"operation":"status","client_id":"owner"},ok=False)
    call(c,token,"manage_workbuddy",{"operation":"status","command":"id"},ok=False)
    call(c,token,"manage_workbuddy",{"operation":"settings.update","request_id":"bad","expected_revision":st["revision"],"daily_limit":True},ok=False)
    r=call(c,token,"manage_workbuddy",{"operation":"skills.install","request_id":"first","expected_revision":st["revision"],"skill_id":"tdd",
          "package_digest":P.PACKAGE_DIGESTS["tdd"],"expected_generation":inv["generation"]})
    assert r["state"]=="queued"
    # Real private HTTP contract to apply the exact approved Skill once.
    ob=c.post("/worker/admin/observe",headers=private,json=obs);assert ob.status_code==200,ob.text
    req=c.post("/worker/admin/claim",headers=private,json={**ident,"epoch":obs["epoch"]});assert req.status_code==200,req.text
    claim=req.json()["operation"];assert claim is not None,req.text
    body={**ident,**{k:claim[k] for k in ("op_id","claim_id","fingerprint")}}
    intent=mgr.prepare(claim["operation"],claim["payload"],claim["op_id"],claim["fingerprint"])
    beg=c.post("/worker/admin/begin",headers=private,json={**body,"before":intent["before"],"after":intent["after"]});assert beg.status_code==200,beg.text
    perm=beg.json()["permit"];assert perm,beg.text
    assert c.post("/worker/admin/begin",headers=private,json={**body,"before":intent["before"],"after":intent["after"]}).status_code==400
    receipt=mgr.apply(intent,perm)
    fin=c.post("/worker/admin/finish",headers=private,json={**body,"receipt":receipt});assert fin.status_code==200,fin.text
    assert fin.json()["state"]=="committed_confirmed",fin.text
    dup=c.post("/worker/admin/finish",headers=private,json={**body,"receipt":receipt});assert dup.json()==fin.json()
    assert call(c,token,"manage_workbuddy",{"operation":"operation.status","operation_id":r["operation_id"]})["state"]=="succeeded"
    # Turning management off downgrades the same bearer, but original jobs tools
    # remain usable. Reopening cannot silently restore its grant.
    view=c.get("/manage/confirm?do=enable&enabled=0");csrf=hidden(view.text,"csrf");nonce=hidden(view.text,"nonce")
    data={"csrf":csrf,"do":"enable","enabled":"0","nonce":nonce,"password":password}
    off=c.post("/manage/action",headers=origin,data=data,follow_redirects=False);assert off.status_code==303,off.text
    call(c,token,"manage_workbuddy",{"operation":"status"},ok=False)
    assert len(rpc(c,token,"tools/list")["tools"])==13
    job=call(c,token,"submit_task",{"title":"synthetic queued only","instruction":"no actual execution","request_id":"fixture-queue"})
    assert job["status"]=="queued"
    # Real entry point returns transient 503 on ordinary delivery pressure.
    # No model launched. Temporarily create a synthetic lease on this queued
    # job and verify rejection cannot consume either reserve.
    from unittest.mock import patch
    t=store.claim("wire-fixture")
    assert t and t["id"]==job["id"]
    result={"id":t["id"],"lease":t["lease"],"worker":"wire-fixture","status":"succeeded","summary":"fixture","artifacts":{"a.txt":base64.b64encode(b"fixture").decode()}}
    with patch.object(store.control,"available",return_value=(1024,0)):
        failure=c.post("/worker/finish",headers=private,json=result)
        assert failure.status_code==503,failure.text
        assert store.control.valid()
    assert c.post("/worker/finish",headers=private,json=result).status_code==200
    # The post-commit inventory is not assumed to still have its physical
    # reserve; actual supervisor supplies a fresh protected snapshot before re-enable.
    obs["inventory"]=mgr.snapshot()
    fresh=c.post("/worker/admin/observe",headers=private,json=obs);assert fresh.status_code==200,fresh.text
    page=c.get("/manage/confirm?do=enable&enabled=1");data={"csrf":hidden(page.text,"csrf"),"do":"enable","enabled":"1","nonce":hidden(page.text,"nonce"),"password":password}
    on=c.post("/manage/action",headers=origin,data=data,follow_redirects=False);assert on.status_code==303,on.text
    response=call(c,token,"manage_workbuddy",{"operation":"status"})
    assert response["state"]=="pairing_required" and "revision" not in response
mgr.close();temp.cleanup()
print("wire:PASS")
