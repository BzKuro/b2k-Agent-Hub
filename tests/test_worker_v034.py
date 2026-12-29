"""Offline project collection and delivery regressions for v0.3.4."""
import base64
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from starlette.testclient import TestClient

from test_hub import H
from test_patch_v033 import archive, OfflineCLI
from test_projects import MockGitHub
from hub import server, VERSION
from hub.store import Store
from worker import runner
from worker.outbox import Outbox


class ProjectCollection(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(runner, "ROOT", self.root))
        self.enterContext(patch.object(runner, "HOME", self.root))
        self.store = Store(self.root / "hub.db")
        self.projects = MockGitHub(self.store)
        self.enterContext(patch.object(server, "store", self.store))
        self.enterContext(patch.object(server, "projects", self.projects))
        pid = self.projects.save("fixture", "owner/repo", "main", "fixture")
        self.store.submit("Edit", "Edit files", "project", project_id=pid)
        self.task = self.store.claim("worker", worker_version=VERSION)
        with self.store.db(True) as db:
            db.execute("UPDATE tasks SET base_commit='base' WHERE id=?", (self.task["id"],))
        self.task["project"] = {"archive": archive(), "rules": ""}

    def deliver(self, script):
        box = Outbox(self.root / "outbox")
        client = TestClient(server.app, base_url="http://localhost:8080")
        self.addCleanup(client.close)

        def persist(result):
            box.save({**result, **{k: self.task[k] for k in ("id", "lease", "worker")}})

        def api(action, body):
            reply = client.post("/worker/" + action, headers=H, json=body)
            self.assertEqual(reply.status_code, 200, reply.text[:200])
            return reply.json()

        runner.run_task(self.task, lambda: False, OfflineCLI(script), persist=persist)
        self.assertFalse(list(self.root.glob("job-*")))
        self.assertTrue(Outbox(box.root).reconcile(api))
        self.assertEqual(list(box.root.iterdir()), [])
        return self.store.get(self.task["id"])

    def test_rejected_changes_preserve_report_through_outbox_and_hub(self):
        task = self.deliver(r"""
from pathlib import Path
for i in range(33):
    Path(f'file{i}').write_text('new')
Path('../out/report.txt').write_bytes(b'report\x00\xff\r\n')
""")
        self.assertEqual(task["status"], "failed")
        self.assertIn("Git change count exceeds 32", task["error"])
        self.assertFalse(task["pr_url"])
        self.assertEqual(self.projects.calls, [])
        report, = task["artifacts"]
        self.assertEqual(report["name"], "report.txt")
        page = server.get_artifact(report["id"], encoding="base64")
        self.assertEqual(base64.b64decode(page["data"]), b"report\x00\xff\r\n")

    def test_change_boundary_and_unsafe_changes(self):
        result = runner.run_task(self.task, lambda: False, OfflineCLI("""
from pathlib import Path
for i in range(32):
    Path(f'file{i}').touch()
"""))
        self.assertEqual(result["status"], "succeeded", result["error"])
        self.assertEqual(len(result["changes"]), 32)
        for invalid in ("Path('link').symlink_to('README.md')",
                        "Path('bad\\nname').touch()",
                        "with open('large', 'wb') as f: f.truncate(8*1024*1024+1)"):
            with self.subTest(invalid=invalid):
                cli = OfflineCLI("from pathlib import Path\nPath('../out/report').write_bytes(b'ok')\n" + invalid)
                result = runner.run_task(self.task, lambda: False, cli)
                self.assertEqual(result["status"], "failed")
                self.assertFalse(result["pause"])
                self.assertEqual(result["changes"], [])
                self.assertEqual(result["artifacts"], {"report": "b2s="})

    def test_both_working_and_staged_sizes_are_bounded(self):
        repo = self.root / "repo"
        repo.mkdir()
        runner.git(repo, "init", "-q")
        (repo / ".gitattributes").write_text("*.txt text eol=lf\n")
        base = runner.stage_tree(repo)
        for name in ("a.txt", "b.txt"):
            (repo / name).write_bytes(b"x\r\n")
        tree = runner.stage_tree(repo)
        # Six working bytes, four staged. Neither budget may mask the other.
        with patch.object(runner, "MAX_TOTAL", 5), self.assertRaises(runner.ChangeLimitError):
            runner.changes(repo, base, tree)
        for name in ("a.txt", "b.txt"):
            (repo / name).write_bytes(b"")
        with patch.object(runner, "MAX_TOTAL", 3), self.assertRaises(runner.ChangeLimitError):
            runner.changes(repo, base, tree)
        with patch.object(runner, "MAX_FILE", 1), self.assertRaises(runner.ChangeLimitError):
            runner.changes(repo, base, tree)

    def test_storage_fault_takes_priority_and_git_timeout_preserves_files(self):
        def reply(**values):
            return subprocess.CompletedProcess([], 0, stdout=json.dumps(values))

        error = "workspace storage failure"
        for first, second in ((error, reply(collection_error="invalid Git changes")),
                              ("unreadable output", reply(collection_error=error)),
                              (None, subprocess.TimeoutExpired("git", 45))):
            files = reply(artifacts={"report": "b2s="}, collection_error=first, patch_budget=1)
            output = {}
            with patch.object(runner.subprocess, "run", side_effect=[files, second]):
                problem = runner.collect_results(self.root, "base", True, output)
            self.assertEqual(problem, error if first else "collector timed out")
            self.assertEqual(output, {"artifacts": {"report": "b2s="}, "changes": []})

    def source_archive(self, eol, *, raw=False, partial=False):
        # Apply the review patch to the actual source index, never a baseline
        # reconstructed by staging the archive a second time.
        repo = self.root / "source"
        repo.mkdir()
        runner.git(repo, "init", "-q")
        for name in ("edit.txt", "untouched.txt"):
            (repo / name).write_bytes(b"old\r\n" if raw else b"old\n")
        runner.git(repo, "add", "-A")
        attrs = f"*.txt text eol={eol}\n"
        if partial:
            attrs += "hidden export-ignore\n"
            (repo / "hidden").write_text("excluded from snapshots")
            runner.git(repo, "add", "hidden")
        (repo / ".gitattributes").write_text(attrs)
        runner.git(repo, "add", ".gitattributes")
        runner.git(repo, "commit", "-qm", "original")
        archive = runner.git(repo, "archive", "--format=tar.gz", "--prefix=source/", "HEAD")
        self.task["project"].update(archive=base64.b64encode(archive).decode(),
                                    tree=runner.git(repo, "write-tree").decode().strip())
        return repo

    def test_original_crlf_blobs_predate_lf_attributes(self):
        repo = self.source_archive("lf", raw=True)
        self.assertEqual(runner.git(repo, "show", "HEAD:edit.txt"), b"old\r\n")
        for new in (b"old\n", b"new\r\n"):
            with self.subTest(new=new):
                cli = OfflineCLI(f"""from pathlib import Path
import subprocess
Path('edit.txt').write_bytes({new!r})
subprocess.run(["git", "add", "--renormalize", "."], check=True)
""")
                result = runner.run_task(self.task, lambda: False, cli)
                self.assertEqual(result["status"], "succeeded", result["error"])
                self.assertEqual([f["path"] for f in result["changes"]], ["edit.txt"])
                review = self.root / "review.patch"
                review.write_bytes(base64.b64decode(result["artifacts"]["repo-review.patch"]))
                runner.git(repo, "read-tree", "HEAD")
                runner.git(repo, "apply", "--cached", str(review))
                expected = new.replace(b"\r\n", b"\n")
                self.assertEqual(runner.git(repo, "show", ":edit.txt"), expected)
                self.assertEqual(base64.b64decode(result["changes"][0]["base64"]), expected)
                self.assertEqual(runner.git(repo, "show", ":untouched.txt"), b"old\r\n")

    def test_crlf_archive_with_lf_source_blobs(self):
        repo = self.source_archive("crlf")
        cli = OfflineCLI(r"from pathlib import Path; Path('edit.txt').write_bytes(b'new\r\n')")
        result = runner.run_task(self.task, lambda: False, cli)
        self.assertEqual(result["status"], "succeeded", result["error"])
        self.assertEqual([f["path"] for f in result["changes"]], ["edit.txt"])
        review = self.root / "review.patch"
        review.write_bytes(base64.b64decode(result["artifacts"]["repo-review.patch"]))
        runner.git(repo, "apply", "--cached", str(review))
        self.assertEqual(runner.git(repo, "show", ":edit.txt"), b"new\n")

    def test_partial_archive_keeps_changes_but_omits_unverified_patch(self):
        self.source_archive("crlf", partial=True)
        cli = OfflineCLI(r"from pathlib import Path; Path('edit.txt').write_bytes(b'new\r\n')")
        result = runner.run_task(self.task, lambda: False, cli)
        self.assertEqual(result["status"], "succeeded", result["error"])
        self.assertEqual([f["path"] for f in result["changes"]], ["edit.txt"])
        self.assertEqual(base64.b64decode(result["changes"][0]["base64"]), b"new\n")
        self.assertNotIn("repo-review.patch", result["artifacts"])

    def test_patch_applies_to_exact_published_binary_text_and_modes(self):
        task = self.deliver(r"""
from pathlib import Path
Path('.gitattributes').write_bytes(b'*.txt text eol=lf\n')
Path('notes.txt').write_bytes(b'new\r\n')
Path('tool.bin').write_bytes(b'\0\xff\r\n')
Path('tool.bin').chmod(0o755)
Path('README.md').unlink()
""")
        self.assertEqual(task["status"], "succeeded", task["error"])
        artifact, = task["artifacts"]
        self.assertEqual(artifact["name"], "repo-review.patch")
        review = self.root / "review.patch"
        review.write_bytes(self.store.artifact(artifact["id"])["data"])

        repo = self.root / "base"
        repo.mkdir()
        runner.unpack(base64.b64decode(self.task["project"]["archive"]), repo)
        runner.git(repo, "init", "-q")
        runner.git(repo, "add", "-A")
        runner.git(repo, "apply", "--cached", str(review))
        # Compare the entire resulting tree against the Git Data API payload.
        applied = {}
        for line in runner.git(repo, "ls-files", "--stage").decode().splitlines():
            mode, oid, _, name = line.split()
            applied[name] = mode, runner.git(repo, "cat-file", "blob", oid)
        blobs = iter(base64.b64decode(body["content"]) for _, path, body in self.projects.calls
                     if path.endswith("/blobs"))
        tree, = [body["tree"] for _, path, body in self.projects.calls if path.endswith("/trees")]
        self.assertEqual([e["path"] for e in tree if e["sha"] is None], ["README.md"])
        published = {e["path"]: (e["mode"], next(blobs)) for e in tree if e["sha"] is not None}
        self.assertEqual(published, applied)
        self.assertEqual(published["notes.txt"], ("100644", b"new\n"))
        self.assertEqual(published["tool.bin"], ("100755", b"\0\xff\r\n"))
