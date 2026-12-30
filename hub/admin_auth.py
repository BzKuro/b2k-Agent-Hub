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


def auth_row_json(c, kind, key, value, t):
    if kind not in AUTH_MAX_BYTES:
        raise ValueError("Unknown OAuth record type")
    encoded = json.dumps(value,ensure_ascii=False,separators=(",",":"),allow_nan=False)
    if len(encoded.encode("utf-8")) > AUTH_MAX_BYTES[kind] or len(key.encode("utf-8")) > 128:
        raise AuthCapacityError("OAuth record exceeds size limit")
    limits = AUTH_ROW_CAPS.get(kind)
    if limits is not None:
        global_cap, client_cap = limits
        if c.execute("SELECT count(*) FROM auth WHERE kind=? AND (expires=0 OR expires>?)",
                     (kind,t)).fetchone()[0] >= global_cap:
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
    return changed


def revoke_family(c, family_id):
    family=c.execute("SELECT * FROM mgmt_grants WHERE family_id=? AND revoked=0",(family_id,)).fetchone()
    r = c.execute("UPDATE mgmt_grants SET revoked=?,grant_epoch=grant_epoch+1 WHERE family_id=? AND revoked=0",
                  (int(time.time()),family_id))
    c.execute("DELETE FROM auth WHERE kind IN ('access','refresh') AND json_extract(value,'$.family_id')=?",(family_id,))
    if r.rowcount and family:
        audit_family(c,"oauth.family.revoked",family)
    return bool(r.rowcount)


def revoke_client(c, client_id):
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
    c.execute("UPDATE mgmt_grants SET revoked=?,grant_epoch=grant_epoch+1 WHERE revoked=0",(int(time.time()),))
    # Client registration itself grants no authority. Keep metadata so clients
    # can re-authenticate; every bearer/session/consent is removed.
    c.execute("DELETE FROM auth WHERE kind!='client'")
