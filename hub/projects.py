"""Project registry and GitHub Git Data API. No repository credential reaches workers."""
import base64,json,re,hashlib
from .result_wire import WireBlob,BytesBlob,canonical_parts
from urllib.parse import quote
import httpx
from .store import safe_name, uid, MAX_TOTAL, MAX_FILES, MAX_FILE, check_files, now
from .options import options
from .limits import LEGACY_GIT_CHANGES,validate_git_change_limit
import time

REPO=re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
BRANCH=re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,100}$")
GIT_SHA=re.compile(r"[0-9a-f]{40}")
ARCHIVE_CHUNK=64*1024

def encode_archive(chunks):
    """Keep only encoded chunks; never retain the whole raw archive as well."""
    encoded=[];remaining=b"";total=0
    for chunk in chunks:
        if len(chunk)>MAX_TOTAL-total:raise ProjectError("Repository archive exceeds 16 MiB")
        total+=len(chunk)
        block=remaining+chunk
        n=len(block)//3*3
        if n:encoded.append(base64.b64encode(block[:n]).decode("ascii"))
        remaining=block[n:]
    if remaining:encoded.append(base64.b64encode(remaining).decode("ascii"))
    return "".join(encoded)
def valid_branch(s):
    return bool(BRANCH.fullmatch(s) and ".." not in s and "//" not in s and not s.endswith(("/",".",".lock")))
def protected_path(name):
    parts=name.lower().split("/")
    return any(p in (".git",".gitmodules",".gitconfig",".ssh",".npmrc",".pypirc") or p==".env" or p.startswith(".env.") and p not in (".env.example",".env.sample") for p in parts) or name.lower() in (".github",".github/workflows") or name.lower().startswith(".github/workflows/")
class ProjectError(ValueError):
    """Only locally authored diagnostic text, never HTTP URLs, headers or bodies."""

def project_error(exc):
    if isinstance(exc,ProjectError):return str(exc)
    if isinstance(exc,httpx.HTTPStatusError):return f"GitHub HTTP {exc.response.status_code}"
    if isinstance(exc,httpx.TimeoutException):return "GitHub request timed out"
    if isinstance(exc,httpx.HTTPError):return "GitHub connection failed"
    return "GitHub operation failed; check repository, credentials and service availability"

class Projects:
    def __init__(self,store):self.s=store
    def list(self):
        with self.s.db() as c:return [{**dict(r),"options":json.loads(r["options"]),"last_check":json.loads(r["last_check"])} for r in c.execute("SELECT id,name,repo,branch,rules,knowledge_bank,options,enabled,last_check FROM projects ORDER BY name")]
    def choices(self):
        with self.s.web_db() as c:
            return [dict(r) for r in c.execute("SELECT id,name,enabled FROM projects ORDER BY name")]
    def web_list(self):
        with self.s.web_db() as c:
            return [{**dict(r),"last_check":json.loads(r["last_check"])} for r in c.execute(
                "SELECT id,name,repo,branch,enabled,last_check FROM projects ORDER BY name")]
    def web_get(self,pid):
        # Explicit public-to-owner projection. Never select the GitHub token
        # even when building the authorized project edit form.
        with self.s.web_db() as c:
            r=c.execute("SELECT id,name,repo,branch,rules,knowledge_bank,options,enabled,last_check FROM projects WHERE id=?",(pid,)).fetchone()
            if not r:raise ValueError("Unknown project")
            return {**dict(r),"options":json.loads(r["options"]),"last_check":json.loads(r["last_check"])}
    def get(self,pid):
        with self.s.db() as c:
            r=c.execute("SELECT * FROM projects WHERE id=?",(pid,)).fetchone()
            if not r:raise ValueError("Unknown project")
            return dict(r)
    def save(self,name,repo,branch,token,rules="",knowledge_bank="",pid=None,execution=None,enabled=True):
        if not REPO.fullmatch(repo) or {".",".."} & set(repo.split("/")) or not valid_branch(branch):raise ValueError("Invalid repo or branch")
        if not name.strip() or len(name)>100 or len(rules)>12000:raise ValueError("Invalid name or rules")
        if knowledge_bank and (knowledge_bank.lower()=="personal" or not re.fullmatch(r"[\w.-]{1,100}",knowledge_bank)):raise ValueError("Personal memory is forbidden")
        with self.s.db(True) as c:
            # Read the existing identity and optional preserved token only after
            # BEGIN IMMEDIATE. A concurrent ordinary credential rotation must
            # never be overwritten by an edit whose token field was left blank.
            if pid:
                old=c.execute("SELECT repo,branch,token FROM projects WHERE id=?",(pid,)).fetchone()
                if old is None:raise ValueError("Unknown project")
                if old["repo"]!=repo or old["branch"]!=branch:
                    raise ValueError("Create a new project for a different repository or base branch")
                if not token:token=old["token"]
            else:pid=uid()
            if not token or len(token)>500 or not token.isascii() or not token.isprintable() or any(x.isspace() for x in token):raise ValueError("Project token required")
            options(self.s.settings(c),execution or {})
            if c.execute("SELECT 1 FROM tasks WHERE project_id=? AND status IN ('queued','running','publishing')",(pid,)).fetchone():raise ValueError("Project has active tasks")
            c.execute("INSERT INTO projects(id,name,repo,branch,token,rules,knowledge_bank,options,enabled) VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET name=excluded.name,repo=excluded.repo,branch=excluded.branch,token=excluded.token,rules=excluded.rules,knowledge_bank=excluded.knowledge_bank,options=excluded.options,enabled=excluded.enabled,last_check='{}'",(pid,name,repo,branch,token,rules,knowledge_bank,json.dumps(execution or {}),int(enabled)))
        return pid
    def check(self,pid):
        p=self.get(pid)
        try:
            with self.client(p) as c:
                self.api(c,"GET",f"/repos/{p['repo']}")
                sha=self.branch_sha(c,p["repo"],p["branch"])
            result={"ok":True,"message":"Repository and branch readable; write/PR permissions not proven","sha":sha[:12]}
        except Exception as exc:result={"ok":False,"message":project_error(exc)}
        result["time"]=int(time.time())
        with self.s.db(True) as c:
            c.execute("UPDATE projects SET last_check=? WHERE id=? AND repo=? AND branch=? AND token=?",(json.dumps(result),pid,p["repo"],p["branch"],p["token"]))
        return result
    def client(self,p):
        return httpx.Client(base_url="https://api.github.com",headers={"Authorization":"Bearer "+p["token"],"Accept":"application/vnd.github+json","X-GitHub-Api-Version":"2022-11-28"},timeout=20,follow_redirects=False)
    def api(self,c,method,path,**kwargs):
        r=c.request(method,path,**kwargs)
        if not r.is_success:raise ProjectError(f"GitHub {method} returned HTTP {r.status_code}")
        return r.json()
    def branch_sha(self,c,repo,branch):
        # The ordinary commits endpoint includes large, unnecessary diffs.
        # Resolve an exact Git ref, not a prefix-match list, then pin its SHA.
        ref=self.api(c,"GET",f"/repos/{repo}/git/ref/heads/{quote(branch,safe='/')}")
        if not isinstance(ref,dict) or ref.get("ref")!="refs/heads/"+branch:
            raise ProjectError("GitHub branch reference mismatch")
        obj=ref.get("object")
        if not isinstance(obj,dict) or obj.get("type")!="commit" or not isinstance(obj.get("sha"),str) or not GIT_SHA.fullmatch(obj["sha"]):
            raise ProjectError("Invalid GitHub commit reference")
        return obj["sha"]
    def draft_parent(self,task,p,c):
        if not task.get("parent_id"):return None
        with self.s.db() as conn:parent=self.s._task(conn,task["parent_id"])
        if parent["project_id"]!=task["project_id"] or parent["delivery_repo"]!=p["repo"] or parent["delivery_base"]!=p["branch"]:
            raise ProjectError("Project identity changed since delivery")
        match=re.fullmatch(r"https://github.com/"+re.escape(p["repo"])+r"/pull/([0-9]+)",parent["pr_url"],re.I)
        if not match or not parent["delivery_branch"].startswith("agent-hub/") or parent["delivery_branch"]==p["branch"] or not parent["delivery_commit"]:raise ProjectError("Previous draft not eligible for continuation")
        pr=self.api(c,"GET",f"/repos/{p['repo']}/pulls/{match[1]}")
        if pr.get("state")!="open" or not pr.get("draft") or pr.get("head",{}).get("ref")!=parent["delivery_branch"] or pr.get("head",{}).get("sha")!=parent["delivery_commit"] or pr.get("base",{}).get("ref")!=p["branch"] or (pr.get("head",{}).get("repo") or {}).get("full_name","").lower()!=p["repo"].lower():
            raise ProjectError("Draft PR changed, closed, merged, or marked ready; review before continuing")
        return parent
    def prepare(self,task,*,stream_archive=False):
        p=self.get(task["project_id"]); repo=p["repo"];branch=p["branch"]
        with self.client(p) as c:
            parent=self.draft_parent(task,p,c)
            if parent:branch=parent["delivery_branch"]
            sha=self.branch_sha(c,repo,branch)
            if parent and sha!=parent["delivery_commit"]:raise ProjectError("Draft head changed since delivery")
            commit=self.api(c,"GET",f"/repos/{repo}/git/commits/{sha}")
            if not isinstance(commit,dict) or commit.get("sha")!=sha:
                raise ProjectError("GitHub commit identity mismatch")
            tree=commit.get("tree",{}).get("sha") if isinstance(commit.get("tree"),dict) else None
            if not isinstance(tree,str) or not GIT_SHA.fullmatch(tree):raise ProjectError("Invalid GitHub tree identity")
            # GitHub issues a signed temporary codeload URL; never forward token to another host.
            r=c.get(f"/repos/{repo}/tarball/{sha}")
            if r.status_code not in (302,307):raise ProjectError(f"GitHub archive HTTP {r.status_code}")
            url=r.headers["location"]
            from urllib.parse import urlsplit
            u=urlsplit(url)
            if u.scheme!="https" or u.netloc!="codeload.github.com":raise ProjectError("Unexpected archive host")
            with httpx.stream("GET",url,timeout=20,follow_redirects=False) as ar:
                ar.raise_for_status()
                if stream_archive:
                    raw=bytearray()
                    for chunk in ar.iter_bytes(chunk_size=ARCHIVE_CHUNK):
                        if len(chunk)>MAX_TOTAL-len(raw):raise ProjectError("Repository archive exceeds 16 MiB")
                        raw.extend(chunk)
                    data=BytesBlob(raw)
                else:data=encode_archive(ar.iter_bytes(chunk_size=ARCHIVE_CHUNK))
        with self.s.db(True,kind='delivery') as conn:
            if self.s._lease(conn,task["id"],task["lease"],task["worker"])["cancel"]:
                raise ProjectError("Cancelled before dispatch")
            conn.execute("UPDATE tasks SET base_commit=? WHERE id=?",(sha,task["id"]))
            conn.execute("UPDATE tasks SET lease_until=strftime('%s','now')+90 WHERE id=?",(task["id"],))
        return {"repo":repo,"branch":branch,"sha":sha,"tree":tree,"rules":p["rules"],
                "archive":data,"knowledge_enabled":bool(p["knowledge_bank"])}
    def finish(self, task_id, lease, worker, changes, **result):
        """Reserve one publication, then store delivery and final state together."""
        check_files(result.get("artifacts") or {})
        with self.s.db(True,kind='delivery') as conn:
            task = self.s._lease(conn,task_id,lease,worker)
            if not task["cancel"]:
                conn.execute("UPDATE tasks SET status='publishing',lease_until=? WHERE id=?",
                             (now()+600,task_id))
                self.s._event(conn,"task.publishing",task_id,{})
        if task["cancel"]:
            return self.s.finish(task_id,lease,worker,"cancelled",**result)
        try:
            delivery = self._publish(task,changes,result.get("summary",""))
            status = "succeeded"
        except Exception as exc:
            delivery = {}
            status = "failed"
            result["error"] = "PR publication failed; inspect draft branch and Worker outbox before retry: "+project_error(exc)
        return self.s.finish(task_id,lease,worker,status,publication=delivery,**result)

    def _check_publication(self, task):
        # Never hold a SQLite write lock across a network request.
        with self.s.db() as conn:
            row=self.s._lease(conn,task["id"],task["lease"],task["worker"],("publishing",))
            if row["lease_until"]-now() <= 20:
                raise ProjectError("Too little time left on publication lease")

    def _publish(self,t,changes,summary):
        task_id=t["id"]
        if not t["project_id"] or not t["base_commit"]:raise ProjectError("Not a prepared project")
        limit=validate_git_change_limit(t.get("git_change_limit",LEGACY_GIT_CHANGES))
        if not isinstance(changes,list) or len(changes)>limit:raise ProjectError("Invalid change list")
        p=self.get(t["project_id"]);repo=p["repo"];base=t["base_commit"];branch="agent-hub/"+task_id
        def validate_changes():
            total=0;seen=set()
            for x in changes:
                name=safe_name(x["path"])
                if name in seen or protected_path(name):raise ProjectError("Protected or duplicate path: "+name)
                seen.add(name)
                if x.get("delete") is True:yield {"path":name,"mode":"100644","type":"blob","sha":None};continue
                encoded=x["base64"]
                if isinstance(encoded,WireBlob):
                    size=len(encoded)
                else:
                    if not isinstance(encoded,str) or len(encoded)>4*((MAX_FILE+2)//3):
                        raise ProjectError("Change size limit")
                    data=base64.b64decode(encoded,validate=True)
                    size=len(data)
                    # Preserve exact old noncanonical padding while retaining
                    # the original canonical string instead of a second copy.
                    canonical=base64.b64encode(data).decode("ascii")
                    if canonical!=encoded:encoded=canonical
                    del canonical,data
                total+=size
                if size>MAX_FILE or total>MAX_TOTAL:raise ProjectError("Change size limit")
                mode=x.get("mode","100644")
                if mode not in ("100644","100755"):raise ProjectError("Unsupported file mode")
                yield name,mode,encoded
        validated=list(validate_changes())
        if not validated and not t["parent_id"]:return {}
        with self.client(p) as c:
            parent=self.draft_parent(t,p,c)
            if parent:
                branch=parent["delivery_branch"]
                if parent["delivery_commit"]!=base:raise ProjectError("Draft baseline changed")
            if not validated:
                pr={"html_url":parent["pr_url"]};sha=base
            else:
                commit=self.api(c,"GET",f"/repos/{repo}/git/commits/{base}");tree=[]
                for x in validated:
                    if isinstance(x,dict):tree.append(x);continue
                    name,mode,encoded=x
                    path=f"/repos/{repo}/git/blobs"
                    if isinstance(encoded,WireBlob):
                        # Validate again before the external side effect, then
                        # stream the GitHub JSON B64 body with exact length.
                        h=hashlib.sha256();size=0
                        for data in encoded.chunks():h.update(data);size+=len(data)
                        if size!=len(encoded) or h.hexdigest()!=encoded.sha256:
                            raise ProjectError("Result spool bytes changed")
                        prefix=b'{"content":';suffix=b',"encoding":"base64"}'
                        def payload(value=encoded):
                            yield prefix
                            yield from canonical_parts(value)
                            yield suffix
                        length=len(prefix)+2+4*((size+2)//3)+len(suffix)
                        blob=self.api(c,"POST",path,content=payload(),headers={
                            "Content-Type":"application/json","Content-Length":str(length)})
                    else:
                        blob=self.api(c,"POST",path,json={"content":encoded,"encoding":"base64"})
                    tree.append({"path":name,"mode":mode,"type":"blob","sha":blob["sha"]})
                    del encoded
                tree_sha=self.api(c,"POST",f"/repos/{repo}/git/trees",json={"base_tree":commit["tree"]["sha"],"tree":tree})["sha"]
                sha=self.api(c,"POST",f"/repos/{repo}/git/commits",json={"message":"Agent Hub: "+t["title"][:100],"tree":tree_sha,"parents":[base]})["sha"]
                if parent:
                    self.draft_parent(t,p,c)
                    # Reading the draft can consume the remaining lease.
                    self._check_publication(t)
                    self.api(c,"PATCH",f"/repos/{repo}/git/refs/heads/{quote(branch,safe='/')}",json={"sha":sha,"force":False})
                    pr={"html_url":parent["pr_url"]}
                else:
                    self._check_publication(t)
                    self.api(c,"POST",f"/repos/{repo}/git/refs",json={"ref":"refs/heads/"+branch,"sha":sha})
                    self._check_publication(t)
                    pr=self.api(c,"POST",f"/repos/{repo}/pulls",json={"title":"Agent Hub: "+t["title"][:100],"head":branch,"base":p["branch"],
                        "draft":True,"body":"Automated WorkBuddy draft; review required.\n\n"+summary[:5000]})
        return {"pr_url":pr["html_url"],"repo":repo,"branch":branch,"commit":sha,"base":p["branch"]}
