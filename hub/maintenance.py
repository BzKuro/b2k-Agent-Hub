"""Local operator's backup gate; never contacts WorkBuddy or opens HTTP endpoints."""
import argparse
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
import time


def expire_catalog(conn, job, timestamp):
    """Caller holds the same write lock as the worker's catalog claim."""
    if (job.get("status") in ("queued", "running") and type(job.get("expires")) is int
            and 0 < job["expires"] < timestamp):
        identity=job.get("id")
        job = {"status": "failed", "error": "Catalog request expired", "finished": timestamp}
        # Shared modern sweep/claim/gate path. Persist the terminal sequence
        # with the job; old schema archives still need no management table.
        if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='mgmt_audit'").fetchone():
            from . import management as mg
            mg.bump(conn)
            if isinstance(identity,str) and re.fullmatch(r"[0-9a-f]{32}",identity):
                job["id"]=identity
                job["finish_seq"]=mg.audit(conn,"system","legacy.catalog.expired",identity,"failed")
            else:mg.audit(conn,"system","legacy.catalog.expired","","failed")
        conn.execute("UPDATE settings SET value=? WHERE key='catalog_job'", (json.dumps(job),))
    return job


def gate(path, action, token=None):
    # Refuse missing DBs, unknown state, and active work. The same IMMEDIATE
    # transaction serializes with claim/catalog_claim; dashboard pause changes
    # cannot remove this separate gate.
    if action != "unlock-restored" and not re.fullmatch(r"[0-9a-f]{32}", token or ""):
        raise ValueError("Invalid backup lock token")
    conn = sqlite3.connect(Path(path).resolve().as_uri()+"?mode=rw", uri=True, timeout=15)
    try:
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            # Legacy tools cannot mutate a modern non-open admission fence.
            if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='mgmt_admission'").fetchone():
                state=conn.execute("SELECT mode FROM mgmt_admission WHERE id=1").fetchone()
                if state!=('open',):raise ValueError("Modern maintenance fence active")
            row = conn.execute("SELECT value FROM settings WHERE key='backup_lock'").fetchone()
            current = json.loads(row[0]) if row else ""
            if not isinstance(current, str):
                raise ValueError("Invalid backup lock state")
            if action == "acquire":
                if current:
                    raise ValueError("A backup gate is already active")
                row = conn.execute("SELECT value FROM settings WHERE key='catalog_job'").fetchone()
                if not row:
                    raise ValueError("Missing catalog state")
                catalog = expire_catalog(conn, json.loads(row[0]), int(time.time()))
                active = conn.execute("SELECT COUNT(*) FROM tasks WHERE status IN ('running','publishing')").fetchone()[0]
                if active or catalog.get("status") == "running":
                    raise ValueError("Running/publishing task or catalog refresh; wait for completion and retry")
                conn.execute("INSERT INTO settings(key,value) VALUES('backup_lock',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (json.dumps(token),))
            elif action == "release":
                # Safe to retry after an ambiguous acquire response. Never
                # release a different backup process's lock.
                if current == token:
                    conn.execute("DELETE FROM settings WHERE key='backup_lock'")
            elif action == "unlock-restored":
                conn.execute("DELETE FROM settings WHERE key='backup_lock'")
            else:
                raise ValueError("Unknown backup gate action")
    finally:
        conn.close()


def _connect(path, readonly=False):
    return sqlite3.connect(Path(path).resolve().as_uri()+("?mode=ro" if readonly else "?mode=rw"), uri=True, timeout=15)


def protocol(path):
    """Detect the persisted schema without starting the application or migrating it."""
    with _connect(path, True) as conn:
        found = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='mgmt_admission'").fetchone()
        if not found:
            if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name GLOB 'mgmt_*' LIMIT 1").fetchone():
                raise ValueError("Partial modern management schema; do not downgrade")
            conn.execute("SELECT value FROM settings WHERE key='catalog_job'").fetchone()
            return "legacy"
        row = conn.execute("SELECT mode,epoch FROM mgmt_admission WHERE id=1").fetchone()
        if not row or row[0] not in ("open", "freezing", "sealed", "recovery"):
            raise ValueError("Invalid persisted admission state")
        return "v040"


def _assert_drained(conn, *, legacy=False):
    active = conn.execute("SELECT COUNT(*) FROM tasks WHERE status IN ('running','publishing')").fetchone()[0]
    row = conn.execute("SELECT value FROM settings WHERE key='catalog_job'").fetchone()
    if not row:
        raise ValueError("Missing catalog state")
    job = json.loads(row[0])
    # Do not expire an in-flight catalog job by clock alone: the CLI could
    # still be executing. Physical stopped evidence is separate from this SQL.
    if active or job.get("status") == "running":
        raise ValueError("Task or catalog still active; keep ingress frozen and reconcile")
    if not legacy:
        pending = conn.execute("SELECT COUNT(*) FROM mgmt_ops WHERE state NOT IN ('committed_confirmed','failed_no_effect','rolled_back_confirmed','expired_unapplied','cancelled_unapplied')").fetchone()[0]
        if pending:
            raise ValueError("Unresolved management operation; keep ingress frozen")


def _quiescent(conn, value, epoch, timestamp):
    evidence = json.loads(value)
    observed = evidence.get("observed_at") if isinstance(evidence, dict) else None
    if (not isinstance(evidence, dict) or evidence.get("epoch") != epoch
            or type(observed) is not int or not 0 <= timestamp-observed <= 30
            or not evidence.get("instance_id") or not evidence.get("boot_id")
            or evidence.get("quiescent") is not True
            or evidence.get("ordinary_outbox_empty") is not True
            or evidence.get("management_unresolved") is not False):
        raise ValueError("Missing or stale Worker quiescence evidence; keep ingress frozen")
    row=conn.execute("SELECT instance_id,boot_id,seen,gate_epoch,quiescent,uncertain FROM mgmt_worker WHERE id=1").fetchone()
    if (not row or row[0]!=evidence['instance_id'] or row[1]!=evidence['boot_id'] or
            not 0<=timestamp-row[2]<=30 or row[3]!=epoch or row[4]!=1 or row[5]!=0):
        raise ValueError("Worker identity/quiescence changed; keep ingress frozen")


def admission(path, action, token=None, *, reviewed=False, restored=False, client=None, enforce_reserve=False, auto=None):
    """Host-only durable admission fence; no public HTTP route invokes it."""
    if not re.fullmatch(r"[0-9a-f]{32}", token or ""):
        raise ValueError("Invalid maintenance epoch")
    if action not in ("begin","seal","release-sealed","release-recovery","release-inplace","local-stop","local-revoke-client"):
        raise ValueError("Unknown admission action")
    # Read-only preflight before possibly consuming the dedicated reserve.
    # Revalidate inside BEGIN IMMEDIATE below as another control actor may
    # win the race after this advisory check. Never intentionally consume
    # reserve for a stale epoch or already sealed business write.
    check=_connect(path, True)
    try:pre=check.execute("SELECT mode,epoch FROM mgmt_admission WHERE id=1").fetchone()
    finally:check.close()
    if not pre or pre[0] not in ("open","freezing","sealed","recovery"):
        raise ValueError("Invalid persisted admission state")
    if action=="begin":
        if pre[0]!="open" and pre!=("freezing",token):raise ValueError("Another admission fence is active")
    elif pre[1]!=token:raise ValueError("Maintenance epoch changed")
    if action in ("local-stop","local-revoke-client") and pre[0]=="sealed":
        raise ValueError("Sealed snapshot rejects all business writes")
    if action=="local-revoke-client" and (not isinstance(client,str) or not client or len(client)>256):
        raise ValueError("Invalid client identity")
    if action=="seal" and pre[0]=="sealed":return
    # Dedicated, physically allocated control space may be consumed to stop
    # or reconcile, never to open the gate to new writes. Raw historical test
    # DBs can lack the optional file; production CLI requires it on release.
    from .control_space import ControlSpace
    ctl=ControlSpace(Path(path),allow_init=False)
    if action in ("local-stop","local-revoke-client","begin"):
        ctl.guard('stoploss')
    elif action=="seal":
        ctl.guard('maintenance')
    elif enforce_reserve or any(p.exists() or p.is_symlink() for p in (ctl.reserve,ctl.spent,ctl.receipt_reserve,ctl.receipt_spent,ctl.stop_inodes,ctl.receipt_inodes)):
        ctl.guard('new')
    conn = _connect(path)
    conn.row_factory=sqlite3.Row
    try:
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            row=conn.execute("SELECT mode,epoch,health_fence,worker_quiescent FROM mgmt_admission WHERE id=1").fetchone()
            if not row or row[0] not in ("open", "freezing", "sealed", "recovery"):
                raise ValueError("Invalid persisted admission state")
            mode,epoch,fence,evidence=row
            from .management import audit, bump, health_stop
            if action=="begin":
                if mode=="freezing" and epoch==token:
                    return  # idempotent after ambiguous response
                if mode!="open":
                    raise ValueError("Another admission fence is active")
                old=conn.execute("SELECT value FROM settings WHERE key='backup_lock'").fetchone()
                if old and json.loads(old[0]):
                    raise ValueError("Legacy maintenance gate still active")
                conn.execute("UPDATE mgmt_admission SET mode='freezing',epoch=?,worker_quiescent='{}' WHERE id=1",(token,))
                audit(conn,"local","maintenance.freeze",token,"freezing")
                return
            if epoch!=token:
                raise ValueError("Maintenance epoch changed")
            if action=="seal":
                if mode=="sealed":return
                if mode!="freezing":raise ValueError("Must freeze before sealing")
                _assert_drained(conn)
                _quiescent(conn,evidence,epoch,int(time.time()))
                conn.execute("UPDATE mgmt_admission SET mode='sealed' WHERE id=1")
                audit(conn,"local","maintenance.seal",token,"sealed")
            elif action=="release-sealed":
                if mode!="sealed" or not reviewed:raise ValueError("Review sealed snapshot before explicit release")
                _assert_drained(conn)
                conn.execute("UPDATE mgmt_admission SET mode='open',worker_quiescent='{}' WHERE id=1")
                audit(conn,"local","maintenance.release",token,"open")
            elif action in ("release-recovery","release-inplace"):
                if mode!="recovery" or not reviewed or (action=="release-recovery" and not restored):
                    raise ValueError("Explicit recovery review and upstream credential confirmation required")
                _assert_drained(conn)
                _quiescent(conn,evidence,epoch,int(time.time()))
                from .recovery_admin import verify_recovery_release,_load_binding,_save_binding,_validate_completion
                if action=="release-inplace":
                    from . import VERSION
                    binding=_load_binding(conn)
                    if (not binding or binding['kind']!='inplace' or not isinstance(auto,dict) or
                            binding.get('auto')!=auto.get('proof') or auto['proof']['release']!=VERSION):
                        raise ValueError("Automatic release requires exact in-place transaction")
                    meta=conn.execute("SELECT hub_image_id,worker_image_id FROM mgmt_meta WHERE id=1").fetchone()
                    w=conn.execute("SELECT release,cli_version,image_id,compatible,inventory FROM mgmt_worker WHERE id=1").fetchone()
                    if (not meta or tuple(meta)!=(auto.get('hub_image'),auto.get('worker_image')) or not w or
                            w['release']!=VERSION or w['image_id']!=meta[1] or w['cli_version']!=auto.get('cli') or not w['compatible']):
                        raise ValueError("Automatic release image/version/CLI proof mismatch")
                    from .management import _reserve_status
                    inventory=json.loads(w['inventory'])
                    reserve=_reserve_status(inventory.get('control_reserve',{}))
                    if reserve['state']!='held':
                        raise ValueError("Automatic release requires physically held Worker control reserve")
                verify_recovery_release(conn,Path(path),epoch)
                if action=='release-inplace':
                    receipt={'hub':auto['hub_image'],'worker':auto['worker_image'],'cli':auto['cli']}
                    _validate_completion(receipt)
                    _save_binding(conn,{**binding,'completion':receipt})
                # This never clears the separate health fence or paused flag.
                conn.execute("UPDATE mgmt_admission SET mode='open',worker_quiescent='{}' WHERE id=1")
                conn.execute("DELETE FROM settings WHERE key='backup_lock'")
                audit(conn,"local","maintenance.release-inplace" if action=="release-inplace" else "maintenance.release-recovery",token,"open", {"hub":auto["hub_image"],"worker":auto["worker_image"],"cli":auto["cli"]} if action=="release-inplace" else None)
            elif action=="local-stop":
                if mode=="sealed":raise ValueError("Sealed snapshot rejects all business writes")
                conn.execute("INSERT INTO settings(key,value) VALUES('paused','true') ON CONFLICT(key) DO UPDATE SET value='true'")
                health_stop(conn,"local_maintenance")
                audit(conn,"local","maintenance.stop",token,"paused")
            elif action=="local-revoke-client":
                if mode=="sealed":raise ValueError("Sealed snapshot rejects all business writes")
                if not isinstance(client,str) or not client or len(client)>256:
                    raise ValueError("Invalid client identity")
                from .admin_auth import revoke_client
                revoke_client(conn,client)
                bump(conn);audit(conn,"local","maintenance.revoke",client,"revoked")
            else:raise ValueError("Unknown admission action")
    finally:conn.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    legacy=("acquire", "release", "unlock-restored")
    modern=("begin", "seal", "release-sealed", "release-recovery", "local-stop", "local-revoke-client")
    parser.add_argument("action", choices=legacy+modern+("protocol", "state"))
    parser.add_argument("token", nargs="?")
    parser.add_argument("--confirm-restored", action="store_true")
    parser.add_argument("--confirm-reviewed", action="store_true")
    parser.add_argument("--client")
    args = parser.parse_args()
    if args.action == "unlock-restored" and not args.confirm_restored:
        parser.error("inspect the isolated restored data first; stop other backup processes")
    try:
        path=os.getenv("HUB_DB", "/data/hub.sqlite3")
        if args.action=="protocol":print(protocol(path))
        elif args.action=="state":
            with _connect(path,True) as conn:
                row=conn.execute("SELECT mode,epoch FROM mgmt_admission WHERE id=1").fetchone()
                if not row:raise ValueError("Missing admission state")
                print(row[0]+" "+row[1])
        elif args.action in legacy:gate(path,args.action,args.token)
        else:admission(path,args.action,args.token,reviewed=args.confirm_reviewed,restored=args.confirm_restored,client=args.client,enforce_reserve=True)
    except (ValueError, TypeError, AttributeError, OSError, sqlite3.Error) as error:
        print("Backup gate failed: "+str(error), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
