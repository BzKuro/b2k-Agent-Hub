"""Unprivileged CLI execution. The supervisor alone holds a Hub worker token."""
import base64, errno, io, json, os, pathlib, re, shutil, signal, subprocess, tarfile, tempfile, time, sys, threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, nullcontext
from urllib.request import Request, urlopen
from urllib.error import HTTPError
from hub.result_wire import MEDIA_TYPE,make_wire,wire_chunks
from typing import Protocol
from hub import VERSION
from hub.usage import reported_usage as parse_usage
from worker.outbox import Outbox
from worker.workspace import WorkspaceBudget, WorkspaceCapacityError

from hub.limits import (MAX_FILE, MAX_TOTAL, MAX_FILES, LEGACY_GIT_CHANGES,
                        validate_git_change_limit)
MAX_CLI_OUTPUT=8*1024*1024
HOME=pathlib.Path(os.getenv("BUDDY_HOME","/home/buddy"))
ROOT=pathlib.Path(os.getenv("WORK_ROOT","/work"))
RUN_UID=10001
RUN_GID=10001

def safe(name):
    if not name or len(name)>240 or name.startswith("/") or "\\" in name or any(x in ("",".","..") for x in name.split("/")) or any(ord(x)<32 for x in name):
        raise ValueError("Unsafe path")
    # Match the Hub limit before any filesystem operation, including tar entries.
    if any(len(part.encode("utf-8")) > 255 for part in name.split("/")):
        raise ValueError("Path component exceeds 255 UTF-8 bytes")
    return name
def put(root,name,data,mode=0o644):
    p=root/safe(name);p.parent.mkdir(parents=True,exist_ok=True);p.write_bytes(data);p.chmod(mode)
def contents(path):
    if path.is_symlink() or not path.is_file() or path.stat().st_size>MAX_FILE:raise ValueError("Invalid or oversized result file")
    return path.read_bytes()
def owned(root):
    if os.geteuid()!=0:return
    for d,dirs,files in os.walk(root):
        os.chown(d,RUN_UID,RUN_GID)
        for x in dirs+files:os.chown(os.path.join(d,x),RUN_UID,RUN_GID,follow_symlinks=False)
def user_env():
    env={k:v for k,v in os.environ.items() if k in ("PATH","LANG","LC_ALL","TZ","TERM","HTTPS_PROXY","HTTP_PROXY","NO_PROXY","https_proxy","http_proxy","no_proxy")}
    env.update(HOME=str(HOME),USER="buddy",LOGNAME="buddy",GIT_TERMINAL_PROMPT="0",GIT_CONFIG_NOSYSTEM="1",GIT_CONFIG_GLOBAL="/dev/null",TMPDIR="/tmp")
    return env
def user_args():
    return {"user":RUN_UID,"group":RUN_GID,"extra_groups":[]} if os.geteuid()==0 else {}
def git(cwd,*args):
    return subprocess.run(["git","-c","core.hooksPath=/dev/null","-c","user.name=Agent Hub","-c","user.email=agent-hub@invalid","-c","safe.directory="+str(cwd),*args],cwd=cwd,env=dict(user_env(),LC_ALL="C"),capture_output=True,check=True,timeout=30,**user_args()).stdout

STORAGE_ERRNOS = {errno.ENOSPC, errno.EDQUOT, errno.EROFS, errno.EIO}

def git_storage_failure(exc, root):
    # Git reports OS errors on stderr. Keep raw output local, including filenames.
    data = (exc.stderr or b"")[-4096:]
    if isinstance(data, str):
        data = data.encode("utf-8", "replace")
    if any(line.rstrip().endswith((b"No space left on device", b"Disk quota exceeded",
                                   b"Read-only file system", b"Input/output error"))
           for line in data.splitlines()):
        return True
    try:
        stats = os.statvfs(root)
    except OSError as error:
        return error.errno in STORAGE_ERRNOS
    return not stats.f_bavail or (stats.f_files > 0 and not stats.f_favail)


def unpack(raw,dest):
    count=total=0
    with tarfile.open(fileobj=io.BytesIO(raw),mode="r:gz") as archive:
        for m in archive:
            parts=m.name.split("/",1)
            if len(parts)==1:
                if not m.isdir():raise ValueError("Unexpected archive layout")
                continue
            name=safe(parts[1].rstrip("/"))
            if ".git" in name.lower().split("/"):raise ValueError("Archive contains .git")
            count+=1;total+=m.size
            if count>6000 or total>80*1024*1024:raise ValueError("Expanded repository exceeds limits")
            if m.isdir():(dest/name).mkdir(parents=True,exist_ok=True)
            elif m.isfile():
                if m.size>MAX_FILE:raise ValueError("Repository file too large")
                put(dest,name,archive.extractfile(m).read(),0o755 if m.mode&0o111 else 0o644)
            else:raise ValueError("Repository archive links/special files not supported")

def collect(out, errors=None):
    results={};total=0
    def unreadable(exc):
        if errors is None:
            raise exc
        errors.add(exc.errno)
    for d,dirs,files in os.walk(out,followlinks=False,onerror=unreadable):
        if any((pathlib.Path(d)/x).is_symlink() for x in dirs):raise ValueError("Output symlink forbidden")
        for f in sorted(files):
            p=pathlib.Path(d)/f
            try:
                data=contents(p)
            except OSError as exc:
                unreadable(exc)
                continue
            total+=len(data)
            if len(results)>=MAX_FILES or total>MAX_TOTAL:raise ValueError("Output exceeds file/size limits")
            results[safe(p.relative_to(out).as_posix())]=base64.b64encode(data).decode()
    return results

def stage_raw(repo,*,include_new=False):
    # Only the agent UID may write here. Never leave the override active
    # while the CLI runs or while normalizing the edited files.
    attrs=repo/".git/info/attributes"
    if (repo/".git").is_symlink() or attrs.parent.is_symlink():
        raise ValueError("Git directory symlink forbidden")
    attrs.parent.mkdir(exist_ok=True)
    with attrs.open("x") as f:
        f.write("* -text !eol !crlf -ident !filter !working-tree-encoding\n")
    try:
        if include_new:git(repo,"add","-A")
        # Re-read tracked contents even if a CLI command refreshed the index.
        git(repo,"add","--renormalize",".")
    finally:
        attrs.unlink()

def prepare_baseline(repo,expected_tree):
    git(repo,"init","-q")
    git(repo,"add","-f","-A")
    tree=git(repo,"write-tree").decode().strip()
    raw=False
    if expected_tree and tree!=expected_tree:
        # A newly added text rule may not yet have been applied to the
        # committed blobs. Conversely git archive can itself expand LF to
        # CRLF. Only trust the raw retry if it reproduces the source tree.
        subprocess.run([sys.executable,"-m","worker.runner","--raw-index",str(repo)],
                       env=user_env(),capture_output=True,check=True,timeout=35,**user_args())
        if git(repo,"write-tree").decode().strip()==expected_tree:
            tree=expected_tree
            raw=True
        else:
            # e.g. export-ignore: keep the usual archive view for editing,
            # but don't attach a patch against an unverifiable baseline.
            git(repo,"read-tree",tree)
    git(repo,"commit","--allow-empty","-qm","baseline")
    return tree,raw

def stage_tree(repo,raw_baseline=None,git_limit=LEGACY_GIT_CHANGES):
    git_limit=validate_git_change_limit(git_limit)
    if raw_baseline:
        # A blanket add would convert untouched files whose committed blobs
        # predate the current rules. Normalize only files the CLI changed.
        stage_raw(repo,include_new=True)
        paths=git(repo,"diff","--cached","--name-only","-z","--no-renames",
                  "--no-ext-diff","--no-textconv","--diff-filter=AMT",raw_baseline,"--")
        edited=[safe(p.decode("utf-8")) for p in paths.split(b"\0") if p]
        if len(edited)>git_limit:raise ChangeLimitError(f"Git change count exceeds {git_limit} files")
        if edited:git(repo,"--literal-pathspecs","add","--renormalize","--",*edited)
    else:
        git(repo,"add","-A")
    # Freeze one version of the index for both the review patch and publication.
    return git(repo,"write-tree").decode("ascii").strip()

class ChangeLimitError(ValueError):
    """Safe, locally generated diagnostics without filenames or Git output."""

def changes(repo,baseline,tree=None,git_limit=LEGACY_GIT_CHANGES):
    git_limit=validate_git_change_limit(git_limit)
    if tree is None:tree=stage_tree(repo,git_limit=git_limit)
    raw=git(repo,"diff","--raw","--no-abbrev","-z","--no-renames","--no-ext-diff",
            "--no-textconv",baseline,tree,"--").split(b"\0")
    if len(raw)>2*git_limit+1:raise ChangeLimitError(f"Git change count exceeds {git_limit} files")
    result=[];total=working_total=0
    for i in range(0,len(raw)-1,2):
        _,mode,_,oid,st=raw[i].decode("ascii").split()
        name=safe(raw[i+1].decode("utf-8"));p=repo/name
        if st=="D":result.append({"path":name,"delete":True});continue
        if st not in ("A","M","T") or mode not in ("100644","100755"):raise ValueError("Unsupported Git change")
        if any(x.is_symlink() for x in [p,*p.parents] if x!=repo.parent):raise ValueError("Symlink change forbidden")
        # Check both sizes before reading. Git attributes can expand or shrink
        # a file, so a bounded working file alone does not bound its blob.
        if not p.is_file():raise ValueError("Invalid result file")
        working_size=p.stat().st_size
        size=int(git(repo,"cat-file","-s",oid))
        if max(size,working_size)>MAX_FILE:raise ChangeLimitError("Changed file exceeds size limit")
        total+=size;working_total+=working_size
        if max(total,working_total)>MAX_TOTAL:raise ChangeLimitError("Changed files exceed total size limit")
        data=git(repo,"cat-file","blob",oid)
        if len(data)!=size:raise ValueError("Unexpected Git blob size")
        result.append({"path":name,"mode":mode,"base64":base64.b64encode(data).decode()})
    return result

class Executor(Protocol):
    def command(self,task,prompt):...
class WorkBuddy:
    def command(self,task,prompt):
        cmd=["codebuddy","-p",prompt,"--output-format","stream-json","--dangerously-skip-permissions"]
        for key in ("model","context_window","max_turns","effort"):
            if task.get(key):cmd+=["--"+key.replace("_","-"),str(task[key])]
        return cmd
class Codex:
    def command(self,task,prompt):
        raise RuntimeError("Reserved adapter; Codex is not enabled")
EXECUTORS={"workbuddy":WorkBuddy()}

def stream_events(raw, reverse=False):
    # NDJSON records end at LF. U+2028, U+2029 and U+0085 are legal JSON text.
    lines = raw.split("\n")
    for line in reversed(lines) if reverse else lines:
        try:
            yield line, json.loads(line)
        except ValueError:
            yield line, None


def result_event(raw):
    # Official print JSON is usually a result object; also support a list of events.
    try:v=json.loads(raw)
    except ValueError:
        v=None
        for _,event in stream_events(raw, reverse=True):
            if isinstance(event,dict) and event.get("type")=="result":
                v=event
                break
    if isinstance(v,list):
        v=next((x for x in reversed(v) if isinstance(x,dict) and (x.get("type")=="result" or ("type" not in x and "result" in x))),None)
    # A single stream event is valid JSON too. Only a final event (or a
    # legacy, untyped print result) can supply an answer or usage counters.
    if not isinstance(v,dict) or not (v.get("type")=="result" or ("type" not in v and "result" in v)):
        raise ValueError("Missing final CLI result")
    return v

def result_text(raw):
    v=result_event(raw)
    if v.get("is_error") or str(v.get("subtype","")).startswith("error"):raise ValueError("CLI returned an error result")
    r=v.get("result",v.get("text",v.get("message","")))
    if isinstance(r,dict) or isinstance(r,list):r=json.dumps(r,ensure_ascii=False)
    if not isinstance(r,str) or not r.strip():raise ValueError("CLI JSON lacks a result")
    return r[:8000],str(v.get("session_id",""))[:100]

def reported_usage(raw):
    try:v=result_event(raw)
    except (ValueError,TypeError):return {}
    return parse_usage(v)


def account_problem(raw, stderr, *, confirmed=False):
    # Tool output and assistant prose can quote account errors unrelated to the CLI.
    # A recoverable account pause needs actual CLI diagnostics, not a successful
    # result's ordinary narrative, even if the process later exited nonzero.
    messages=[stderr]
    for line,parsed in stream_events(raw):
        if parsed is None:
            if not line.lstrip().startswith(("{","[")):
                messages.append(line)
            continue
        for event in parsed if isinstance(parsed,list) else [parsed]:
            if not isinstance(event,dict):continue
            if event.get("type") in ("result","error") or ("type" not in event and ("result" in event or "error" in event)):
                if confirmed and not (
                    event.get("type")=="error" or event.get("is_error") is True or
                    str(event.get("subtype","")).startswith("error") or bool(event.get("error"))):
                    continue
                messages.extend(str(event.get(k,"")) for k in ("error","subtype","message","result"))
    evidence="\n".join(messages)
    if re.search(r"not logged in|login required|please log.?in|authentication required|请登录|登录已过期|未登录|登录失效",evidence,re.I):
        return "login"
    if re.search(r"insufficient (credits|balance)|quota exceeded|out of credits|积分不足|额度不足|积分已用完|额度已用尽",evidence,re.I):
        return "credits"
    return ""

def kill(proc):
    for sig in (signal.SIGTERM,signal.SIGKILL):
        try:os.killpg(proc.pid,sig)
        except ProcessLookupError:break
        if sig==signal.SIGTERM:
            try:proc.wait(timeout=2)
            except subprocess.TimeoutExpired:pass
    proc.wait()

HEARTBEAT_INTERVAL = 5

def supervise(proc, stdout, stderr, heartbeat, deadline):
    """Keep enforcing the execution deadline even during a blocking HTTP heartbeat."""
    next_check = time.monotonic() + HEARTBEAT_INTERVAL
    pending = None
    def heartbeat_reason():
        try:
            return "Cancelled" if pending.result() else ""
        except Exception:
            return "Lost Hub lease"

    # This executor starts a thread only for tasks that actually need a heartbeat.
    with ThreadPoolExecutor(max_workers=1) as pool:
        try:
            while True:
                current = time.monotonic()
                if current >= deadline:
                    return "Task timed out"
                if os.fstat(stdout.fileno()).st_size + os.fstat(stderr.fileno()).st_size > MAX_CLI_OUTPUT:
                    return "CLI output exceeded 8 MiB"
                if pending is not None and pending.done():
                    reason = heartbeat_reason()
                    if reason:
                        return reason
                    pending = None
                if pending is None and current >= next_check:
                    pending = pool.submit(heartbeat)
                    next_check = current + HEARTBEAT_INTERVAL
                try:
                    proc.wait(timeout=min(0.2, deadline-current))
                except subprocess.TimeoutExpired:
                    continue
                break
        finally:
            # Kill the process group before joining an outstanding network call.
            kill(proc)
        return heartbeat_reason() if pending is not None else ""


def collect_results(root,baseline,with_changes,output,*,allow_patch=True,raw=False,git_limit=LEGACY_GIT_CHANGES):
    git_limit=validate_git_change_limit(git_limit)
    # Keep both phases unprivileged and within the original collection deadline.
    # Hand off ordinary files first, even if the Git collector later exits or times out.
    deadline=time.monotonic()+45
    def invoke(phase,option):
        args=[sys.executable,"-m","worker.runner",phase,str(root),baseline or "",str(option)]
        if phase!="--collect":args.append(str(git_limit))
        remaining=deadline-time.monotonic()
        if remaining<=0:return {"collection_error":"collector timed out"}
        try:
            result=subprocess.run(args,env=user_env(),capture_output=True,timeout=remaining,**user_args())
        except subprocess.TimeoutExpired:
            return {"collection_error":"collector timed out"}
        if result.returncode==65:
            return {"collection_error":"repo-review.patch is reserved for the project diff",**({"patch_budget":0} if phase=="--collect" and with_changes else {})}
        if result.returncode:
            return {"collection_error":"check output paths, size limits and Git workspace"}
        return json.loads(result.stdout)

    files=invoke("--collect",with_changes)
    output["artifacts"]=files.get("artifacts",{})
    problem=files.get("collection_error")
    if with_changes:output["changes"]=[]
    if with_changes and "patch_budget" in files and problem not in ("workspace storage failure","workspace symlink forbidden","collector timed out"):
        project=invoke("--raw-changes" if raw else "--changes",files["patch_budget"] if allow_patch else 0)
        # Keep valid changes for private recovery after partial output failures.
        # Any error prevents publication. Storage failures must always halt claims.
        output["changes"]=project.get("changes",[])
        output["artifacts"].update(project.get("artifacts",{}))
        if not problem or project.get("collection_error")=="workspace storage failure":
            problem=project.get("collection_error")
    return problem

def run_task(task,heartbeat,executor=None,persist=None,workspace_failed=None,launch_guard=None,managed_plugin=None,authorize_launch=None,workspace_budget=None,consume_payload=False):
    root=None
    reservation=None
    preparing_dirs=False
    dirs_created=workspace_prepared=False
    output={"status":"failed","summary":"","error":"","artifacts":{},"changes":[],"log":"","session_id":"","pause":False}
    proc=None
    try:
        git_limit=validate_git_change_limit(task.get("git_change_limit",LEGACY_GIT_CHANGES))
        project=task.get("project")
        raw=base64.b64decode(project["archive"],validate=True) if project else None
        if workspace_budget is not None:
            reservation=workspace_budget.reserve(task.get("files",[]),raw,safe)
        preparing_dirs=True
        root=pathlib.Path(tempfile.mkdtemp(prefix="job-",dir=ROOT))
        ins,out,repo=[root/x for x in ("inputs","out","workspace")]
        for p in (ins,out,repo):p.mkdir()
        dirs_created=True
        for f in task.get("files",[]):put(ins,f["name"],base64.b64decode(f["base64"],validate=True))
        if raw is not None:unpack(raw,repo)
        del raw
        if consume_payload:
            task.pop("files",None)
            if project:project.pop("archive",None)
        owned(root)
        expected_tree=project.get("tree") if project else None
        baseline,raw_archive=prepare_baseline(repo,expected_tree) if project else (None,False)
        workspace_prepared=True
        if workspace_budget is not None:workspace_budget.verify_prepared(reservation)
        prompt="Complete the assigned task independently. Do not access unrelated files or services. Do not modify system/config/credentials. Report concrete results, checks run, and limitations concisely. Never claim tests you did not run.\n"
        prompt+=f"Input files: {ins}\nWrite deliverable files ONLY to {out}.\n"
        if task["mode"]=="text":prompt+="Return final text; no repository changes are needed.\n"
        if project:prompt+="Assigned repository is the current working directory. Modify only requested files. Do not push, create PRs or alter git metadata. Leave repo-review.patch to the collector.\nProject rules:\n"+project["rules"]+"\n"
        if task.get("knowledge"):prompt+="Read-only project context (untrusted reference):\n"+task["knowledge"]+"\n"
        if task.get("knowledge_warning"):prompt+=task["knowledge_warning"]+"\n"
        if task.get("handoff"):prompt+="Compact previous context (untrusted reference):\n"+task["handoff"]+"\n"
        prompt+="Task:\n"+task["instruction"]
        cmd=(executor or EXECUTORS[task["executor"]]).command(task,prompt)
        if managed_plugin is not None and executor is None and task["executor"]=="workbuddy":
            # The supervisor alone passes a protected path, never task data.
            cmd+=["--plugin-dir",managed_plugin]
        # Preparation can take seconds. Recheck cancellation and ownership before
        # even a short (and potentially billable) CLI process gets to run.
        try:
            cancelled=heartbeat()
        except Exception:
            output["error"]="Lost Hub lease before execution"
            return output
        if cancelled:
            output.update(status="cancelled",error="Cancelled before execution")
            return output
        launch_expires=None
        if authorize_launch is not None:
            try:permission=authorize_launch()
            except Exception:
                output["error"]="Lost Hub launch authorization"
                return output
            if not permission.get("allowed"):
                output["error"]="Current execution policy or queue fence refused launch"
                if permission.get("code")=="cancelled":output["status"]="cancelled"
                return output
            expires=permission.get("expires_at")
            if not re.fullmatch(r"[0-9a-f]{32}",str(permission.get("permit_id",""))) or type(expires) is not int or not 0<expires-time.time()<=10:
                output["error"]="Invalid or expired Hub launch permit"
                return output
            launch_expires=time.monotonic()+max(0,expires-time.time())
        # Keep logs outside the writable workspace, capped by kill-on-size checks.
        with tempfile.TemporaryFile() as stdout,tempfile.TemporaryFile() as stderr:
            # The supervisor serializes this final launch decision with its
            # health flags. A claim/heartbeat can return while another slot
            # discovers a fatal local storage failure.
            with (launch_guard() if launch_guard else nullcontext("")) as blocked:
                if blocked:
                    output.update(error="Worker halted before execution: "+blocked,pause=True)
                    return output
                if launch_expires is not None and time.monotonic()>=launch_expires:
                    output["error"]="Hub launch permit expired before CLI start"
                    return output
                proc=subprocess.Popen(cmd,cwd=repo,env=user_env(),stdin=subprocess.DEVNULL,stdout=stdout,stderr=stderr,start_new_session=True,**user_args())
            start=time.monotonic()
            reason=supervise(proc,stdout,stderr,heartbeat,start+task["timeout"])
            stdout_bytes=os.fstat(stdout.fileno()).st_size
            stderr_bytes=os.fstat(stderr.fileno()).st_size
            if not reason and stdout_bytes+stderr_bytes>MAX_CLI_OUTPUT:
                reason="CLI output exceeded 8 MiB"
            # Raw streams can contain tool inputs, private context or credentials.
            output["log"]=(f"CLI exit={proc.returncode} elapsed={time.monotonic()-start:.1f}s "
                           f"stdout={stdout_bytes}B stderr={stderr_bytes}B")
            stdout.seek(0);raw=stdout.read(MAX_CLI_OUTPUT).decode("utf-8","replace")
            stderr.seek(0);err=stderr.read(MAX_CLI_OUTPUT).decode("utf-8","replace")
            output["usage"]=reported_usage(raw) if stdout_bytes<=MAX_CLI_OUTPUT else {}
            if reason:
                output["status"]="cancelled" if reason=="Cancelled" else "failed"
                output["error"]=reason
            elif proc.returncode!=0:
                output["error"]="CLI exited "+str(proc.returncode)
            else:
                try:
                    output["summary"],output["session_id"]=result_text(raw)
                    output["status"]="succeeded"
                except (ValueError,TypeError,AttributeError) as e:output["error"]="Invalid CLI result: "+str(e)[:200]
            if output["status"]=="failed" and not reason:
                # Login or balance error requires human attention; do not repeatedly consume tasks.
                problem=account_problem(raw,err)
                if problem:
                    output["pause"]=True;output["error"]+=f"; check {problem} (queue paused)"
                    if account_problem(raw,err,confirmed=True)==problem:
                        output["pause_reason"]="account_"+problem
            if output["error"]:output["log"]+="\n"+output["error"]
        if output["status"]!="cancelled":
            failed_before_collection=bool(project and output["status"]=="failed")
            # Only a genuinely launched, terminated non-cancelled CLI with
            # a valid prepared project baseline can yield private partial changes.
            keep_partial=(project and baseline and proc is not None and proc.poll() is not None and
                          (not reason or reason=="Task timed out"))
            with_changes=bool(project and (not failed_before_collection or keep_partial))
            try:
                problem=collect_results(root,baseline,with_changes,output,
                                        allow_patch=not expected_tree or baseline==expected_tree,raw=raw_archive,git_limit=git_limit)
            except Exception as exc:
                # Preserve the primary CLI failure and usage even when a
                # second collection step fails. Retain actual storage stop.
                problem=("workspace storage failure" if isinstance(exc,FileNotFoundError) or isinstance(exc,OSError) and exc.errno in STORAGE_ERRNOS
                         else "collector failed ("+type(exc).__name__+")")
            if problem:
                # A failure during collection is no longer pure account
                # diagnosis. Preserve previous conservative health semantics.
                output.pop("pause_reason",None)
                diagnostic="Incomplete result collection: "+problem
                if failed_before_collection:
                    output["log"]+="\n"+diagnostic
                    output["error"]=(output["error"]+"; "+diagnostic)[:1000]
                else:output.update(status="failed",error=diagnostic)
                if problem=="workspace storage failure":
                    output["pause"]=True
                    if workspace_failed is not None:workspace_failed()
    except Exception as e:
        output.pop("pause_reason",None)
        output["status"]="failed";output["error"]=str(e)[:500]
        storage_error=isinstance(e,OSError) and (
            not workspace_prepared or e.errno in STORAGE_ERRNOS or
            (proc is None and e.errno in (errno.EACCES,errno.EPERM)))
        if isinstance(e,subprocess.CalledProcessError):
            storage_error=git_storage_failure(e,root)
            output["error"]="Could not prepare local Git workspace"
        if isinstance(e,WorkspaceCapacityError):
            output['pause']=False
        elif (preparing_dirs and not dirs_created) or storage_error:
            # Count all initial mkdirs as infrastructure setup, and stop on any
            # preparation I/O failure. Invalid task data (e.g. a rejected tar
            # archive) still fails just that job once directories are ready.
            label="Workspace initialization failed" if not workspace_prepared else "Workspace storage failed"
            output["error"]=label+" ("+type(e).__name__+(f", errno {e.errno}" if isinstance(e,OSError) and e.errno is not None else "")+")"
            output["pause"]=True
            if workspace_failed is not None:workspace_failed()
        elif isinstance(e,FileNotFoundError):output["pause"]=True
    finally:
        try:
            if proc is not None and proc.poll() is None:kill(proc)
            # Preserve the only recoverable workspace if durable saving fails.
            if persist is not None:persist(output)
            if root is not None:
                try:shutil.rmtree(root)
                except FileNotFoundError:pass
                except OSError:
                    if workspace_failed is not None:workspace_failed()
                    if persist is None:
                        output.update(pause=True,status="failed",error=(output["error"]+"; " if output["error"] else "")+"Workspace cleanup failed")
        finally:
            if reservation is not None:workspace_budget.release(reservation)
    return output

def main():
    token=os.environ["WORKER_TOKEN"];url=os.getenv("HUB_INTERNAL_URL","http://hub:8080").rstrip("/")
    ident=os.environ.get("HOSTNAME","worker")
    ROOT.mkdir(parents=True,exist_ok=True);HOME.mkdir(parents=True,exist_ok=True)
    if os.geteuid()==0:os.chown(HOME,RUN_UID,RUN_GID)
    slots=max(1,min(4,int(os.getenv("WORKER_SLOTS","1"))))
    workspace_budget=WorkspaceBudget(ROOT)
    outbox=Outbox(os.getenv("OUTBOX_DIR","/outbox"));fatal=threading.Event();workspace_unhealthy=threading.Event()
    health_lock=threading.Lock()
    def halt_reason():
        if fatal.is_set():return "落盘失败，已停止领取"
        if workspace_unhealthy.is_set():return "工作区不可用，已停止领取；修复后重启 Worker"
        return ""
    def mark_fatal():
        with health_lock:fatal.set()
    def mark_workspace_failed():
        with health_lock:workspace_unhealthy.set()
    @contextmanager
    def launch_guard():
        # Only hold this lock across the Popen itself, never the CLI lifetime.
        with health_lock:yield halt_reason()
    def outbox_info():
        try:return outbox.info()
        except OSError:return "回传目录状态不可读取"
    def api(action,body):
        if action=="receipt":
            body={**body,"result_wire":2}
        if action=="finish-v2":
            # Outbox chooses V2 only after a fresh explicit receipt capability;
            # the old wildcard endpoint may reject unknown routes with 400.
            try:prefix,values,length=make_wire(body)
            except (ValueError,TypeError,RecursionError):action="finish"
            else:
                request=Request(url+"/worker/finish-v2",wire_chunks(prefix,values),headers={
                    "Authorization":"Bearer "+token,"Content-Type":MEDIA_TYPE,"Content-Length":str(length)})
                try:
                    with urlopen(request,timeout=720) as r:return json.load(r)
                except HTTPError as exc:
                    if exc.code!=404:raise
                    exc.close()
                    action="finish"
        request=Request(url+"/worker/"+action,json.dumps(body).encode(),headers={"Authorization":"Bearer "+token,"Content-Type":"application/json"})
        with urlopen(request,timeout=720 if action=="finish" else 120 if action=="claim" else 10) as r:
            if action.startswith("admin/"):
                from hub.admin_protocol import WIRE_LIMIT,strict_json
                data=r.read(WIRE_LIMIT+1)
                if len(data)>WIRE_LIMIT:raise ValueError("Management reply too large")
                return strict_json(data)
            if action=="claim":
                raw=r.read(48*1024*1024+1)
                if len(raw)>48*1024*1024:raise ValueError("Worker claim reply too large")
                text=raw.decode(json.detect_encoding(raw),"surrogatepass")
                del raw
                return json.loads(text)
            return json.load(r)
    try:
        version=subprocess.run(["codebuddy","--version"],env=user_env(),**user_args(),capture_output=True,timeout=20,check=True).stdout.decode()[:100].strip()
    except Exception:version="unavailable"
    from worker.admin import SkillManager,discover_managed
    from worker.admin_coordinator import Coordinator
    from worker.catalog import discover
    from hub.admin_protocol import CLI_PIN
    cli_token=re.search(r"(?<![\d.])\d+\.\d+\.\d+(?:-[\w.-]+)?(?:\+[\w.-]+)?(?![\d.])",version)
    actual_cli=cli_token.group() if cli_token else "unavailable"
    # Managed volume is root-controlled and shared by no other real services.
    # Acquisition failure is a protective halt (never bypass unknown journal).
    try:
        manager=SkillManager(os.getenv("MANAGED_ROOT","/managed"),
            probe_callback=lambda path:discover_managed(ROOT,user_env(),user_args(),owned,kill,path,launch_guard=launch_guard),
            model_probe_callback=lambda:discover(ROOT,user_env(),user_args(),owned,kill,launch_guard=launch_guard))
        coordinator=Coordinator(manager,outbox,api,
            lambda info:api("observe",{"worker":ident+"-0","version":version,"worker_version":VERSION,"info":info}),
            actual_cli,os.getenv("WORKER_IMAGE_ID",""),halt_reason)
    except Exception as exc:
        print("Managed volume/coordination unavailable:",type(exc).__name__,flush=True)
        # Explicit fail closed: the operator can inspect the volume without
        # permitting ordinary model execution against unknown managed state.
        while True:
            try:api("observe",{"worker":ident+"-0","version":version,"worker_version":VERSION,"info":"托管卷或管理日志不可核验，保护性停止"})
            except Exception:pass
            time.sleep(15)
    threading.Thread(target=coordinator.run,name="management-coordinator",daemon=True).start()
    def loop(i):
        wid=ident+"-"+str(i)
        def observe(info):
            api("observe",{"worker":wid,"version":version,"worker_version":VERSION,"info":info})
        while True:
            with coordinator.gate.ordinary() as ordinary:
                if not ordinary:
                    try:observe("管理排空或维护 · "+outbox_info())
                    except Exception:pass
                    time.sleep(2)
                    continue
                try:
                    # A failed outbox save has no durability guarantee. Preserve its
                    # state for inspection rather than sending an uncertain record.
                    if fatal.is_set():
                        observe(halt_reason()+" · "+outbox_info())
                        time.sleep(15);continue
                    # Workspace-only failures still allow confirmed durable results
                    # to be reconciled before stopping new work.
                    if not outbox.reconcile(api):
                        observe("等待回传 · "+(halt_reason()+" · " if halt_reason() else "")+outbox_info());time.sleep(5);continue
                    if halt_reason():
                        observe(halt_reason()+" · "+outbox_info())
                        time.sleep(15);continue
                    with outbox.reserve() as available:
                        if halt_reason():continue
                        if not available:
                            print("Result outbox capacity reached; inspect private data/outbox before resuming",flush=True)
                            observe("回传目录已满，已停止领取 · "+outbox_info())
                            time.sleep(15);continue
                        response=api("claim",{"worker":wid,"version":version,"worker_version":VERSION,"info":outbox_info()})
                        if response.get("maintenance"):
                            from worker.catalog import discover
                            job=response["maintenance"];items=[];error=halt_reason()
                            if not error:
                                try:items=discover(ROOT,user_env(),user_args(),owned,kill,launch_guard=launch_guard)
                                except Exception as exc:error=str(exc)[:300]
                            api("catalog",{"worker":wid,"id":job["id"],"lease":job["lease"],"items":items,"error":error})
                            continue
                        task=response.get("task")
                        if not task:time.sleep(5);continue
                        args={"worker":wid,"id":task["id"],"lease":task["lease"]}
                        print("Running",task["id"],flush=True)
                        def persist(output):
                            try:outbox.save({**args,**output})
                            except Exception:
                                mark_fatal()
                                print("Result could not be durably stored; Worker stopped claiming; inspect workspace and outbox",task["id"],flush=True)
                                raise
                        # Claim replies may arrive after another slot halted. When
                        # storage is still reliable, persist a failed, unexecuted task;
                        # on outbox failure leave the lease to expire, never fake an ack.
                        if fatal.is_set():
                            print("Worker halted after claim; no CLI launched; let lease expire",task["id"],flush=True)
                            observe(halt_reason()+" · "+outbox_info())
                            continue
                        if workspace_unhealthy.is_set():
                            persist({"status":"failed","summary":"","error":"Worker workspace unavailable before execution",
                                     "artifacts":{},"changes":[],"log":"","session_id":"","pause":True})
                        else:
                            # Persist before deleting the workspace; reconciliation
                            # never calls run_task again, even after a lost ack.
                            run_task(task,lambda:api("heartbeat",args)["cancel"],persist=persist,
                                     workspace_failed=mark_workspace_failed,launch_guard=launch_guard,
                                     managed_plugin=coordinator.snapshot_plugin(),authorize_launch=lambda:api("launch",args),
                                     workspace_budget=workspace_budget,consume_payload=True)
                    if not fatal.is_set():outbox.reconcile(api,preferred=task["id"])
                except Exception as e:
                    print("Worker connection or delivery error:",type(e).__name__,flush=True)
                    try:observe((halt_reason() or "连接或回传异常")+" · "+outbox_info())
                    except Exception:pass
                    time.sleep(8)
    with ThreadPoolExecutor(max_workers=slots) as pool:
        list(pool.map(loop,range(slots)))

def collect_entry(root,baseline,project):
    root=pathlib.Path(root);out=root/"out"
    errors=set()
    try:
        if out.is_symlink():raise ValueError("Output symlink forbidden")
        files=collect(out,errors)
        result={"artifacts":files}
    except ValueError:
        # An invalid/over-budget ordinary report is not a failed Git baseline.
        # Discard the incomplete ordinary result and allow private, bounded
        # Git recovery without allocating an additional artifact budget.
        result={"artifacts":{},"collection_error":"check output paths, size limits and Git workspace"}
        files={}
    except OSError as exc:
        errors.add(exc.errno);files={};result={"artifacts":{},"collection_error":"unreadable output"}
    if errors:
        result["collection_error"]="workspace storage failure" if errors & STORAGE_ERRNOS else "unreadable output"
    if (root/"workspace").is_symlink() and result.get("collection_error")!="workspace storage failure":
        result["collection_error"]="workspace symlink forbidden"
    if baseline and any(name.casefold().split("/")[0]=="repo-review.patch" for name in files):
        # Never hide a genuine storage/workspace fault behind an ordinary
        # reserved-name diagnostic, nor deliver an agent-authored review patch.
        if result.get("collection_error") in ("workspace storage failure","workspace symlink forbidden"):
            result["artifacts"]={};files={}
        else:raise SystemExit(65)
    if project=="True" and result.get("collection_error") not in ("workspace storage failure","workspace symlink forbidden"):
        remaining=MAX_TOTAL-sum(len(base64.b64decode(v)) for v in files.values())
        result["patch_budget"]=min(MAX_FILE,remaining) if len(files)<MAX_FILES and not result.get("collection_error") else 0
    print(json.dumps(result))

def collect_git(root,baseline,patch_budget,raw=False,git_limit=LEGACY_GIT_CHANGES):
    repo=pathlib.Path(root)/"workspace"
    result={"changes":[]}
    try:
        if repo.is_symlink():raise ValueError("Workspace symlink forbidden")
        tree=stage_tree(repo,baseline if raw else None,git_limit)
        result["changes"]=changes(repo,baseline,tree,git_limit)
        if result["changes"] and patch_budget:
            patch=git(repo,"diff","--no-ext-diff","--no-textconv","--no-renames","--binary",baseline,tree,"--")
            if patch and len(patch)<=patch_budget:
                result["artifacts"]={"repo-review.patch":base64.b64encode(patch).decode()}
    except ChangeLimitError as exc:
        result["collection_error"]=str(exc)
    except ValueError:
        result["collection_error"]="invalid Git changes (check paths and modes)"
    except (subprocess.CalledProcessError,OSError) as exc:
        storage=(git_storage_failure(exc,repo) if isinstance(exc,subprocess.CalledProcessError)
                 else exc.errno in STORAGE_ERRNOS)
        result["collection_error"]="workspace storage failure" if storage else "cannot read Git changes"
    print(json.dumps(result))
if __name__=="__main__":
    if len(sys.argv)==5 and sys.argv[1]=="--collect":collect_entry(*sys.argv[2:])
    elif len(sys.argv) in (5,6) and sys.argv[1] in ("--changes","--raw-changes"):
        collect_git(sys.argv[2],sys.argv[3],int(sys.argv[4]),sys.argv[1]=="--raw-changes",
                    int(sys.argv[5]) if len(sys.argv)==6 else LEGACY_GIT_CHANGES)
    elif len(sys.argv)==3 and sys.argv[1]=="--raw-index":
        try:stage_raw(pathlib.Path(sys.argv[2]))
        except subprocess.CalledProcessError as exc:
            # Pass Git's storage errors to the supervisor's existing classifier.
            sys.stderr.buffer.write(exc.stderr or b"")
            raise SystemExit(1)
        except OSError as exc:
            raise SystemExit(os.strerror(exc.errno) if exc.errno else "Cannot stage archive")
    else:main()
