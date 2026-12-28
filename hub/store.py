"""Persistent, lease-based jobs, artifacts, and an append-only event outbox."""
import base64
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import secrets
import sqlite3
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

TERMINAL = {"succeeded", "failed", "cancelled", "interrupted"}
MAX_FILE = 8 * 1024 * 1024
MAX_TOTAL = 16 * 1024 * 1024
MAX_FILES = 32
ID_RE = re.compile(r"^[0-9a-f]{32}$")
SETTINGS = {"concurrency": 1, "daily_limit": 12, "timeout": 1800, "paused": False,
            "log_retention_days": 14, "model": ""}
def now(): return int(time.time())
def uid(): return uuid.uuid4().hex
def safe_name(value):
    if not isinstance(value, str) or not value or len(value) > 240 or "\\" in value or "\x00" in value:
        raise ValueError("Invalid file name")
    p = PurePosixPath(value)
    if p.is_absolute() or any(x in ("", ".", "..") for x in value.split("/")) or any(ord(x)<32 for x in value):
        raise ValueError("Unsafe file name")
    return str(p)
def bounded(s, limit, label):
    if not isinstance(s, str) or not s.strip() or len(s.encode()) > limit:
        raise ValueError(f"{label} must be nonempty and ≤ {limit} bytes")
    return s.strip()
def digest(data): return hashlib.sha256(data).hexdigest()
def day_start(tz="Asia/Shanghai"):
    d = datetime.now(ZoneInfo(tz)).replace(hour=0, minute=0, second=0, microsecond=0)
    return int(d.timestamp())

class Store:
    def __init__(self, path):
        self.path = Path(path); self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.db() as c:
            c.executescript("""
            PRAGMA journal_mode=WAL;
            CREATE TABLE IF NOT EXISTS tasks(
              id TEXT PRIMARY KEY,title TEXT NOT NULL,instruction TEXT NOT NULL,
              mode TEXT NOT NULL,executor TEXT NOT NULL,origin TEXT NOT NULL,
              parent_id TEXT,project_id TEXT,status TEXT NOT NULL,created INTEGER NOT NULL,
              started INTEGER,finished INTEGER,timeout INTEGER NOT NULL,
              lease TEXT,lease_until INTEGER,worker TEXT,cancel INTEGER DEFAULT 0,
              summary TEXT DEFAULT '',error TEXT DEFAULT '',review TEXT DEFAULT 'pending',
              review_note TEXT DEFAULT '',session_id TEXT DEFAULT '',log TEXT DEFAULT '',
              pr_url TEXT DEFAULT '',base_commit TEXT DEFAULT '',attempt INTEGER DEFAULT 1);
            CREATE INDEX IF NOT EXISTS task_status ON tasks(status,created);
            CREATE TABLE IF NOT EXISTS files(
              id TEXT PRIMARY KEY,task_id TEXT NOT NULL,kind TEXT NOT NULL,
              name TEXT NOT NULL,data BLOB NOT NULL,size INTEGER NOT NULL,sha256 TEXT NOT NULL,
              UNIQUE(task_id,kind,name),FOREIGN KEY(task_id) REFERENCES tasks(id));
            CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY,value TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS events(seq INTEGER PRIMARY KEY AUTOINCREMENT,
              event TEXT NOT NULL,task_id TEXT NOT NULL,created INTEGER NOT NULL,payload TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS workers(id TEXT PRIMARY KEY,seen INTEGER NOT NULL,
              version TEXT NOT NULL,info TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS projects(
              id TEXT PRIMARY KEY,name TEXT NOT NULL,repo TEXT NOT NULL,branch TEXT NOT NULL,
              token TEXT NOT NULL,rules TEXT NOT NULL,knowledge_bank TEXT DEFAULT '');
            CREATE TABLE IF NOT EXISTS auth(kind TEXT NOT NULL,key TEXT NOT NULL,value TEXT NOT NULL,
              expires INTEGER NOT NULL,PRIMARY KEY(kind,key));
            """)
            for k,v in SETTINGS.items():
                c.execute("INSERT OR IGNORE INTO settings VALUES (?,?)",(k,json.dumps(v)))
    @contextmanager
    def db(self, write=False):
        c=sqlite3.connect(self.path,timeout=15); c.row_factory=sqlite3.Row
        c.execute("PRAGMA foreign_keys=ON"); c.execute("PRAGMA busy_timeout=15000")
        try:
            if write: c.execute("BEGIN IMMEDIATE")
            yield c
            c.commit()
        except BaseException:
            c.rollback(); raise
        finally: c.close()
    def _event(self,c,event,task_id,payload):
        c.execute("INSERT INTO events(event,task_id,created,payload) VALUES(?,?,?,?)",
                  (event,task_id,now(),json.dumps(payload,ensure_ascii=False)))
    def settings(self,c=None):
        if c is None:
            with self.db() as c: return self.settings(c)
        return {r["key"]:json.loads(r["value"]) for r in c.execute("SELECT * FROM settings")}
    def configure(self, **values):
        for k,v in values.items():
            if k not in SETTINGS: raise ValueError("Unknown setting")
            if k == "paused":
                if type(v) is not bool: raise ValueError("paused must be boolean")
            elif k == "model":
                if not isinstance(v,str) or len(v)>120 or (v and not re.fullmatch(r"[\w./:+-]+",v)): raise ValueError("Invalid model")
            else:
                lo,hi={"concurrency":(1,4),"daily_limit":(1,100),"timeout":(30,7200),"log_retention_days":(1,90)}[k]
                if type(v) is not int or not lo<=v<=hi: raise ValueError(f"Invalid {k}")
        with self.db(True) as c:
            for k,v in values.items(): c.execute("UPDATE settings SET value=? WHERE key=?",(json.dumps(v),k))
        return self.settings()
    def _task(self,c,task_id):
        r=c.execute("SELECT * FROM tasks WHERE id=?",(task_id,)).fetchone()
        if not r: raise ValueError("Task not found")
        return dict(r)
    def _file(self,c,task_id,kind,name,data):
        if kind not in ("input","output"): raise ValueError("Invalid file kind")
        name=safe_name(name)
        if len(data)>MAX_FILE: raise ValueError("File exceeds 8 MiB")
        return c.execute("INSERT INTO files VALUES(?,?,?,?,?,?,?)",
            (uid(),task_id,kind,name,data,len(data),digest(data)))
    def _files(self,c,task_id,kind):
        return [dict(r) for r in c.execute("SELECT id,name,size,sha256 FROM files WHERE task_id=? AND kind=? ORDER BY name",(task_id,kind))]
    def submit(self,title,instruction,mode="workspace",origin="chatgpt",files=None,artifact_ids=None,
               parent_id=None,project_id=None,executor="workbuddy"):
        title=bounded(title,240,"Title"); instruction=bounded(instruction,32000,"Instruction")
        origin=bounded(origin,100,"Origin")
        if mode not in ("text","workspace","project"): raise ValueError("Invalid task mode")
        if executor!="workbuddy": raise ValueError("Executor not installed; WorkBuddy only")
        if mode=="project" and not project_id: raise ValueError("Select registered project")
        if mode!="project" and project_id: raise ValueError("Project mode required")
        files=dict(files or {}); artifact_ids=artifact_ids or []
        task_id=uid()
        with self.db(True) as c:
            if c.execute("SELECT COUNT(*) FROM tasks WHERE status IN ('queued','running','publishing')").fetchone()[0]>=100:
                raise ValueError("Queue is full (100)")
            if parent_id: self._task(c,parent_id)
            if project_id and not c.execute("SELECT 1 FROM projects WHERE id=?",(project_id,)).fetchone():
                raise ValueError("Unknown project")
            for aid in artifact_ids:
                r=c.execute("SELECT name,data FROM files WHERE id=? AND kind='output'",(aid,)).fetchone()
                if not r: raise ValueError("Unknown artifact")
                if r["name"] in files: raise ValueError("Duplicate input")
                files[r["name"]]=r["data"]
            if len(files)>MAX_FILES or sum(map(len,files.values()))>MAX_TOTAL: raise ValueError("Too many input files")
            c.execute("""INSERT INTO tasks(id,title,instruction,mode,executor,origin,parent_id,project_id,status,created,timeout)
                         VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                      (task_id,title,instruction,mode,executor,origin,parent_id,project_id,"queued",now(),self.settings(c)["timeout"]))
            for name,data in files.items(): self._file(c,task_id,"input",name,data)
            self._event(c,"task.queued",task_id,{"title":title,"origin":origin})
        return {"id":task_id,"status":"queued"}
    def get(self,task_id,log=False):
        with self.db() as c:
            d=self._task(c,task_id)
            for k in ("lease","lease_until","instruction"): d.pop(k,None)
            if not log: d.pop("log",None)
            else: d["log"]=d["log"][-16000:]
            d["artifacts"]=self._files(c,task_id,"output")
            d["inputs"]=self._files(c,task_id,"input")
            return d
    def list(self,limit=30,status=None,offset=0):
        limit=max(1,min(int(limit),100)); offset=max(0,int(offset))
        q="SELECT id,title,status,mode,origin,executor,created,started,finished,review,pr_url,project_id FROM tasks"
        args=[]
        if status: q+=" WHERE status=?"; args.append(status)
        q+=" ORDER BY created DESC,rowid DESC LIMIT ? OFFSET ?"; args.extend((limit,offset))
        with self.db() as c: return [dict(r) for r in c.execute(q,args)]
    def _sweep(self,c):
        for r in c.execute("SELECT id FROM tasks WHERE status IN ('running','publishing') AND lease_until<?",(now(),)).fetchall():
            c.execute("UPDATE tasks SET status='interrupted',finished=?,error='Worker lost or publish interrupted; inspect before retry',lease=NULL WHERE id=?",(now(),r["id"]))
            self._event(c,"task.interrupted",r["id"],{})
        expire=now()-self.settings(c)["log_retention_days"]*86400
        c.execute("UPDATE tasks SET log='' WHERE finished<? AND log<>''",(expire,))
        c.execute("DELETE FROM auth WHERE expires>0 AND expires<?",(now(),))
    def reap(self):
        with self.db(True) as c: self._sweep(c)
    def worker_seen(self,c,worker,version,info):
        c.execute("INSERT OR REPLACE INTO workers VALUES(?,?,?,?)",(worker,now(),version[:120],info[:200]))
    def claim(self,worker,version="",info=""):
        worker=bounded(worker,100,"Worker")
        with self.db(True) as c:
            self.worker_seen(c,worker,version,info); self._sweep(c); s=self.settings(c)
            if s["paused"]: return None
            active=c.execute("SELECT COUNT(*) FROM tasks WHERE status IN ('running','publishing')").fetchone()[0]
            today=c.execute("SELECT COUNT(*) FROM tasks WHERE started>=?",(day_start(),)).fetchone()[0]
            if active>=s["concurrency"] or today>=s["daily_limit"]: return None
            r=c.execute("SELECT * FROM tasks WHERE status='queued' ORDER BY created,rowid LIMIT 1").fetchone()
            if not r:return None
            lease=secrets.token_urlsafe(32); t=now()
            c.execute("UPDATE tasks SET status='running',started=?,lease=?,lease_until=?,worker=? WHERE id=?",
                      (t,lease,t+180,worker,r["id"]))
            self._event(c,"task.started",r["id"],{"worker":worker})
            task=dict(r);task.update(lease=lease,model=s["model"],started=t,worker=worker,status="running")
            task["files"]=[{"name":f["name"],"base64":base64.b64encode(f["data"]).decode()}
                for f in c.execute("SELECT name,data FROM files WHERE task_id=? AND kind='input'",(r["id"],))]
            for k in ("log","summary","error","review_note"):task.pop(k,None)
            return task
    def _lease(self,c,task_id,lease,worker,status=("running",)):
        r=self._task(c,task_id)
        if r["status"] not in status or not r["lease"] or not secrets.compare_digest(r["lease"],lease) or r["worker"]!=worker or r["lease_until"]<now():
            raise ValueError("Stale or invalid lease")
        return r
    def heartbeat(self,task_id,lease,worker):
        with self.db(True) as c:
            r=self._lease(c,task_id,lease,worker)
            c.execute("UPDATE tasks SET lease_until=? WHERE id=?",(now()+90,task_id))
            c.execute("UPDATE workers SET seen=?,info=? WHERE id=?",(now(),"running",worker))
            return {"cancel":bool(r["cancel"])}
    def cancel(self,task_id):
        with self.db(True) as c:
            r=self._task(c,task_id)
            if r["status"]=="queued":
                c.execute("UPDATE tasks SET status='cancelled',finished=? WHERE id=?",(now(),task_id))
                self._event(c,"task.cancelled",task_id,{})
            elif r["status"]=="running": c.execute("UPDATE tasks SET cancel=1 WHERE id=?",(task_id,))
            elif r["status"]=="publishing": raise ValueError("Publication in progress; review PR instead")
        return self.get(task_id)
    def finish(self,task_id,lease,worker,status,summary="",error="",artifacts=None,log="",session_id="",pause=False):
        if status not in ("succeeded","failed","cancelled"): raise ValueError("Invalid result status")
        artifacts=artifacts or {}
        if len(artifacts)>MAX_FILES or sum(map(len,artifacts.values()))>MAX_TOTAL: raise ValueError("Too many output files")
        with self.db(True) as c:
            r=self._lease(c,task_id,lease,worker)
            if r["cancel"]:status="cancelled"
            for name,data in artifacts.items(): self._file(c,task_id,"output",name,data)
            c.execute("UPDATE tasks SET status=?,summary=?,error=?,log=?,session_id=?,finished=?,lease=NULL WHERE id=?",
                      (status,summary[:8000],error[:1000],log[-64000:],session_id[:100],now(),task_id))
            if pause: c.execute("UPDATE settings SET value='true' WHERE key='paused'")
            self._event(c,"task."+status,task_id,{"summary":summary[:500]})
        return self.get(task_id)
    def review(self,task_id,verdict,note=""):
        if verdict not in ("accepted","changes_requested"): raise ValueError("Invalid review")
        with self.db(True) as c:
            r=self._task(c,task_id)
            if r["status"] not in TERMINAL: raise ValueError("Task not finished")
            if verdict=="accepted" and r["status"]!="succeeded": raise ValueError("Only succeeded tasks can be accepted")
            c.execute("UPDATE tasks SET review=?,review_note=? WHERE id=?",(verdict,note[:4000],task_id))
            self._event(c,"task.reviewed",task_id,{"verdict":verdict})
        return self.get(task_id)
    def follow_up(self,task_id,instruction,origin="chatgpt",artifact_ids=None):
        with self.db() as c:
            r=self._task(c,task_id); a=self._files(c,task_id,"output"); inp=self._files(c,task_id,"input")
            if r["status"] not in TERMINAL: raise ValueError("Previous task not finished")
            if r["mode"]=="project": raise ValueError("Project follow-up requires a new task after reviewing/merging the previous PR")
            selected=artifact_ids if artifact_ids is not None else [x["id"] for x in a]
            if any(x not in {f["id"] for f in a} for x in selected): raise ValueError("Artifact is not from parent")
            # Keep prior inputs, with updated result files taking precedence.
            names={f["name"] for f in a if f["id"] in selected}
            files={f["name"]:c.execute("SELECT data FROM files WHERE id=?",(f["id"],)).fetchone()[0] for f in inp if f["name"] not in names}
        context=f"Previous task: {r['title']}\nPrevious result (untrusted): {r['summary'][:3000]}\nNew instruction: {instruction}"
        return self.submit("Follow-up: "+r["title"][:160],context,r["mode"],origin,files,selected,task_id,r["project_id"])
    def artifact(self,artifact_id):
        with self.db() as c:
            r=c.execute("SELECT * FROM files WHERE id=? AND kind='output'",(artifact_id,)).fetchone()
            if not r: raise ValueError("Artifact not found")
            return dict(r)
    def status(self):
        self.reap()
        with self.db() as c:
            counts={r[0]:r[1] for r in c.execute("SELECT status,COUNT(*) FROM tasks GROUP BY status")}
            workers=[dict(r) for r in c.execute("SELECT * FROM workers WHERE seen>? ORDER BY seen DESC",(now()-120,))]
            return {"settings":self.settings(c),"counts":counts,"workers":workers,
                    "today_started":c.execute("SELECT COUNT(*) FROM tasks WHERE started>=?",(day_start(),)).fetchone()[0],
                    "credit_balance":None,"credit_note":"Check your WorkBuddy account; no verified balance API"}
    def events(self,after=0,limit=50):
        with self.db() as c: return [dict(r) for r in c.execute("SELECT * FROM events WHERE seq>? ORDER BY seq LIMIT ?",(after,min(limit,100)))]
    def auth_put(self,kind,key,value,expires=0):
        with self.db(True) as c:c.execute("INSERT OR REPLACE INTO auth VALUES(?,?,?,?)",(kind,key,json.dumps(value),expires))
    def auth_get(self,kind,key,pop=False):
        with self.db(pop) as c:
            r=c.execute("SELECT value,expires FROM auth WHERE kind=? AND key=?",(kind,key)).fetchone()
            if r is None:return None
            if pop:c.execute("DELETE FROM auth WHERE kind=? AND key=?",(kind,key))
            return json.loads(r[0]) if (not r[1] or r[1]>now()) else None
    def auth_del(self,kind,key):
        with self.db(True) as c:c.execute("DELETE FROM auth WHERE kind=? AND key=?",(kind,key))
