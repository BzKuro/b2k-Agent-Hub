"""Physical, dedicated control-write reserve; never deletes user records.
A reserve is consumed only to permit critical receipt/stoploss writes.
After consumption, new work remains refused until an explicit cold re-arm.
"""
import os
from pathlib import Path
import stat
import threading

RESERVE_BYTES=32*1024*1024
LOW_BYTES=48*1024*1024
WAL_HIGH=128*1024*1024
class ControlSpace:
    def __init__(self,db,allow_init=False):
        self.db=Path(db);self.root=self.db.parent
        self.reserve=self.root/(self.db.name+".control-reserve")
        self.spent=self.root/(self.db.name+".control-reserve-spent")
        self.lock=threading.Lock()
        # An existing missing/spent reserve never gets silently restored after
        # a low-space emergency. A fresh installation may initialize it.
        if allow_init and not self.spent.exists() and not self.spent.is_symlink() and not self.reserve.exists() and not self.reserve.is_symlink():
            self.allocate()
    def _sync(self):
        fd=os.open(self.root,os.O_RDONLY|os.O_DIRECTORY)
        try:os.fsync(fd)
        finally:os.close(fd)
    def _regular(self,p,mode=0o600):
        s=p.lstat()
        if not stat.S_ISREG(s.st_mode) or s.st_uid!=os.geteuid() or s.st_nlink!=1 or stat.S_IMODE(s.st_mode)!=mode:
            raise ValueError("Unsafe control reserve")
        return s
    def valid(self):
        try:
            if self.spent.exists() or self.spent.is_symlink():return False
            s=self._regular(self.reserve)
            return s.st_size==RESERVE_BYTES and s.st_blocks*512>=RESERVE_BYTES
        except (OSError,ValueError):return False
    def allocate(self):
        # O_EXCL ensures another process cannot overwrite an existing object.
        try:
            fd=os.open(self.reserve,os.O_CREAT|os.O_EXCL|os.O_WRONLY|os.O_NOFOLLOW|os.O_CLOEXEC,0o600)
        except FileExistsError:return self.valid()
        except OSError:return False
        made=False
        try:
            os.fchmod(fd,0o600)
            os.posix_fallocate(fd,0,RESERVE_BYTES)
            os.fsync(fd)
            s=os.fstat(fd)
            if s.st_size!=RESERVE_BYTES or s.st_blocks*512<RESERVE_BYTES:raise OSError("Reserve not physically allocated")
            made=True
        except (OSError,AttributeError):
            made=False
        finally:os.close(fd)
        if not made:
            # Only this newly created reserve, never arbitrary data.
            try:self.reserve.unlink();self._mark_spent()
            except OSError:pass
            return False
        self._sync();return True
    def _mark_spent(self):
        try:fd=os.open(self.spent,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW|os.O_CLOEXEC,0o600)
        except FileExistsError:
            self._regular(self.spent);return
        try:os.write(fd,b"control-space-spent\n");os.fsync(fd)
        finally:os.close(fd)
        self._sync()
    def release(self):
        with self.lock:
            if not self.valid():return False
            # Persist stop marker before removing dedicated physical reserve
            # when possible. At ENOSPC, unlink first, fsync, then marker; a
            # failed marker must not permit silent re-arm in this process.
            try:self._mark_spent()
            except OSError:pass
            self._regular(self.reserve)
            self.reserve.unlink();self._sync()
            try:self._mark_spent()
            except OSError:raise ValueError("Control reserve released; marker durability unknown")
            return True
    def available(self):
        q=os.statvfs(self.root)
        return q.f_bavail*q.f_frsize, q.f_favail if q.f_files else 2**63-1
    def guard(self,kind):
        free,inodes=self.available()
        wal=self.db.with_name(self.db.name+"-wal")
        try:walsize=wal.stat().st_size
        except FileNotFoundError:walsize=0
        critical=kind in ("stoploss","reconcile")
        if not self.valid() or free<LOW_BYTES or inodes<64 or walsize>WAL_HIGH:
            if critical:
                if free<LOW_BYTES or inodes<64:
                    # Only the dedicated reserve is released; no arbitrary
                    # filesystem cleanup. If I/O fails, caller cannot report success.
                    self.release()
                return
            # Small authenticated status/observation must not consume the
            # reserve; still allow when enough actual space is available.
            if kind in ("recovery_observe","sweep") and free>=LOW_BYTES and inodes>=64:return
            raise ValueError("Control storage reserve or free-space limit; new writes stopped")
    def status(self):
        try:free,inodes=self.available()
        except OSError:free=inodes=None
        return {"allocated":self.valid(),"reserved_bytes":RESERVE_BYTES if self.valid() else 0,
                "free_bytes":free,"free_inodes":inodes}


def rearm_offline(db):
    import sqlite3
    path=Path(db)
    if not path.is_absolute() or not path.is_file() or path.is_symlink():raise ValueError("Trusted absolute DB path required")
    with sqlite3.connect(path) as c:
        from .maintenance import _assert_drained
        _assert_drained(c)
        row=c.execute("SELECT mode FROM mgmt_admission WHERE id=1").fetchone()
        if not row or row[0] not in ("sealed","recovery","freezing"):raise ValueError("Cold maintenance fence required")
    ctl=ControlSpace(path)
    if not ctl.reserve.exists() and not ctl.reserve.is_symlink():
        if not ctl.allocate():raise ValueError("Physical reserve allocation failed")
    info=ctl._regular(ctl.reserve)
    if info.st_size!=RESERVE_BYTES or info.st_blocks*512<RESERVE_BYTES:raise ValueError("Existing reserve invalid")
    if ctl.spent.exists() or ctl.spent.is_symlink():
        ctl._regular(ctl.spent);ctl.spent.unlink();ctl._sync()
    if not ctl.valid():raise ValueError("Control reserve not rearmed")

if __name__=="__main__":
    import argparse
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("db");p.add_argument("--rearm-offline",action="store_true")
    p.add_argument("--confirm-reviewed",action="store_true")
    a=p.parse_args()
    if not a.rearm_offline or not a.confirm_reviewed:raise SystemExit("Cold/offline reviewed maintenance required")
    rearm_offline(a.db);print("Physical Hub control reserve verified")
