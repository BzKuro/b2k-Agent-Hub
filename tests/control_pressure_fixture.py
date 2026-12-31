"""Manual physical storage regression. Run ONLY on a new dedicated empty
tmpfs in an isolated user+mount namespace; NEVER point the fixture at a host
filesystem, real data volume, or existing mount. No external services,
credentials, Docker socket or real work.

On a Linux test machine supporting user+mount namespaces, from repository root:

PYTHONPATH=. unshare -Urnm bash -c '
  set -eu
  for mode in inode bytes; do
    for phase in stoploss receipt; do
      tmp=$(mktemp -d)
      mount -t tmpfs -o size=96m,nr_inodes=512,mode=0700 tmpfs "$tmp"
      PYTHONPATH=. python tests/control_pressure_fixture.py "$tmp" "$mode" "$phase"
      umount "$tmp"; rmdir "$tmp"
    done
  done'

This runs both storage exhaustion modes (bytes/inodes) and both phases
(emergency pause/revoke and durable management receipt) on separate tmpfs mounts.
"""
import hashlib
import os
from pathlib import Path
import sqlite3
import sys
import time
from hub.store import Store
from hub.control_space import DeferredDelivery
from hub.management import Management,owner_nonce
from hub.admin_auth import create_family,resolve_actor
from hub import admin_protocol as P

root=Path(sys.argv[1]).resolve()
mode=sys.argv[2]
phase=sys.argv[3] if len(sys.argv)>3 else "stoploss"
assert mode in ("inode","bytes") and phase in ("stoploss","receipt")
assert root.is_mount() and not any(root.iterdir()),"Use an empty dedicated private mount"
s=Store(root/"hub.sqlite3");m=Management(s)
owner="1"*64;csrf="2"*64
s.auth_put("admin",owner,{"csrf":csrf,"origin":"https://fixture.invalid"},int(time.time())+600)
s.auth_put("client","synthetic",{"client_id":"synthetic"})
t=int(time.time());token="a"*64
with s.db(True) as c:
    c.execute("UPDATE mgmt_meta SET enabled=1")
    family=create_family(c,"synthetic",["jobs","offline_access","worker.manage"],t,groups=P.GROUPS,expires=t+600,approval_hash="b"*64)
    import json
    obj={"client_id":"synthetic","scopes":["jobs","offline_access","worker.manage"],"family_id":family["family_id"],"restore_epoch":family["restore_epoch"],"grant_epoch":family["grant_epoch"],"resource":"https://fixture.invalid/mcp","subject":"owner","expires_at":t+600}
    c.execute("INSERT INTO auth VALUES(?,?,?,?)",("access",hashlib.sha256(token.encode()).hexdigest(),json.dumps(obj),t+600))
if phase=="stoploss":
    s.configure(concurrency=4)
    for i in range(4):s.submit("synthetic","synthetic")
    tasks=[s.claim("w"+str(i)) for i in range(4)]
    assert all(tasks)
else:
    # Complete an actual root-controlled fixed-package switch and preserve
    # its receipt. Exhaust storage only before Hub acknowledgement.
    from worker.admin_store import SkillManager
    from hub import VERSION
    manager=SkillManager(root/"managed")
    image="sha256:"+"b"*64
    m.set_expected_images("sha256:"+"a"*64,image)
    ident={"instance_id":manager.instance_id,"boot_id":manager.boot_id}
    obs={**ident,"protocol":P.PROTOCOL,"release":VERSION,"cli_version":P.CLI_PIN,"image_id":image,"epoch":"","quiescent":True,
         "ordinary_outbox_empty":True,"management_unresolved":False,"inventory":manager.snapshot()}
    obs["epoch"]=m.worker_observe(obs)["epoch"];m.worker_observe(obs)
    m.owner_enable(owner,csrf,True,owner_nonce(csrf,"enable:1"))
    # set_expected_images intentionally downgraded prior family; create an
    # actual fresh explicitly authorized management family.
    t=int(time.time());token="c"*64
    with s.db(True) as c:
        family=create_family(c,"synthetic",["jobs","offline_access","worker.manage"],t,groups=P.GROUPS,expires=t+600,approval_hash="c"*64)
        obj.update(family_id=family["family_id"],restore_epoch=family["restore_epoch"],grant_epoch=family["grant_epoch"])
        c.execute("INSERT INTO auth VALUES(?,?,?,?)",("access",hashlib.sha256(token.encode()).hexdigest(),json.dumps(obj),t+600))
    revision=m.call(token,"status",{})["revision"]
    request=m.call(token,"skills.install",{"skill_id":"tdd","package_digest":P.PACKAGE_DIGESTS["tdd"],"expected_generation":obs["inventory"]["generation"]},"fixture",revision)
    m.worker_observe(obs)
    claim=m.worker_claim({**ident,"epoch":obs["epoch"]})["operation"]
    body={**ident,**{k:claim[k] for k in ("op_id","claim_id","fingerprint")}}
    intent=manager.prepare(claim["operation"],claim["payload"],claim["op_id"],claim["fingerprint"])
    permit=m.worker_begin({**body,"before":intent["before"],"after":intent["after"]})["permit"]
    receipt=manager.apply(intent,permit)
    assert receipt["outcome"]=="committed_confirmed"
    tasks=[]
keeper=sqlite3.connect(s.path);keeper.execute("SELECT name FROM sqlite_master").fetchall()
if mode=="inode":
    for i in range(1024):
        try:(root/("fill-%04d"%i)).touch(exist_ok=False)
        except OSError:break
    assert os.statvfs(root).f_favail==0
else:
    fd=os.open(root/"fill",os.O_CREAT|os.O_EXCL|os.O_WRONLY,0o600)
    try:
        st=os.statvfs(root);os.posix_fallocate(fd,0,st.f_bavail*st.f_frsize)
    finally:os.close(fd)
    assert os.statvfs(root).f_bavail==0
print("pressure",mode,phase,s.control.status(),flush=True)
if phase=="receipt":
    assert m.worker_finish({**body,"receipt":receipt})["state"]=="committed_confirmed"
    assert m.worker_finish({**body,"receipt":receipt})["state"]=="committed_confirmed"
    assert s.control.group_valid("stoploss") and not s.control.group_valid("admin_reconcile")
    with s.db() as c:assert c.execute("SELECT COUNT(*) FROM mgmt_receipts").fetchone()[0]==1
    print("durable management receipt",s.control.status(),flush=True)
    manager.close();keeper.close();raise SystemExit(0)
for i,task in enumerate(tasks):
    try:s.finish(task["id"],task["lease"],"w"+str(i),"succeeded",artifacts={"a":b"a"*8388608,"b":b"b"*8388608})
    except DeferredDelivery:pass
    else:raise AssertionError("ordinary large delivery escaped")
assert s.control.valid()
# Revoke at completely exhausted capacity first, without relying on
# pause having already freed the stoploss reserve for nonce creation.
m.owner_enable(owner,csrf,False,owner_nonce(csrf,"enable:0"))
s.configure(paused=True)
with s.db() as c:
    assert resolve_actor(c,token)["kind"]=="jobs"
    assert c.execute("SELECT count(*) FROM files WHERE kind='output'").fetchone()[0]==0
assert s.settings()["paused"] and s.control.group_valid("admin_reconcile")
print("durable pause+revoke",s.control.status(),flush=True)
keeper.close()
