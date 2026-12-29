"""Exercise the real archive and restore path, replacing Docker commands only."""
import os
from pathlib import Path
import shutil
import stat
import subprocess
import tempfile
import unittest

from hub.store import Store


class BackupTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.out = self.root / "backup.tar.gz"
        self.install = self.root / "install"
        (self.install / "scripts").mkdir(parents=True)
        (self.install / "data/worker").mkdir(parents=True)
        self.script = self.install / "scripts/backup.sh"
        shutil.copyfile(Path(__file__).resolve().parents[1] / "scripts/backup.sh", self.script)
        (self.install / ".env").write_text("HUB_MODE=https\n")
        (self.install / "data/worker/session").write_text("fixture-session")
        self.db = Store(self.install / "data/hub/hub.sqlite3")
        self.db.submit("saved", "test")
        job = self.db.claim("w")
        self.result = self.db.finish(job["id"], job["lease"], "w", "succeeded", artifacts={"r": b"verified"})
        self.db.configure(paused=True)
        self.stub("docker", """echo "$*" >> "$CALLS"
if [ "$2" = ps ]; then printf '%s\\n' "$ACTIVE"; fi
""")

    def stub(self, name, content):
        binary = self.root / name
        binary.write_text("#!/bin/sh\n"+content)
        binary.chmod(0o755)

    def run_backup(self, active="hub\nworker", target=None):
        env = dict(os.environ, PATH=str(self.root)+":"+os.environ["PATH"],
                   ACTIVE=active, CALLS=str(self.root / "calls"))
        return subprocess.run(["bash", str(self.script), str(target or self.out)], cwd=self.root,
                              text=True, capture_output=True, env=env, timeout=15)

    def test_restore_and_preserve_stopped_worker(self):
        r = self.run_backup(active="hub")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(stat.S_IMODE(self.out.stat().st_mode), 0o600)
        self.assertEqual((self.root/"calls").read_text().splitlines()[1:], ["compose stop hub", "compose start hub"])
        dest = self.root / "restore"
        dest.mkdir()
        subprocess.run(["tar", "-xzf", self.out, "-C", dest], check=True)
        restored = Store(dest / "data/hub/hub.sqlite3")
        self.assertEqual(restored.get(self.result["id"])["status"], "succeeded")
        self.assertEqual(restored.artifact(self.result["artifacts"][0]["id"])["data"], b"verified")
        self.assertTrue(restored.settings()["paused"])
        self.assertEqual((dest/".env").read_bytes(), (self.install/".env").read_bytes())
        self.assertEqual((dest/"data/worker/session").read_text(), "fixture-session")
        with restored.db() as db:
            self.assertEqual(db.execute("PRAGMA integrity_check").fetchone()[0], "ok")
        original = self.out.read_bytes()
        self.assertNotEqual(self.run_backup().returncode, 0)
        self.assertEqual(self.out.read_bytes(), original)

    def test_partial_archive_never_looks_complete(self):
        self.stub("tar", 'echo partial > "$3"; exit 8\n')
        self.assertNotEqual(self.run_backup().returncode, 0)
        self.assertFalse(self.out.exists())
        self.assertFalse(list(self.root.glob(".agent-hub-backup.*")))
        self.assertEqual((self.root/"calls").read_text().splitlines()[1:],
                         ["compose stop worker hub", "compose start worker hub"])

    def test_no_service_started_if_both_were_offline(self):
        self.assertEqual(self.run_backup(active="").returncode, 0)
        self.assertEqual(len((self.root/"calls").read_text().splitlines()), 1)

    def test_rejects_recursive_location_before_stopping_services(self):
        self.assertNotEqual(self.run_backup(target=self.install/"data/worker/archive.tar.gz").returncode, 0)
        self.assertFalse((self.root/"calls").exists())
