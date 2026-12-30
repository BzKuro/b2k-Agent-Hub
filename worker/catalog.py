"""One-shot ACP account capability discovery, without inference."""
import json, subprocess, select, os, time, tempfile, pathlib, re
from contextlib import nullcontext
from hub import VERSION
def discover(root, env, user_args, owned, kill, launch_guard=None):
    with tempfile.TemporaryDirectory(prefix="catalog-",dir=root) as dirname, tempfile.TemporaryFile() as err:
        path=pathlib.Path(dirname);owned(path)
        with (launch_guard() if launch_guard else nullcontext("")) as blocked:
            if blocked:raise RuntimeError("Worker halted before model discovery: "+blocked)
            proc=subprocess.Popen(["codebuddy","--acp"],cwd=path,env=env,stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=err,start_new_session=True,**user_args)
        buf=bytearray();deadline=time.monotonic()+45
        def rpc(i, method, params):
            proc.stdin.write((json.dumps({"jsonrpc":"2.0","id":i,"method":method,"params":params})+"\n").encode());proc.stdin.flush()
            while time.monotonic()<deadline:
                while b"\n" in buf:
                    line,_,rest=buf.partition(b"\n");buf[:]=rest
                    try:v=json.loads(line)
                    except ValueError:continue
                    if isinstance(v,dict) and v.get("id")==i:
                        if "error" in v:raise ValueError("ACP request rejected; check CLI login")
                        return v["result"]
                if not select.select([proc.stdout],[],[],max(0,deadline-time.monotonic()))[0]:break
                chunk=os.read(proc.stdout.fileno(),65536)
                if not chunk:break
                buf.extend(chunk)
                if len(buf)>2*1024*1024 or os.fstat(err.fileno()).st_size>2*1024*1024:raise ValueError("ACP output too large")
            raise ValueError("ACP discovery timed out or exited; check CLI login")
        try:
            rpc(1,"initialize",{"protocolVersion":1,"clientCapabilities":{},"clientInfo":{"name":"b2k-agent-hub","version":VERSION}})
            session=rpc(2,"session/new",{"cwd":dirname,"mcpServers":[]})
            models=session.get("models",{}).get("availableModels",[])
            if not models:raise ValueError("No account models returned")
            return [{"id":m["modelId"],"name":m.get("name"),"max_input":m.get("maxInputTokens"),"efforts":m.get("effortOptions",[]),"credits":m.get("credits") if m.get("credits") is not None else m.get("description","") if isinstance(m.get("description"),str) and re.fullmatch(r"x[0-9]+(?:\.[0-9]+)?",m["description"]) else "","windows":[x.get("value") for x in m.get("contextWindowOptions",[]) if isinstance(x,dict)]} for m in models]
        finally:
            kill(proc)
            proc.stdin.close();proc.stdout.close()
