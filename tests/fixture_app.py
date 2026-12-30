"""Shared synthetic HTTP/MCP app fixture; initialize exactly once per test process."""
import os
import pathlib
import tempfile

TEMP=tempfile.TemporaryDirectory()
os.environ.update(HUB_MODE="https",HUB_BASE_URL="http://localhost:8080",ALLOW_HTTP_DEV="1",ADMIN_PASSWORD="a"*24,WORKER_TOKEN="b"*40,
                  HUB_DB=TEMP.name+"/test.sqlite3",OAUTH_REDIRECT_ALLOWLIST="http://localhost:9999/callback")
from hub.server import app,store,projects
from hub import VERSION
from hub.projects import protected_path
from hub.store import Store
from worker import runner
runner.ROOT=pathlib.Path(TEMP.name)/"work";runner.ROOT.mkdir()
runner.HOME=pathlib.Path(TEMP.name)/"home";runner.HOME.mkdir()
H={"Authorization":"Bearer "+"b"*40}
