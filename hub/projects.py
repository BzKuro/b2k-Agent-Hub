"""Project registry and GitHub Git Data API. No repository credential reaches workers."""
import base64,json,re
from urllib.parse import quote
import httpx
from .store import safe_name,uid,MAX_TOTAL,MAX_FILES,MAX_FILE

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
        with self.s.db() as c:return [dict(r) for r in c.execute("SELECT id,name,repo,branch,rules,knowledge_bank FROM projects ORDER BY name")]
    def get(self,pid):
        with self.s.db() as c:
            r=c.execute("SELECT * FROM projects WHERE id=?",(pid,)).fetchone()
            if not r:raise ValueError("Unknown project")
            return dict(r)
    def save(self,name,repo,branch,token,rules="",knowledge_bank="",pid=None):
        if not REPO.fullmatch(repo) or not valid_branch(branch):raise ValueError("Invalid repo or branch")
        if not name.strip() or len(name)>100 or len(rules)>12000:raise ValueError("Invalid name or rules")
        if knowledge_bank and (knowledge_bank.lower()=="personal" or not re.fullmatch(r"[\w.-]{1,100}",knowledge_bank)):raise ValueError("Personal memory is forbidden")
        pid=pid or uid()
        if not token and pid:
            try:token=self.get(pid)["token"]
            except ValueError:pass
        if len(token)>500 or not token:raise ValueError("Project token required")
        with self.s.db(True) as c:
            if c.execute("SELECT 1 FROM tasks WHERE project_id=? AND status IN ('queued','running','publishing')",(pid,)).fetchone():raise ValueError("Project has active tasks")
            c.execute("INSERT OR REPLACE INTO projects VALUES(?,?,?,?,?,?,?)",(pid,name,repo,branch,token,rules,knowledge_bank))
        return pid
    def client(self,p):
        return httpx.Client(base_url="https://api.github.com",headers={"Authorization":"Bearer "+p["token"],"Accept":"application/vnd.github+json","X-GitHub-Api-Version":"2022-11-28"},timeout=20,follow_redirects=False)
    def api(self,c,method,path,**kwargs):
        r=c.request(method,path,**kwargs)
        if not r.is_success:raise RuntimeError(f"GitHub {method} returned HTTP {r.status_code}")
        return r.json()
    def prepare(self,task):
        p=self.get(task["project_id"]); repo=p["repo"];branch=p["branch"]
        with self.client(p) as c:
            commit=self.api(c,"GET",f"/repos/{repo}/commits/{quote(branch,safe='')}")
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
            if not validated:return ""
            with self.client(p) as c:
                commit=self.api(c,"GET",f"/repos/{repo}/git/commits/{base}");tree=[]
                for x in validated:
                    if isinstance(x,dict):tree.append(x);continue
                    name,mode,data=x
                    blob=self.api(c,"POST",f"/repos/{repo}/git/blobs",json={"content":base64.b64encode(data).decode(),"encoding":"base64"})
                    tree.append({"path":name,"mode":mode,"type":"blob","sha":blob["sha"]})
                tree_sha=self.api(c,"POST",f"/repos/{repo}/git/trees",json={"base_tree":commit["tree"]["sha"],"tree":tree})["sha"]
                sha=self.api(c,"POST",f"/repos/{repo}/git/commits",json={"message":"Agent Hub: "+t["title"][:100],"tree":tree_sha,"parents":[base]})["sha"]
                self.api(c,"POST",f"/repos/{repo}/git/refs",json={"ref":"refs/heads/"+branch,"sha":sha})
                pr=self.api(c,"POST",f"/repos/{repo}/pulls",json={"title":"Agent Hub: "+t["title"][:100],"head":branch,"base":p["branch"],
                    "draft":True,"body":"Automated WorkBuddy draft; review required.\n\n"+summary[:5000]})
            with self.s.db(True) as conn:conn.execute("UPDATE tasks SET pr_url=? WHERE id=? AND lease=?",(pr["html_url"],task_id,lease))
            return pr["html_url"]
        finally:
            with self.s.db(True) as conn:conn.execute("UPDATE tasks SET status='running',lease_until=strftime('%s','now')+90 WHERE id=? AND lease=? AND status='publishing'",(task_id,lease))
