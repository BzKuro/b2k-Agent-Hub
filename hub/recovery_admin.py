"""Trusted-host-only sealed archive and cold restore. No HTTP or model calls."""
import argparse
import ctypes
import hashlib
import io
import json
import os
from pathlib import Path, PurePosixPath
import re
import secrets
import shutil
import sqlite3
import stat
import sys
import tarfile
import tempfile
import time

from .maintenance import _assert_drained, _connect, protocol

MANIFEST = 'BACKUP-MANIFEST.json'
VOLUMES = ('data/hub', 'data/worker', 'data/outbox', 'data/managed')
REQUIRED = ('.env', 'data', 'data/hub', 'data/hub/hub.sqlite3', 'data/worker')
TOKEN = re.compile(r'[0-9a-f]{32}')
VERSION = re.compile(r'[0-9]+\.[0-9]+\.[0-9]+')
IMAGE = re.compile(r'sha256:[0-9a-f]{64}')
MAX_MANIFEST = 32 * 1024 * 1024


def _sha(f):
    h = hashlib.sha256()
    while True:
        chunk = f.read(1024 * 1024)
        if not chunk:
            return h.hexdigest()
        h.update(chunk)


def _entry_safe(name):
    if (not isinstance(name, str) or '\\' in name or '\x00' in name or
            any(part in ('', '.', '..') for part in name.split('/')) or
            name.startswith('/') or any(ord(ch) < 32 for ch in name)):
        raise ValueError('Invalid archive member path')
    return name == '.env' or name == 'data' or any(name == v or name.startswith(v + '/') for v in VOLUMES)


def _safe_link(name, target):
    # Allow only same-volume relative links. Extract them last; never walk
    # through links when restoring other data. Absolute links are not portable.
    if not target or '\\' in target or target.startswith('/') or '\x00' in target:
        raise ValueError('Unsafe archive link')
    scope = next((v for v in VOLUMES if name.startswith(v + '/')), None)
    if not scope:
        raise ValueError('Archive link must be within a volume')
    parts = name.split('/')[:-1]
    floor = len(scope.split('/'))
    for part in target.split('/'):
        if part in ('', '.'):
            continue
        if part == '..':
            if len(parts) <= floor:
                raise ValueError('Archive link escapes its volume')
            parts.pop()
        else:
            parts.append(part)
    if len(parts) < floor:
        raise ValueError('Unsafe archive link')


def _stat_entry(root, name):
    p = root / name
    info = p.lstat()
    mode = stat.S_IMODE(info.st_mode)
    if mode & 0o7000:
        raise ValueError('Archive contains special permission bits')
    entry = dict(path=name, mode=mode, uid=info.st_uid, gid=info.st_gid, mtime=int(info.st_mtime))
    if stat.S_ISDIR(info.st_mode):
        entry['type'] = 'directory'
    elif stat.S_ISREG(info.st_mode):
        fd = os.open(p, os.O_RDONLY | os.O_NOFOLLOW)
        with os.fdopen(fd, 'rb') as f:
            before = os.fstat(f.fileno())
            entry.update(type='file', size=before.st_size, sha256=_sha(f))
            after = os.fstat(f.fileno())
        if (before.st_ino, before.st_size, before.st_mtime_ns, before.st_ctime_ns) != (after.st_ino, after.st_size, after.st_mtime_ns, after.st_ctime_ns) or before.st_ino != info.st_ino:
            raise ValueError('Source changed during cold snapshot')
    elif stat.S_ISLNK(info.st_mode):
        link = os.readlink(p)
        _safe_link(name, link)
        entry.update(type='link', target=link)
    else:
        raise ValueError('Unsupported source file type (socket/device/etc.)')
    return entry


def _same_inventory(a,b):
    # Reading a coherent cold SQLite WAL can create/remove its transient SHM
    # index and change the parent directory timestamp. That mtime is not a
    # persistent database write; still compare every file byte/hash/mode and
    # all other metadata, and preserve the recorded directory mtime on restore.
    def normalized(rows):
        return [{k:v for k,v in row.items() if not (row['path']=='data/hub' and k=='mtime')} for row in rows]
    return normalized(a)==normalized(b)


def inventory(root):
    root = Path(root)
    entries = []
    def walk(name, recurse=True):
        if not _entry_safe(name):
            raise ValueError('Unsafe source path')
        # WAL belongs to the snapshot; SHM is a transient index regenerated
        # from the WAL, not part of persistent SQLite database contents.
        if name == 'data/hub/hub.sqlite3-shm':
            return
        item = _stat_entry(root, name)
        entries.append(item)
        if item['type'] == 'directory' and recurse:
            for child in sorted(os.scandir(root / name), key=lambda x: x.name):
                walk(name + '/' + child.name)
    walk('.env')
    walk('data', False)
    for v in VOLUMES:
        if (root / v).exists() or (root / v).is_symlink():
            walk(v)
    _validate_entries(entries)
    return entries


def _validate_entries(entries):
    if not isinstance(entries, list):
        raise ValueError('Malformed archive inventory')
    paths = {}
    for e in entries:
        if not isinstance(e, dict) or not _entry_safe(e.get('path')) or e['path'] in paths:
            raise ValueError('Invalid or duplicate inventory path')
        name=e['path']
        if any(type(e.get(k)) is not int or e[k] < 0 for k in ('mode','uid','gid','mtime')) or e['mode'] > 0o777:
            raise ValueError('Invalid inventory metadata')
        if e.get('type')=='file':
            if type(e.get('size')) is not int or e['size'] < 0 or not re.fullmatch(r'[0-9a-f]{64}',e.get('sha256','')):
                raise ValueError('Invalid inventory file')
        elif e.get('type')=='link':
            _safe_link(name,e.get('target',''))
        elif e.get('type')!='directory':
            raise ValueError('Invalid inventory type')
        paths[name]=e
    for name,e in paths.items():
        parent=str(PurePosixPath(name).parent)
        if parent != '.' and (parent not in paths or paths[parent]['type']!='directory'):
            raise ValueError('Archive member has no genuine parent directory')
    for name in REQUIRED:
        expected='file' if name in ('.env','data/hub/hub.sqlite3') else 'directory'
        if name not in paths or paths[name]['type'] != expected:
            raise ValueError('Incomplete archive')
    for volume in VOLUMES:
        if volume in paths and paths[volume]['type']!='directory':
            raise ValueError('Volume root is not a directory')
    if paths['.env']['mode'] & 0o077:
        raise ValueError('Configuration is not private')
    return paths


def _preserve_db_ownership(path,before):
    for p in (Path(path),Path(str(path)+'-wal'),Path(str(path)+'-shm')):
        if p.is_symlink():raise ValueError('Unexpected SQLite sidecar symlink')
        if p.exists() and (p.stat().st_uid,p.stat().st_gid)!=(before.st_uid,before.st_gid):
            os.chown(p,before.st_uid,before.st_gid)


def _check_database(path):
    before=Path(path).stat()
    con=_connect(path, True)
    try:
        if con.execute('PRAGMA integrity_check').fetchall() != [('ok',)] or con.execute('PRAGMA foreign_key_check').fetchone():
            raise ValueError('SQLite integrity/foreign key check failed')
    finally:
        con.close();_preserve_db_ownership(path,before)


def _empty_outbox(root):
    p=Path(root)/'data/outbox'
    if p.is_symlink() or (p.exists() and (not p.is_dir() or any(p.iterdir()))):
        raise ValueError('Unreconciled outbox; preserve evidence, do not archive as sealed')


def _require_source(root):
    root=Path(root)
    for name in ('data','data/hub','data/worker'):
        p=root/name
        if p.is_symlink() or not p.is_dir():raise ValueError('Unsafe source volume')
    path=root/'data/hub/hub.sqlite3'
    if path.is_symlink() or not path.is_file():raise ValueError('Unsafe database path')
    return path


def _cold_managed(root, legacy=False):
    managed=Path(root)/'data/managed'
    if legacy:
        if managed.exists() or managed.is_symlink():
            raise ValueError('Legacy database with unexpected managed volume; inspect before archive')
        return None
    if managed.is_symlink() or (managed.exists() and not managed.is_dir()):
        raise ValueError('Unsafe managed volume')
    if not managed.exists():return None
    from worker.admin_store import validate_cold_snapshot
    return validate_cold_snapshot(managed.resolve())


def sealed_state(root, *, legacy=False):
    root=Path(root)
    path=_require_source(root)
    _empty_outbox(root)
    if protocol(path)!=('legacy' if legacy else 'v040'):
        raise ValueError('Unexpected backup admission schema')
    con=_connect(path, True)
    try:
        _assert_drained(con,legacy=legacy)
        if legacy:
            row=con.execute("SELECT value FROM settings WHERE key='backup_lock'").fetchone()
            epoch=json.loads(row[0]) if row else ''
        else:
            mode,epoch=con.execute("SELECT mode,epoch FROM mgmt_admission WHERE id=1").fetchone()
            if mode!='sealed':raise ValueError('Database is not sealed')
        if not TOKEN.fullmatch(epoch):raise ValueError('Missing durable freeze epoch')
        _cold_managed(root,legacy=legacy)
        return epoch
    finally:con.close()


def prepare_legacy(root, token):
    """Caller has already stopped both version-matched service containers.
    Legacy does not have a full HTTP fence; caller keeps ingress physically shut.
    """
    path=_require_source(root)
    if protocol(path)!='legacy' or not TOKEN.fullmatch(token):raise ValueError('Invalid legacy freeze')
    _empty_outbox(root)
    before=path.stat()
    con=_connect(path)
    try:
        with con:
            con.execute('BEGIN IMMEDIATE')
            _assert_drained(con,legacy=True)
            old=con.execute("SELECT value FROM settings WHERE key='backup_lock'").fetchone()
            old=json.loads(old[0]) if old else ''
            # Never overwrite an unrelated gate. A validated existing legacy
            # lock is already sufficient after independent external isolation.
            if old:
                if not TOKEN.fullmatch(old):raise ValueError('Invalid old backup gate')
                return old
            con.execute("INSERT INTO settings(key,value) VALUES('backup_lock',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",(json.dumps(token),))
            return token
    finally:
        con.close();_preserve_db_ownership(path,before)


def prepare_upgrade(root, path, images=None):
    """Verify exact cold source, then put existing modern DB into migration.
    Caller has independently stopped old containers and closed all ingress.
    The old token remains intact for legitimate in-place upgrade.
    """
    payload=verify_source(root,path)
    if images is not None and payload.get('images')!=images:
        raise ValueError('Actual stopped service image identities differ from final snapshot')
    if payload['legacy']:
        return payload  # legacy backup_lock carries forward at schema init
    path=Path(root)/'data/hub/hub.sqlite3'
    before=path.stat()
    con=_connect(path)
    try:
        with con:
            con.execute('BEGIN IMMEDIATE')
            _assert_drained(con)
            row=con.execute("SELECT mode,epoch FROM mgmt_admission WHERE id=1").fetchone()
            if row!=('sealed',payload['epoch']):raise ValueError('Sealed epoch changed')
            con.execute("UPDATE mgmt_admission SET mode='recovery',epoch=?,worker_quiescent='{}' WHERE id=1",(secrets.token_hex(16),))
            con.execute("UPDATE mgmt_meta SET enabled=0,revision=revision+1 WHERE id=1")
            from .management import audit
            audit(con,"local","maintenance.migrate",payload['epoch'],"recovery")
    finally:
        con.close();_preserve_db_ownership(path,before)
    return payload


def check_recovery(root):
    root=Path(root);path=_require_source(root)
    fields=dict(line.split('=',1) for line in (root/'.env').read_text().splitlines() if '=' in line)
    if fields.get('RESTORE_PENDING')!='1' or fields.get('RESTORE_EXTERNAL_UNVERIFIED') not in ('0','1'):
        raise ValueError('Not a prepared cold restore')
    _empty_outbox(root);_check_database(path)
    legacy=protocol(path)=='legacy'
    con=_connect(path,True)
    try:
        _assert_drained(con,legacy=legacy)
        if legacy:
            lock=con.execute("SELECT value FROM settings WHERE key='backup_lock'").fetchone()
            if not lock or not TOKEN.fullmatch(json.loads(lock[0])):raise ValueError('Legacy restore has no gate')
        elif con.execute("SELECT mode FROM mgmt_admission WHERE id=1").fetchone()!=('recovery',):
            raise ValueError('Restored database lacks recovery gate')
        if con.execute("SELECT 1 FROM auth WHERE kind!='client' LIMIT 1").fetchone():
            raise ValueError('Restored credentials not invalidated')
    finally:con.close()


def _tarinfo(e):
    t=tarfile.TarInfo(e['path'])
    t.mode,t.uid,t.gid,t.mtime=e['mode'],e['uid'],e['gid'],e['mtime']
    if e['type']=='directory':t.type=tarfile.DIRTYPE
    elif e['type']=='link':t.type=tarfile.SYMTYPE;t.linkname=e['target']
    else:t.size=e['size']
    return t


def _private_archive(path):
    p=Path(path)
    st=p.lstat()
    if not stat.S_ISREG(st.st_mode) or stat.S_IMODE(st.st_mode) & 0o077:
        raise ValueError('Archive must be a private regular file')


def _load_manifest(tar):
    files=tar.getmembers()
    man=[x for x in files if x.name==MANIFEST]
    if len(man)!=1 or not man[0].isfile() or not 0<man[0].size<=MAX_MANIFEST:
        raise ValueError('Missing bounded archive manifest')
    payload=json.load(tar.extractfile(man[0]))
    if (payload.get('format')!=1 or not VERSION.fullmatch(payload.get('version','')) or
        not TOKEN.fullmatch(payload.get('epoch','')) or type(payload.get('legacy')) is not bool):
        raise ValueError('Unknown archive manifest')
    images=payload.get('images',{})
    if images and (not isinstance(images,dict) or set(images)!= {'hub','worker'} or not all(isinstance(v,str) and IMAGE.fullmatch(v) for v in images.values())):
        raise ValueError('Invalid archive image identities')
    entries=_validate_entries(payload.get('entries'))
    seen=set()
    for member in files:
        if member.name==MANIFEST:continue
        e=entries.get(member.name)
        if (not e or member.name in seen or member.mode!=e['mode'] or member.uid!=e['uid'] or
            member.gid!=e['gid'] or int(member.mtime)!=e['mtime']):
            raise ValueError('Archive inventory does not match members')
        seen.add(member.name)
        if e['type']=='file':
            if not member.isreg() or member.size!=e['size'] or _sha(tar.extractfile(member))!=e['sha256']:
                raise ValueError('Archive file digest mismatch')
        elif e['type']=='directory':
            if not member.isdir():raise ValueError('Archive directory mismatch')
        elif not member.issym() or member.linkname!=e['target']:
            raise ValueError('Archive link mismatch')
    if seen!=set(entries):raise ValueError('Archive member missing')
    return payload


def verify(path):
    _private_archive(path)
    with tarfile.open(path,'r:gz') as tar:return _load_manifest(tar)


def _sync_dir(p):
    fd=os.open(p,os.O_DIRECTORY|os.O_RDONLY)
    try:os.fsync(fd)
    finally:os.close(fd)


def archive(root, target, version, legacy=False, images=None):
    root=Path(root).resolve();target=Path(target)
    if not target.is_absolute() or not VERSION.fullmatch(version):raise ValueError('Invalid cold snapshot target/version')
    if target.exists() or target.is_symlink():raise ValueError('Backup target exists')
    if target.parent.resolve().is_relative_to(root/'data'):raise ValueError('Snapshot must be outside data')
    epoch=sealed_state(root,legacy=legacy)
    _check_database(root/'data/hub/hub.sqlite3')
    entries=inventory(root)
    payload=dict(format=1,version=version,epoch=epoch,legacy=legacy,created=int(time.time()),entries=entries,managed=_cold_managed(root,legacy=legacy))
    if images is not None:payload['images']=images
    raw=json.dumps(payload,ensure_ascii=True,sort_keys=True,separators=(',',':')).encode()
    if len(raw)>MAX_MANIFEST:raise ValueError('Snapshot inventory exceeds supported bound')
    fd,tmp=tempfile.mkstemp(prefix='.agent-hub-sealed-',dir=target.parent)
    try:
        with os.fdopen(fd,'wb') as stream:
            with tarfile.open(fileobj=stream,mode='w:gz') as t:
                for e in entries:
                    info=_tarinfo(e)
                    if info.isreg():
                        with os.fdopen(os.open(root/e['path'],os.O_RDONLY|os.O_NOFOLLOW),'rb') as f:t.addfile(info,f)
                    else:t.addfile(info)
                info=tarfile.TarInfo(MANIFEST);info.mode=0o600;info.size=len(raw);t.addfile(info,io.BytesIO(raw))
            stream.flush();os.fsync(stream.fileno())
        verify(tmp)
        if not _same_inventory(inventory(root),entries) or sealed_state(root,legacy=legacy)!=epoch:
            raise ValueError('Source changed while sealed')
        # No-clobber publication, on the same filesystem as target.
        os.link(tmp,target,follow_symlinks=False);_sync_dir(target.parent)
    finally:
        Path(tmp).unlink(missing_ok=True)
    return payload


def verify_source(root,path):
    payload=verify(path)
    if (sealed_state(root,legacy=payload['legacy'])!=payload['epoch'] or
        _cold_managed(root,legacy=payload['legacy'])!=payload.get('managed') or
        not _same_inventory(inventory(root),payload['entries'])):
        raise ValueError('Current source is not the exact sealed snapshot')
    return payload


def _set_metadata(path,e):
    s=path.lstat()
    if s.st_uid!=e['uid'] or s.st_gid!=e['gid']:
        os.chown(path,e['uid'],e['gid'],follow_symlinks=False)
    if e['type']!='link':os.chmod(path,e['mode'])
    os.utime(path,(e['mtime'],e['mtime']),follow_symlinks=False)


def _extract(tar,payload,root):
    entries=payload['entries'];members={m.name:m for m in tar.getmembers()}
    for e in sorted((i for i in entries if i['type']=='directory'),key=lambda i:i['path'].count('/')):
        (root/e['path']).mkdir(mode=0o700)
    for e in (i for i in entries if i['type']=='file'):
        path=root/e['path']
        with path.open('xb') as f:
            shutil.copyfileobj(tar.extractfile(members[e['path']]),f,1024*1024);f.flush();os.fsync(f.fileno())
        _set_metadata(path,e)
    for e in (i for i in entries if i['type']=='link'):
        path=root/e['path'];path.symlink_to(e['target']);_set_metadata(path,e)
    for e in sorted((i for i in entries if i['type']=='directory'),key=lambda i:i['path'].count('/'),reverse=True):
        path=root/e['path'];_set_metadata(path,e);_sync_dir(path)
    if inventory(root)!=entries:raise ValueError('Extracted archive inventory mismatch')


def _replace_config(root):
    # Never revive a historical password. Generate fresh internal credentials;
    # retained third-party credentials require operator verification, not a
    # claim of revocation. Deliberately do not print passwords to logs here.
    p=root/'.env'
    fields={
        'ADMIN_PASSWORD':secrets.token_hex(32), 'WORKER_TOKEN':secrets.token_hex(32),
        'HUB_IMAGE_ID':'', 'WORKER_IMAGE_ID':'', 'RESTORE_PENDING':'1', 'RESTORE_EXTERNAL_UNVERIFIED':'1',
    }
    lines=[line for line in p.read_text().splitlines() if re.sub(r'^export\s+', '', line.strip()).split('=',1)[0].strip() not in fields]
    lines += [k+'='+v for k,v in fields.items()]
    uid,gid=p.stat().st_uid,p.stat().st_gid
    fd,tmp=tempfile.mkstemp(prefix='.env-restore-',dir=root)
    try:
        with os.fdopen(fd,'w') as f:f.write('\n'.join(lines)+'\n');f.flush();os.fsync(f.fileno())
        os.chmod(tmp,0o600)
        if (uid,gid)!=(os.geteuid(),os.getegid()):os.chown(tmp,uid,gid)
        os.replace(tmp,p);_sync_dir(root)
    finally:Path(tmp).unlink(missing_ok=True)


def _invalidate(root,legacy):
    path=root/'data/hub/hub.sqlite3';before=path.stat()
    conn=_connect(path)
    conn.row_factory=sqlite3.Row
    try:
        with conn:
            conn.execute('BEGIN IMMEDIATE')
            _assert_drained(conn,legacy=legacy)
            # Old recognized clients are historical metadata, not credentials.
            conn.execute("DELETE FROM auth WHERE kind!='client'")
            if legacy:
                conn.execute("UPDATE settings SET value=? WHERE key='backup_lock'",(json.dumps(secrets.token_hex(16)),))
            else:
                from .management import invalidate_restored_state
                invalidate_restored_state(conn)
            conn.execute("DELETE FROM worker_builds")
            conn.execute("DELETE FROM workers")
        # Flush the mutation before ending the cold transaction. No network
        # process is running; preserve original DB ownership and permissions.
        rc=conn.execute('PRAGMA wal_checkpoint(TRUNCATE)').fetchone()
        if rc and rc[0]:raise ValueError('Could not checkpoint restored database')
    finally:conn.close()
    _preserve_db_ownership(path,before)
    _check_database(path);_sync_dir(path.parent)


def restore(path,target,*,offline=False):
    if not offline:raise ValueError('Explicit isolated/offline recovery required')
    path=Path(path);target=Path(target)
    if not path.is_absolute() or not target.is_absolute() or target.exists() or target.is_symlink():
        raise ValueError('Restore requires an absolute archive and a new destination')
    _private_archive(path)
    staging=Path(tempfile.mkdtemp(prefix='.agent-hub-restore-',dir=target.parent))
    try:
        with tarfile.open(path,'r:gz') as tar:
            payload=_load_manifest(tar);_extract(tar,payload,staging)
        if (sealed_state(staging,legacy=payload['legacy'])!=payload['epoch'] or
            _cold_managed(staging,legacy=payload['legacy'])!=payload.get('managed')):
            raise ValueError('Historical snapshot was not sealed or managed state differs')
        _check_database(staging/'data/hub/hub.sqlite3')
        _replace_config(staging)
        managed=staging/'data/managed'
        if managed.exists() and not payload['legacy']:
            from worker.admin_store import rotate_restored_identity
            rotate_restored_identity(managed)
        _invalidate(staging,payload['legacy'])
        # No service started. A restored old schema keeps its legacy lock; a
        # modern schema has a fresh recovery epoch and disabled management.
        _sync_dir(staging)
        if target.exists() or target.is_symlink():raise ValueError('Restore destination appeared')
        # Linux trusted-host recovery: atomically refuse any concurrently
        # created destination, even an empty directory (plain rename can replace it).
        rename=ctypes.CDLL(None,use_errno=True).renameat2
        rename.argtypes=(ctypes.c_int,ctypes.c_char_p,ctypes.c_int,ctypes.c_char_p,ctypes.c_uint)
        rename.restype=ctypes.c_int
        if rename(-100,os.fsencode(staging),-100,os.fsencode(target),1)!=0:
            err=ctypes.get_errno();raise OSError(err,os.strerror(err))
        _sync_dir(target.parent)
    finally:
        if staging.exists():shutil.rmtree(staging)
    return payload


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('action',choices=('archive','verify','verify-source','prepare-legacy','prepare-upgrade','check-recovery','restore'))
    p.add_argument('path');p.add_argument('other',nargs='?');p.add_argument('--version')
    p.add_argument('--legacy',action='store_true');p.add_argument('--confirm-offline',action='store_true')
    p.add_argument('--hub-image-id');p.add_argument('--worker-image-id')
    a=p.parse_args()
    try:
        images=None
        if a.action in ('archive','prepare-upgrade'):
            if not IMAGE.fullmatch(a.hub_image_id or '') or not IMAGE.fullmatch(a.worker_image_id or ''):
                raise ValueError('Actual immutable service image IDs are required')
            images={'hub':a.hub_image_id,'worker':a.worker_image_id}
        if a.action=='verify':result=verify(a.path)
        elif a.action=='verify-source':result=verify_source(a.path,a.other)
        elif a.action=='prepare-upgrade':
            if not a.confirm_offline:raise ValueError('Confirm physical service stop and ingress isolation')
            result=prepare_upgrade(a.path,a.other,images)
        elif a.action=='check-recovery':
            if not a.confirm_offline:raise ValueError('Confirm recovery installation is offline')
            check_recovery(a.path);print('Verified isolated recovery gate');return 0
        elif a.action=='prepare-legacy':
            if not a.confirm_offline:raise ValueError('Confirm physical service stop and ingress isolation')
            print(prepare_legacy(a.path,a.other));return 0
        elif a.action=='archive':
            if not a.confirm_offline:raise ValueError('Confirm sealed services are stopped')
            result=archive(a.path,a.other,a.version,a.legacy,images)
        else:result=restore(a.path,a.other,offline=a.confirm_offline)
        print('Verified private snapshot: version '+result['version']+' epoch '+result['epoch'])
    except (OSError,sqlite3.Error,ValueError,TypeError,KeyError,AttributeError,RuntimeError,tarfile.TarError) as exc:
        print('Cold maintenance failed: '+str(exc),file=sys.stderr);return 1
    return 0

if __name__=='__main__':sys.exit(main())
