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
from fixtures import evidence

ROOT=Path(__file__).resolve().parents[1]
EPOCH='a'*32


def create_managed(root):
    from worker.admin_store import SkillManager,validate_cold_snapshot
    manager=SkillManager(root);manager.close()
    lock=root/'private/supervisor.lock';lock.touch(mode=0o600);lock.chmod(0o600)
    delivery=root/'private/delivery';delivery.mkdir(exist_ok=True,mode=0o700);delivery.chmod(0o700)
    return validate_cold_snapshot(root)




def mode(path):
    with sqlite3.connect(path) as c:return c.execute("SELECT mode,epoch FROM mgmt_admission").fetchone()


class ColdMaintenanceTests(unittest.TestCase):
    def setUp(self):
        t=tempfile.TemporaryDirectory();self.addCleanup(t.cleanup)
        self.temp=Path(t.name);self.root=self.temp/'source';self.root.mkdir()
        self.data=self.root/'data'
        for d in ('hub','worker','outbox'):(self.data/d).mkdir(parents=True)
        self.db=self.data/'hub/hub.sqlite3';self.store=Store(self.db)
        self.managed=self.data/'managed';self.initial_managed=create_managed(self.managed)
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
        from hub.control_space import ControlSpace,rearm_offline,GROUP_BYTES,RESERVE_BYTES,INODES_PER_GROUP
        ctl=ControlSpace(self.db);self.assertTrue(ctl.valid())
        self.assertEqual(ctl.status()['reserved_bytes'],RESERVE_BYTES)
        self.assertEqual(ctl.status()['reserved_inodes'],2*INODES_PER_GROUP)
        receipt_stat=ctl.receipt_reserve.stat()
        receipt_inode_ids={p.stat().st_ino for p in ctl.receipt_inodes.iterdir()}
        self.assertEqual(len(receipt_inode_ids),INODES_PER_GROUP)
        self.assertEqual(receipt_stat.st_size,GROUP_BYTES)
        admission(self.db,'begin',EPOCH)
        # Total I/O failure cannot acknowledge a stop that never committed.
        with patch.object(ControlSpace,'available',side_effect=OSError('fixture EIO')):
            with self.assertRaises(OSError):admission(self.db,'local-stop',EPOCH)
        self.assertFalse(self.store.settings()['paused']);self.assertTrue(ctl.valid())
        # Simulate low-space detection without filling the actual host disk.
        with patch.object(ControlSpace,'available',return_value=(0,0)):
            with self.assertRaises(ValueError):admission(self.db,'local-stop','f'*32)
            self.assertTrue(ctl.valid())
            admission(self.db,'local-stop',EPOCH)
            admission(self.db,'local-revoke-client',EPOCH,client='old-client')
        self.assertFalse(ctl.reserve.exists());self.assertTrue(ctl.spent.exists())
        self.assertFalse(list(ctl.stop_inodes.iterdir()))
        self.assertTrue(ctl.group_valid('admin_reconcile'))
        self.assertEqual(ctl.receipt_reserve.stat().st_ino,receipt_stat.st_ino)
        self.assertEqual({p.stat().st_ino for p in ctl.receipt_inodes.iterdir()},receipt_inode_ids)
        self.assertEqual(ctl.status()['reserved_bytes'],GROUP_BYTES)
        self.assertEqual(ctl.status()['reserved_inodes'],INODES_PER_GROUP)
        self.assertTrue(self.store.settings()['paused'])
        self.assertEqual((self.data/'worker/session').read_text(),'synthetic-not-a-credential')
        evidence(self.db)
        with patch.object(ControlSpace,'available',return_value=(0,0)):
            with self.assertRaises(ValueError):admission(self.db,'seal',EPOCH)
        self.assertTrue(ctl.group_valid('admin_reconcile'))
        admission(self.db,'seal',EPOCH)
        with self.assertRaises(ValueError):admission(self.db,'release-sealed',EPOCH,reviewed=True,enforce_reserve=True)
        self.assertEqual(mode(self.db),('sealed',EPOCH))
        rearm_offline(self.db.resolve());self.assertTrue(ctl.valid());self.assertFalse(ctl.spent.exists())
        self.assertEqual(ctl.status()['reserved_bytes'],RESERVE_BYTES)
        self.assertEqual(ctl.status()['reserved_inodes'],2*INODES_PER_GROUP)
        admission(self.db,'release-sealed',EPOCH,reviewed=True,enforce_reserve=True)
        self.assertEqual(mode(self.db)[0],'open')
        self.assertTrue(self.store.settings()['paused'])
        with self.assertRaises(ValueError):rearm_offline(self.db.resolve())

    def test_archive_checks_actual_cold_managed_state(self):
        from worker.admin_store import validate_cold_snapshot,AdminFault
        managed=self.managed
        proof=validate_cold_snapshot(managed);old=proof['instance_id']
        delivery=managed/'private/delivery'
        self.seal();pending=delivery/'pending.json';pending.write_text('unreconciled')
        with self.assertRaises(AdminFault):archive(self.root,self.target,VERSION)
        self.assertFalse(self.target.exists());self.assertEqual(mode(self.db),('sealed',EPOCH))
        pending.unlink()
        self.assertEqual(archive(self.root,self.target,VERSION)['managed'],proof)
        pending.write_text('unreconciled later')
        with self.assertRaises(AdminFault):verify_source(self.root,self.target)
        restore(self.target,self.output,offline=True)
        recovered=self.output/'data/managed';after=validate_cold_snapshot(recovered)
        self.assertEqual({k:v for k,v in after.items() if k not in ('instance_id','previous_instances')},
                         {k:v for k,v in proof.items() if k not in ('instance_id','previous_instances')})
        self.assertNotEqual(after['instance_id'],old);self.assertIn(old,after['previous_instances'])

    def test_missing_or_independently_valid_wrong_worker_volume_refuses_snapshot(self):
        from worker.admin_store import validate_cold_snapshot
        self.seal()
        original=self.temp/'original-managed';self.managed.rename(original)
        with self.assertRaisesRegex(ValueError,'no verified cold Worker volume'):
            archive(self.root,self.target,VERSION)
        self.assertFalse(self.target.exists())
        other=self.temp/'other-managed';wrong=create_managed(other)
        self.assertIsNotNone(validate_cold_snapshot(other));self.assertNotEqual(wrong['instance_id'],self.initial_managed['instance_id'])
        other.rename(self.managed)
        with self.assertRaisesRegex(ValueError,'Cold Worker instance'):
            archive(self.root,self.target,VERSION)
        self.assertFalse(self.target.exists())
        self.managed.rename(other);original.rename(self.managed)
        self.assertIsNotNone(archive(self.root,self.target,VERSION))

    def test_individually_valid_but_mixed_archive_refuses_restore(self):
        from hub.recovery_admin import inventory,_tarinfo,MANIFEST
        self.seal()
        genuine=self.temp/'correct-worker';self.managed.rename(genuine)
        other=create_managed(self.managed)
        # Construct a synthetic archive whose own manifest and every file
        # checksum are correct, but whose DB and Worker came from different
        # legitimate instances. Byte-only verification cannot detect this.
        # Ensure fixture connections have really closed before harvesting a
        # coherent cold DB/WAL; sqlite connection context alone does not close.
        import gc
        gc.collect()
        con=sqlite3.connect(self.db)
        try:self.assertEqual(con.execute('PRAGMA wal_checkpoint(TRUNCATE)').fetchone()[0],0)
        finally:con.close()
        gc.collect()
        entries=inventory(self.root)
        raw=json.dumps({'format':1,'version':VERSION,'epoch':EPOCH,'legacy':False,'entries':entries,'managed':other}).encode()
        bad=self.temp/'mixed-valid-bytes.tar.gz'
        with tarfile.open(bad,'w:gz') as tar:
            for entry in entries:
                info=_tarinfo(entry)
                if info.isreg():
                    with (self.root/entry['path']).open('rb') as f:tar.addfile(info,f)
                else:tar.addfile(info)
            info=tarfile.TarInfo(MANIFEST);info.mode=0o600;info.size=len(raw);tar.addfile(info,io.BytesIO(raw))
        bad.chmod(0o600);self.assertEqual(verify(bad)['managed'],other)
        with self.assertRaisesRegex(ValueError,'Cold Worker instance'):
            restore(bad,self.output,offline=True)
        self.assertFalse(self.output.exists())
        self.assertFalse(list(self.temp.glob('.agent-hub-restore-*')))

    def test_same_instance_incorrect_inventory_refuses_snapshot(self):
        self.seal()
        with sqlite3.connect(self.db) as c:
            inventory=json.loads(c.execute('SELECT inventory FROM mgmt_worker').fetchone()[0])
            inventory['generation']='e'*64
            c.execute('UPDATE mgmt_worker SET inventory=?',(json.dumps(inventory),))
        with self.assertRaisesRegex(ValueError,'Cold Worker inventory'):
            archive(self.root,self.target,VERSION)
        self.assertFalse(self.target.exists())

    def test_cross_bound_actual_management_receipt_and_restored_lineage(self):
        from worker.admin_store import SkillManager,validate_cold_snapshot
        from hub.admin_protocol import fingerprint,PACKAGE_DIGESTS
        from hub.management import Management
        with sqlite3.connect(self.db) as c:restore_epoch=c.execute('SELECT restore_epoch FROM mgmt_meta').fetchone()[0]
        m=SkillManager(self.managed,restore_epoch=restore_epoch)
        try:
            before=m.snapshot();op_id='d'*32
            payload={'skill_id':'tdd','package_digest':PACKAGE_DIGESTS['tdd'],'expected_generation':before['generation']}
            fp=fingerprint('skills.install',payload)
            intent=m.prepare('skills.install',payload,op_id,fp)
            permit={k:intent[k] for k in ('op_id','fingerprint','instance_id','boot_id','before','after')}
            permit.update(permit_id='e'*32,expires_at=int(time.time())+30,restore_epoch=restore_epoch)
            # Real validated protected effect plus actual Hub worker_finish
            # implementation; only the claim/permit setup is synthetic SQL.
            receipt=m.apply(intent,permit)
            self.assertEqual(receipt['outcome'],'committed_confirmed')
            stamp=int(time.time());claim='f'*32
            with sqlite3.connect(self.db) as c:
                c.execute("INSERT INTO mgmt_worker VALUES(1,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (m.instance_id,m.boot_id,stamp,VERSION,'2.192.0','sha256:'+64*'1',1,1,json.dumps(before),EPOCH,1,0))
                c.execute("""INSERT INTO mgmt_ops(op_id,actor_kind,actor_key,request_id,fingerprint,operation,payload,expected_revision,catalog_generation,restore_epoch,state,created,deadline,instance_id,boot_id,claim_id,permit_id,permit_expires,before_ref,after_ref) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (op_id,'owner','owner','fixture-receipt',fp,'skills.install',json.dumps(payload),0,0,restore_epoch,'permit_issued',stamp,stamp+30,m.instance_id,m.boot_id,claim,permit['permit_id'],permit['expires_at'],json.dumps(intent['before']),json.dumps(intent['after'])))
            ack=Management(self.store).worker_finish({'instance_id':m.instance_id,'boot_id':m.boot_id,'op_id':op_id,'claim_id':claim,'fingerprint':fp,'receipt':receipt})
            self.assertEqual(ack['state'],'committed_confirmed')
        finally:m.close()
        self.seal()
        actual=archive(self.root,self.target,VERSION)
        self.assertEqual(actual['managed']['journal'][0]['receipt_digest'],ack['receipt_digest'])
        self.assertEqual(verify_source(self.root,self.target),actual)
        # A cold Hub can be structurally valid yet hold the wrong confirmed
        # receipt. The consistency check must reject the paired snapshot.
        with sqlite3.connect(self.db) as c:
            c.execute('UPDATE mgmt_receipts SET receipt_digest=?',('0'*64,))
        with self.assertRaisesRegex(ValueError,'receipt differs'):
            archive(self.root,self.temp/'wrong-receipt.tar.gz',VERSION)
        with self.assertRaisesRegex(ValueError,'receipt differs'):
            verify_source(self.root,self.target)
        # The previously verified real snapshot still restores. New identity
        # can seal again; historical journal/receipt identities remain linked.
        restore(self.target,self.output,offline=True)
        rdb=self.output/'data/hub/hub.sqlite3';epoch=mode(rdb)[1]
        evidence(rdb,epoch);admission(rdb,'release-recovery',epoch,reviewed=True,restored=True)
        new_epoch='9'*32;admission(rdb,'begin',new_epoch);evidence(rdb,new_epoch);admission(rdb,'seal',new_epoch)
        new_archive=archive(self.output,self.temp/'restored-lineage.tar.gz',VERSION)
        self.assertEqual(new_archive['managed']['journal'],actual['managed']['journal'])
        self.assertIn(actual['managed']['instance_id'],new_archive['managed']['previous_instances'])

    def test_no_permit_journal_requires_exact_hub_noeffect_commitment(self):
        from worker.admin_store import SkillManager
        from hub.admin_protocol import fingerprint,PACKAGE_DIGESTS
        from hub.management import Management
        with sqlite3.connect(self.db) as c:restore_epoch=c.execute('SELECT restore_epoch FROM mgmt_meta').fetchone()[0]
        m=SkillManager(self.managed,restore_epoch=restore_epoch)
        try:
            before=m.snapshot();op_id='d'*32;claim='f'*32;stamp=int(time.time())
            payload={'skill_id':'tdd','package_digest':PACKAGE_DIGESTS['tdd'],'expected_generation':before['generation']}
            fp=fingerprint('skills.install',payload);intent=m.prepare('skills.install',payload,op_id,fp)
            # Hub issued permission but Worker never received/persisted it.
            proof=m.reconcile(op_id);self.assertEqual(proof['permit_id'],'');self.assertFalse(proof['applied'])
            with sqlite3.connect(self.db) as c:
                c.execute("INSERT INTO mgmt_worker VALUES(1,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (m.instance_id,m.boot_id,stamp,VERSION,'2.192.0','sha256:'+64*'1',1,1,json.dumps(before),EPOCH,1,0))
                c.execute("""INSERT INTO mgmt_ops(op_id,actor_kind,actor_key,request_id,fingerprint,operation,payload,expected_revision,catalog_generation,restore_epoch,state,created,deadline,instance_id,boot_id,claim_id,permit_id,permit_expires,before_ref,after_ref) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (op_id,'owner','owner','fixture-no-ack',fp,'skills.install',json.dumps(payload),0,0,restore_epoch,'permit_issued',stamp,stamp+30,m.instance_id,m.boot_id,claim,'e'*32,stamp+30,json.dumps(intent['before']),json.dumps(intent['after'])))
            ans=Management(self.store).worker_no_effect({'instance_id':m.instance_id,'boot_id':m.boot_id,'op_id':op_id,'claim_id':claim,'fingerprint':fp,'before':intent['before'],'journal_commitment':proof['journal_commitment']})
            self.assertEqual(ans['state'],'failed_no_effect')
            m.acknowledge_reconciliation(op_id,proof)
        finally:m.close()
        self.seal();snapshot=archive(self.root,self.target,VERSION)
        self.assertEqual(snapshot['managed']['journal'][0]['permit_id'],'')
        with sqlite3.connect(self.db) as c:
            self.assertIsNone(c.execute('SELECT 1 FROM mgmt_receipts').fetchone())
            c.execute("UPDATE mgmt_ops SET result='{}'")
        with self.assertRaisesRegex(ValueError,'without exact durable no-effect'):
            archive(self.root,self.temp/'bad-noeffect.tar.gz',VERSION)
        with sqlite3.connect(self.db) as c:c.execute('DELETE FROM mgmt_ops')
        with self.assertRaisesRegex(ValueError,'does not match terminal Hub operation'):
            archive(self.root,self.temp/'missing-op.tar.gz',VERSION)

    def test_restore_handoff_private_proof_rejects_wrong_volume_or_epoch(self):
        from hub.recovery_admin import check_recovery,RECOVERY_PROOF
        self.seal();archive(self.root,self.target,VERSION);restore(self.target,self.output,offline=True)
        check_recovery(self.output)
        recovered=self.output/'data/managed';original=self.temp/'recovered-original';recovered.rename(original)
        wrong=self.temp/'recovered-wrong';create_managed(wrong);wrong.rename(recovered)
        with self.assertRaisesRegex(ValueError,'verified recovery proof'):check_recovery(self.output)
        recovered.rename(wrong);original.rename(recovered)
        mark=self.output/'data/hub'/RECOVERY_PROOF
        self.assertEqual(mark.stat().st_mode&0o777,0o600)
        original_marker=mark.read_bytes();value=json.loads(original_marker);value['epoch']='f'*32;mark.write_text(json.dumps(value))
        with self.assertRaisesRegex(ValueError,'digest differs|different epoch'):check_recovery(self.output)
        mark.write_bytes(original_marker);check_recovery(self.output)
        mark.unlink()
        with self.assertRaises(OSError):check_recovery(self.output)
        # The local release cannot bypass a validated installer handoff.
        rdb=self.output/'data/hub/hub.sqlite3';epoch=mode(rdb)[1];evidence(rdb,epoch)
        with self.assertRaises(OSError):admission(rdb,'release-recovery',epoch,reviewed=True,restored=True)
        self.assertEqual(mode(rdb)[0],'recovery')
        mark.write_bytes(original_marker);mark.chmod(0o600)
        with sqlite3.connect(rdb) as c:
            inv=json.loads(c.execute('SELECT inventory FROM mgmt_worker').fetchone()[0]);inv['generation']='d'*64
            c.execute('UPDATE mgmt_worker SET inventory=?',(json.dumps(inv),))
        with self.assertRaisesRegex(ValueError,'Cold Worker inventory'):
            admission(rdb,'release-recovery',epoch,reviewed=True,restored=True)
        self.assertEqual(mode(rdb)[0],'recovery')
        evidence(rdb,epoch);admission(rdb,'release-recovery',epoch,reviewed=True,restored=True)
        self.assertEqual(mode(rdb)[0],'open')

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
        import asyncio
        from hub.auth import OAuth
        from hub.admin_auth import create_family
        from hub.admin_protocol import GROUPS
        oauth=OAuth(self.store,'https://example.invalid','historical-expired-password')
        stamp=int(time.time())
        with self.store.db(True) as c:
            c.execute('UPDATE mgmt_meta SET enabled=1')
            family=create_family(c,'old-client',['jobs','offline_access','worker.manage'],stamp,
                groups=GROUPS,expires=stamp+3600,approval_hash='a'*64)
            tokens=oauth._issue(c,'old-client',['jobs','offline_access','worker.manage'],stamp,family)
            c.execute('INSERT INTO auth VALUES(?,?,?,?)',('pending','mgmt-pending',json.dumps({'client_id':'old-client','params':{'scopes':['jobs','worker.manage']}}),stamp+3600))
            c.execute('INSERT INTO auth VALUES(?,?,?,?)',('code','mgmt-code',json.dumps({'client_id':'old-client','scopes':['jobs','worker.manage'],'management':{'approved':True}}),stamp+3600))
        old=asyncio.run(oauth.load_access_token(tokens.access_token));self.assertIn('worker.manage',old.scopes)
        self.seal();archive(self.root,self.target,VERSION)
        prepare_upgrade(self.root,self.target)
        self.assertEqual(mode(self.db)[0],'recovery')
        with self.assertRaises(ValueError):self.store.submit('must not run','synthetic')
        with sqlite3.connect(self.db) as c:
            self.assertEqual(c.execute("SELECT COUNT(*) FROM auth WHERE kind='access'").fetchone()[0],2)
            self.assertIsNone(c.execute("SELECT 1 FROM auth WHERE key IN ('mgmt-pending','mgmt-code')").fetchone())
            self.assertEqual(c.execute('SELECT enabled FROM mgmt_meta').fetchone()[0],0)
        down=asyncio.run(oauth.load_access_token(tokens.access_token));self.assertEqual(set(down.scopes),{'jobs','offline_access'})
        # Even if a later owner enables the same image combination, the old
        # family cannot revive its old management grant.
        with sqlite3.connect(self.db) as c:c.execute('UPDATE mgmt_meta SET enabled=1')
        down=asyncio.run(oauth.load_access_token(tokens.access_token));self.assertNotIn('worker.manage',down.scopes)

    def test_modern_inplace_release_checks_actual_new_worker_inventory(self):
        self.seal();archive(self.root,self.target,VERSION);prepare_upgrade(self.root,self.target)
        epoch=mode(self.db)[1];evidence(self.db,epoch)
        # Same persistent Worker instance can nevertheless point at an older
        # generation; an epoch-only binding would incorrectly reopen it.
        with sqlite3.connect(self.db) as c:
            info=json.loads(c.execute('SELECT inventory FROM mgmt_worker').fetchone()[0]);info['generation']='a'*64
            c.execute('UPDATE mgmt_worker SET inventory=?',(json.dumps(info),))
        with self.assertRaisesRegex(ValueError,'sealed in-place generation'):
            admission(self.db,'release-recovery',epoch,reviewed=True,restored=True)
        self.assertEqual(mode(self.db)[0],'recovery')
        evidence(self.db,epoch);admission(self.db,'release-recovery',epoch,reviewed=True,restored=True)
        self.assertEqual(mode(self.db)[0],'open')

    def test_modern_inplace_same_instance_and_generation_but_older_journal_refused(self):
        from worker.admin_store import SkillManager,validate_cold_snapshot
        from hub.admin_protocol import fingerprint
        from hub.management import Management
        wrong=self.temp/'same-instance-old-journal'
        # Copy a truly older, valid managed volume before a no-effect read
        # receipt. Its active generation and instance will stay identical.
        shutil.copytree(self.managed,wrong,symlinks=True)
        old=validate_cold_snapshot(wrong)
        with sqlite3.connect(self.db) as c:restore_epoch=c.execute('SELECT restore_epoch FROM mgmt_meta').fetchone()[0]
        m=SkillManager(self.managed,restore_epoch=restore_epoch)
        try:
            before=m.snapshot();op_id='d'*32;stamp=int(time.time());claim='f'*32
            payload={};fp=fingerprint('storage.inspect',payload)
            intent=m.prepare('storage.inspect',payload,op_id,fp)
            permit={k:intent[k] for k in ('op_id','fingerprint','instance_id','boot_id','before','after')}
            permit.update(permit_id='e'*32,expires_at=stamp+30,restore_epoch=restore_epoch)
            receipt=m.apply(intent,permit)
            self.assertEqual(receipt['outcome'],'committed_confirmed')
            self.assertEqual(intent['before'],intent['after'])
            with sqlite3.connect(self.db) as c:
                c.execute("INSERT INTO mgmt_worker VALUES(1,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (m.instance_id,m.boot_id,stamp,VERSION,'2.192.0','sha256:'+64*'1',1,1,json.dumps(before),EPOCH,1,0))
                c.execute("""INSERT INTO mgmt_ops(op_id,actor_kind,actor_key,request_id,fingerprint,operation,payload,expected_revision,catalog_generation,restore_epoch,state,created,deadline,instance_id,boot_id,claim_id,permit_id,permit_expires,before_ref,after_ref) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (op_id,'owner','owner','fixture-inspect',fp,'storage.inspect',json.dumps(payload),0,0,restore_epoch,'permit_issued',stamp,stamp+30,m.instance_id,m.boot_id,claim,permit['permit_id'],permit['expires_at'],json.dumps(intent['before']),json.dumps(intent['after'])))
            ack=Management(self.store).worker_finish({'instance_id':m.instance_id,'boot_id':m.boot_id,'op_id':op_id,'claim_id':claim,'fingerprint':fp,'receipt':receipt})
            self.assertEqual(ack['state'],'committed_confirmed')
        finally:m.close()
        new=validate_cold_snapshot(self.managed)
        self.assertEqual(new['instance_id'],old['instance_id']);self.assertEqual(new['generation'],old['generation'])
        self.assertEqual((old['journal_count'],new['journal_count']),(0,1));self.assertNotEqual(new['journal_digest'],old['journal_digest'])
        self.seal();archive(self.root,self.target,VERSION);prepare_upgrade(self.root,self.target)
        epoch=mode(self.db)[1];correct=self.temp/'correct-managed-new-journal';self.managed.rename(correct);wrong.rename(self.managed)
        # This evidence is derived from the actual older volume, not a
        # hand-edited hash. Stale journal alone is sufficient to fail closed.
        evidence(self.db,epoch)
        with self.assertRaisesRegex(ValueError,'sealed in-place generation'):
            admission(self.db,'release-recovery',epoch,reviewed=True,restored=True)
        self.assertEqual(mode(self.db)[0],'recovery')
        self.managed.rename(wrong);correct.rename(self.managed)
        evidence(self.db,epoch);admission(self.db,'release-recovery',epoch,reviewed=True,restored=True)
        self.assertEqual(mode(self.db)[0],'open')

    def test_legacy_cold_restore_uses_new_worker_token_and_auth_gate(self):
        with sqlite3.connect(self.db) as c:
            for (table,) in c.execute("SELECT name FROM sqlite_master WHERE type='table' AND name GLOB 'mgmt_*'").fetchall():c.execute('DROP TABLE '+table)
        self.managed.rename(self.temp/'legacy-excluded-managed')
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
        from hub.recovery_admin import check_recovery
        check_recovery(self.output)
        # Migrate the older restored DB to candidate schema while the legacy
        # backup lock remains. Only an empty first managed inventory is valid.
        Store(path);epoch=mode(path)[1];create_managed(self.output/'data/managed');evidence(path,epoch)
        admission(path,'release-recovery',epoch,reviewed=True,restored=True)
        self.assertEqual(mode(path)[0],'open')

    def test_legacy_inplace_requires_reviewed_binding_before_candidate_release(self):
        with sqlite3.connect(self.db) as c:
            for (table,) in c.execute("SELECT name FROM sqlite_master WHERE type='table' AND name GLOB 'mgmt_*'").fetchall():c.execute('DROP TABLE '+table)
        self.managed.rename(self.temp/'legacy-inplace-excluded-managed')
        prepare_legacy(self.root,EPOCH)
        archive(self.root,self.target,'0.3.4',legacy=True)
        # A separately copied, perfectly valid old locked DB started directly
        # with candidate code (bypassing verified upgrade) remains recovery.
        bypass=self.temp/'unreviewed';shutil.copytree(self.root,bypass,symlinks=True)
        bdb=bypass/'data/hub/hub.sqlite3';Store(bdb)
        create_managed(bypass/'data/managed');bepoch=mode(bdb)[1];evidence(bdb,bepoch)
        with self.assertRaisesRegex(ValueError,'no durable reviewed binding'):
            admission(bdb,'release-recovery',bepoch,reviewed=True,restored=True)
        self.assertEqual(mode(bdb)[0],'recovery')
        # Reviewed in-place legacy upgrade binds the old physical gate. New
        # admission epoch differs; ordinary jobs credentials are retained.
        prepare_upgrade(self.root,self.target)
        Store(self.db);epoch=mode(self.db)[1];self.assertNotEqual(epoch,EPOCH)
        create_managed(self.managed);evidence(self.db,epoch)
        with sqlite3.connect(self.db) as c:
            self.assertEqual(c.execute("SELECT COUNT(*) FROM auth WHERE kind='access'").fetchone()[0],1)
        admission(self.db,'release-recovery',epoch,reviewed=True,restored=True)
        self.assertEqual(mode(self.db)[0],'open')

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
  if [[ "$1" == seal ]]; then "$PYTHON" -c 'import sys;from fixtures import evidence;evidence(sys.argv[1],sys.argv[2])' "$HUB_DB" "$2"; fi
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
        home=self.temp/'install';home.mkdir()
        for rel in ('compose.yaml','hub/server.py','worker/runner.py'):
            p=home/rel;p.parent.mkdir(parents=True,exist_ok=True);p.touch()
        (home/'hub/__init__.py').write_text('VERSION = "0.4.0"\n')
        shutil.copyfile(ROOT/'hub/resources.py',home/'hub/resources.py')
        shutil.copyfile(ROOT/'.gitignore',home/'.gitignore')
        subprocess.run(['git','init','-q'],cwd=home,check=True)
        subprocess.run(['git','add','.'],cwd=home,check=True)
        subprocess.run(['git','-c','user.name=Fixture','-c','user.email=fixture@example.invalid','commit','-qm','install fixture'],cwd=home,check=True)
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
                 HUB_BASE_URL='https://fixture.invalid',HUB_PORT='18888',HUB_IMAGE_ID='untrusted-claim',WORKER_IMAGE_ID='untrusted-claim')
        result=subprocess.run(['bash',str(ROOT/'install.sh'),'--https'],cwd=home,env=env,capture_output=True,text=True,timeout=15)
        self.assertEqual(result.returncode,0,result.stdout+result.stderr)
        cfg=dict(line.split('=',1) for line in (home/'.env').read_text().splitlines())
        self.assertEqual(cfg['HUB_IMAGE_ID'],'sha256:'+63*'0'+'1')
        self.assertEqual(cfg['WORKER_IMAGE_ID'],'sha256:'+63*'0'+'2')
        log=calls.read_text();self.assertLess(log.index('image inspect'),log.index('compose start'))
        self.assertNotIn('untrusted-claim',(home/'.env').read_text())
        # Existing DB cannot be silently rebuilt via ordinary installer.
        (home/'data/hub/hub.sqlite3').touch()
        before=(home/'.env').read_bytes();calls.write_text('')
        result=subprocess.run(['bash',str(ROOT/'install.sh'),'--https'],cwd=home,env=env,capture_output=True,text=True,timeout=15)
        self.assertNotEqual(result.returncode,0);self.assertEqual((home/'.env').read_bytes(),before)
        self.assertNotIn('compose build',calls.read_text())

    def test_automatic_release_requires_exact_transaction_and_fresh_identity(self):
        from hub.recovery_admin import auto_resume
        import hashlib
        self.seal();images={'hub':'sha256:'+'a'*64,'worker':'sha256:'+'1'*64}
        archive(self.root,self.target,'0.4.0',images=images)
        seed=dict(nonce=EPOCH,source='d'*64,release=VERSION)
        prepare_upgrade(self.root,self.target,images,auto=seed)
        epoch=auto_resume(self.root,self.target,EPOCH,'d'*64,VERSION)
        self.assertEqual(mode(self.db),('recovery',epoch))
        with self.assertRaises(ValueError):auto_resume(self.root,self.target,EPOCH,'e'*64,VERSION)
        proof={**seed,'archive':hashlib.sha256(self.target.read_bytes()).hexdigest()}
        auto=dict(proof=proof,hub_image=images['hub'],worker_image=images['worker'],cli='2.192.0')
        with sqlite3.connect(self.db) as c:
            c.execute("UPDATE mgmt_meta SET hub_image_id=?,worker_image_id=?",tuple(images.values()))
            c.execute("INSERT INTO settings(key,value) VALUES('paused','true') ON CONFLICT(key) DO UPDATE SET value='true'")
            c.execute("UPDATE mgmt_admission SET health_fence='fixture'")
        evidence(self.db,epoch,age=31)
        with self.assertRaises(ValueError):admission(self.db,'release-inplace',epoch,reviewed=True,auto=auto)
        evidence(self.db,epoch)
        with self.assertRaises(ValueError):admission(self.db,'release-inplace',epoch,reviewed=True,auto={**auto,'proof':{**proof,'source':'e'*64}})
        with self.assertRaises(ValueError):admission(self.db,'release-inplace',epoch,reviewed=True,auto={**auto,'cli':'2.192.1'})
        with self.assertRaises(ValueError):admission(self.db,'release-inplace',epoch,reviewed=True,auto={**auto,'hub_image':'sha256:'+'f'*64})
        with sqlite3.connect(self.db) as c:
            correct=json.loads(c.execute("SELECT inventory FROM mgmt_worker WHERE id=1").fetchone()[0])
        held=correct['control_reserve']
        for bad in (None,{**held,'state':'released','allocated_bytes':0,'allocated_inodes':0},
                    {**held,'state':'missing_unknown'},{**held,'state':'invalid'},
                    {**held,'allocated_bytes':held['required_bytes']-1},{**held,'allocated_inodes':31}):
            incorrect=dict(correct)
            if bad is None:incorrect.pop('control_reserve')
            else:incorrect['control_reserve']=bad
            with sqlite3.connect(self.db) as c:
                c.execute("UPDATE mgmt_worker SET inventory=?",(json.dumps(incorrect),))
            with self.assertRaises(ValueError):admission(self.db,'release-inplace',epoch,reviewed=True,auto=auto)
            self.assertEqual(mode(self.db),('recovery',epoch))
        evidence(self.db,epoch)
        admission(self.db,'release-inplace',epoch,reviewed=True,auto=auto)
        self.assertEqual(mode(self.db),('open',epoch));self.assertTrue(self.store.settings()['paused'])
        with sqlite3.connect(self.db) as c:self.assertEqual(c.execute('SELECT health_fence FROM mgmt_admission').fetchone()[0],'fixture')
        with self.assertRaises(ValueError):admission(self.db,'release-inplace',epoch,reviewed=True,auto=auto)

    def test_completed_marker_old_receipt_and_new_durable_completion_survive_epoch_change(self):
        from hub.recovery_admin import (completed_marker,config_digest,publish_auto_marker,
                                        require_unstarted_marker,read_auto_marker,RECOVERY_BINDING_KEY)
        from hub.management import health_stop
        import hashlib
        # The archive's configuration is the OLD source, not the new target.
        cfg=dict(mode='https',url='https://target.invalid',port='18766',bind='127.0.0.1',tls='1',cli='2.192.0')
        marker_path=self.root/'.agent-hub-backup.auto'
        marker=dict(nonce=EPOCH,tree='d'*64,release=VERSION,caddy='caddy',config=cfg)
        images={'hub':'sha256:'+'a'*64,'worker':'sha256:'+'1'*64}
        runtime={'HUB_MODE':cfg['mode'],'HUB_BASE_URL':cfg['url'],'HUB_PORT':cfg['port'],
                 'HUB_BIND':cfg['bind'],'CODEBUDDY_VERSION':cfg['cli'],'HUB_IMAGE_ID':images['hub'],'WORKER_IMAGE_ID':images['worker']}
        original=self.root/('.agent-hub-backup.'+EPOCH+'.tar.gz')
        publish_auto_marker(marker_path,marker)
        require_unstarted_marker(self.root,marker_path)
        self.seal();archive(self.root,original,'0.4.3',images=images)
        sha=hashlib.sha256(original.read_bytes()).hexdigest()
        seed=dict(nonce=EPOCH,source=marker['tree'],release=VERSION,config=config_digest(cfg))
        prepare_upgrade(self.root,original,images,auto=seed)
        epoch=mode(self.db)[1]
        evidence(self.db,epoch)
        with sqlite3.connect(self.db) as c:
            c.execute("UPDATE mgmt_meta SET hub_image_id=?,worker_image_id=?",tuple(images.values()))
        self.conf.write_text('ADMIN_PASSWORD=fixture\nWORKER_TOKEN=fixture\n'+''.join(k+'='+v+'\n' for k,v in runtime.items()))
        admission(self.db,'release-inplace',epoch,reviewed=True,
                 auto=dict(proof={**seed,'archive':sha},hub_image=images['hub'],worker_image=images['worker'],cli=cfg['cli']))
        def prove(other_images=images,other_runtime=runtime):
            return completed_marker(self.root,marker_path,other_images,VERSION,cfg['cli'],other_runtime)
        self.assertEqual(prove(),epoch)
        self.assertNotIn(RECOVERY_BINDING_KEY,self.store.status()['settings'])
        self.assertNotIn(RECOVERY_BINDING_KEY,self.store.web_snapshot()['settings'])
        # Normal later job/artifact data and an ordinary sealed backup are
        # unrelated to the original completion, and must not be rolled back.
        job=self.store.submit('new after upgrade','fixture')
        current=self.store.claim('w')
        self.store.finish(job['id'],current['lease'],'w','succeeded',artifacts={'new.txt':b'new'})
        next_epoch='e'*32
        admission(self.db,'begin',next_epoch);evidence(self.db,next_epoch)
        admission(self.db,'seal',next_epoch)
        with self.assertRaises(ValueError):prove()
        ordinary=self.root/'ordinary.tar.gz'
        archive(self.root,ordinary,VERSION,images=images)
        admission(self.db,'release-sealed',next_epoch,reviewed=True)
        self.assertEqual(prove(),epoch)
        with self.store.db(True) as c:
            health_stop(c,'fixture');c.execute("UPDATE settings SET value='true' WHERE key='paused'")
            c.execute("DELETE FROM mgmt_audit WHERE effect='maintenance.release-inplace'")
        self.assertEqual(prove(),epoch) # new durable receipt independent of audit
        self.assertTrue(self.store.settings()['paused'])
        self.assertEqual(self.store.get(job['id'])['status'],'succeeded')
        self.assertEqual(hashlib.sha256(original.read_bytes()).hexdigest(),sha)
        with self.assertRaises(ValueError):prove({**images,'worker':'sha256:'+'f'*64})
        with self.assertRaises(ValueError):prove(other_runtime={**runtime,'HUB_PORT':'17777'})
        with self.assertRaises(ValueError):require_unstarted_marker(self.root,marker_path)
        saved=original.with_suffix('.hidden');original.rename(saved)
        with self.assertRaises(OSError):prove()
        with self.assertRaises(ValueError):require_unstarted_marker(self.root,marker_path)
        saved.rename(original)
        # Reproduce exact v042/v043 binding lacking durable config/receipt.
        with sqlite3.connect(self.db) as c:
            b=json.loads(c.execute("SELECT value FROM settings WHERE key=?",(RECOVERY_BINDING_KEY,)).fetchone()[0])
            b.pop('completion');b['auto'].pop('config')
            c.execute("UPDATE settings SET value=? WHERE key=?",(json.dumps(b),RECOVERY_BINDING_KEY))
        with self.assertRaisesRegex(ValueError,'evidence unavailable'):prove()
        with sqlite3.connect(self.db) as c:
            c.execute("INSERT INTO mgmt_audit(created,actor_ref,effect,target,state,detail) VALUES(?,?,?,?,?,?)",
                (int(time.time()),'local','maintenance.release-inplace',epoch,'open',json.dumps({**images,'cli':cfg['cli']})))
        self.assertEqual(prove(),epoch)
        with sqlite3.connect(self.db) as c:
            restore_epoch=c.execute("SELECT restore_epoch FROM mgmt_meta").fetchone()[0]
            c.execute("UPDATE mgmt_meta SET restore_epoch=?",('f'*32,))
        with self.assertRaises(ValueError):prove()
        with sqlite3.connect(self.db) as c:c.execute("UPDATE mgmt_meta SET restore_epoch=?",(restore_epoch,))
        # Old evidence in place; new explicit options are separately persisted.
        replacement={**marker,'nonce':'c'*32,'tree':'1'*64,'caddy':'','config':{**cfg,'port':'18888','tls':'0'}}
        publish_auto_marker(marker_path,replacement,previous=marker)
        self.assertEqual(read_auto_marker(marker_path),replacement)
        self.assertEqual(marker_path.stat().st_nlink,1)
        require_unstarted_marker(self.root,marker_path)
        with self.assertRaises(ValueError):publish_auto_marker(marker_path,previous=marker)
        self.assertEqual(mode(self.db)[0],'open')
        publish_auto_marker(marker_path,previous=replacement)
        self.assertFalse(marker_path.exists())
        self.assertEqual(hashlib.sha256(original.read_bytes()).hexdigest(),sha)
        self.assertTrue(ordinary.exists())

    def test_manual_backup_pressure_rejects_before_maintenance(self):
        script=self.root/'scripts';script.mkdir()
        shutil.copyfile(ROOT/'scripts/backup.sh',script/'backup.sh')
        binpath=self.temp/'fakebin';binpath.mkdir()
        python=binpath/'python3'
        python.write_text("""#!/bin/sh
echo "$*" >> "$CALLS"
if [ "$*" = '-m hub.maintenance protocol' ]; then echo "$SCHEMA"; exit 0; fi
if [ "$2" = hub.recovery_admin ] && [ "$3" = preflight ]; then exit 42; fi
exit 99
""");python.chmod(0o755)
        docker=binpath/'docker';docker.write_text('#!/bin/sh\necho docker-called >> "$CALLS"\nexit 99\n');docker.chmod(0o755)
        calls=self.temp/'calls'
        initial=mode(self.db)
        for schema,args in (('v040',[]),('legacy',['--legacy-cold','--confirm-ingress-blocked','--confirm-reconciled','0.3.4'])):
            calls.write_text('')
            env={**os.environ,'SCHEMA':schema,'CALLS':str(calls),'PATH':str(binpath)+':'+os.environ['PATH']}
            result=subprocess.run(['bash',str(script/'backup.sh'),*args,str(self.target)],env=env,capture_output=True,text=True,timeout=10)
            self.assertEqual(result.returncode,42)
            self.assertEqual(len(calls.read_text().splitlines()),2)
            self.assertIn('hub.recovery_admin preflight',calls.read_text())
            self.assertNotIn('docker-called',calls.read_text())
            self.assertEqual(mode(self.db),initial)
            self.assertFalse(self.target.exists())

    def test_interrupted_private_archive_not_candidate_source_or_docker_context(self):
        # Real Git ignore behavior plus the actual installer digest function;
        # leave the unknown private partial archive untouched.
        home=self.temp/'checkout';home.mkdir()
        shutil.copyfile(ROOT/'.gitignore',home/'.gitignore')
        shutil.copyfile(ROOT/'.dockerignore',home/'.dockerignore')
        (home/'source.txt').write_text('fixture source')
        def git(*args):return subprocess.check_output(['git',*args],cwd=home,text=True).strip()
        git('init','-q');git('add','.');git('-c','user.name=Fixture','-c','user.email=fixture@example.invalid','commit','-qm','fixture')
        script=(ROOT/'install.sh').read_text();start=script.index('source_digest(){');end=script.index('# Match source bytes',start)
        command=script[start:end]+'\nsource_digest'
        def digest():return subprocess.check_output(['bash','-c',command],cwd=home,text=True).strip()
        before=digest()
        partial=home/'.agent-hub-sealed-killed-fixture';partial.write_bytes(b'private interrupted archive')
        self.assertEqual(git('check-ignore',partial.name),partial.name)
        self.assertIn('.agent-hub-sealed-*',(home/'.dockerignore').read_text().splitlines())
        self.assertEqual(digest(),before)
        self.assertEqual(partial.read_bytes(),b'private interrupted archive')
        (home/'source.txt').write_text('changed fixture')
        self.assertNotEqual(digest(),before)

    def test_auto_preflight_rejects_archive_pressure_before_freeze(self):
        from hub.recovery_admin import preflight
        from unittest.mock import patch
        from types import SimpleNamespace
        result=preflight(self.root,self.target)
        self.assertGreater(result['archive_bound'],self.db.stat().st_size)
        for bytes_free,inodes in ((1024,100000),(1024**3,1)):
            with patch('hub.recovery_admin.os.statvfs',return_value=SimpleNamespace(f_bavail=bytes_free//1024,f_frsize=1024,f_favail=inodes)):
                with self.assertRaisesRegex(ValueError,'before freeze'):preflight(self.root,self.target)
            self.assertEqual(mode(self.db)[0],'open')
            self.assertFalse(self.target.exists())

    def test_auto_release_refuses_manual_inplace_and_historical(self):
        self.seal();archive(self.root,self.target,VERSION)
        prepare_upgrade(self.root,self.target)
        epoch=mode(self.db)[1];evidence(self.db,epoch)
        fake=dict(proof=dict(nonce=EPOCH,source='d'*64,release=VERSION,archive='e'*64))
        with self.assertRaisesRegex(ValueError,'exact in-place'):admission(self.db,'release-inplace',epoch,reviewed=True,auto=fake)
        self.assertEqual(mode(self.db)[0],'recovery')

    def test_image_mismatch_prevents_upgrade(self):
        self.seal();ids={'hub':'sha256:'+'a'*64,'worker':'sha256:'+'b'*64}
        archive(self.root,self.target,VERSION,images=ids)
        with self.assertRaisesRegex(ValueError,'image identities'):
            prepare_upgrade(self.root,self.target,{'hub':'sha256:'+'f'*64,'worker':ids['worker']})
        self.assertEqual(mode(self.db),('sealed',EPOCH))

if __name__=='__main__':unittest.main()
