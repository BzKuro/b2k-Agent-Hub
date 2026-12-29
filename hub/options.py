"""Validated execution policy; only explicit, account-discovered model IDs."""
import re, math
MODEL = re.compile(r"(?!-)[\w./:+-]{1,120}", re.ASCII)
EFFORTS = ("minimal", "low", "medium", "high", "xhigh", "max")
DEFAULTS = {"model": "", "context_window": "default", "max_turns": 20, "effort": "", "context_mode": "project"}
def validate(key, value):
    if key == "model":
        if not isinstance(value, str) or (value and not MODEL.fullmatch(value)): raise ValueError("Invalid model")
    elif key == "context_window":
        if not isinstance(value,str): raise ValueError("Invalid context window")
        if value not in ("auto","default","max"):
            m=re.fullmatch(r"([1-9][0-9]{0,7})([km]?)",value)
            if not m or not 32768 <= int(m[1])*{"":1,"k":1024,"m":1048576}[m[2]] <= 16777216: raise ValueError("Context window must be auto/default/max or 32k–16m")
    elif key == "max_turns":
        if type(value) is not int or not 1<=value<=100: raise ValueError("Max turns must be 1–100")
    elif key == "effort":
        if value not in ("",*EFFORTS): raise ValueError("Invalid effort")
    elif key == "context_mode":
        if value not in ("project","independent"): raise ValueError("Invalid context mode")
    else: raise ValueError("Unknown execution option")
    return value
def window_size(value):
    """Convert an explicit numeric window to tokens; symbolic choices are not sizes."""
    if not isinstance(value, str): return None
    m=re.fullmatch(r"([1-9][0-9]{0,7})([km]?)",value)
    return int(m[1])*{"":1,"k":1024,"m":1048576}[m[2]] if m else None

def options(settings,project=None,override=None):
    result={k:settings.get(k,v) for k,v in DEFAULTS.items()}
    for values in (project or {},override or {}):
        for k,v in values.items():
            if v is not None: result[k]=validate(k,v)
    for k,v in result.items(): validate(k,v)
    allowed=settings.get("enabled_models",[])
    if settings.get("model_policy") and (result["model"] not in allowed or result["model"] not in {x["id"] for x in settings.get("catalog",[])}): raise ValueError("Select an enabled model")
    selected=next((x for x in settings.get("catalog",[]) if x["id"]==result["model"]),None)
    if selected and result["effort"] and result["effort"] not in selected.get("efforts",[]): raise ValueError("Selected model does not advertise that effort")
    # Explicit advertised numeric windows are authoritative. Absent or symbolic-only
    # catalog values are not proof that a numeric choice is unsupported.
    wanted=window_size(result["context_window"])
    if selected and wanted is not None:
        windows={n for w in selected.get("windows",[]) if (n:=window_size(w)) is not None}
        if windows and wanted not in windows: raise ValueError("Selected model does not advertise that context window")
    return result
def numeric(value):
    return type(value) in (int,float) and 0<=value<=10**15 and math.isfinite(value)
COUNTERS=("credits","input_tokens","output_tokens","cache_read_input_tokens","cache_creation_input_tokens")
CREDIT_STATUSES=("known","partial","unknown")
def usage(value):
    if not isinstance(value,dict):return {}
    # Strict allow-list: never retain raw CLI stage data or arbitrary strings.
    out={k:v for k,v in value.items() if k in COUNTERS and numeric(v)}
    status=value.get("credit_status")
    if status not in CREDIT_STATUSES:
        status="known" if "credits" in out else "unknown"
    if "credits" not in out: status="unknown"
    if status=="unknown":out.pop("credits",None)
    models=value.get("actual_models")
    if isinstance(models,list):
        clean=list(dict.fromkeys(m for m in models if isinstance(m,str) and MODEL.fullmatch(m)))[:64]
        if clean:out["actual_models"]=clean
    if out or value.get("credit_status") in CREDIT_STATUSES:
        out["credit_status"]=status
        out["source"]="cli"
    return out
def clean_catalog(items):
    if not isinstance(items,list) or len(items)>200:raise ValueError("Invalid model catalog")
    out=[]
    for x in items:
        if not isinstance(x,dict) or not isinstance(x.get("id"),str) or not MODEL.fullmatch(x["id"]):continue
        if any(y["id"]==x["id"] for y in out):continue
        efforts, windows = x.get("efforts"), x.get("windows")
        if any(v is not None and not isinstance(v, list) for v in (efforts, windows)):
            raise ValueError("Invalid model capabilities")
        v={"id":x["id"],"name":str(x.get("name") or x["id"])[:100],"efforts":[a for a in EFFORTS if a in (efforts or [])]}
        if numeric(x.get("max_input")):v["max_input"]=int(x["max_input"])
        v["credits"]=str(x["credits"] if x.get("credits") is not None else "")[:60]
        v["windows"]=[str(w)[:20] for w in (windows or [])[:20] if isinstance(w,str) or type(w) is int]
        out.append(v)
    if not out:raise ValueError("No models returned")
    return out

