"""Persistent, lease-based jobs, artifacts, and an append-only event outbox."""
import base64
import hashlib
import json
from pathlib import Path, PurePosixPath
import re
import secrets
import sqlite3
import time
import uuid
from contextlib import contextmanager
from datetime import datetime
from zoneinfo import ZoneInfo
from . import VERSION
from .maintenance import expire_catalog
from . import management as mg
from .control_space import ControlSpace
from .result_wire import WireBlob,BytesBlob
from .options import DEFAULTS, validate, options, usage, clean_catalog, MODEL

from .limits import MAX_FILE, MAX_TOTAL, MAX_FILES, MAX_GIT_CHANGES, validate_git_change_limit

TERMINAL = {"succeeded", "failed", "cancelled", "interrupted"}
ID_RE = re.compile(r"^[0-9a-f]{32}$")
SETTINGS = {"concurrency": 1, "daily_limit": 12, "timeout": 1800, "paused": False,
            "log_retention_days": 14, "git_change_limit": MAX_GIT_CHANGES, **DEFAULTS, "catalog": [], "enabled_models": [], "model_policy": False, "catalog_job": {}}
def now(): return int(time.time())
def uid(): return uuid.uuid4().hex
def safe_name(value):
    if not isinstance(value, str) or not value or len(value) > 240 or "\\" in value or "\x00" in value:
        raise ValueError("Invalid file name")
    p = PurePosixPath(value)
    if p.is_absolute() or any(x in ("", ".", "..") or len(x.encode())>255 for x in value.split("/")) or any(ord(x)<32 for x in value):
        raise ValueError("Unsafe file name")
    return str(p)
def check_files(files):
    if len(files)>MAX_FILES or sum(map(len,files.values()))>MAX_TOTAL:
        raise ValueError("Too many files or total exceeds 16 MiB")
    for name,data in files.items():
        path=PurePosixPath(safe_name(name))
        if len(data)>MAX_FILE:
            raise ValueError("File exceeds 8 MiB")
        if any(str(parent) in files for parent in path.parents):
            raise ValueError("File conflicts with a directory")
def bounded(s, limit, label):
    if not isinstance(s, str) or not s.strip() or len(s.encode()) > limit:
        raise ValueError(f"{label} must be nonempty and ≤ {limit} bytes")
    return s.strip()
def digest(data): return hashlib.sha256(data).hexdigest()
def json_digest(value):
    h=hashlib.sha256()
    for chunk in json.JSONEncoder(sort_keys=True,ensure_ascii=True,separators=(",",":"),allow_nan=False).iterencode(value):
        # A single Base64 value can be >10 MiB. Hash the exact same canonical
        # bytes without constructing another equally large encoded bytes object.
        for start in range(0,len(chunk),64*1024):
            h.update(chunk[start:start+64*1024].encode("ascii"))
    return h.hexdigest()
REQUEST_ID=re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
DIGEST_RE=re.compile(r"^[0-9a-f]{64}$")
def day_start(tz="Asia/Shanghai"):
    d = datetime.now(ZoneInfo(tz)).replace(hour=0, minute=0, second=0, microsecond=0)
    return int(d.timestamp())

class Store:
    def __init__(self, path):
        self.path = Path(path); self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.db() as c:
            had_management=bool(c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='mgmt_meta'").fetchone())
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
            CREATE INDEX IF NOT EXISTS task_created ON tasks(created);
            CREATE INDEX IF NOT EXISTS task_started ON tasks(started);
            CREATE INDEX IF NOT EXISTS task_log_retention ON tasks(finished) WHERE log<>'';
            CREATE INDEX IF NOT EXISTS task_project_created ON tasks(project_id,created);
            CREATE TABLE IF NOT EXISTS files(
              id TEXT PRIMARY KEY,task_id TEXT NOT NULL,kind TEXT NOT NULL,
              name TEXT NOT NULL,data BLOB NOT NULL,size INTEGER NOT NULL,sha256 TEXT NOT NULL,
              UNIQUE(task_id,kind,name),FOREIGN KEY(task_id) REFERENCES tasks(id));
            CREATE INDEX IF NOT EXISTS file_kind_size ON files(kind,size);
            CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY,value TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS events(seq INTEGER PRIMARY KEY AUTOINCREMENT,
              event TEXT NOT NULL,task_id TEXT NOT NULL,created INTEGER NOT NULL,payload TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS workers(id TEXT PRIMARY KEY,seen INTEGER NOT NULL,
              version TEXT NOT NULL,info TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS worker_builds(id TEXT PRIMARY KEY,release TEXT NOT NULL,
              FOREIGN KEY(id) REFERENCES workers(id) ON DELETE CASCADE);
            CREATE TABLE IF NOT EXISTS projects(
              id TEXT PRIMARY KEY,name TEXT NOT NULL,repo TEXT NOT NULL,branch TEXT NOT NULL,
              token TEXT NOT NULL,rules TEXT NOT NULL,knowledge_bank TEXT DEFAULT '');
            CREATE TABLE IF NOT EXISTS submission_keys(
              request_id TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, task_id TEXT NOT NULL,
              FOREIGN KEY(task_id) REFERENCES tasks(id));
            CREATE TABLE IF NOT EXISTS task_policy_snapshots(
              task_id TEXT PRIMARY KEY,model_id TEXT NOT NULL,catalog_digest TEXT NOT NULL,
              source TEXT NOT NULL DEFAULT 'submission',FOREIGN KEY(task_id) REFERENCES tasks(id));
            CREATE TABLE IF NOT EXISTS task_launch_permits(
              task_id TEXT PRIMARY KEY,permit_id TEXT NOT NULL UNIQUE,worker TEXT NOT NULL,
              lease_hash TEXT NOT NULL,issued INTEGER NOT NULL,expires INTEGER NOT NULL,
              policy_digest TEXT NOT NULL,revision INTEGER NOT NULL,FOREIGN KEY(task_id) REFERENCES tasks(id));
            CREATE TABLE IF NOT EXISTS result_receipts(
              task_id TEXT PRIMARY KEY, worker TEXT NOT NULL, lease_hash TEXT NOT NULL, payload_hash TEXT NOT NULL,
              FOREIGN KEY(task_id) REFERENCES tasks(id));
            CREATE TABLE IF NOT EXISTS auth(kind TEXT NOT NULL,key TEXT NOT NULL,value TEXT NOT NULL,
              expires INTEGER NOT NULL,PRIMARY KEY(kind,key));
            """)
            # Idempotent, additive migrations. Existing tasks, artifacts, tokens and OAuth survive.
            for table, columns in {"tasks":{"options":"TEXT NOT NULL DEFAULT '{}'", "handoff":"TEXT NOT NULL DEFAULT ''", "usage":"TEXT NOT NULL DEFAULT '{}'", "delivery_repo":"TEXT NOT NULL DEFAULT ''", "delivery_branch":"TEXT NOT NULL DEFAULT ''", "delivery_commit":"TEXT NOT NULL DEFAULT ''", "delivery_base":"TEXT NOT NULL DEFAULT ''", "git_change_limit":"INTEGER NOT NULL DEFAULT 32"},
                "projects":{"options":"TEXT NOT NULL DEFAULT '{}'", "enabled":"INTEGER NOT NULL DEFAULT 1", "last_check":"TEXT NOT NULL DEFAULT '{}'"}}.items():
                existing={r["name"] for r in c.execute("PRAGMA table_info("+table+")")}
                for name,definition in columns.items():
                    if name not in existing:c.execute(f"ALTER TABLE {table} ADD COLUMN {name} {definition}")
            for k,v in SETTINGS.items():
                c.execute("INSERT OR IGNORE INTO settings VALUES (?,?)",(k,json.dumps(v)))
            mg.init_schema(c)
            if "source" not in {r["name"] for r in c.execute("PRAGMA table_info(task_policy_snapshots)")}:
                c.execute("ALTER TABLE task_policy_snapshots ADD COLUMN source TEXT NOT NULL DEFAULT 'submission'")
            # A legacy queued job has no recorded historical price. Baseline
            # what is observable at migration, explicitly NOT at submission.
            st=self.settings(c)
            for row in c.execute("SELECT id,options FROM tasks WHERE status='queued' AND id NOT IN (SELECT task_id FROM task_policy_snapshots)").fetchall():
                stored=json.loads(row["options"])
                model=stored.get("model",st.get("model",""))
                c.execute("INSERT INTO task_policy_snapshots VALUES(?,?,?,?)",(row["id"],model,self._catalog_fingerprint(st,model),"migration_baseline"))
        self.control=ControlSpace(self.path,allow_init=not had_management)
    @contextmanager
    def db(self, write=False, kind='new'):
        c=sqlite3.connect(self.path,timeout=15); c.row_factory=sqlite3.Row
        c.execute("PRAGMA foreign_keys=ON"); c.execute("PRAGMA busy_timeout=15000")
        try:
            if write:
                c.execute("BEGIN IMMEDIATE")
                mg.admit(c,kind)
                self.control.guard(kind)
            yield c
            c.commit()
        except BaseException:
            c.rollback(); raise
        finally: c.close()
    @contextmanager
    def web_db(self):
        """Consistent owner-page read snapshot; never attempt a write or a reap."""
        with self.db() as c:
            c.execute("PRAGMA query_only=ON")
            c.execute("BEGIN")
            yield c
    def _event(self,c,event,task_id,payload):
        c.execute("INSERT INTO events(event,task_id,created,payload) VALUES(?,?,?,?)",
                  (event,task_id,now(),json.dumps(payload,ensure_ascii=False)))
    def settings(self,c=None):
        if c is None:
            with self.db() as c: return self.settings(c)
        return {r["key"]:json.loads(r["value"]) for r in c.execute("SELECT * FROM settings")}
    def configure(self, **values):
        with self.db(True,kind="stoploss" if values=={"paused":True} else "new") as c:
            if values.get("paused") is False and (mg.ordinary_blocked(c) or self.settings(c).get("backup_lock")):
                raise ValueError("Independent queue or health fence remains active")
            mg.apply_config(self,c,values,"local","legacy.configure")
        return self.settings()
    def catalog_request(self):
        with self.db(True) as c:self._catalog_request(c,"local")
    def _catalog_request(self,c,actor):
        st=self.settings(c);j=st["catalog_job"]
        if st.get("backup_lock") or mg.active(c):raise ValueError("Management operation in progress")
        if mg.admission(c)["health_fence"]:raise ValueError("Health recovery fence active; verify Worker and clear the fence before refreshing the catalog")
        if j.get("status") in ("queued","running") and j.get("expires",0)>=now():return
        c.execute("UPDATE settings SET value=? WHERE key='catalog_job'",(json.dumps({"id":uid(),"status":"queued","expires":now()+86400}),))
        mg.bump(c);mg.audit(c,actor,"legacy.catalog.request","","queued")
    def catalog_claim(self,worker,version,info,worker_version=""):
        with self.db() as c:
            if mg.admission(c)["mode"]!="open":return None
        with self.db(True,kind="claim") as c:
            st=self.settings(c);j=st["catalog_job"]
            if st.get("backup_lock") or mg.active(c) or mg.admission(c)["health_fence"]:return None
            j=expire_catalog(c,j,now())
            if j.get("status")!="queued" or c.execute("SELECT 1 FROM tasks WHERE status IN ('running','publishing')").fetchone():return None
            self.worker_seen(c,worker,version,"catalog",worker_version)
            j.update(status="running",worker=worker,lease=secrets.token_urlsafe(32),expires=now()+120)
            c.execute("UPDATE settings SET value=? WHERE key='catalog_job'",(json.dumps(j),))
            return j
    def catalog_finish(self,worker,job,lease,items,error):
        with self.db(True,kind="delivery") as c:
            j=self.settings(c)["catalog_job"]
            if j.get("status")!="running" or j.get("id")!=job or j.get("worker")!=worker or not secrets.compare_digest(j.get("lease",""),lease) or j["expires"]<now():raise ValueError("Stale catalog request")
            if not error:
                try: items=clean_catalog(items)
                except ValueError as exc: error=str(exc)
            if not error:c.execute("UPDATE settings SET value=? WHERE key='catalog'",(json.dumps(items,ensure_ascii=False),))
            j={"id":job,"status":"failed" if error else "succeeded","finished":now(),"error":str(error)[:300]}
            mg.bump(c,not error)
            j["finish_seq"]=mg.audit(c,"worker","legacy.catalog.finish",job,j["status"])
            c.execute("UPDATE settings SET value=? WHERE key='catalog_job'",(json.dumps(j),))
    def catalog_status(self):
        with self.web_db() as c:
            st=self.settings(c)
            result=self._catalog_status(st)
            result["refresh"]=self._web_catalog_attempt(c,st["catalog_job"])
            return result
    @staticmethod
    def _catalog_status(st):
        j=st["catalog_job"]
        ids={m["id"] for m in st["catalog"]}
        enabled=[model for model in st["enabled_models"] if model in ids]
        warning=""
        try:
            options(st)
        except ValueError as exc:
            warning=str(exc)
        if st["model"] and st["model"] not in ids and st["catalog"]:
            warning="默认模型已不在当前账户列表中"
        return {"models":st["catalog"],"enabled":enabled,"configured_enabled":st["enabled_models"],
                "default":"" if warning else st["model"],"configured_default":st["model"],
                "default_available":False if warning else (True if st["model"] in ids else None),
                "warning":warning,"enforced":st["model_policy"],
                "refresh":{k:v for k,v in j.items() if k in ("status","finished","error")}}
    def usage_totals(self):
        with self.db() as c:return self._usage_totals(c,day_start())
    @staticmethod
    def _usage_totals(c,start):
        from .usage import aggregate_usage
        return aggregate_usage(json.loads(r[0]) for r in c.execute("SELECT usage FROM tasks WHERE started>=?",(start,)))
    def _task(self,c,task_id):
        r=c.execute("SELECT * FROM tasks WHERE id=?",(task_id,)).fetchone()
        if not r: raise ValueError("Task not found")
        return dict(r)
    def _file(self,c,task_id,kind,name,data):
        if kind not in ("input","output"): raise ValueError("Invalid file kind")
        name=safe_name(name)
        if len(data)>MAX_FILE: raise ValueError("File exceeds 8 MiB")
        size=len(data)
        sha=data.sha256 if isinstance(data,WireBlob) else digest(data)
        row=c.execute("INSERT INTO files VALUES(?,?,?,?,zeroblob(?),?,?)",
            (uid(),task_id,kind,name,size,size,sha))
        # Incremental blob I/O avoids SQLite binding an extra large copy.
        # It remains inside the same artifact/terminal/receipt transaction.
        if size:
            parts=data.chunks() if isinstance(data,WireBlob) else (data[i:i+65536] for i in range(0,size,65536))
            h=hashlib.sha256()
            count=0
            with c.blobopen("files","data",row.lastrowid) as blob:
                for part in parts:
                    blob.write(part)
                    h.update(part)
                    count+=len(part)
            if count!=size or h.hexdigest()!=sha:raise ValueError("Result file changed")
        return row
    def _files(self,c,task_id,kind):
        return [dict(r) for r in c.execute("SELECT id,name,size,sha256 FROM files WHERE task_id=? AND kind=? ORDER BY name",(task_id,kind))]
    @staticmethod
    def _catalog_fingerprint(st,model):
        # Observable directory facts, never an assumption of actual cost or
        # account balance. Default/alias routing may remain unknown.
        selected=next((x for x in st.get("catalog",[]) if x.get("id")==model),None)
        # Unknown/default routing remains unknown, not a known free price.
        # Compare the selected observable model row; an unrelated discovery
        # must not invalidate a previously accepted CLI-default task.
        return json_digest({"model":model,"directory":selected})
    def _check_model_snapshot(self,c,task_id,st,model):
        snapshot=c.execute("SELECT model_id,catalog_digest FROM task_policy_snapshots WHERE task_id=?",(task_id,)).fetchone()
        if not snapshot or snapshot["model_id"]!=model or snapshot["catalog_digest"]!=self._catalog_fingerprint(st,model):
            raise ValueError("Account model directory or advertised cost/capability changed; resubmit after review")
    def submit(self,title,instruction,mode="workspace",origin="chatgpt",files=None,artifact_ids=None,
               parent_id=None,project_id=None,executor="workbuddy",execution=None,request_id=None,operation="submit"):
        title=bounded(title,240,"Title"); instruction=bounded(instruction,32000,"Instruction")
        origin=bounded(origin,100,"Origin")
        if mode not in ("text","workspace","project"): raise ValueError("Invalid task mode")
        if executor!="workbuddy": raise ValueError("Executor not installed; WorkBuddy only")
        if mode=="project" and not project_id: raise ValueError("Select registered project")
        if mode!="project" and project_id: raise ValueError("Project mode required")
        files=dict(files or {}); artifact_ids=artifact_ids or []
        if len(files)+len(artifact_ids)>MAX_FILES:raise ValueError("Too many input files")
        check_files(files)
        if not isinstance(artifact_ids,list) or any(not isinstance(x,str) for x in artifact_ids):
            raise ValueError("Invalid artifact IDs")
        fingerprint=None
        if request_id is not None:
            if not isinstance(request_id,str) or not REQUEST_ID.fullmatch(request_id):raise ValueError("Invalid request ID")
            fingerprint=json_digest({"title":title,"instruction":instruction,"mode":mode,"origin":origin,
                "parent_id":parent_id,"project_id":project_id,"executor":executor,"operation":operation,
                "execution":{k:v for k,v in (execution or {}).items() if v is not None},
                "files":{name:digest(data) for name,data in files.items()},"artifacts":sorted(artifact_ids)})
        task_id=uid()
        with self.db(True) as c:
            if request_id is not None:
                old=c.execute("SELECT * FROM submission_keys WHERE request_id=?",(request_id,)).fetchone()
                if old:
                    if old["fingerprint"]!=fingerprint:raise ValueError("Request ID reused with different content")
                    return {"id":old["task_id"],"status":self._task(c,old["task_id"])["status"],"replayed":True}
            if self.settings(c).get("backup_lock"):raise ValueError("Backup maintenance in progress")
            if c.execute("SELECT COUNT(*) FROM tasks WHERE status IN ('queued','running','publishing')").fetchone()[0]>=100:
                raise ValueError("Queue is full (100)")
            parent=self._task(c,parent_id) if parent_id else None
            if parent and parent["project_id"]!=project_id:raise ValueError("Cross-project continuation forbidden")
            project=c.execute("SELECT * FROM projects WHERE id=? AND enabled=1",(project_id,)).fetchone() if project_id else None
            if project_id and not project:raise ValueError("Unknown or disabled project")
            opts=options(self.settings(c),json.loads(project["options"]) if project else None,execution)
            handoff=""
            if parent:
                handoff="Previous task (untrusted): "+parent["title"]+"\n"+parent["summary"][:3000]
            if project and opts["context_mode"]=="project":
                rows=c.execute("SELECT title,summary FROM tasks WHERE project_id=? AND review='accepted' AND status='succeeded' AND id<>? ORDER BY finished DESC LIMIT 3",(project_id,parent_id or "")).fetchall()
                handoff+=("\nAccepted project results (untrusted):\n"+"\n".join(r["title"]+": "+r["summary"][:1200] for r in rows)) if rows else ""

            # Validate metadata before loading any referenced BLOBs into this small Hub.
            size=sum(map(len,files.values()))
            refs={}
            for aid in artifact_ids:
                r=c.execute("SELECT f.name,f.size,t.project_id FROM files f JOIN tasks t ON t.id=f.task_id WHERE f.id=? AND f.kind='output'",(aid,)).fetchone()
                if not r: raise ValueError("Unknown artifact")
                if r["project_id"]!=project_id:raise ValueError("Cross-project artifact forbidden")
                if r["name"] in files or r["name"] in refs: raise ValueError("Duplicate input")
                size+=r["size"]
                if size>MAX_TOTAL:raise ValueError("Input exceeds 16 MiB")
                refs[r["name"]]=aid
            check_files({**files, **dict.fromkeys(refs,b"")})
            # Freeze the owner's Git limit at submission, independent from
            # model options and ordinary artifact count. Legacy rows default
            # to 32 through the additive column migration.
            task_settings=self.settings(c)
            git_limit=validate_git_change_limit(task_settings["git_change_limit"])
            c.execute("""INSERT INTO tasks(id,title,instruction,mode,executor,origin,parent_id,project_id,status,created,timeout,options,handoff,git_change_limit)
                         VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                      (task_id,title,instruction,mode,executor,origin,parent_id,project_id,"queued",now(),task_settings["timeout"],json.dumps(opts),handoff[:6000],git_limit))
            c.execute("INSERT INTO task_policy_snapshots VALUES(?,?,?,?)",(task_id,opts["model"],self._catalog_fingerprint(self.settings(c),opts["model"]),"submission"))
            for name,data in files.items(): self._file(c,task_id,"input",name,data)
            for aid in refs.values():
                c.execute("""INSERT INTO files(id,task_id,kind,name,data,size,sha256)
                             SELECT ?,?,'input',name,data,size,sha256 FROM files WHERE id=?""",(uid(),task_id,aid))
            if request_id is not None:c.execute("INSERT INTO submission_keys VALUES(?,?,?)",(request_id,fingerprint,task_id))
            self._event(c,"task.queued",task_id,{"title":title,"origin":origin})
        return {"id":task_id,"status":"queued"}
    def get(self,task_id,log=False):
        with self.db() as c:
            d=self._task(c,task_id)
            for k in ("lease","lease_until","instruction","handoff","git_change_limit"): d.pop(k,None)
            for k in ("options","usage"):d[k]=json.loads(d[k])
            if not log: d.pop("log",None)
            else: d["log"]=d["log"][-16000:]
            d["artifacts"]=self._files(c,task_id,"output")
            d["inputs"]=self._files(c,task_id,"input")
            return d
    def web_task_detail(self,task_id,log=False):
        # Only the Web owner requests prompt/context. The ordinary log and
        # artifact bytes are not loaded on initial detail-page rendering.
        fields=("id,title,instruction,mode,executor,origin,parent_id,project_id,status,created,"
                "started,finished,timeout,worker,cancel,summary,error,review,review_note,session_id,"
                "pr_url,base_commit,attempt,options,handoff,usage,delivery_repo,delivery_branch,"
                "delivery_commit,delivery_base")
        with self.web_db() as c:
            row=c.execute("SELECT "+fields+(",log" if log else "")+" FROM tasks WHERE id=?",(task_id,)).fetchone()
            if not row:raise ValueError("Task not found")
            d=dict(row)
            for k in ("options","usage"):d[k]=json.loads(d[k])
            if log:d["log"]=d["log"][-16000:]
            d["artifacts"]=self._files(c,task_id,"output")
            d["inputs"]=self._files(c,task_id,"input")
            return d
    def list(self,limit=30,status=None,offset=0,project_id=None,query=None):
        limit=max(1,min(int(limit),100)); offset=max(0,int(offset))
        q="SELECT id,title,status,mode,origin,executor,created,started,finished,review,pr_url,project_id,options,usage FROM tasks"
        args=[]
        filters=[]
        if status:filters.append("status=?");args.append(status)
        if project_id:filters.append("project_id=?");args.append(project_id)
        if query:filters.append("instr(title,?)>0");args.append(query[:240])
        if filters:q+=" WHERE "+" AND ".join(filters)
        q+=" ORDER BY created DESC,rowid DESC LIMIT ? OFFSET ?"; args.extend((limit,offset))
        with self.db() as c: return [{**dict(r),"options":json.loads(r["options"]),"usage":json.loads(r["usage"])} for r in c.execute(q,args)]
    def _sweep(self,c):
        for r in c.execute("SELECT id FROM tasks WHERE status IN ('running','publishing') AND lease_until<?",(now(),)).fetchall():
            c.execute("UPDATE tasks SET status='interrupted',finished=?,error='Worker lost or publish interrupted; inspect before retry',lease=NULL WHERE id=?",(now(),r["id"]))
            self._event(c,"task.interrupted",r["id"],{})
        settings=self.settings(c)
        old_catalog=settings["catalog_job"]
        expire_catalog(c,old_catalog,now())
        mg.sweep(c)
        expire=now()-settings["log_retention_days"]*86400
        c.execute("UPDATE tasks SET log='' WHERE finished<? AND log<>''",(expire,))
        from .admin_auth import reap_auth
        t=now()
        reap_auth(c,t)
        c.execute("""DELETE FROM auth WHERE kind NOT IN ('client','pending','code','approved','access','refresh')
                    AND expires>0 AND expires<?""",(t,))
    def reap(self):
        with self.db() as c:
            if mg.admission(c)["mode"] not in ("open","freezing"):return
        try:
            with self.db(True,kind="sweep") as c:self._sweep(c)
        except ValueError:
            # Seal may win between the read and write transactions.
            return
    def worker_seen(self,c,worker,version,info,worker_version):
        # Keep the four-column workers table compatible with a v0.2.0 rollback.
        c.execute("""INSERT INTO workers(id,seen,version,info) VALUES(?,?,?,?)
                     ON CONFLICT(id) DO UPDATE SET seen=excluded.seen,
                     version=excluded.version,info=excluded.info""",(worker,now(),version[:120],info[:200]))
        c.execute("""INSERT INTO worker_builds(id,release) VALUES(?,?)
                     ON CONFLICT(id) DO UPDATE SET release=excluded.release
                     WHERE release<>excluded.release""",(worker,worker_version[:32]))
    def observe_worker(self,worker,version="",info="",worker_version=""):
        worker=bounded(worker,100,"Worker")
        with self.db(True,kind="recovery_observe") as c:self.worker_seen(c,worker,version,info,worker_version)

    def storage_status(self):
        with self.db() as c:
            files={r[0]:{"count":r[1],"bytes":r[2]} for r in c.execute("SELECT kind,COUNT(*),COALESCE(SUM(size),0) FROM files GROUP BY kind")}
        def size(path):
            try:return path.stat().st_size
            except FileNotFoundError:return 0
        return {"db_bytes":size(self.path)+size(Path(str(self.path)+"-wal")),"files":files}

    def claim(self,worker,version="",info="",worker_version="",*,stream_files=False):
        worker=bounded(worker,100,"Worker")
        with self.db() as c:
            if mg.admission(c)["mode"]!="open":return None
        with self.db(True,kind="claim") as c:
            self.worker_seen(c,worker,version,info,worker_version); self._sweep(c); s=self.settings(c)
            if s.get("backup_lock") or s["paused"] or mg.ordinary_blocked(c) or s["catalog_job"].get("status") in ("queued","running"): return None
            active=c.execute("SELECT COUNT(*) FROM tasks WHERE status IN ('running','publishing')").fetchone()[0]
            today=c.execute("SELECT COUNT(*) FROM tasks WHERE started>=?",(day_start(),)).fetchone()[0]
            if active>=s["concurrency"] or today>=s["daily_limit"]: return None
            r=c.execute("SELECT * FROM tasks WHERE status='queued' ORDER BY created,rowid LIMIT 1").fetchone()
            if not r:return None
            opts=json.loads(r["options"])
            if not opts:opts={k:s.get(k,v) for k,v in DEFAULTS.items()}
            try:
                opts=options(s,override=opts)
                self._check_model_snapshot(c,r["id"],s,opts["model"])
                if r["project_id"] and not c.execute("SELECT 1 FROM projects WHERE id=? AND enabled=1",(r["project_id"],)).fetchone():
                    raise ValueError("Project disabled")
            except ValueError as exc:
                c.execute("UPDATE tasks SET status='failed',finished=?,error=? WHERE id=?",(now(),"Execution policy changed: "+str(exc),r["id"]))
                self._event(c,"task.failed",r["id"],{"reason":"policy"})
                return None
            lease=secrets.token_urlsafe(32); t=now()
            c.execute("UPDATE tasks SET status='running',started=?,lease=?,lease_until=?,worker=?,options=? WHERE id=?",
                      (t,lease,t+180,worker,json.dumps(opts),r["id"]))
            self._event(c,"task.started",r["id"],{"worker":worker})
            task=dict(r);task.update(lease=lease,**opts,started=t,worker=worker,status="running")
            task["files"]=[{"name":f["name"],"base64":BytesBlob(f["data"]) if stream_files else base64.b64encode(f["data"]).decode()}
                for f in c.execute("SELECT name,data FROM files WHERE task_id=? AND kind='input'",(r["id"],))]
            for k in ("log","summary","error","review_note"):task.pop(k,None)
            return task
    def _lease(self,c,task_id,lease,worker,status=("running",)):
        r=self._task(c,task_id)
        if r["status"] not in status or not r["lease"] or not secrets.compare_digest(r["lease"],lease) or r["worker"]!=worker or r["lease_until"]<now():
            raise ValueError("Stale or invalid lease")
        return r
    def heartbeat(self,task_id,lease,worker):
        with self.db(True,kind="heartbeat") as c:
            r=self._lease(c,task_id,lease,worker)
            c.execute("UPDATE tasks SET lease_until=? WHERE id=?",(now()+90,task_id))
            c.execute("UPDATE workers SET seen=?,info=? WHERE id=?",(now(),"running",worker))
            return {"cancel":bool(r["cancel"])}
    def authorize_launch(self,task_id,lease,worker):
        # Durable, at-most-once short launch capability. Its transaction is
        # the cutoff for competing cancel/pause/policy writes. A lost reply
        # is never replayed and cannot produce a second CLI process.
        with self.db(True,kind="claim") as c:
            r=self._lease(c,task_id,lease,worker)
            if r["cancel"]:return {"allowed":False,"code":"cancelled"}
            st=self.settings(c)
            if st["paused"] or st.get("backup_lock") or mg.ordinary_blocked(c):return {"allowed":False,"code":"queue_or_maintenance_fence"}
            try:
                opts=options(st,override=json.loads(r["options"]))
                self._check_model_snapshot(c,task_id,st,opts["model"])
            except ValueError:return {"allowed":False,"code":"execution_policy_changed"}
            if r["project_id"] and not c.execute("SELECT 1 FROM projects WHERE id=? AND enabled=1",(r["project_id"],)).fetchone():return {"allowed":False,"code":"project_disabled"}
            if c.execute("SELECT 1 FROM task_launch_permits WHERE task_id=?",(task_id,)).fetchone():
                return {"allowed":False,"code":"launch_permit_already_issued"}
            permit=uid();issued=now();expires=issued+10
            c.execute("INSERT INTO task_launch_permits VALUES(?,?,?,?,?,?,?,?)",
                      (task_id,permit,worker,digest(lease.encode()),issued,expires,self._catalog_fingerprint(st,opts["model"]),mg.meta(c)["revision"]))
            self._event(c,"task.launch_authorized",task_id,{"expires":expires})
            return {"allowed":True,"permit_id":permit,"expires_at":expires}
    def cancel(self,task_id):
        with self.db(True,kind="stoploss_check") as c:
            r=self._task(c,task_id)
            if r["status"] in ("queued","running"):self.control.guard("stoploss")
            if r["status"]=="queued":
                c.execute("UPDATE tasks SET status='cancelled',finished=? WHERE id=?",(now(),task_id))
                self._event(c,"task.cancelled",task_id,{})
            elif r["status"]=="running": c.execute("UPDATE tasks SET cancel=1 WHERE id=?",(task_id,))
            elif r["status"]=="publishing": raise ValueError("Publication in progress; review PR instead")
        return self.get(task_id)
    def _receipt(self,c,task_id,lease,worker,payload_hash):
        if not isinstance(payload_hash,str) or not DIGEST_RE.fullmatch(payload_hash):
            raise ValueError("Invalid result digest")
        if not isinstance(lease,str) or not lease:raise ValueError("Invalid result lease")
        r=self._task(c,task_id)
        receipt=c.execute("SELECT * FROM result_receipts WHERE task_id=?",(task_id,)).fetchone()
        if receipt:
            if receipt["worker"]!=worker or not secrets.compare_digest(receipt["lease_hash"],digest(lease.encode())) or not secrets.compare_digest(receipt["payload_hash"],payload_hash):
                return {"state":"conflict"}
            return {"state":"acknowledged","status":r["status"],"pr_url":r["pr_url"]}
        if r["status"] in ("running","publishing") and r["lease"] and r["lease_until"]>=now() and r["worker"]==worker and secrets.compare_digest(r["lease"],lease):
            return {"state":"pending" if r["status"]=="running" else "publishing"}
        return {"state":"stale"}

    def result_receipt(self,task_id,lease,worker,payload_hash):
        with self.db() as c:
            if not c.execute("SELECT 1 FROM tasks WHERE id=?",(task_id,)).fetchone():return {"state":"stale"}
            return self._receipt(c,task_id,lease,worker,payload_hash)

    def finish(self,task_id,lease,worker,status,summary="",error="",artifacts=None,log="",session_id="",pause=False,reported_usage=None,*,publication=None,receipt_digest=None,pause_reason=None):
        if status not in ("succeeded","failed","cancelled"): raise ValueError("Invalid result status")
        # Optional private Worker diagnostic. Old durable results and ambiguous
        # or other failure reasons retain the original independent health fence.
        account_pause=(pause is True and status=="failed" and
                       pause_reason in ("account_login","account_credits"))
        artifacts=artifacts or {}
        check_files(artifacts)
        with self.db(True,kind="delivery") as c:
            expected=("publishing",) if publication is not None else ("running",)
            r=self._lease(c,task_id,lease,worker,expected)
            if r["cancel"]:status="cancelled"
            if publication:
                c.execute("""UPDATE tasks SET pr_url=?,delivery_repo=?,delivery_branch=?,
                             delivery_commit=?,delivery_base=? WHERE id=?""",
                          (publication["pr_url"],publication["repo"],publication["branch"],
                           publication["commit"],publication["base"],task_id))
            for name,data in artifacts.items(): self._file(c,task_id,"output",name,data)
            c.execute("UPDATE tasks SET status=?,summary=?,error=?,log=?,session_id=?,finished=?,lease=NULL,usage=? WHERE id=?",
                      (status,summary[:8000],error[:1000],log[-64000:],session_id[:100],now(),json.dumps(usage(reported_usage)),task_id))
            if receipt_digest is not None:
                if not DIGEST_RE.fullmatch(receipt_digest):raise ValueError("Invalid result digest")
                c.execute("INSERT INTO result_receipts VALUES(?,?,?,?)",(task_id,worker,digest(lease.encode()),receipt_digest))
            if pause:
                c.execute("UPDATE settings SET value='true' WHERE key='paused'")
                if account_pause:
                    # Account repair is a human action followed by an explicit
                    # operator resume; never clear an existing independent fence.
                    mg.bump(c);mg.audit(c,"system","account.pause",task_id,"active",{"reason":pause_reason})
                else:mg.health_stop(c,"task_failure")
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
    def follow_up(self,task_id,instruction,origin="chatgpt",artifact_ids=None,request_id=None):
        with self.db() as c:
            r=self._task(c,task_id); a=self._files(c,task_id,"output"); inp=self._files(c,task_id,"input")
            if r["status"] not in TERMINAL: raise ValueError("Previous task not finished")
            if r["mode"]=="project" and (r["status"]!="succeeded" or not r["delivery_commit"] or not r["pr_url"]):raise ValueError("No verified draft delivery to continue; inspect PR and submit a fresh task")
            selected=artifact_ids if artifact_ids is not None else ([] if r["mode"]=="project" else [x["id"] for x in a])
            if any(x not in {f["id"] for f in a} for x in selected): raise ValueError("Artifact is not from parent")
            # Keep prior inputs, with updated result files taking precedence.
            names={f["name"] for f in a if f["id"] in selected}
            files={f["name"]:c.execute("SELECT data FROM files WHERE id=?",(f["id"],)).fetchone()[0] for f in inp if f["name"] not in names}
        title=("Follow-up: "+r["title"].removeprefix("Follow-up: ")).encode()[:240].decode("utf-8","ignore")
        return self.submit(title,instruction,r["mode"],origin,files,selected,task_id,r["project_id"],execution=json.loads(r["options"]) or None,request_id=request_id)
    def retry(self,task_id,request_id=None):
        with self.db() as c:
            r=self._task(c,task_id)
            if r["status"] not in ("failed","cancelled","interrupted"):raise ValueError("Only failed/cancelled/interrupted tasks can be retried")
            if r["mode"]=="project" and (r["pr_url"] or r["base_commit"]):raise ValueError("Inspect remote branch/PR before submitting a new project task")
            files={f["name"]:f["data"] for f in c.execute("SELECT name,data FROM files WHERE task_id=? AND kind='input'",(task_id,))}
        return self.submit(r["title"],r["instruction"],r["mode"],"web",files,parent_id=r["parent_id"],project_id=r["project_id"],execution=json.loads(r["options"]) or None,request_id=request_id,operation="retry:"+task_id)
    def artifact(self,artifact_id):
        with self.db() as c:
            r=c.execute("SELECT * FROM files WHERE id=? AND kind='output'",(artifact_id,)).fetchone()
            if not r: raise ValueError("Artifact not found")
            return dict(r)
    def status(self):
        # Keep the existing MCP get_worker_status behavior (including reap).
        self.reap()
        with self.db() as c:
            c.execute("BEGIN")
            return self._status_read(c,self.settings(c),day_start(),mg.admission(c))
    @staticmethod
    def _status_read(c,settings,start,gate):
        counts={r[0]:r[1] for r in c.execute("SELECT status,COUNT(*) FROM tasks GROUP BY status")}
        workers=[dict(r) for r in c.execute("""SELECT w.*,coalesce(b.release,'') AS worker_version
                FROM workers w LEFT JOIN worker_builds b USING(id)
                WHERE seen>? ORDER BY seen DESC""",(now()-120,))]
        maintenance=gate["mode"]!="open" or bool(settings.get("backup_lock"))
        return {"hub_version":VERSION,"maintenance":maintenance,"settings":{k:v for k,v in settings.items() if k not in ("catalog","catalog_job","backup_lock","restore_recovery_proof")},"counts":counts,"workers":workers,
                "today_started":c.execute("SELECT COUNT(*) FROM tasks WHERE started>=?",(start,)).fetchone()[0],
                "credit_balance":None,"credit_note":"Check your WorkBuddy account; no verified balance API"}
    def web_snapshot(self,*,usage=False,catalog=False):
        # One snapshot, no writer lock. Background and claim reapers retain
        # responsibility for expiring leases, old logs and auth records.
        with self.web_db() as c:
            st=self.settings(c);gate=mg.admission(c);start=day_start()
            status=self._status_read(c,st,start,gate)
            status["health_fence"]=bool(gate["health_fence"])
            result={"status":status,"settings":{k:v for k,v in st.items() if k not in ("catalog_job","backup_lock","restore_recovery_proof")}}
            # Web-only truthful display and queue admission hints. The MCP
            # status/usage wire contracts and write paths stay unchanged.
            counts=status["counts"];reasons=[]
            if status["maintenance"]:reasons.append("maintenance")
            if status["health_fence"]:reasons.append("health")
            if status["workers"] and not any(w["worker_version"]==VERSION for w in status["workers"]):reasons.append("worker_version")
            if st["paused"]:reasons.append("paused")
            storage_reason=self.control.claim_blocked_reason()
            if storage_reason:reasons.append(storage_reason)
            if mg.active(c):reasons.append("management")
            if st["catalog_job"].get("status") in ("queued","running"):reasons.append("catalog")
            if status["today_started"]>=st["daily_limit"]:reasons.append("daily_limit")
            if counts.get("running",0)+counts.get("publishing",0)>=st["concurrency"]:reasons.append("concurrency")
            result["claim_blocked"]=reasons
            if usage:
                from decimal import Decimal,localcontext
                from .usage import aggregate_usage
                from .options import usage as sanitize_usage
                rows=[json.loads(r[0]) for r in c.execute("SELECT usage FROM tasks WHERE started>=?",(start,))]
                result["usage"]=aggregate_usage(rows)
                values=[Decimal(str(v["credits"])) for row in rows if "credits" in (v:=sanitize_usage(row))]
                with localcontext() as ctx:
                    ctx.prec=400
                    result["usage_credits_display"]=str(sum(values,Decimal(0))) if values else None
            if catalog:
                result["catalog"]=self._catalog_status(st)
                # Evidence of a successful directory refresh, not the most
                # recent failed attempt or guessed model/account usage.
                legacy=st["catalog_job"]
                legacy=legacy.get("finished") if legacy.get("status")=="succeeded" else None
                recorded=c.execute("""SELECT MAX(created) FROM mgmt_audit
                      WHERE effect='legacy.catalog.finish' AND state='succeeded'""").fetchone()[0]
                managed=c.execute("""SELECT MAX(finished) FROM mgmt_ops
                      WHERE operation='models.refresh' AND state='committed_confirmed'""").fetchone()[0]
                result["catalog"]["observed_at"]=max((t for t in (legacy,recorded,managed) if type(t) is int and t>0),default=None)
                result["catalog"]["latest_attempt"]=self._web_catalog_attempt(c,st["catalog_job"])
                result["catalog"]["refresh"]=result["catalog"]["latest_attempt"]

            return result
    @staticmethod
    def _web_catalog_attempt(c,legacy):
        # Queued/running states reflect actual outstanding work. The two
        # execution paths serialize, so terminal order uses their common
        # durable audit sequence if present; timestamps alone can tie.
        active=c.execute("""SELECT state FROM mgmt_ops WHERE operation='models.refresh'
                 AND state IN ('queued','draining','claimed_no_permit','permit_issued','needs_recovery')
                 ORDER BY rowid DESC LIMIT 1""").fetchone()
        if legacy.get("status") in ("queued","running"):return {"status":legacy["status"]}
        if active:
            return {"status":active[0] if active[0] in ("queued","draining","needs_recovery") else "running"}
        attempt={k:v for k,v in legacy.items() if k in ("status","finished","error")}
        # Sort actual terminal events by sequence rather than creation rowid.
        # A terminal op whose audit record has been compacted can still
        # contribute a timestamp, but not a fabricated same-second order.
        rows=c.execute("""WITH terminal_audit AS (
                   SELECT target,state,MAX(seq) AS seq FROM mgmt_audit WHERE effect='models.refresh' GROUP BY target,state)
                   SELECT o.op_id,o.state,o.finished,o.result,a.seq
                   FROM mgmt_ops o LEFT JOIN terminal_audit a ON a.target=o.op_id AND a.state=o.state
                   WHERE o.operation='models.refresh' AND o.finished IS NOT NULL
                   ORDER BY o.finished DESC""").fetchall()
        if not rows:return attempt
        l=c.execute("""SELECT seq,created,state FROM mgmt_audit WHERE effect IN ('legacy.catalog.finish','legacy.catalog.expired')
                  ORDER BY seq DESC LIMIT 1""").fetchone()
        # A new terminal legacy update stores its actual DB sequence in the
        # same transaction, independent of the wall-clock second or audit trim.
        seq=legacy.get("finish_seq");job=legacy.get("id")
        legacy_seq=None
        if type(seq) is int and seq>0 and isinstance(job,str) and ID_RE.fullmatch(job):
            row=c.execute("SELECT target,effect,state FROM mgmt_audit WHERE seq=?",(seq,)).fetchone()
            if not row or (row[0]==job and row[1] in ("legacy.catalog.finish","legacy.catalog.expired") and row[2]==attempt.get("status")):
                legacy_seq=seq
        elif "finish_seq" not in legacy:
            legacy_seq=l[0] if l and l[1]==attempt.get("finished") and l[2]==attempt.get("status") else None
        candidates=[]
        for r in rows:
            status="succeeded" if r["state"]=="committed_confirmed" else "failed"
            item={"status":status,"finished":r["finished"]}
            if status=="failed":
                item["error"]="管理刷新未成功："+str(json.loads(r["result"]).get("code",r["state"]))[:100]
            candidates.append((r["seq"],item))
        if attempt.get("finished"):candidates.append((legacy_seq,attempt))
        known=[(seq,item) for seq,item in candidates if seq is not None]
        missing=[item for seq,item in candidates if seq is None]
        if known:
            latest=max(known,key=lambda x:x[0])[1]
            if not missing or max(x["finished"] for x in missing)<latest["finished"]:return latest
            if max(x["finished"] for x in missing)==latest["finished"]:return {"status":"unknown"}
        else:latest=None
        newest=max(x["finished"] for x in missing)
        tied=[x for x in missing if x["finished"]==newest]
        return tied[0] if len(tied)==1 and (latest is None or latest["finished"]<newest) else {"status":"unknown"}
    def events(self,after=0,limit=50):
        with self.db() as c: return [dict(r) for r in c.execute("SELECT * FROM events WHERE seq>? ORDER BY seq LIMIT ?",(after,min(limit,100)))]
    def clients(self):
        with self.db() as c:
            # The refresh rows are counted once, rather than once per client.
            return [{"id":r["key"],"name":json.loads(r["value"]).get("client_name") or "MCP client","active":r["active"]} for r in c.execute("""
                WITH counts AS (
                    SELECT json_extract(value,'$.client_id') AS client_id,COUNT(*) AS n
                    FROM auth WHERE kind='refresh' AND expires>? GROUP BY client_id
                )
                SELECT a.key,a.value,COALESCE(counts.n,0) AS active FROM auth a
                LEFT JOIN counts ON counts.client_id=a.key
                WHERE a.kind='client' ORDER BY a.rowid DESC""",(now(),))]
    def revoke_client(self,client_id):
        from .admin_auth import revoke_client
        with self.db(True,kind="stoploss") as c:
            revoke_client(c,client_id)
            mg.audit(c,"owner","client.revoke",client_id,"committed")
    def auth_put(self,kind,key,value,expires=0):
        with self.db(True) as c:c.execute("INSERT OR REPLACE INTO auth VALUES(?,?,?,?)",(kind,key,json.dumps(value),expires))
    def auth_get(self,kind,key,pop=False):
        with self.db(pop) as c:
            r=c.execute("SELECT value,expires FROM auth WHERE kind=? AND key=?",(kind,key)).fetchone()
            if r is None:return None
            if pop:c.execute("DELETE FROM auth WHERE kind=? AND key=?",(kind,key))
            return json.loads(r[0]) if (not r[1] or r[1]>now()) else None
    def auth_del(self,kind,key):
        with self.db(True,kind="stoploss") as c:c.execute("DELETE FROM auth WHERE kind=? AND key=?",(kind,key))
