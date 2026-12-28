"""Project registry and GitHub Git Data API. No repository credential reaches workers."""
import base64,json,re
from urllib.parse import quote
import httpx
from .store import safe_name,uid,MAX_TOTAL,MAX_FILES,MAX_FILE
from .options import options
import time

REPO=re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
BRANCH=re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,100}$")
def valid_branch(s):
    return bool(BRANCH.fullmatch(s) and ".." not in s and "//" not in s and not s.endswith(("/",".",".lock")))
def protected_path(name):
    parts=name.lower().split("/")
    return any(p in (".git",".gitmodules",".gitconfig",".ssh",".npmrc",".pypirc") or p==".env" or p.startswith(".env.") and p not in (".env.example",".env.sample") for p in parts) or name.lower() in (".github",".github/workflows") or name.lower().startswith(".github/workflows/")
class Projects:
    def __init__(self,store):self.s=store
    def list(self):
        with self.s.db() as c:return [{**dict(r),"options":json.loads(r["options"]),"last_check":json.loads(r["last_check"])} for r in c.execute("SELECT id,name,repo,branch,rules,knowledge_bank,options,enabled,last_check FROM projects ORDER BY name")]
    def get(self,pid):
        with self.s.db() as c:
            r=c.execute("SELECT * FROM projects WHERE id=?",(pid,)).fetchone()
            if not r:raise ValueError("Unknown project")
            return dict(r)
    def save(self,name,repo,branch,token,rules="",knowledge_bank="",pid=None,execution=None,enabled=True):
        if not REPO.fullmatch(repo) or not valid_branch(branch):raise ValueError("Invalid repo or branch")
        if not name.strip() or len(name)>100 or len(rules)>12000:raise ValueError("Invalid name or rules")
        if knowledge_bank and (knowledge_bank.lower()=="personal" or not re.fullmatch(r"[\w.-]{1,100}",knowledge_bank)):raise ValueError("Personal memory is forbidden")
        if pid:
            old=self.get(pid)
            if old["repo"]!=repo or old["branch"]!=branch:
                raise ValueError("Create a new project for a different repository or base branch")
        pid=pid or uid()
        if not token and pid:
            try:token=self.get(pid)["token"]
            except ValueError:pass
        if len(token)>500 or not token:raise ValueError("Project token required")
        with self.s.db(True) as c:
            options(self.s.settings(c),execution or {})
            if c.execute("SELECT 1 FROM tasks WHERE project_id=? AND status IN ('queued','running','publishing')",(pid,)).fetchone():raise ValueError("Project has active tasks")
            c.execute("INSERT INTO projects(id,name,repo,branch,token,rules,knowledge_bank,options,enabled) VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET name=excluded.name,repo=excluded.repo,branch=excluded.branch,token=excluded.token,rules=excluded.rules,knowledge_bank=excluded.knowledge_bank,options=excluded.options,enabled=excluded.enabled,last_check='{}'",(pid,name,repo,branch,token,rules,knowledge_bank,json.dumps(execution or {}),int(enabled)))
        return pid
    def check(self,pid):
        p=self.get(pid)
        try:
            with self.client(p) as c:
                self.api(c,"GET",f"/repos/{p['repo']}")
                commit=self.api(c,"GET",f"/repos/{p['repo']}/commits/{quote(p['branch'],safe='')}")
            result={"ok":True,"message":"Repository and branch readable; write/PR permissions not proven","sha":commit["sha"][:12]}
        except Exception as exc:result={"ok":False,"message":str(exc)[:200]}
        result["time"]=int(time.time())
        with self.s.db(True) as c:
            c.execute("UPDATE projects SET last_check=? WHERE id=? AND repo=? AND branch=? AND token=?",(json.dumps(result),pid,p["repo"],p["branch"],p["token"]))
        return result
    def client(self,p):
        return httpx.Client(base_url="https://api.github.com",headers={"Authorization":"Bearer "+p["token"],"Accept":"application/vnd.github+json","X-GitHub-Api-Version":"2022-11-28"},timeout=20,follow_redirects=False)
    def api(self,c,method,path,**kwargs):
        r=c.request(method,path,**kwargs)
        if not r.is_success:raise RuntimeError(f"GitHub {method} returned HTTP {r.status_code}")
        return r.json()
    def draft_parent(self,task,p,c):
        if not task.get("parent_id"):return None
        with self.s.db() as conn:parent=self.s._task(conn,task["parent_id"])
        if parent["project_id"]!=task["project_id"] or parent["delivery_repo"]!=p["repo"] or parent["delivery_base"]!=p["branch"]:
            raise ValueError("Project identity changed since delivery")
        match=re.fullmatch(r"https://github.com/"+re.escape(p["repo"])+r"/pull/([0-9]+)",parent["pr_url"],re.I)
        if not match or not parent["delivery_branch"] or not parent["delivery_commit"]:raise ValueError("Previous draft not eligible for continuation")
        pr=self.api(c,"GET",f"/repos/{p['repo']}/pulls/{match[1]}")
        if pr.get("state")!="open" or not pr.get("draft") or pr.get("head",{}).get("ref")!=parent["delivery_branch"] or pr.get("head",{}).get("sha")!=parent["delivery_commit"] or pr.get("base",{}).get("ref")!=p["branch"] or (pr.get("head",{}).get("repo") or {}).get("full_name","").lower()!=p["repo"].lower():
            raise ValueError("Draft PR changed, closed, merged, or marked ready; review before continuing")
        return parent
    def prepare(self,task):
        p=self.get(task["project_id"]); repo=p["repo"];branch=p["branch"]
        with self.client(p) as c:
            parent=self.draft_parent(task,p,c)
            if parent:branch=parent["delivery_branch"]
            commit=self.api(c,"GET",f"/repos/{repo}/commits/{quote(branch,safe='')}")
            if parent and commit["sha"]!=parent["delivery_commit"]:raise ValueError("Draft head changed since delivery")
            sha=commit["sha"];tree=commit["commit"]["tree"]["sha"]
            # GitHub issues a signed temporary codeload URL; never forward token to another host.
            r=c.get(f"/repos/{repo}/tarball/{sha}")
            if r.status_code not in (302,307):raise RuntimeError(f"GitHub archive HTTP {r.status_code}")
            url=r.headers["location"]
            from urllib.parse import urlsplit
            u=urlsplit(url)
            if u.scheme!="https" or u.hostname!="codeload.github.com":raise RuntimeError("Unexpected archive host")
            data=bytearray()
            with httpx.stream("GET",url,timeout=20,follow_redirects=False) as ar:
                ar.raise_for_status()
                for chunk in ar.iter_bytes():
                    data.extend(chunk)
                    if len(data)>MAX_TOTAL:raise ValueError("Repository archive exceeds 16 MiB")
        with self.s.db(True) as conn:
            self.s._lease(conn,task["id"],task["lease"],task["worker"])
            conn.execute("UPDATE tasks SET base_commit=? WHERE id=?",(sha,task["id"]))
            conn.execute("UPDATE tasks SET lease_until=strftime('%s','now')+90 WHERE id=?",(task["id"],))
        return {"repo":repo,"branch":branch,"sha":sha,"tree":tree,"rules":p["rules"],
                "archive":base64.b64encode(data).decode(),"knowledge_enabled":bool(p["knowledge_bank"])}
    def publish(self,task_id,lease,worker,changes,summary):
        with self.s.db(True) as c:
            t=self.s._lease(c,task_id,lease,worker)
            if t["cancel"]:return ""
            if not t["project_id"] or not t["base_commit"]:raise ValueError("Not a prepared project")
            if len(changes)>MAX_FILES:raise ValueError("Too many changed files")
            c.execute("UPDATE tasks SET status='publishing',lease_until=strftime('%s','now')+600 WHERE id=?",(task_id,))
        p=self.get(t["project_id"]);repo=p["repo"];base=t["base_commit"];branch="agent-hub/"+task_id
        def validate_changes():
            total=0;seen=set()
            for x in changes:
                name=safe_name(x["path"])
                if name in seen or protected_path(name):raise ValueError("Protected or duplicate path: "+name)
                seen.add(name)
                if x.get("delete") is True:yield {"path":name,"mode":"100644","type":"blob","sha":None};continue
                data=base64.b64decode(x["base64"],validate=True);total+=len(data)
                if len(data)>MAX_FILE or total>MAX_TOTAL:raise ValueError("Change size limit")
                mode=x.get("mode","100644")
                if mode not in ("100644","100755"):raise ValueError("Unsupported file mode")
                yield name,mode,data
        try:
            validated=list(validate_changes())
            if not validated and not t["parent_id"]:return ""
            with self.client(p) as c:
                parent=self.draft_parent(t,p,c)
                if parent:
                    branch=parent["delivery_branch"]
                    if parent["delivery_commit"]!=base:raise ValueError("Draft baseline changed")
                if not validated:
                    pr={"html_url":parent["pr_url"]};sha=base
                else:
                    commit=self.api(c,"GET",f"/repos/{repo}/git/commits/{base}");tree=[]
                    for x in validated:
                        if isinstance(x,dict):tree.append(x);continue
                        name,mode,data=x
                        blob=self.api(c,"POST",f"/repos/{repo}/git/blobs",json={"content":base64.b64encode(data).decode(),"encoding":"base64"})
                        tree.append({"path":name,"mode":mode,"type":"blob","sha":blob["sha"]})
                    tree_sha=self.api(c,"POST",f"/repos/{repo}/git/trees",json={"base_tree":commit["tree"]["sha"],"tree":tree})["sha"]
                    sha=self.api(c,"POST",f"/repos/{repo}/git/commits",json={"message":"Agent Hub: "+t["title"][:100],"tree":tree_sha,"parents":[base]})["sha"]
                    if parent:
                        self.draft_parent(t,p,c)
                        self.api(c,"PATCH",f"/repos/{repo}/git/refs/heads/{quote(branch,safe='/')}",json={"sha":sha,"force":False})
                        pr={"html_url":parent["pr_url"]}
                    else:
                        self.api(c,"POST",f"/repos/{repo}/git/refs",json={"ref":"refs/heads/"+branch,"sha":sha})
                        pr=self.api(c,"POST",f"/repos/{repo}/pulls",json={"title":"Agent Hub: "+t["title"][:100],"head":branch,"base":p["branch"],
                            "draft":True,"body":"Automated WorkBuddy draft; review required.\n\n"+summary[:5000]})
            with self.s.db(True) as conn:conn.execute("UPDATE tasks SET pr_url=?,delivery_repo=?,delivery_branch=?,delivery_commit=?,delivery_base=? WHERE id=? AND lease=?",(pr["html_url"],repo,branch,sha,p["branch"],task_id,lease))
            return pr["html_url"]
        finally:
            with self.s.db(True) as conn:conn.execute("UPDATE tasks SET status='running',lease_until=strftime('%s','now')+90 WHERE id=? AND lease=? AND status='publishing'",(task_id,lease))
