"""Deterministic WorkBuddy management. Discovery is ACP only, never inference."""
import json
import os
from pathlib import Path
import re
import pwd
import stat
import sys
import select
import subprocess
import tempfile
import time
from contextlib import nullcontext, contextmanager

from hub.admin_protocol import CLI_PIN, SKILLS, strict_json
from worker.admin_store import SkillManager, AdminFault, BUNDLE_DIGEST

MAX_ACP_BYTES=2*1024*1024
MAX_ACP_EVENTS=2048
MAX_COMMANDS=512
PROBE_UID=65534
PROBE_GID=65534
REAL_HOME=Path("/home/buddy")
PROBE_PATH="/usr/local/bin:/usr/bin:/bin"

def _sterile_env(home,tmp):
    # Construct from scratch. Never forward WorkBuddy, OAuth, MCP, proxy,
    # account, credential, settings, plugin, NODE_OPTIONS or other caller env.
    return {"HOME":str(home),"USER":"nobody","LOGNAME":"nobody","PATH":PROBE_PATH,
            "XDG_CONFIG_HOME":str(home/"config"),"XDG_DATA_HOME":str(home/"data"),
            "XDG_CACHE_HOME":str(home/"cache"),"XDG_STATE_HOME":str(home/"state"),
            "TMPDIR":str(tmp),"TMP":str(tmp),"TEMP":str(tmp),"LANG":"C.UTF-8","TERM":"dumb",
            "CI":"1","GIT_TERMINAL_PROMPT":"0","GIT_CONFIG_NOSYSTEM":"1","GIT_CONFIG_GLOBAL":"/dev/null"}

def _safe_probe_root(root,env,plugin_path):
    # Linux/Debian Worker only. A different deployment or unknown DAC identity
    # is not an excuse to probe the account HOME with the real WorkBuddy UID.
    if os.geteuid()!=0 or Path(root)!=Path("/work") or Path(plugin_path)!=Path("/managed/current"):
        raise AdminFault("managed_probe_isolation_unavailable")
    if env.get("HOME")!=str(REAL_HOME):
        raise AdminFault("managed_probe_isolation_unavailable")
    try:
        buddy=pwd.getpwuid(10001);probe=pwd.getpwuid(PROBE_UID)
        home=REAL_HOME.lstat();parent=REAL_HOME.parent.lstat();work=Path(root).lstat()
    except (KeyError,OSError):
        raise AdminFault("managed_probe_isolation_unavailable") from None
    if (buddy.pw_dir!=str(REAL_HOME) or buddy.pw_gid!=10001 or probe.pw_name!="nobody"
        or probe.pw_gid!=PROBE_GID or probe.pw_dir!="/nonexistent" or os.path.lexists(probe.pw_dir)
        or not stat.S_ISDIR(home.st_mode) or home.st_uid!=10001 or home.st_gid!=10001
        or stat.S_IMODE(home.st_mode)!=0o700 or not stat.S_ISDIR(parent.st_mode)
        or parent.st_uid!=0 or stat.S_IMODE(parent.st_mode)&0o022
        or not stat.S_ISDIR(work.st_mode) or work.st_uid!=0 or stat.S_IMODE(work.st_mode)&0o022):
        raise AdminFault("managed_probe_isolation_unavailable")
    # Fixed system directories only; do not use a PATH inherited from a
    # task, user's WorkBuddy config, from HOME or from the current project.
    for directory in ("/usr/local/bin","/usr/bin"):
        try:st=Path(directory).lstat()
        except OSError:raise AdminFault("managed_probe_path_untrusted") from None
        if not stat.S_ISDIR(st.st_mode) or st.st_uid!=0 or stat.S_IMODE(st.st_mode)&0o022:
            raise AdminFault("managed_probe_path_untrusted")

@contextmanager
def _sterile_context(root,env,plugin_path):
    _safe_probe_root(root,env,plugin_path)
    with tempfile.TemporaryDirectory(prefix="managed-discovery-",dir=root) as dirname:
        base=Path(dirname);home=base/"home";cwd=base/"repo";tmp=base/"tmp"
        for p in (home,cwd,tmp,home/"config",home/"data",home/"cache",home/"state"):
            p.mkdir(mode=0o700);p.chmod(0o700);os.chown(p,PROBE_UID,PROBE_GID,follow_symlinks=False)
        base.chmod(0o700);os.chown(base,PROBE_UID,PROBE_GID,follow_symlinks=False)
        sterile=_sterile_env(home,tmp)
        process_args={"user":PROBE_UID,"group":PROBE_GID,"extra_groups":[],"umask":0o077}
        # Verify effective identity and DAC permissions in the actual child.
        # os.access only checks directory traversal permissions; no account
        # directory is opened/listed and no credential/config bytes are read.
        check="""import os,pwd,sys
assert os.geteuid()==65534 and os.getegid()==65534 and not os.getgroups()
assert pwd.getpwuid(os.geteuid()).pw_dir=='/nonexistent'
assert os.environ.get('HOME')==sys.argv[2]
assert not os.access(sys.argv[1],os.X_OK|os.R_OK,effective_ids=True)
assert not os.access(sys.argv[1],os.X_OK,effective_ids=True)
assert os.access(sys.argv[2],os.R_OK|os.W_OK|os.X_OK,effective_ids=True)
assert os.access(sys.argv[3],os.R_OK|os.X_OK,effective_ids=True)
"""
        try:
            subprocess.run([sys.executable,"-I","-c",check,str(REAL_HOME),str(home),str(plugin_path)],
                cwd=cwd,env=sterile,stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,check=True,timeout=5,**process_args)
        except (OSError,subprocess.SubprocessError):
            raise AdminFault("managed_probe_isolation_unavailable") from None
        yield cwd,sterile,process_args

def discover_managed(root, env, user_args, owned, kill, plugin_path, launch_guard=None):
    """Only initialize/session/new. Dedicated non-account UID, fresh HOME
    and cwd, minimum env, fixed approved plugin. No authentication, real HOME
    settings, project/local settings, hooks, MCP servers, session/prompt,
    fallback, invocation, or raw vendor messages. Unknown is a valid result.
    The older callback arguments are not used to launch a real-account CLI.
    """
    names=set(SKILLS)|{"b2k-managed:"+x for x in SKILLS}
    with _sterile_context(root,env,plugin_path) as (path,sterile,process_args), \
            tempfile.TemporaryFile() as err, tempfile.TemporaryFile() as version_out:
        dirname=str(path)
        with (launch_guard() if launch_guard else nullcontext("")) as blocked:
            if blocked:raise AdminFault("managed_probe_blocked")
            try:
                subprocess.run(["codebuddy","--version"],cwd=path,env=sterile,
                               stdin=subprocess.DEVNULL,stdout=version_out,stderr=err,
                               timeout=10,check=True,**process_args)
            except (OSError,subprocess.SubprocessError):
                raise AdminFault("managed_probe_version_unknown") from None
        if os.fstat(version_out.fileno()).st_size>256 or os.fstat(err.fileno()).st_size>MAX_ACP_BYTES:
            raise AdminFault("managed_probe_version_unknown")
        version_out.seek(0)
        raw_version=version_out.read(256).decode("utf-8","strict").strip()
        if not re.fullmatch(re.escape(CLI_PIN)+r"(?: [^\r\n]{1,128})?",raw_version):
            raise AdminFault("managed_probe_version_mismatch")
        with (launch_guard() if launch_guard else nullcontext("")) as blocked:
            if blocked:raise AdminFault("managed_probe_blocked")
            proc=subprocess.Popen(["codebuddy","--acp","--plugin-dir",str(plugin_path),
                                  "--setting-sources","","--settings",'{"disableAllHooks":true}',
                                  "--strict-mcp-config","--mcp-config",'{"mcpServers":{}}',
                                  "--no-session-persistence"],
                                  cwd=path,env=sterile,stdin=subprocess.PIPE,stdout=subprocess.PIPE,
                                  stderr=err,start_new_session=True,**process_args)
        buf=bytearray();total=0;events=0;deadline=time.monotonic()+45
        notices={}
        def recv(until,stop):
            nonlocal total,events
            while time.monotonic()<stop:
                while b"\n" in buf:
                    line,_,rest=buf.partition(b"\n");buf[:]=rest
                    events+=1
                    if events>MAX_ACP_EVENTS:raise AdminFault("managed_probe_output_limit")
                    try:v=strict_json(bytes(line))
                    except (ValueError,UnicodeError):
                        raise AdminFault("managed_probe_protocol")
                    if until is not None and v.get("id")==until:
                        if "error" in v or not isinstance(v.get("result"),dict):
                            raise AdminFault("managed_probe_session_unknown")
                        return v["result"]
                    if v.get("method")=="session/update":
                        params=v.get("params",{})
                        if not isinstance(params,dict):continue
                        session_id=params.get("sessionId");update=params.get("update",{})
                        if not isinstance(session_id,str) or len(session_id)>256 or not isinstance(update,dict):
                            continue
                        if update.get("sessionUpdate")=="available_commands_update":
                            commands=update.get("availableCommands")
                            if not isinstance(commands,list) or len(commands)>MAX_COMMANDS:
                                raise AdminFault("managed_probe_output_limit")
                            observed=[]
                            for cmd in commands:
                                if not isinstance(cmd,dict):continue
                                name=cmd.get("name");description=cmd.get("description")
                                if isinstance(name,str) and name in names and isinstance(description,str) and len(description)<=4096:
                                    observed.append({"name":name,"description":description})
                            if len(notices)>=16 and session_id not in notices:
                                raise AdminFault("managed_probe_output_limit")
                            notices[session_id]=observed
                    # An unsolicited JSON-RPC server request, e.g. authentication
                    # or permission, is never serviced by this discovery client.
                    elif "id" in v and "method" in v:
                        raise AdminFault("managed_probe_requires_action")
                wait=max(0,min(stop-time.monotonic(),1.0))
                if not select.select([proc.stdout],[],[],wait)[0]:
                    if os.fstat(err.fileno()).st_size>MAX_ACP_BYTES:
                        raise AdminFault("managed_probe_output_limit")
                    continue
                chunk=os.read(proc.stdout.fileno(),65536)
                if not chunk:break
                total+=len(chunk)
                if total>MAX_ACP_BYTES or os.fstat(err.fileno()).st_size>MAX_ACP_BYTES:
                    raise AdminFault("managed_probe_output_limit")
                buf.extend(chunk)
            if until is not None:raise AdminFault("managed_probe_session_unknown")
            return None
        def rpc(i,method,params):
            assert method in ("initialize","session/new")
            proc.stdin.write(json.dumps({"jsonrpc":"2.0","id":i,"method":method,"params":params},
                                       separators=(",",":"),ensure_ascii=True).encode("ascii")+b"\n")
            proc.stdin.flush()
            return recv(i,deadline)
        try:
            rpc(1,"initialize",{"protocolVersion":1,"clientCapabilities":{},
                                "clientInfo":{"name":"b2k-agent-hub-skill-discovery","version":"0.4.0"}})
            session=rpc(2,"session/new",{"cwd":dirname,"mcpServers":[]})
            sid=session.get("sessionId")
            if not isinstance(sid,str) or not sid:raise AdminFault("managed_probe_session_unknown")
            recv(None,min(deadline,time.monotonic()+3.0))
            if sid not in notices:raise AdminFault("managed_probe_commands_unknown")
            return {"cli_version":CLI_PIN,"commands":notices[sid]}
        finally:
            kill(proc)
            proc.stdin.close()
            proc.stdout.close()
