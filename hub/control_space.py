"""Two independent physical control reserves, never available to ordinary results.
Each group reserves real bytes AND individually allocated filesystem inodes.
No user files or unresolved evidence are removed to free space.
"""
import os
import errno
from pathlib import Path
import stat
import threading

GROUP_BYTES=16*1024*1024
RESERVE_BYTES=2*GROUP_BYTES
INODES_PER_GROUP=32
LOW_BYTES=48*1024*1024
SMALL_BYTES=2*1024*1024
WAL_HIGH=128*1024*1024
class DeferredDelivery(ValueError):
    """Transient storage fence: leave ordinary result in durable Worker outbox."""

class ControlSpace:
    def __init__(self,db,allow_init=False):
        self.db=Path(db);self.root=self.db.parent
        name=self.db.name+".control"
        self.reserve=self.root/(name+"-reserve")
        self.spent=self.root/(name+"-reserve-spent")
        self.receipt_reserve=self.root/(name+"-receipt-reserve")
        self.receipt_spent=self.root/(name+"-receipt-spent")
        self.stop_inodes=self.root/(name+"-stop-inodes")
        self.receipt_inodes=self.root/(name+"-receipt-inodes")
        self.lock=threading.Lock()
        if allow_init:
            # A brand new schema may initialize a group. A partial group is
            # not silently repaired on restart, including crash before marker.
            for group in ("stoploss","admin_reconcile"):
                paths=self._paths(group)
                if not any(p.exists() or p.is_symlink() for p in paths):self._allocate(group)
    def _paths(self,group):
        if group=="stoploss":return self.reserve,self.spent,self.stop_inodes
        if group=="admin_reconcile":return self.receipt_reserve,self.receipt_spent,self.receipt_inodes
        raise ValueError("No control reserve for this writer")
    def _sync(self,path=None):
        fd=os.open(path or self.root,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW)
        try:os.fsync(fd)
        finally:os.close(fd)
    def _regular(self,p,mode=0o600):
        s=p.lstat()
        if not stat.S_ISREG(s.st_mode) or s.st_uid!=os.geteuid() or s.st_nlink!=1 or stat.S_IMODE(s.st_mode)!=mode:
            raise ValueError("Unsafe control reserve")
        return s
    def _inode_paths(self,root,complete=True):
        s=root.lstat()
        if not stat.S_ISDIR(s.st_mode) or s.st_uid!=os.geteuid() or stat.S_IMODE(s.st_mode)!=0o700:raise ValueError("Unsafe control inode group")
        names={f"{i:02d}" for i in range(INODES_PER_GROUP)}
        actual={p.name for p in root.iterdir()}
        if actual-names or complete and actual!=names:raise ValueError("Unexpected control inode group")
        ids=set();paths=[]
        for n in sorted(actual):
            p=root/n;st=self._regular(p)
            if st.st_size!=0 or (st.st_dev,st.st_ino) in ids:raise ValueError("Unsafe control inode reserve")
            ids.add((st.st_dev,st.st_ino));paths.append(p)
        return paths
    def group_valid(self,group):
        reserve,spent,inodes=self._paths(group)
        try:
            if spent.exists() or spent.is_symlink():return False
            s=self._regular(reserve)
            return s.st_size==GROUP_BYTES and s.st_blocks*512>=GROUP_BYTES and len(self._inode_paths(inodes))==INODES_PER_GROUP
        except (OSError,ValueError):return False
    def valid(self):
        return all(self.group_valid(g) for g in ("stoploss","admin_reconcile"))
    def _allocate_file(self,reserve):
        fd=os.open(reserve,os.O_CREAT|os.O_EXCL|os.O_WRONLY|os.O_NOFOLLOW|os.O_CLOEXEC,0o600)
        try:
            os.fchmod(fd,0o600);os.posix_fallocate(fd,0,GROUP_BYTES);os.fsync(fd)
            s=os.fstat(fd)
            if s.st_size!=GROUP_BYTES or s.st_blocks*512<GROUP_BYTES:raise OSError("Reserve not physically allocated")
        finally:os.close(fd)
    def _make_inodes(self,inodes,existing=False):
        if not existing:
            inodes.mkdir(mode=0o700)
            # Only newly-created directory is normalized. Existing unknown
            # directory is rejected, never chmod-ed to conceal drift.
            inodes.chmod(0o700)
        self._inode_paths(inodes,complete=False)
        for i in range(INODES_PER_GROUP):
            p=inodes/f"{i:02d}"
            if p.exists():continue
            fd=os.open(p,os.O_CREAT|os.O_EXCL|os.O_WRONLY|os.O_NOFOLLOW|os.O_CLOEXEC,0o600)
            try:os.fchmod(fd,0o600);os.fsync(fd)
            finally:os.close(fd)
        self._inode_paths(inodes);self._sync(inodes)
    def _allocate(self,group):
        reserve,spent,inodes=self._paths(group)
        try:
            self._allocate_file(reserve);self._make_inodes(inodes);self._sync()
            return self.group_valid(group)
        except (OSError,ValueError,AttributeError):
            # Do not destroy a partial, uncertain or tampered group. Fail
            # closed; explicit reviewed cold maintenance inspects/re-arms.
            return False
    def _spent_marker(self,spent):
        # This dedicated, zero-byte O_EXCL marker records the spent state.
        # No block allocation is needed when the filesystem has zero bytes.
        # The exact path lives in the trusted Hub-only volume.
        if self._regular(spent).st_size!=0:raise ValueError("Uncertain control reserve marker")
    def _mark_spent(self,spent):
        try:fd=os.open(spent,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW|os.O_CLOEXEC,0o600)
        except FileExistsError:self._spent_marker(spent);return
        try:os.fchmod(fd,0o600);os.fsync(fd)
        finally:os.close(fd)
        self._sync()
    def release(self,group="stoploss"):
        with self.lock:
            if not self.group_valid(group):return False
            reserve,spent,inodes=self._paths(group)
            inode_files=self._inode_paths(inodes)
            # If marker allocation fails due to zero inodes/bytes, free ONLY
            # our exact verified reserve inodes and bytes then persist marker.
            # Any partial deletion makes group_valid false across restart.
            try:self._mark_spent(spent)
            except OSError as exc:
                # Only a true capacity failure justifies releasing this
                # verified group's files before retrying the marker write.
                if exc.errno not in (errno.ENOSPC,errno.EDQUOT):raise
            for p in inode_files:
                self._regular(p);p.unlink()
            self._sync(inodes)
            self._regular(reserve);reserve.unlink();self._sync()
            try:self._mark_spent(spent)
            except OSError:raise ValueError("Control reserve released; marker durability unknown")
            return True
    def available(self):
        q=os.statvfs(self.root)
        return q.f_bavail*q.f_frsize, q.f_favail if q.f_files else 2**63-1
    def pressure(self):
        free,inodes=self.available()
        wal=self.db.with_name(self.db.name+"-wal")
        try:walsize=wal.stat().st_size
        except FileNotFoundError:walsize=0
        return free,inodes,walsize
    def _new_write_reason(self,free,inodes,walsize):
        if not self.valid():return "storage_reserve"
        if free<LOW_BYTES or inodes<64:return "storage_space"
        if walsize>WAL_HIGH:return "storage_wal"
        return ""
    def claim_blocked_reason(self):
        # Read-only observation: never release/re-arm reserve or acquire a
        # database writer lock. An unreadable observation is not proof of space.
        try:return self._new_write_reason(*self.pressure())
        except (OSError,ValueError):return "storage_unknown"
    def guard(self,kind):
        free,inodes,walsize=self.pressure()
        if kind in ("stoploss_check","admin_reconcile_check"):return
        if kind in ("stoploss","admin_reconcile"):
            if free<LOW_BYTES or inodes<64:self.release(kind)
            # Probe physical availability again; SQLite will rollback on
            # absolute I/O failure. Never release the other independent group.
            return
        if kind=="delivery":
            # Ordinary large result, including PR reservation and finish,
            # may not use either control reserve. Transient 503 preserves outbox.
            if self._new_write_reason(free,inodes,walsize):raise DeferredDelivery("Ordinary delivery deferred: control storage reserve or low space")
            return
        if kind in ("recovery_observe","sweep","heartbeat","maintenance"):
            # Small observation/heartbeat/cleanup never releases control
            # space, and avoids complete starvation when reserve was spent.
            if free>=SMALL_BYTES and inodes>=8 and walsize<=WAL_HIGH:return
            raise ValueError("Insufficient ordinary control free space")
        if self._new_write_reason(free,inodes,walsize):raise ValueError("Control storage reserve or free-space limit; new writes stopped")
    def status(self):
        try:free,inodes=self.available()
        except OSError:free=inodes=None
        groups={}
        for g in ("stoploss","admin_reconcile"):
            ok=self.group_valid(g)
            groups[g]={"allocated":ok,"reserved_bytes":GROUP_BYTES if ok else 0,"reserved_inodes":INODES_PER_GROUP if ok else 0}
        return {"allocated":all(x["allocated"] for x in groups.values()),
            "reserved_bytes":sum(x["reserved_bytes"] for x in groups.values()),
            "reserved_inodes":sum(x["reserved_inodes"] for x in groups.values()),"groups":groups,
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
    for group in ("stoploss","admin_reconcile"):
        reserve,spent,inodes=ctl._paths(group)
        if ctl.group_valid(group):continue
        # Never guess at an unknown partial state. A valid spent marker proves
        # the dedicated group may be reconstructed after cold review.
        ctl._spent_marker(spent)
        if reserve.exists() or reserve.is_symlink():
            info=ctl._regular(reserve)
            if info.st_size!=GROUP_BYTES or info.st_blocks*512<GROUP_BYTES:raise ValueError("Existing reserve invalid")
        else:ctl._allocate_file(reserve)
        ctl._make_inodes(inodes,existing=inodes.exists())
        info=ctl._regular(reserve);ctl._inode_paths(inodes)
        if info.st_blocks*512<GROUP_BYTES:raise ValueError("Physical reserve verification failed")
        spent.unlink();ctl._sync()
        if not ctl.group_valid(group):raise ValueError("Control reserve not rearmed")
    if not ctl.valid():raise ValueError("Control reserves not rearmed")

if __name__=="__main__":
    import argparse
    p=argparse.ArgumentParser(description=__doc__);p.add_argument("db")
    p.add_argument("--rearm-offline",action="store_true");p.add_argument("--confirm-reviewed",action="store_true")
    a=p.parse_args()
    if not a.rearm_offline or not a.confirm_reviewed:raise SystemExit("Cold/offline reviewed maintenance required")
    rearm_offline(a.db);print("Physical Hub byte and inode control reserves verified")
