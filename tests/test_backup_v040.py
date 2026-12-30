"""Synthetic cold maintenance, no Docker daemon, no real credentials or account."""
import io
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import time
import unittest

from hub.maintenance import admission, protocol
from hub.recovery_admin import (archive, prepare_legacy, prepare_upgrade, restore,
    sealed_state, verify, verify_source)
from hub.store import Store
from hub import VERSION

ROOT=Path(__file__).resolve().parents[1]
EPOCH='a'*32


def evidence(path, epoch=EPOCH, *, age=0):
    stamp=int(time.time())-age
    proof=dict(epoch=epoch,instance_id='b'*32,boot_id='c'*32,observed_at=stamp,
               quiescent=True,ordinary_outbox_empty=True,management_unresolved=False)
    with sqlite3.connect(path) as c:
        c.execute("UPDATE mgmt_admission SET worker_quiescent=?",(json.dumps(proof),))
        c.execute("DELETE FROM mgmt_worker")
        c.execute("INSERT INTO mgmt_worker VALUES(1,?,?,?,?,?,?,?,?,?,?,?,?)",
            ('b'*32,'c'*32,stamp,VERSION,'2.192.0','sha256:'+64*'1',1,1,'{}',epoch,1,0))


def mode(path):
    with sqlite3.connect(path) as c:return c.execute("SELECT mode,epoch FROM mgmt_admission").fetchone()


class ColdMaintenanceTests(unittest.TestCase):
    def setUp(self):
        t=tempfile.TemporaryDirectory();self.addCleanup(t.cleanup)
        self.temp=Path(t.name);self.root=self.temp/'source';self.root.mkdir()
        self.data=self.root/'data'
        for d in ('hub','worker','outbox'):(self.data/d).mkdir(parents=True)
        self.db=self.data/'hub/hub.sqlite3';self.store=Store(self.db)
        self.conf=self.root/'.env';self.conf.write_text('ADMIN_PASSWORD=historical-expired-password\nWORKER_TOKEN=historical-worker-token\nHUB_BASE_URL=https://example.invalid\n');self.conf.chmod(0o600)
        (self.data/'worker/session').write_text('synthetic-not-a-credential')
        self.target=self.temp/'sealed.tar.gz'
        self.output=self.temp/'restored'
        self.job=self.store.submit('saved','synthetic')
        t=self.store.claim('w')
        self.store.finish(t['id'],t['lease'],'w','succeeded',artifacts={'report.txt':b'fixture'})
        with self.store.db(True) as c:
            for kind,key,val in [('client','old-client',{'client_id':'old-client'}),('admin','old-session',{'csrf':'old-csrf'}),('code','old-code',{'client_id':'old-client'}),('refresh','old-refresh',{'client_id':'old-client'}),('access','old-access',{'client_id':'old-client'})]:
                c.execute('INSERT INTO auth VALUES(?,?,?,?)',(kind,key,json.dumps(val),int(time.time())+3600))

    def seal(self):
        admission(self.db,'begin',EPOCH);evidence(self.db);admission(self.db,'seal',EPOCH)
        self.assertEqual(mode(self.db),('sealed',EPOCH))

    def test_freeze_drain_old_receipt_and_stoploss(self):
        running=self.store.submit('in-flight','synthetic')
        t=self.store.claim('w')
        self.assertEqual(t['id'],running['id'])
        admission(self.db,'begin',EPOCH)
        with self.assertRaises(ValueError):self.store.submit('new','synthetic')
        evidence(self.db)
        with self.assertRaises(ValueError):admission(self.db,'seal',EPOCH)
        # An already leased result must be durably included in the snapshot.
        self.store.finish(t['id'],t['lease'],'w','succeeded',artifacts={'last.txt':b'last accepted'})
        admission(self.db,'local-revoke-client',EPOCH,client='old-client')
        admission(self.db,'local-stop',EPOCH)
        self.assertTrue(self.store.settings()['paused'])
        with sqlite3.connect(self.db) as c:
            self.assertEqual(c.execute("SELECT COUNT(*) FROM auth WHERE kind='client'").fetchone()[0],0)
            self.assertTrue(c.execute("SELECT health_fence FROM mgmt_admission").fetchone()[0])
        # Stoploss/revocation changes invalidate earlier quiescence proof.
        with self.assertRaises(ValueError):admission(self.db,'seal',EPOCH)
        evidence(self.db,age=31)
        with self.assertRaises(ValueError):admission(self.db,'seal',EPOCH)
        evidence(self.db)
        admission(self.db,'seal',EPOCH)
        with self.assertRaises(ValueError):admission(self.db,'local-stop',EPOCH)
        with self.assertRaises(ValueError):admission(self.db,'release-sealed','f'*32,reviewed=True)
        with self.assertRaises(ValueError):admission(self.db,'release-sealed',EPOCH)
        admission(self.db,'release-sealed',EPOCH,reviewed=True)
        self.assertTrue(self.store.settings()['paused'])
        with sqlite3.connect(self.db) as c:self.assertTrue(c.execute("SELECT health_fence FROM mgmt_admission").fetchone()[0])

    def test_local_control_reserve_stoploss_rearm_and_io_fault(self):
        from unittest.mock import patch
        from hub.control_space import ControlSpace,rearm_offline
        ctl=ControlSpace(self.db);self.assertTrue(ctl.valid())
        admission(self.db,'begin',EPOCH)
        # Total I/O failure cannot acknowledge a stop that never committed.
        with patch.object(ControlSpace,'available',side_effect=OSError('fixture EIO')):
            with self.assertRaises(OSError):admission(self.db,'local-stop',EPOCH)
        self.assertFalse(self.store.settings()['paused']);self.assertTrue(ctl.valid())
        # Simulate low-space detection without filling the actual host disk.
        with patch.object(ControlSpace,'available',return_value=(0,1000)):
            with self.assertRaises(ValueError):admission(self.db,'local-stop','f'*32)
            self.assertTrue(ctl.valid())
            admission(self.db,'local-stop',EPOCH)
            admission(self.db,'local-revoke-client',EPOCH,client='old-client')
        self.assertFalse(ctl.reserve.exists());self.assertTrue(ctl.spent.exists())
        self.assertTrue(self.store.settings()['paused'])
        self.assertEqual((self.data/'worker/session').read_text(),'synthetic-not-a-credential')
        evidence(self.db);admission(self.db,'seal',EPOCH)
        with self.assertRaises(ValueError):admission(self.db,'release-sealed',EPOCH,reviewed=True,enforce_reserve=True)
        self.assertEqual(mode(self.db),('sealed',EPOCH))
        rearm_offline(self.db.resolve());self.assertTrue(ctl.valid());self.assertFalse(ctl.spent.exists())
        admission(self.db,'release-sealed',EPOCH,reviewed=True,enforce_reserve=True)
        self.assertEqual(mode(self.db)[0],'open')
        self.assertTrue(self.store.settings()['paused'])
        with self.assertRaises(ValueError):rearm_offline(self.db.resolve())

    def test_archive_checks_actual_cold_managed_state(self):
        from worker.admin_store import SkillManager,validate_cold_snapshot,AdminFault
        managed=self.data/'managed';managed.mkdir(mode=0o755);managed.chmod(0o755)
        manager=SkillManager(managed);old=manager.instance_id;manager.close()
        lock=managed/'private/supervisor.lock';lock.touch(mode=0o600);lock.chmod(0o600)
        delivery=managed/'private/delivery';delivery.mkdir(exist_ok=True,mode=0o700);delivery.chmod(0o700)
        proof=validate_cold_snapshot(managed)
        self.seal();pending=delivery/'pending.json';pending.write_text('unreconciled')
        with self.assertRaises(AdminFault):archive(self.root,self.target,VERSION)
        self.assertFalse(self.target.exists());self.assertEqual(mode(self.db),('sealed',EPOCH))
        pending.unlink()
        self.assertEqual(archive(self.root,self.target,VERSION)['managed'],proof)
        pending.write_text('unreconciled later')
        with self.assertRaises(AdminFault):verify_source(self.root,self.target)
        restore(self.target,self.output,offline=True)
        recovered=self.output/'data/managed';after=validate_cold_snapshot(recovered)
        self.assertEqual(after,proof)
        identity=json.loads((recovered/'private/identity.json').read_text())
        self.assertNotEqual(identity['instance_id'],old);self.assertIn(old,identity['previous_instances'])

    def test_unknown_management_operation_blocks_seal(self):
        admission(self.db,'begin',EPOCH);evidence(self.db)
        with sqlite3.connect(self.db) as c:
            c.execute("""INSERT INTO mgmt_ops(op_id,actor_kind,actor_key,request_id,fingerprint,operation,payload,expected_revision,catalog_generation,restore_epoch,state,created,deadline) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
              ('d'*32,'owner','owner','req','fingerprint','skills.install','{}',0,0,'e'*32,'needs_recovery',1,2))
        with self.assertRaisesRegex(ValueError,'Unresolved'):admission(self.db,'seal',EPOCH)
        self.assertEqual(mode(self.db),('freezing',EPOCH))

    def test_snapshot_restore_invalidates_history_preserves_artifact(self):
        self.seal();actual=archive(self.root,self.target,VERSION)
        self.assertEqual(actual['epoch'],EPOCH)
        self.assertEqual(verify_source(self.root,self.target),actual)
        self.assertEqual(self.target.stat().st_mode&0o777,0o600)
        with sqlite3.connect(self.db) as c:old_restore=c.execute('SELECT restore_epoch FROM mgmt_meta').fetchone()[0]
        restore(self.target,self.output,offline=True)
        env=(self.output/'.env').read_text()
        self.assertNotIn('historical-expired-password',env)
        self.assertNotIn('historical-worker-token',env)
        self.assertIn('RESTORE_EXTERNAL_UNVERIFIED=1',env)
        db=self.output/'data/hub/hub.sqlite3'
        self.assertEqual(mode(db)[0],'recovery');self.assertNotEqual(mode(db)[1],EPOCH)
        with sqlite3.connect(db) as c:
            self.assertNotEqual(c.execute('SELECT restore_epoch FROM mgmt_meta').fetchone()[0],old_restore)
            self.assertEqual(c.execute('SELECT enabled FROM mgmt_meta').fetchone()[0],0)
            self.assertEqual(c.execute('SELECT kind FROM auth').fetchall(),[('client',)])
            self.assertEqual(c.execute("SELECT data FROM files WHERE name='report.txt'").fetchone()[0],b'fixture')
        self.assertEqual((self.output/'data/worker/session').read_text(),'synthetic-not-a-credential')
        with self.assertRaises(ValueError):admission(db,'release-recovery',mode(db)[1],reviewed=True)
        evidence(db,mode(db)[1]);admission(db,'release-recovery',mode(db)[1],reviewed=True,restored=True)
        self.assertEqual(mode(db)[0],'open')
        self.assertEqual(mode(self.db),('sealed',EPOCH))

    def test_archive_refuses_pending_outbox_and_source_changed(self):
        self.seal();pending=self.data/'outbox/uncertain.pending';pending.write_text('unknown')
        with self.assertRaises(ValueError):archive(self.root,self.target,VERSION)
        self.assertFalse(self.target.exists());self.assertEqual(mode(self.db),('sealed',EPOCH))
        pending.unlink();archive(self.root,self.target,VERSION)
        (self.data/'worker/session').write_text('later write')
        with self.assertRaises(ValueError):verify_source(self.root,self.target)
        with self.assertRaises(ValueError):prepare_upgrade(self.root,self.target)
        self.assertEqual(mode(self.db),('sealed',EPOCH))

    def test_archive_tamper_refuses_restore_and_does_not_publish(self):
        self.seal();archive(self.root,self.target,VERSION)
        bad=self.temp/'tamper.tar.gz'
        with tarfile.open(self.target,'r:gz') as source, tarfile.open(bad,'w:gz') as dest:
            for member in source.getmembers():
                if member.name=='data/worker/session':
                    # Keep original manifest/length, change the member bytes.
                    dest.addfile(member,io.BytesIO(b'x'*member.size))
                elif member.isfile():dest.addfile(member,source.extractfile(member))
                else:dest.addfile(member)
        bad.chmod(0o600)
        with self.assertRaises(ValueError):restore(bad,self.output,offline=True)
        self.assertFalse(self.output.exists())
        self.assertFalse(list(self.temp.glob('.agent-hub-restore-*')))

    def test_modern_upgrade_keeps_existing_auth_but_recovery_closed(self):
        self.seal();archive(self.root,self.target,VERSION)
        prepare_upgrade(self.root,self.target)
        self.assertEqual(mode(self.db)[0],'recovery')
        with self.assertRaises(ValueError):self.store.submit('must not run','synthetic')
        with sqlite3.connect(self.db) as c:self.assertEqual(c.execute("SELECT COUNT(*) FROM auth WHERE kind='access'").fetchone()[0],1)

    def test_legacy_cold_restore_uses_new_worker_token_and_auth_gate(self):
        with sqlite3.connect(self.db) as c:
            for (table,) in c.execute("SELECT name FROM sqlite_master WHERE type='table' AND name GLOB 'mgmt_*'").fetchall():c.execute('DROP TABLE '+table)
        self.assertEqual(protocol(self.db),'legacy')
        self.assertEqual(prepare_legacy(self.root,EPOCH),EPOCH)
        self.assertEqual(sealed_state(self.root,legacy=True),EPOCH)
        archive(self.root,self.target,'0.3.4',legacy=True)
        restore(self.target,self.output,offline=True)
        path=self.output/'data/hub/hub.sqlite3'
        with sqlite3.connect(path) as c:
            self.assertEqual(c.execute('SELECT kind FROM auth').fetchall(),[('client',)])
            lock=json.loads(c.execute("SELECT value FROM settings WHERE key='backup_lock'").fetchone()[0]);self.assertNotEqual(lock,EPOCH)
        self.assertNotIn('historical-worker-token',(self.output/'.env').read_text())

    def test_shell_keeps_gate_when_archive_fails_and_leaves_stopped(self):
        # Fake only Docker control; gate, verification and archive use actual
        # implementation. No model calls or real container daemon.
        script=self.root/'scripts';script.mkdir();shutil.copyfile(ROOT/'scripts/backup.sh',script/'backup.sh')
        shutil.copytree(ROOT/'hub',self.root/'hub',ignore=shutil.ignore_patterns('__pycache__'))
        binpath=self.temp/'bin';binpath.mkdir();docker=binpath/'docker'
        docker.write_text('''#!/bin/bash
set -e
printf '%s\\n' "$*" >> "$CALLS"
if [[ "$1" == inspect ]]; then
  if [[ "$3" == '{{.Image}}' ]]; then printf 'sha256:%064d\\n' 1; elif [[ $(cat "$STATE") == running ]]; then echo running; else echo exited; fi; exit 0
fi
if [[ "$1" == image ]]; then printf 'sha256:%064d\\n' 1; exit 0; fi
if [[ "$1" == run ]]; then echo 0.4.0; exit 0; fi
if [[ "$2" == ps ]]; then
  if [[ "$3" == -a && "$*" == *' hub worker' ]]; then printf '%s\\n' aaaaaaaaaaaa bbbbbbbbbbbb; elif [[ "$3" == -a ]]; then echo aaaaaaaaaaaa; elif [[ $(cat "$STATE") == running ]]; then printf '%s\\n' hub worker; fi
elif [[ "$2" == stop ]]; then echo stopped > "$STATE"
elif [[ "$2" == start ]]; then
  "$PYTHON" -c 'import sqlite3,sys; assert sqlite3.connect(sys.argv[1]).execute("SELECT mode FROM mgmt_admission").fetchone()==("sealed",)' "$HUB_DB"
  if [[ "${FAIL_START:-}" == 1 ]]; then exit 8; fi
  echo running > "$STATE"
elif [[ "$2" == run ]]; then
  while [[ "$1" != hub.maintenance ]]; do shift; done; shift
  if [[ "$1" == seal ]]; then "$PYTHON" -c 'import sys;from test_backup_v040 import evidence;evidence(sys.argv[1],sys.argv[2])' "$HUB_DB" "$2"; fi
  "$PYTHON" -m hub.maintenance "$@"
fi
''');docker.chmod(0o755)
        state=self.temp/'docker-state';state.write_text('running')
        calls=self.temp/'docker-calls'
        env=dict(os.environ,PATH=str(binpath)+':'+os.environ['PATH'],PYTHONPATH=str(ROOT)+':'+str(ROOT/'tests'),PYTHON=sys.executable,STATE=str(state),CALLS=str(calls))
        bad=self.data/'worker/unsafe';bad.symlink_to('/tmp')
        result=subprocess.run(['bash',str(script/'backup.sh'),'--leave-stopped',str(self.target)],env=env,capture_output=True,text=True,timeout=15)
        self.assertNotEqual(result.returncode,0,result.stdout+result.stderr)
        self.assertEqual(mode(self.db)[0],'sealed',result.stdout+result.stderr)
        self.assertEqual(state.read_text().strip(),'stopped')
        self.assertNotIn('compose start',calls.read_text())
        self.assertFalse(self.target.exists())
        bad.unlink();epoch=mode(self.db)[1]
        result=subprocess.run(['bash',str(script/'backup.sh'),'--leave-stopped','--resume-epoch',epoch,str(self.target)],env=env,capture_output=True,text=True,timeout=15)
        self.assertEqual(result.returncode,0,result.stdout+result.stderr)
        self.assertEqual(mode(self.db),('sealed',epoch));self.assertTrue(self.target.exists())
        self.assertEqual(state.read_text().strip(),'stopped')
        # Ordinary backup restart is behind the sealed gate; a failed start
        # must never execute release-sealed in a cleanup trap.
        admission(self.db,'release-sealed',epoch,reviewed=True);state.write_text('running')
        second=self.temp/'second.tar.gz'
        result=subprocess.run(['bash',str(script/'backup.sh'),str(second)],env=dict(env,FAIL_START='1'),capture_output=True,text=True,timeout=15)
        self.assertNotEqual(result.returncode,0,result.stdout+result.stderr)
        self.assertEqual(mode(self.db)[0],'sealed');self.assertTrue(second.exists())
        self.assertEqual(state.read_text().strip(),'stopped');verify(second)
        admission(self.db,'release-sealed',mode(self.db)[1],reviewed=True);state.write_text('running')
        third=self.temp/'third.tar.gz'
        result=subprocess.run(['bash',str(script/'backup.sh'),str(third)],env=env,capture_output=True,text=True,timeout=15)
        self.assertEqual(result.returncode,0,result.stdout+result.stderr)
        self.assertEqual(mode(self.db)[0],'open');self.assertEqual(state.read_text().strip(),'running')
        self.assertTrue(third.exists());verify(third)

    def test_real_http_old_password_session_access_refresh_code_rejected(self):
        import asyncio
        import base64
        import hashlib
        from urllib.parse import parse_qs,urlsplit
        from mcp.server.auth.provider import AuthorizationParams
        from mcp.shared.auth import OAuthClientInformationFull
        from hub.auth import OAuth,hash_key
        origin='https://example.invalid'
        callback='https://chatgpt.com/connector_platform_oauth_redirect'
        old_password='historical-expired-password'
        client=OAuthClientInformationFull(client_id='synthetic-http-client',client_name='offline',
            redirect_uris=[callback],token_endpoint_auth_method='none',
            response_types=['code'],grant_types=['authorization_code','refresh_token'],scope='jobs offline_access')
        oauth=OAuth(self.store,origin,old_password)
        asyncio.run(oauth.register_client(client));tokens=oauth.issue(client.client_id,['jobs','offline_access'])
        self.assertIsNotNone(asyncio.run(oauth.load_access_token(tokens.access_token)))
        old_session='synthetic-old-web-cookie'
        self.store.auth_put('admin',hash_key(old_session),{'csrf':'old','origin':origin},int(time.time())+300)
        verifier='x'*64;challenge=base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip('=')
        params=AuthorizationParams(state='fixture',scopes=['jobs','offline_access'],code_challenge=challenge,
            redirect_uri=callback,redirect_uri_provided_explicitly=True,resource=origin+'/mcp')
        pending=asyncio.run(oauth.authorize(client,params));request=parse_qs(urlsplit(pending).query)['request'][0]
        approved=asyncio.run(oauth.approve(request,old_password));old_code=parse_qs(urlsplit(approved).query)['code'][0]
        self.assertIsNotNone(asyncio.run(oauth.load_authorization_code(client,old_code)))
        self.seal();archive(self.root,self.target,VERSION);restore(self.target,self.output,offline=True)
        db=self.output/'data/hub/hub.sqlite3';epoch=mode(db)[1]
        evidence(db,epoch);admission(db,'release-recovery',epoch,reviewed=True,restored=True)
        cfg=dict(line.split('=',1) for line in (self.output/'.env').read_text().splitlines())
        # All credentials are synthetic and local to this fixture. The actual
        # server HTTP route must reject pre-restore credentials, not just a DB query.
        script=r"""
import os
from urllib.parse import parse_qs,urlsplit
from starlette.testclient import TestClient
from hub.server import app
base=os.environ['HUB_BASE_URL'];callback=os.environ['TEST_CALLBACK'];cid='synthetic-http-client'
with TestClient(app,base_url=base) as c:
    c.cookies.set('b2k_session',os.environ['OLD_SESSION'])
    assert c.get('/',follow_redirects=False).status_code==303
    c.cookies.clear()
    assert c.post('/login',data={'password':os.environ['OLD_PASSWORD']},follow_redirects=False).status_code==401
    assert c.post('/login',data={'password':os.environ['ADMIN_PASSWORD']},follow_redirects=False).status_code==303
    assert c.get('/').status_code==200
    r=c.post('/token',data={'client_id':cid,'grant_type':'refresh_token','refresh_token':os.environ['OLD_REFRESH']})
    assert r.status_code==400,r.status_code
    r=c.post('/token',data={'client_id':cid,'grant_type':'authorization_code','code':os.environ['OLD_CODE'],'redirect_uri':callback,'code_verifier':os.environ['TEST_VERIFIER']})
    assert r.status_code==400,r.status_code
    r=c.post('/mcp',headers={'Authorization':'Bearer '+os.environ['OLD_ACCESS'],'Accept':'application/json, text/event-stream'},json={'jsonrpc':'2.0','id':1,'method':'tools/list','params':{}})
    assert r.status_code==401,r.status_code
    r=c.get('/authorize',params=dict(client_id=cid,redirect_uri=callback,response_type='code',scope='jobs offline_access',code_challenge=os.environ['TEST_CHALLENGE'],code_challenge_method='S256',resource=base+'/mcp'),follow_redirects=False)
    assert r.status_code in (302,303,307),r.status_code
    req=parse_qs(urlsplit(r.headers['location']).query)['request'][0]
    assert c.post('/oauth/approve',data={'request':req,'password':os.environ['OLD_PASSWORD']}).status_code==401
    assert c.post('/oauth/approve',data={'request':req,'password':os.environ['ADMIN_PASSWORD']}).status_code==200
"""
        env=dict(os.environ,HUB_MODE='https',HUB_BASE_URL=origin,HUB_DB=str(db),ADMIN_PASSWORD=cfg['ADMIN_PASSWORD'],WORKER_TOKEN=cfg['WORKER_TOKEN'],
            OLD_PASSWORD=old_password,OLD_SESSION=old_session,OLD_ACCESS=tokens.access_token,OLD_REFRESH=tokens.refresh_token,OLD_CODE=old_code,
            TEST_CALLBACK=callback,TEST_VERIFIER=verifier,TEST_CHALLENGE=challenge)
        r=subprocess.run([sys.executable,'-c',script],cwd=ROOT,env=env,capture_output=True,text=True,timeout=30)
        self.assertEqual(r.returncode,0,r.stderr+r.stdout)

    def test_installer_records_inspected_images_not_shell_claims(self):
        # New installation fixture, not a real Docker deployment.
        home=self.temp/'install';home.mkdir();(home/'.git').mkdir()
        for rel in ('compose.yaml','hub/server.py','worker/runner.py'):
            p=home/rel;p.parent.mkdir(parents=True,exist_ok=True);p.touch()
        (home/'hub/__init__.py').write_text('VERSION = "0.4.0"\n')
        binpath=self.temp/'installbin';binpath.mkdir();docker=binpath/'docker'
        docker.write_text("""#!/bin/bash
set -e
printf '%s\\n' "$*" >> "$CALLS"
if [[ "$1" == inspect ]]; then
  if [[ "$4" == aaaaaaaaaaaa ]]; then printf 'sha256:%064d\\n' 1; else printf 'sha256:%064d\\n' 2; fi
elif [[ "$1" == image ]]; then echo "$5"
elif [[ "$2" == ps ]]; then
  if [[ "$5" == hub ]]; then echo aaaaaaaaaaaa; else echo bbbbbbbbbbbb; fi
elif [[ "$2" == exec && "$4" == worker ]]; then echo local-worker
fi
""");docker.chmod(0o755)
        chown=binpath/'chown';chown.write_text('#!/bin/sh\nexit 0\n');chown.chmod(0o755)
        calls=self.temp/'install-calls'
        env=dict(os.environ,PATH=str(binpath)+':'+os.environ['PATH'],CALLS=str(calls),INSTALL_DIR=str(home),
                 HUB_BASE_URL='http://127.0.0.1:18888',ENABLE_CADDY='0',HUB_IMAGE_ID='untrusted-claim',WORKER_IMAGE_ID='untrusted-claim')
        result=subprocess.run(['bash',str(ROOT/'install.sh'),'--setup'],cwd=home,env=env,capture_output=True,text=True,timeout=15)
        self.assertEqual(result.returncode,0,result.stdout+result.stderr)
        cfg=dict(line.split('=',1) for line in (home/'.env').read_text().splitlines())
        self.assertEqual(cfg['HUB_IMAGE_ID'],'sha256:'+63*'0'+'1')
        self.assertEqual(cfg['WORKER_IMAGE_ID'],'sha256:'+63*'0'+'2')
        log=calls.read_text();self.assertLess(log.index('image inspect'),log.index('compose start'))
        self.assertNotIn('untrusted-claim',(home/'.env').read_text())
        # Existing DB cannot be silently rebuilt via ordinary installer.
        (home/'data/hub/hub.sqlite3').touch()
        before=(home/'.env').read_bytes();calls.write_text('')
        result=subprocess.run(['bash',str(ROOT/'install.sh'),'--setup'],cwd=home,env=env,capture_output=True,text=True,timeout=15)
        self.assertNotEqual(result.returncode,0);self.assertEqual((home/'.env').read_bytes(),before)
        self.assertNotIn('compose build',calls.read_text())

    def test_image_mismatch_prevents_upgrade(self):
        self.seal();ids={'hub':'sha256:'+'a'*64,'worker':'sha256:'+'b'*64}
        archive(self.root,self.target,VERSION,images=ids)
        with self.assertRaisesRegex(ValueError,'image identities'):
            prepare_upgrade(self.root,self.target,{'hub':'sha256:'+'f'*64,'worker':ids['worker']})
        self.assertEqual(mode(self.db),('sealed',EPOCH))

if __name__=='__main__':unittest.main()
