"""Bounded, fixed management vocabulary shared by Hub and Worker.
No shell commands, raw paths, unreviewed package or arbitrary option dictionaries.
"""
import hashlib
import json
import re
from .options import validate, MODEL
from .limits import validate_git_change_limit

PROTOCOL=1
CLI_PIN="2.192.0"
SKILLS=("tdd","verification-before-completion")
PACKAGE_DIGESTS={"tdd":"5927bdd61678c882ae3969ea63a251c2b552908313c939e8a8f8b65c36bc54d9","verification-before-completion":"913d733c2c5b7b5ddd7065e812c775c31d4d980dcb12f374a729d614b30d5008"}
GROUPS=("admin.read","skills.read","skills.write","models.write","config.read","config.write","queue.write","maintenance.read","maintenance.write")
# Reads that require a real exclusive Worker probe are queued with request_id.
READS={"status":"admin.read","operation.status":"admin.read","audit.list":"admin.read","skills.list":"skills.read","settings.get":"config.read"}
WORKER_OPS={"skills.verify":"skills.read","skills.install":"skills.write","skills.update":"skills.write",
            "skills.disable":"skills.write","skills.remove":"skills.write","skills.rollback":"skills.write",
            "models.refresh":"models.write","storage.inspect":"maintenance.read","cache.cleanup":"maintenance.write"}
HUB_OPS={"models.configure":"models.write","settings.update":"config.write","queue.pause":"queue.write",
         "queue.resume":"queue.write","queue.configure":"queue.write","queue.clear_health":"queue.write","operation.cancel":"admin.read"}
OPERATIONS=tuple((*READS,*WORKER_OPS,*HUB_OPS))
TERMINAL=("committed_confirmed","failed_no_effect","rolled_back_confirmed","expired_unapplied","cancelled_unapplied")
ACTIVE=("queued","draining","claimed_no_permit","permit_issued","needs_recovery")
ID=re.compile(r"^[0-9a-f]{32}$")
SHA=re.compile(r"^[0-9a-f]{64}$")
IMAGE=re.compile(r"^sha256:[0-9a-f]{64}$")
REQUEST=re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
ARG_LIMIT=16*1024
WIRE_LIMIT=64*1024
RESULT_LIMIT=48*1024  # private Worker receipt
PUBLIC_RESULT_LIMIT=16*1024  # SDK may emit structured + escaped text
MAX_AUDIT=10000
MAX_OPS=4096
MAX_PENDING=16
MAX_PROPOSALS=4096
MAX_RECEIPTS=4096

def canonical(value):
    return json.dumps(value,sort_keys=True,ensure_ascii=True,separators=(",",":"),allow_nan=False).encode("ascii")

def fingerprint(operation,payload):
    return hashlib.sha256(canonical({"operation":operation,"payload":payload})).hexdigest()

def obj(value):
    if not isinstance(value,dict):raise ValueError("Expected management object")
    return value

def exact_fields(value,required=(),optional=()):
    obj(value)
    if not set(required)<=value.keys() or value.keys()-set(required)-set(optional):
        raise ValueError("Invalid management fields")
    return value

def pattern(value,regex,label):
    if not isinstance(value,str) or not regex.fullmatch(value):raise ValueError("Invalid "+label)
    return value

def integer(value,low,high,label):
    if type(value) is not int or not low<=value<=high:raise ValueError("Invalid "+label)
    return value

def boolean(value,label):
    if type(value) is not bool:raise ValueError("Invalid "+label)
    return value

def bound(value,limit,label):
    if len(canonical(value))>limit:raise ValueError(label+" too large")
    return value

CONFIG_FIELDS=("model","context_window","max_turns","effort","context_mode","timeout","daily_limit","log_retention_days","concurrency","enabled_models","model_policy","paused","git_change_limit")
SETTINGS_FIELDS=("context_window","max_turns","effort","context_mode","timeout","daily_limit","log_retention_days")
MODEL_FIELDS=("model","enabled_models","model_policy","context_window","effort")
QUEUE_FIELDS=("concurrency",)
def validate_config(values):
    obj(values)
    for k,v in values.items():
        if k in ("model","context_window","max_turns","effort","context_mode"):validate(k,v)
        elif k in ("paused","model_policy"):boolean(v,k)
        elif k=="git_change_limit":validate_git_change_limit(v)
        elif k=="enabled_models":
            if not isinstance(v,list) or len(v)>200 or any(not isinstance(x,str) for x in v) or len(set(v))!=len(v):raise ValueError("Invalid model list")
            for x in v:pattern(x,MODEL,"model")
        elif k in ("concurrency","daily_limit","timeout","log_retention_days"):
            lo,hi={"concurrency":(1,4),"daily_limit":(1,100),"timeout":(30,7200),"log_retention_days":(1,90)}[k]
            integer(v,lo,hi,k)
        else:raise ValueError("Unknown management setting")
    return values

def validate_payload(operation,payload):
    if operation not in OPERATIONS:raise ValueError("Unsupported management operation")
    bound(obj(payload),ARG_LIMIT,"Management parameters")
    if operation in ("status","settings.get","skills.list","models.refresh","storage.inspect","queue.pause","queue.resume","queue.clear_health"):
        exact_fields(payload)
    elif operation=="operation.status" or operation=="operation.cancel":
        exact_fields(payload,("operation_id",))
        pattern(payload["operation_id"],ID,"operation ID")
    elif operation=="audit.list":
        exact_fields(payload,optional=("cursor","limit"))
        integer(payload.get("cursor",0),0,2**63-1,"cursor")
        integer(payload.get("limit",20),1,50,"limit")
    elif operation=="skills.verify":
        exact_fields(payload,optional=("skill_id",))
    elif operation in ("skills.install","skills.update","skills.rollback"):
        exact_fields(payload,("skill_id","package_digest","expected_generation"))
        pattern(payload["package_digest"],SHA,"package digest")
        pattern(payload["expected_generation"],SHA,"generation")
    elif operation in ("skills.disable","skills.remove"):
        exact_fields(payload,("skill_id","expected_generation"))
        pattern(payload["expected_generation"],SHA,"generation")
    elif operation=="cache.cleanup":
        exact_fields(payload,("cache_plan_id",))
        pattern(payload["cache_plan_id"],SHA,"cache plan ID")
    elif operation in ("models.configure","settings.update","queue.configure"):
        allowed={"models.configure":MODEL_FIELDS,"settings.update":SETTINGS_FIELDS,"queue.configure":QUEUE_FIELDS}[operation]
        if not payload:raise ValueError("No configuration change")
        exact_fields(payload,optional=allowed);validate_config(payload)
    if "skill_id" in payload and payload["skill_id"] not in SKILLS:raise ValueError("Unknown reviewed Skill")
    if "package_digest" in payload and PACKAGE_DIGESTS.get(payload["skill_id"])!=payload["package_digest"]:raise ValueError("Unapproved package digest")
    return dict(payload)

def snapshot_ref(v):
    exact_fields(v,("generation","digest"))
    pattern(v["generation"],SHA,"generation")
    pattern(v["digest"],SHA,"inventory digest")
    return dict(v)

def strict_json(data):
    def unique(pairs):
        d={}
        for k,v in pairs:
            if k in d:raise ValueError("Duplicate management JSON field")
            d[k]=v
        return d
    return obj(json.loads(data.decode("utf-8","strict"),object_pairs_hook=unique,
        parse_constant=lambda x:(_ for _ in ()).throw(ValueError("Invalid number"))))
