import pathlib
import os
import subprocess
import tempfile
import unittest

ROOT=pathlib.Path(__file__).resolve().parents[1]

class CLIPinTests(unittest.TestCase):
    def test_verified_default_pinned(self):
        for path, expected in {
            "worker/Dockerfile": "ARG CODEBUDDY_VERSION=2.192.0",
            "compose.yaml": "CODEBUDDY_VERSION:-2.192.0",
            ".env.example": "CODEBUDDY_VERSION=2.192.0",
            "install.sh": "CODEBUDDY_VERSION=2.192.0",
        }.items():
            self.assertIn(expected,(ROOT/path).read_text(),path)


    def test_legacy_latest_migrates_and_explicit_override_is_persisted(self):
        with tempfile.TemporaryDirectory() as d:
            home=pathlib.Path(d)/"install"; home.mkdir(); (home/".git").mkdir()
            for name in ("compose.yaml","hub/server.py","worker/runner.py"):
                path=home/name; path.parent.mkdir(parents=True,exist_ok=True); path.touch()
            (home/"hub/__init__.py").write_bytes((ROOT/"hub/__init__.py").read_bytes())
            bindir=pathlib.Path(d)/"bin";bindir.mkdir()
            for name in ("docker","chown"):
                path=bindir/name
                path.write_text("#!/bin/sh\nexit 0\n");path.chmod(0o755)
            env=dict(os.environ,PATH=str(bindir)+":"+os.environ["PATH"],INSTALL_DIR=str(home),
                     HUB_BASE_URL="http://127.0.0.1:18888",ENABLE_CADDY="0")
            env.pop("CODEBUDDY_VERSION",None)
            def run(extra=None):
                result=subprocess.run(["bash",str(ROOT/"install.sh"),"--setup"],cwd=home,
                    env=dict(env,**(extra or {})),capture_output=True,text=True,timeout=15)
                self.assertEqual(result.returncode,0,result.stderr)
                return (home/".env").read_text()
            initial=run()
            self.assertIn("CODEBUDDY_VERSION=2.192.0",initial)
            self.assertEqual((home/"data/outbox").stat().st_mode & 0o777,0o700)
            (home/".env").write_text(initial.replace("CODEBUDDY_VERSION=2.192.0","CODEBUDDY_VERSION=latest"))
            self.assertIn("CODEBUDDY_VERSION=2.192.0",run())
            self.assertIn("CODEBUDDY_VERSION=latest",run({"CODEBUDDY_VERSION":"latest"}))
            self.assertIn("CODEBUDDY_VERSION=2.191.8",run({"CODEBUDDY_VERSION":"2.191.8"}))
            self.assertIn("CODEBUDDY_VERSION=2.191.8",run())
