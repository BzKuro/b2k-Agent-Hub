"""Fresh installation resource presets. Upgrades retain deployment settings."""
from pathlib import Path
import os

MIB=1024*1024
PROFILES={
    "light":{"WORKER_MEMORY":"640m","WORKSPACE_SIZE":"192m"},
    "standard":{"WORKER_MEMORY":"896m","WORKSPACE_SIZE":"256m"},
}


def memory_mib(meminfo="/proc/meminfo",cgroup="/sys/fs/cgroup/memory.max"):
    values=[]
    try:
        for line in Path(meminfo).read_text().splitlines():
            if line.startswith("MemTotal:"):
                values.append(int(line.split()[1])//1024)
                break
    except (OSError,ValueError,IndexError):pass
    try:
        text=Path(cgroup).read_text().strip()
        if text.isdecimal() and int(text)>0:values.append(int(text)//MIB)
    except (OSError,ValueError):pass
    return min(values) if values else None


def fresh_profile(total_mib=None,*,selection="auto"):
    if selection not in ("auto","light","standard"):
        raise ValueError("Resource profile must be auto, light or standard")
    if total_mib is None:total_mib=memory_mib()
    name=("standard" if total_mib is not None and total_mib>=1536 else "light") if selection=="auto" else selection
    if name=="standard" and (total_mib is None or total_mib<1536):
        raise ValueError("Standard profile requires at least 1536 MiB visible RAM; choose light")
    return {"RESOURCE_PROFILE":name,"HUB_MEMORY":"256m","WORKER_SLOTS":"2",**PROFILES[name]}


def deployment_settings(environ=None):
    # The console shows configured deployment limits, not inferred live
    # Docker runtime measurements. It needs neither the Docker socket nor
    # access to the host.
    env=os.environ if environ is None else environ
    profile=env.get("RESOURCE_PROFILE","")
    if profile not in PROFILES:profile="custom"
    try:slots=max(1,min(4,int(env.get("WORKER_SLOTS","1"))))
    except (ValueError,TypeError):slots=1
    def mem(key,default):
        value=str(env.get(key,default))
        if len(value)<=12 and value[:-1].isdigit() and value[-1:] in ("m","g"):
            return value
        return "unknown"
    return {"profile":profile,"slots":slots,"hub_memory":mem("HUB_MEMORY","256m"),
            "worker_memory":mem("WORKER_MEMORY","896m"),"workspace":mem("WORKSPACE_SIZE","192m")}
