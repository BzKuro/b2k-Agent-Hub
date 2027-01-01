"""Workspace preflight reservations and expected-vs-real storage failure."""
import base64
import errno
import io
import random
import tarfile
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from fixtures import OfflineCLI
from worker import runner,workspace


def fs(mib,inodes=10000):
    return SimpleNamespace(f_frsize=4096,f_bsize=4096,f_bavail=mib*256,f_files=10000,f_favail=inodes)


class WorkspaceBudgetTests(unittest.TestCase):
    def setUp(self):
        self.root=Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(runner,"ROOT",self.root))
        self.enterContext(patch.object(runner,"HOME",self.root))
        self.task={"id":"a"*32,"lease":"fixture","worker":"fixture","mode":"text",
                   "instruction":"fixture","executor":"workbuddy","timeout":3,"files":[]}

    def test_shared_reservations_respect_cap_and_release(self):
        with patch.object(workspace.os,"statvfs",return_value=fs(30)):
            budget=workspace.WorkspaceBudget(self.root)
            a=budget.reserve([],None,runner.safe)
            with self.assertRaises(workspace.WorkspaceCapacityError):
                budget.reserve([],None,runner.safe)
            budget.release(a)
            b=budget.reserve([],None,runner.safe)
            budget.release(b)
            self.assertEqual(budget.active,{})

    def test_expected_capacity_denial_before_executor_no_global_fence(self):
        persisted=[];fenced=[]
        with patch.object(workspace.os,"statvfs",return_value=fs(10)):
            budget=workspace.WorkspaceBudget(self.root)
            class Never:
                def command(self,*_):raise AssertionError("Unexpected CLI invocation")
            r=runner.run_task(self.task,lambda:False,Never(),persist=persisted.append,
                              workspace_failed=lambda:fenced.append(True),workspace_budget=budget)
        self.assertEqual(r["status"],"failed")
        self.assertIn("Workspace capacity insufficient",r["error"])
        self.assertFalse(r["pause"])
        self.assertEqual(persisted,[r]);self.assertFalse(fenced)
        self.assertFalse(list(self.root.glob("job-*")));self.assertFalse(budget.active)

    def test_actual_storage_failure_still_halts(self):
        fenced=[]
        task={**self.task,"files":[{"name":"fixture","base64":"YQ=="}]}
        with patch.object(workspace.os,"statvfs",return_value=fs(100)):
            budget=workspace.WorkspaceBudget(self.root)
            with patch.object(runner,"put",side_effect=OSError(errno.ENOSPC,"fixture")):
                r=runner.run_task(task,lambda:False,OfflineCLI(""),workspace_failed=lambda:fenced.append(True),
                                  workspace_budget=budget)
        self.assertTrue(r["pause"]);self.assertEqual(fenced,[True])
        self.assertFalse(budget.active)

    def test_archive_forecast_dedups_git_objects_and_rejects_paths(self):
        def archive(names):
            buf=io.BytesIO()
            with tarfile.open(fileobj=buf,mode="w:gz") as t:
                root=tarfile.TarInfo("root");root.type=tarfile.DIRTYPE;t.addfile(root)
                for name,data in names:
                    m=tarfile.TarInfo("root/"+name);m.size=len(data);t.addfile(m,io.BytesIO(data))
            return buf.getvalue()
        a=archive([("a",b"a"*65536),("b",b"a"*65536)])
        estimate,inodes=workspace.archive_budget(a,4096,runner.safe)
        self.assertGreaterEqual(estimate,2*65536)
        self.assertLess(estimate,3*65536)
        with self.assertRaises(ValueError):
            workspace.archive_budget(archive([(".git/config",b"x")]),4096,runner.safe)


    def test_headroom_is_shared_across_active_tasks(self):
        with patch.object(workspace.os,"statvfs",return_value=fs(100)):
            budget=workspace.WorkspaceBudget(self.root)
            a=budget.reserve([],None,runner.safe);b=budget.reserve([],None,runner.safe)
        with patch.object(workspace.os,"statvfs",return_value=fs(25)):
            with self.assertRaises(workspace.WorkspaceCapacityError):budget.verify_prepared(a)
            with self.assertRaises(workspace.WorkspaceCapacityError):budget.verify_prepared(b)
        budget.release(a);budget.release(b)

    def test_maximum_legal_archive_and_two_large_inputs_need_light_192(self):
        mib=1024*1024
        rng=random.Random(99)
        buf=io.BytesIO()
        with tarfile.open(fileobj=buf,mode="w:gz",compresslevel=6) as t:
            root=tarfile.TarInfo("root");root.type=tarfile.DIRTYPE;t.addfile(root)
            for i in range(10):
                raw=rng.randbytes(7*mib)+b"0"*mib if i<2 else bytes([i])*8*mib
                entry=tarfile.TarInfo(f"root/file{i}");entry.size=len(raw)
                t.addfile(entry,io.BytesIO(raw))
        archive=buf.getvalue()
        self.assertLessEqual(len(archive),16*mib)
        encoded=base64.b64encode(b"x"*8*mib).decode()
        files=[{"name":"a","base64":encoded},{"name":"b","base64":encoded}]
        with patch.object(workspace.os,"statvfs",return_value=fs(160)):
            budget=workspace.WorkspaceBudget(self.root)
            with self.assertRaises(workspace.WorkspaceCapacityError):budget.reserve(files,archive,runner.safe)
        with patch.object(workspace.os,"statvfs",return_value=fs(192)):
            budget=workspace.WorkspaceBudget(self.root)
            token=budget.reserve(files,archive,runner.safe)
            budget.release(token)
