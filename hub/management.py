"""Owner-authorized WorkBuddy control plane; ordinary jobs are never admin jobs."""
import json
import os
import secrets
import hashlib
import hmac
import shutil
import re
import time
from . import VERSION
from . import admin_protocol as P
from .options import options,clean_catalog
def now():return int(time.time())
def uid():return secrets.token_hex(16)
def enc(v):return P.canonical(v).decode("ascii")
def dec(v):return json.loads(v)
def digest(v):return hashlib.sha256(P.canonical(v)).hexdigest()
def key_hash(value):return hashlib.sha256(value.encode()).hexdigest()
def meta(c):return dict(c.execute("SELECT * FROM mgmt_meta WHERE id=1").fetchone())
def admission(c):return dict(c.execute("SELECT * FROM mgmt_admission WHERE id=1").fetchone())
def admit(c,kind="new"):
    # Central store write gate. Only already leased receipts and controlled
    # tightening/revocation enter while freezing; sealed/recovery are offline.
    mode=admission(c)["mode"]
    if mode=="open" or mode=="freezing" and kind in ("delivery","heartbeat","admin_reconcile","admin_reconcile_check","recovery_observe","sweep","maintenance") or mode=="recovery" and kind=="recovery_observe":return
    raise ValueError("Inbound writes frozen: "+mode)
def init_schema(c):
    # Called inside Store's initialization transaction; avoid executescript's
    # implicit COMMIT in migrations. Legacy tables are unchanged.
    ddl=(
    """CREATE TABLE IF NOT EXISTS mgmt_meta(id INTEGER PRIMARY KEY CHECK(id=1),schema_version INTEGER NOT NULL,
      revision INTEGER NOT NULL,catalog_generation INTEGER NOT NULL,owner_id TEXT NOT NULL,restore_epoch TEXT NOT NULL,
      enabled INTEGER NOT NULL DEFAULT 0 CHECK(enabled IN(0,1)),worker_image_id TEXT NOT NULL DEFAULT '',hub_image_id TEXT NOT NULL DEFAULT '')""",
    """CREATE TABLE IF NOT EXISTS mgmt_admission(id INTEGER PRIMARY KEY CHECK(id=1),
      mode TEXT NOT NULL CHECK(mode IN('open','freezing','sealed','recovery')),epoch TEXT NOT NULL,
      health_fence TEXT NOT NULL DEFAULT '',worker_quiescent TEXT NOT NULL DEFAULT '{}')""",
    """CREATE TABLE IF NOT EXISTS mgmt_worker(id INTEGER PRIMARY KEY CHECK(id=1),instance_id TEXT NOT NULL,boot_id TEXT NOT NULL,
      seen INTEGER NOT NULL,release TEXT NOT NULL,cli_version TEXT NOT NULL,image_id TEXT NOT NULL,protocol INTEGER NOT NULL,
      compatible INTEGER NOT NULL,inventory TEXT NOT NULL,gate_epoch TEXT NOT NULL,quiescent INTEGER NOT NULL,uncertain INTEGER NOT NULL)""",
    "CREATE TABLE IF NOT EXISTS mgmt_worker_boots(boot_id TEXT PRIMARY KEY,instance_id TEXT NOT NULL,seen INTEGER NOT NULL)",
    """CREATE TABLE IF NOT EXISTS mgmt_proposals(proposal_id TEXT PRIMARY KEY,actor_key TEXT NOT NULL,actor_kind TEXT NOT NULL,
       family_id TEXT,grant_epoch INTEGER,request_id TEXT NOT NULL,fingerprint TEXT NOT NULL,operation TEXT NOT NULL,payload TEXT NOT NULL,
       expected_revision INTEGER,created INTEGER NOT NULL,expires INTEGER NOT NULL,state TEXT NOT NULL,owner_op_id TEXT,
       UNIQUE(actor_key,request_id))""",
    """CREATE TABLE IF NOT EXISTS mgmt_ops(op_id TEXT PRIMARY KEY,actor_kind TEXT NOT NULL,actor_key TEXT NOT NULL,
       family_id TEXT,grant_epoch INTEGER,proposal_id TEXT UNIQUE,request_id TEXT NOT NULL,fingerprint TEXT NOT NULL,
       operation TEXT NOT NULL,payload TEXT NOT NULL,expected_revision INTEGER NOT NULL,catalog_generation INTEGER NOT NULL,
       restore_epoch TEXT NOT NULL,state TEXT NOT NULL,created INTEGER NOT NULL,deadline INTEGER NOT NULL,
       instance_id TEXT,boot_id TEXT,claim_id TEXT,permit_id TEXT UNIQUE,permit_expires INTEGER,before_ref TEXT,after_ref TEXT,
       result TEXT NOT NULL DEFAULT '{}',finished INTEGER,UNIQUE(actor_key,request_id))""",
    """CREATE TABLE IF NOT EXISTS mgmt_approvals(approval_id TEXT PRIMARY KEY,proposal_id TEXT NOT NULL UNIQUE,
       effect_digest TEXT NOT NULL,owner_key TEXT NOT NULL,expires INTEGER NOT NULL,consumed INTEGER NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS mgmt_receipts(op_id TEXT PRIMARY KEY,actor_key TEXT NOT NULL,request_id TEXT NOT NULL,
       fingerprint TEXT NOT NULL,receipt_digest TEXT NOT NULL,permit_id TEXT NOT NULL,commitment TEXT NOT NULL,
       outcome TEXT NOT NULL,created INTEGER NOT NULL,FOREIGN KEY(op_id) REFERENCES mgmt_ops(op_id))""",
    """CREATE TABLE IF NOT EXISTS mgmt_audit(seq INTEGER PRIMARY KEY AUTOINCREMENT,created INTEGER NOT NULL,
       actor_ref TEXT NOT NULL,effect TEXT NOT NULL,target TEXT NOT NULL,state TEXT NOT NULL,detail TEXT NOT NULL)""",
    "CREATE TABLE IF NOT EXISTS mgmt_owner_nonce(nonce_hash TEXT PRIMARY KEY,expires INTEGER NOT NULL)",
    "CREATE INDEX IF NOT EXISTS mgmt_ops_state ON mgmt_ops(state,created)",
    "CREATE INDEX IF NOT EXISTS mgmt_prop_state ON mgmt_proposals(state,expires)")
    for sql in ddl:c.execute(sql)
    c.execute("INSERT OR IGNORE INTO mgmt_meta(id,schema_version,revision,catalog_generation,owner_id,restore_epoch) VALUES(1,1,0,0,?,?)",(uid(),uid()))
    lock=c.execute("SELECT value FROM settings WHERE key='backup_lock'").fetchone()
    initial="recovery" if lock and json.loads(lock[0]) else "open"
    c.execute("INSERT OR IGNORE INTO mgmt_admission(id,mode,epoch) VALUES(1,?,?)",(initial,uid()))
    from .admin_auth import init_auth_schema
    init_auth_schema(c)
def invalidate_quiescence(c):
    # Management receipts can change durable terminal journal evidence even
    # with identical Skill generation. Require a new actual Worker report.
    c.execute("UPDATE mgmt_worker SET quiescent=0 WHERE id=1")
    c.execute("UPDATE mgmt_admission SET worker_quiescent='{}' WHERE id=1")
def bump(c,catalog=False):
    c.execute("UPDATE mgmt_meta SET revision=revision+1,catalog_generation=catalog_generation+? WHERE id=1",(int(catalog),))
    c.execute("UPDATE mgmt_admission SET worker_quiescent='{}' WHERE id=1")
def audit(c,actor,effect,target="",state="recorded",detail=None):
    d=enc(detail or {})
    if len(d)>2048:d=enc({"truncated":True,"sha256":digest(detail)})
    seq=c.execute("INSERT INTO mgmt_audit(created,actor_ref,effect,target,state,detail) VALUES(?,?,?,?,?,?)",
              (now(),str(actor)[:160],effect[:80],target[:128],state[:80],d)).lastrowid
    # Compact audit text separately from the durable operation/receipt records.
    c.execute("DELETE FROM mgmt_audit WHERE created<? AND target NOT IN (SELECT op_id FROM mgmt_ops WHERE finished IS NULL)",(now()-90*86400,))
    c.execute("DELETE FROM mgmt_audit WHERE seq IN (SELECT seq FROM mgmt_audit ORDER BY seq DESC LIMIT -1 OFFSET ?) AND target NOT IN (SELECT op_id FROM mgmt_ops WHERE finished IS NULL)",(P.MAX_AUDIT,))
    # Independent audit text budget. Keep every unresolved target's records;
    # terminal/proposal/outcome tombstones are not in this retention table.
    c.execute("""DELETE FROM mgmt_audit WHERE seq IN (
      SELECT seq FROM (SELECT seq,SUM(length(CAST(detail AS BLOB))+length(CAST(actor_ref AS BLOB))+length(CAST(effect AS BLOB))+length(CAST(target AS BLOB))+length(CAST(state AS BLOB))+64)
      OVER (ORDER BY seq DESC) AS retained FROM mgmt_audit) WHERE retained>2097152)
      AND target NOT IN (SELECT op_id FROM mgmt_ops WHERE finished IS NULL)""")
    return seq
def health_stop(c,source="task_failure"):
    f=admission(c)
    # Rotate the epoch on every newly observed fault. Reports in flight
    # for an earlier fence cannot become evidence for this one.
    epoch=uid() if f["mode"]=="open" else f["epoch"]
    c.execute("UPDATE mgmt_admission SET health_fence=?,epoch=?,worker_quiescent='{}' WHERE id=1",
              (enc({"source":source,"time":now(),"epoch":epoch}),epoch))
    c.execute("UPDATE mgmt_worker SET quiescent=0 WHERE id=1")
    bump(c);audit(c,"system","health.pause",source,"active")
def active(c):
    return c.execute("SELECT 1 FROM mgmt_ops WHERE state IN ('queued','draining','claimed_no_permit','permit_issued','needs_recovery') LIMIT 1").fetchone() is not None
def ordinary_blocked(c):
    a=admission(c)
    return a["mode"]!="open" or bool(a["health_fence"]) or active(c)
def invalidate_restored_state(c):
    if active(c):raise ValueError("Unresolved management operations prevent restore")
    from .admin_auth import invalidate_restored_auth
    invalidate_restored_auth(c)
    c.execute("DELETE FROM mgmt_proposals WHERE owner_op_id IS NULL")
    c.execute("DELETE FROM mgmt_owner_nonce")
    # Historical actual operations, approvals, audit and receipts remain
    # forensic tombstones. Restore epoch prevents replay.
    c.execute("DELETE FROM mgmt_worker")
    c.execute("DELETE FROM mgmt_worker_boots")
    c.execute("UPDATE mgmt_meta SET restore_epoch=?,enabled=0,revision=revision+1 WHERE id=1",(uid(),))
    c.execute("UPDATE mgmt_admission SET mode='recovery',epoch=?,worker_quiescent='{}' WHERE id=1",(uid(),))
    audit(c,"local","restore.invalidate","","recovery")
def sweep(c):
    t=now()
    c.execute("DELETE FROM mgmt_owner_nonce WHERE expires<?",(t,))
    c.execute("UPDATE mgmt_proposals SET state='expired' WHERE state='awaiting_approval' AND expires<?",(t,))
    for r in c.execute("SELECT * FROM mgmt_ops WHERE state IN ('queued','draining','claimed_no_permit','permit_issued') AND deadline<?",(t,)).fetchall():
        if r["state"] in ("queued","draining"):
            state="expired_unapplied"
            c.execute("UPDATE mgmt_ops SET state=?,finished=?,result=? WHERE op_id=?",(state,t,enc({"code":"drain_timeout_no_permit"}),r["op_id"]))
        elif r["state"]=="claimed_no_permit":
            state="expired_unapplied"  # Hub proves no H permit was issued
            c.execute("UPDATE mgmt_ops SET state=?,finished=?,result=? WHERE op_id=?",(state,t,enc({"code":"claim_expired_no_permit"}),r["op_id"]))
        else:
            state="needs_recovery"
            c.execute("UPDATE mgmt_ops SET state=?,result=? WHERE op_id=?",(state,enc({"code":"permit_outcome_unknown"}),r["op_id"]))
        audit(c,"system",r["operation"],r["op_id"],state)
        invalidate_quiescence(c)
def cfg_snapshot(store,c):
    s=store.settings(c)
    return {k:s[k] for k in P.CONFIG_FIELDS if k in s}
def config_values(store,c,values):
    """One real policy across legacy settings page, MCP, and approved proposals."""
    P.validate_config(values)
    s=store.settings(c);new={**s,**values}
    if values.get("paused") is False and (ordinary_blocked(c) or s.get("backup_lock")):raise ValueError("Independent queue or health fence remains active")
    policy=bool(values.keys() & {"model","enabled_models","model_policy"})
    effort="effort" in values and s["effort"]!=new["effort"]
    window="context_window" in values and s["context_window"]!=new["context_window"]
    if policy and new["model_policy"]:
        if not new["enabled_models"] or not set(new["enabled_models"])<={x["id"] for x in new["catalog"]}:
            raise ValueError("Enable at least one discovered model")
    if policy or (window and new["context_window"]!="default") or (effort and new["effort"]):options(new)
    return s,new
def apply_config(store,c,values,actor="local",effect="settings.update"):
    s,new=config_values(store,c,values)
    # Always audit the precise change. No override of independent fences.
    delta={k:{"before":s.get(k),"after":v} for k,v in values.items() if s.get(k)!=v}
    if delta:
        for k in delta:c.execute("UPDATE settings SET value=? WHERE key=?",(enc(new[k]),k))
        bump(c);audit(c,actor,effect,"settings","committed",delta)
    return delta

def _safe_inventory(v):
    P.obj(v)
    ref=P.snapshot_ref({k:v.get(k) for k in ("generation","digest")})
    skills=v.get("skills",[])
    if not isinstance(skills,list) or len(skills)>2:raise ValueError("Invalid inventory")
    out=[]
    for s in skills:
        P.obj(s)
        if s.get("skill_id") not in P.SKILLS:raise ValueError("Unknown inventory Skill")
        pkg=s.get("package_digest")
        if pkg is not None:P.pattern(pkg,P.SHA,"package digest")
        if pkg!=P.PACKAGE_DIGESTS[s["skill_id"]]:raise ValueError("Unapproved inventory digest")
        for k in ("installed","enabled"):P.boolean(s.get(k),k)
        out.append({k:s.get(k) for k in ("skill_id","package_digest","installed","enabled")})
    if len({x["skill_id"] for x in out})!=len(out):raise ValueError("Duplicate inventory Skill")
    result={**ref,"skills":out}
    if "control_reserve" in v:result["control_reserve"]=_reserve_status(v["control_reserve"])
    if "journal_digest" in v or "journal_count" in v:
        result["journal_digest"]=P.pattern(v.get("journal_digest"),P.SHA,"terminal journal digest")
        result["journal_count"]=P.integer(v.get("journal_count"),0,P.MAX_RECEIPTS,"terminal journal count")
    return result
def _reserve_status(v):
    P.exact_fields(v,("state","allocated_bytes","required_bytes","allocated_inodes","required_inodes"))
    if v["state"] not in ("held","released","release_pending","allocation_unavailable","missing_unknown","invalid"):raise ValueError("Invalid Worker reserve state")
    P.integer(v["allocated_bytes"],0,32*1024*1024,"physical reserve")
    if v["required_bytes"]!=8*1024*1024 or (v["state"]=="held" and v["allocated_bytes"]<v["required_bytes"]):raise ValueError("Inconsistent Worker reserve")
    P.integer(v["allocated_inodes"],0,32,"reserved inodes")
    if v["required_inodes"]!=32 or v["state"]=="held" and v["allocated_inodes"]!=32 or v["state"] in ("released","allocation_unavailable") and (v["allocated_inodes"] or v["allocated_bytes"]):raise ValueError("Inconsistent Worker inode reserve")
    return dict(v)

def _validated_result(operation,v,expected):
    if operation.startswith("skills.") and operation!="skills.verify":
        P.exact_fields(v,("generation","digest","skills","bytes_integrity"))
        if v["bytes_integrity"]!="verified" or P.snapshot_ref({k:v[k] for k in ("generation","digest")})!=expected:raise ValueError("Invalid installed generation evidence")
        # Full inventory must enumerate exactly our two reviewed packages.
        if len(_safe_inventory(v)["skills"])!=2:raise ValueError("Incomplete inventory")
    elif operation=="skills.verify":
        P.exact_fields(v,("generation","digest","skills","discovery_scope","invocation_evidence"))
        if v["discovery_scope"]!="fresh_acp_session_without_prompt" or v["invocation_evidence"]!="not_tested":raise ValueError("Invalid discovery scope")
        if P.snapshot_ref({k:v[k] for k in ("generation","digest")})!=expected:raise ValueError("Verify generation mismatch")
        if not isinstance(v["skills"],list) or not 1<=len(v["skills"])<=2:raise ValueError("Invalid verification")
        seen=set()
        for item in v["skills"]:
            P.exact_fields(item,("skill_id","package_digest","installed","enabled","bytes_integrity","discovered","qualified_observed","bare_observed","name_collision_observed","disabled_name_conflict","resolved_source","invocation_observed"))
            if item["skill_id"] not in P.SKILLS or item["skill_id"] in seen:raise ValueError("Invalid Skill verification")
            seen.add(item["skill_id"]);P.pattern(item["package_digest"],P.SHA,"package digest")
            if item["package_digest"]!=P.PACKAGE_DIGESTS[item["skill_id"]]:raise ValueError("Unapproved verification package")
            if item["bytes_integrity"]!="verified" or item["discovered"] not in ("yes","no","unknown") or item["resolved_source"]!="unknown" or item["invocation_observed"]!="unknown":raise ValueError("Unverified Skill evidence claim")
            for k in ("installed","enabled","qualified_observed","bare_observed","name_collision_observed","disabled_name_conflict"):P.boolean(item[k],k)
            if item["discovered"]=="yes" and (not item["enabled"] or not (item["qualified_observed"] or item["bare_observed"])):raise ValueError("Inconsistent Skill discovery")
    elif operation=="storage.inspect":
        fields=("used_bytes","budget_bytes","journal_count","generations","reclaimable_bytes","reclaimable_count","unknown_staging")
        P.exact_fields(v,(*fields,"cache_plan_id"),("control_reserve",))
        if "control_reserve" in v:_reserve_status(v["control_reserve"])
        for k in fields:P.integer(v[k],0,2**40,k)
        P.pattern(v["cache_plan_id"],P.SHA,"cache plan")
    elif operation=="cache.cleanup":
        P.exact_fields(v,("removed_count","removed_bytes"))
        for k in v:P.integer(v[k],0,2**40,k)
    else:raise ValueError("Unexpected management result")
    return P.bound(v,P.RESULT_LIMIT//2,"Sanitized result")

def _op(r):
    state={"committed_confirmed":"succeeded","failed_no_effect":"failed","rolled_back_confirmed":"failed",
           "expired_unapplied":"failed","cancelled_unapplied":"cancelled","claimed_no_permit":"running",
           "permit_issued":"running"}.get(r["state"],r["state"])
    return {"operation_id":r["op_id"],"operation":r["operation"],"state":state,"phase":r["state"],
            "created":r["created"],"finished":r["finished"],"result":dec(r["result"])}
def _proposal(r,private=False):
    d={"proposal_id":r["proposal_id"],"state":r["state"],"approval_required":r["state"]=="awaiting_approval"}
    if r["owner_op_id"]:d["operation_id"]=r["owner_op_id"]
    if private:d.update(operation=r["operation"],payload=dec(r["payload"]),actor_kind=r["actor_kind"],created=r["created"],expires=r["expires"])
    return d
def _actor_owner(c,session_key,csrf=None):
    r=c.execute("SELECT value,expires FROM auth WHERE kind='admin' AND key=?",(session_key,)).fetchone()
    if not r or r["expires"]<=now():raise ValueError("Owner session expired")
    a=dec(r["value"])
    if csrf is not None and not hmac.compare_digest(str(a.get("csrf","")),str(csrf)):raise ValueError("Invalid owner CSRF")
    m=meta(c);return {"kind":"owner","key":m["restore_epoch"]+":"+m["owner_id"],"groups":P.GROUPS,
        "restore_epoch":m["restore_epoch"],"session_key":session_key,"csrf":a.get("csrf","")}
def owner_nonce(csrf,scope,expires=None):
    expires=expires or now()+120
    raw=str(expires)+"."+uid()
    sig=hmac.new(csrf.encode(),(scope+"|"+raw).encode(),hashlib.sha256).hexdigest()
    return raw+"."+sig

def _consume_nonce(c,actor,scope,nonce,before_write=None):
    if not isinstance(nonce,str) or len(nonce)>160:raise ValueError("Fresh owner confirmation required")
    parts=nonce.split(".")
    if len(parts)!=3 or not parts[0].isdecimal():raise ValueError("Invalid owner confirmation")
    expiry=int(parts[0]);P.pattern(parts[1],P.ID,"nonce");P.pattern(parts[2],P.SHA,"nonce signature")
    if not now()<=expiry<=now()+120:raise ValueError("Owner confirmation expired")
    expected=hmac.new(actor["csrf"].encode(),(scope+"|"+parts[0]+"."+parts[1]).encode(),hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected,parts[2]):raise ValueError("Owner confirmation changed")
    key=key_hash(actor["session_key"]+"|"+nonce)
    if c.execute("SELECT 1 FROM mgmt_owner_nonce WHERE nonce_hash=?",(key,)).fetchone():raise ValueError("Owner confirmation already used")
    if before_write:before_write()
    c.execute("DELETE FROM mgmt_owner_nonce WHERE expires<?",(now(),))
    if c.execute("SELECT COUNT(*) FROM mgmt_owner_nonce").fetchone()[0]>=256:raise ValueError("Owner confirmation budget")
    c.execute("INSERT INTO mgmt_owner_nonce VALUES(?,?)",(key,expiry))
def _grant_still_valid(c,r,group):
    if r["actor_kind"]=="owner":return r["restore_epoch"]==meta(c)["restore_epoch"]
    if r["actor_kind"]=="paired":
        from .admin_auth import paired_authority_valid
        return paired_authority_valid(c,r,group)
    # Only grant families that were authorized for this effect can receive an H.
    g=c.execute("SELECT * FROM mgmt_grants WHERE family_id=?",(r["family_id"],)).fetchone()
    if not g or g["revoked"] or g["expires"]<=now() or g["grant_epoch"]!=r["grant_epoch"] or g["restore_epoch"]!=r["restore_epoch"]:return False
    return "worker.manage" in dec(g["scope"]) and group in dec(g["groups"])
def _scope_for(operation):return (P.READS|P.WORKER_OPS|P.HUB_OPS)[operation]
def _risk(operation,payload,s):
    # Conservative: all model/config increases or uncertain model effects
    # are referred to precise owner approval. Safe decreases need no second click.
    if operation in ("cache.cleanup","queue.clear_health"):return True
    if operation=="models.configure":
        # Changing model IDs, routing, enforced policy, effort/window or
        # enlarging whitelist may alter cost or scope; conservative approval.
        if any(k!="enabled_models" and v!=s.get(k) for k,v in payload.items()):return True
        if "enabled_models" in payload and not set(payload["enabled_models"])<=set(s.get("enabled_models",[])):return True
    if operation in ("settings.update","queue.configure"):
        for k,v in payload.items():
            if k=="log_retention_days" and v<s[k]:return True
            if k in ("max_turns","timeout","concurrency","daily_limit","git_change_limit") and v>s[k]:return True
            if k in ("context_window","effort","context_mode") and v!=s[k]:return True
    return False
MANAGEMENT_TOTAL=16*1024*1024
MANAGEMENT_NEW=12*1024*1024
def management_usage(c):
    """Budget both logical persisted fields and SQLite b-tree/index pages.
    Keep tombstones; neither deleting receipts nor pretending logical bytes
    are physical disk use is an acceptable way to reopen this gate."""
    names=[r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table' AND substr(name,1,5)='mgmt_'")]
    if not names:raise ValueError("Management schema unavailable")
    logical=0
    for name in names:
        if not re.fullmatch(r"mgmt_[a-z_]+",name):raise ValueError("Invalid management schema")
        cols=[r[1] for r in c.execute(f'PRAGMA table_info("{name}")')]
        if not all(re.fullmatch(r"[a-z_]+",x) for x in cols):raise ValueError("Invalid management columns")
        expr="+".join(f'COALESCE(length(CAST("{x}" AS BLOB)),0)' for x in cols)
        logical+=c.execute(f'SELECT COALESCE(SUM({expr}),0) FROM "{name}"').fetchone()[0]
    names.extend(r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='index' AND substr(tbl_name,1,5)='mgmt_'"))
    # dbstat equality constraints visit only these b-trees, not potentially
    # large ordinary task/artifact storage. Include auto/custom indexes.
    physical=sum(c.execute("SELECT COALESCE(SUM(pgsize),0) FROM dbstat WHERE name=?",(name,)).fetchone()[0] for name in names)
    if not physical:raise ValueError("Management page accounting unavailable")
    return {"logical_bytes":logical,"page_bytes":physical,"new_limit":MANAGEMENT_NEW,"total_limit":MANAGEMENT_TOTAL}
def ensure_management_budget(c):
    try:v=management_usage(c)
    except Exception as exc:raise ValueError("Management budget cannot be established") from exc
    if max(v["logical_bytes"],v["page_bytes"])>=MANAGEMENT_NEW:
        raise ValueError("Management ledger budget reached; reserved control space remains")
    return v
def _limit(store,c,proposal=False):
    # Hard cap irreversible record count; never purge receipts to allow replay.
    if shutil.disk_usage(store.path.parent).free<32*1024*1024:raise ValueError("Management storage reserve reached")
    if c.execute("SELECT COUNT(*) FROM mgmt_ops").fetchone()[0]>=P.MAX_OPS:raise ValueError("Management operation ledger full")
    if c.execute("SELECT COUNT(*) FROM mgmt_ops WHERE finished IS NULL").fetchone()[0]>=P.MAX_PENDING:raise ValueError("Management queue full")
    if proposal and (c.execute("SELECT COUNT(*) FROM mgmt_proposals").fetchone()[0]>=P.MAX_PROPOSALS or
                     c.execute("SELECT COUNT(*) FROM mgmt_proposals WHERE state='awaiting_approval' AND expires>=?",(now(),)).fetchone()[0]>=32):
        raise ValueError("Proposal ledger or pending budget full")
    ensure_management_budget(c)
def _read_page(rows,body,key="items"):
    out=[]
    for r in rows:
        candidate={**body,key:out+[r]}
        if len(P.canonical(candidate))>P.PUBLIC_RESULT_LIMIT-1024:break
        out.append(r)
    return {**body,key:out}

class Management:
    def __init__(self,store):
        self.store=store
    def _read(self,c,actor,operation,payload):
        m=meta(c);a=admission(c)
        if operation=="operation.status":
            oid=payload["operation_id"]
            r=c.execute("SELECT * FROM mgmt_ops WHERE op_id=?",(oid,)).fetchone()
            if r and (actor["kind"]=="owner" or r["actor_key"]==actor["key"]):return _op(r)
            p=c.execute("SELECT * FROM mgmt_proposals WHERE proposal_id=?",(oid,)).fetchone()
            if p and (actor["kind"]=="owner" or p["actor_key"]==actor["key"]):return _proposal(p,actor["kind"]=="owner")
            raise ValueError("Unknown operation")
        if actor["kind"]!="owner" and (_scope_for(operation) not in actor["groups"] or not m["enabled"]):
            raise ValueError("Management grant required")
        if operation=="settings.get":return {"revision":m["revision"],"catalog_generation":m["catalog_generation"],"settings":cfg_snapshot(self.store,c)}
        w=c.execute("SELECT * FROM mgmt_worker WHERE id=1").fetchone()
        if operation=="skills.list":
            return {"revision":m["revision"],"inventory":dec(w["inventory"]) if w else None,
                "observed_at":w["seen"] if w else None,"stale":not w or w["seen"]<now()-60,
                "note":"Inventory does not prove model invocation"}
        if operation=="audit.list":
            rows=[{**dict(x),"detail":dec(x["detail"])} for x in c.execute("SELECT * FROM mgmt_audit WHERE seq>? ORDER BY seq LIMIT ?",(payload.get("cursor",0),payload.get("limit",20)))]
            r=_read_page(rows,{"revision":m["revision"]})
            r["next_cursor"]=r["items"][-1]["seq"] if r["items"] else None
            return r
        return {"revision":m["revision"],"catalog_generation":m["catalog_generation"],"enabled":bool(m["enabled"]),
            "hub_version":VERSION,"hub_image_id":m["hub_image_id"] or None,"worker":({k:w[k] for k in ("release","cli_version","image_id","seen","protocol","compatible","quiescent","uncertain")} if w else None),
            "admission":a["mode"],"health_fence":dec(a["health_fence"]) if a["health_fence"] else None,
            "operator_paused":self.store.settings(c)["paused"],"pending":c.execute("SELECT COUNT(*) FROM mgmt_ops WHERE finished IS NULL").fetchone()[0],
            "required_skill_profile":False,"actual_skill_invocation":"not_verified","hub_control_reserve":self.store.control.status()}
    def call(self,token,operation,payload,request_id=None,expected_revision=None):
        payload=P.validate_payload(operation,payload)
        from .admin_auth import resolve_actor
        if operation in P.READS:
            if request_id is not None or expected_revision is not None:raise ValueError("Unexpected read argument")
            with self.store.db() as c:
                c.execute("BEGIN")
                actor=resolve_actor(c,token) if token else None
                if actor and actor["kind"]=="jobs":actor={**actor,"key":"jobs:"+actor["key"]}
                if not actor:raise ValueError("New explicit authorization required")
                if actor["kind"]=="jobs":
                    if operation=="status":
                        # Pairing is a bounded write, never a disclosure of
                        # private status/revision/other families. Resolve again
                        # under the same write gate used to issue the challenge.
                        if not meta(c)["enabled"]:raise ValueError("Management grant required")
                    elif operation=="operation.status":
                        p=c.execute("SELECT * FROM mgmt_proposals WHERE proposal_id=? AND actor_key=?",(payload["operation_id"],actor["key"])).fetchone()
                        if not p:raise ValueError("Unknown proposal")
                        return {"proposal_id":p["proposal_id"],"state":p["state"],"approval_required":p["state"]=="awaiting_approval"}
                    else:raise ValueError("Management grant required")
                else:return P.bound(self._read(c,actor,operation,payload),P.PUBLIC_RESULT_LIMIT,"Management response")
            from .admin_auth import issue_pair_challenge
            with self.store.db(True) as c:
                actor=resolve_actor(c,token)
                if not actor:raise ValueError("New explicit authorization required")
                if actor["kind"]!="jobs":return P.bound(self._read(c,actor,operation,payload),P.PUBLIC_RESULT_LIMIT,"Management response")
                if not meta(c)["enabled"]:raise ValueError("Management grant required")
                code=issue_pair_challenge(c,token)
                return P.bound({"state":"pairing_required",**code,
                    "instruction":"在 HTTPS 管理面板输入配对码，核对当前连接并确认授权。现有任务权限保持不变。"},P.PUBLIC_RESULT_LIMIT,"Pairing response")
        P.pattern(request_id,P.REQUEST,"request ID")
        kind="stoploss_check" if operation=="queue.pause" else "new"
        with self.store.db(True,kind=kind) as c:
            actor=resolve_actor(c,token) if token else None
            if actor and actor["kind"]=="jobs":actor={**actor,"key":"jobs:"+actor["key"]}
            if not actor:raise ValueError("New explicit authorization required")
            m=meta(c)
            if not m["enabled"]:raise ValueError("Management is disabled")
            # New operation/proposal floods cannot monopolize control writes;
            # idempotent lookups, emergency pause, revocation and receipts are
            # not blocked by a rate cap.
            if actor["kind"]=="jobs" and expected_revision is not None:raise ValueError("Jobs-only proposal must not supply revision")
            old=self._lookup(c,actor,request_id,P.fingerprint(operation,payload))
            if old and actor["kind"]=="jobs":
                if operation not in ("operation.cancel","queue.clear_health"):
                    return {"proposal_id":old["proposal_id"],"state":old["state"],"approval_required":old["state"]=="awaiting_approval"}
            if not old and operation!="queue.pause":
                n=c.execute("SELECT COUNT(*) FROM mgmt_ops WHERE actor_key=? AND created>=?",(actor["key"],now()-60)).fetchone()[0]
                n+=c.execute("SELECT COUNT(*) FROM mgmt_proposals WHERE actor_key=? AND created>=?",(actor["key"],now()-60)).fetchone()[0]
                if n>=60:raise ValueError("Management actor rate limit")
            if actor["kind"]=="jobs":
                if expected_revision is not None:raise ValueError("Jobs-only proposal must not supply revision")
                if operation in ("operation.cancel","queue.clear_health"):raise ValueError("Owner or management grant required")
                return self._propose(c,actor,operation,payload,request_id,None)
            if _scope_for(operation) not in actor["groups"]:raise ValueError("Management permission denied")
            if operation!="queue.pause":P.integer(expected_revision,0,2**63-1,"expected revision")
            fp=P.fingerprint(operation,payload)
            old=self._lookup(c,actor,request_id,fp)
            if old:return old
            if operation!="queue.pause" and expected_revision!=m["revision"]:raise ValueError("Stale management revision")
            if _risk(operation,payload,self.store.settings(c)):
                return self._propose(c,actor,operation,payload,request_id,expected_revision)
            return self._create(c,actor,operation,payload,request_id,m["revision"])
    def _lookup(self,c,actor,rid,fp):
        op=c.execute("SELECT * FROM mgmt_ops WHERE actor_key=? AND request_id=?",(actor["key"],rid)).fetchone()
        p=c.execute("SELECT * FROM mgmt_proposals WHERE actor_key=? AND request_id=?",(actor["key"],rid)).fetchone()
        for old in (op,p):
            if old and old["fingerprint"]!=fp:raise ValueError("Management request ID reused with different content")
        return _op(op) if op else _proposal(p) if p else None
    def _propose(self,c,actor,operation,payload,rid,revision):
        fp=P.fingerprint(operation,payload)
        old=self._lookup(c,actor,rid,fp)
        if old:return old if actor["kind"]!="jobs" else {"proposal_id":old["proposal_id"],"state":old["state"],"approval_required":old["state"]=="awaiting_approval"}
        self.store.control.guard("new")
        _limit(self.store,c,True)
        if c.execute("SELECT COUNT(*) FROM mgmt_proposals WHERE actor_key=? AND state='awaiting_approval' AND expires>=?",(actor["key"],now())).fetchone()[0]>=8:raise ValueError("Actor pending proposal limit")
        pid=uid();t=now()
        c.execute("""INSERT INTO mgmt_proposals(proposal_id,actor_key,actor_kind,family_id,grant_epoch,request_id,fingerprint,operation,payload,expected_revision,created,expires,state)
          VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",(pid,actor["key"],actor["kind"],actor.get("family_id"),actor.get("grant_epoch"),rid,fp,operation,enc(payload),revision,t,t+300,"awaiting_approval"))
        audit(c,actor["key"],"proposal."+operation,pid,"awaiting_approval")
        return {"proposal_id":pid,"state":"awaiting_approval","approval_required":True}
    def _create(self,c,actor,operation,payload,rid,revision,proposal_id=None):
        if operation=="queue.pause":self.store.control.guard("stoploss")
        if operation!="queue.pause":_limit(self.store,c)
        elif c.execute("SELECT COUNT(*) FROM mgmt_ops").fetchone()[0]>=P.MAX_OPS+64:
            delta=apply_config(self.store,c,{"paused":True},actor["key"],"queue.pause")
            return {"state":"succeeded","phase":"stoploss","result":{"delta":delta,"code":"emergency_pause_ledger_reserve"}}
        m=meta(c);fp=P.fingerprint(operation,payload);oid=uid();t=now()
        # Worker manager must be separately proven compatible and enabled.
        if operation in P.WORKER_OPS:
            w=c.execute("SELECT * FROM mgmt_worker WHERE id=1").fetchone()
            if not m["enabled"] or not w or not w["compatible"] or w["seen"]<t-60 or w["uncertain"] or dec(w["inventory"]).get("control_reserve",{}).get("state")!="held":
                raise ValueError("Verified compatible management Worker required")
            if admission(c)["health_fence"]:raise ValueError("Health fence active")
            if operation.startswith("skills.") and "expected_generation" in payload:
                if dec(w["inventory"]).get("generation")!=payload["expected_generation"]:raise ValueError("Stale Skill generation")
            newstate="queued";result={}
        else:
            newstate="committed_confirmed";result={}
            if operation in ("models.configure","settings.update","queue.configure"):
                result={"delta":apply_config(self.store,c,payload,actor["key"],operation)}
            elif operation=="queue.pause":
                result={"delta":apply_config(self.store,c,{"paused":True},actor["key"],operation)}
            elif operation=="queue.resume":
                a=admission(c)
                if a["mode"]!="open" or a["health_fence"] or active(c) or self.store.settings(c).get("backup_lock"):
                    raise ValueError("Independent queue or health fence remains active")
                result={"delta":apply_config(self.store,c,{"paused":False},actor["key"],operation)}
            elif operation=="queue.clear_health":
                a=admission(c);w=c.execute("SELECT * FROM mgmt_worker WHERE id=1").fetchone()
                if actor["kind"]!="owner" or not w or not w["compatible"] or not w["quiescent"] or w["uncertain"] or w["seen"]<t-30 or active(c) or self.store.settings(c).get("backup_lock"):
                    raise ValueError("Owner and fresh quiescent recovery evidence required")
                from .maintenance import _assert_drained,_quiescent
                _assert_drained(c)
                _quiescent(c,a["worker_quiescent"],a["epoch"],t)
                if a["health_fence"]:
                    f=dec(a["health_fence"]);q=dec(a["worker_quiescent"])
                    if q["observed_at"]<f["time"]:raise ValueError("Recovery evidence predates health fence")
                    c.execute("UPDATE mgmt_admission SET health_fence='' WHERE id=1");bump(c)
                result={"health_fence_cleared":True}
            elif operation=="operation.cancel":
                target=c.execute("SELECT * FROM mgmt_ops WHERE op_id=?",(payload["operation_id"],)).fetchone()
                if not target or actor["kind"]!="owner" and target["actor_key"]!=actor["key"]:raise ValueError("Unknown operation")
                if target["state"] not in ("queued","draining","claimed_no_permit"):
                    raise ValueError("Cannot cancel after authorization permit or terminal state")
                c.execute("UPDATE mgmt_ops SET state='cancelled_unapplied',finished=?,result=? WHERE op_id=?",(t,enc({"code":"cancelled_before_permit"}),target["op_id"]))
                invalidate_quiescence(c)
                audit(c,actor["key"],target["operation"],target["op_id"],"cancelled_unapplied")
        c.execute("""INSERT INTO mgmt_ops(op_id,actor_kind,actor_key,family_id,grant_epoch,proposal_id,request_id,fingerprint,operation,payload,
          expected_revision,catalog_generation,restore_epoch,state,created,deadline,result,finished)
          VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",(oid,actor["kind"],actor["key"],actor.get("family_id"),actor.get("grant_epoch"),proposal_id,rid,fp,operation,enc(payload),revision,m["catalog_generation"],m["restore_epoch"],newstate,t,t+120,enc(result),t if newstate in P.TERMINAL else None))
        audit(c,actor["key"],operation,oid,newstate)
        return _op(c.execute("SELECT * FROM mgmt_ops WHERE op_id=?",(oid,)).fetchone())
    def owner_catalog_refresh(self,session_key,csrf):
        # Legacy account catalog is an owner-only diagnostic, including when
        # the new manager is unavailable. Same write/admission/revision/audit.
        with self.store.db(True) as c:
            a=_actor_owner(c,session_key,csrf)
            self.store._catalog_request(c,a["key"])
    def owner_request(self,session_key,csrf,operation,payload,request_id):
        payload=P.validate_payload(operation,payload);P.pattern(request_id,P.REQUEST,"request ID")
        with self.store.db(True,kind="stoploss_check" if operation=="queue.pause" else "new") as c:
            a=_actor_owner(c,session_key,csrf);m=meta(c)
            if operation=="queue.pause":
                old=self._lookup(c,a,request_id,P.fingerprint(operation,payload))
                return old or self._create(c,a,operation,payload,request_id,m["revision"])
            if operation in P.READS:raise ValueError("Read operation")
            old=self._lookup(c,a,request_id,P.fingerprint(operation,payload))
            if old:return old
            if not _risk(operation,payload,self.store.settings(c)):
                return self._create(c,a,operation,payload,request_id,m["revision"])
            return self._propose(c,a,operation,payload,request_id,m["revision"])
    def owner_legacy_request(self,session_key,csrf,values,request_id):
        # Legacy settings/models forms can change several categories at once.
        # Store exact validated payload in one owner-only proposal; no MCP free dict.
        P.validate_config(values);P.bound(values,P.ARG_LIMIT,"Settings")
        P.pattern(request_id,P.REQUEST,"request ID")
        with self.store.db(True) as c:
            a=_actor_owner(c,session_key,csrf);st,_=config_values(self.store,c,values);m=meta(c)
            fp=P.fingerprint("owner.config",values);old=self._lookup(c,a,request_id,fp)
            if old:return old
            risk=_risk("settings.update",{k:v for k,v in values.items() if k in P.SETTINGS_FIELDS or k in ("concurrency","git_change_limit")},st) or _risk("models.configure",{k:v for k,v in values.items() if k in P.MODEL_FIELDS},st)
            if risk:return self._propose(c,a,"owner.config",values,request_id,m["revision"])
            _limit(self.store,c);oid=uid();t=now()
            delta=apply_config(self.store,c,values,a["key"],"owner.config")
            c.execute("""INSERT INTO mgmt_ops(op_id,actor_kind,actor_key,request_id,fingerprint,operation,payload,expected_revision,catalog_generation,restore_epoch,state,created,deadline,result,finished)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",(oid,"owner",a["key"],request_id,fp,"owner.config",enc(values),m["revision"],m["catalog_generation"],m["restore_epoch"],"committed_confirmed",t,t,enc({"delta":delta}),t))
            return _op(c.execute("SELECT * FROM mgmt_ops WHERE op_id=?",(oid,)).fetchone())
    def _preview(self,c,a,p,expires):
        if p["state"]!="awaiting_approval" or p["expires"]<now():raise ValueError("Proposal expired or already decided")
        m=meta(c);operation=p["operation"];payload=dec(p["payload"])
        if p["expected_revision"] is not None and p["expected_revision"]!=m["revision"]:
            raise ValueError("Proposal revision changed; submit a fresh proposal")
        # A jobs-only proposal has no prior private revision. Owner now sees
        # and binds exact current state, catalog generation and complete effect.
        before=cfg_snapshot(self.store,c) if operation in ("models.configure","settings.update","queue.configure","queue.pause","queue.resume","owner.config") else {}
        after={**before,**payload} if before else payload
        if operation in ("queue.pause","queue.resume"):after={**before,"paused":operation=="queue.pause"}
        if operation.startswith("skills.") or operation=="cache.cleanup":
            w=c.execute("SELECT inventory FROM mgmt_worker WHERE id=1").fetchone()
            before=dec(w["inventory"]) if w else {}
        effect={"proposal_id":p["proposal_id"],"operation":operation,"payload":payload,
                "before":before,"after":after,"actor_key":p["actor_key"],"grant_epoch":p["grant_epoch"],
                "revision":m["revision"],"catalog_generation":m["catalog_generation"],"restore_epoch":m["restore_epoch"],
                "owner_key":a["key"],"session_key":a["session_key"],"expires":expires}
        effect_digest=digest(effect)
        sig=hmac.new(a["csrf"].encode(),effect_digest.encode(),hashlib.sha256).hexdigest()
        return {"operation":operation,"before":before,"after":after,"revision":m["revision"],"catalog_generation":m["catalog_generation"],
                "expires":expires,"effect_digest":effect_digest,"signature":sig,"fee_warning":"Model/alias price can change; daily_limit counts tasks, not money"}
    def owner_preview(self,session_key,pid):
        P.pattern(pid,P.ID,"proposal ID")
        with self.store.db() as c:
            c.execute("BEGIN")
            a=_actor_owner(c,session_key)
            p=c.execute("SELECT * FROM mgmt_proposals WHERE proposal_id=?",(pid,)).fetchone()
            if not p:raise ValueError("Unknown proposal")
            return self._preview(c,a,p,min(p["expires"],now()+120))
    def owner_approve(self,session_key,csrf,pid,expires,effect_digest,signature):
        P.pattern(pid,P.ID,"proposal ID");P.pattern(effect_digest,P.SHA,"effect");P.pattern(signature,P.SHA,"approval")
        with self.store.db(True) as c:
            a=_actor_owner(c,session_key,csrf);m=meta(c)
            p=c.execute("SELECT * FROM mgmt_proposals WHERE proposal_id=?",(pid,)).fetchone()
            if not p:raise ValueError("Unknown proposal")
            if p["owner_op_id"]:
                return _op(c.execute("SELECT * FROM mgmt_ops WHERE op_id=?",(p["owner_op_id"],)).fetchone())
            if type(expires) is not int or not now()<=expires<=now()+120 or expires>p["expires"]:raise ValueError("Approval expired")
            pre=self._preview(c,a,p,expires)
            if not hmac.compare_digest(pre["effect_digest"],effect_digest) or not hmac.compare_digest(pre["signature"],signature):raise ValueError("Approval effect changed")
            # If management grant created the proposal, revocation before owner
            # approval cancels it; an owner may create an independent new request.
            if p["actor_kind"] in ("grant","paired"):
                t={"actor_kind":p["actor_kind"],"actor_key":p["actor_key"],"family_id":p["family_id"],"grant_epoch":p["grant_epoch"],"restore_epoch":m["restore_epoch"]}
                if not _grant_still_valid(c,t,_scope_for(p["operation"])):raise ValueError("Grant revoked before approval")
            if p["operation"]=="owner.config":
                values=dec(p["payload"]);_limit(self.store,c)
                # Owner legacy Web uses a single exact policy transaction.
                oid=uid();t=now()
                delta=apply_config(self.store,c,values,a["key"],"owner.config")
                c.execute("""INSERT INTO mgmt_ops(op_id,actor_kind,actor_key,request_id,fingerprint,proposal_id,operation,payload,expected_revision,catalog_generation,restore_epoch,state,created,deadline,result,finished)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",(oid,"owner",a["key"],"proposal:"+pid,p["fingerprint"],pid,"owner.config",p["payload"],m["revision"],m["catalog_generation"],m["restore_epoch"],"committed_confirmed",t,t,enc({"delta":delta}),t))
                r=_op(c.execute("SELECT * FROM mgmt_ops WHERE op_id=?",(oid,)).fetchone())
            else:
                actor=a;rid="proposal:"+pid
                if p["actor_kind"] in ("grant","paired"):
                    actor={"kind":p["actor_kind"],"key":p["actor_key"],"family_id":p["family_id"],"grant_epoch":p["grant_epoch"],"restore_epoch":m["restore_epoch"]}
                    rid=p["request_id"]
                r=self._create(c,actor,p["operation"],dec(p["payload"]),rid,m["revision"],pid)
            c.execute("INSERT INTO mgmt_approvals VALUES(?,?,?,?,?,?)",(uid(),pid,effect_digest,a["key"],expires,now()))
            c.execute("UPDATE mgmt_proposals SET state='approved',owner_op_id=? WHERE proposal_id=?",(r["operation_id"],pid))
            return r
    def owner_deny(self,session_key,csrf,pid):
        P.pattern(pid,P.ID,"proposal ID")
        with self.store.db(True,kind="stoploss_check") as c:
            a=_actor_owner(c,session_key,csrf);self.store.control.guard("heartbeat")
            c.execute("UPDATE mgmt_proposals SET state='denied' WHERE proposal_id=? AND state='awaiting_approval'",(pid,))
            audit(c,a["key"],"proposal.deny",pid)
    def owner_view(self,session_key,*,summary=False):
        with self.store.web_db() as c:
            a=_actor_owner(c,session_key)
            status=self._read(c,a,"status",{})
            if summary:
                # The owner can fetch exact result/proposal detail separately.
                # Only cache cleanup's reviewed plan handle and count belong
                # to the overview. Other operation evidence stays off-page.
                props=[dict(x) for x in c.execute("""SELECT proposal_id,operation,expires,created,state
                    FROM mgmt_proposals WHERE state='awaiting_approval' AND expires>=? ORDER BY created DESC LIMIT 40""",(now(),))]
                ops=[_op(x) for x in c.execute("""SELECT op_id,operation,state,created,finished,
                    CASE WHEN operation='storage.inspect' THEN result ELSE '{}' END AS result
                    FROM mgmt_ops ORDER BY created DESC,rowid DESC LIMIT 30""")]
                for x in ops:
                    x["result"]={k:v for k,v in x["result"].items() if k in ("cache_plan_id","reclaimable_count","reclaimable_bytes")}
            else:
                props=[_proposal(x,True) for x in c.execute("SELECT * FROM mgmt_proposals WHERE state='awaiting_approval' AND expires>=? ORDER BY created DESC LIMIT 40",(now(),))]
                ops=[_op(x) for x in c.execute("SELECT * FROM mgmt_ops ORDER BY created DESC,rowid DESC LIMIT 30")]
            from .admin_auth import list_pairs,read_auth
            grants=[{**{k:x[k] for k in ("family_id","client_id","created","expires","revoked","groups")},"authorization":"oauth"} for x in c.execute("SELECT * FROM mgmt_grants WHERE revoked=0 AND groups!='[]' AND expires>strftime('%s','now') ORDER BY created DESC")]
            grants.extend({**x,"authorization":"paired"} for x in list_pairs(c))
            for g in grants:
                client=read_auth(c,"client",g["client_id"])
                g["client_name"]=(client or {}).get("client_name") or "MCP client"
            return {"status":status,"proposals":props,"operations":ops,"grants":grants,"inventory":self._read(c,a,"skills.list",{})}
    def owner_operation(self,session_key,operation_id):
        P.pattern(operation_id,P.ID,"operation ID")
        with self.store.web_db() as c:
            _actor_owner(c,session_key)
            row=c.execute("SELECT op_id,operation,state,created,finished,result FROM mgmt_ops WHERE op_id=?",(operation_id,)).fetchone()
            if not row:raise ValueError("Unknown operation")
            return _op(row)
    def owner_pair_preview(self,session_key,csrf,challenge):
        from .admin_auth import pair_challenge_details
        with self.store.db() as c:
            c.execute("BEGIN")
            a=_actor_owner(c,session_key,csrf)
            details=pair_challenge_details(c,challenge)
            if not details or admission(c)["mode"]!="open":raise ValueError("配对码无效或已过期")
            return {"details":details,"nonce":owner_nonce(a["csrf"],"pair:"+digest(details))}
    def owner_pair_approve(self,session_key,csrf,challenge,nonce,groups,ttl):
        from .admin_auth import approve_pair,pair_challenge_details
        with self.store.db(True) as c:
            a=_actor_owner(c,session_key,csrf)
            details=pair_challenge_details(c,challenge)
            if not details:raise ValueError("配对连接已变更或过期，请重新获取配对码")
            _consume_nonce(c,a,"pair:"+digest(details),nonce)
            return approve_pair(c,challenge,groups,ttl)
    def owner_enable(self,session_key,csrf,enabled,nonce):
        P.boolean(enabled,"enabled")
        with self.store.db(True,kind="new" if enabled else "stoploss_check") as c:
            a=_actor_owner(c,session_key,csrf);m=meta(c)
            _consume_nonce(c,a,"enable:"+str(int(enabled)),nonce,
                None if enabled else lambda:self.store.control.guard("stoploss"))
            if enabled:
                w=c.execute("SELECT * FROM mgmt_worker WHERE id=1").fetchone()
                if not w or not w["compatible"] or w["seen"]<now()-30 or w["uncertain"] or dec(w["inventory"]).get("control_reserve",{}).get("state")!="held" or active(c) or not P.IMAGE.fullmatch(m["hub_image_id"]) or not P.IMAGE.fullmatch(m["worker_image_id"]):
                    raise ValueError("Verified fixed-version images and Worker handshake required")
            if not enabled:
                from .admin_auth import downgrade_management
                downgrade_management(c)
            c.execute("UPDATE mgmt_meta SET enabled=? WHERE id=1",(int(enabled),));bump(c)
            audit(c,a["key"],"management.enable" if enabled else "management.disable","","committed")
    def owner_revoke(self,session_key,csrf,family_id,nonce):
        P.pattern(family_id,P.ID,"family ID")
        from .admin_auth import downgrade_management
        with self.store.db(True,kind="stoploss_check") as c:
            a=_actor_owner(c,session_key,csrf);_consume_nonce(c,a,"revoke:"+family_id,nonce,lambda:self.store.control.guard("stoploss"));downgrade_management(c,family_id);audit(c,a["key"],"grant.revoke",family_id,"committed")
    def set_expected_images(self,hub_image,worker_image):
        # Only trusted deployment environment passes local docker inspect IDs.
        # Missing/unverified override disables administrative capability.
        hub_image=hub_image if P.IMAGE.fullmatch(hub_image or "") else ""
        worker_image=worker_image if P.IMAGE.fullmatch(worker_image or "") else ""
        with self.store.db(True,kind="recovery_observe") as c:
            m=meta(c)
            if (m["hub_image_id"],m["worker_image_id"])!=(hub_image,worker_image):
                from .admin_auth import downgrade_management
                downgrade_management(c)
                c.execute("UPDATE mgmt_meta SET hub_image_id=?,worker_image_id=?,enabled=0 WHERE id=1",(hub_image,worker_image))
                bump(c);audit(c,"local","deployment.images","","disabled")
    def worker_observe(self,b):
        P.exact_fields(b,("instance_id","boot_id","protocol","release","cli_version","image_id","epoch","quiescent","ordinary_outbox_empty","management_unresolved","inventory"))
        for k in ("instance_id","boot_id"):P.pattern(b[k],P.ID,k)
        if b["epoch"]:P.pattern(b["epoch"],P.ID,"gate epoch")
        P.integer(b["protocol"],1,100,"protocol")
        for k in ("release","cli_version","image_id"):
            if not isinstance(b[k],str) or len(b[k])>100:raise ValueError("Invalid Worker identity")
        for k in ("quiescent","ordinary_outbox_empty","management_unresolved"):P.boolean(b[k],k)
        inv=_safe_inventory(b["inventory"])
        if len(inv["skills"])!=2 or "journal_digest" not in inv or "control_reserve" not in inv:
            raise ValueError("Incomplete protected Worker inventory or terminal receipt evidence")
        with self.store.db(True,kind="recovery_observe") as c:
            m=meta(c);a=admission(c);t=now()
            w=c.execute("SELECT * FROM mgmt_worker WHERE id=1").fetchone()
            if w and w["instance_id"]!=b["instance_id"]:raise ValueError("Unregistered management Worker instance")
            if w and w["boot_id"]!=b["boot_id"]:
                if c.execute("SELECT 1 FROM mgmt_worker_boots WHERE boot_id=?",(b["boot_id"],)).fetchone():raise ValueError("Old Worker boot")
                c.execute("UPDATE mgmt_ops SET state='needs_recovery' WHERE instance_id=? AND state='permit_issued'",(b["instance_id"],))
                c.execute("UPDATE mgmt_ops SET state='expired_unapplied',finished=? WHERE instance_id=? AND state='claimed_no_permit'",(t,b["instance_id"]))
                audit(c,"worker","worker.new_boot",b["instance_id"],"reconcile")
            if not w or w["boot_id"]!=b["boot_id"]:
                if c.execute("SELECT COUNT(*) FROM mgmt_worker_boots").fetchone()[0]>=4096:raise ValueError("Worker boot ledger full")
                c.execute("INSERT INTO mgmt_worker_boots VALUES(?,?,?)",(b["boot_id"],b["instance_id"],t))
            compatible=(b["protocol"]==P.PROTOCOL and b["release"]==VERSION and b["cli_version"]==P.CLI_PIN and
                bool(P.IMAGE.fullmatch(m["worker_image_id"])) and b["image_id"]==m["worker_image_id"])
            quiescent=b["epoch"]==a["epoch"] and b["quiescent"] and b["ordinary_outbox_empty"] and not b["management_unresolved"]
            c.execute("""INSERT INTO mgmt_worker VALUES(1,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET
              instance_id=excluded.instance_id,boot_id=excluded.boot_id,seen=excluded.seen,release=excluded.release,
              cli_version=excluded.cli_version,image_id=excluded.image_id,protocol=excluded.protocol,compatible=excluded.compatible,
              inventory=excluded.inventory,gate_epoch=excluded.gate_epoch,quiescent=excluded.quiescent,uncertain=excluded.uncertain""",
              (b["instance_id"],b["boot_id"],t,b["release"],b["cli_version"],b["image_id"],b["protocol"],int(compatible),enc(inv),b["epoch"],int(quiescent),int(b["management_unresolved"])))
            if not compatible and m["enabled"]:
                from .admin_auth import downgrade_management
                downgrade_management(c)
                c.execute("UPDATE mgmt_meta SET enabled=0 WHERE id=1");bump(c);audit(c,"worker","worker.incompatible","","disabled")
            if a["mode"]!="recovery":
                sweep(c)
                c.execute("UPDATE mgmt_ops SET state='draining' WHERE state='queued'")
            if quiescent and not c.execute("SELECT 1 FROM tasks WHERE status IN ('running','publishing')").fetchone() and self.store.settings(c)["catalog_job"].get("status")!="running":
                q={"epoch":a["epoch"],"instance_id":b["instance_id"],"boot_id":b["boot_id"],"observed_at":t,"quiescent":True,
                   "ordinary_outbox_empty":True,"management_unresolved":False}
                c.execute("UPDATE mgmt_admission SET worker_quiescent=? WHERE id=1",(enc(q),))
            else:c.execute("UPDATE mgmt_admission SET worker_quiescent='{}' WHERE id=1")
            drain=(a["mode"]!="open" or bool(a["health_fence"]) or active(c) or b["management_unresolved"])
            return {"epoch":a["epoch"],"drain":bool(drain),"mode":a["mode"],"enabled":bool(meta(c)["enabled"]),"compatible":compatible}
    def _worker(self,c,b):
        w=c.execute("SELECT * FROM mgmt_worker WHERE id=1").fetchone()
        if not w or b.get("instance_id")!=w["instance_id"] or b.get("boot_id")!=w["boot_id"]:raise ValueError("Stale management Worker")
        return w
    def worker_claim(self,b):
        P.exact_fields(b,("instance_id","boot_id","epoch"))
        with self.store.db(True,kind="claim") as c:
            w=self._worker(c,b);a=admission(c);m=meta(c);sweep(c)
            if a["mode"]!="open" or a["health_fence"] or not m["enabled"] or not w["compatible"] or w["uncertain"] or dec(w["inventory"]).get("control_reserve",{}).get("state")!="held" or not w["quiescent"] or w["seen"]<now()-30 or b["epoch"]!=a["epoch"] or w["gate_epoch"]!=a["epoch"]:
                return {"operation":None}
            if self.store.settings(c).get("backup_lock") or self.store.settings(c)["catalog_job"].get("status")=="running" or c.execute("SELECT 1 FROM tasks WHERE status IN ('running','publishing')").fetchone():return {"operation":None}
            if c.execute("SELECT 1 FROM mgmt_ops WHERE state IN ('claimed_no_permit','permit_issued','needs_recovery')").fetchone():return {"operation":None}
            r=c.execute("SELECT * FROM mgmt_ops WHERE state IN ('queued','draining') ORDER BY created,rowid LIMIT 1").fetchone()
            if not r:return {"operation":None}
            if not _grant_still_valid(c,r,_scope_for(r["operation"])) or r["expected_revision"]!=m["revision"] or r["catalog_generation"]!=m["catalog_generation"]:
                c.execute("UPDATE mgmt_ops SET state='failed_no_effect',finished=?,result=? WHERE op_id=?",(now(),enc({"code":"stale_authorization_or_revision"}),r["op_id"]))
                invalidate_quiescence(c)
                audit(c,"worker",r["operation"],r["op_id"],"failed_no_effect");return {"operation":None}
            claim=uid()
            c.execute("UPDATE mgmt_ops SET state='claimed_no_permit',instance_id=?,boot_id=?,claim_id=?,deadline=? WHERE op_id=?",(w["instance_id"],w["boot_id"],claim,now()+60,r["op_id"]))
            audit(c,"worker",r["operation"],r["op_id"],"claimed_no_permit")
            return {"operation":{"op_id":r["op_id"],"claim_id":claim,"fingerprint":r["fingerprint"],"operation":r["operation"],"payload":dec(r["payload"]),"restore_epoch":r["restore_epoch"]}}
    def _claimed(self,c,b):
        w=self._worker(c,b);r=c.execute("SELECT * FROM mgmt_ops WHERE op_id=?",(P.pattern(b.get("op_id"),P.ID,"operation ID"),)).fetchone()
        if not r or r["instance_id"]!=w["instance_id"] or r["claim_id"]!=b.get("claim_id") or r["fingerprint"]!=b.get("fingerprint"):raise ValueError("Management claim mismatch")
        return r,w
    def worker_begin(self,b):
        P.exact_fields(b,("instance_id","boot_id","op_id","claim_id","fingerprint","before","after"))
        before=P.snapshot_ref(b["before"]);after=P.snapshot_ref(b["after"])
        with self.store.db(True,kind="claim") as c:
            r,w=self._claimed(c,b);a=admission(c);m=meta(c)
            if r["boot_id"]!=w["boot_id"] or r["state"]!="claimed_no_permit":raise ValueError("Permit unavailable; reconcile only")
            if r["deadline"]<now() or a["mode"]!="open" or a["health_fence"] or self.store.settings(c).get("backup_lock") or self.store.settings(c)["catalog_job"].get("status")=="running" or c.execute("SELECT 1 FROM tasks WHERE status IN ('running','publishing')").fetchone() or w["seen"]<now()-30 or w["gate_epoch"]!=a["epoch"] or not w["quiescent"] or not w["compatible"] or not m["enabled"] or not _grant_still_valid(c,r,_scope_for(r["operation"])) or r["expected_revision"]!=m["revision"] or r["catalog_generation"]!=m["catalog_generation"]:
                c.execute("UPDATE mgmt_ops SET state='failed_no_effect',finished=?,result=? WHERE op_id=?",(now(),enc({"code":"authorization_or_fence_changed"}),r["op_id"]))
                invalidate_quiescence(c)
                audit(c,"worker",r["operation"],r["op_id"],"failed_no_effect");return {"permit":None}
            if before!={k:dec(w["inventory"])[k] for k in ("generation","digest")}:
                c.execute("UPDATE mgmt_ops SET state='needs_recovery',result=? WHERE op_id=?",(enc({"code":"inventory_mismatch_before_permit"}),r["op_id"]))
                audit(c,"worker",r["operation"],r["op_id"],"needs_recovery");return {"permit":None}
            if r["operation"] in ("skills.verify","models.refresh","storage.inspect","cache.cleanup") and before!=after:raise ValueError("Non-generation operation attempted switch")
            permit={"permit_id":uid(),"op_id":r["op_id"],"fingerprint":r["fingerprint"],"instance_id":w["instance_id"],
                    "boot_id":w["boot_id"],"before":before,"after":after,"expires_at":now()+30,"restore_epoch":r["restore_epoch"]}
            # H: single durable permission; NEVER hand it back after ambiguous ACK.
            c.execute("UPDATE mgmt_ops SET state='permit_issued',permit_id=?,permit_expires=?,before_ref=?,after_ref=?,deadline=? WHERE op_id=?",
                (permit["permit_id"],permit["expires_at"],enc(before),enc(after),now()+120,r["op_id"]))
            audit(c,"worker",r["operation"],r["op_id"],"permit_issued")
            return {"permit":permit}
    def worker_receipt(self,b):
        P.exact_fields(b,("instance_id","boot_id","op_id","claim_id","fingerprint"))
        with self.store.db() as c:
            c.execute("BEGIN")
            r,w=self._claimed(c,b)
            rr=c.execute("SELECT * FROM mgmt_receipts WHERE op_id=?",(r["op_id"],)).fetchone()
            return {"state":r["state"],"receipt_digest":rr["receipt_digest"] if rr else None}
    def worker_abort(self,b):
        P.exact_fields(b,("instance_id","boot_id","op_id","claim_id","fingerprint"))
        with self.store.db(True,kind="admin_reconcile_check") as c:
            r,w=self._claimed(c,b)
            if r["permit_id"]:raise ValueError("A permit exists; durable evidence required")
            if r["state"] in P.TERMINAL:return {"state":r["state"]}
            if r["state"]!="claimed_no_permit":raise ValueError("Invalid claim state")
            self.store.control.guard("admin_reconcile")
            c.execute("UPDATE mgmt_ops SET state='failed_no_effect',finished=?,result=? WHERE op_id=?",(now(),enc({"code":"prepare_rejected_before_permit"}),r["op_id"]))
            invalidate_quiescence(c)
            audit(c,"worker",r["operation"],r["op_id"],"failed_no_effect")
            return {"state":"failed_no_effect"}
    def worker_no_effect(self,b):
        P.exact_fields(b,("instance_id","boot_id","op_id","claim_id","fingerprint","journal_commitment","before"))
        P.pattern(b["journal_commitment"],P.SHA,"journal commitment");before=P.snapshot_ref(b["before"])
        with self.store.db(True,kind="admin_reconcile_check") as c:
            r,w=self._claimed(c,b)
            if r["state"] in P.TERMINAL:
                if r["state"]=="committed_confirmed":raise ValueError("Cannot replace committed receipt")
                committed=dec(r["result"]).get("journal_commitment")
                if committed and committed!=b["journal_commitment"]:raise ValueError("Conflicting no-effect evidence")
                return {"state":r["state"]}
            if r["permit_id"]:
                # Begin ACK may be lost; a trusted root-only journal proves
                # no permit persisted before any switch. Match complete prestate.
                if r["state"] not in ("permit_issued","needs_recovery") or dec(r["before_ref"])!=before or {k:dec(w["inventory"])[k] for k in ("generation","digest")}!=before:
                    raise ValueError("Uncertain effect requires manual reconciliation")
            state="failed_no_effect"
            if r["state"] not in ("claimed_no_permit","permit_issued","needs_recovery"):raise ValueError("Invalid no-effect state")
            self.store.control.guard("admin_reconcile")
            c.execute("UPDATE mgmt_ops SET state=?,finished=?,result=? WHERE op_id=?",(state,now(),enc({"code":"worker_proved_no_permit_applied","journal_commitment":b["journal_commitment"]}),r["op_id"]))
            invalidate_quiescence(c)
            audit(c,"worker",r["operation"],r["op_id"],state)
            return {"state":state}
    def worker_finish(self,b):
        P.exact_fields(b,("instance_id","boot_id","op_id","claim_id","fingerprint","receipt"))
        x=P.exact_fields(b["receipt"],("op_id","permit_id","fingerprint","instance_id","boot_id","before","after","outcome","journal_commitment","result","applied","observed"),("recovery_boot_id",))
        for k in ("op_id","permit_id","instance_id","boot_id"):P.pattern(x[k],P.ID,k)
        for k in ("fingerprint","journal_commitment"):P.pattern(x[k],P.SHA,k)
        P.boolean(x["applied"],"applied")
        before=P.snapshot_ref(x["before"]);after=P.snapshot_ref(x["after"])
        result=P.bound(P.obj(x["result"]),P.RESULT_LIMIT-4096,"Worker management result")
        # Result keys by operation are checked below; never relay arbitrary
        # private Worker output. All actual effects remain fixed vocabulary.
        with self.store.db(True,kind="admin_reconcile_check") as c:
            r,w=self._claimed(c,b);rh=digest({k:v for k,v in x.items() if k!="recovery_boot_id"})
            old=c.execute("SELECT * FROM mgmt_receipts WHERE op_id=?",(r["op_id"],)).fetchone()
            if old:
                if old["receipt_digest"]!=rh:raise ValueError("Conflicting management receipt")
                return {"state":r["state"],"receipt_digest":rh}
            if r["state"] not in ("permit_issued","needs_recovery") or not r["permit_id"] or any(x[k]!=r[k] for k in ("op_id","permit_id","fingerprint","instance_id","boot_id")):
                raise ValueError("Stale management receipt")
            if w["boot_id"]!=r["boot_id"] and x.get("recovery_boot_id")!=w["boot_id"]:raise ValueError("Recovery boot evidence required")
            if before!=dec(r["before_ref"]):raise ValueError("Receipt before mismatch")
            outcome=x["outcome"]
            if outcome=="needs_recovery":
                # A recurring unresolved report is evidence, not a fresh
                # event. Keep its first trusted commitment; wait for terminal
                # proof or local review. Do not grow a ledger on every poll.
                prior=dec(r["result"])
                if r["state"]=="needs_recovery" and prior.get("commitment"):
                    return {"state":"needs_recovery"}
                self.store.control.guard("admin_reconcile")
                c.execute("UPDATE mgmt_ops SET state='needs_recovery',result=? WHERE op_id=?",(enc({"code":"worker_effect_unknown","commitment":x["journal_commitment"]}),r["op_id"]))
                audit(c,"worker",r["operation"],r["op_id"],outcome);return {"state":outcome}
            if outcome not in ("committed_confirmed","failed_no_effect","rolled_back_confirmed"):raise ValueError("Invalid management outcome")
            expected=dec(r["after_ref"]) if outcome=="committed_confirmed" else before
            if after!=dec(r["after_ref"]) or P.snapshot_ref(x["observed"])!=expected:raise ValueError("Inconsistent management generation evidence")
            if outcome!="committed_confirmed" and x["applied"]:raise ValueError("Inconsistent failure evidence")
            if outcome=="committed_confirmed":
                if r["operation"]=="cache.cleanup":
                    if x["applied"]!=(type(result.get("removed_count")) is int and result["removed_count"]>0):raise ValueError("Inconsistent cleanup evidence")
                elif x["applied"]!=(before!=expected):raise ValueError("Inconsistent effect evidence")
            self.store.control.guard("admin_reconcile")
            if r["operation"]=="models.refresh" and outcome=="committed_confirmed":
                P.exact_fields(result,("models",))
                models=clean_catalog(result["models"])
                c.execute("UPDATE settings SET value=? WHERE key='catalog'",(enc(models),));bump(c,True)
                safe={"model_count":len(models),"catalog_generation":meta(c)["catalog_generation"]}
            elif outcome!="committed_confirmed":
                P.exact_fields(result,("code",))
                if not re.fullmatch(r"[a-z0-9_]{1,100}",str(result["code"])):raise ValueError("Invalid management diagnostic")
                safe=result
            else:
                safe=_validated_result(r["operation"],result,expected)
                if r["operation"].startswith("skills.") and r["operation"]!="skills.verify":
                    clean=_safe_inventory(result)
                    # Receipt proves generation, not current physical reserve;
                    # next observe provides fresh reserve evidence before claim.
                    c.execute("UPDATE mgmt_worker SET inventory=?,quiescent=0 WHERE id=1",(enc(clean),))
                    c.execute("UPDATE mgmt_admission SET worker_quiescent='{}' WHERE id=1")
                if before!=expected or x["applied"]:bump(c)
            c.execute("INSERT INTO mgmt_receipts VALUES(?,?,?,?,?,?,?,?,?)",(r["op_id"],r["actor_key"],r["request_id"],r["fingerprint"],rh,r["permit_id"],x["journal_commitment"],outcome,now()))
            c.execute("UPDATE mgmt_ops SET state=?,result=?,finished=? WHERE op_id=?",(outcome,enc(safe),now(),r["op_id"]))
            invalidate_quiescence(c)
            audit(c,"worker",r["operation"],r["op_id"],outcome)
            return {"state":outcome,"receipt_digest":rh}
