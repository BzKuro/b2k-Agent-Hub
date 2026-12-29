"""Bounded supervisor-only durable result delivery; never executes a model."""
import hashlib
import json
import os
from pathlib import Path
import tempfile
import threading
from contextlib import contextmanager

MAX_PAYLOAD=48*1024*1024
MAX_OUTBOX=256*1024*1024
MAX_RECORDS=16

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
        # A crash before rename may leave a partial record; never silently delete it.
        for path in sorted(self.root.glob(".write-*")):
            if not path.name.endswith(".unresolved"):path.rename(path.with_name(path.name+".unresolved"))
        self._sync_dir()

    def _sync_dir(self):
        fd=os.open(self.root,os.O_RDONLY)
        try:os.fsync(fd)
        finally:os.close(fd)

    def _records(self):
        return list(self.root.glob("*.pending"))+list(self.root.glob("*.unresolved"))

    def info(self):
        with self.lock:
            pending=len(list(self.root.glob("*.pending")))
            unresolved=len(list(self.root.glob("*.unresolved")))
        return f"ready; result outbox pending={pending}, unresolved={unresolved}"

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
        with self.lock:
            if target.exists() or (self.root/(task_id+".unresolved")).exists():
                raise RuntimeError("Result already exists")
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
                tmp.rename(target)
                self._sync_dir()
                return target
            except BaseException:
                # Preserve bounded but incomplete data for explicit diagnosis.
                if tmp.exists():
                    tmp.rename(tmp.with_name(tmp.name+".unresolved"))
                    self._sync_dir()
                raise

    def reconcile(self, api, preferred=None):
        """Try independent pending records without blocking another slot's lease."""
        with self.lock:
            paths=sorted(self.root.glob("*.pending"),key=lambda p:(p.stem!=preferred,p.name))
        failure=None
        for path in paths:
            with self.lock:
                if path in self.inflight or not path.exists():continue
                self.inflight.add(path)
            try:
                if path.stat().st_size>MAX_PAYLOAD or path.is_symlink():raise RuntimeError("Invalid outbox record")
                # Exact canonical bytes on disk, immutable until acknowledged.
                raw=path.read_bytes()
                body=json.loads(raw)
                identity={k:body[k] for k in ("id","lease","worker")}
                receipt={**identity,"payload_hash":hashlib.sha256(raw).hexdigest()}
                del raw
                result=api("receipt",receipt)
                state=result.get("state")
                if state=="pending":
                    # A result can be large; renew only a currently valid running
                    # lease immediately before the upload. This is NOT a re-claim.
                    api("heartbeat",identity)
                    result=api("finish",body)
                    state=result.get("state")
                if state=="acknowledged":
                    with self.lock:
                        path.unlink()
                        self._sync_dir()
                elif state in ("stale","conflict"):
                    # A stale lease may never resurrect or overwrite a terminal task.
                    print("Result requires manual reconciliation",body["id"],state,flush=True)
                    with self.lock:
                        path.rename(path.with_suffix(".unresolved"))
                        self._sync_dir()
                # In-flight publication: poll its receipt, never resend publication.
            except Exception as exc:
                failure=exc
            finally:
                with self.lock:self.inflight.discard(path)
        if failure is not None:raise failure
        with self.lock:return not any(self.root.glob("*.pending"))
