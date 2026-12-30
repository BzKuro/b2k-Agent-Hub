"""Supervisor-only coordination between normal slots and deterministic management.
A managed command never enters a normal result reserve or model task.
"""
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import threading
import time
from contextlib import contextmanager
from hub import VERSION
from hub import admin_protocol as P

class DrainGate:
    def __init__(self):
        self.lock=threading.Lock();self.blocked=True;self.active=0
    def set(self,blocked):
        with self.lock:self.blocked=bool(blocked)
    @contextmanager
    def ordinary(self):
        with self.lock:
            allowed=not self.blocked
            if allowed:self.active+=1
        try:yield allowed
        finally:
            if allowed:
                with self.lock:self.active-=1
    def quiet(self):
        with self.lock:return self.blocked and self.active==0

def uid_quiet(uid=10001):
    """The container pid namespace is private. Fail closed on unreadable proc."""
    try:
        for p in Path("/proc").iterdir():
            if not p.name.isdecimal():continue
            try:
                with (p/"status").open() as f:
                    for line in f:
                        if line.startswith("Uid:"):
                            if uid in tuple(map(int,line.split()[1:])):return False
                            break
            except FileNotFoundError:continue
        return True
    except (OSError,ValueError):return False

class Delivery:
    """Root-only durable claim map. Terminal journal receipts are retried until
    the Hub acknowledges; never rerun an old effect after a lost ACK."""
    def __init__(self,manager):
        self.manager=manager;self.root=manager.root/"private"/"delivery"
        self.root.mkdir(mode=0o700,exist_ok=True)
        s=self.root.lstat()
        if not stat.S_ISDIR(s.st_mode) or s.st_uid!=os.geteuid() or stat.S_IMODE(s.st_mode)!=0o700:raise RuntimeError("Invalid management delivery directory")
        lock=manager.root/"private"/"supervisor.lock"
        self.fd=os.open(lock,os.O_CREAT|os.O_RDWR|os.O_CLOEXEC|os.O_NOFOLLOW,0o600)
        t=os.fstat(self.fd)
        if not stat.S_ISREG(t.st_mode) or t.st_uid!=os.geteuid() or t.st_nlink!=1 or stat.S_IMODE(t.st_mode)!=0o600:raise RuntimeError("Unsafe supervisor lock")
        # One lifetime lock across ordinary slots and admin for this volume.
        fcntl.flock(self.fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
        self.sync()
    def sync(self):
        fd=os.open(self.root,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW)
        try:os.fsync(fd)
        finally:os.close(fd)
    def _path(self,oid):
        return self.root/(P.pattern(oid,P.ID,"operation ID")+".json")
    def save(self,claim):
        P.exact_fields(claim,("op_id","claim_id","fingerprint","operation","payload","restore_epoch"))
        p=self._path(claim["op_id"])
        if len(list(self.root.iterdir()))>=128:raise RuntimeError("Management delivery ledger full")
        raw=P.canonical(P.bound(claim,P.ARG_LIMIT,"claim"))
        # A crash before completion leaves a corrupt record: preserve and halt.
        fd=os.open(p,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW|os.O_CLOEXEC,0o600)
        with os.fdopen(fd,"wb") as f:
            f.write(raw);f.flush();os.fsync(f.fileno())
        self.sync()
    def items(self):
        out=[]
        for p in sorted(self.root.iterdir()):
            if not p.name.endswith(".json") or not P.ID.fullmatch(p.stem):raise RuntimeError("Unknown management delivery record")
            s=p.lstat()
            if not stat.S_ISREG(s.st_mode) or s.st_uid!=os.geteuid() or s.st_nlink!=1 or stat.S_IMODE(s.st_mode)!=0o600 or s.st_size>P.ARG_LIMIT:raise RuntimeError("Unsafe management delivery")
            claim=P.strict_json(p.read_bytes())
            P.exact_fields(claim,("op_id","claim_id","fingerprint","operation","payload","restore_epoch"))
            if p.stem!=claim["op_id"] or P.fingerprint(claim["operation"],P.validate_payload(claim["operation"],claim["payload"]))!=claim["fingerprint"]:raise RuntimeError("Management delivery mismatch")
            for k in ("claim_id","restore_epoch"):P.pattern(claim[k],P.ID,k)
            out.append(claim)
        return out
    def remove(self,oid):
        self._path(oid).unlink()
        self.sync()

class Coordinator:
    def __init__(self,manager,outbox,api,observe,cli_version,image_id,halt_reason):
        self.manager=manager;self.outbox=outbox;self.api=api;self.observe=observe;self.cli_version=cli_version
        self.image_id=image_id;self.halt_reason=halt_reason;self.gate=DrainGate();self.delivery=Delivery(manager)
        self.epoch="";self.compatible=False
    def identity(self):
        return {"instance_id":self.manager.instance_id,"boot_id":self.manager.boot_id}
    def body(self,claim):
        return {**self.identity(),**{k:claim[k] for k in ("op_id","claim_id","fingerprint")}}
    def outbox_empty(self):
        with self.outbox.lock:
            return not self.outbox.reserved and not self.outbox.inflight and not self.outbox._records()
    def _confirmed(self,claim,receipt):
        # Compare the underlying receipt, excluding recovery transport epoch.
        return hashlib.sha256(P.canonical({k:v for k,v in receipt.items() if k!="recovery_boot_id"})).hexdigest()
    def _reconcile(self,claim):
        body=self.body(claim);state=self.api("admin/receipt",body)
        # Missing journal after saving claim but before prepare is a provable
        # no-H path only if the Hub confirms no permit was issued.
        try:proof=self.manager.reconcile(claim["op_id"])
        except FileNotFoundError:
            if state["state"] in ("expired_unapplied","cancelled_unapplied","failed_no_effect"):
                self.delivery.remove(claim["op_id"]);return True
            r=self.api("admin/abort",body)
            if r["state"] in P.TERMINAL:self.delivery.remove(claim["op_id"]);return True
            return False
        if proof["outcome"]=="needs_recovery":
            if proof.get("permit_id"):
                self.api("admin/finish",{**body,"receipt":proof})
            return False
        if state["state"] in P.TERMINAL:
            if state.get("receipt_digest"):
                if state["receipt_digest"]!=self._confirmed(claim,proof):raise RuntimeError("Conflicting management receipt")
            elif proof["outcome"]!="failed_no_effect":
                raise RuntimeError("Terminal state without matching Worker receipt")
        elif not proof.get("permit_id"):
            r=self.api("admin/no-effect",{**body,"journal_commitment":proof["journal_commitment"],"before":proof["before"]})
            if r["state"] not in P.TERMINAL:return False
        else:
            r=self.api("admin/finish",{**body,"receipt":proof})
            if r["state"] not in P.TERMINAL or r.get("receipt_digest")!=self._confirmed(claim,proof):return False
        self.manager.acknowledge_reconciliation(claim["op_id"],proof)
        self.delivery.remove(claim["op_id"]);return True
    def _execute(self,claim):
        self.delivery.save(claim)
        self.manager.restore_epoch=claim["restore_epoch"]
        try:
            intent=self.manager.prepare(claim["operation"],claim["payload"],claim["op_id"],claim["fingerprint"])
        except Exception:
            # An interrupted durable prepare is reconciled, never repeated.
            return self._reconcile(claim)
        # A fresh local intent is durable; one and only one H request.
        reply=self.api("admin/begin",{**self.body(claim),"before":intent["before"],"after":intent["after"]})
        if not reply.get("permit"):return self._reconcile(claim)
        permit=reply["permit"]
        proof=self.manager.apply(intent,permit)
        if proof["outcome"]=="needs_recovery":
            self.api("admin/finish",{**self.body(claim),"receipt":proof});return False
        result=self.api("admin/finish",{**self.body(claim),"receipt":proof})
        if result.get("state") in P.TERMINAL and result.get("receipt_digest")==self._confirmed(claim,proof):
            self.manager.acknowledge_reconciliation(claim["op_id"],proof)
            self.delivery.remove(claim["op_id"]);return True
        return False
    def snapshot_plugin(self):
        # Only the supervisor's fixed path is passed to existing -p tasks.
        # This does not assert discovery or invocation in that separate session.
        if not self.compatible:return None
        inv=self.manager.snapshot()
        return str(self.manager.plugin_path) if any(x["enabled"] for x in inv["skills"]) else None
    def loop_once(self):
        snapshot=self.manager.snapshot();claims=self.delivery.items()
        unresolved=bool(snapshot.get("unresolved_count") or claims)
        # The sterile ACP probe has a distinct UID; a detached leftover
        # must remain a protective drain, not overlap an ordinary CLI.
        probe_quiet=uid_quiet(65534)
        local_quiet=self.gate.quiet() and uid_quiet() and probe_quiet and not self.halt_reason()
        reply=self.api("admin/observe",{**self.identity(),"protocol":P.PROTOCOL,"release":VERSION,
            "cli_version":self.cli_version,"image_id":self.image_id,"epoch":self.epoch,
            "quiescent":local_quiet,"ordinary_outbox_empty":self.outbox_empty(),
            "management_unresolved":unresolved,"inventory":snapshot})
        next_epoch=P.pattern(reply["epoch"],P.ID,"gate epoch")
        self.compatible=reply.get("compatible") is True
        self.gate.set(reply.get("drain") is True or unresolved or not probe_quiet or bool(self.halt_reason()))
        if next_epoch!=self.epoch:
            self.epoch=next_epoch
            return
        if not self.gate.quiet():return
        if not uid_quiet() or not uid_quiet(65534) or self.halt_reason():return
        # No ordinary slot holds reserve or HTTP here. Reconcile existing
        # normal outbox outside the local gate lock; never run a normal model.
        if not self.outbox_empty():
            self.outbox.reconcile(self.api)
            return
        if unresolved:
            for claim in claims:
                if not self._reconcile(claim):return
            # A journal with no matching durable claim is uncertain; no effect.
            return
        if reply.get("mode")!="open" or not reply.get("enabled") or not self.compatible:return
        claim=self.api("admin/claim",{**self.identity(),"epoch":self.epoch}).get("operation")
        if claim:self._execute(claim)
    def run(self):
        while True:
            try:self.loop_once()
            except Exception as e:
                self.gate.set(True)
                try:self.observe("管理协调器已保护性停止 · "+type(e).__name__)
                except Exception:pass
            time.sleep(2)
