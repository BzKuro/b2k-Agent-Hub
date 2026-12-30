"""Root-supervisor-only persistent Skill state. No paths or bytes accepted from clients.

The current link is the sole activation point. A durable intent/consumed permit
precedes any switch. Recovery only observes existing evidence; it never applies
an old permit. All private state is under the worker-exclusive volume.
"""
import contextlib
import errno
import fcntl
import hashlib
import json
import os
import re
import secrets
import stat
import threading
import time
from pathlib import Path

from hub.admin_protocol import (ID, SHA, SKILLS, canonical, fingerprint as protocol_fingerprint,
                                strict_json, validate_payload, snapshot_ref, exact_fields, pattern,
                                bound, RESULT_LIMIT)
from hub.options import clean_catalog

MANIFEST_SHA256 = "b1284f26639c502c58c1ffe3303f1b1e099a87a9e28c00f7e8da3e626cd22d93"
BUNDLE_DIGEST = "e27c15c830309eb2cf1a04ed5f8e76dc6efa47ea1822df43c589a2b8a3c5e274"
PLUGIN_PATH = ".codebuddy-plugin/plugin.json"
PACKAGE_ROOT = Path(__file__).with_name("managed_skills")
MAX_FILE = 256 * 1024
MAX_PACKAGE = 1024 * 1024
MAX_VOLUME = 32 * 1024 * 1024
RESERVED = 256 * 1024
CONTROL_RESERVE = ".control-reserve"
CONTROL_STATE = ".control-reserve-state.json"
CONTROL_INODES_DIR = "control-inodes"
CONTROL_INODES = 32
INODE_NAMES = tuple(f"{i:02d}" for i in range(CONTROL_INODES))
CONTROL_BYTES = 8 * 1024 * 1024
MIN_FREE_BYTES = 2 * 1024 * 1024
MIN_FREE_INODES = 32
SPACE_ERRNOS = {errno.ENOSPC, errno.EDQUOT}
ALLOC_UNAVAILABLE = SPACE_ERRNOS | {errno.EOPNOTSUPP, errno.ENOSYS, errno.EINVAL}
MAX_RECORDS = 4096
MAX_JSON = 128 * 1024
INTENT_TTL = 120
PERMIT_TTL = 60
CLI_VERSION = "2.192.0"
SKILL_WRITES = {"skills.install","skills.update","skills.disable","skills.remove","skills.rollback"}
READS = {"skills.list","skills.verify","storage.inspect","models.refresh"}
OPERATIONS = SKILL_WRITES | READS | {"cache.cleanup"}
DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
FILE_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
OUTCOMES = {"committed_confirmed","failed_no_effect","rolled_back_confirmed","needs_recovery"}

class AdminFault(RuntimeError):
    """Fixed safe diagnostic code, never raw paths or CLI output."""

class RecordSpaceError(OSError):
    """Space failure with proof of whether the old record stayed untouched."""
    def __init__(self,error,safe_retry=False):
        super().__init__(error.errno,"managed_record_space")
        self.safe_retry=bool(safe_retry)

def require(ok, code):
    if not ok:
        raise AdminFault(code)

def sha(raw):
    return hashlib.sha256(raw).hexdigest()

def commitment(value):
    return sha(canonical(value))

def is_hex(value, regex):
    return isinstance(value,str) and bool(regex.fullmatch(value))

def require_hex(value, regex, code):
    require(is_hex(value,regex),code)
    return value

def _mode(st):
    return stat.S_IMODE(st.st_mode)

def _owned(st, owner):
    return st.st_uid == owner and st.st_gid == os.getegid()

def _opened_dir(path, owner, mode=None):
    fd = os.open(path, DIR_FLAGS)
    try:
        s = os.fstat(fd)
        require(stat.S_ISDIR(s.st_mode) and s.st_uid == owner and not _mode(s)&0o022,
                "managed_directory_untrusted")
        if mode is not None:
            require(_owned(s,owner) and _mode(s)==mode,"managed_directory_permissions")
        return fd
    except BaseException:
        os.close(fd)
        raise

def _child(parent, name, owner, mode=None, create=False):
    require("/" not in name and name not in ("",".",".."),"managed_name_invalid")
    try:
        fd=os.open(name,DIR_FLAGS,dir_fd=parent)
    except FileNotFoundError:
        if not create: raise
        os.mkdir(name,mode=mode,dir_fd=parent)
        fd=os.open(name,DIR_FLAGS,dir_fd=parent)
        os.fchmod(fd,mode)
        os.fsync(fd);os.fsync(parent)
    try:
        s=os.fstat(fd)
        require(s.st_uid==owner and not _mode(s)&0o022,"managed_directory_untrusted")
        if mode is not None:
            require(_owned(s,owner) and _mode(s)==mode,"managed_directory_permissions")
        return fd
    except BaseException:
        os.close(fd);raise

def _read(parent,name,owner,maximum,mode=None):
    fd=os.open(name,FILE_FLAGS,dir_fd=parent)
    try:
        s=os.fstat(fd)
        require(stat.S_ISREG(s.st_mode) and s.st_nlink==1 and s.st_uid==owner,
                "managed_file_untrusted")
        require(not (_mode(s)&0o133),"managed_file_permissions") # no executes, group/world writes
        if mode is not None:
            require(_owned(s,owner) and _mode(s)==mode,"managed_file_permissions")
        require(0<=s.st_size<=maximum,"managed_file_size")
        with os.fdopen(os.dup(fd),"rb") as f:
            data=f.read(maximum+1)
        require(len(data)==s.st_size and len(data)<=maximum,"managed_file_changed")
        return data
    finally: os.close(fd)

def _write_new(parent,name,raw,mode=0o600):
    fd=os.open(name,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW|os.O_CLOEXEC,
               mode,dir_fd=parent)
    try:
        os.fchmod(fd,mode)
        with os.fdopen(os.dup(fd),"wb") as f:
            f.write(raw);f.flush();os.fsync(f.fileno())
    finally:os.close(fd)

def _write_json(parent,name,value,owner,create=False):
    raw=canonical(value)+b"\n"
    require(len(raw)<=MAX_JSON,"managed_record_limit")
    if create:
        # No replacement of an existing operation/generation ID.
        try:
            os.stat(name,dir_fd=parent,follow_symlinks=False)
        except FileNotFoundError:pass
        else:raise AdminFault("managed_record_exists")
    else:
        _read(parent,name,owner,MAX_JSON,0o600)
    temp=".write-"+secrets.token_hex(16)
    try:
        _write_new(parent,temp,raw)
    except OSError as exc:
        if exc.errno not in SPACE_ERRNOS:raise
        # This temporary name was freshly generated inside a locked root-only
        # directory. No target rename occurred; only this exact incomplete
        # temporary (if created) may be removed. Never touch the old record.
        safe_retry=False
        try:
            try:st=os.stat(temp,dir_fd=parent,follow_symlinks=False)
            except FileNotFoundError:pass
            else:
                require(stat.S_ISREG(st.st_mode) and st.st_nlink==1 and _owned(st,owner)
                        and _mode(st)==0o600,"managed_record_temp_invalid")
                os.unlink(temp,dir_fd=parent)
            os.fsync(parent)
            safe_retry=True
        except (OSError,AdminFault):pass
        raise RecordSpaceError(exc,safe_retry) from None
    # Once rename has been attempted, its result/durability may be uncertain.
    # Do not retry a control record by assuming a missing ACK means no effect.
    try:
        os.replace(temp,name,src_dir_fd=parent,dst_dir_fd=parent)
        os.fsync(parent)
    except OSError as exc:
        if exc.errno in SPACE_ERRNOS:raise RecordSpaceError(exc,False) from None
        raise

def _read_json(parent,name,owner):
    return strict_json(_read(parent,name,owner,MAX_JSON,0o600))

def _directories(files):
    dirs=set()
    for name in files:
        require(re.fullmatch(r"[A-Za-z0-9._/-]{1,200}",name) is not None,
                "managed_name_invalid")
        parts=name.split("/")
        require(1<=len(parts)<=5 and all(p not in ("",".","..") for p in parts),
                "managed_name_invalid")
        dirs.update("/".join(parts[:i]) for i in range(1,len(parts)))
    return dirs

def _tree_bytes(fd,files,owner,readonly=False):
    """Walk only the fixed whitelist, reject extra entries/links/devices."""
    allowed_dirs=_directories(files)
    collected={}
    def walk(parent,prefix=""):
        expected={x.rsplit("/",1)[-1] for x in files.keys()|allowed_dirs
                  if x.rpartition("/")[0]==prefix}
        names=os.listdir(parent)
        require(len(names)<=32 and set(names)==expected,"managed_tree_mismatch")
        for name in sorted(names):
            rel=prefix+"/"+name if prefix else name
            if rel in allowed_dirs:
                child=_child(parent,name,owner,0o555 if readonly else None)
                try:walk(child,rel)
                finally: os.close(child)
            else:
                meta=files[rel]
                raw=_read(parent,name,owner,MAX_FILE,0o444 if readonly else None)
                require(len(raw)==meta["bytes"] and sha(raw)==meta["sha256"],
                        "managed_bytes_mismatch")
                raw.decode("utf-8","strict") # no binary input accepted
                collected[rel]=raw
    walk(fd)
    require(len(collected)==len(files) and sum(map(len,collected.values()))<=MAX_PACKAGE,
            "managed_package_limit")
    return collected

def load_package(package_root, owner=None):
    """Fixed digest of reviewed manifest plus exact whole-tree whitelist."""
    owner=os.geteuid() if owner is None else owner
    fd=_opened_dir(package_root,owner)
    try:
        raw=_read(fd,"manifest.json",owner,MAX_FILE)
        require(sha(raw)==MANIFEST_SHA256,"managed_manifest_mismatch")
        manifest=strict_json(raw)
        require(manifest.get("bundle_digest")==BUNDLE_DIGEST and manifest.get("cli_version")==CLI_VERSION
                and set(manifest["skills"])==set(SKILLS),"managed_manifest_invalid")
        plugin=manifest["plugin"]
        files={PLUGIN_PATH:{"bytes":plugin["bytes"],"sha256":plugin["sha256"]},
               "manifest.json":{"bytes":len(raw),"sha256":MANIFEST_SHA256}}
        for name,entry in manifest["skills"].items():
            body={k:v for k,v in entry.items() if k!="package_digest"}
            require(commitment(body)==entry["package_digest"] and entry["skill_id"]==name,
                    "managed_manifest_invalid")
            files.update(entry["files"])
        package=_tree_bytes(fd,files,owner)
        package.pop("manifest.json")
        require(strict_json(package[PLUGIN_PATH])=={
            "name":"b2k-managed","version":"0.4.0","description":"Isolated approved skills only",
            "license":"MIT"},"managed_plugin_metadata")
        # Exact frontmatter of fixed approved bytes, never execute arbitrary YAML.
        for name,entry in manifest["skills"].items():
            body=package[f"skills/{name}/SKILL.md"].decode("utf-8")
            lines=body.split("\n---\n",1)[0].splitlines()
            require(len(lines)==3 and lines[0]=="---" and lines[1]=="name: "+name
                    and lines[2].startswith("description: ")
                    and sha(lines[2][13:].encode())==entry["description_sha256"],
                    "managed_skill_metadata")
        return manifest,package
    finally:os.close(fd)

def _ref(meta):
    return {"generation":meta["generation"],"digest":meta["digest"]}

def _generation(inventory,previous="",operation_id="",fingerprint=""):
    body={"inventory":inventory,"previous":previous,"operation_id":operation_id,
          "fingerprint":fingerprint}
    digest=commitment(inventory)
    return {**body,"generation":commitment(body),"digest":digest}

class SkillManager:
    def __init__(self,root,package_root=None,probe_callback=None,*,instance_id=None,boot_id=None,
                 restore_epoch=None,model_probe_callback=None,_existing_only=False):
        self.root=Path(root)
        require(self.root.is_absolute(),"managed_root_absolute")
        self.package_root=Path(package_root or PACKAGE_ROOT)
        self.owner=os.geteuid()
        self.probe_callback=probe_callback
        self.model_probe_callback=model_probe_callback
        self.boot_id=require_hex(boot_id or secrets.token_hex(16),ID,"managed_boot_id")
        self.restore_epoch=restore_epoch
        if restore_epoch is not None:require_hex(restore_epoch,ID,"managed_restore_epoch")
        self._thread_lock=threading.RLock()
        self._monotonic={}
        self._faulted=False
        self.manifest,self.package=load_package(self.package_root,self.owner)
        # Production root must sit under protected ancestors, so UID10001 cannot
        # replace the managed volume root. Non-root test roots use current UID.
        if self.owner==0:
            for ancestor in self.root.parents:
                s=ancestor.lstat()
                require(stat.S_ISDIR(s.st_mode) and s.st_uid==0 and (not _mode(s)&0o022 or bool(_mode(s)&0o1000)),
                        "managed_ancestor_untrusted")
        # Directory creation uses an already-open parent and exact fchmod on
        # newly created directories only. A process umask of 077 (Hub tests
        # and hardened deployments) must not silently create an inaccessible
        # protected plugin root; existing unknown/wrong-mode roots are refused.
        parentfd=os.open(self.root.parent,DIR_FLAGS)
        try:
            self.rootfd=_child(parentfd,self.root.name,self.owner,0o755,not _existing_only)
        finally:os.close(parentfd)
        self.private=_child(self.rootfd,"private",self.owner,0o700,not _existing_only)
        self.generations=_child(self.rootfd,"generations",self.owner,0o755,not _existing_only)
        self.metadata=_child(self.private,"generations",self.owner,0o700,not _existing_only)
        self.journal=_child(self.private,"journal",self.owner,0o700,not _existing_only)
        self.staging=_child(self.private,"staging",self.owner,0o700,not _existing_only)
        if not _existing_only:
            try:_write_new(self.private,"lock",b"")
            except FileExistsError:pass
            os.fsync(self.private)
        _read(self.private,"lock",self.owner,0,0o600)
        with self._lock():
            try:identity=_read_json(self.private,"identity.json",self.owner)
            except FileNotFoundError:
                require(not _existing_only,"managed_identity_missing")
                require(not os.listdir(self.journal) and not os.listdir(self.metadata)
                        and not os.listdir(self.generations) and not os.listdir(self.staging),
                        "managed_identity_missing")
                self._initialize_control()
                identity={"instance_id":require_hex(instance_id or secrets.token_hex(16),ID,
                                                     "managed_instance_id"),"previous_instances":[]}
                _write_json(self.private,"identity.json",identity,self.owner,True)
            exact_fields(identity,("instance_id",),("previous_instances",))
            self.instance_id=require_hex(identity["instance_id"],ID,"managed_instance_id")
            self.previous_instances=identity.get("previous_instances",[])
            require(isinstance(self.previous_instances,list) and len(self.previous_instances)<=128
                    and all(is_hex(x,ID) for x in self.previous_instances)
                    and len(set(self.previous_instances))==len(self.previous_instances)
                    and self.instance_id not in self.previous_instances,"managed_instance_history")
            require(instance_id is None or instance_id==self.instance_id,"managed_instance_mismatch")
            try:os.stat("current",dir_fd=self.rootfd,follow_symlinks=False)
            except FileNotFoundError:
                require(not _existing_only,"managed_current_missing")
                # First startup only: never recreate a vanished active pointer
                # over existing generations or unresolved evidence.
                require(not os.listdir(self.journal) and not os.listdir(self.metadata)
                        and not os.listdir(self.generations) and not os.listdir(self.staging),
                        "managed_current_missing")
                empty=_generation({n:None for n in SKILLS})
                self._build_generation(empty,empty["generation"])
                self._switch(empty["generation"])
            self._current()
            self._validate_private_layout()
    def _reserve_allocated(self):
        fd=os.open(CONTROL_RESERVE,FILE_FLAGS,dir_fd=self.private)
        try:
            st=os.fstat(fd)
            require(stat.S_ISREG(st.st_mode) and st.st_nlink==1 and _owned(st,self.owner)
                    and _mode(st)==0o600 and st.st_size==CONTROL_BYTES,
                    "managed_control_reserve_invalid")
            allocated=st.st_blocks*512
            require(allocated>=CONTROL_BYTES,"managed_control_reserve_sparse")
            return allocated
        finally:os.close(fd)

    def _inode_count(self):
        fd=_child(self.private,CONTROL_INODES_DIR,self.owner,0o700)
        try:
            require(set(os.listdir(fd))==set(INODE_NAMES),"managed_control_inode_group_invalid")
            seen=set()
            for name in INODE_NAMES:
                file=os.open(name,FILE_FLAGS,dir_fd=fd)
                try:
                    st=os.fstat(file)
                    require(stat.S_ISREG(st.st_mode) and st.st_nlink==1 and _owned(st,self.owner)
                            and _mode(st)==0o600 and st.st_size==0
                            and (st.st_dev,st.st_ino) not in seen,"managed_control_inode_invalid")
                    seen.add((st.st_dev,st.st_ino))
                finally:os.close(file)
            return len(seen)
        finally:os.close(fd)

    def _reserve_marker(self,state,reason):
        return {"format":2,"state":state,"reason":reason,"required_bytes":CONTROL_BYTES,
                "required_inodes":CONTROL_INODES}

    def _control_status(self):
        # Stat only: the preallocation is not a data file and no bytes
        # from it (or any HOME/credential file) are read.
        base={"state":"missing_unknown","allocated_bytes":0,"required_bytes":CONTROL_BYTES,
              "allocated_inodes":0,"required_inodes":CONTROL_INODES}
        try:marker=_read_json(self.private,CONTROL_STATE,self.owner)
        except FileNotFoundError:return base
        except (OSError,ValueError,AdminFault):return {**base,"state":"invalid"}
        valid={"held":{"initialized","rearmed"},"released":{"low_space","control_write_space","rearm_started"},
               "allocation_unavailable":{"allocation_failed"}}
        try:
            exact_fields(marker,("format","state","reason","required_bytes","required_inodes"))
            state=marker["state"]
            require(marker["format"]==2 and marker["required_bytes"]==CONTROL_BYTES
                    and marker["required_inodes"]==CONTROL_INODES and state in valid
                    and marker["reason"] in valid[state],"managed_control_marker_invalid")
            try:allocated=self._reserve_allocated()
            except FileNotFoundError:allocated=0
            base["allocated_bytes"]=allocated
            try:inodes=self._inode_count()
            except FileNotFoundError:
                # Missing directory is distinguishable from missing member of
                # an existing group: a partial group is always untrusted.
                try:os.stat(CONTROL_INODES_DIR,dir_fd=self.private,follow_symlinks=False)
                except FileNotFoundError:inodes=0
                else:raise AdminFault("managed_control_inode_group_invalid")
            base.update(allocated_bytes=allocated,allocated_inodes=inodes)
            if state=="held":
                return {**base,"state":"held" if allocated and inodes==CONTROL_INODES else "missing_unknown"}
            if state=="released":
                return {**base,"state":"release_pending" if allocated or inodes else "released"}
            return {**base,"state":"invalid" if allocated or inodes else "allocation_unavailable"}
        except (OSError,ValueError,AdminFault,TypeError):return {**base,"state":"invalid"}

    def _allocate_reserve_file(self):
        """Only called during fresh bootstrap or explicit cold rearm."""
        fd=os.open(CONTROL_RESERVE,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW|os.O_CLOEXEC,
                   0o600,dir_fd=self.private)
        discard=False
        try:
            os.fchmod(fd,0o600)
            allocate=getattr(os,"posix_fallocate",None)
            if allocate is None:
                discard=True
            else:
                try:allocate(fd,0,CONTROL_BYTES)
                except OSError as exc:
                    if exc.errno not in ALLOC_UNAVAILABLE:raise
                    discard=True
            if not discard:
                os.fsync(fd)
                s=os.fstat(fd)
                require(stat.S_ISREG(s.st_mode) and s.st_nlink==1 and _owned(s,self.owner)
                        and _mode(s)==0o600,"managed_control_reserve_invalid")
                if s.st_size!=CONTROL_BYTES or s.st_blocks*512<CONTROL_BYTES:discard=True
            if discard:
                # Only the exact inode created by this call may be removed.
                s=os.fstat(fd)
                other=os.stat(CONTROL_RESERVE,dir_fd=self.private,follow_symlinks=False)
                require((s.st_dev,s.st_ino)==(other.st_dev,other.st_ino) and s.st_nlink==1
                        and stat.S_ISREG(s.st_mode) and _owned(s,self.owner),
                        "managed_control_reserve_invalid")
                os.unlink(CONTROL_RESERVE,dir_fd=self.private)
        finally:os.close(fd)
        os.fsync(self.private)
        if not discard:self._reserve_allocated()
        return not discard

    def _allocate_inode_group(self):
        """Create real distinct inodes, not a count of theoretical free slots."""
        os.mkdir(CONTROL_INODES_DIR,0o700,dir_fd=self.private)
        fd=_child(self.private,CONTROL_INODES_DIR,self.owner,0o700)
        created=[]
        discard=False
        try:
            try:
                for name in INODE_NAMES:
                    file=os.open(name,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW|os.O_CLOEXEC,
                                 0o600,dir_fd=fd)
                    created.append(name)
                    try:
                        os.fchmod(file,0o600);os.fsync(file)
                    finally:os.close(file)
                os.fsync(fd)
            except OSError as exc:
                if exc.errno not in ALLOC_UNAVAILABLE:raise
                discard=True
            if discard:
                # Only exact newly created empty regular files may disappear.
                # Unknown/partly written content is never removed.
                require(set(os.listdir(fd))==set(created),"managed_control_inode_group_invalid")
                for name in created:
                    _read(fd,name,self.owner,0,0o600)
                for name in created:os.unlink(name,dir_fd=fd)
                os.fsync(fd)
        finally:os.close(fd)
        if discard:os.rmdir(CONTROL_INODES_DIR,dir_fd=self.private)
        os.fsync(self.private)
        if not discard:require(self._inode_count()==CONTROL_INODES,"managed_control_inode_group_invalid")
        return not discard

    def _release_inode_group(self):
        require(self._inode_count()==CONTROL_INODES,"managed_control_inode_group_invalid")
        fd=_child(self.private,CONTROL_INODES_DIR,self.owner,0o700)
        try:
            # All names, ownership, modes, nlink, size and distinct inode
            # identities were checked before any removal. A crash mid-group
            # leaves a detectable partial group and can never enable writes.
            for name in INODE_NAMES:os.unlink(name,dir_fd=fd)
            os.fsync(fd)
        finally:os.close(fd)
        os.rmdir(CONTROL_INODES_DIR,dir_fd=self.private)
        os.fsync(self.private)

    def _initialize_control(self):
        # No automatic repair/overwrite of even a partially bootstrapped or
        # missing prior volume. A fresh volume alone receives a reserve.
        names=set(os.listdir(self.private))
        require(not ({CONTROL_RESERVE,CONTROL_STATE,CONTROL_INODES_DIR}&names),
                "managed_control_bootstrap_unknown")
        allocated=self._allocate_reserve_file()
        if allocated:
            try:inode_ok=self._allocate_inode_group()
            except OSError as exc:
                if exc.errno not in ALLOC_UNAVAILABLE:raise
                # mkdir itself can fail at full inode capacity. A partial
                # existing group indicates uncertain state, not safe cleanup.
                require(CONTROL_INODES_DIR not in os.listdir(self.private),"managed_control_inode_group_invalid")
                inode_ok=False
            if not inode_ok:
                self._reserve_allocated()
                os.unlink(CONTROL_RESERVE,dir_fd=self.private);os.fsync(self.private)
                allocated=False
        state=self._reserve_marker("held","initialized") if allocated else self._reserve_marker(
            "allocation_unavailable","allocation_failed")
        _write_json(self.private,CONTROL_STATE,state,self.owner,True)

    def _free_ok(self,extra_bytes=0,extra_inodes=0):
        fs=os.fstatvfs(self.rootfd)
        return (fs.f_frsize>0 and fs.f_bavail>=0 and fs.f_bavail*fs.f_frsize>=MIN_FREE_BYTES+extra_bytes
                and fs.f_files>0 and fs.f_favail>=MIN_FREE_INODES+extra_inodes)

    def _release_control(self,reason):
        require(reason in ("low_space","control_write_space"),"managed_control_reason")
        reserve=self._control_status()
        current=reserve["state"]
        if current=="released":return
        require(current in ("held","release_pending"),"managed_control_reserve_unavailable")
        if reserve["allocated_bytes"]:self._reserve_allocated()
        if reserve["allocated_inodes"]:require(self._inode_count()==CONTROL_INODES,"managed_control_inode_group_invalid")
        desired=self._reserve_marker("released",reason)
        if current=="release_pending":
            # A prior durable release decision is already sufficient.
            desired=_read_json(self.private,CONTROL_STATE,self.owner)
        else:
            try:_write_json(self.private,CONTROL_STATE,desired,self.owner)
            except OSError as exc:
                if exc.errno not in SPACE_ERRNOS:raise
                # At actual ENOSPC the small marker may also fail to allocate.
                # The held marker + exact reserve inode proves the dedicated
                # allocation; its absence after unlink is fail-closed even if
                # a crash occurs before writing the release marker.
        # Release only the approved, intact inode group first. This creates
        # actual free inode slots even if writing the marker initially met
        # ENOSPC. A missing/partial group can never be treated as held.
        if reserve["allocated_inodes"]:self._release_inode_group()
        if reserve["allocated_bytes"]:
            self._reserve_allocated()
            os.unlink(CONTROL_RESERVE,dir_fd=self.private)
            os.fsync(self.private)
        actual=_read_json(self.private,CONTROL_STATE,self.owner)
        if actual!=desired:
            require(actual==self._reserve_marker("held","initialized") or
                    actual==self._reserve_marker("held","rearmed"),"managed_control_marker_unknown")
            _write_json(self.private,CONTROL_STATE,desired,self.owner)
        else:
            os.fsync(self.private)
        require(self._control_status()["state"]=="released","managed_control_release_uncertain")

    def _control_gate(self):
        require(self._control_status()["state"]=="held","managed_control_reserve_unavailable")
        if not self._free_ok():
            self._release_control("low_space")
            raise AdminFault("managed_control_reserve_released")

    def _validate_private_layout(self):
        require(set(os.listdir(self.rootfd))=={"private","generations","current"},"managed_root_layout_unknown")
        generation_ids=os.listdir(self.generations)
        require(all(is_hex(x,SHA) for x in generation_ids)
                and {x+".json" for x in generation_ids}==set(os.listdir(self.metadata)),
                "managed_generation_layout_unknown")
        required={"identity.json","journal","generations","staging","lock"}
        entries=set(os.listdir(self.private))
        require(required<=entries<=required|{"supervisor.lock","delivery",CONTROL_RESERVE,CONTROL_STATE,CONTROL_INODES_DIR},"managed_private_layout_unknown")
        if "supervisor.lock" in entries:
            _read(self.private,"supervisor.lock",self.owner,0,0o600)
        if "delivery" in entries:
            delivery=_child(self.private,"delivery",self.owner,0o700)
            os.close(delivery)
    def close(self):
        for attr in ("staging","journal","metadata","generations","private","rootfd"):
            if hasattr(self,attr):
                fd=getattr(self,attr)
                if fd is not None:
                    os.close(fd);setattr(self,attr,None)
    @property
    def plugin_path(self):
        return self.root/"current"
    @contextlib.contextmanager
    def _lock(self):
        with self._thread_lock:
            fd=os.open("lock",FILE_FLAGS,dir_fd=self.private)
            try:
                st=os.fstat(fd)
                require(_owned(st,self.owner) and _mode(st)==0o600
                        and stat.S_ISREG(st.st_mode) and st.st_nlink==1,"managed_lock_invalid")
                fcntl.flock(fd,fcntl.LOCK_EX)
                yield
            finally:os.close(fd)
    def _files(self,meta):
        files={PLUGIN_PATH:self.manifest["plugin"]}
        for n,val in meta["inventory"].items():
            if val and val["enabled"]:files.update(self.manifest["skills"][n]["files"])
        return files
    def _validate_meta(self,meta):
        exact_fields(meta,("inventory","previous","operation_id","fingerprint","generation","digest"))
        inventory=meta["inventory"]
        require(isinstance(inventory,dict) and set(inventory)==set(SKILLS),"managed_generation_invalid")
        for n,val in inventory.items():
            if val is not None:
                exact_fields(val,("package_digest","enabled"))
                require(type(val["enabled"]) is bool and
                        val["package_digest"]==self.manifest["skills"][n]["package_digest"],
                        "managed_generation_invalid")
        old=meta["previous"];op=meta["operation_id"];fp=meta["fingerprint"]
        require((old==op==fp=="") or (is_hex(old,SHA) and is_hex(op,ID) and is_hex(fp,SHA)),
                "managed_generation_invalid")
        require(meta==_generation(inventory,old,op,fp),"managed_generation_invalid")
        return meta
    def _meta(self,generation):
        require_hex(generation,SHA,"managed_generation_invalid")
        meta=self._validate_meta(_read_json(self.metadata,generation+".json",self.owner))
        require(meta["generation"]==generation,"managed_generation_invalid")
        return meta
    def _verify_generation(self,meta,parent=None,name=None):
        parent=self.generations if parent is None else parent
        name=meta["generation"] if name is None else name
        fd=_child(parent,name,self.owner,0o555)
        try:_tree_bytes(fd,self._files(meta),self.owner,True)
        finally:os.close(fd)
    def _current(self):
        # Even if host manually tampers with the active pointer, no read of a
        # caller-controlled path ever happens.
        st=os.stat("current",dir_fd=self.rootfd,follow_symlinks=False)
        require(stat.S_ISLNK(st.st_mode) and st.st_uid==self.owner,"managed_current_invalid")
        target=os.readlink("current",dir_fd=self.rootfd)
        require(target.startswith("generations/") and is_hex(target[12:],SHA)
                and target=="generations/"+target[12:],"managed_current_invalid")
        meta=self._meta(target[12:])
        self._verify_generation(meta)
        return meta
    def _build_generation(self,meta,stage_id):
        self._validate_meta(meta)
        require(is_hex(stage_id,ID) or is_hex(stage_id,SHA),"managed_stage_id")
        # Build a complete protected generation in a private staging directory
        # with no external reader until the sole current symlink switch.
        os.mkdir(stage_id,0o700,dir_fd=self.staging)
        fd=_child(self.staging,stage_id,self.owner,0o700)
        try:
            paths=self._files(meta)
            tree=_directories(paths)
            fds={"":fd}
            try:
                for d in sorted(tree,key=lambda x:(x.count("/"),x)):
                    parent,_,name=d.rpartition("/")
                    fds[d]=_child(fds[parent],name,self.owner,0o700,True)
                for path in sorted(paths):
                    parent,_,name=path.rpartition("/")
                    _write_new(fds[parent],name,self.package[path],0o444)
                for d in sorted(fds,key=lambda x:x.count("/"),reverse=True):
                    os.fchmod(fds[d],0o555);os.fsync(fds[d])
            finally:
                for d,child in fds.items():
                    if d:os.close(child)
        finally:os.close(fd)
        os.fsync(self.staging)
        self._verify_generation(meta,self.staging,stage_id)
        # Never replace an existing unknown generation directory.
        try:
            os.stat(meta["generation"],dir_fd=self.generations,follow_symlinks=False)
        except FileNotFoundError:pass
        else:raise AdminFault("managed_generation_exists")
        # A directory rename across parents changes its ".." entry. Temporarily
        # permit owner write only (unprivileged CLI still has no write access).
        fd=_child(self.staging,stage_id,self.owner,0o555)
        try:
            os.fchmod(fd,0o755);os.fsync(fd)
            os.rename(stage_id,meta["generation"],src_dir_fd=self.staging,dst_dir_fd=self.generations)
            os.fchmod(fd,0o555);os.fsync(fd)
        finally:os.close(fd)
        os.fsync(self.staging);os.fsync(self.generations)
        self._verify_generation(meta)
        _write_json(self.metadata,meta["generation"]+".json",meta,self.owner,True)
    def _switch(self,generation):
        # Re-read complete new generation before visibility.
        self._verify_generation(self._meta(generation))
        temporary=".switch-"+secrets.token_hex(16)
        os.symlink("generations/"+generation,temporary,dir_fd=self.rootfd)
        os.fsync(self.rootfd)
        os.replace(temporary,"current",src_dir_fd=self.rootfd,dst_dir_fd=self.rootfd)
        os.fsync(self.rootfd)
    def _records(self):
        names=os.listdir(self.journal)
        require(len(names)<=MAX_RECORDS,"managed_journal_limit")
        out=[]
        for name in sorted(names):
            require(name.endswith(".json") and is_hex(name[:-5],ID),"managed_journal_unknown")
            rec=self._record(name[:-5])
            out.append(rec)
        return out
    def _record(self,op_id):
        require_hex(op_id,ID,"managed_operation_id")
        rec=_read_json(self.journal,op_id+".json",self.owner)
        exact_fields(rec,("format","intent","target","phase","permit","receipt","cleanup","effect_result","applied","terminal_from"))
        require(rec["format"]==1 and rec["phase"] in ("prepared","consumed","effect_confirmed","terminal"),
                "managed_journal_invalid")
        intent=rec["intent"]
        exact_fields(intent,("op_id","fingerprint","operation","payload","instance_id","boot_id",
                            "before","after","deadline"))
        require(intent["op_id"]==op_id and (intent["instance_id"]==self.instance_id or
                (rec["phase"]=="terminal" and intent["instance_id"] in self.previous_instances))
                and is_hex(intent["boot_id"],ID) and intent["operation"] in OPERATIONS
                and protocol_fingerprint(intent["operation"],validate_payload(intent["operation"],intent["payload"]))==intent["fingerprint"]
                and type(intent["deadline"]) is int,
                "managed_journal_invalid")
        snapshot_ref(intent["before"]);snapshot_ref(intent["after"])
        self._validate_meta(rec["target"])
        require(_ref(rec["target"])==intent["after"],"managed_journal_invalid")
        if rec["phase"]=="prepared":
            require(rec["permit"] is None and rec["receipt"] is None and rec["effect_result"] is None and rec["applied"] is False,"managed_journal_invalid")
        elif rec["permit"] is not None:
            self._permit(intent,rec["permit"],check_time=False)
        if rec["phase"]=="terminal":
            receipt=rec["receipt"]
            require(rec["terminal_from"] in ("prepared","consumed","effect_confirmed"),
                    "managed_journal_invalid")
            require(isinstance(receipt,dict) and receipt.get("outcome") in OUTCOMES-{"needs_recovery"}
                    and receipt.get("op_id")==op_id and receipt.get("fingerprint")==intent["fingerprint"]
                    and receipt.get("before")==intent["before"] and receipt.get("after")==intent["after"]
                    and receipt.get("observed")==(intent["after"] if receipt.get("outcome")=="committed_confirmed" else intent["before"])
                    and receipt.get("permit_id")==((rec["permit"] or {}).get("permit_id","")),
                    "managed_journal_invalid")
            basis=dict(rec);basis["phase"]=rec["terminal_from"]
            require(receipt.get("journal_commitment")==self._receipt_commitment(
                basis,receipt["outcome"],receipt["result"],receipt["applied"],receipt["observed"]),
                "managed_receipt_commitment")
        elif rec["phase"]!="prepared":
            require(rec["permit"] is not None and rec["receipt"] is None,"managed_journal_invalid")
        require(type(rec["applied"]) is bool and (rec["phase"]=="terminal" or rec["terminal_from"] is None),
                "managed_journal_invalid")
        if rec["phase"]=="effect_confirmed":
            require(isinstance(rec["effect_result"],dict),"managed_journal_invalid")
            bound(rec["effect_result"],RESULT_LIMIT-2048,"Worker result")
        elif rec["phase"] in ("prepared","consumed"):
            require(rec["effect_result"] is None and rec["applied"] is False,"managed_journal_invalid")
        return rec
    def _save(self,record,create=False):
        name=record["intent"]["op_id"]+".json"
        confirming=record["phase"] in ("effect_confirmed","terminal")
        if confirming and self._control_status()["state"] in ("held","release_pending") and not self._free_ok():
            self._release_control("low_space")
        try:_write_json(self.journal,name,record,self.owner,create)
        except OSError as exc:
            if exc.errno not in SPACE_ERRNOS:raise
            self._release_control("control_write_space")
            # Exact confirmation of an already known effect may be written
            # once after freeing the reserve, ONLY if no rename was attempted.
            # Never retry new intent, permit consumption, or uncertain ACK.
            if confirming and isinstance(exc,RecordSpaceError) and exc.safe_retry:
                _write_json(self.journal,name,record,self.owner,create)
            else:raise
    def _identity_status(self):
        return {"instance_id":self.instance_id,"boot_id":self.boot_id}
    def _inventory(self,meta):
        return [{"skill_id":n,"package_digest":self.manifest["skills"][n]["package_digest"],
                 "installed":meta["inventory"][n] is not None,
                 "enabled":bool(meta["inventory"][n] and meta["inventory"][n]["enabled"])}
                for n in SKILLS]
    def _terminal_summary(self,records):
        journal=[]
        for rec in records:
            if rec["phase"]!="terminal":continue
            receipt=rec["receipt"]
            summary={k:receipt[k] for k in ("op_id","permit_id","fingerprint","journal_commitment",
                       "outcome","instance_id","boot_id","before","after","observed","applied")}
            summary["receipt_digest"]=commitment({k:v for k,v in receipt.items() if k!="recovery_boot_id"})
            summary["operation"]=rec["intent"]["operation"]
            summary["restore_epoch"]=(rec["permit"] or {}).get("restore_epoch","")
            journal.append(summary)
        return sorted(journal,key=lambda item:item["op_id"])
    def _snapshot(self):
        require(not self._faulted,"managed_local_fault")
        self._validate_private_layout()
        meta=self._current()
        records=self._records()
        unresolved=[r["intent"]["op_id"] for r in records if r["phase"]!="terminal"]
        journal=self._terminal_summary(records)
        return {**_ref(meta),**self._identity_status(),"bundle_digest":BUNDLE_DIGEST,
                "skills":self._inventory(meta),"unresolved":unresolved[:32],
                "unresolved_count":len(unresolved),"bytes_integrity":"verified",
                "journal_digest":commitment(journal),"journal_count":len(journal),
                "control_reserve":self._control_status()}
    def snapshot(self):
        with self._lock():return self._snapshot()
    def status(self):
        try:return self.snapshot()
        except (OSError,ValueError,AdminFault) as exc:
            mismatch=isinstance(exc,AdminFault) and str(exc) in {
                "managed_tree_mismatch","managed_bytes_mismatch","managed_current_invalid",
                "managed_generation_invalid","managed_file_permissions","managed_directory_permissions"}
            return {**self._identity_status(),"bundle_digest":BUNDLE_DIGEST,
                    "bytes_integrity":"mismatch" if mismatch else "unknown",
                    "code":"managed_integrity_or_io","unresolved_count":1,
                    "control_reserve":self._control_status()}
    def list(self):
        return self.snapshot()
    def _previous_skill(self,meta,name,digest):
        previous=meta["previous"]
        visited=set()
        while previous:
            require(previous not in visited and len(visited)<MAX_RECORDS,"managed_generation_history")
            visited.add(previous)
            old=self._meta(previous)
            val=old["inventory"][name]
            if val!=meta["inventory"][name] and val and val["package_digest"]==digest:
                return val
            previous=old["previous"]
        raise AdminFault("managed_no_rollback_target")
    def _target(self,operation,payload,meta,op_id,fp):
        if operation not in SKILL_WRITES:return meta
        require(payload["expected_generation"]==meta["generation"],"managed_generation_stale")
        name=payload["skill_id"]
        inventory=dict(meta["inventory"])
        val=inventory[name]
        if operation in ("skills.install","skills.update","skills.rollback"):
            digest=payload["package_digest"]
            require(digest==self.manifest["skills"][name]["package_digest"],"managed_unapproved_package")
            if operation=="skills.rollback":
                inventory[name]=self._previous_skill(meta,name,digest)
            else:
                if operation=="skills.update":
                    require(val is not None,"managed_skill_not_installed")
                inventory[name]={"package_digest":digest,"enabled":True if operation=="skills.install" else val["enabled"]}
        elif operation=="skills.disable":
            if val:inventory[name]={**val,"enabled":False}
        elif operation=="skills.remove":
            inventory[name]=None
        return meta if inventory==meta["inventory"] else _generation(inventory,meta["generation"],op_id,fp)
    def _usage(self):
        total=count=0
        def walk(fd,depth=0):
            nonlocal total,count
            require(depth<=12,"managed_volume_invalid")
            total+=os.fstat(fd).st_blocks*512
            require(total<=MAX_VOLUME,"managed_volume_limit")
            for name in os.listdir(fd):
                count+=1
                require(count<=MAX_RECORDS*40,"managed_volume_limit")
                st=os.stat(name,dir_fd=fd,follow_symlinks=False)
                require(st.st_uid==self.owner,"managed_volume_untrusted")
                if stat.S_ISDIR(st.st_mode):
                    child=_child(fd,name,self.owner)
                    try:walk(child,depth+1)
                    finally:os.close(child)
                elif stat.S_ISREG(st.st_mode):
                    require(st.st_nlink==1,"managed_volume_untrusted")
                    total+=max(st.st_size,st.st_blocks*512)
                else:
                    require(depth==0 and name=="current" and stat.S_ISLNK(st.st_mode),
                            "managed_volume_untrusted")
                require(total<=MAX_VOLUME,"managed_volume_limit")
        walk(self.rootfd)
        return total
    def _cache_plan(self):
        entries=[];unknown=0
        for name in os.listdir(self.staging):
            try:
                require_hex(name,ID,"managed_stage_id")
                rec=self._record(name)
                require(rec["phase"]=="terminal","managed_stage_in_use")
                meta=rec["target"]
                self._verify_generation(meta,self.staging,name)
                # A complete staging generation is reconstructible from the
                # approved immutable package, never the active/recovery tree.
                size=sum(x["bytes"] for x in self._files(meta).values())
                entries.append({"id":name,"generation":meta["generation"],"digest":meta["digest"],"bytes":size})
            except (ValueError,OSError,AdminFault):
                unknown+=1
        entries.sort(key=lambda e:e["id"])
        require(len(entries)<=32,"managed_cache_plan_limit")
        return {"cache_plan_id":commitment(entries),"entries":entries,
                "reclaimable_bytes":sum(x["bytes"] for x in entries),"unknown_staging":unknown}
    def cache_plan(self):
        with self._lock():
            plan=self._cache_plan()
            return {k:v for k,v in plan.items() if k!="entries"}|{"reclaimable_count":len(plan["entries"])}
    def _storage(self):
        plan=self._cache_plan()
        return {"used_bytes":self._usage(),"budget_bytes":MAX_VOLUME,"journal_count":len(self._records()),
                "generations":len(os.listdir(self.generations)),"cache_plan_id":plan["cache_plan_id"],
                "reclaimable_bytes":plan["reclaimable_bytes"],"reclaimable_count":len(plan["entries"]),
                "unknown_staging":plan["unknown_staging"],"control_reserve":self._control_status()}
    def prepare(self,operation,payload,op_id,fingerprint):
        require(operation in OPERATIONS,"managed_operation_invalid")
        payload=validate_payload(operation,payload)
        require_hex(op_id,ID,"managed_operation_id")
        require(protocol_fingerprint(operation,payload)==fingerprint,"managed_fingerprint_mismatch")
        with self._lock():
            require(not self._faulted,"managed_local_fault")
            self._validate_private_layout()
            self._control_gate()
            records=self._records()
            require(not any(r["intent"]["op_id"]==op_id for r in records),"managed_operation_exists")
            require(all(r["phase"]=="terminal" for r in records),"managed_recovery_pending")
            require(len(records)<MAX_RECORDS and self._usage()<=MAX_VOLUME-RESERVED,
                    "managed_storage_budget")
            meta=self._current()
            target=self._target(operation,payload,meta,op_id,fingerprint)
            plan=self._cache_plan() if operation=="cache.cleanup" else None
            if plan:
                require(payload["cache_plan_id"]==plan["cache_plan_id"],"managed_cache_plan_stale")
            intent={"op_id":op_id,"fingerprint":fingerprint,"operation":operation,"payload":payload,
                    **self._identity_status(),"before":_ref(meta),"after":_ref(target),
                    "deadline":int(time.time())+INTENT_TTL}
            rec={"format":1,"intent":intent,"target":target,"phase":"prepared","permit":None,
                 "receipt":None,"cleanup":plan,"effect_result":None,"applied":False,"terminal_from":None}
            try:self._save(rec,True)
            except BaseException:self._faulted=True;raise
            self._monotonic[op_id]=time.monotonic()+INTENT_TTL
            return intent
    def _permit(self,intent,permit,check_time=True):
        exact_fields(permit,("permit_id","op_id","fingerprint","instance_id","boot_id",
                             "before","after","expires_at","restore_epoch"))
        require_hex(permit["permit_id"],ID,"managed_permit_id")
        require_hex(permit["restore_epoch"],ID,"managed_restore_epoch")
        require(all(permit[k]==intent[k] for k in ("op_id","fingerprint","instance_id","boot_id","before","after")),
                "managed_permit_mismatch")
        require(type(permit["expires_at"]) is int,"managed_permit_expiry")
        if check_time:
            require(intent["boot_id"]==self.boot_id and intent["instance_id"]==self.instance_id,
                    "managed_permit_boot")
            require(self.restore_epoch is None or permit["restore_epoch"]==self.restore_epoch,
                    "managed_permit_epoch")
            self._check_fresh(intent,permit)
    def _check_fresh(self,intent,permit):
        now=time.time()
        require(now<permit["expires_at"]<=min(intent["deadline"],now+PERMIT_TTL)
                and time.monotonic()<self._monotonic.get(intent["op_id"],0),
                "managed_permit_expired")
    def _receipt_commitment(self,record,outcome,result,applied,observed):
        ev={k:record[k] for k in ("format","intent","target","phase","permit","cleanup","effect_result","applied")}
        return commitment({"journal":ev,"outcome":outcome,"result":result,
                           "applied":bool(applied),"observed":observed})
    def _receipt(self,record,outcome,result,applied=False):
        require(outcome in OUTCOMES,"managed_outcome_invalid")
        intent=record["intent"];permit=record["permit"]
        r={k:intent[k] for k in ("op_id","fingerprint","instance_id","boot_id","before","after")}
        observed=intent["after"] if outcome=="committed_confirmed" else (
            intent["before"] if outcome in ("failed_no_effect","rolled_back_confirmed") else None)
        r.update(permit_id=permit["permit_id"] if permit else "",outcome=outcome,observed=observed,
                 journal_commitment=self._receipt_commitment(record,outcome,result,applied,observed),
                 result=result,applied=bool(applied))
        if intent["boot_id"]!=self.boot_id:r["recovery_boot_id"]=self.boot_id
        bound(r,RESULT_LIMIT,"Worker receipt")
        return r
    def _terminal(self,record,outcome,result,applied=False):
        receipt=self._receipt(record,outcome,result,applied)
        record["terminal_from"]=record["phase"]
        record["phase"]="terminal"
        record["receipt"]=receipt
        self._save(record)
        self._monotonic.pop(record["intent"]["op_id"],None)
        return receipt
    def _write_result(self,meta):
        return {**_ref(meta),"skills":self._inventory(meta),"bytes_integrity":"verified"}
    def _verify(self,meta,payload):
        items=[]
        names=(payload["skill_id"],) if "skill_id" in payload else SKILLS
        commands=None
        if self.probe_callback is not None:
            try:
                discovered=self.probe_callback(self.plugin_path)
                if isinstance(discovered,dict) and discovered.get("cli_version")==CLI_VERSION:
                    commands=discovered.get("commands")
                    if not isinstance(commands,list) or len(commands)>512:commands=None
            except (OSError,RuntimeError,ValueError,TimeoutError):
                commands=None
        for name in names:
            entry=self.manifest["skills"][name];val=meta["inventory"][name]
            enabled=bool(val and val["enabled"]);matches=[]
            bare=False;qualified=False
            if commands is not None:
                for c in commands:
                    if not isinstance(c,dict):continue
                    n=c.get("name");desc=c.get("description")
                    if n==name:bare=True
                    if n=="b2k-managed:"+name:qualified=True
                    if n in (name,"b2k-managed:"+name) and isinstance(desc,str) and len(desc)<=4096 \
                            and sha(desc.encode("utf-8"))==entry["description_sha256"]:
                        matches.append(n)
            # Description equality and namespace evidence are a discovery
            # observation, never actual runtime origin or tool invocation.
            if commands is None:discovery="unknown"
            elif enabled and matches:discovery="yes"
            elif enabled and not matches and (bare or qualified):discovery="unknown"
            elif not enabled and (qualified or matches):discovery="unknown"
            else:discovery="no"
            items.append({"skill_id":name,"package_digest":entry["package_digest"],"installed":val is not None,
                          "enabled":enabled,"bytes_integrity":"verified",
                          "discovered":discovery,"qualified_observed":"b2k-managed:"+name in matches,
                          "bare_observed":name in matches,"name_collision_observed":bare and qualified,
                          "disabled_name_conflict":not enabled and bool(qualified or matches),
                          "resolved_source":"unknown","invocation_observed":"unknown"})
        return {**_ref(meta),"skills":items,"discovery_scope":"fresh_acp_session_without_prompt",
                "invocation_evidence":"not_tested"}
    def verify(self,skill_id=None):
        payload=validate_payload("skills.verify",{"skill_id":skill_id} if skill_id is not None else {})
        with self._lock():return self._verify(self._current(),payload)
    def _read_result(self,operation,payload,meta):
        if operation=="skills.verify":return self._verify(meta,payload)
        if operation=="skills.list":return self._write_result(meta)
        if operation=="storage.inspect":return self._storage()
        if operation=="models.refresh":
            require(self.model_probe_callback is not None,"managed_model_probe_unavailable")
            models=clean_catalog(self.model_probe_callback())
            require(len(canonical(models))<=RESULT_LIMIT-4096,"managed_model_catalog_limit")
            return {"models":models}
        raise AdminFault("managed_operation_invalid")
    def _remove_stage(self,entry):
        rec=self._record(entry["id"]);meta=rec["target"]
        require(rec["phase"]=="terminal" and meta["generation"]==entry["generation"]
                and meta["digest"]==entry["digest"],"managed_stage_in_use")
        self._verify_generation(meta,self.staging,entry["id"])
        def remove(parent,name):
            fd=_child(parent,name,self.owner,0o555)
            os.fchmod(fd,0o700)
            try:
                for member in os.listdir(fd):
                    s=os.stat(member,dir_fd=fd,follow_symlinks=False)
                    if stat.S_ISDIR(s.st_mode):remove(fd,member)
                    else:
                        require(stat.S_ISREG(s.st_mode) and s.st_nlink==1,"managed_stage_untrusted")
                        os.unlink(member,dir_fd=fd)
                os.fsync(fd)
            finally:os.close(fd)
            os.rmdir(name,dir_fd=parent);os.fsync(parent)
        remove(self.staging,entry["id"])
    def apply(self,intent,permit):
        op_id=intent.get("op_id") if isinstance(intent,dict) else None
        with self._lock():
            require(not self._faulted,"managed_local_fault")
            self._validate_private_layout()
            record=self._record(op_id)
            require(record["intent"]==intent,"managed_intent_mismatch")
            self._permit(intent,permit,check_time=False)
            # A consumed or prior-boot permit never causes another effect.
            if record["phase"]=="terminal":
                require(record["permit"]==permit,"managed_permit_mismatch")
                return record["receipt"]
            require(record["phase"]=="prepared","managed_permit_already_consumed")
            self._control_gate()
            self._permit(intent,permit)
            before=self._current()
            require(_ref(before)==intent["before"],"managed_generation_stale")
            records=self._records()
            require(not any(r["intent"]["op_id"]!=op_id and r["phase"]!="terminal"
                            for r in records),"managed_recovery_pending")
            require(not any(r["permit"] and r["permit"]["permit_id"]==permit["permit_id"]
                            for r in records),"managed_permit_reused")
            record["permit"]=permit
            record["phase"]="consumed"
            try:self._save(record)
            except BaseException:
                self._faulted=True
                raise
            effect_attempted=False;applied=False
            try:
                self._check_fresh(intent,permit)
                self._control_gate()
                operation=intent["operation"]
                if operation in READS:
                    result=self._read_result(operation,intent["payload"],before)
                elif operation=="cache.cleanup":
                    plan=self._cache_plan()
                    require(plan==record["cleanup"],"managed_cache_plan_stale")
                    if plan["entries"]:
                        self._check_fresh(intent,permit)
                        self._control_gate()
                        effect_attempted=True
                        for entry in plan["entries"]:self._remove_stage(entry)
                        applied=True
                    result={"removed_count":len(plan["entries"]),"removed_bytes":plan["reclaimable_bytes"]}
                elif operation in SKILL_WRITES:
                    target=record["target"]
                    if _ref(target)!=intent["before"]:
                        self._build_generation(target,op_id)
                        self._check_fresh(intent,permit)
                        self._control_gate()
                        effect_attempted=True
                        self._switch(target["generation"])
                        require(_ref(self._current())==intent["after"],"managed_activation_mismatch")
                        applied=True
                    result=self._write_result(self._current())
                else:raise AdminFault("managed_operation_invalid")
            except BaseException as exc:
                if not isinstance(exc,Exception):raise
                if isinstance(exc,OSError) and exc.errno in SPACE_ERRNOS:
                    try:self._release_control("control_write_space")
                    except (OSError,ValueError,AdminFault):
                        self._faulted=True
                        return self._receipt(record,"needs_recovery",{"code":"managed_control_space_uncertain"})
                if not effect_attempted:
                    try:
                        require(_ref(self._current())==intent["before"],"managed_activation_mismatch")
                        os.fsync(self.rootfd)
                        return self._terminal(record,"failed_no_effect",
                                              {"code":"managed_execution_failed"},False)
                    except (OSError,ValueError,AdminFault):pass
                self._faulted=True
                return self._receipt(record,"needs_recovery",{"code":"managed_effect_uncertain"},False)
            # Persist completed evidence after filesystem fsync and readback.
            # If writing either marker/receipt fails, never reclassify or
            # overwrite a possibly durable result.
            try:
                bound(result,RESULT_LIMIT-2048,"Worker result")
                record["phase"]="effect_confirmed"
                record["effect_result"]=result
                record["applied"]=applied
                self._save(record)
                return self._terminal(record,"committed_confirmed",result,applied)
            except (OSError,ValueError,AdminFault):
                self._faulted=True
                return self._receipt(record,"needs_recovery",{"code":"managed_receipt_uncertain"})
    def _reconcile(self,op_id):
        record=self._record(op_id)
        if record["phase"]=="terminal":
            receipt=dict(record["receipt"])
            if record["intent"]["boot_id"]!=self.boot_id:receipt["recovery_boot_id"]=self.boot_id
            return receipt
        intent=record["intent"]
        try:current=_ref(self._current())
        except (OSError,ValueError,AdminFault):
            return self._receipt(record,"needs_recovery",{"code":"managed_integrity_or_io"})
        if record["phase"]=="prepared" and current==intent["before"]:
            return self._receipt(record,"failed_no_effect",{"code":"managed_no_permit_consumed"})
        if record["phase"]=="consumed" and current==intent["before"] and intent["operation"]!="cache.cleanup":
            return self._receipt(record,"failed_no_effect",{"code":"managed_old_generation_observed"})
        if record["phase"]=="effect_confirmed" and current==intent["after"]:
            return self._receipt(record,"committed_confirmed",record["effect_result"],record["applied"])
        return self._receipt(record,"needs_recovery",{"code":"managed_effect_uncertain"})
    def reconcile(self,op_id):
        # Never write or rerun an old operation, including from a new boot.
        with self._lock():return self._reconcile(op_id)
    def reconcile_all(self):
        with self._lock():
            return [self._reconcile(r["intent"]["op_id"]) for r in self._records() if r["phase"]!="terminal"]
    def acknowledge_reconciliation(self,op_id,receipt):
        # Journal-only closure, after Hub independently accepted the proof.
        # This is not reapplication, rollback, or a file activation.
        with self._lock():
            proof=self._reconcile(op_id)
            require(proof==receipt and proof["outcome"]!="needs_recovery","managed_recovery_not_proven")
            record=self._record(op_id)
            if record["phase"]=="terminal":return proof
            record["terminal_from"]=record["phase"]
            record["phase"]="terminal";record["receipt"]=proof
            self._save(record)
            self._faulted=False
            return proof


# The supervisor must hold this same lock for its entire process lifetime.
SUPERVISOR_LOCK = "supervisor.lock"

@contextlib.contextmanager
def _cold_manager(root,package_root=None):
    """Open only an existing cold, verified manager; hold the lifetime lock."""
    root=Path(root)
    require(root.is_absolute(),"managed_root_absolute")
    owner=os.geteuid()
    fd=_opened_dir(root,owner,0o755)
    try:
        if not os.listdir(fd):
            yield None
            return
        private=_child(fd,"private",owner,0o700)
        try:lock=os.open(SUPERVISOR_LOCK,FILE_FLAGS,dir_fd=private)
        finally:os.close(private)
        try:
            st=os.fstat(lock)
            require(stat.S_ISREG(st.st_mode) and st.st_nlink==1 and _owned(st,owner)
                    and _mode(st)==0o600,"managed_supervisor_lock_invalid")
            try:fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
            except BlockingIOError:raise AdminFault("managed_supervisor_running") from None
            require(set(os.listdir(fd))=={"private","generations","current"},
                    "managed_restore_layout_unknown")
            private=_child(fd,"private",owner,0o700)
            try:
                required={"identity.json","journal","generations","staging","lock",SUPERVISOR_LOCK,"delivery"}
                require(required<=set(os.listdir(private))<=required|{CONTROL_RESERVE,CONTROL_STATE,CONTROL_INODES_DIR},
                        "managed_restore_layout_unknown")
                delivery=_child(private,"delivery",owner,0o700)
                try:require(not os.listdir(delivery),"managed_delivery_pending")
                finally:os.close(delivery)
            finally:os.close(private)
            # Never bootstrap/repair/normalize a cold source. Missing files
            # are corruption, not permission to create them.
            manager=SkillManager.__new__(SkillManager)
            try:
                manager.__init__(root,package_root,_existing_only=True)
                with manager._lock():
                    manager._validate_private_layout()
                    manager._current();manager._usage()
                    require(manager._control_status()["state"] in ("held","released","release_pending",
                            "allocation_unavailable"),"managed_control_restore_unknown")
                    records=manager._records()
                    require(all(r["phase"]=="terminal" for r in records),"managed_recovery_pending")
                    require(manager._cache_plan()["unknown_staging"]==0,"managed_restore_unknown_staging")
                    generation_ids=os.listdir(manager.generations)
                    require(all(is_hex(x,SHA) for x in generation_ids)
                            and {x+".json" for x in generation_ids}==set(os.listdir(manager.metadata)),
                            "managed_restore_generation_unknown")
                    for generation in generation_ids:
                        manager._verify_generation(manager._meta(generation))
                    yield manager
            finally:manager.close()
        finally:os.close(lock)
    finally:os.close(fd)

def validate_cold_snapshot(root,package_root=None):
    """Strict read-only validation for an already stopped isolated volume.

    No creation, permission normalization, login reads or CLI calls. An empty
    uninitialized managed root is allowed; all other layouts must be complete,
    retain verifiable journal commitments, and have no pending delivery or
    unresolved operation.
    """
    with _cold_manager(root,package_root) as manager:
        if manager is None:return None
        meta=manager._current()
        records=manager._records()
        journal=manager._terminal_summary(records)
        return {**_ref(meta),"skills":manager._inventory(meta),"instance_id":manager.instance_id,
                "previous_instances":list(manager.previous_instances),"journal":journal,
                "journal_count":len(journal),"journal_digest":commitment(journal),
                "generations":len(os.listdir(manager.generations)),
                "bytes_integrity":"verified","control_reserve":manager._control_status()}

def rearm_control_reserve(root,package_root=None):
    """Explicit offline rearm only; never auto-reallocate on service startup."""
    with _cold_manager(root,package_root) as manager:
        require(manager is not None,"managed_control_not_initialized")
        reserve=manager._control_status();state=reserve["state"]
        if state=="held":return reserve
        require(state in ("released","release_pending","allocation_unavailable"),
                "managed_control_rearm_unknown")
        needed_bytes=0 if reserve["allocated_bytes"] else CONTROL_BYTES
        needed_inodes=0 if reserve["allocated_inodes"] else CONTROL_INODES+1
        require(manager._free_ok(needed_bytes,needed_inodes),"managed_control_rearm_space")
        require(manager._usage()+needed_bytes<=MAX_VOLUME-RESERVED,"managed_storage_budget")
        if state=="allocation_unavailable":
            # A durable marker first makes an interrupted explicit rearm
            # distinguishable from a missing/unknown prior allocation.
            _write_json(manager.private,CONTROL_STATE,manager._reserve_marker("released","rearm_started"),manager.owner)
        if needed_bytes:require(manager._allocate_reserve_file(),"managed_control_rearm_unavailable")
        if needed_inodes:require(manager._allocate_inode_group(),"managed_control_rearm_unavailable")
        manager._reserve_allocated()
        require(manager._inode_count()==CONTROL_INODES,"managed_control_inode_group_invalid")
        _write_json(manager.private,CONTROL_STATE,manager._reserve_marker("held","rearmed"),manager.owner)
        require(manager._control_status()["state"]=="held","managed_control_rearm_uncertain")
        return manager._control_status()

def rotate_restored_identity(root,new_instance_id=None,package_root=None):
    """Explicit cold-restore helper, never exposed as a management operation.

    Caller must have isolated/stopped both containers. Only existing fully
    validated terminal state can be rotated. Historical journals and generations
    are preserved byte for byte; only the private identity record changes.
    An empty uninitialized root is left empty.
    """
    with _cold_manager(root,package_root) as manager:
        if manager is None:return None
        new=require_hex(new_instance_id or secrets.token_hex(16),ID,"managed_instance_id")
        history=[*manager.previous_instances,manager.instance_id]
        require(new not in history and len(history)<=128,"managed_instance_history")
        _write_json(manager.private,"identity.json",{"instance_id":new,"previous_instances":history},
                    manager.owner)
        return new
