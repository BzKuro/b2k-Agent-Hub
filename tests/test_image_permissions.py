"""Regression for restrictive git-clone umask copied into container images."""
import pathlib
import shlex
import stat
import subprocess
import tempfile
import unittest

ROOT=pathlib.Path(__file__).resolve().parents[1]
class ImagePermissionsTests(unittest.TestCase):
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

if __name__=="__main__":unittest.main()
