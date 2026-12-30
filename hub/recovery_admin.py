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
RECOVERY_PROOF = '.recovery-managed-proof.json'
RECOVERY_BINDING_KEY = 'restore_recovery_proof'
_NO_EXPECTED = object()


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


def _managed_binding(conn, root, legacy=False, expected=_NO_EXPECTED):
    """Cold Hub and Worker evidence must refer to the same history.

    A valid archive of each half is not sufficient if they came from different
    cutoffs. Only confirmed terminal receipts and their exact local journal
    commitments may cross this boundary. No credentials or result text is read
    from the Worker. Historical identities are retained as lineage.
    """
    proof=_cold_managed(root,legacy=legacy)
    if expected is not _NO_EXPECTED and proof!=expected:
        raise ValueError('Recovered cold Worker volume differs from verified recovery proof')
    if legacy:return proof
    return _bind_managed_db(conn,proof,expected)


def _bind_managed_db(conn,proof,expected=_NO_EXPECTED):
    from .admin_protocol import WORKER_OPS, HUB_OPS, TERMINAL, canonical
    conn.row_factory=sqlite3.Row
    w=conn.execute("SELECT instance_id,inventory FROM mgmt_worker WHERE id=1").fetchone()
    operations=conn.execute("SELECT * FROM mgmt_ops").fetchall()
    if any(r['operation'] not in WORKER_OPS and r['operation'] not in HUB_OPS and r['operation']!='owner.config' for r in operations):
        raise ValueError('Unknown management operation in cold database')
    tracked={r['op_id']:r for r in operations if r['operation'] in WORKER_OPS}
    receipts={r['op_id']:r for r in conn.execute("SELECT * FROM mgmt_receipts")}
    if proof is None:
        # Absence is allowed only for provably never-initialized management.
        history=conn.execute("SELECT 1 FROM mgmt_audit WHERE effect IN ('management.enable','management.disable','worker.new_boot') LIMIT 1").fetchone()
        if (w or tracked or receipts or history or conn.execute("SELECT 1 FROM mgmt_worker_boots LIMIT 1").fetchone()
                or conn.execute("SELECT enabled FROM mgmt_meta WHERE id=1").fetchone()[0]):
            raise ValueError('Initialized management state has no verified cold Worker volume')
        return None
    if not w:
        # A historical restore deliberately clears registration. The newly
        # rotated volume can be matched to its private recovery proof until
        # the first new Worker registration; ordinary sealed DBs cannot use
        # this exception.
        if expected is _NO_EXPECTED:raise ValueError('Cold Worker instance has no Hub registration')
    else:
        if proof.get('instance_id')!=w['instance_id']:
            raise ValueError('Cold Worker instance does not match Hub registration')
        inv=json.loads(w['inventory'])
        if _active_anchor(proof)!=_active_anchor({**inv,'instance_id':w['instance_id']}):
            raise ValueError('Cold Worker inventory or terminal journal does not match Hub registration')
    lineage=[proof['instance_id'],*proof['previous_instances']]
    local={row['op_id']:row for row in proof['journal']}
    if (len(local)!=len(proof['journal']) or len(local)!=proof['journal_count'] or
            proof['journal_digest']!=hashlib.sha256(canonical(proof['journal'])).hexdigest()):
        raise ValueError('Invalid cold Worker terminal journal summary')

    # Every Hub-confirmed receipt needs the exact corresponding terminal
    # Worker evidence (including the immutable op identity and old boot).
    for op_id,rr in receipts.items():
        op=tracked.get(op_id);record=local.get(op_id)
        if not op or not record or record['instance_id'] not in lineage:
            raise ValueError('Hub-confirmed receipt has no matching cold Worker journal')
        if (rr['permit_id']!=record['permit_id'] or rr['fingerprint']!=record['fingerprint'] or
                rr['commitment']!=record['journal_commitment'] or rr['receipt_digest']!=record['receipt_digest'] or
                rr['outcome']!=record['outcome'] or op['state']!=rr['outcome'] or
                op['actor_key']!=rr['actor_key'] or op['request_id']!=rr['request_id']):
            raise ValueError('Hub-confirmed receipt differs from cold Worker journal')

    # Reverse binding prevents a valid but foreign or newer local journal
    # from being silently archived alongside an older legitimate Hub DB.
    for op_id,record in local.items():
        op=tracked.get(op_id)
        if (not op or op['state'] not in TERMINAL or record['instance_id'] not in lineage or
                any(op[key]!=record[key] for key in ('instance_id','boot_id','fingerprint','operation'))):
            raise ValueError('Cold Worker journal does not match terminal Hub operation')
        for key,field in (('before_ref','before'),('after_ref','after')):
            if ((op['permit_id'] or record['permit_id']) and not op[key] or
                    op[key] and json.loads(op[key])!=record[field]):
                raise ValueError('Cold Worker journal reference differs from Hub operation')
        if record['permit_id']:
            if (op_id not in receipts or op['permit_id']!=record['permit_id'] or
                    op['restore_epoch']!=record['restore_epoch']):
                raise ValueError('Cold Worker permit has no confirmed matching Hub receipt')
        else:
            # Local prepare was not followed by a persisted permit. Hub may
            # have emitted a permit whose reply was lost, but only its exact
            # verified no-effect commitment permits that special closure.
            result=json.loads(op['result'])
            if (op_id in receipts or record['outcome']!='failed_no_effect' or record['applied'] or
                    op['state'] not in ('failed_no_effect','expired_unapplied','cancelled_unapplied')):
                raise ValueError('Invalid no-permit terminal journal')
            marker=result.get('journal_commitment')
            if marker and marker!=record['journal_commitment']:
                raise ValueError('Hub no-effect commitment differs from cold journal')
            if op['permit_id'] and (op['state']!='failed_no_effect' or not marker or result.get('code')!='worker_proved_no_permit_applied'):
                raise ValueError('Hub permit without exact durable no-effect evidence')

    # Claimed but never executed work can be terminal without a Worker
    # journal. A confirmed/applied or permitted effect cannot.
    for op_id,op in tracked.items():
        result=json.loads(op['result'])
        if op['state'] in ('committed_confirmed','rolled_back_confirmed') and op_id not in receipts:
            raise ValueError('Confirmed Worker operation lacks Hub receipt')
        if (op['permit_id'] or result.get('journal_commitment')) and op_id not in local:
            raise ValueError('Hub terminal operation lacks required cold journal')
    return proof


def _sealed_snapshot(root, *, legacy=False):
    root=Path(root)
    path=_require_source(root)
    _empty_outbox(root)
    if protocol(path)!=('legacy' if legacy else 'v040'):
        raise ValueError('Unexpected backup admission schema')
    con=_connect(path, True)
    try:
        # Consistent DB view while verifying the physically stopped Worker.
        con.execute('BEGIN')
        _assert_drained(con,legacy=legacy)
        if legacy:
            row=con.execute("SELECT value FROM settings WHERE key='backup_lock'").fetchone()
            epoch=json.loads(row[0]) if row else ''
        else:
            mode,epoch=con.execute("SELECT mode,epoch FROM mgmt_admission WHERE id=1").fetchone()
            if mode!='sealed':raise ValueError('Database is not sealed')
        if not TOKEN.fullmatch(epoch):raise ValueError('Missing durable freeze epoch')
        proof=_managed_binding(con,root,legacy=legacy)
        return epoch,proof
    finally:con.close()


def sealed_state(root, *, legacy=False):
    return _sealed_snapshot(root,legacy=legacy)[0]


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


def prepare_upgrade(root, path, images=None, auto=None):
    """Verify exact cold source, then put existing modern DB into migration.
    Caller has independently stopped old containers and closed all ingress.
    The old token remains intact for legitimate in-place upgrade.
    """
    payload=verify_source(root,path)
    if images is not None and payload.get('images')!=images:
        raise ValueError('Actual stopped service image identities differ from final snapshot')
    archive_path=Path(path)
    path=Path(root)/'data/hub/hub.sqlite3'
    if auto is not None:
        if (payload['legacy'] or not TOKEN.fullmatch(auto.get('nonce','')) or
                not re.fullmatch(r'[0-9a-f]{64}',auto.get('source','')) or
                not VERSION.fullmatch(auto.get('release','')) or
                payload['epoch']!=auto['nonce']):
            raise ValueError('Invalid automatic in-place upgrade binding')
        with open(archive_path,'rb') as f: auto={**auto,'archive':_sha(f)}
        _validate_auto(auto)
    if payload['legacy']:
        # Write a reviewed legacy in-place binding to the existing settings
        # table, while physically stopped. This is not historical restore;
        # legitimate old jobs OAuth remains intact, even if an earlier old
        # version restore had left a consumed historical proof file.
        before=path.stat();con=_connect(path)
        try:
            with con:
                con.execute('BEGIN IMMEDIATE');_assert_drained(con,legacy=True)
                row=con.execute("SELECT value FROM settings WHERE key='backup_lock'").fetchone()
                if not row or json.loads(row[0])!=payload['epoch']:raise ValueError('Legacy sealed epoch changed')
                _save_binding(con,{'kind':'inplace_legacy','epoch':payload['epoch'],'restore_epoch':''})
        finally:con.close();_preserve_db_ownership(path,before)
        return payload
    before=path.stat()
    con=_connect(path)
    try:
        with con:
            con.execute('BEGIN IMMEDIATE')
            _assert_drained(con)
            row=con.execute("SELECT mode,epoch FROM mgmt_admission WHERE id=1").fetchone()
            if row!=('sealed',payload['epoch']):raise ValueError('Sealed epoch changed')
            con.row_factory=sqlite3.Row
            from .admin_auth import downgrade_management
            # In-place upgrade keeps legitimate jobs authority. Management
            # and all unexchanged management consent are permanently revoked,
            # even if the candidate resolves to the same image IDs.
            downgrade_management(con)
            next_epoch=secrets.token_hex(16)
            con.execute("UPDATE mgmt_admission SET mode='recovery',epoch=?,worker_quiescent='{}' WHERE id=1",(next_epoch,))
            con.execute("UPDATE mgmt_meta SET enabled=0,revision=revision+1 WHERE id=1")
            restore_epoch=con.execute('SELECT restore_epoch FROM mgmt_meta WHERE id=1').fetchone()[0]
            _save_binding(con,{'kind':'inplace','epoch':next_epoch,'restore_epoch':restore_epoch,'inventory':_active_anchor(payload.get('managed')),**({'auto':auto} if auto is not None else {})})
            from .management import audit
            audit(con,"local","maintenance.migrate",payload['epoch'],"recovery")
    finally:
        con.close();_preserve_db_ownership(path,before)
    return payload


def _active_anchor(proof):
    if proof is None:return None
    from .admin_protocol import snapshot_ref, PACKAGE_DIGESTS, MAX_RECEIPTS, canonical
    ref=snapshot_ref({k:proof[k] for k in ('generation','digest')})
    identity=proof.get('instance_id');skills=proof.get('skills')
    if not TOKEN.fullmatch(identity or '') or not isinstance(skills,list) or len(skills)!=len(PACKAGE_DIGESTS):
        raise ValueError('Invalid sealed Worker active anchor')
    result=[]
    for row in skills:
        if (not isinstance(row,dict) or set(row)!={'skill_id','package_digest','installed','enabled'} or
                row['skill_id'] not in PACKAGE_DIGESTS or row['package_digest']!=PACKAGE_DIGESTS[row['skill_id']] or
                type(row['installed']) is not bool or type(row['enabled']) is not bool or row['enabled'] and not row['installed']):
            raise ValueError('Invalid sealed Worker Skill anchor')
        result.append(row)
    if {row['skill_id'] for row in result}!=set(PACKAGE_DIGESTS):raise ValueError('Invalid sealed Worker Skill inventory')
    count=proof.get('journal_count');digest=proof.get('journal_digest')
    if (type(count) is not int or not 0<=count<=MAX_RECEIPTS or not isinstance(digest,str) or
            not re.fullmatch(r'[0-9a-f]{64}',digest) or count==0 and digest!=hashlib.sha256(canonical([])).hexdigest()):
        raise ValueError('Invalid sealed Worker terminal journal anchor')
    return {**ref,'instance_id':identity,'skills':sorted(result,key=lambda row:row['skill_id']),
            'journal_count':count,'journal_digest':digest}


def _save_binding(conn,binding):
    conn.execute("INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                 (RECOVERY_BINDING_KEY,json.dumps(binding,sort_keys=True)))


def _validate_auto(auto):
    if (not isinstance(auto,dict) or set(auto) not in ({'nonce','source','release','archive'}, {'nonce','source','release','archive','config'}) or
            not TOKEN.fullmatch(auto['nonce']) or not VERSION.fullmatch(auto['release']) or
            any(not re.fullmatch(r'[0-9a-f]{64}',auto[k]) for k in ('source','archive','config') if k in auto)):
        raise ValueError('Invalid automatic upgrade proof')


def config_digest(config):
    return hashlib.sha256(json.dumps(config,sort_keys=True,separators=(',',':')).encode()).hexdigest()


def _validate_completion(value):
    if (not isinstance(value,dict) or set(value)!={'hub','worker','cli'} or
            any(not isinstance(value[k],str) or not IMAGE.fullmatch(value[k]) for k in ('hub','worker')) or
            not isinstance(value['cli'],str) or not re.fullmatch(r'\d+\.\d+\.\d+(?:[-+][\w.+-]+)?',value['cli'])):
        raise ValueError('Invalid durable automatic completion receipt')


def read_auto_marker(path):
    # Keep the historical mode/tls/caddy fields: they are part of old
    # exact completion proofs. New installer writes only HTTPS/loopback,
    # tls=0 and an empty proxy marker; old records are never rewritten.
    fd=os.open(path,os.O_RDONLY|os.O_NOFOLLOW)
    with os.fdopen(fd,'rb') as f:
        st=os.fstat(f.fileno())
        if (not stat.S_ISREG(st.st_mode) or st.st_uid!=os.geteuid() or
                stat.S_IMODE(st.st_mode)!=0o600 or st.st_nlink!=1 or not 0<st.st_size<=4096):
            raise ValueError('Unsafe automatic marker')
        raw=f.read(4097)
    value=json.loads(raw)
    if (not isinstance(value,dict) or set(value)!={'nonce','tree','release','caddy','config'} or
            not TOKEN.fullmatch(value['nonce']) or not re.fullmatch(r'[0-9a-f]{64}',value['tree']) or
            not VERSION.fullmatch(value['release']) or value['caddy'] not in ('','caddy')):
        raise ValueError('Invalid automatic marker identity')
    cfg=value['config']
    if (not isinstance(cfg,dict) or set(cfg)!={'mode','url','port','bind','tls','cli'} or
            any(not isinstance(v,str) or not v or len(v)>512 or any(ord(c)<32 for c in v) for v in cfg.values()) or
            cfg['mode'] not in ('setup','https') or cfg['tls'] not in ('0','1') or
            not cfg['port'].isdigit() or not 1<=int(cfg['port'])<=65535):
        raise ValueError('Invalid automatic marker configuration')
    return value


def completion_receipt(conn,binding):
    # Original epoch is not the current admission epoch: ordinary backups and
    # independent health stops legitimately rotate it. New versions persist
    # the receipt inside the private binding in the same release transaction.
    if 'completion' in binding:
        return binding['completion']
    row=conn.execute("SELECT detail FROM mgmt_audit WHERE effect='maintenance.release-inplace' AND target=? AND state='open' ORDER BY seq DESC LIMIT 1",(binding['epoch'],)).fetchone()
    if not row:raise ValueError('Old automatic completion evidence unavailable; keep ingress closed')
    result=json.loads(row[0]);_validate_completion(result)
    return result


def require_unstarted_marker(root,marker_path):
    """Only a pre-freeze marker may lack its archive while admission is open."""
    marker=read_auto_marker(marker_path)
    with _connect(_require_source(root),True) as con:
        mode=con.execute("SELECT mode,epoch FROM mgmt_admission WHERE id=1").fetchone()
        b=_load_binding(con)
        started=con.execute("SELECT 1 FROM mgmt_audit WHERE target=? AND effect IN ('maintenance.freeze','maintenance.seal') LIMIT 1",(marker['nonce'],)).fetchone()
        if (not mode or mode[0]!='open' or mode[1]==marker['nonce'] or started or
                b and b.get('auto',{}).get('nonce')==marker['nonce']):
            raise ValueError('Automatic transaction has missing original archive; keep ingress closed')

def completed_marker(root, marker_path, images, release, cli, runtime_config):
    """Check a completed historical marker without comparing live task bytes
    with the old archive or trusting the new checkout as the old version."""
    root=Path(root);marker=read_auto_marker(marker_path);cfg=marker['config']
    old=root/('.agent-hub-backup.'+marker['nonce']+'.tar.gz')
    payload=verify(old)
    with old.open('rb') as f: arc=_sha(f)
    path=_require_source(root)
    with _connect(path,True) as con:
        con.execute('BEGIN')
        b=_load_binding(con)
        state=con.execute("SELECT mode FROM mgmt_admission WHERE id=1").fetchone()
        meta=con.execute("SELECT restore_epoch,hub_image_id,worker_image_id FROM mgmt_meta WHERE id=1").fetchone()
        lock=con.execute("SELECT value FROM settings WHERE key='backup_lock'").fetchone()
        if (not state or state[0]!='open' or not b or b['kind']!='inplace' or
                not meta or b['restore_epoch']!=meta[0] or lock and json.loads(lock[0]) or
                payload['legacy'] or payload['epoch']!=marker['nonce']):
            raise ValueError('No matching completed automatic transaction; keep ingress closed')
        proof={'nonce':marker['nonce'],'source':marker['tree'],'release':marker['release'],'archive':arc}
        if 'config' in b.get('auto',{}):proof['config']=config_digest(cfg)
        if b.get('auto')!=proof:
            raise ValueError('Old automatic marker/archive does not match its binding')
        receipt=completion_receipt(con,b)
        if (release!=marker['release'] or cli!=cfg['cli'] or
                receipt!={**images,'cli':cli} or tuple(meta[1:])!=(images['hub'],images['worker'])):
            raise ValueError('Completed automatic images, release or CLI differ')
        fields=dict(line.split('=',1) for line in (root/'.env').read_text().splitlines() if '=' in line)
        expected={'HUB_MODE':cfg['mode'],'HUB_BASE_URL':cfg['url'],'HUB_PORT':cfg['port'],
                  'HUB_BIND':cfg['bind'],'CODEBUDDY_VERSION':cfg['cli'],
                  'HUB_IMAGE_ID':images['hub'],'WORKER_IMAGE_ID':images['worker']}
        if any(fields.get(k)!=v for k,v in expected.items()) or runtime_config!=expected:
            raise ValueError('Completed deployment configuration differs from marker')
        return b['epoch']


def publish_auto_marker(path, value=None, previous=None):
    """Only the trusted installer uses this under its process-wide flock.
    Replace a proved completed marker atomically, or remove it durably.
    A crash before replacement leaves the original intent available."""
    path=Path(path)
    if previous is not None and read_auto_marker(path)!=previous:
        raise ValueError('Automatic marker changed')
    if value is None:
        if previous is None:raise ValueError('Exact marker required')
        path.unlink();_sync_dir(path.parent);return
    if previous is None and (path.exists() or path.is_symlink()):
        raise ValueError('Automatic marker already exists')
    fd,tmp=tempfile.mkstemp(prefix='.agent-hub-sealed-',dir=path.parent)
    try:
        with os.fdopen(fd,'w') as f:
            json.dump(value,f,sort_keys=True);f.flush();os.fsync(f.fileno())
        if previous is None:
            # Linux installation target: publish atomically without an
            # intermediate two-link marker that could survive a power loss.
            rename=ctypes.CDLL(None,use_errno=True).renameat2
            rename.argtypes=(ctypes.c_int,ctypes.c_char_p,ctypes.c_int,ctypes.c_char_p,ctypes.c_uint)
            rename.restype=ctypes.c_int
            if rename(-100,os.fsencode(tmp),-100,os.fsencode(path),1)!=0:
                error=ctypes.get_errno();raise OSError(error,os.strerror(error))
        else:os.replace(tmp,path)
        _sync_dir(path.parent)
    finally:Path(tmp).unlink(missing_ok=True)


def preflight(root,target):
    """Conservative actual filesystem estimate, without hashing live files."""
    root=Path(root).resolve();target=Path(target)
    db=_require_source(root)
    with _connect(db,True) as con:
        if con.execute('PRAGMA quick_check(1)').fetchone()!=('ok',):
            raise ValueError('Invalid existing database')
        protocol(db)
    if target.parent.resolve().is_relative_to(root/'data'):
        raise ValueError('Backup target must be outside data')
    size=0;count=0
    def walk(p):
        nonlocal size,count
        st=p.lstat();count+=1
        # GNU/PAX headers and manifest metadata bounded conservatively.
        size+=4096+len(os.fsencode(str(p)))*4
        if stat.S_ISREG(st.st_mode):size+=st.st_size
        elif stat.S_ISDIR(st.st_mode):
            for child in p.iterdir():walk(child)
        elif not stat.S_ISLNK(st.st_mode):raise ValueError('Unsupported backup source object')
    walk(root/'.env')
    for name in VOLUMES:
        p=root/name
        if p.is_symlink() or (p.exists() and not p.is_dir()):raise ValueError('Unsafe backup volume')
        if p.exists():walk(p)
    # Raw tar (including padding, manifest and gzip worst-case expansion), one
    # archive inode (hardlink publishing does not duplicate allocated bytes).
    needed=size+size//50+MAX_MANIFEST+1024*1024
    headroom=64*1024*1024
    dest=target.parent.resolve();ds=os.statvfs(dest);hs=os.statvfs(db.parent)
    shared=dest.stat().st_dev==db.parent.stat().st_dev
    if (ds.f_bavail*ds.f_frsize<needed+(headroom if shared else 0) or
            ds.f_favail < (65 if shared else 1) or
            hs.f_bavail*hs.f_frsize<headroom or hs.f_favail<64):
        raise ValueError('Insufficient archive/control bytes or inodes before freeze')
    for name in ('data/worker','data/outbox','data/managed'):
        v=root/name
        if not v.exists():continue
        vs=os.statvfs(v)
        if vs.f_bavail*vs.f_frsize<8*1024*1024 or vs.f_favail<32:
            raise ValueError('Insufficient Worker control headroom before freeze')
    return {'archive_bound':needed,'entries':count,'headroom':headroom}


def auto_resume(root,archive_path,nonce,source,release,config=None):
    """A prepared retry must match its original durable binding and archive."""
    root=Path(root);payload=verify(archive_path)
    with open(archive_path,'rb') as f:
        auto={'nonce':nonce,'source':source,'release':release,'archive':_sha(f)}
    if config is not None:auto['config']=config
    _validate_auto(auto)
    with _connect(_require_source(root),True) as con:
        b=_load_binding(con)
        mode,epoch=con.execute('SELECT mode,epoch FROM mgmt_admission WHERE id=1').fetchone()
        if (not b or b['kind']!='inplace' or b.get('auto')!=auto or
                b['epoch']!=epoch or mode not in ('recovery','open') or payload['legacy'] or payload['epoch']!=nonce or
                mode=='open' and not con.execute("SELECT 1 FROM mgmt_audit WHERE effect='maintenance.release-inplace' AND target=? AND state='open'",(epoch,)).fetchone()):
            raise ValueError('No matching interrupted automatic upgrade; keep ingress closed')
        return epoch


def _load_binding(conn):
    row=conn.execute("SELECT value FROM settings WHERE key=?",(RECOVERY_BINDING_KEY,)).fetchone()
    if not row:return None
    value=json.loads(row[0])
    if not isinstance(value,dict):raise ValueError('Invalid durable recovery binding')
    if value.get('kind')=='historical':
        if (set(value)!={'kind','sha256','epoch','restore_epoch','legacy'} or type(value['legacy']) is not bool or
                not re.fullmatch(r'[0-9a-f]{64}',value.get('sha256','')) or not TOKEN.fullmatch(value.get('epoch','')) or
                (value['restore_epoch']!='' if value['legacy'] else not TOKEN.fullmatch(value.get('restore_epoch','')))):
            raise ValueError('Invalid durable historical recovery binding')
    elif value.get('kind') in ('inplace','inplace_legacy'):
        keys={'kind','epoch','restore_epoch'}|({'inventory'} if value['kind']=='inplace' else set())
        if value['kind']=='inplace' and 'auto' in value:
            keys.add('auto');_validate_auto(value['auto'])
            if 'completion' in value:
                keys.add('completion');_validate_completion(value['completion'])
        if (set(value)!=keys or not TOKEN.fullmatch(value.get('epoch','')) or
                (value['restore_epoch']!='' if value['kind']=='inplace_legacy' else not TOKEN.fullmatch(value.get('restore_epoch','')))):
            raise ValueError('Invalid durable in-place recovery binding')
        if value['kind']=='inplace' and value['inventory']!=_active_anchor(value['inventory']):
            raise ValueError('Invalid durable in-place Worker inventory binding')
    else:raise ValueError('Unknown durable recovery binding')
    return value


def _recovery_epoch(conn,legacy):
    if legacy:
        lock=conn.execute("SELECT value FROM settings WHERE key='backup_lock'").fetchone()
        epoch=json.loads(lock[0]) if lock else ''
        if not TOKEN.fullmatch(epoch):raise ValueError('Legacy restore has no gate')
        return epoch,''
    row=conn.execute("SELECT mode,epoch FROM mgmt_admission WHERE id=1").fetchone()
    meta=conn.execute("SELECT restore_epoch FROM mgmt_meta WHERE id=1").fetchone()
    if (not row or row[0]!='recovery' or not TOKEN.fullmatch(row[1]) or not meta or not TOKEN.fullmatch(meta[0])):
        raise ValueError('Restored database lacks recovery gate')
    return row[1],meta[0]


def _write_recovery_proof(root,legacy,old_proof):
    path=Path(root)/'data/hub/hub.sqlite3';new=_cold_managed(root,legacy=legacy)
    if old_proof is None:
        if new is not None:raise ValueError('Restore created unexpected managed state')
    else:
        if (new is None or new['instance_id'] in [old_proof['instance_id'],*old_proof['previous_instances']] or
                new['previous_instances']!=[*old_proof['previous_instances'],old_proof['instance_id']] or
                {k:v for k,v in new.items() if k not in ('instance_id','previous_instances')}!=
                {k:v for k,v in old_proof.items() if k not in ('instance_id','previous_instances')}):
            raise ValueError('Restored Worker identity rotation changed historical evidence')
    c=_connect(path,True)
    try:
        c.execute('BEGIN')
        epoch,restore_epoch=_recovery_epoch(c,legacy)
        _managed_binding(c,root,legacy,expected=new)
    finally:c.close()
    payload={'format':1,'legacy':legacy,'epoch':epoch,'restore_epoch':restore_epoch,'managed':new}
    raw=json.dumps(payload,ensure_ascii=True,sort_keys=True,separators=(',',':')).encode()
    if len(raw)>MAX_MANIFEST:raise ValueError('Recovery proof exceeds bound')
    target=path.parent/RECOVERY_PROOF;dbstat=path.stat()
    fd,tmp=tempfile.mkstemp(prefix='.recovery-proof-',dir=path.parent)
    try:
        with os.fdopen(fd,'wb') as f:f.write(raw);f.flush();os.fsync(f.fileno())
        os.chmod(tmp,0o600)
        if (dbstat.st_uid,dbstat.st_gid)!=(os.geteuid(),os.getegid()):os.chown(tmp,dbstat.st_uid,dbstat.st_gid)
        with open(tmp,'rb') as f:os.fsync(f.fileno())
        os.replace(tmp,target);_sync_dir(path.parent)
    finally:Path(tmp).unlink(missing_ok=True)
    # The database row anchors the file through installer and actual owner
    # release. Publication is still inside the unpublished restore staging;
    # either half of a failed update can never be treated as deployed data.
    conn=_connect(path)
    try:
        with conn:
            conn.execute('BEGIN IMMEDIATE')
            if _recovery_epoch(conn,legacy)!=(epoch,restore_epoch):raise ValueError('Recovery epoch changed while binding')
            _save_binding(conn,{'kind':'historical','sha256':hashlib.sha256(raw).hexdigest(),
                'epoch':epoch,'restore_epoch':restore_epoch,'legacy':legacy})
    finally:
        conn.close();_preserve_db_ownership(path,dbstat)


def _read_recovery_proof(path,legacy,expected_hash=None):
    fd=os.open(path.parent/RECOVERY_PROOF,os.O_RDONLY|os.O_NOFOLLOW)
    with os.fdopen(fd,'rb') as f:
        st=os.fstat(f.fileno())
        if (not stat.S_ISREG(st.st_mode) or st.st_nlink!=1 or st.st_uid!=path.stat().st_uid or
                stat.S_IMODE(st.st_mode)!=0o600 or not 0<st.st_size<=MAX_MANIFEST):
            raise ValueError('Unsafe or missing private recovery proof')
        raw=f.read(MAX_MANIFEST+1)
        if len(raw)!=st.st_size or (expected_hash is not None and hashlib.sha256(raw).hexdigest()!=expected_hash):
            raise ValueError('Private recovery proof digest differs from durable binding')
        result=json.loads(raw)
    if (not isinstance(result,dict) or set(result)!={'format','legacy','epoch','restore_epoch','managed'} or
            result['format']!=1 or result['legacy'] is not legacy):
        raise ValueError('Invalid private recovery proof')
    return result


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
        epoch,restore_epoch=_recovery_epoch(con,legacy)
        binding=_load_binding(con)
        if not binding or binding['kind']!='historical' or binding['legacy'] is not legacy:
            raise ValueError('Missing durable historical recovery proof binding')
        proof=_read_recovery_proof(path,legacy,binding['sha256'])
        if (proof['epoch'],proof['restore_epoch'])!=(epoch,restore_epoch) or (binding['epoch'],binding['restore_epoch'])!=(epoch,restore_epoch):
            raise ValueError('Private recovery proof belongs to a different epoch')
        _managed_binding(con,root,legacy,expected=proof['managed'])
        if con.execute("SELECT 1 FROM auth WHERE kind!='client' LIMIT 1").fetchone():
            raise ValueError('Restored credentials not invalidated')
    finally:con.close()


def verify_recovery_release(conn,path,epoch):
    """Compare the actual new Worker announcement with the anchored proof.

    Invoked only within the local maintenance transaction. Hub does not mount
    Worker data; the verified cold proof was staged before services started.
    """
    path=Path(path);binding=_load_binding(conn)
    meta=conn.execute('SELECT restore_epoch FROM mgmt_meta WHERE id=1').fetchone()[0]
    if not binding:
        raise ValueError('Recovery has no durable reviewed binding')
    if binding['kind']=='inplace':
        if (binding['epoch'],binding['restore_epoch'])!=(epoch,meta):
            raise ValueError('In-place recovery binding epoch changed')
        anchor=binding['inventory']
        if anchor is not None:
            w=conn.execute('SELECT instance_id,inventory FROM mgmt_worker WHERE id=1').fetchone()
            if not w or _active_anchor({**json.loads(w['inventory']),'instance_id':w['instance_id']})!=anchor:
                raise ValueError('New Worker inventory differs from the sealed in-place generation')
            return
        managed=None
    elif binding['kind']=='inplace_legacy':
        lock=conn.execute("SELECT value FROM settings WHERE key='backup_lock'").fetchone()
        if not lock or json.loads(lock[0])!=binding['epoch']:
            raise ValueError('Legacy in-place recovery binding gate changed')
        managed=None
    else:
        proof=_read_recovery_proof(path,binding['legacy'],binding['sha256'])
        if (proof['epoch'],proof['restore_epoch'])!=(binding['epoch'],binding['restore_epoch']):
            raise ValueError('Recovery proof does not match durable epoch')
        if binding['legacy']:
            lock=conn.execute("SELECT value FROM settings WHERE key='backup_lock'").fetchone()
            if not lock or json.loads(lock[0])!=binding['epoch']:
                raise ValueError('Legacy recovery binding gate changed')
        elif (binding['epoch'],binding['restore_epoch'])!=(epoch,meta):
            raise ValueError('Historical recovery binding epoch changed')
        managed=proof['managed']
    if managed is not None:
        _bind_managed_db(conn,managed)
        return
    # A never-initialized old snapshot may bootstrap an empty managed volume,
    # not an unrelated installed generation. No historic Worker effect exists.
    from .admin_protocol import WORKER_OPS,PACKAGE_DIGESTS,canonical
    if any(r[0] in WORKER_OPS for r in conn.execute('SELECT operation FROM mgmt_ops')) or conn.execute('SELECT 1 FROM mgmt_receipts LIMIT 1').fetchone():
        raise ValueError('Unexpected Worker history in previously uninitialized restore')
    w=conn.execute('SELECT inventory FROM mgmt_worker WHERE id=1').fetchone()
    if not w:raise ValueError('New empty Worker registration missing')
    inventory=json.loads(w[0]);skills=inventory.get('skills',[])
    if (len(skills)!=len(PACKAGE_DIGESTS) or {item['skill_id'] for item in skills}!=set(PACKAGE_DIGESTS) or
            any(item['installed'] is not False or item['enabled'] is not False or item['package_digest']!=PACKAGE_DIGESTS[item['skill_id']] for item in skills) or
            type(inventory.get('journal_count')) is not int or inventory['journal_count']!=0 or
            inventory.get('journal_digest')!=hashlib.sha256(canonical([])).hexdigest()):
        raise ValueError('Previously uninitialized restore has unexpected managed Skills or journals')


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
    epoch,managed=_sealed_snapshot(root,legacy=legacy)
    _check_database(root/'data/hub/hub.sqlite3')
    entries=inventory(root)
    payload=dict(format=1,version=version,epoch=epoch,legacy=legacy,created=int(time.time()),entries=entries,managed=managed)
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
        if not _same_inventory(inventory(root),entries) or _sealed_snapshot(root,legacy=legacy)!=(epoch,managed):
            raise ValueError('Source changed while sealed')
        # No-clobber publication, on the same filesystem as target.
        os.link(tmp,target,follow_symlinks=False);_sync_dir(target.parent)
    finally:
        Path(tmp).unlink(missing_ok=True)
    return payload


def verify_source(root,path):
    payload=verify(path)
    if (_sealed_snapshot(root,legacy=payload['legacy'])!=(payload['epoch'],payload.get('managed')) or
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
        with open(tmp,'rb') as f:os.fsync(f.fileno())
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
        if _sealed_snapshot(staging,legacy=payload['legacy'])!=(payload['epoch'],payload.get('managed')):
            raise ValueError('Historical snapshot was not sealed or managed state differs')
        _check_database(staging/'data/hub/hub.sqlite3')
        _replace_config(staging)
        managed=staging/'data/managed'
        if managed.exists() and not payload['legacy']:
            from worker.admin_store import rotate_restored_identity
            rotate_restored_identity(managed)
        _invalidate(staging,payload['legacy'])
        _write_recovery_proof(staging,payload['legacy'],payload.get('managed'))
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
        if staging.exists():
            # Only the private disposable extraction, never the original
            # archive/source. Protected generation directories are read-only.
            for directory,dirs,_ in os.walk(staging,followlinks=False):
                os.chmod(directory,0o700)
                dirs[:]=[d for d in dirs if not (Path(directory)/d).is_symlink()]
            shutil.rmtree(staging)
    return payload


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('action',choices=('archive','verify','verify-source','prepare-legacy','prepare-upgrade','check-recovery','restore','preflight','auto-resume','completed-marker'))
    p.add_argument('path');p.add_argument('other',nargs='?');p.add_argument('--version')
    p.add_argument('--legacy',action='store_true');p.add_argument('--confirm-offline',action='store_true')
    p.add_argument('--hub-image-id');p.add_argument('--worker-image-id')
    p.add_argument('--auto-nonce');p.add_argument('--source-digest');p.add_argument('--target-release');p.add_argument('--config-digest');p.add_argument('--observed-cli');p.add_argument('--runtime-config')
    a=p.parse_args()
    try:
        images=None
        if a.action in ('archive','prepare-upgrade'):
            if not IMAGE.fullmatch(a.hub_image_id or '') or not IMAGE.fullmatch(a.worker_image_id or ''):
                raise ValueError('Actual immutable service image IDs are required')
            images={'hub':a.hub_image_id,'worker':a.worker_image_id}
        if a.action=='preflight':
            print(json.dumps(preflight(a.path,a.other)));return 0
        elif a.action=='auto-resume':
            print(auto_resume(a.path,a.other,a.auto_nonce,a.source_digest,a.target_release,a.config_digest));return 0
        elif a.action=='completed-marker':
            print(completed_marker(a.path,a.other,{'hub':a.hub_image_id,'worker':a.worker_image_id},a.target_release,a.observed_cli,json.loads(a.runtime_config)));return 0
        elif a.action=='verify':result=verify(a.path)
        elif a.action=='verify-source':result=verify_source(a.path,a.other)
        elif a.action=='prepare-upgrade':
            if not a.confirm_offline:raise ValueError('Confirm physical service stop and ingress isolation')
            result=prepare_upgrade(a.path,a.other,images,{'nonce':a.auto_nonce,'source':a.source_digest,'release':a.target_release,**({'config':a.config_digest} if a.config_digest else {})} if a.auto_nonce else None)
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
