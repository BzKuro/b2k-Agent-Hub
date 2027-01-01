"""Deployment, image packaging, backups and release regressions."""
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
import pathlib
import shlex
import asyncio
import base64
import json
import re
import sqlite3
import time
from unittest.mock import patch
from urllib.error import HTTPError
from starlette.testclient import TestClient
from fixture_app import H
from hub import VERSION
from hub import server
from hub.check import inspect_database
from worker.outbox import Outbox
from worker.runner import safe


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
        # v0.4.0 tightens even legacy maintenance: a backup lock must
        # reject the new catalog write, not merely hold its claim.
        with self.assertRaises(ValueError):self.db.catalog_request()
        self.assertIsNone(self.db.catalog_claim("racing","",""))
        gate(self.db.path,"release","b"*32)
        self.assertTrue(self.db.settings()["backup_lock"])
        gate(self.db.path,"release","a"*32)
        self.db.catalog_request()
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


def init_install_checkout(home):
    shutil.copyfile(ROOT/"hub/resources.py",home/"hub/resources.py")
    shutil.copyfile(ROOT/".gitignore",home/".gitignore")
    with (home/".gitignore").open("a") as f:f.write("\ndocker.log\n")
    subprocess.run(["git","init","-q"],cwd=home,check=True)
    subprocess.run(["git","add","."],cwd=home,check=True)
    subprocess.run(["git","-c","user.name=Fixture","-c","user.email=fixture@example.invalid","commit","-qm","install fixture"],cwd=home,check=True)


class CLIPinTests(unittest.TestCase):
    def test_verified_default_pinned(self):
        for path, expected in {
            "worker/Dockerfile": "ARG CODEBUDDY_VERSION=2.192.0",
            "compose.yaml": "CODEBUDDY_VERSION:-2.192.0",
            ".env.example": "CODEBUDDY_VERSION=2.192.0",
            "install.sh": "cli_version=2.192.0",
        }.items():
            self.assertIn(expected,(ROOT/path).read_text(),path)


    def test_legacy_latest_migrates_and_explicit_override_is_persisted(self):
        with tempfile.TemporaryDirectory() as d:
            home=pathlib.Path(d)/"install"; home.mkdir()
            for name in ("compose.yaml","hub/server.py","worker/runner.py"):
                path=home/name; path.parent.mkdir(parents=True,exist_ok=True); path.touch()
            (home/"hub/__init__.py").write_bytes((ROOT/"hub/__init__.py").read_bytes())
            init_install_checkout(home)
            bindir=pathlib.Path(d)/"bin";bindir.mkdir()
            for name in ("docker","chown"):
                path=bindir/name
                path.write_text("#!/bin/sh\nexit 0\n");path.chmod(0o755)
            env=dict(os.environ,PATH=str(bindir)+":"+os.environ["PATH"],INSTALL_DIR=str(home),
                     HUB_BASE_URL="https://fixture.invalid",HUB_PORT="18888")
            env.pop("CODEBUDDY_VERSION",None)
            def run(extra=None):
                result=subprocess.run(["bash",str(ROOT/"install.sh"),"--https"],cwd=home,
                    env=dict(env,**(extra or {})),capture_output=True,text=True,timeout=15)
                self.assertEqual(result.returncode,0,result.stderr)
                return (home/".env").read_text()
            initial=run()
            self.assertIn("CODEBUDDY_VERSION=2.192.0",initial)
            self.assertEqual((home/"data/outbox").stat().st_mode & 0o777,0o700)
            (home/".env").write_text(initial.replace("CODEBUDDY_VERSION=2.192.0","CODEBUDDY_VERSION=latest"))
            before=(home/".env").read_bytes()
            refused=subprocess.run(["bash",str(ROOT/"install.sh"),"--https"],cwd=home,env=env,capture_output=True,text=True,timeout=15)
            self.assertNotEqual(refused.returncode,0)
            self.assertEqual((home/".env").read_bytes(),before)
            # Exercise the actual automatic installer's legacy pin resolver.
            # The stopped-source Docker upgrade itself is a separate integration
            # gate; a stub without a database cannot prove that migration.
            installer=(ROOT/"install.sh").read_text()
            start=installer.index("CLI_OVERRIDE=")
            end=installer.index("\n\n}",start)
            resolver='get_env(){ sed -n "s/^$1=//p" .env | tail -n 1; }\nfail(){ echo "$*" >&2; exit 1; }\nOPERATION=auto\n'+installer[start:end]+'\nprintf "%s" "$cli_version"'
            for member in ("admin_protocol.py","options.py","limits.py"):
                shutil.copyfile(ROOT/"hub"/member,home/"hub"/member)
            resolver_env=dict(env,PYTHONPATH=str(ROOT))
            pinned=subprocess.run(["bash","-c",resolver],cwd=home,env=resolver_env,capture_output=True,text=True,timeout=15)
            self.assertEqual(pinned.returncode,0,pinned.stderr)
            self.assertEqual(pinned.stdout,"2.192.0")
            custom=subprocess.run(["bash","-c",resolver],cwd=home,env=dict(resolver_env,CODEBUDDY_VERSION="2.191.8"),capture_output=True,text=True,timeout=15)
            self.assertNotEqual(custom.returncode,0)
            self.assertEqual((home/".env").read_bytes(),before)
            # New isolated installations may explicitly configure CLI versions;
            # the automatic upgrade requires an exact semantic version.
            for version in ("latest","2.191.8"):
                shutil.rmtree(home/"data");(home/".env").unlink()
                self.assertIn("CODEBUDDY_VERSION="+version,run({"CODEBUDDY_VERSION":version}))



class ImagePermissionsTests(unittest.TestCase):
    def test_hub_requirements_readable_in_restrictive_checkout(self):
        dockerfile=(ROOT/"Dockerfile").read_text()
        self.assertIn("chmod 644 /app/requirements.txt",dockerfile)
        self.assertIn("Path('/app/requirements.txt').read_bytes()",dockerfile)
        self.assertLess(dockerfile.index("chmod 644 /app/requirements.txt"),dockerfile.index("USER 10000:10000"))
        ci=(ROOT/".github/workflows/verify.yml").read_text()
        self.assertIn("sudo chmod 600 requirements.txt",ci)
        self.assertIn("install.sh --upgrade-auto --confirm-ingress-blocked",ci)
        with tempfile.TemporaryDirectory() as d:
            dependency=Path(d)/"requirements.txt"
            dependency.write_bytes(b"fixture")
            dependency.chmod(0o600)
            subprocess.run(["chmod","644",str(dependency)],check=True)
            self.assertEqual(stat.S_IMODE(dependency.stat().st_mode),0o644)
            self.assertEqual(dependency.read_bytes(),b"fixture")
    def test_normalize_restricted_packaged_sources(self):
        for filename,package in (("Dockerfile","hub"),("worker/Dockerfile","worker")):
            dockerfile=(ROOT/filename).read_text()
            command=f"chmod -R a=rX,u+w /app/{package}"
            self.assertIn(command,dockerfile)
            self.assertIn("RUN python" if package=="hub" else "RUN python3",dockerfile)
            with tempfile.TemporaryDirectory() as d:
                # Git clone under umask 077: root-only traversal and readability.
                root=pathlib.Path(d)/package
                root.mkdir(mode=0o700)
                py=root/"__init__.py"
                py.write_text("")
                py.chmod(0o600)
                subprocess.run(shlex.split(command.replace(f"/app/{package}",str(root))),check=True)
                self.assertEqual(stat.S_IMODE(root.stat().st_mode),0o755)
                self.assertEqual(stat.S_IMODE(py.stat().st_mode),0o644)
                # Runtime users can traverse/read, but cannot modify root-owned code.
                self.assertEqual(root.stat().st_mode & 0o055,0o055)
                self.assertEqual(py.stat().st_mode & 0o044,0o044)
                self.assertEqual(py.stat().st_mode & 0o022,0)


class SetupModeTests(unittest.TestCase):
    def test_ip_dashboard_no_public_mcp(self):
        # Intentional v045 removal: a public HTTP or setup-mode process
        # cannot initialize a DB, even with the former development override.
        for mode,base in (("setup","http://203.0.113.10:8765"),("https","http://localhost:8080"),("setup","https://fixture.invalid"),("https","http://fixture.invalid")):
            with self.subTest(mode=mode,base=base),tempfile.TemporaryDirectory() as d:
                db=pathlib.Path(d)/"hub.sqlite3"
                env=dict(os.environ,HUB_MODE=mode,HUB_BASE_URL=base,ALLOW_HTTP_DEV="1",ADMIN_PASSWORD="a"*24,WORKER_TOKEN="b"*40,HUB_DB=str(db))
                r=subprocess.run([sys.executable,"-c","from hub.server import app"],cwd=ROOT,env=env,capture_output=True,text=True,timeout=25)
                self.assertNotEqual(r.returncode,0)
                self.assertIn("HTTPS",r.stderr)
                self.assertFalse(db.exists())
    def test_setup_account_pause_recovery_and_legacy_fence(self):
        script=r"""
import re
from starlette.testclient import TestClient
from hub.server import app,store,BASE
from hub import VERSION
base=BASE;origin={"Origin":base};headers={"Authorization":"Bearer "+"b"*40}
with TestClient(app,base_url=base) as c:
    assert c.post('/login',headers=origin,data={'password':'a'*24},follow_redirects=False).status_code==303
    page=c.get('/').text;csrf=re.search(r'name="csrf" value="([^"]+)"',page)[1]
    def submit(title):
        r=c.post('/action',headers=origin,data={'csrf':csrf,'do':'submit','title':title,'instruction':'fixture','mode':'text'},follow_redirects=False)
        assert r.status_code==303,r.text
    def claim():
        r=c.post('/worker/claim',headers=headers,json={'worker':'w','worker_version':VERSION,'version':'fixture-nonmanaged-cli'})
        assert r.status_code==200,r.text
        return r.json().get('task')
    def resume():
        return c.post('/action',headers=origin,data={'csrf':csrf,'do':'settings','initial_paused':'1','concurrency':'1','daily_limit':'12','timeout':'1800','log_retention_days':'14','context_window':'default','max_turns':'20','effort':'','context_mode':'project'},follow_redirects=False)
    submit('account failure');submit('next')
    t=claim();assert t['title']=='account failure'
    body={'worker':'w','id':t['id'],'lease':t['lease'],'status':'failed','pause':True,'pause_reason':'account_login','error':'fixture account diagnostic'}
    done=c.post('/worker/finish',headers=headers,json=body);assert done.status_code==200,done.text
    replay=c.post('/worker/finish',headers=headers,json=body);assert replay.status_code==200 and replay.json()==done.json()
    assert claim() is None and store.settings()['paused'] and not store.web_snapshot()['status']['health_fence']
    with store.db() as db:assert db.execute("SELECT COUNT(*) FROM mgmt_audit WHERE effect='account.pause' AND target=?",(t['id'],)).fetchone()[0]==1
    # Human fixes the account and explicitly resumes; no automatic unpause.
    assert resume().status_code==303
    t=claim();assert t['title']=='next'
    # Old Worker receipts with pause but no classification preserve the hard fence.
    old=c.post('/worker/finish',headers=headers,json={'worker':'w','id':t['id'],'lease':t['lease'],'status':'failed','pause':True})
    assert old.status_code==200 and store.web_snapshot()['status']['health_fence']
    assert resume().status_code==400 and store.settings()['paused']
    assert c.get('/manage',follow_redirects=False).status_code==200
"""
        for mode,base_url in (("https","https://fixture.invalid:443"),("https","https://fixture.invalid:8443")):
            with self.subTest(mode=mode),tempfile.TemporaryDirectory() as d:
                env=dict(os.environ,HUB_MODE=mode,HUB_BASE_URL=base_url,ALLOW_HTTP_DEV="0",ADMIN_PASSWORD="a"*24,WORKER_TOKEN="b"*40,HUB_DB=d+"/hub.sqlite3",PYTHONDONTWRITEBYTECODE="1")
                r=subprocess.run([sys.executable,"-c",script],cwd=ROOT,env=env,capture_output=True,text=True,timeout=30)
                self.assertEqual(r.returncode,0,r.stdout+"\n"+r.stderr)

    def test_install_and_upgrade_with_stub_docker(self):
        with tempfile.TemporaryDirectory() as d:
            root=pathlib.Path(d);home=root/"install";home.mkdir()
            for path in ("compose.yaml","hub/server.py","worker/runner.py"):
                p=home/path;p.parent.mkdir(parents=True,exist_ok=True);p.touch()
            (home/"hub/__init__.py").write_bytes((ROOT/"hub/__init__.py").read_bytes())
            init_install_checkout(home)
            binary=root/"bin";binary.mkdir()
            for name in ("docker","chown"):
                p=binary/name;p.write_text("#!/bin/sh\nexit 0\n");p.chmod(0o755)
            (binary/"docker").write_text("""#!/bin/sh
echo "$*" >> docker.log
if [ "$4" = worker ]; then echo local-worker; fi
if [ "$4" = hub ]; then exit "${CHECK_EXIT:-0}"; fi
""")
            env=dict(os.environ,PATH=str(binary)+":"+os.environ["PATH"],INSTALL_DIR=str(home),HUB_BASE_URL="https://fixture.invalid",HUB_PORT="18888")
            env.pop("CODEBUDDY_VERSION",None)
            def invoke(flag,url):
                return subprocess.run(["bash",str(ROOT/"install.sh"),flag],cwd=home,env=dict(env,HUB_BASE_URL=url),capture_output=True,text=True,timeout=15)
            def values():return dict(x.split("=",1) for x in (home/".env").read_text().splitlines() if "=" in x)
            r=invoke("--https","https://hub.example.com")
            self.assertEqual(r.returncode,0,r.stderr)
            self.assertEqual(values()["HUB_BIND"],"127.0.0.1")
            from hub import VERSION
            self.assertIn("hub.check "+VERSION+" 2.192.0 local-worker",(home/"docker.log").read_text())
            self.assertIn(values()["ADMIN_PASSWORD"],r.stdout)
            failure=subprocess.run(["bash",str(ROOT/"install.sh")],cwd=home,
                                   env=dict(env,HUB_BASE_URL="",CHECK_EXIT="1"),capture_output=True,text=True,timeout=15)
            self.assertNotEqual(failure.returncode,0)
            self.assertNotIn(values()["ADMIN_PASSWORD"],failure.stdout+failure.stderr)
            # A stub Docker never initializes SQLite. Existing footprint
            # must not be treated as a fresh install or mutate its credentials.
            before=(home/".env").read_bytes()
            (home/"data/worker/session").write_text("login")
            (home/"data/hub/db").write_text("tasks")
            r=invoke("--https","https://hub.example.com")
            self.assertNotEqual(r.returncode,0)
            self.assertIn("missing database",r.stderr)
            self.assertEqual((home/".env").read_bytes(),before)
            self.assertEqual((home/"data/worker/session").read_text(),"login")
            self.assertEqual((home/"data/hub/db").read_text(),"tasks")
            # Fresh public HTTP is intentionally unsupported, before any
            # configuration or data is created.
            shutil.rmtree(home/"data");(home/".env").unlink()
            for flag in ("--setup","--https"):
                r=invoke(flag,"http://203.0.113.10:18888")
                self.assertNotEqual(r.returncode,0,r.stderr)
                self.assertFalse((home/".env").exists())
                self.assertFalse((home/"data").exists())

    def test_legacy_proxy_and_http_migration_fail_before_freeze(self):
        with tempfile.TemporaryDirectory() as d:
            root=pathlib.Path(d);home=root/'install';home.mkdir()
            shutil.copytree(ROOT/'hub',home/'hub',ignore=shutil.ignore_patterns('__pycache__'))
            (home/'worker').mkdir();(home/'worker/runner.py').touch();(home/'compose.yaml').touch()
            init_install_checkout(home)
            (home/'data/hub').mkdir(parents=True)
            db=home/'data/hub/hub.sqlite3';s=Store(db)
            history=s.submit('history','fixture')['id']
            before=b'HUB_MODE=https\nHUB_BASE_URL=https://fixture.invalid\nHUB_PORT=8765\nHUB_BIND=127.0.0.1\nCODEBUDDY_VERSION=2.192.0\nADMIN_PASSWORD=fixture-password\nWORKER_TOKEN=fixture-token\n'
            cfg=home/'.env';cfg.write_bytes(before);cfg.chmod(0o600)
            binpath=root/'bin';binpath.mkdir();docker=binpath/'docker'
            docker.write_text("""#!/bin/sh
echo "$*" >> "$CALLS"
if [ "$1" = ps ] && [ "${OLD_PROXY:-0}" = 1 ]; then echo aaaaaaaaaaaa
elif [ "$1" = inspect ] && [ "$3" = '{{json .Config.Labels}}' ]; then
  SERVICE=caddy; [ "$4" != bbbbbbbbbbbb ] || SERVICE=hub
  printf '{"com.docker.compose.project":"b2k-agent-hub","com.docker.compose.project.working_dir":"%s","com.docker.compose.service":"%s"}' "${LABEL_ROOT:-$TEST_ROOT}" "$SERVICE"
elif [ "$1" = inspect ] && [ "$3" = '{{.State.Status}}' ]; then echo "${OLD_STATE:-running}"
elif [ "$2" = ps ] && [ "$5" = hub ]; then echo bbbbbbbbbbbb
fi
exit 0
""")
            docker.chmod(0o755);calls=root/'calls'
            env=dict(os.environ,PATH=str(binpath)+':'+os.environ['PATH'],CALLS=str(calls),TEST_ROOT=str(home),INSTALL_DIR=str(home))
            for k in ('HUB_BASE_URL','HUB_PORT','ENABLE_CADDY','CODEBUDDY_VERSION','COMPOSE_PROJECT_NAME'):env.pop(k,None)
            def run(*args,**extra):
                calls.write_text('')
                r=subprocess.run(['bash',str(ROOT/'install.sh'),*args],cwd=home,env=dict(env,**extra),capture_output=True,text=True,timeout=15)
                self.assertNotEqual(r.returncode,0,r.stdout+r.stderr)
                self.assertFalse((home/'.agent-hub-backup.auto').exists())
                self.assertNotIn('compose stop',calls.read_text());self.assertNotIn('compose build',calls.read_text())
                self.assertEqual(s.get(history)['status'],'queued')
                return r
            args=('--upgrade-auto','--confirm-ingress-blocked')
            for state in ('running','paused','restarting'):
                r=run(*args,'--confirm-external-https',OLD_PROXY='1',OLD_STATE=state)
                self.assertIn('not stopped',r.stderr)
            r=run(*args,OLD_PROXY='1',OLD_STATE='exited')
            self.assertIn('--confirm-external-https',r.stderr)
            r=run(*args,'--confirm-external-https',OLD_PROXY='1',OLD_STATE='exited',LABEL_ROOT='/unrelated')
            self.assertIn('identity is uncertain',r.stderr)
            # Mock stops after ingress validation at real mounted-volume check;
            # no Caddy start/stop/remove command is ever called.
            r=run(*args,'--confirm-external-https',OLD_PROXY='1',OLD_STATE='exited')
            self.assertIn('volume mounts differ',r.stderr)
            self.assertEqual(cfg.read_bytes(),before)
            cfg.write_bytes(before.replace(b'HUB_MODE=https',b'HUB_MODE=setup').replace(b'https://fixture.invalid',b'http://192.0.2.10:8765').replace(b'HUB_BIND=127.0.0.1',b'HUB_BIND=0.0.0.0'))
            legacy=cfg.read_bytes()
            r=run(*args)
            self.assertIn('HUB_BASE_URL=https://',r.stderr)
            self.assertEqual(cfg.read_bytes(),legacy)
            # Manual maintenance cannot supersede an existing automatic marker.
            marker=home/'.agent-hub-backup.auto';marker.write_text('old marker')
            r=subprocess.run(['bash',str(ROOT/'install.sh'),'--recover','--confirm-ingress-blocked','--confirm-external-credentials'],cwd=home,env=dict(env,HUB_BASE_URL='https://fixture.invalid'),capture_output=True,text=True,timeout=15)
            self.assertNotEqual(r.returncode,0)
            self.assertIn('Existing automatic upgrade marker',r.stderr)
            self.assertEqual(marker.read_text(),'old marker');self.assertEqual(cfg.read_bytes(),legacy)

    def test_fresh_build_failure_resumes_only_exact_private_empty_install(self):
        import hashlib
        with tempfile.TemporaryDirectory() as d:
            root=Path(d);home=root/'install';home.mkdir()
            for name in ('compose.yaml','hub/server.py','worker/runner.py'):
                p=home/name;p.parent.mkdir(parents=True,exist_ok=True);p.touch()
            (home/'hub/__init__.py').write_bytes((ROOT/'hub/__init__.py').read_bytes())
            init_install_checkout(home)
            binpath=root/'bin';binpath.mkdir()
            docker=binpath/'docker';docker.write_text("""#!/bin/sh
echo "$*" >> "$CALLS"
if [ -n "${HUB_MEMORY:-}${WORKER_MEMORY:-}${WORKSPACE_SIZE:-}${WORKER_SLOTS:-}${RESOURCE_PROFILE:-}" ]; then
  echo RESOURCE_OVERRIDE_LEAK >> "$CALLS"
fi
if [ "$1" = ps ] && [ "${UNKNOWN_CONTAINER:-0}" = 1 ]; then echo aaaaaaaaaaaa; fi
if [ "$2" = build ] && [ "${FAIL_BUILD:-0}" = 1 ]; then exit 9; fi
if [ "$2" = exec ] && [ "$4" = worker ]; then echo local-worker; fi
exit 0
""");docker.chmod(0o755)
            chown=binpath/'chown';chown.write_text('#!/bin/sh\nexit 0\n');chown.chmod(0o755)
            calls=root/'calls';env=dict(os.environ,PATH=str(binpath)+':'+os.environ['PATH'],INSTALL_DIR=str(home),CALLS=str(calls))
            for k in ('HUB_BASE_URL','HUB_PORT','ENABLE_CADDY','CODEBUDDY_VERSION','RESOURCE_PROFILE'):env.pop(k,None)
            def run(*args,**extra):
                return subprocess.run(['bash',str(ROOT/'install.sh'),*args],cwd=home,env=dict(env,**extra),capture_output=True,text=True,timeout=15)
            self.assertNotEqual(run('--resource-profile','invalid',HUB_BASE_URL='https://Example.Invalid:8443').returncode,0)
            self.assertFalse((home/'.env').exists())
            first=run('--https','--resource-profile','light',HUB_BASE_URL='https://Example.Invalid:8443',HUB_PORT='18888',FAIL_BUILD='1',
                      HUB_MEMORY='128m',WORKER_MEMORY='896m',WORKSPACE_SIZE='64m',WORKER_SLOTS='4')
            self.assertNotEqual(first.returncode,0)
            marker=home/'.agent-hub-install.new';self.assertEqual(marker.stat().st_mode&0o777,0o600)
            raw=(home/'.env').read_bytes();m=json.loads(marker.read_text())
            self.assertEqual(m['sha256'],hashlib.sha256(raw).hexdigest())
            self.assertEqual(m['config']['url'],'https://example.invalid:8443')
            self.assertEqual(m['resource_request'],'light')
            self.assertIn(b'RESOURCE_PROFILE=light',raw)
            self.assertIn(b'HUB_MEMORY=256m',raw)
            self.assertIn(b'WORKER_MEMORY=640m',raw)
            self.assertIn(b'WORKSPACE_SIZE=192m',raw)
            self.assertIn(b'WORKER_SLOTS=2',raw)
            self.assertNotIn('RESOURCE_OVERRIDE_LEAK',calls.read_text())
            self.assertNotEqual(run('--resource-profile','standard').returncode,0)
            self.assertEqual((home/'.env').read_bytes(),raw)
            self.assertNotIn('ADMIN_PASSWORD',marker.read_text())
            self.assertNotEqual(run(HUB_PORT='18889').returncode,0)
            self.assertNotEqual(run(UNKNOWN_CONTAINER='1').returncode,0)
            history=home/'data/worker/old-session';history.write_text('preserve')
            self.assertNotEqual(run().returncode,0);self.assertEqual(history.read_text(),'preserve');history.unlink()
            (home/'.env').write_bytes(raw+b'changed')
            self.assertNotEqual(run().returncode,0);self.assertEqual((home/'.env').read_bytes(),raw+b'changed')
            (home/'.env').write_bytes(raw)
            resumed=run()
            self.assertEqual(resumed.returncode,0,resumed.stdout+resumed.stderr)
            self.assertFalse(marker.exists())
            old=dict(line.split('=',1) for line in raw.decode().splitlines())
            new=dict(line.split('=',1) for line in (home/'.env').read_text().splitlines())
            for k in ('ADMIN_PASSWORD','WORKER_TOKEN','HUB_PORT','HUB_MODE','HUB_BASE_URL'):self.assertEqual(new[k],old[k])
            self.assertIn('127.0.0.1:18888',resumed.stdout)

    def test_auto_invalid_deployment_values_refused_before_freeze_and_port_persists(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d);home=root/'install';home.mkdir()
            shutil.copytree(ROOT/'hub',home/'hub',ignore=shutil.ignore_patterns('__pycache__'))
            (home/'worker').mkdir();(home/'worker/runner.py').touch();(home/'compose.yaml').touch()
            init_install_checkout(home)
            (home/'data/hub').mkdir(parents=True)
            Store(home/'data/hub/hub.sqlite3')
            before=b'HUB_MODE=https\nHUB_BASE_URL=https://example.invalid\nHUB_PORT=8765\nHUB_BIND=127.0.0.1\nCODEBUDDY_VERSION=2.192.0\nADMIN_PASSWORD=fixture-password\nWORKER_TOKEN=fixture-token\n'
            (home/'.env').write_bytes(before);(home/'.env').chmod(0o600)
            binpath=root/'bin';binpath.mkdir();docker=binpath/'docker'
            docker.write_text('#!/bin/sh\necho "$*" >> "$CALLS"\nexit 0\n');docker.chmod(0o755)
            calls=root/'calls';env=dict(os.environ,PATH=str(binpath)+':'+os.environ['PATH'],CALLS=str(calls),INSTALL_DIR=str(home))
            for k in ('HUB_BASE_URL','HUB_PORT','ENABLE_CADDY','CODEBUDDY_VERSION','RESOURCE_PROFILE'):env.pop(k,None)
            for bad in ({'RESOURCE_PROFILE':'light'},{'HUB_PORT':'0'},{'HUB_BASE_URL':'https://-bad.invalid'},
                        {'HUB_BASE_URL':'https://good.invalid:65536'},{'HUB_BASE_URL':'https://999.1.1.1'},
                        {'ENABLE_CADDY':'invalid'},{'ENABLE_CADDY':'1','HUB_BASE_URL':'https://good.invalid:8443'},{'CODEBUDDY_VERSION':'2.191.8'}):
                calls.write_text('')
                r=subprocess.run(['bash',str(ROOT/'install.sh'),'--upgrade-auto','--confirm-ingress-blocked'],cwd=home,
                                 env=dict(env,**bad),capture_output=True,text=True,timeout=15)
                self.assertNotEqual(r.returncode,0,r.stdout+r.stderr)
                self.assertNotIn(' stop ',calls.read_text());self.assertNotIn(' compose build ',calls.read_text())
                self.assertFalse((home/'.agent-hub-backup.auto').exists())
                self.assertEqual((home/'.env').read_bytes(),before)
            # Execute the actual resolver and env persistence block isolated
            # from Docker. Full cold migration remains a genuine Docker gate.
            code=(ROOT/'install.sh').read_text()
            funcs=code[code.index('ask(){'):code.index('FRESH_MARKER=')]
            resolver=code[code.index('resolve_config(){'):code.index('config_json(){')]
            persistence=code[code.index('if (( ! FRESH )) && [['):code.index('if [[ "$(get_env CODEBUDDY_VERSION)"')]
            shell='set -Eeuo pipefail\nget_env(){ sed -n "s/^$1=//p" .env | tail -n 1; }\nOLD_MODE=https;OLD_URL=https://example.invalid:443;REQUEST="";OPERATION=auto;FRESH=0\n'+funcs+resolver+'\nresolve_config\n'+persistence
            r=subprocess.run(['bash','-c',shell],cwd=home,env=dict(env,HUB_PORT='18889'),capture_output=True,text=True,timeout=15)
            self.assertEqual(r.returncode,0,r.stderr)
            new=dict(line.split('=',1) for line in (home/'.env').read_text().splitlines())
            self.assertEqual(new['HUB_PORT'],'18889');self.assertEqual(new['HUB_BASE_URL'],'https://example.invalid')
            self.assertEqual(new['ADMIN_PASSWORD'],'fixture-password');self.assertEqual(new['WORKER_TOKEN'],'fixture-token')
            (home/'.env').write_text(before.decode().replace('HUB_MODE=https','HUB_MODE=setup').replace('https://example.invalid','http://192.0.2.10:8765').replace('HUB_BIND=127.0.0.1','HUB_BIND=0.0.0.0'))
            prior=(home/'.env').read_bytes()
            oldshell=shell.replace('OLD_MODE=https;OLD_URL=https://example.invalid:443','OLD_MODE=setup;OLD_URL=http://192.0.2.10:8765')
            rejected=subprocess.run(['bash','-c',oldshell],cwd=home,env=env,capture_output=True,text=True,timeout=15)
            self.assertNotEqual(rejected.returncode,0);self.assertEqual((home/'.env').read_bytes(),prior)
            migrated=subprocess.run(['bash','-c',oldshell],cwd=home,env=dict(env,HUB_BASE_URL='https://new.invalid:8443'),capture_output=True,text=True,timeout=15)
            self.assertEqual(migrated.returncode,0,migrated.stderr)
            cfg=dict(line.split('=',1) for line in (home/'.env').read_text().splitlines())
            self.assertEqual((cfg['HUB_MODE'],cfg['HUB_BIND'],cfg['HUB_BASE_URL']),('https','127.0.0.1','https://new.invalid:8443'))
            self.assertNotEqual(cfg['ADMIN_PASSWORD'],'fixture-password');self.assertEqual(cfg['WORKER_TOKEN'],'fixture-token')




class ReleaseTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name)
        self.s = Store(self.path / "hub.db")
        self.box = Outbox(self.path / "outbox")

    def test_worker_runs_with_only_the_packaged_files(self):
        app = self.path / "app"
        for line in (ROOT / "worker/Dockerfile").read_text().splitlines():
            if not line.startswith("COPY "):
                continue
            *sources, target = shlex.split(line)[1:]
            dest = app / target
            dest.mkdir(parents=True, exist_ok=True)
            for name in sources:
                src = ROOT / name
                if src.is_dir():
                    shutil.copytree(src, dest, dirs_exist_ok=True, ignore=shutil.ignore_patterns("__pycache__"))
                else:
                    shutil.copy(src, dest / src.name)
        self.assertIn("RUN python3 -m worker.selftest", (ROOT / "worker/Dockerfile").read_text())
        result = subprocess.run([sys.executable, "-S", "-m", "worker.selftest"], cwd=app,
                                env=dict(os.environ, PYTHONPATH="", PYTHONNOUSERSITE="1"),
                                capture_output=True, text=True, timeout=20)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(VERSION + " offline task OK", result.stdout)

    def test_cli_arguments_for_backup_and_restore(self):
        for name in ("scripts/backup.sh", "docs/operations.md"):
            lines = [line for line in (ROOT / name).read_text().splitlines() if "docker compose run " in line]
            self.assertTrue(lines)
            for line in lines:
                self.assertNotIn("--no-build", line)
                self.assertIn("--rm --no-deps --pull never --entrypoint python hub -m ", line)
                if "hub.control_space" in line:
                    self.assertIn("hub.control_space /data/hub.sqlite3 --rearm-offline --confirm-reviewed",line)
                else:
                    self.assertIn("hub.maintenance",line)

    def test_readme_local_document_links_exist(self):
        required = [ROOT / name for name in ("README.md", "docs/operations.md", "docs/usage.md")]
        for source in required:
            with self.subTest(required=source):
                self.assertTrue(source.is_file())
        for source in [ROOT / "README.md", *sorted((ROOT / "docs").rglob("*.md"))]:
            for target in re.findall(r"\]\(([^)]+)\)",source.read_text()):
                if "://" in target or target.startswith("#"):
                    continue
                with self.subTest(source=source,target=target):
                    self.assertTrue((source.parent / target.split("#",1)[0]).is_file())

    def test_check_requires_current_worker_release_and_cli(self):
        self.s.observe_worker("other-0", "2.192.0", "ready", VERSION)
        def inspect(version="2.192.0"):
            return inspect_database(self.s.path, "local-0", version, timeout=0)
        with self.assertRaisesRegex(RuntimeError, "未上报"):
            inspect()
        self.s.observe_worker("local-0", "2.192.0", "ready", "0.3.0")
        with self.assertRaisesRegex(RuntimeError, "版本不一致"):
            inspect()
        self.s.observe_worker("local-0", "unavailable", "ready", VERSION)
        with self.assertRaisesRegex(RuntimeError, "未报告"):
            inspect()
        self.s.observe_worker("local-0", "v2.192.0 (CodeBuddy)", "ready", VERSION)
        self.assertEqual(inspect(), ("2.192.0", False))
        with self.assertRaisesRegex(RuntimeError, "配置"):
            inspect("2.192.1")
        gate(self.s.path, "acquire", "a" * 32)
        self.assertEqual(inspect("latest"), ("2.192.0", True))
        with patch("hub.check.time.time", return_value=int(time.time()) + 130):
            with self.assertRaisesRegex(RuntimeError, "未上报"):
                inspect()

    def test_check_refuses_uninitialized_db(self):
        path = self.path / "missing.db"
        with self.assertRaises(sqlite3.Error):
            inspect_database(path, "worker-0", "latest", timeout=0)
        self.assertFalse(path.exists())
        with self.s.db(True) as db:
            db.execute("DROP TABLE result_receipts")
        with self.assertRaises(sqlite3.Error):
            inspect_database(self.s.path, "worker-0", "latest", timeout=0)

    def test_expired_catalog_unblocks_backup_even_if_worker_is_offline(self):
        self.s.catalog_request()
        job = self.s.catalog_claim("old", "", "")
        with patch("hub.maintenance.time.time", return_value=job["expires"] + 1):
            gate(self.s.path, "acquire", "d" * 32)
        self.assertEqual(self.s.catalog_status()["refresh"]["status"], "failed")
        self.assertTrue(self.s.status()["maintenance"])
        with self.assertRaisesRegex(ValueError, "Stale"):
            self.s.catalog_finish("old", job["id"], job["lease"], [{"id": "m"}], "")

    def test_reaper_expires_catalog_only_after_deadline(self):
        self.s.submit("waiting", "test")
        self.s.catalog_request()
        job = self.s.catalog_claim("old", "", "")
        with patch("hub.store.now", return_value=job["expires"]):
            self.s.reap()
            self.assertIsNone(self.s.claim("another"))
        with patch("hub.store.now", return_value=job["expires"] + 1):
            self.s.reap()
            self.assertEqual(self.s.catalog_status()["refresh"]["status"], "failed")
            self.assertIsNotNone(self.s.claim("another"))

    def make_job(self, **fields):
        self.s.submit("one", "offline")
        self.s.submit("two", "offline")
        job = self.s.claim("w")
        payload = {key:job[key] for key in ("id", "lease", "worker")}
        path = self.box.save(dict(payload, status="succeeded", **fields))
        return job, path

    def api(self):
        self.enterContext(patch.object(server, "store", self.s))
        client = TestClient(server.app, base_url="https://localhost:8080")
        self.addCleanup(client.close)
        def request(action, body):
            r = client.post("/worker/" + action, headers={**H, "Content-Type":"application/json"},
                            content=json.dumps(body).encode())
            if r.status_code != 200:
                raise HTTPError(action, r.status_code, "private data", {}, None)
            return r.json()
        return request

    def test_unencodable_filename_rejected_before_persistence(self):
        with self.assertRaises(UnicodeEncodeError):
            safe(os.fsdecode(b"bad-\xff.txt"))

    def test_permanent_refusal_retains_original_and_next_job_can_run(self):
        # Existing 0.3.0 record which the Hub will never accept.
        job, path = self.make_job(artifacts={os.fsdecode(b"bad-\xff.txt"):"eA=="})
        original = path.read_bytes()
        api = self.api()
        self.assertTrue(self.box.reconcile(api))
        self.assertEqual(path.with_suffix(".unresolved").read_bytes(), original)
        self.assertIn("HTTP 400", self.box.info())
        self.assertNotIn("private data", self.box.info())
        self.assertIn("待核对 1", self.box.info())
        self.assertIn(f"{len(original):,} B", self.box.info())
        self.assertTrue(self.box.reconcile(lambda *_: self.fail("retried quarantined file")))
        with patch("hub.store.now", return_value=int(time.time()) + 100):
            self.s.reap()
            self.assertEqual(self.s.get(job["id"])["status"], "interrupted")
            self.assertEqual(self.s.claim("w")["title"], "two")

    def test_transient_finish_errors_stop_renewing_after_restart(self):
        job, path = self.make_job()
        original = path.read_bytes()
        api = self.api()
        calls = []
        def transient(action, body):
            calls.append(action)
            if action == "finish":
                raise HTTPError(action, 503, "private data", {}, None)
            return api(action, body)
        with self.assertRaises(HTTPError):
            self.box.reconcile(transient)
        self.assertEqual(original, path.read_bytes())
        self.assertIn("HTTP 503", self.box.info())
        self.assertNotIn("private data", self.box.info())
        os.utime(path, (time.time()-70,)*2)
        reopened = Outbox(self.box.root)
        for _ in range(2):
            with self.assertRaises(HTTPError):
                reopened.reconcile(transient)
        self.assertEqual(calls.count("heartbeat"), 1)
        self.assertIn("最近重试", reopened.info())
        with patch("hub.store.now", return_value=int(time.time()) + 100):
            self.s.reap()
            self.assertTrue(reopened.reconcile(transient))
            self.assertEqual(self.s.get(job["id"])["status"], "interrupted")
            self.assertEqual(self.s.claim("other")["title"], "two")
        self.assertEqual(path.with_suffix(".unresolved").read_bytes(), original)

    def test_isolate_bad_json_without_stopping_valid_delivery(self):
        job, path = self.make_job()
        corrupt = path.with_name("0" * 32 + ".pending")
        corrupt.write_bytes(b'{"id":')
        self.assertTrue(self.box.reconcile(self.api()))
        self.assertEqual(corrupt.with_suffix(".unresolved").read_bytes(), b'{"id":')
        self.assertEqual(self.s.get(job["id"])["status"], "succeeded")

    def test_bad_receipt_and_oversize_upload_are_isolated_only_on_permanent_refusal(self):
        for index, (action, code) in enumerate((("receipt", 400), ("finish", 413), ("finish", 422))):
            with self.subTest(action=action, code=code):
                path = self.box.save(dict(id=str(index)*32, lease="L", worker="W", status="failed"))
                def refused(endpoint, payload):
                    if endpoint == action:
                        raise HTTPError(endpoint, code, "private error", {}, None)
                    return {"state":"pending"}
                self.assertTrue(self.box.reconcile(refused))
                self.assertTrue(path.with_suffix(".unresolved").exists())
                self.assertNotIn("private error", self.box.info())

    def test_conflict_during_finish_rechecks_receipt(self):
        job, path = self.make_job()
        api = self.api()
        def race(action, body):
            result = api(action, body)
            if action == "finish":
                raise HTTPError(action, 409, "conflict", {}, None)
            return result
        with self.assertRaises(HTTPError):
            self.box.reconcile(race)
        self.assertTrue(path.exists())
        self.assertTrue(self.box.reconcile(api))
        self.assertFalse(path.exists())
        self.assertEqual(self.s.get(job["id"])["status"], "succeeded")

    def test_claim_chunking_and_http_integrity(self):
        data = bytes(range(256)) * 4096
        self.s.submit("项目 🧰", "中文", files={"数据.bin":data})
        # The shared FastMCP lifespan is exercised once by the OAuth suite.
        # This private HTTP route only needs the ASGI request, not a second lifespan.
        self.enterContext(patch.object(server, "store", self.s))
        client = TestClient(server.app, base_url="https://localhost:8080")
        self.addCleanup(client.close)
        response = client.post("/worker/claim", headers=H, json={"worker":"test","worker_version":VERSION})
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("content-length", response.headers)
        obj = response.json()["task"]
        self.assertEqual(obj["title"], "项目 🧰")
        self.assertEqual(base64.b64decode(obj["files"][0]["base64"]), data)
        obj["project"] = {"archive":base64.b64encode(data).decode(), "rules":"中文 🧰"}
        async def chunks():
            return [part async for part in server.claim_json(obj)]
        parts = asyncio.run(chunks())
        self.assertGreater(len(parts), 20)
        self.assertLessEqual(max(map(len, parts)), 128 * 1024)
        self.assertEqual(json.loads(b"".join(parts)), {"task":obj})


if __name__ == "__main__":
    unittest.main()

class ResourceProfiles(unittest.TestCase):
    def test_fresh_profiles_and_actual_memory_detection(self):
        from hub.resources import fresh_profile,memory_mib,deployment_settings
        light=fresh_profile(1024);standard=fresh_profile(2048)
        self.assertEqual((light["RESOURCE_PROFILE"],light["HUB_MEMORY"],light["WORKER_MEMORY"],light["WORKSPACE_SIZE"]),("light","256m","640m","192m"))
        self.assertEqual((standard["RESOURCE_PROFILE"],standard["WORKER_MEMORY"],standard["WORKSPACE_SIZE"]),("standard","896m","256m"))
        self.assertEqual((light["WORKER_SLOTS"],standard["WORKER_SLOTS"]),("2","2"))
        self.assertEqual(fresh_profile(2048,selection="light")["RESOURCE_PROFILE"],"light")
        with self.assertRaises(ValueError):fresh_profile(1024,selection="standard")
        with self.assertRaises(ValueError):fresh_profile(2048,selection="garbled")
        with tempfile.TemporaryDirectory() as d:
            info=pathlib.Path(d)/"meminfo";limit=pathlib.Path(d)/"memory.max"
            info.write_text("MemTotal: 2097152 kB\\n");limit.write_text("1073741824")
            self.assertEqual(memory_mib(info,limit),1024)
            limit.write_text("max")
            self.assertEqual(memory_mib(info,limit),2048)
        self.assertEqual(deployment_settings({"RESOURCE_PROFILE":"custom","WORKER_SLOTS":"4"})["slots"],4)
        self.assertEqual(deployment_settings({"WORKER_SLOTS":"garbled"})["slots"],1)
