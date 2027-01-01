"""Remote MCP entrypoint, owner dashboard and private worker protocol."""
import asyncio, base64, os, logging, json, httpx, sqlite3
from contextlib import asynccontextmanager, suppress
from urllib.parse import urlsplit
from typing import Literal
from mcp.types import ToolAnnotations
from mcp.server.fastmcp import FastMCP
from mcp.server.auth.settings import AuthSettings, ClientRegistrationOptions, RevocationOptions
from mcp.server.transport_security import TransportSecuritySettings
from mcp.client.streamable_http import streamable_http_client
from mcp import ClientSession
from pydantic import AnyHttpUrl, StrictStr, StrictInt, StrictBool
from mcp.server.auth.middleware.auth_context import get_access_token
from . import admin_protocol as AP
from .management import Management
from .control_space import DeferredDelivery
from starlette.responses import JSONResponse, StreamingResponse
from . import VERSION
from .store import Store, MAX_TOTAL, MAX_FILES, MAX_FILE, TERMINAL, bounded, json_digest
from .auth import OAuth, equal
from .dispatch import offload
from .projects import Projects, project_error
from .web import install_web
from .uploads import UploadGate,bounded_body
from .result_receive import SpoolBudget,receive as receive_result
from .result_wire import MEDIA_TYPE,canonical_hash,canonical_parts,large_result
from .memory import release_heap
from .origin import canonical_origin,origin_variants,host_variants
from starlette.exceptions import HTTPException

os.umask(0o077)
BASE=os.environ["HUB_BASE_URL"].rstrip("/")
parts=urlsplit(BASE)
MODE=os.getenv("HUB_MODE","https")
if MODE!="https":raise RuntimeError("Public HTTP setup mode was removed; migrate to HTTPS using the installer")
if not parts.netloc or parts.path or parts.query or parts.fragment or parts.username:
    raise RuntimeError("HUB_BASE_URL must be an origin without path")
if parts.scheme!="https":raise RuntimeError("HUB_BASE_URL must be an HTTPS origin")
BASE=canonical_origin(BASE)
if BASE is None:raise RuntimeError("HUB_BASE_URL must be a valid HTTPS origin")
parts=urlsplit(BASE)
PASSWORD=os.environ["ADMIN_PASSWORD"]
WORKER_KEY=os.environ["WORKER_TOKEN"]
if len(PASSWORD)<20 or len(WORKER_KEY)<32:raise RuntimeError("Generate strong administrator and worker secrets")
store=Store(os.getenv("HUB_DB","/data/hub.sqlite3"))
projects=Projects(store)
management=Management(store)
oauth=OAuth(store,BASE,PASSWORD,os.getenv("OAUTH_REDIRECT_ALLOWLIST","").split())
logger=logging.getLogger("hub")
# A private archive URL may carry a short-lived signature in its query.
logging.getLogger("httpx").setLevel(logging.WARNING)

@asynccontextmanager
async def lifecycle(application):
    async def reap():
        while True:
            await asyncio.sleep(20)
            try:
                await asyncio.to_thread(store.reap)
            except sqlite3.Error:
                logger.exception("Could not reap stale leases; retrying next cycle")
    # FastMCP's own server lifespan is per request in stateless mode.
    # Run one sweeper per ASGI app, independent of MCP requests.
    async with sdk_lifespan(application) as state:
        # Keep WAL/SHM inode identities allocated for the server lifetime.
        # Emergency transactions must reach their dedicated reserve even
        # when the filesystem has no inode left for a fresh WAL/SHM pair.
        keeper=sqlite3.connect(store.path,timeout=15,check_same_thread=False)
        keeper.execute("SELECT name FROM sqlite_master").fetchall()
        try:
            await asyncio.to_thread(store.reap)
            # Image IDs are supplied only by the trusted local installer.
            # When admission is sealed or disk full a write may fail. An
            # unchanged identity is safe; a changed identity must never
            # inherit a persisted enabled grant by swallowing that failure.
            h=os.getenv("HUB_IMAGE_ID","");w=os.getenv("WORKER_IMAGE_ID","")
            h=h if AP.IMAGE.fullmatch(h) else "";w=w if AP.IMAGE.fullmatch(w) else ""
            try:await asyncio.to_thread(management.set_expected_images,h,w)
            except ValueError:
                with store.db() as c:
                    m=c.execute("SELECT hub_image_id,worker_image_id FROM mgmt_meta WHERE id=1").fetchone()
                    if not m or (m[0],m[1])!=(h,w):
                        raise RuntimeError("Cannot persist changed image identity; keep admission closed") from None
            t=asyncio.create_task(reap())
            try:yield state
            finally:
                t.cancel()
                with suppress(asyncio.CancelledError):await t
        finally:keeper.close()

mcp=FastMCP("B2K Agent Hub",instructions="Delegate independent, non-sensitive repetitive tasks to WorkBuddy. Return short results and artifact IDs. You own review; never treat worker claims as verified. No automatic merge.",
    auth_server_provider=oauth,auth=AuthSettings(issuer_url=AnyHttpUrl(BASE),resource_server_url=AnyHttpUrl(BASE+"/mcp"),
    client_registration_options=ClientRegistrationOptions(enabled=True,valid_scopes=["jobs","offline_access","worker.manage"],default_scopes=["jobs","offline_access"]),
    revocation_options=RevocationOptions(enabled=True),required_scopes=["jobs"]),
    host="0.0.0.0",port=8080,stateless_http=True,json_response=True,streamable_http_path="/mcp",
    max_request_body_size=24*1024*1024,
    transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=True,allowed_hosts=list(dict.fromkeys([*host_variants(BASE),"hub:8080","127.0.0.1:8080","localhost:8080"])),allowed_origins=origin_variants(BASE)))
def decode_files(files, *, consume=False):
    files=files or {}
    if not isinstance(files,dict) or len(files)>MAX_FILES:raise ValueError("Invalid files")
    if any(not isinstance(x,str) or len(x)>4*((MAX_FILE+2)//3) for x in files.values()):raise ValueError("Invalid file or file exceeds 8 MiB")
    if sum(len(x) for x in files.values())>MAX_TOTAL*4//3+MAX_FILES*4:raise ValueError("Input exceeds size limit")
    if not consume:return {k:base64.b64decode(v,validate=True) for k,v in files.items()}
    # Only private finish calls opt in after canonical digest verification.
    # Drop each encoded value as soon as its decoded bytes are available.
    decoded={}
    for name in list(files):
        decoded[name]=base64.b64decode(files.pop(name),validate=True)
    return decoded


def store_tool(*, annotations):
    # FastMCP runs sync handlers inline. Register an async adapter with the
    # same signature and schema, keeping the original callable for local use.
    def register(func):
        mcp.add_tool(offload(func), annotations=annotations)
        return func
    return register

@store_tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True, openWorldHint=True))
def submit_task(title:str,instruction:str,mode:str="workspace",project_id:str|None=None,
                input_files:dict[str,str]|None=None,artifact_ids:list[str]|None=None,origin:str="chatgpt",executor:str="workbuddy",model:str|None=None,context_window:str|None=None,max_turns:int|None=None,effort:str|None=None,context_mode:str|None=None,request_id:str|None=None)->dict:
    """Queue an independent task, including goal, constraints, and acceptance criteria. Text/workspace/project modes; files are base64. Project mode requires an approved project ID and creates a draft PR only for changes. Returns task ID immediately. For retrying a lost response, reuse the same request_id and content; use a new ID for intentional repetition."""
    return store.submit(title,instruction,mode,origin,decode_files(input_files),artifact_ids,project_id=project_id,executor=executor,execution={"model":model,"context_window":context_window,"max_turns":max_turns,"effort":effort,"context_mode":context_mode},request_id=request_id)
@store_tool(annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=False))
def get_task(task_id:str,include_log:bool=False)->dict:
    """Read compact task status, result summary, artifact metadata, draft PR. Request log only when debugging."""
    return store.get(task_id,include_log)
@store_tool(annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=False))
def list_tasks(status:str|None=None,limit:int=20,offset:int=0)->list[dict]:
    """List tasks without full logs or prompts."""
    return store.list(limit,status,offset)
@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=False))
async def wait_task(task_id:str,seconds:int=18)->dict:
    """Wait at most 20 seconds for a task; do not repeatedly poll if other useful work is possible."""
    end=asyncio.get_running_loop().time()+max(0,min(seconds,20))
    while True:
        r=await asyncio.to_thread(store.get,task_id)
        remaining=end-asyncio.get_running_loop().time()
        if r["status"] in TERMINAL or remaining<=0:return r
        await asyncio.sleep(min(2,remaining))
@store_tool(annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=False))
def get_artifact(artifact_id:str,offset:int=0,length:int=6000,encoding:Literal["text","base64","utf8","utf-8"]="text")->dict:
    """Read a requested artifact slice only. Use text (UTF-8; utf8 and utf-8 are aliases) or base64 for bytes. Offset and length count characters in text mode, bytes in base64 mode; use next_offset for pagination."""
    from .artifacts import artifact_slice
    return artifact_slice(store,artifact_id,offset,length,encoding)
@store_tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True, openWorldHint=False))
def cancel_task(task_id:str)->dict:
    """Cancel queued/running job. Does not roll back published PR."""
    return store.cancel(task_id)
@store_tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=False))
def review_task(task_id:str,verdict:str,note:str="")->dict:
    """Record supervisor review: accepted or changes_requested. No merge."""
    return store.review(task_id,verdict,note)
@store_tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True, openWorldHint=True))
def follow_up(task_id:str,instruction:str,artifact_ids:list[str]|None=None,request_id:str|None=None)->dict:
    """Start a fresh job with the previous summary, inherited execution options (unless absent in a legacy task), and selected parent outputs. Pass [] for no parent outputs; omitted selects all for non-project jobs. Prior inputs remain. Project follow-ups reuse an unchanged open draft PR. Reuse request_id with identical content to retry a lost response."""
    return store.follow_up(task_id,instruction,artifact_ids=artifact_ids,request_id=request_id)
@store_tool(annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=False))
def list_projects()->list[dict]:
    """List explicitly registered GitHub projects; never returns credentials."""
    return [{k:v for k,v in p.items() if k!="rules"} for p in projects.list()]
@store_tool(annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=False))
def list_models()->dict:
    """Use only currently enabled model IDs. If default_available is false, check warning and ask the owner to update the policy. Null means the CLI default or catalog is unverified."""
    st=store.catalog_status();st["models"]=[m for m in st["models"] if m["id"] in st["enabled"]]
    return st
@store_tool(annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=False))
def get_usage()->dict:
    """CLI-reported usage for tasks started today (Asia/Shanghai). Totals cover reported counters only; unknown credits or usage are not zero. Account balance is unknown. Actual model fields are reported facts, not requested IDs."""
    return store.usage_totals()
@store_tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True, openWorldHint=False))
def get_worker_status()->dict:
    """Queue and worker status, limits; credit balance not guessed. Reconciles expired leases, old logs and expired authorization records."""
    return store.status()

@store_tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True, openWorldHint=False))
def manage_workbuddy(operation:Literal["status","operation.status","audit.list","skills.list","skills.verify","skills.install","skills.update","skills.disable","skills.remove","skills.rollback","models.refresh","models.configure","settings.get","settings.update","queue.pause","queue.resume","queue.configure","queue.clear_health","storage.inspect","cache.cleanup","operation.cancel"],
                     request_id:StrictStr|None=None,expected_revision:StrictInt|None=None,
                     skill_id:Literal["tdd","verification-before-completion"]|None=None,package_digest:StrictStr|None=None,
                     expected_generation:StrictStr|None=None,model_id:StrictStr|None=None,enabled_model_ids:list[StrictStr]|None=None,
                     enforced:StrictBool|None=None,context_window:StrictStr|None=None,max_turns:StrictInt|None=None,
                     effort:StrictStr|None=None,context_mode:StrictStr|None=None,timeout:StrictInt|None=None,
                     concurrency:StrictInt|None=None,daily_limit:StrictInt|None=None,log_retention_days:StrictInt|None=None,
                     operation_id:StrictStr|None=None,cursor:StrictInt|None=None,limit:StrictInt|None=None,cache_plan_id:StrictStr|None=None)->dict:
    """Deterministic owner-authorized WorkBuddy management. No shell, credentials, host access or arbitrary packages. Management scope is separate and disabled by default. Old jobs-only clients cannot execute management; newly authorized jobs families can submit no-effect proposals. For writes provide a unique request_id and the authorized current revision (except emergency pause); reuse identical request_id on lost replies. Reviewed Skill changes require exact package digest/generation. Some effects require owner approval. Skills verify reports byte integrity and a specific ACP discovery session, never actual model invocation. Model quota/count is not a money limit."""
    auth=get_access_token()
    if not auth or not auth.token:raise ValueError("Management authorization required")
    payload={k:v for k,v in dict(skill_id=skill_id,package_digest=package_digest,expected_generation=expected_generation,
        model=model_id,enabled_models=enabled_model_ids,model_policy=enforced,context_window=context_window,
        max_turns=max_turns,effort=effort,context_mode=context_mode,timeout=timeout,concurrency=concurrency,
        daily_limit=daily_limit,log_retention_days=log_retention_days,operation_id=operation_id,cursor=cursor,
        limit=limit,cache_plan_id=cache_plan_id).items() if v is not None}
    result=management.call(auth.token,operation,payload,request_id,expected_revision)
    return AP.bound(result,AP.PUBLIC_RESULT_LIMIT,"Management response")

# SDK's default Pydantic argument model ignores extras; fail closed for the
# new management tool without changing the original 12 contracts.
_admin_tool=mcp._tool_manager.get_tool("manage_workbuddy")
_admin_model=_admin_tool.fn_metadata.arg_model
_admin_model.model_config["extra"]="forbid"
_admin_model.model_rebuild(force=True)
_admin_tool.parameters=_admin_model.model_json_schema()

# The private Worker uses at most 48 MiB for a full result (artifacts plus
# changes). Small protocol messages need no such allowance. A legacy ACP
# catalog may contain escaped Unicode; 16 MiB covers its 2 MiB source budget.
WORKER_BODY_LIMITS={"finish":48*1024*1024,"catalog":16*1024*1024,
                    **dict.fromkeys(("observe","claim","heartbeat","launch","receipt"),64*1024)}

async def read_json(req,limit=48*1024*1024):
    try:b=await bounded_body(req,limit,"Request")
    except HTTPException as exc:raise ValueError(exc.detail) from None
    # Match json.loads(bytes/bytearray)'s BOM/UTF-16/32 and surrogate handling
    # for old Worker requests, but release the bytes before the JSON parser
    # constructs a second large object graph.
    raw=b.decode(json.detect_encoding(b),"surrogatepass")
    del b
    v=json.loads(raw)
    if not isinstance(v,dict):raise ValueError("Expected JSON object")
    return v


async def claim_json(task):
    """Same JSON claim schema, with bounded binary and ASCII encoding chunks."""
    limit=64*1024
    buf=bytearray()
    parts=canonical_parts({"task":task},sort_keys=False)
    try:
        for part in parts:
            for pos in range(0,len(part),limit):
                buf.extend(part[pos:pos+limit])
                if len(buf)>=limit:
                    yield bytes(buf)
                    buf.clear()
        if buf:yield bytes(buf)
    finally:
        # End the generator before releasing large raw attachments/archives.
        parts.close()
        del parts,task
        await asyncio.to_thread(release_heap)

async def knowledge(task,project):
    """Optional bounded, read-only project context via official MCP client."""
    url=os.getenv("HINDSIGHT_MCP_URL","")
    bank=project["knowledge_bank"]
    if not url or not bank:return None
    if urlsplit(url).scheme!="https":raise ValueError("Hindsight endpoint requires HTTPS")
    headers={}
    if os.getenv("HINDSIGHT_TOKEN"):headers["Authorization"]="Bearer "+os.environ["HINDSIGHT_TOKEN"]
    async with asyncio.timeout(20):
        async with httpx.AsyncClient(headers=headers,timeout=20) as client, streamable_http_client(url,http_client=client) as (read,write,_):
            async with ClientSession(read,write) as session:
                await session.initialize()
                result=await session.call_tool("search_knowledge_bank",{"bank_id":bank,"query":task["instruction"][:1500],"max_tokens":1500,"budget":"low"})
                if result.isError:raise RuntimeError("Hindsight search failed")
                return "\n".join(c.text for c in result.content if getattr(c,"type",None)=="text")[:8000]

@mcp.custom_route("/healthz",methods=["GET"])
async def health(req):return JSONResponse({"status":"ok","version":VERSION,"mode":MODE})
_admin_slots=asyncio.Semaphore(8)
@mcp.custom_route("/worker/admin/{action}",methods=["POST"])
async def worker_admin(req):
    if not equal(req.headers.get("Authorization"),"Bearer "+WORKER_KEY):return JSONResponse({"error":"Unauthorized"},401)
    try:await asyncio.wait_for(_admin_slots.acquire(),timeout=2)
    except asyncio.TimeoutError:return JSONResponse({"error":"Management request budget"},429)
    try:
        data=await bounded_body(req,AP.WIRE_LIMIT,"Management")
        body=AP.strict_json(bytes(data))
        method={"observe":management.worker_observe,"claim":management.worker_claim,"begin":management.worker_begin,
            "receipt":management.worker_receipt,"finish":management.worker_finish,"no-effect":management.worker_no_effect,
            "abort":management.worker_abort}.get(req.path_params["action"])
        if method is None:return JSONResponse({"error":"Unknown management action"},404)
        result=await asyncio.to_thread(method,body)
        return JSONResponse(AP.bound(result,AP.WIRE_LIMIT-1024,"Management response"))
    except HTTPException as e:return JSONResponse({"error":e.detail},e.status_code)
    except (ValueError,KeyError,TypeError,RecursionError) as e:return JSONResponse({"error":str(e)[:300]},400)
    except Exception:
        # Never log raw private protocol payload or receipt.
        logger.error("Management protocol request failed")
        return JSONResponse({"error":"Management protocol unavailable"},500)
    finally:_admin_slots.release()

def finish_result(body,args,payload_hash,*,staged=False):
    receipt=store.result_receipt(*args,payload_hash)
    if receipt["state"]=="acknowledged":return JSONResponse(receipt)
    if receipt["state"]!="pending":return JSONResponse(receipt,409)
    status=body["status"];summary=str(body.get("summary",""));error=str(body.get("error",""))
    files=(body.get("artifacts") or {}) if staged else decode_files(body.get("artifacts"),consume=True)
    result=dict(summary=summary,error=error,artifacts=files,log=str(body.get("log","")),
                session_id=str(body.get("session_id","")),pause=body.get("pause") is True,
                reported_usage=body.get("usage"),receipt_digest=payload_hash,
                pause_reason=body.get("pause_reason"))
    if status=="succeeded" and store.get(args[0])["mode"]=="project":
        r=projects.finish(*args,body.get("changes",[]),**result)
    else:
        r=store.finish(*args,status,**result)
    return JSONResponse({"state":"acknowledged","status":r["status"],"pr_url":r["pr_url"]})


_result_upload=asyncio.Lock()
_result_budget=SpoolBudget()


def staged_finish(body,digest,spool):
    # This thread owns the spool until ALL SQLite/Git work returns, even if
    # the HTTP request is cancelled. The Worker keeps its durable outbox
    # until it receives a matching terminal receipt.
    try:
        if canonical_hash(body)!=digest:raise ValueError("Result payload hash mismatch")
        args=(body["id"],body["lease"],bounded(body["worker"],100,"Worker"))
        return finish_result(body,args,digest,staged=True)
    finally:
        spool.close()
        release_heap()


@mcp.custom_route("/worker/finish-v2",methods=["POST"])
async def worker_finish_v2(req):
    if not equal(req.headers.get("Authorization"),"Bearer "+WORKER_KEY):return JSONResponse({"error":"Unauthorized"},401)
    if req.headers.get("Content-Type")!=MEDIA_TYPE:return JSONResponse({"error":"Invalid content type"},400)
    async def check(body,digest):
        args=(body["id"],body["lease"],bounded(body["worker"],100,"Worker"))
        return await asyncio.to_thread(store.result_receipt,*args,digest)
    try:
        try:await asyncio.wait_for(_result_upload.acquire(),timeout=2)
        except asyncio.TimeoutError:return JSONResponse({"error":"Ordinary upload busy","retryable":True},503)
        try:
            async with asyncio.timeout(60):
                receipt,body,digest,spool=await receive_result(req,store,_result_budget,check)
        finally:_result_upload.release()
        if receipt is not None:return JSONResponse(receipt,200 if receipt["state"]=="acknowledged" else 409)
        # run_in_executor submits synchronously; the scheduled function owns
        # cleanup. Shield does not cancel the executor on client disconnect.
        try:future=asyncio.get_running_loop().run_in_executor(None,staged_finish,body,digest,spool)
        except BaseException:
            spool.close()
            raise
        try:return await asyncio.shield(future)
        except asyncio.CancelledError:
            # The executor still owns the spool; consume any late exception
            # without logging potentially sensitive result data.
            future.add_done_callback(lambda f:f.exception() if not f.cancelled() else None)
            raise
    except (DeferredDelivery,OSError,asyncio.TimeoutError):
        return JSONResponse({"error":"Ordinary delivery deferred","retryable":True},503)
    except (ValueError,KeyError,TypeError,RecursionError) as e:return JSONResponse({"error":str(e)[:300]},400)
    except Exception:
        logger.exception("Private result delivery failed")
        return JSONResponse({"error":"Internal worker request error"},500)


@mcp.custom_route("/worker/{action}",methods=["POST"])
async def worker(req):
    if not equal(req.headers.get("Authorization"),"Bearer "+WORKER_KEY):return JSONResponse({"error":"Unauthorized"},401)
    try:
        action=req.path_params["action"]
        if action not in WORKER_BODY_LIMITS:return JSONResponse({"error":"Unknown action"},404)
        body=await read_json(req,WORKER_BODY_LIMITS[action])
        wid=bounded(body["worker"],100,"Worker")
        if action=="catalog":
            await asyncio.to_thread(store.catalog_finish,wid,body["id"],body["lease"],body.get("items",[]),body.get("error",""))
            return JSONResponse({"ok":True})
        if action=="observe":
            await asyncio.to_thread(store.observe_worker,wid,str(body.get("version","")),str(body.get("info","")),str(body.get("worker_version","")))
            return JSONResponse({"ok":True})
        if action=="claim":
            identity=(wid,str(body.get("version","")),str(body.get("info","")),str(body.get("worker_version","")))
            # The update is not atomic across containers. Report an incompatible
            # Worker but never hand it new work; receipt/finish remain available.
            if identity[3]!=VERSION:
                await asyncio.to_thread(store.observe_worker,wid,identity[1],"版本不一致，已停止领取；请同时更新 Hub 和 Worker",identity[3])
                return JSONResponse({"task":None,"blocked":"worker_version_mismatch","hub_version":VERSION})
            job=await asyncio.to_thread(store.catalog_claim,*identity)
            if job:return JSONResponse({"task":None,"maintenance":job})
            t=await asyncio.to_thread(store.claim,*identity,stream_files=True)
            if t and t["mode"]=="project":
                try:
                    t["project"]=await asyncio.to_thread(projects.prepare,t,stream_archive=True)
                    p=await asyncio.to_thread(projects.get,t["project_id"])
                    if p["knowledge_bank"] and t.get("context_mode")=="project":
                        try:t["knowledge"]=await knowledge(t,p)
                        except Exception:t["knowledge_warning"]="Project knowledge unavailable; use repository only."
                except Exception as e:
                    await asyncio.to_thread(store.finish,t["id"],t["lease"],wid,"failed",error=project_error(e))
                    return JSONResponse({"task":None})
            if t and (t.get("files") or t.get("project")):
                return StreamingResponse(claim_json(t), media_type="application/json")
            return JSONResponse({"task":t})
        args=(body["id"],body["lease"],wid)
        if action=="heartbeat":return JSONResponse(await asyncio.to_thread(store.heartbeat,*args))
        if action=="launch":return JSONResponse(await asyncio.to_thread(store.authorize_launch,*args))
        if action=="receipt":
            receipt=await asyncio.to_thread(store.result_receipt,*args,body["payload_hash"])
            # Explicit capability negotiation: old clients see byte-for-byte
            # the existing receipt fields; new clients use V2 only when offered.
            if type(body.get("result_wire")) is int and body["result_wire"]==2 and receipt["state"]=="pending":
                receipt["result_wire"]=2
            return JSONResponse(receipt)
        if action=="finish":
            # Legacy private endpoint and old durable JSON payloads retain the
            # exact canonical digest and acknowledged/replay semantics.
            payload_hash=json_digest(body)
            trim=large_result(body)
            try:return await asyncio.to_thread(finish_result,body,args,payload_hash)
            finally:
                del body
                if trim:await asyncio.to_thread(release_heap)
        return JSONResponse({"error":"Unknown action"},404)
    except DeferredDelivery as e:return JSONResponse({"error":str(e)[:300],"retryable":True},503)
    except (ValueError,KeyError,TypeError) as e:return JSONResponse({"error":str(e)[:300]},400)
    except Exception:
        logger.exception("Worker request failed")
        return JSONResponse({"error":"Internal worker request error"},500)

install_web(mcp,store,projects,oauth,BASE,management=management)
app=mcp.streamable_http_app()
app.add_middleware(UploadGate)
sdk_lifespan=app.router.lifespan_context
app.router.lifespan_context=lifecycle
