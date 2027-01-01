"""Shared deterministic test data. No live services or credentials."""
import base64
import io
import json
import sqlite3
import sys
import tarfile
import time
from contextlib import nullcontext
from pathlib import Path
from hub import VERSION
from hub.projects import Projects

EPOCH='a'*32

class FakeBuddy:
    def command(self,t,prompt):
        # Explicit deterministic substitute; NOT an actual WorkBuddy request.
        out=prompt.split("Write deliverable files ONLY to ")[1].split(".\n")[0]
        return [sys.executable,"-c","from pathlib import Path;import json,sys;Path(sys.argv[1],'result.txt').write_text('verified artifact');print(json.dumps({'type':'result','result':'done','session_id':'fake'}))",out]

class FakeProjectBuddy:
    def command(self,t,prompt):
        return [sys.executable,"-c","from pathlib import Path;import json;Path('README.md').write_text('new version');print(json.dumps({'result':'changed README'}))"]

class MockGitHub(Projects):
    def __init__(self,s):
        super().__init__(s);self.calls=[]
    def client(self,p):return nullcontext(None)
    def api(self,c,method,path,**kwargs):
        value=kwargs.get("json",{})
        if "content" in kwargs:
            raw=b"".join(kwargs["content"])
            if len(raw)!=int(kwargs["headers"]["Content-Length"]):raise AssertionError("Incorrect streamed Git JSON size")
            value=json.loads(raw)
        self.calls.append((method,path,value))
        if "/git/commits/" in path:return {"tree":{"sha":"base-tree"}}
        if path.endswith("/blobs"):return {"sha":"blob"}
        if path.endswith("/trees"):return {"sha":"new-tree"}
        if path.endswith("/commits"):return {"sha":"new-commit"}
        if path.endswith("/refs"):return {"ref":"refs/heads/task"}
        if path.endswith("/pulls"):return {"html_url":"https://github.com/owner/repo/pull/1"}
        raise AssertionError(path)

class OfflineCLI:
    def __init__(self, script):
        self.script = script

    def command(self, task, prompt):
        return [sys.executable, "-c", self.script + """
import json
print(json.dumps({'type':'result','result':'ok','usage':{'output_tokens':1}}))
"""]

def archive():
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w:gz") as tar:
        info = tarfile.TarInfo("fixture/README.md")
        info.size = 4
        tar.addfile(info, io.BytesIO(b"old\n"))
    return base64.b64encode(out.getvalue()).decode()

def evidence(path, epoch=EPOCH, *, age=0):
    from worker.admin_store import validate_cold_snapshot
    managed=Path(path).parent.parent/'managed';snapshot=validate_cold_snapshot(managed)
    stamp=int(time.time())-age
    identity=snapshot['instance_id']
    proof=dict(epoch=epoch,instance_id=identity,boot_id='c'*32,observed_at=stamp,
               quiescent=True,ordinary_outbox_empty=True,management_unresolved=False)
    inventory={k:snapshot[k] for k in ('generation','digest','skills','control_reserve','journal_digest','journal_count')}
    with sqlite3.connect(path) as c:
        c.execute("UPDATE mgmt_admission SET worker_quiescent=?",(json.dumps(proof),))
        c.execute("DELETE FROM mgmt_worker")
        c.execute("INSERT INTO mgmt_worker VALUES(1,?,?,?,?,?,?,?,?,?,?,?,?)",
            (identity,'c'*32,stamp,VERSION,'2.192.0','sha256:'+64*'1',1,1,json.dumps(inventory),epoch,1,0))
