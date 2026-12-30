"""Stable OAuth families and owner-management grants; no bearer values stored here."""
import hashlib
import json
import secrets
import sqlite3
import time

MANAGE_SCOPE = "worker.manage"
MANAGE_GROUPS = frozenset({
    "admin.read", "skills.read", "skills.write", "models.write", "config.read",
    "config.write", "queue.write", "maintenance.read", "maintenance.write",
})
VALID_SCOPES = frozenset({"jobs", "offline_access", MANAGE_SCOPE})
DEFAULT_SCOPES = ("jobs", "offline_access")
MANAGE_TTL_MIN = 60
MANAGE_TTL_MAX = 30 * 86400
JOBS_TTL = 30 * 86400
# Zero expiry remains permanent (including legacy clients whose approval
# history cannot safely be reconstructed). New unapproved clients are temporary.
REGISTRATION_TTL = 24 * 3600
# Only new registrations/consents/families compete for these bounded slots.
# Rotation and revocation of existing credentials do not consume them.
AUTH_ROW_CAPS = {"client": (512, None), "pending": (128, 16),
                 "code": (256, 32), "approved": (256, 32)}
AUTH_MAX_BYTES = {"client": 8192, "pending": 8192, "code": 8192, "approved": 8192,
                  "access": 2048, "refresh": 2048}
MAX_ACTIVE_FAMILIES = 512
MAX_CLIENT_FAMILIES = 32
MAX_TOTAL_FAMILIES = 4096


class AuthCapacityError(Exception):
    """Mutable exception translated into an appropriate SDK error after rollback."""


def reap_auth(c, t):
    # Only time-expired short-lived credentials; never delete authorization
    # history, a still-valid receipt, or admin/other namespaces.
    c.execute("""DELETE FROM auth WHERE kind IN ('pending','code','approved','access','refresh')
                 AND expires>0 AND expires<=?""",(t,))
    # Only explicitly temporary registrations are reclaimable. Preserve every
    # live consent/credential reference and all historical family evidence.
    c.execute("""DELETE FROM auth AS client WHERE kind='client' AND expires>0 AND expires<=?
                 AND NOT EXISTS (SELECT 1 FROM auth AS ref WHERE ref.kind IN
                     ('pending','code','approved','access','refresh') AND (ref.expires=0 OR ref.expires>?)
                     AND json_extract(ref.value,'$.client_id')=client.key)
                 AND NOT EXISTS (SELECT 1 FROM mgmt_grants WHERE client_id=client.key)""",(t,t))



def auth_row_json(c, kind, key, value, t):
    if kind not in AUTH_MAX_BYTES:
        raise ValueError("Unknown OAuth record type")
    encoded = json.dumps(value,ensure_ascii=False,separators=(",",":"),allow_nan=False)
    if len(encoded.encode("utf-8")) > AUTH_MAX_BYTES[kind] or len(key.encode("utf-8")) > 128:
        raise AuthCapacityError("OAuth record exceeds size limit")
    limits = AUTH_ROW_CAPS.get(kind)
    if limits is not None:
        global_cap, client_cap = limits
        query=("SELECT count(*) FROM auth WHERE kind=?" if kind=="client" else
               "SELECT count(*) FROM auth WHERE kind=? AND (expires=0 OR expires>?)")
        if c.execute(query,(kind,) if kind=="client" else (kind,t)).fetchone()[0] >= global_cap:
            raise AuthCapacityError("OAuth capacity reached")
        if client_cap is not None and c.execute(
                """SELECT count(*) FROM auth WHERE kind=? AND (expires=0 OR expires>?)
                   AND json_extract(value,'$.client_id')=?""",
                (kind,t,value.get("client_id"))).fetchone()[0] >= client_cap:
            raise AuthCapacityError("OAuth client capacity reached")
    return encoded


def init_auth_schema(c):
    # Never executescript inside an existing transaction.
    c.execute("""CREATE TABLE IF NOT EXISTS mgmt_grants(
        family_id TEXT PRIMARY KEY, grant_id TEXT NOT NULL UNIQUE,
        client_id TEXT NOT NULL, scope TEXT NOT NULL, groups TEXT NOT NULL,
        grant_epoch INTEGER NOT NULL, restore_epoch TEXT NOT NULL,
        created INTEGER NOT NULL, expires INTEGER NOT NULL,
        revoked INTEGER NOT NULL DEFAULT 0, approval_hash TEXT NOT NULL DEFAULT ''
    )""")
    c.execute("CREATE INDEX IF NOT EXISTS mgmt_grants_client ON mgmt_grants(client_id)")
    c.execute("CREATE INDEX IF NOT EXISTS auth_kind_expiry ON auth(kind,expires)")
    c.execute("""CREATE TABLE IF NOT EXISTS mgmt_pair_challenges(
        family_id TEXT PRIMARY KEY, challenge_digest TEXT NOT NULL UNIQUE,
        access_digest TEXT NOT NULL, client_id TEXT NOT NULL,
        family_epoch INTEGER NOT NULL, restore_epoch TEXT NOT NULL,
        expires INTEGER NOT NULL)""")
    c.execute("""CREATE TABLE IF NOT EXISTS mgmt_pairs(
        family_id TEXT PRIMARY KEY, authority_id TEXT NOT NULL UNIQUE,
        client_id TEXT NOT NULL, family_epoch INTEGER NOT NULL,
        generation INTEGER NOT NULL, restore_epoch TEXT NOT NULL,
        groups TEXT NOT NULL, created INTEGER NOT NULL, expires INTEGER NOT NULL)""")



def current_meta(c):
    """Missing or invalid management metadata fails closed."""
    try:
        r = c.execute("SELECT owner_id,restore_epoch,enabled FROM mgmt_meta").fetchone()
    except Exception:
        return None
    if not r or not isinstance(r["restore_epoch"], str) or not r["restore_epoch"]:
        return None
    return dict(r)


def read_auth(c, kind, key, t=None):
    t = int(time.time()) if t is None else t
    r = c.execute("SELECT value,expires FROM auth WHERE kind=? AND key=?", (kind,key)).fetchone()
    if not r or (r["expires"] and r["expires"] <= t):
        return None
    return json.loads(r["value"])


def valid_scopes(v):
    return isinstance(v, list) and all(isinstance(x,str) and x in VALID_SCOPES for x in v) and len(v) == len(set(v))


def valid_groups(v):
    return isinstance(v, (list,tuple)) and all(isinstance(x,str) and x in MANAGE_GROUPS for x in v) and bool(v) and len(v)==len(set(v))


def management_allowed(c):
    meta = current_meta(c)
    return bool(meta and meta["enabled"] == 1)


def real_management_schema(c):
    return "id" in {r["name"] for r in c.execute("PRAGMA table_info(mgmt_meta)")}


def audit_family(c, effect, family, state="committed", *, remaining_scopes=None, actor=None):
    """Minimal same-transaction audit. The standalone legacy fixture has no audit table."""
    if not c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='mgmt_audit'").fetchone():
        # The actual management schema has a singleton id column. Missing
        # production audit storage is a fault, not permission to skip audit.
        if real_management_schema(c):
            raise RuntimeError("Management audit storage unavailable")
        return
    from .management import audit
    r=dict(family)
    scopes=r["scope"] if isinstance(r["scope"],list) else json.loads(r["scope"])
    groups=r["groups"] if isinstance(r["groups"],list) else json.loads(r["groups"])
    detail={"family_id":str(r["family_id"])[:128],"client_id":str(r["client_id"])[:128],
            "scopes":sorted(scope for scope in scopes if scope in VALID_SCOPES),
            "groups":sorted(group for group in groups if group in MANAGE_GROUPS),
            "expires":r["expires"],"grant_epoch":r["grant_epoch"]}
    if remaining_scopes is not None:
        detail["remaining_scopes"]=sorted(scope for scope in remaining_scopes if scope in VALID_SCOPES)
    audit(c,actor or "oauth:"+detail["family_id"],effect,detail["family_id"],state,detail)


def create_family(c, client_id, scopes, t, *, groups=(), expires=None, approval_hash=""):
    if not valid_scopes(scopes):
        raise ValueError("invalid scopes")
    meta = current_meta(c)
    if not meta:
        # Legacy access and refresh remain valid without creating a family.
        # A new authorization cannot silently fall back to an unbounded pool.
        raise AuthCapacityError("Authorization metadata unavailable")
    managing = MANAGE_SCOPE in scopes
    if managing and (not management_allowed(c) or not valid_groups(groups)
                     or not approval_hash or not expires or expires <= t):
        raise ValueError("management consent required")
    if not managing and groups:
        raise ValueError("groups require management scope")
    if c.execute("SELECT count(*) FROM mgmt_grants").fetchone()[0] >= MAX_TOTAL_FAMILIES:
        raise AuthCapacityError("Authorization family history capacity reached")
    if c.execute("SELECT count(*) FROM mgmt_grants WHERE revoked=0 AND expires>?",
                 (t,)).fetchone()[0] >= MAX_ACTIVE_FAMILIES:
        raise AuthCapacityError("Authorization family capacity reached")
    if c.execute("SELECT count(*) FROM mgmt_grants WHERE revoked=0 AND expires>? AND client_id=?",
                 (t,client_id)).fetchone()[0] >= MAX_CLIENT_FAMILIES:
        raise AuthCapacityError("Authorization client family capacity reached")
    if managing and real_management_schema(c):
        # Guard only the establishment of new management authority. Existing
        # credential rotation, revocation/downgrade and jobs-only authority
        # must remain available when the management budget is exhausted.
        from .management import ensure_management_budget
        try:
            ensure_management_budget(c)
        except (ValueError, sqlite3.DatabaseError):
            raise AuthCapacityError("Management authorization budget unavailable") from None
    family_id, grant_id = secrets.token_hex(16), secrets.token_hex(16)
    expiry = min(expires, t+MANAGE_TTL_MAX) if managing else t+JOBS_TTL
    v = dict(family_id=family_id, grant_id=grant_id, client_id=client_id,
             scope=list(scopes), groups=sorted(groups), grant_epoch=1,
             restore_epoch=meta["restore_epoch"], created=t, expires=expiry,
             revoked=0, approval_hash=approval_hash)
    c.execute("""INSERT INTO mgmt_grants(family_id,grant_id,client_id,scope,groups,
        grant_epoch,restore_epoch,created,expires,revoked,approval_hash)
        VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
        (family_id,grant_id,client_id,json.dumps(v["scope"]),json.dumps(v["groups"]),
         1,v["restore_epoch"],t,expiry,0,approval_hash))
    if managing:
        audit_family(c,"oauth.grant.created",v,actor="owner:"+str(meta["owner_id"])[:128])
    return v


def load_family(c, record, t):
    """Check a token record against a live family. Legacy is never a grant."""
    family = record.get("family_id")
    if not isinstance(family,str) or not family:
        return None
    meta = current_meta(c)
    if not meta:
        return None
    r = c.execute("SELECT * FROM mgmt_grants WHERE family_id=?", (family,)).fetchone()
    if not r or r["revoked"] or r["expires"] <= t or r["client_id"] != record.get("client_id"):
        return None
    if (r["restore_epoch"] != meta["restore_epoch"] or
        record.get("restore_epoch") != r["restore_epoch"] or
        record.get("grant_epoch") != r["grant_epoch"]):
        return None
    v = dict(r)
    v["scope"], v["groups"] = json.loads(r["scope"]), json.loads(r["groups"])
    scopes = record.get("scopes")
    if not valid_scopes(scopes) or not valid_scopes(v["scope"]) or not set(scopes) <= set(v["scope"]):
        return None
    if MANAGE_SCOPE in scopes and (not management_allowed(c) or not valid_groups(v["groups"]) or not v["approval_hash"]):
        return None
    return v


def token_family_ok(c, record, t):
    scopes = record.get("scopes")
    if not valid_scopes(scopes):
        return False
    if record.get("family_id"):
        return load_family(c, record, t) is not None
    # Old tokens and old refresh rotations remain jobs-only, with no proposal
    # identity, until a new authorization code is exchanged.
    return MANAGE_SCOPE not in scopes


PAIR_TTL = 180
PAIR_COOLDOWN = 3
MAX_PAIR_CHALLENGES = 128
MAX_PAIRS = 512


def _current_pair_credentials(c,family,t,*,access_digest=None,refresh_digest=None,allow_expired_access=False,upgrade_legacy=False):
    """Validate a unique mutually linked credential pair, not family metadata alone.

    A legitimately expired/reaped access can continue an already-approved
    authority at execution time only if its issuer-recorded expiry is known.
    Legacy v0.4.0 refresh rows receive this internal proof only on pairing
    approval after both live records have been verified.
    """
    if not family or MANAGE_SCOPE in family["scope"] or "jobs" not in family["scope"]:
        return False
    rows=list(c.execute("""SELECT kind,key,value,expires FROM auth
        WHERE kind IN ('access','refresh') AND json_extract(value,'$.family_id')=?""",
        (family["family_id"],)))
    access=[r for r in rows if r["kind"]=="access"]
    refresh=[r for r in rows if r["kind"]=="refresh"]
    if len(refresh)!=1 or len(access)>1 or not access and not allow_expired_access:
        return False
    r=refresh[0];rd=json.loads(r["value"])
    def valid(row,d):
        return (load_family(c,d,t) is not None and d.get("subject")=="owner"
                and set(d["scopes"])==set(family["scope"])
                and type(d.get("expires_at")) is int and d["expires_at"]==row["expires"]
                and row["expires"]>0 and isinstance(d.get("paired"),str)
                and len(d["paired"])==64)
    if not valid(r,rd) or r["expires"]<=t or refresh_digest is not None and r["key"]!=refresh_digest:
        return False
    if not access:
        return (access_digest is None and isinstance(rd.get("resource"),str) and bool(rd["resource"])
                and type(rd.get("access_expires_at")) is int and 0<rd["access_expires_at"]<=t)
    a=access[0];ad=json.loads(a["value"])
    if (not valid(a,ad) or a["key"]!=rd["paired"] or r["key"]!=ad["paired"]
            or access_digest is not None and a["key"]!=access_digest
            or not isinstance(ad.get("resource"),str) or not ad["resource"]
            or not allow_expired_access and a["expires"]<=t):
        return False
    # v0.4.0 refresh records omitted resource and access expiry. The live,
    # mutually linked access supplies those values; conflicting fields fail.
    if ("resource" in rd and rd["resource"]!=ad["resource"] or
            "access_expires_at" in rd and rd["access_expires_at"]!=a["expires"]):
        return False
    if upgrade_legacy and ("resource" not in rd or "access_expires_at" not in rd):
        rd.update(resource=ad["resource"],access_expires_at=a["expires"])
        c.execute("UPDATE auth SET value=? WHERE kind='refresh' AND key=?",
                  (auth_row_json(c,"refresh",r["key"],rd,t),r["key"]))
    return True


def _jobs_record(c, digest, t):
    d=read_auth(c,"access",digest,t)
    if not d or not read_auth(c,"client",d.get("client_id"),t):
        return None
    family=load_family(c,d,t)
    return family if _current_pair_credentials(c,family,t,access_digest=digest) else None


def pair_refresh_valid(c,family,refresh_digest,t):
    """Do not repair inconsistent credential state into revived local authority."""
    return _current_pair_credentials(c,family,t,refresh_digest=refresh_digest,allow_expired_access=True)


def _live_pair(c, family, t):
    if not management_allowed(c) or not family or MANAGE_SCOPE in family["scope"] or "jobs" not in family["scope"]:
        return None
    row=c.execute("SELECT * FROM mgmt_pairs WHERE family_id=?",(family["family_id"],)).fetchone()
    if (not row or row["expires"]<=t or row["client_id"]!=family["client_id"]
        or row["family_epoch"]!=family["grant_epoch"] or row["restore_epoch"]!=family["restore_epoch"]):
        return None
    r=dict(row);r["groups"]=json.loads(r["groups"])
    return r if valid_groups(r["groups"]) else None


def _pair_actor(p):
    return {"kind":"paired","key":f'{p["restore_epoch"]}:paired:{p["authority_id"]}',
        "family_id":p["family_id"],"client_id":p["client_id"],"groups":p["groups"],
        "grant_id":p["authority_id"],"grant_epoch":p["generation"],
        "family_epoch":p["family_epoch"],"restore_epoch":p["restore_epoch"],"expires":p["expires"]}


def _pair_family(c,family_id,t):
    row=c.execute("SELECT * FROM mgmt_grants WHERE family_id=?",(family_id,)).fetchone()
    m=current_meta(c)
    if (not row or not m or row["revoked"] or row["expires"]<=t or
            row["restore_epoch"]!=m["restore_epoch"] or not read_auth(c,"client",row["client_id"],t)):
        return None
    r=dict(row);r["scope"]=json.loads(r["scope"]);r["groups"]=json.loads(r["groups"])
    return r if valid_scopes(r["scope"]) and _current_pair_credentials(c,r,t,allow_expired_access=True) else None


def _safe_pair(p):
    return {k:p[k] for k in ("family_id","client_id","authority_id","generation","family_epoch",
                              "restore_epoch","groups","created","expires")}


def _pair_audit(c,effect,family,detail):
    if real_management_schema(c):
        from .management import audit
        audit(c,"owner:"+str(current_meta(c)["owner_id"])[:128] if effect=="pair.created" else "pair-control",effect,family,"committed",detail)


def issue_pair_challenge(c,token):
    """Only a current SDK-authenticated jobs-only bearer may request pairing."""
    t=int(time.time())
    if not isinstance(token,str) or not token or not management_allowed(c):
        raise ValueError("Pairing unavailable")
    digest=hashlib.sha256(token.encode()).hexdigest()
    f=_jobs_record(c,digest,t)
    if not f or _live_pair(c,f,t):
        raise ValueError("New jobs-only authorization required")
    recent=c.execute("SELECT expires FROM mgmt_pair_challenges WHERE family_id=?",(f["family_id"],)).fetchone()
    if recent and recent["expires"]-PAIR_TTL+PAIR_COOLDOWN>t:
        raise ValueError("Pairing challenge already issued; retry in 3 seconds")
    if real_management_schema(c):
        from .management import ensure_management_budget
        ensure_management_budget(c)
    c.execute("DELETE FROM mgmt_pair_challenges WHERE expires<=?",(t,))
    if not c.execute("SELECT 1 FROM mgmt_pair_challenges WHERE family_id=?",(f["family_id"],)).fetchone() and c.execute("SELECT count(*) FROM mgmt_pair_challenges").fetchone()[0]>=MAX_PAIR_CHALLENGES:
        raise ValueError("Pairing capacity reached")
    challenge=secrets.token_urlsafe(32);expires=t+PAIR_TTL
    c.execute("""INSERT OR REPLACE INTO mgmt_pair_challenges VALUES(?,?,?,?,?,?,?)""",
        (f["family_id"],hashlib.sha256(challenge.encode()).hexdigest(),digest,f["client_id"],f["grant_epoch"],f["restore_epoch"],expires))
    return {"challenge":challenge,"family_id":f["family_id"],"client_id":f["client_id"],"expires":expires}


def _challenge_row(c,challenge):
    if not management_allowed(c) or not isinstance(challenge,str) or len(challenge)!=43 or not challenge.isascii():
        return None
    t=int(time.time());digest=hashlib.sha256(challenge.encode()).hexdigest()
    r=c.execute("SELECT * FROM mgmt_pair_challenges WHERE challenge_digest=?",(digest,)).fetchone()
    if not r or r["expires"]<=t:return None
    f=_jobs_record(c,r["access_digest"],t)
    if (not f or f["family_id"]!=r["family_id"] or f["client_id"]!=r["client_id"]
            or f["grant_epoch"]!=r["family_epoch"] or f["restore_epoch"]!=r["restore_epoch"] or _live_pair(c,f,t)):
        return None
    return dict(r)


def pair_challenge_details(c,challenge):
    r=_challenge_row(c,challenge)
    if not r:return None
    client=read_auth(c,"client",r["client_id"])
    return {**{k:r[k] for k in ("family_id","client_id","expires","challenge_digest","restore_epoch","family_epoch")},
            "client_name":str((client or {}).get("client_name") or "")[:240]}


def approve_pair(c,challenge,groups,ttl):
    """Caller must enforce authenticated owner re-consent, CSRF and exact nonce."""
    if not valid_groups(groups) or type(ttl) is not int or not MANAGE_TTL_MIN<=ttl<=MANAGE_TTL_MAX:
        raise ValueError("Invalid pairing consent")
    r=_challenge_row(c,challenge)
    if not r:raise ValueError("Pairing challenge expired or changed")
    if real_management_schema(c):
        from .management import ensure_management_budget
        ensure_management_budget(c)
    t=int(time.time())
    f=_jobs_record(c,r["access_digest"],t)
    if not _current_pair_credentials(c,f,t,access_digest=r["access_digest"],upgrade_legacy=True):
        raise ValueError("Pairing credential changed")
    c.execute("DELETE FROM mgmt_pairs WHERE expires<=?",(t,))
    if c.execute("SELECT count(*) FROM mgmt_pairs").fetchone()[0]>=MAX_PAIRS:
        raise ValueError("Pairing capacity reached")
    old=c.execute("SELECT generation FROM mgmt_pairs WHERE family_id=?",(r["family_id"],)).fetchone()
    p=dict(family_id=r["family_id"],authority_id=secrets.token_hex(16),client_id=r["client_id"],
        family_epoch=r["family_epoch"],generation=(old["generation"]+1 if old else 1),
        restore_epoch=r["restore_epoch"],groups=sorted(groups),created=t,expires=t+ttl)
    c.execute("INSERT OR REPLACE INTO mgmt_pairs VALUES(?,?,?,?,?,?,?,?,?)",
        (p["family_id"],p["authority_id"],p["client_id"],p["family_epoch"],p["generation"],
         p["restore_epoch"],json.dumps(p["groups"]),p["created"],p["expires"]))
    c.execute("DELETE FROM mgmt_pair_challenges WHERE family_id=?",(p["family_id"],))
    _pair_audit(c,"pair.created",p["family_id"],_safe_pair(p))
    return _safe_pair(p)


def paired_authority_valid(c,r,group):
    t=int(time.time());p=_live_pair(c,_pair_family(c,r["family_id"],t),t)
    if not p:return False
    a=_pair_actor(p)
    return (a["key"]==r["actor_key"] and a["grant_epoch"]==r["grant_epoch"]
            and a["restore_epoch"]==r["restore_epoch"] and group in a["groups"])


def list_pairs(c):
    t=int(time.time());out=[]
    for row in c.execute("SELECT family_id FROM mgmt_pairs WHERE expires>? ORDER BY created DESC",(t,)):
        p=_live_pair(c,_pair_family(c,row["family_id"],t),t)
        if p:out.append({**_safe_pair(p),"groups":json.dumps(p["groups"]),"revoked":0,"actor_kind":"paired"})
    return out


def revoke_pair(c,family_id=None):
    # Cold upgrade/restore can legitimately run on a v0.4.0 database before
    # the additive v0.4.1 schema exists. Neither table means no pairing
    # authority ever existed there; half-migrated state is not accepted.
    tables={r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table' AND name IN ('mgmt_pairs','mgmt_pair_challenges')")}
    if not tables:return 0
    if len(tables)!=2:raise ValueError("Incomplete pairing schema")
    clause="" if family_id is None else " WHERE family_id=?"
    args=() if family_id is None else (family_id,)
    rows=list(c.execute("SELECT * FROM mgmt_pairs"+clause,args))
    c.execute("DELETE FROM mgmt_pairs"+clause,args)
    c.execute("DELETE FROM mgmt_pair_challenges"+clause,args)
    for row in rows:
        p=dict(row);p["groups"]=json.loads(p["groups"])
        _pair_audit(c,"pair.revoked",p["family_id"],_safe_pair(p))
    return len(rows)


def invalidate_pair_challenge(c,family_id):
    c.execute("DELETE FROM mgmt_pair_challenges WHERE family_id=?",(family_id,))


def resolve_actor(c, token):
    """Resolve an already SDK-authenticated raw bearer to a stable, current actor."""
    if not isinstance(token,str) or not token:
        return None
    t = int(time.time())
    d = read_auth(c,"access",hashlib.sha256(token.encode()).hexdigest(),t)
    if not d or not read_auth(c,"client",d.get("client_id"),t):
        return None
    family = load_family(c,d,t)
    if not family or "jobs" not in d.get("scopes",[]):
        return None
    manage = MANAGE_SCOPE in d["scopes"]
    if not manage:
        pair=_live_pair(c,family,t) if _current_pair_credentials(c,family,t,access_digest=hashlib.sha256(token.encode()).hexdigest()) else None
        if pair:return _pair_actor(pair)
    return {
        "kind": "grant" if manage else "jobs",
        "key": f'{family["restore_epoch"]}:{family["family_id"]}',
        "family_id": family["family_id"], "grant_id":family["grant_id"],
        "groups": family["groups"] if manage else [],
        "client_id":family["client_id"],"restore_epoch":family["restore_epoch"],
        "grant_epoch":family["grant_epoch"],
    }


def _invalidate_manage_consents(c, client_ids=None):
    """Discard only outstanding management requests/codes/receipts, not jobs consents."""
    if client_ids is not None and not client_ids:
        return
    # Approved rows precede code deletion because older receipts may only
    # identify an authorization by its code digest, not client ID.
    if client_ids is None:
        match, args = "1", ()
    else:
        marks = ",".join("?" for _ in client_ids)
        match, args = f"json_extract(value,'$.client_id') IN ({marks})", tuple(sorted(client_ids))
    code = """kind='code' AND (json_type(value,'$.management')='object' OR
              EXISTS (SELECT 1 FROM json_each(auth.value,'$.scopes') WHERE value='worker.manage'))"""
    # A management receipt includes groups and client_id in every new row.
    c.execute(f"""DELETE FROM auth WHERE kind='approved' AND
        (({match}) AND json_array_length(value,'$.groups')>0 OR
          json_extract(value,'$.code_key') IN (SELECT key FROM auth WHERE ({code}) AND ({match})))""",
        args+args)
    c.execute(f"DELETE FROM auth WHERE ({code}) AND ({match})",args)
    c.execute(f"""DELETE FROM auth WHERE kind='pending' AND ({match}) AND EXISTS
        (SELECT 1 FROM json_each(auth.value,'$.params.scopes') WHERE value='worker.manage')""",args)


def downgrade_management(c, family_id=None):
    """Permanently remove management authority without revoking live jobs access.

    Caller must hold the existing write transaction and perform its disable /
    authorization / audit updates there.  With family_id=None all management
    families and every pending management consent are disabled.  A selective
    downgrade invalidates unexchanged management consent for that client,
    since a code has not yet been assigned a family. No bearer is reissued,
    expiry extended or stale token revived.
    """
    paired_changed=revoke_pair(c,family_id)
    q = "SELECT * FROM mgmt_grants WHERE revoked=0"
    args = ()
    if family_id is not None:
        q += " AND family_id=?"
        args = (family_id,)
    selected = list(c.execute(q,args))
    clients = set()
    changed = 0
    for r in selected:
        old_scopes = json.loads(r["scope"])
        if not valid_scopes(old_scopes) or MANAGE_SCOPE not in old_scopes:
            continue
        scopes = [scope for scope in old_scopes if scope != MANAGE_SCOPE]
        epoch = r["grant_epoch"] + 1
        c.execute("""UPDATE mgmt_grants SET scope=?,groups='[]',approval_hash='',grant_epoch=?
                     WHERE family_id=?""",(json.dumps(scopes),epoch,r["family_id"]))
        rows = list(c.execute("""SELECT kind,key,value FROM auth
                      WHERE kind IN ('access','refresh') AND json_extract(value,'$.family_id')=?""",
                      (r["family_id"],)))
        for token in rows:
            d = json.loads(token["value"])
            # The downgrade must not turn an old or inconsistent token record
            # back into a valid credential merely by bumping its epoch.
            if (d.get("grant_epoch") != r["grant_epoch"] or d.get("restore_epoch") != r["restore_epoch"]
                or d.get("client_id") != r["client_id"] or not valid_scopes(d.get("scopes"))
                or not set(d["scopes"]) <= set(old_scopes)):
                continue
            d["scopes"] = [scope for scope in d["scopes"] if scope != MANAGE_SCOPE]
            d["grant_epoch"] = epoch
            c.execute("UPDATE auth SET value=? WHERE kind=? AND key=?",
                      (json.dumps(d),token["kind"],token["key"]))
        audit_family(c,"oauth.grant.downgraded",r,remaining_scopes=scopes)
        clients.add(r["client_id"])
        changed += 1
    _invalidate_manage_consents(c,None if family_id is None else clients)
    return changed+paired_changed


def revoke_family(c, family_id):
    revoke_pair(c,family_id)
    family=c.execute("SELECT * FROM mgmt_grants WHERE family_id=? AND revoked=0",(family_id,)).fetchone()
    r = c.execute("UPDATE mgmt_grants SET revoked=?,grant_epoch=grant_epoch+1 WHERE family_id=? AND revoked=0",
                  (int(time.time()),family_id))
    c.execute("DELETE FROM auth WHERE kind IN ('access','refresh') AND json_extract(value,'$.family_id')=?",(family_id,))
    if r.rowcount and family:
        audit_family(c,"oauth.family.revoked",family)
    return bool(r.rowcount)


def revoke_client(c, client_id):
    for row in list(c.execute("SELECT family_id FROM mgmt_grants WHERE client_id=?",(client_id,))):
        revoke_pair(c,row["family_id"])
    t=int(time.time())
    families=list(c.execute("SELECT * FROM mgmt_grants WHERE client_id=? AND revoked=0 AND expires>?",(client_id,t)))
    c.execute("UPDATE mgmt_grants SET revoked=?,grant_epoch=grant_epoch+1 WHERE client_id=? AND revoked=0",
              (t,client_id))
    for family in families:
        audit_family(c,"oauth.client.family_revoked",family,actor="oauth-client:"+str(client_id)[:128])
    c.execute("""DELETE FROM auth WHERE kind='approved' AND
                 (json_extract(value,'$.client_id')=? OR json_extract(value,'$.code_key') IN
                 (SELECT key FROM auth WHERE kind='code' AND json_extract(value,'$.client_id')=?))""",
              (client_id,client_id))
    c.execute("DELETE FROM auth WHERE kind IN ('access','refresh','code','pending') AND json_extract(value,'$.client_id')=?",(client_id,))
    c.execute("DELETE FROM auth WHERE kind='client' AND key=?",(client_id,))


def invalidate_restored_auth(c):
    revoke_pair(c)
    c.execute("UPDATE mgmt_grants SET revoked=?,grant_epoch=grant_epoch+1 WHERE revoked=0",(int(time.time()),))
    # Client registration itself grants no authority. Keep metadata so clients
    # can re-authenticate; every bearer/session/consent is removed.
    c.execute("DELETE FROM auth WHERE kind!='client'")
