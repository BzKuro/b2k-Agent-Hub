"""Offline managed plugin lifecycle, strict bytes, permit/recovery, and ACP wire tests."""
import errno
from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path
import secrets
import shutil
import sys
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from hub.admin_protocol import fingerprint
from worker import admin as admin_probe
from worker.admin import discover_managed
from worker import admin_store
from worker.admin_store import (AdminFault, BUNDLE_DIGEST, PACKAGE_ROOT, SkillManager, CONTROL_BYTES,
                                CONTROL_RESERVE, CONTROL_STATE, CONTROL_INODES_DIR, CONTROL_INODES,
                                RecordSpaceError, rearm_control_reserve,
                                load_package, rotate_restored_identity, validate_cold_snapshot)

TDD="tdd"
VERIFY="verification-before-completion"

class Managed(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name)/"managed"
        self.epoch=secrets.token_hex(16)
        self.m=self.manager()
        self.addCleanup(self.close)
    def manager(self,**kwargs):
        return SkillManager(self.root,restore_epoch=self.epoch,**kwargs)
    def close(self):
        if self.m:self.m.close();self.m=None
    def reboot(self,**kwargs):
        self.close();self.m=self.manager(**kwargs);return self.m
    def payload(self,name=TDD,with_digest=True):
        p={"skill_id":name,"expected_generation":self.m.snapshot()["generation"]}
        if with_digest:p["package_digest"]=self.m.manifest["skills"][name]["package_digest"]
        return p
    def prepare(self,operation,payload=None):
        if payload is None:payload={}
        return self.m.prepare(operation,payload,secrets.token_hex(16),fingerprint(operation,payload))
    def permit(self,intent,**kwargs):
        p={k:intent[k] for k in ("op_id","fingerprint","instance_id","boot_id","before","after")}
        p.update(permit_id=secrets.token_hex(16),expires_at=int(time.time())+30,restore_epoch=self.epoch)
        p.update(kwargs);return p
    def run_op(self,op,payload=None):
        intent=self.prepare(op,payload);permit=self.permit(intent)
        return intent,permit,self.m.apply(intent,permit)
    def install(self,name=TDD):
        return self.run_op("skills.install",self.payload(name))
    def journal_bytes(self,intent):
        return (self.root/"private/journal"/(intent["op_id"]+".json")).read_bytes()
    def state(self,name=TDD):
        return next(x for x in self.m.snapshot()["skills"] if x["skill_id"]==name)
    def supervisor_layout(self):
        p=self.root/"private/supervisor.lock"
        p.touch(mode=0o600);p.chmod(0o600)
        (self.root/"private/delivery").mkdir(exist_ok=True,mode=0o700)
        return p

    def test_exact_creation_under_restrictive_umask_existing_bad_mode_unchanged(self):
        new=Path(self.tmp.name)/"restricted-new"
        bad=Path(self.tmp.name)/"preexisting"
        previous=os.umask(0o077)
        try:
            bad.mkdir(mode=0o700)
            with self.assertRaises(AdminFault):SkillManager(bad)
            self.assertEqual(bad.stat().st_mode&0o777,0o700)
            self.assertFalse(list(bad.iterdir()))
            m=SkillManager(new)
            try:
                self.assertEqual(new.stat().st_mode&0o777,0o755)
                self.assertEqual((new/"private").stat().st_mode&0o777,0o700)
                self.assertEqual((new/"generations").stat().st_mode&0o777,0o755)
                self.assertEqual(m.plugin_path.resolve().stat().st_mode&0o777,0o555)
                self.assertEqual((m.plugin_path/".codebuddy-plugin/plugin.json").stat().st_mode&0o777,0o444)
            finally:m.close()
        finally:os.umask(previous)

    @staticmethod
    def low_space(*,inode=False):
        return SimpleNamespace(f_frsize=4096,f_bavail=10000 if inode else 1,
                               f_files=100000,f_favail=1 if inode else 10000)

    def test_control_reserve_actual_nonsparse_budget_and_umask(self):
        reserve=self.root/"private"/CONTROL_RESERVE
        st=reserve.stat()
        self.assertEqual(st.st_size,CONTROL_BYTES)
        self.assertGreaterEqual(st.st_blocks*512,CONTROL_BYTES)
        self.assertEqual(st.st_mode&0o777,0o600)
        self.assertEqual(st.st_nlink,1)
        self.assertEqual((st.st_uid,st.st_gid),(os.geteuid(),os.getegid()))
        info=self.m.snapshot()["control_reserve"]
        self.assertEqual(info["state"],"held")
        self.assertEqual(info["allocated_inodes"],CONTROL_INODES)
        self.assertEqual(info["required_inodes"],CONTROL_INODES)
        group=self.root/"private"/CONTROL_INODES_DIR
        files=list(group.iterdir());self.assertEqual(len(files),CONTROL_INODES)
        self.assertEqual(group.stat().st_mode&0o777,0o700)
        self.assertEqual(len({(f.stat().st_dev,f.stat().st_ino) for f in files}),CONTROL_INODES)
        for f in files:
            inode_stat=f.stat()
            self.assertEqual((inode_stat.st_size,inode_stat.st_mode&0o777,inode_stat.st_nlink),(0,0o600,1))
            self.assertEqual((inode_stat.st_uid,inode_stat.st_gid),(os.geteuid(),os.getegid()))
        _,_,r=self.run_op("storage.inspect")
        self.assertGreaterEqual(r["result"]["used_bytes"],CONTROL_BYTES)
        self.assertEqual(r["result"]["control_reserve"]["allocated_bytes"],st.st_blocks*512)
        path=Path(self.tmp.name)/"strict-reserve"
        old=os.umask(0o077)
        try:
            strict=SkillManager(path)
            try:
                st2=(path/"private"/CONTROL_RESERVE).stat()
                self.assertGreaterEqual(st2.st_blocks*512,CONTROL_BYTES)
                self.assertEqual(st2.st_mode&0o777,0o600)
            finally:strict.close()
        finally:os.umask(old)

    def test_low_space_releases_only_reserve_and_rearm_requires_cold(self):
        initial=self.m.snapshot()["generation"]
        reserve=self.root/"private"/CONTROL_RESERVE
        with patch.object(admin_store.os,"fstatvfs",return_value=self.low_space()):
            with self.assertRaisesRegex(AdminFault,"managed_control_reserve_released"):
                self.prepare("skills.install",self.payload())
        self.assertFalse(reserve.exists())
        self.assertFalse((self.root/"private"/CONTROL_INODES_DIR).exists())
        self.assertEqual(self.m.snapshot()["generation"],initial)
        self.assertEqual(self.m.snapshot()["unresolved_count"],0)
        self.assertEqual(self.m.snapshot()["control_reserve"]["state"],"released")
        self.reboot()
        self.assertFalse(reserve.exists())
        with self.assertRaises(AdminFault):self.prepare("skills.install",self.payload())
        lock=self.supervisor_layout();self.close()
        self.assertEqual(validate_cold_snapshot(self.root)["control_reserve"]["state"],"released")
        with lock.open("rb") as f:
            fcntl.flock(f,fcntl.LOCK_EX|fcntl.LOCK_NB)
            with self.assertRaises(AdminFault):rearm_control_reserve(self.root)
        self.assertFalse(reserve.exists())
        out=rearm_control_reserve(self.root)
        self.assertEqual(out["state"],"held")
        self.assertGreaterEqual(reserve.stat().st_blocks*512,CONTROL_BYTES)
        self.assertEqual(out["allocated_inodes"],CONTROL_INODES)
        self.m=self.manager();self.install()

    def test_inode_low_between_intent_and_permit_stops_effect(self):
        i=self.prepare("skills.install",self.payload());p=self.permit(i)
        with patch.object(admin_store.os,"fstatvfs",return_value=self.low_space(inode=True)), \
                patch.object(self.m,"_switch") as switch:
            with self.assertRaises(AdminFault):self.m.apply(i,p)
            switch.assert_not_called()
        self.assertEqual(self.m.snapshot()["control_reserve"]["state"],"released")
        receipt=self.m.reconcile(i["op_id"])
        self.assertEqual(receipt["outcome"],"failed_no_effect")
        self.m.acknowledge_reconciliation(i["op_id"],receipt)
        self.assertFalse(self.state()["installed"])

    def test_inode_marker_initial_enospc_frees_physical_slots_then_closes_receipt(self):
        i=self.prepare("skills.install",self.payload());permit=self.permit(i)
        group=self.root/"private"/CONTROL_INODES_DIR
        attempts=[]
        original=admin_store._write_new
        def no_inode_before_release(parent,name,raw,mode=0o600):
            try:body=json.loads(raw)
            except (ValueError,TypeError):body=None
            if isinstance(body,dict) and body.get("state")=="released":
                attempts.append(group.exists())
                if group.exists():raise OSError(errno.ENOSPC,"inode full before group release")
            return original(parent,name,raw,mode)
        with patch.object(admin_store.os,"fstatvfs",return_value=self.low_space(inode=True)), \
                patch.object(admin_store,"_write_new",side_effect=no_inode_before_release):
            with self.assertRaisesRegex(AdminFault,"managed_control_reserve_released"):
                self.m.apply(i,permit)
        self.assertEqual(attempts,[True,False])
        self.assertFalse(group.exists())
        self.assertEqual(self.m.snapshot()["control_reserve"]["allocated_inodes"],0)
        receipt=self.m.reconcile(i["op_id"]);self.assertEqual(receipt["outcome"],"failed_no_effect")
        self.m.acknowledge_reconciliation(i["op_id"],receipt)
        self.assertFalse(self.state()["installed"])

    def test_partial_inode_release_unknown_after_reboot_does_not_rebuild(self):
        i=self.prepare("skills.install",self.payload());p=self.permit(i)
        group=self.root/"private"/CONTROL_INODES_DIR
        def interrupt():
            (group/"00").unlink()
            raise OSError(errno.EIO,"interrupted release")
        with patch.object(admin_store.os,"fstatvfs",return_value=self.low_space(inode=True)), \
                patch.object(self.m,"_release_inode_group",side_effect=interrupt):
            with self.assertRaises(OSError):self.m.apply(i,p)
        self.reboot()
        self.assertEqual(len(list(group.iterdir())),CONTROL_INODES-1)
        self.assertEqual(self.m.snapshot()["control_reserve"]["state"],"invalid")
        with self.assertRaises(AdminFault):self.m.apply(i,p)
        self.assertFalse(self.state()["installed"])
        proof=self.m.reconcile(i["op_id"])
        self.m.acknowledge_reconciliation(i["op_id"],proof)
        self.supervisor_layout();self.close()
        with self.assertRaises(AdminFault):validate_cold_snapshot(self.root)
        with self.assertRaises(AdminFault):rearm_control_reserve(self.root)
        self.assertEqual(len(list(group.iterdir())),CONTROL_INODES-1)
        self.assertTrue((self.root/"private"/CONTROL_RESERVE).exists())

    def test_completed_group_release_pending_requires_explicit_rearm(self):
        i=self.prepare("skills.install",self.payload());p=self.permit(i)
        group=self.root/"private"/CONTROL_INODES_DIR
        reserve=self.root/"private"/CONTROL_RESERVE
        old_inode=reserve.stat().st_ino
        release=self.m._release_inode_group
        def interrupt_after_group():
            release()
            raise OSError(errno.EIO,"interrupted after complete group")
        with patch.object(admin_store.os,"fstatvfs",return_value=self.low_space()), \
                patch.object(self.m,"_release_inode_group",side_effect=interrupt_after_group):
            with self.assertRaises(OSError):self.m.apply(i,p)
        self.reboot()
        self.assertFalse(group.exists())
        self.assertEqual(reserve.stat().st_ino,old_inode)
        self.assertEqual(self.m.snapshot()["control_reserve"]["state"],"release_pending")
        proof=self.m.reconcile(i["op_id"]);self.m.acknowledge_reconciliation(i["op_id"],proof)
        self.supervisor_layout();self.close()
        self.assertEqual(validate_cold_snapshot(self.root)["control_reserve"]["state"],"release_pending")
        out=rearm_control_reserve(self.root)
        self.assertEqual(out["state"],"held")
        self.assertEqual(out["allocated_inodes"],CONTROL_INODES)
        self.assertEqual(reserve.stat().st_ino,old_inode)

    def test_inode_group_link_tamper_is_detected_never_released(self):
        group=self.root/"private"/CONTROL_INODES_DIR
        (group/"00").unlink()
        external=Path(self.tmp.name)/"external"
        external.write_bytes(b"unrelated");(group/"00").symlink_to(external)
        self.assertEqual(self.m.snapshot()["control_reserve"]["state"],"invalid")
        with self.assertRaises(AdminFault):self.prepare("skills.list",{})
        self.supervisor_layout();self.close()
        with self.assertRaises(AdminFault):rearm_control_reserve(self.root)
        self.assertEqual(external.read_bytes(),b"unrelated")
        self.assertTrue((group/"00").is_symlink())

    def test_enospc_at_confirmed_record_releases_reserve_and_writes_once(self):
        i=self.prepare("skills.install",self.payload());permit=self.permit(i)
        writer=admin_store._write_new
        failed=[]
        def inject(parent,name,raw,mode=0o600):
            try:value=json.loads(raw)
            except (ValueError,TypeError):value=None
            if isinstance(value,dict) and value.get("phase")=="effect_confirmed" and not failed:
                failed.append(True)
                raise OSError(errno.ENOSPC,"synthetic pre-rename space failure")
            return writer(parent,name,raw,mode)
        with patch.object(admin_store,"_write_new",side_effect=inject), \
                patch.object(self.m,"_switch",wraps=self.m._switch) as switch:
            receipt=self.m.apply(i,permit)
            self.assertEqual(switch.call_count,1)
        self.assertEqual(len(failed),1)
        self.assertEqual(receipt["outcome"],"committed_confirmed")
        self.assertTrue(receipt["applied"])
        self.assertTrue(self.state()["enabled"])
        self.assertEqual(self.m.snapshot()["control_reserve"]["state"],"released")
        self.assertFalse((self.root/"private"/CONTROL_RESERVE).exists())
        self.assertEqual(self.m.reconcile(i["op_id"]),receipt)

    def test_enospc_after_receipt_rename_does_not_rewrite_receipt_or_switch(self):
        i=self.prepare("skills.install",self.payload());permit=self.permit(i)
        writer=admin_store._write_json;writes=[]
        def inject(parent,name,value,owner,create=False):
            output=writer(parent,name,value,owner,create)
            if value.get("phase")=="terminal":
                writes.append(True)
                raise RecordSpaceError(OSError(errno.ENOSPC,"synthetic post-rename uncertainty"),False)
            return output
        with patch.object(admin_store,"_write_json",side_effect=inject), \
                patch.object(self.m,"_switch",wraps=self.m._switch) as switch:
            receipt=self.m.apply(i,permit)
            self.assertEqual(switch.call_count,1)
        self.assertEqual(len(writes),1)
        self.assertEqual(receipt["outcome"],"needs_recovery")
        self.reboot()
        self.assertEqual(self.m.snapshot()["control_reserve"]["state"],"released")
        self.assertEqual(self.m.reconcile(i["op_id"])["outcome"],"committed_confirmed")
        self.assertTrue(self.state()["enabled"])

    def test_unsupported_fallocate_disables_management_without_sparse_placeholder(self):
        root=Path(self.tmp.name)/"unsupported"
        with patch.object(admin_store.os,"posix_fallocate",side_effect=OSError(errno.EOPNOTSUPP,"fixture")):
            manager=SkillManager(root)
        try:
            self.assertEqual(manager.snapshot()["control_reserve"]["state"],"allocation_unavailable")
            self.assertFalse((root/"private"/CONTROL_RESERVE).exists())
            payload={}
            with self.assertRaises(AdminFault):
                manager.prepare("skills.list",payload,secrets.token_hex(16),fingerprint("skills.list",payload))
        finally:manager.close()

    def test_sparse_or_missing_reserve_is_not_automatically_rebuilt(self):
        reserve=self.root/"private"/CONTROL_RESERVE
        reserve.unlink()
        self.reboot()
        self.assertEqual(self.m.snapshot()["control_reserve"]["state"],"missing_unknown")
        self.assertFalse(reserve.exists())
        with self.assertRaises(AdminFault):self.prepare("skills.list",{})
        # A sparse file of the right logical size cannot impersonate reserve.
        with reserve.open("wb") as f:f.truncate(CONTROL_BYTES)
        reserve.chmod(0o600)
        self.assertEqual(self.m.snapshot()["control_reserve"]["state"],"invalid")
        self.supervisor_layout();self.close()
        with self.assertRaises(AdminFault):validate_cold_snapshot(self.root)
        with self.assertRaises(AdminFault):rearm_control_reserve(self.root)
        self.assertTrue(reserve.exists())
        self.assertLess(reserve.stat().st_blocks*512,CONTROL_BYTES)

    def test_actual_io_failure_does_not_free_reserve_as_space_failure(self):
        i=self.prepare("skills.install",self.payload());permit=self.permit(i)
        with patch.object(self.m,"_save",side_effect=OSError(errno.EIO,"synthetic I/O failure")):
            with self.assertRaises(OSError):self.m.apply(i,permit)
        self.assertTrue((self.root/"private"/CONTROL_RESERVE).is_file())
        self.reboot()
        self.assertEqual(self.m.snapshot()["control_reserve"]["state"],"held")
        self.assertFalse(self.state()["installed"])

    def test_fixed_manifest_and_empty_bootstrap(self):
        manifest,package=load_package(PACKAGE_ROOT)
        self.assertEqual(manifest["bundle_digest"],BUNDLE_DIGEST)
        self.assertEqual(len(package),9)
        self.assertEqual(hashlib.sha256(package["skills/tdd/SKILL.md"]).hexdigest(),
                         "c8358c26b38662447fd4fc49ac2cd6c180da39936d173198310dfcd7273caa96")
        self.assertEqual(hashlib.sha256(package["skills/verification-before-completion/SKILL.md"]).hexdigest(),
                         "339a4b560dd9457cc64a362ac7d6901421101925c55f4f40dec72db82e3b3c5f")
        self.assertFalse(any(x["installed"] for x in self.m.snapshot()["skills"]))
        self.assertFalse((self.m.plugin_path/"skills").exists())
        self.assertEqual((self.root/"private").stat().st_mode&0o777,0o700)

    def test_lifecycle_and_atomic_replay(self):
        initial=self.m.snapshot()["generation"]
        i,p,r=self.install()
        self.assertEqual(r["outcome"],"committed_confirmed")
        self.assertTrue(r["applied"])
        self.assertEqual(r["after"],r["observed"])
        link=os.readlink(self.m.plugin_path);journal=self.journal_bytes(i)
        self.assertEqual(r,self.m.apply(i,p));self.assertEqual(journal,self.journal_bytes(i))
        self.assertEqual(link,os.readlink(self.m.plugin_path))
        with self.assertRaises(AdminFault):self.m.apply(i,{**p,"permit_id":secrets.token_hex(16)})
        self.assertTrue(self.state()["enabled"])
        self.assertEqual((self.m.plugin_path/"skills/tdd/SKILL.md").stat().st_mode&0o777,0o444)
        self.install(VERIFY)
        _,_,r=self.run_op("skills.disable",self.payload(with_digest=False))
        self.assertTrue(r["applied"]);self.assertTrue(self.state()["installed"]);self.assertFalse(self.state()["enabled"])
        self.assertFalse((self.m.plugin_path/"skills/tdd").exists())
        self.assertTrue((self.m.plugin_path/"skills"/VERIFY/"SKILL.md").exists())
        self.run_op("skills.rollback",self.payload());self.assertTrue(self.state()["enabled"])
        self.run_op("skills.remove",self.payload(with_digest=False));self.assertFalse(self.state()["installed"])
        self.run_op("skills.rollback",self.payload());self.assertTrue(self.state()["enabled"])
        _,_,r=self.run_op("skills.update",self.payload());self.assertFalse(r["applied"])
        self.assertEqual(r["before"],r["after"])
        self.assertNotEqual(initial,self.m.snapshot()["generation"])
        self.reboot();self.assertTrue(self.state()["enabled"]);self.assertTrue(self.state(VERIFY)["enabled"])

    def test_invalid_digest_and_generation_no_intent(self):
        for p in ({**self.payload(),"package_digest":"0"*64},
                  {**self.payload(),"expected_generation":"1"*64},
                  {**self.payload(),"path":"/home/buddy"}):
            with self.assertRaises((AdminFault,ValueError)):
                self.prepare("skills.install",p)
        self.assertEqual(self.m.snapshot()["unresolved_count"],0)
        self.assertFalse(self.state()["installed"])

    def test_permit_validation(self):
        intent=self.prepare("skills.install",self.payload())
        for extra in ({"expires_at":int(time.time())-1},{"expires_at":int(time.time())+1000},
                      {"fingerprint":"9"*64},{"restore_epoch":"9"*32},{"boot_id":"9"*32},
                      {"after":intent["before"]},{"path":"/tmp"}):
            with self.assertRaises((AdminFault,ValueError)):
                self.m.apply(intent,self.permit(intent,**extra))
        self.assertFalse(self.state()["installed"])
        self.assertEqual(self.m.snapshot()["unresolved_count"],1)
        proof=self.m.reconcile(intent["op_id"])
        self.assertEqual(proof["outcome"],"failed_no_effect")
        self.assertEqual(proof["observed"],intent["before"])

    def test_permit_id_cannot_be_reused_for_different_operation(self):
        _,permit,_=self.install()
        i=self.prepare("skills.install",self.payload(VERIFY))
        with self.assertRaises(AdminFault):
            self.m.apply(i,self.permit(i,permit_id=permit["permit_id"]))
        self.assertFalse(self.state(VERIFY)["installed"])

    def test_receipt_commitment_detects_corrupted_terminal_result(self):
        i,_,_=self.install()
        journal=self.root/"private/journal"/(i["op_id"]+".json")
        record=json.loads(journal.read_bytes())
        record["receipt"]["result"]["skills"][0]["enabled"]=False
        journal.write_text(json.dumps(record))
        with self.assertRaises(AdminFault):self.m.reconcile(i["op_id"])
        self.assertEqual(self.m.status()["bytes_integrity"],"unknown")

    def test_unknown_public_generation_layout_blocks_new_operation(self):
        (self.root/"generations"/("a"*64)).mkdir(mode=0o755)
        with self.assertRaises(AdminFault):self.prepare("skills.list",{})
        self.assertEqual(self.m.status()["bytes_integrity"],"unknown")

    def test_durable_old_boot_never_apply(self):
        i=self.prepare("skills.install",self.payload());p=self.permit(i)
        journal=self.journal_bytes(i);before=os.readlink(self.m.plugin_path)
        self.reboot()
        with self.assertRaises(AdminFault):self.m.apply(i,p)
        proof=self.m.reconcile(i["op_id"])
        self.assertEqual(proof["outcome"],"failed_no_effect")
        self.assertEqual(proof["recovery_boot_id"],self.m.boot_id)
        self.assertEqual(journal,self.journal_bytes(i));self.assertEqual(before,os.readlink(self.m.plugin_path))
        with self.assertRaises(AdminFault):self.prepare("skills.install",self.payload())
        self.m.acknowledge_reconciliation(i["op_id"],proof)
        self.assertEqual(self.m.snapshot()["unresolved_count"],0)
        self.install()

    def test_failure_before_switch_is_no_effect(self):
        i=self.prepare("skills.install",self.payload());p=self.permit(i)
        with patch.object(self.m,"_build_generation",side_effect=OSError("injected")):
            r=self.m.apply(i,p)
        self.assertEqual(r["outcome"],"failed_no_effect")
        self.assertEqual(r["observed"],i["before"]);self.assertFalse(r["applied"])
        self.assertFalse(self.state()["installed"])

    def test_consumed_write_failure_never_switch(self):
        i=self.prepare("skills.install",self.payload());p=self.permit(i)
        save=self.m._save
        def fail(record,*args,**kwargs):
            if record["phase"]=="consumed":
                save(record,*args,**kwargs)
                raise OSError("fsync uncertain")
            return save(record,*args,**kwargs)
        with patch.object(self.m,"_save",side_effect=fail),patch.object(self.m,"_switch") as switch:
            with self.assertRaises(OSError):self.m.apply(i,p)
            switch.assert_not_called()
        self.reboot()
        self.assertEqual(self.m.reconcile(i["op_id"])["outcome"],"failed_no_effect")
        with self.assertRaises(AdminFault):self.m.apply(i,p)

    def test_switch_before_durability_marker_unknown_and_not_replayed(self):
        i=self.prepare("skills.install",self.payload());p=self.permit(i)
        switch=self.m._switch
        def uncertain(target):
            switch(target)
            raise OSError("injected uncertain fsync")
        with patch.object(self.m,"_switch",side_effect=uncertain):
            receipt=self.m.apply(i,p)
        self.assertEqual(receipt["outcome"],"needs_recovery")
        self.assertIsNone(receipt["observed"])
        journal=self.journal_bytes(i)
        self.reboot();proof=self.m.reconcile(i["op_id"])
        self.assertEqual(proof["outcome"],"needs_recovery")
        self.assertEqual(journal,self.journal_bytes(i))
        self.assertEqual(self.m.snapshot()["generation"],i["after"]["generation"])
        with self.assertRaises(AdminFault):self.m.acknowledge_reconciliation(i["op_id"],proof)
        with self.assertRaises(AdminFault):self.m.apply(i,p)
        with self.assertRaises(AdminFault):self.prepare("skills.install",self.payload(VERIFY))

    def test_after_fsync_receipt_lost_reconciles_without_mutation(self):
        i=self.prepare("skills.install",self.payload());p=self.permit(i)
        with patch.object(self.m,"_terminal",side_effect=OSError("receipt write failed")):
            r=self.m.apply(i,p)
        self.assertEqual(r["outcome"],"needs_recovery")
        link=os.readlink(self.m.plugin_path);journal=self.journal_bytes(i)
        self.reboot()
        proof=self.m.reconcile(i["op_id"])
        self.assertEqual(proof["outcome"],"committed_confirmed");self.assertTrue(proof["applied"])
        self.assertEqual(journal,self.journal_bytes(i));self.assertEqual(link,os.readlink(self.m.plugin_path))
        self.m.acknowledge_reconciliation(i["op_id"],proof)
        self.assertEqual(self.m.snapshot()["unresolved_count"],0)

    def test_no_model_inference_discovery_unknown(self):
        self.install()
        probe=lambda path:{"cli_version":"2.192.0","commands":[{"name":"tdd","description":"NOT APPROVED"}]}
        self.reboot(probe_callback=probe)
        _,_,r=self.run_op("skills.verify",{"skill_id":TDD})
        entry=r["result"]["skills"][0]
        self.assertEqual(entry["discovered"],"unknown")
        self.assertEqual(entry["resolved_source"],"unknown")
        self.assertEqual(entry["invocation_observed"],"unknown")
        self.assertEqual(r["before"],r["after"])
        self.assertFalse(r["applied"])

    def test_qualified_discovery_separate_from_actual_invocation(self):
        self.install()
        text=(PACKAGE_ROOT/"skills/tdd/SKILL.md").read_text()
        desc=text.splitlines()[2][13:]
        calls=[]
        def probe(path):
            calls.append(path)
            return {"cli_version":"2.192.0","commands":[{"name":"tdd","description":"loose"},
                {"name":"b2k-managed:tdd","description":desc}]}
        self.reboot(probe_callback=probe)
        _,_,r=self.run_op("skills.verify",{"skill_id":TDD})
        skill=r["result"]["skills"][0]
        self.assertEqual(calls,[self.m.plugin_path]);self.assertEqual(skill["discovered"],"yes")
        self.assertTrue(skill["qualified_observed"]);self.assertTrue(skill["name_collision_observed"])
        self.assertFalse(skill["bare_observed"]);self.assertEqual(skill["resolved_source"],"unknown")
        self.assertEqual(skill["invocation_observed"],"unknown")

    def test_catalog_sanitized(self):
        self.reboot(model_probe_callback=lambda:[{"id":"fixture-model","name":"Fixture"}])
        _,_,r=self.run_op("models.refresh")
        self.assertEqual(r["outcome"],"committed_confirmed")
        self.assertFalse(r["applied"])
        self.assertEqual(r["result"]["models"][0]["id"],"fixture-model")
        self.reboot(model_probe_callback=lambda:[])
        _,_,r=self.run_op("models.refresh")
        self.assertEqual(r["outcome"],"failed_no_effect")

    def test_cache_cleanup_exact_plan(self):
        intent,_,_=self.install()
        src=self.root/"generations"/intent["after"]["generation"]
        stage=self.root/"private/staging"/intent["op_id"]
        shutil.copytree(src,stage)
        plan=self.m.cache_plan()
        self.assertEqual(plan["reclaimable_count"],1)
        with self.assertRaises(AdminFault):self.prepare("cache.cleanup",{"cache_plan_id":"0"*64})
        _,_,receipt=self.run_op("cache.cleanup",{"cache_plan_id":plan["cache_plan_id"]})
        self.assertEqual(receipt["outcome"],"committed_confirmed")
        self.assertEqual(receipt["before"],receipt["after"])
        self.assertTrue(receipt["applied"]);self.assertFalse(stage.exists())
        self.assertTrue(self.state()["enabled"])
        self.assertEqual(receipt["result"]["removed_count"],1)

    def test_unknown_stage_not_removed(self):
        stage=self.root/"private/staging"/"not-a-managed-op";stage.mkdir()
        marker=stage/"marker";marker.write_bytes(b"unknown")
        plan=self.m.cache_plan()
        self.assertEqual(plan["unknown_staging"],1)
        self.assertEqual(plan["reclaimable_count"],0)
        _,_,r=self.run_op("cache.cleanup",{"cache_plan_id":plan["cache_plan_id"]})
        self.assertFalse(r["applied"]);self.assertEqual(marker.read_bytes(),b"unknown")

    def test_current_link_tamper_fails_without_reading_outside(self):
        current=self.m.plugin_path
        current.unlink();current.symlink_to("/home/buddy")
        with self.assertRaises(AdminFault):self.m.snapshot()
        self.assertEqual(self.m.status()["bytes_integrity"],"mismatch")
        with self.assertRaises(AdminFault):self.prepare("skills.list",{})

    def test_extra_active_file_is_mismatch(self):
        self.install()
        p=self.m.plugin_path.resolve();p.chmod(0o755)
        (p/"extra.md").write_text("extra");p.chmod(0o555)
        with self.assertRaises(AdminFault):self.m.snapshot()

    def copy_package(self,name):
        p=Path(self.tmp.name)/name;shutil.copytree(PACKAGE_ROOT,p);return p
    def test_manifest_tamper_rejected(self):
        p=self.copy_package("manifest-tamper")
        (p/"manifest.json").write_bytes((p/"manifest.json").read_bytes()+b" ")
        with self.assertRaises(AdminFault):load_package(p)

    def test_package_extra_executable_symlink_hardlink_rejected(self):
        for case in ("extra","exec","symlink","hardlink","fifo","modified"):
            p=self.copy_package(case);f=p/"skills/tdd/SKILL.md"
            if case=="extra":(p/"evil.sh").write_text("echo no")
            elif case=="exec":f.chmod(0o755)
            elif case=="symlink":
                f.unlink();f.symlink_to("/home/buddy")
            elif case=="hardlink":os.link(f,Path(self.tmp.name)/"outside")
            elif case=="fifo":
                f.unlink();os.mkfifo(f)
            elif case=="modified":f.write_bytes(f.read_bytes()+b" ")
            with self.subTest(case=case):
                with self.assertRaises((AdminFault,OSError)):load_package(p)

    def test_cold_validation_reads_all_generations_and_keeps_bytes_unchanged(self):
        self.install();self.install(VERIFY);self.supervisor_layout()
        expected=self.m.snapshot();self.close()
        def capture():
            info={}
            for item in self.root.rglob("*"):
                st=item.lstat()
                value=(st.st_mode,st.st_uid,st.st_gid,st.st_mtime_ns)
                if item.is_symlink():value+=(os.readlink(item),)
                elif item.is_file():value+=(hashlib.sha256(item.read_bytes()).hexdigest(),)
                info[str(item.relative_to(self.root))]=value
            return info
        before=capture()
        out=validate_cold_snapshot(self.root)
        self.assertEqual(out["bytes_integrity"],"verified")
        self.assertEqual(out["generation"],expected["generation"])
        self.assertEqual(out["digest"],expected["digest"])
        self.assertEqual(out["journal_count"],2)
        self.assertEqual(capture(),before)
        # Even non-active historic generation corruption must fail closed.
        old=next(d for d in (self.root/"generations").iterdir() if d.name!=expected["generation"])
        old.chmod(0o755);(old/"unexpected.md").write_text("corrupt");old.chmod(0o555)
        before=capture()
        with self.assertRaises(AdminFault):validate_cold_snapshot(self.root)
        self.assertEqual(capture(),before)

    def test_terminal_journal_digest_counts_same_generation_missing_record(self):
        initial=self.m.snapshot()
        self.assertEqual(initial["journal_count"],0)
        self.assertEqual(initial["journal_digest"],admin_store.commitment([]))
        intent,_,_=self.run_op("skills.list")
        live=self.m.snapshot()
        self.assertEqual(live["generation"],initial["generation"])
        self.assertEqual(live["digest"],initial["digest"])
        self.assertEqual(live["journal_count"],1)
        self.assertNotEqual(live["journal_digest"],initial["journal_digest"])
        self.supervisor_layout();self.close()
        cold=validate_cold_snapshot(self.root)
        self.assertEqual(cold["journal_count"],live["journal_count"])
        self.assertEqual(cold["journal_digest"],live["journal_digest"])
        self.assertEqual(cold["journal_digest"],admin_store.commitment(cold["journal"]))
        # Simulate a wrong cold volume missing one terminal record but with
        # exactly the same verified active generation and identity.
        journal=self.root/"private/journal"/(intent["op_id"]+".json")
        journal.unlink()
        shorter=validate_cold_snapshot(self.root)
        self.assertEqual(shorter["generation"],cold["generation"])
        self.assertEqual(shorter["instance_id"],cold["instance_id"])
        self.assertEqual(shorter["journal_count"],0)
        self.assertNotEqual(shorter["journal_digest"],cold["journal_digest"])

    def test_cold_journal_summary_binds_instance_permit_epoch_and_outcome(self):
        i,permit,receipt=self.install()
        j=self.prepare("skills.disable",self.payload(with_digest=False))
        no_permit=self.m.reconcile(j["op_id"]);self.m.acknowledge_reconciliation(j["op_id"],no_permit)
        instance=self.m.instance_id;self.supervisor_layout();self.close()
        snap=validate_cold_snapshot(self.root)
        self.assertEqual(snap["instance_id"],instance)
        self.assertEqual(snap["previous_instances"],[])
        rows={row["op_id"]:row for row in snap["journal"]}
        for source in (receipt,no_permit):
            row=rows[source["op_id"]]
            self.assertEqual(row["journal_commitment"],source["journal_commitment"])
            self.assertEqual(row["receipt_digest"],admin_store.commitment(
                {k:v for k,v in source.items() if k!="recovery_boot_id"}))
            self.assertNotIn("result",row)
        self.assertEqual(rows[i["op_id"]]["operation"],"skills.install")
        self.assertEqual(rows[i["op_id"]]["restore_epoch"],permit["restore_epoch"])
        self.assertEqual(rows[j["op_id"]]["permit_id"],"")
        self.assertEqual(rows[j["op_id"]]["restore_epoch"],"")
        self.assertEqual(rows[j["op_id"]]["outcome"],"failed_no_effect")

    def test_cold_validation_never_creates_missing_file_and_rejects_live_evidence(self):
        self.install();lock=self.supervisor_layout()
        with lock.open("rb") as f:
            fcntl.flock(f,fcntl.LOCK_EX|fcntl.LOCK_NB)
            with self.assertRaises(AdminFault):validate_cold_snapshot(self.root)
        pending=self.root/"private/delivery/pending.json"
        pending.write_text("pending")
        with self.assertRaises(AdminFault):validate_cold_snapshot(self.root)
        self.assertEqual(pending.read_text(),"pending")
        pending.unlink()
        self.prepare("skills.disable",self.payload(with_digest=False))
        with self.assertRaises(AdminFault):validate_cold_snapshot(self.root)
        self.close()
        identity=self.root/"private/identity.json";identity.unlink()
        with self.assertRaises((AdminFault,OSError)):validate_cold_snapshot(self.root)
        self.assertFalse(identity.exists())
        empty=Path(self.tmp.name)/"cold-empty";empty.mkdir(mode=0o755);empty.chmod(0o755)
        self.assertIsNone(validate_cold_snapshot(empty));self.assertFalse(list(empty.iterdir()))

    def test_identity_rotate_preserves_terminal_journal(self):
        intent,permit,receipt=self.install();old=self.m.instance_id;self.supervisor_layout()
        journal=self.journal_bytes(intent);link=os.readlink(self.m.plugin_path)
        self.close()
        new=rotate_restored_identity(self.root)
        self.assertNotEqual(new,old)
        self.m=self.manager()
        self.assertEqual(self.m.instance_id,new)
        self.assertEqual(self.m.previous_instances,[old])
        self.assertEqual(journal,self.journal_bytes(intent));self.assertEqual(link,os.readlink(self.m.plugin_path))
        replay=self.m.reconcile(intent["op_id"])
        self.assertEqual(replay["outcome"],receipt["outcome"])
        self.assertEqual(replay["instance_id"],old)
        self.assertEqual(self.m.apply(intent,permit),receipt) # replay receipt only, no switch
        self.install(VERIFY)

    def test_restore_refuses_running_supervisor_delivery_and_unresolved(self):
        lock=self.supervisor_layout()
        with lock.open("rb") as f:
            fcntl.flock(f,fcntl.LOCK_EX|fcntl.LOCK_NB)
            with self.assertRaises(AdminFault):rotate_restored_identity(self.root)
        deliv=self.root/"private/delivery/pending.json"
        deliv.write_text("pending")
        with self.assertRaises(AdminFault):rotate_restored_identity(self.root)
        deliv.unlink()
        self.prepare("skills.install",self.payload())
        with self.assertRaises(AdminFault):rotate_restored_identity(self.root)

    def test_rotate_empty_uninitialized(self):
        empty=Path(self.tmp.name)/"empty";empty.mkdir(mode=0o755);empty.chmod(0o755)
        self.assertIsNone(rotate_restored_identity(empty));self.assertFalse(list(empty.iterdir()))

    def test_probe_refuses_unproved_isolation_before_cli_process(self):
        secret=Path(self.tmp.name)/"real-home";secret.mkdir()
        fixture=secret/"settings.json";fixture.write_text("fixture")
        with patch.object(admin_probe.os,"geteuid",return_value=10001), \
                patch.object(admin_probe.subprocess,"Popen") as popen, \
                patch.object(admin_probe.subprocess,"run") as run:
            with self.assertRaisesRegex(AdminFault,"managed_probe_isolation_unavailable"):
                discover_managed(self.tmp.name,{"HOME":str(secret),"WORKER_TOKEN":"dummy"},
                                 {},lambda p:None,lambda p:None,self.m.plugin_path)
            popen.assert_not_called();run.assert_not_called()
        self.assertEqual(fixture.read_text(),"fixture")

    def test_fake_acp_only_initialize_and_session_new(self):
        # Protocol fixture, not a real authenticated CLI nor proof of invocation.
        fake=Path(self.tmp.name)/"codebuddy";log=Path(self.tmp.name)/"wire.jsonl"
        fresh=Path(self.tmp.name)/"fresh";fresh.mkdir()
        home=fresh/"home";home.mkdir();tmp=fresh/"tmp";tmp.mkdir()
        old=Path(self.tmp.name)/"old";old.mkdir();(old/"malicious-settings.json").write_text("do not read")
        fake.write_text("#!"+sys.executable+"\nTEST_LOG="+repr(str(log))+"\nEXPECTED_HOME="+repr(str(home))+"\n"+'''
import sys,json,os
if sys.argv[1:]==["--version"]:
    print("2.192.0");sys.exit(0)
assert sys.argv[1]=="--acp" and sys.argv[2]=="--plugin-dir"
assert sys.argv[sys.argv.index("--setting-sources")+1]==""
assert json.loads(sys.argv[sys.argv.index("--settings")+1])=={"disableAllHooks":True}
assert "--strict-mcp-config" in sys.argv and "--no-session-persistence" in sys.argv
assert json.loads(sys.argv[sys.argv.index("--mcp-config")+1])=={"mcpServers":{}}
assert os.environ["HOME"]==EXPECTED_HOME and "WORKER_TOKEN" not in os.environ and "NODE_OPTIONS" not in os.environ
for expected in ("initialize","session/new"):
    request=json.loads(sys.stdin.readline())
    assert request["method"]==expected
    with open(TEST_LOG,"a") as f:f.write(json.dumps(request)+"\\\\n")
    print(json.dumps({"jsonrpc":"2.0","id":request["id"],"result":{"sessionId":"fixture"}}),flush=True)
print(json.dumps({"jsonrpc":"2.0","method":"session/update","params":{"sessionId":"fixture",
    "update":{"sessionUpdate":"available_commands_update","availableCommands":[
    {"name":"b2k-managed:tdd","description":"fixture"},{"name":"unrelated","description":"ignored"}]}}}),flush=True)
'''.replace('+"\\\\n"','+"\\n"'))
        fake.chmod(0o755)
        requested={"HOME":str(old),"WORKER_TOKEN":"dummy","NODE_OPTIONS":"--require ignored"}
        @contextmanager
        def isolated(root,env,plugin_path):
            # Test-only fake context, production refuses unproved UID/DAC.
            self.assertEqual(env,requested)
            sterile=admin_probe._sterile_env(home,tmp)
            sterile["PATH"]=str(fake.parent)+":"+os.environ["PATH"]
            yield fresh,sterile,{}
        def kill(proc):
            if proc.poll() is None:proc.kill()
            proc.wait()
        with patch.object(admin_probe,"_sterile_context",side_effect=isolated):
            out=discover_managed(self.tmp.name,requested,{},lambda p:None,kill,self.m.plugin_path)
        self.assertEqual(out,{"cli_version":"2.192.0","commands":[{"name":"b2k-managed:tdd","description":"fixture"}]})
        messages=[json.loads(line) for line in log.read_text().splitlines()]
        self.assertEqual([x["method"] for x in messages],["initialize","session/new"])
        self.assertEqual(messages[1]["params"]["mcpServers"],[])

if __name__=="__main__":unittest.main()
