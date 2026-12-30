"""Exercise the real archive and restore path, replacing Docker commands only."""
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
import tempfile
import unittest

from hub.store import Store
from hub.maintenance import gate

ROOT=Path(__file__).resolve().parents[1]


class BackupTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.out = self.root / "backup.tar.gz"
        self.install = self.root / "install"
        (self.install / "scripts").mkdir(parents=True)
        (self.install / "data/worker").mkdir(parents=True)
        (self.install / "data/outbox").mkdir()
        (self.install / "data/outbox/result").write_text("fixture-pending-result")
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
if [ "$2" = run ]; then
    while [ "$1" != hub.maintenance ]; do shift; done
    shift
    "$PYTHON" -m hub.maintenance "$@"
fi
""")

    def stub(self, name, content):
        binary = self.root / name
        binary.write_text("#!/bin/sh\n"+content)
        binary.chmod(0o755)

    def run_backup(self, active="hub\nworker", target=None):
        env = dict(os.environ, PATH=str(self.root)+":"+os.environ["PATH"],
                   ACTIVE=active, CALLS=str(self.root / "calls"), PYTHON=sys.executable,
                   PYTHONPATH=str(ROOT), HUB_DB=str(self.db.path))
        # This class exercises the historical archive/gate format. Present
        # the actual pre-mgmt schema to the legacy branch; new sealed backup
        # and credential-invalidating restore are covered in test_backup_v040.
        import sqlite3
        with sqlite3.connect(self.db.path) as db:
            db.execute("PRAGMA foreign_keys=OFF")
            for (name,) in db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'mgmt_%'").fetchall():
                db.execute('DROP TABLE "'+name+'"')
        try:
            return subprocess.run(["bash", str(self.script), str(target or self.out)], cwd=self.root,
                                  text=True, capture_output=True, env=env, timeout=15)
        finally:
            self.db=Store(self.db.path)

    def stops_and_starts(self):
        return [s for s in (self.root/"calls").read_text().splitlines() if s.startswith(("compose stop ","compose start "))]

    def test_restore_and_preserve_stopped_worker(self):
        r = self.run_backup(active="hub")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(stat.S_IMODE(self.out.stat().st_mode), 0o600)
        self.assertEqual(self.stops_and_starts(), ["compose stop hub", "compose start hub"])
        dest = self.root / "restore"
        dest.mkdir()
        subprocess.run(["tar", "-xzf", self.out, "-C", dest], check=True)
        # Inspect historical locked backup before additive migration; v0.4.0
        # restore must be a separate recovery workflow rather than this legacy unlock.
        import sqlite3,json
        with sqlite3.connect(dest / "data/hub/hub.sqlite3") as legacy:
            self.assertTrue(json.loads(legacy.execute("SELECT value FROM settings WHERE key='backup_lock'").fetchone()[0]))
        gate(dest / "data/hub/hub.sqlite3","unlock-restored")
        restored = Store(dest / "data/hub/hub.sqlite3")
        self.assertEqual(restored.get(self.result["id"])["status"], "succeeded")
        self.assertEqual(restored.artifact(self.result["artifacts"][0]["id"])["data"], b"verified")
        self.assertTrue(restored.settings()["paused"])
        self.assertFalse(restored.settings().get("backup_lock"))
        self.assertFalse(self.db.settings().get("backup_lock"))
        self.assertEqual((dest/"data/outbox/result").read_text(),"fixture-pending-result")
        self.assertFalse(restored.settings().get("backup_lock"))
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
        self.assertEqual(self.stops_and_starts(),
                         ["compose stop worker hub", "compose start worker hub"])

    def test_no_service_started_if_both_were_offline(self):
        self.assertEqual(self.run_backup(active="").returncode, 0)
        self.assertEqual(self.stops_and_starts(), [])

    def test_rejects_recursive_location_before_stopping_services(self):
        self.assertNotEqual(self.run_backup(target=self.install/"data/worker/archive.tar.gz").returncode, 0)
        self.assertFalse((self.root/"calls").exists())


    def test_active_task_never_stops_services(self):
        self.db.configure(paused=False)
        self.db.submit("paid","non-sensitive mock")
        self.db.claim("worker")
        self.assertNotEqual(self.run_backup().returncode,0)
        self.assertFalse(self.out.exists())
        self.assertEqual(self.stops_and_starts(),[])
        self.assertFalse(self.db.settings().get("backup_lock"))

    def test_catalog_refresh_never_stops_services(self):
        self.db.catalog_request()
        self.assertIsNotNone(self.db.catalog_claim("w","",""))
        self.assertNotEqual(self.run_backup().returncode,0)
        self.assertEqual(self.stops_and_starts(),[])
        self.assertFalse(self.out.exists())

    def test_gate_blocks_claim_and_catalog_even_if_unpaused(self):
        self.db.configure(paused=False)
        self.db.submit("queued","fixture")
        gate(self.db.path,"acquire","a"*32)
        with self.assertRaises(ValueError):self.db.configure(paused=False)
        self.assertIsNone(self.db.claim("racing"))
        self.db.catalog_request()
        self.assertIsNone(self.db.catalog_claim("racing","",""))
        gate(self.db.path,"release","b"*32)
        self.assertTrue(self.db.settings()["backup_lock"])
        gate(self.db.path,"release","a"*32)
        self.assertIsNotNone(self.db.catalog_claim("w","",""))
        self.assertFalse(self.db.settings()["paused"])

    def test_unpaused_state_preserved_in_backup(self):
        self.db.configure(paused=False)
        self.assertEqual(self.run_backup().returncode,0)
        self.assertFalse(self.db.settings()["paused"])
        self.assertFalse(self.db.settings().get("backup_lock"))

    def test_publishing_never_stops_services(self):
        self.db.configure(paused=False)
        job=self.db.submit("publish","fixture")
        self.db.claim("w")
        with self.db.db(True) as db:
            db.execute("UPDATE tasks SET status='publishing' WHERE id=?",(job["id"],))
        self.assertNotEqual(self.run_backup().returncode,0)
        self.assertEqual(self.stops_and_starts(),[])
        self.assertFalse(self.out.exists())

    def test_gate_and_claim_race_serialized(self):
        self.db.configure(paused=False)
        self.db.submit("queued","fixture")
        barrier=Barrier(2)
        def acquire():
            barrier.wait()
            try:
                gate(self.db.path,"acquire","a"*32)
                return True
            except ValueError:
                return False
        def claim():
            barrier.wait()
            return self.db.claim("w")
        with ThreadPoolExecutor(max_workers=2) as pool:
            lock=pool.submit(acquire)
            task=pool.submit(claim)
            # Either maintenance or claim wins, never both.
            self.assertNotEqual(lock.result(),task.result() is not None)
