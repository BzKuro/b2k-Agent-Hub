"""Deterministic WorkBuddy management. Discovery is ACP only, never inference."""
import json
import os
from pathlib import Path
import re
import select
import subprocess
import tempfile
import time
from contextlib import nullcontext

from hub.admin_protocol import CLI_PIN, SKILLS, strict_json
from worker.admin_store import SkillManager, AdminFault, BUNDLE_DIGEST

MAX_ACP_BYTES=2*1024*1024
MAX_ACP_EVENTS=2048
MAX_COMMANDS=512

def discover_managed(root, env, user_args, owned, kill, plugin_path, launch_guard=None):
    """Only initialize/session/new in a clean disposable cwd with the fixed
    protected plugin. No authentication, project access, session/prompt,
    fallback, tool invocation, or raw vendor messages are exposed.
    The supervisor supplies the existing unprivileged process environment.
    """
    names=set(SKILLS)|{"b2k-managed:"+x for x in SKILLS}
    process_args=user_args() if callable(user_args) else user_args
    with tempfile.TemporaryDirectory(prefix="managed-discovery-",dir=root) as dirname, \
            tempfile.TemporaryFile() as err, tempfile.TemporaryFile() as version_out:
        path=Path(dirname)
        owned(path)
        with (launch_guard() if launch_guard else nullcontext("")) as blocked:
            if blocked:raise AdminFault("managed_probe_blocked")
            check=subprocess.run(["codebuddy","--version"],cwd=path,env=env,
                                 stdin=subprocess.DEVNULL,stdout=version_out,stderr=err,
                                 timeout=10,check=True,**process_args)
        if os.fstat(version_out.fileno()).st_size>256 or os.fstat(err.fileno()).st_size>MAX_ACP_BYTES:
            raise AdminFault("managed_probe_version_unknown")
        version_out.seek(0)
        raw_version=version_out.read(256).decode("utf-8","strict").strip()
        if not re.fullmatch(re.escape(CLI_PIN)+r"(?: [^\r\n]{1,128})?",raw_version):
            raise AdminFault("managed_probe_version_mismatch")
        with (launch_guard() if launch_guard else nullcontext("")) as blocked:
            if blocked:raise AdminFault("managed_probe_blocked")
            proc=subprocess.Popen(["codebuddy","--acp","--plugin-dir",str(plugin_path)],
                                  cwd=path,env=env,stdin=subprocess.PIPE,stdout=subprocess.PIPE,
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
