"""Bounded supervisor-only durable result delivery; never executes a model."""
import hashlib
import json
import os
from pathlib import Path
import tempfile
import threading
import time
from urllib.error import HTTPError
from contextlib import contextmanager
from hub.result_wire import large_result
from datetime import datetime, timedelta, timezone

MAX_PAYLOAD=48*1024*1024
MAX_OUTBOX=256*1024*1024
MAX_RECORDS=16
# A temporary server error must not keep a rejected job alive indefinitely.
RENEW_SECONDS=60
PERMANENT_ERRORS={400, 413, 422}
LOCAL_TIME=timezone(timedelta(hours=8))

class Outbox:
    def __init__(self, root, max_bytes=MAX_OUTBOX, max_records=MAX_RECORDS):
        self.root=Path(root)
        self.root.mkdir(mode=0o700,parents=True,exist_ok=True)
        if self.root.is_symlink() or self.root.stat().st_uid!=os.geteuid():
            raise RuntimeError("Unsafe result outbox ownership")
        self.root.chmod(0o700)
        self.max_bytes=max_bytes
        self.max_records=max_records
        self.lock=threading.Lock()
        self.inflight=set()
        self.reserved=0
        self.last_failure=""
        self.last_retry=0
        self.attempted=set()
        # A crash before rename may leave a partial record; never silently delete it.
        for path in sorted(self.root.glob(".write-*")):
            if not path.name.endswith(".unresolved"):path.rename(path.with_name(path.name+".unresolved"))
        self._sync_dir()

    def _sync_dir(self):
        fd=os.open(self.root,os.O_RDONLY)
        try:os.fsync(fd)
        finally:os.close(fd)

    def _guard(self,path):
        return self.root/(path.stem+".guard")

    def _guarded(self,path):
        # Explicit lstat: only absence permits sending. An I/O or permission
        # error cannot be mistaken for a missing guard.
        try:self._guard(path).lstat()
        except FileNotFoundError:return False
        return True

    def _sendable(self):
        return [p for p in self.root.glob("*.pending") if not self._guarded(p)]

    def _records(self):
        records=list(self.root.glob("*.pending"))+list(self.root.glob("*.unresolved"))
        ids={p.stem for p in records}
        # Count an orphan guard as a retained unresolved record too, but do not
        # double-count a pending/quarantined payload and its own marker.
        return records+[p for p in self.root.glob("*.guard") if p.stem not in ids]

    def info(self):
        with self.lock:
            records=self._records()
            pending=sum(p.suffix==".pending" and not self._guarded(p) for p in records)
            size=sum(p.stat().st_size for p in records)
            summary=(f"待回传 {pending} · 待核对 {len(records)-pending} · "
                     f"占用 {size:,} B / {self.max_bytes//1048576} MiB")
            if self.last_failure:
                summary+=" · 最近异常 "+self.last_failure
            if self.last_retry:
                summary+=" · 最近重试 "+datetime.fromtimestamp(self.last_retry,LOCAL_TIME).strftime("%m-%d %H:%M:%S")
            return summary

    def _isolate(self, path, reason):
        # Preserve the only copy for inspection. Do not send CLI output or
        # HTTP response text to the dashboard, even if it looks diagnostic.
        with self.lock:
            self.last_failure=reason
            target=path.with_suffix(".unresolved")
            if target.exists():
                raise RuntimeError("Conflicting outbox records")
            path.rename(target)
            self._sync_dir()
        print("Result requires manual reconciliation",path.stem,reason,flush=True)

    @staticmethod
    def _read(path):
        if path.is_symlink() or not path.is_file() or path.stat().st_size>MAX_PAYLOAD:
            raise ValueError("Invalid outbox record")
        raw=path.read_bytes()
        digest=hashlib.sha256(raw).hexdigest()
        text=raw.decode(json.detect_encoding(raw),"surrogatepass")
        del raw
        body=json.loads(text)
        del text
        if (not isinstance(body,dict) or body.get("id")!=path.stem or
                not all(isinstance(body.get(k),str) and body[k] for k in ("worker","lease"))):
            raise ValueError("Invalid result identity")
        return body,digest

    @contextmanager
    def reserve(self):
        # Reserve room for a worst-case result before permitting any new claim.
        with self.lock:
            records=self._records()
            ok=(len(records)+self.reserved < self.max_records and
                sum(p.stat().st_size for p in records)+(self.reserved+1)*MAX_PAYLOAD<=self.max_bytes)
            if ok:self.reserved+=1
        try:yield ok
        finally:
            if ok:
                with self.lock:self.reserved-=1

    def save(self, payload):
        task_id=payload.get("id","")
        if not isinstance(task_id,str) or len(task_id)!=32 or any(x not in "0123456789abcdef" for x in task_id):
            raise ValueError("Invalid result ID")
        target=self.root/(task_id+".pending")
        guard=self._guard(target)
        with self.lock:
            if target.exists() or (self.root/(task_id+".unresolved")).exists() or self._guarded(target):
                raise RuntimeError("Result already exists or requires reconciliation")
            fd, name=tempfile.mkstemp(prefix=".write-",dir=self.root)
            tmp=Path(name)
            try:
                length=0
                with os.fdopen(fd,"wb") as stream:
                    for part in json.JSONEncoder(sort_keys=True,ensure_ascii=True,separators=(",",":"),allow_nan=False).iterencode(payload):
                        raw=part.encode("ascii")
                        length+=len(raw)
                        if length>MAX_PAYLOAD:raise ValueError("Result exceeds delivery bound")
                        stream.write(raw)
                    stream.flush()
                    os.fsync(stream.fileno())
                if (sum(p.stat().st_size for p in self._records())+length>self.max_bytes or
                    len(self._records())>=self.max_records):
                    raise RuntimeError("Result outbox full")
                # Persist an exclusive guard BEFORE making a pending record
                # visible to other slots or a later process. No failure before
                # confirmation can leave a sendable, unguarded pending record.
                guard_fd=os.open(guard,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
                try:os.fsync(guard_fd)
                finally:os.close(guard_fd)
                self._sync_dir()
                tmp.rename(target)
                self._sync_dir()
                # The payload is now durable. Guard removal is the atomic
                # sendability transition. A crash that restores the marker
                # merely conservatively retains an already-confirmed result.
                guard.unlink()
                self._sync_dir()
                return target
            except BaseException:
                # Preserve incomplete or unconfirmed data for inspection, even
                # when rename succeeded but the directory fsync failed. Never
                # leave a known unconfirmed record eligible for automatic send.
                try:
                    uncertain=tmp if tmp.exists() else target
                    if uncertain.exists():
                        isolated=uncertain.with_suffix(".unresolved") if uncertain==target else uncertain.with_name(uncertain.name+".unresolved")
                        uncertain.rename(isolated)
                        self._sync_dir()
                except OSError:
                    # A broken filesystem must not mask the original save
                    # failure. The supervisor hard-stops; retain either path.
                    pass
                raise

    def reconcile(self, api, preferred=None):
        """Try independent pending records without blocking another slot's lease."""
        with self.lock:
            paths=sorted(self._sendable(),key=lambda p:(p.stem!=preferred,p.name))
        failure=None
        for path in paths:
            with self.lock:
                if path in self.inflight or not path.exists() or self._guarded(path):continue
                self.inflight.add(path)
                if path in self.attempted:
                    self.last_retry=time.time()
                self.attempted.add(path)
            try:
                try:
                    body,digest=self._read(path)
                except (ValueError,RecursionError):
                    self._isolate(path,"本地记录损坏")
                    continue
                identity={k:body[k] for k in ("id","lease","worker")}
                try:
                    receipt=api("receipt",{**identity,"payload_hash":digest})
                    state=receipt["state"]
                except HTTPError as exc:
                    if exc.code not in PERMANENT_ERRORS:
                        raise
                    self._isolate(path,f"回执请求被拒 HTTP {exc.code}")
                    continue
                if state=="pending":
                    # Use the original durable record time across restarts. After
                    # this window keep checking receipts but let the lease expire.
                    age=time.time()-path.stat().st_mtime
                    if 0<=age<RENEW_SECONDS:
                        api("heartbeat",identity)
                    try:
                        # The old Hub's wildcard JSON route may return 400
                        # for unknown binary actions; never speculate support.
                        action="finish-v2" if receipt.get("result_wire")==2 and large_result(body) else "finish"
                        receipt=api(action,body)
                        state=receipt["state"]
                    except HTTPError as exc:
                        if exc.code not in PERMANENT_ERRORS:
                            raise
                        self._isolate(path,f"Hub 拒收 HTTP {exc.code}")
                        continue
                if state=="acknowledged":
                    # A terminal receipt does not guarantee successful publication.
                    # Inspect both first and replayed receipts. The optional review
                    # patch may have been omitted because the output quota was full.
                    if body.get("changes") and (receipt.get("status")!="succeeded" or not receipt.get("pr_url")):
                        self._isolate(path,"项目未确认发布，已保留代码改动")
                        continue
                    with self.lock:
                        path.unlink()
                        self._sync_dir()
                elif state in ("stale","conflict"):
                    self._isolate(path,"租约过期" if state=="stale" else "回执冲突")
                elif state!="publishing":
                    raise ValueError("Unknown receipt state")
                # Publication in progress: poll only, never publish again.
            except Exception as exc:
                with self.lock:
                    self.last_failure=(f"HTTP {exc.code}" if isinstance(exc,HTTPError)
                                       else type(exc).__name__[:40])
                failure=exc
            finally:
                with self.lock:
                    self.inflight.discard(path)
                    if not path.exists():
                        self.attempted.discard(path)
        if failure is not None:raise failure
        with self.lock:return not self._sendable()
