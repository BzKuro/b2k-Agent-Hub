"""Small server-rendered owner console; no frontend build or external assets."""
from html import escape
from urllib.parse import quote, parse_qsl, urlsplit
import secrets,time,asyncio,json,re,hashlib,hmac
from datetime import datetime
from zoneinfo import ZoneInfo
from starlette.responses import HTMLResponse, RedirectResponse, Response
from starlette.datastructures import FormData
from starlette.exceptions import HTTPException
from starlette.requests import Request
from python_multipart.multipart import MultipartParser, MultipartState, parse_options_header
from . import VERSION
from .resources import deployment_settings
from .auth import hash_key,equal
from .dispatch import offload
from .store import now, TERMINAL
from .options import EFFORTS,usage
from .uploads import bounded_body
from . import admin_protocol as AP
from .management import owner_nonce
from .origin import canonical_origin,same_origin,same_host
from threading import Lock

from .web_assets import CSS,UI_SCRIPT
from decimal import Decimal,InvalidOperation
from urllib.parse import urlencode,urlunsplit

LABEL={"queued":"排队中","running":"执行中","publishing":"发布中","succeeded":"成功","failed":"失败","cancelled":"已取消","interrupted":"中断"}
def e(v):return escape(str(v if v is not None else ""),quote=True)
def dt(t):return datetime.fromtimestamp(t,ZoneInfo("Asia/Shanghai")).strftime("%Y-%m-%d %H:%M:%S") if t else "—"
def status(v):return '<span class="pill '+e(v)+'">'+e(LABEL.get(v,v))+'</span>'
def credit_text(amount):
    # Fixed-point display preserves reported zero and even very small nonzero
    # quantities without guessing costs. Decimal totals arrive from Web snapshot.
    d=Decimal(str(amount));return "0" if not d else (str(d.normalize()) if d.adjusted() < -12 else (format(d,"f").rstrip("0").rstrip(".") if "." in format(d,"f") else format(d,"f")))
def task_credits(value):
    recorded=usage(value)
    if "credits" not in recorded:return "未知"
    return credit_text(recorded["credits"])+("（部分）" if recorded["credit_status"]=="partial" else "")
def page(title,body,nav=True,httpcode=200,active=None):
    # Keep strict-origin and CSP; fixed enhancement script has one fresh nonce.
    links=[("/","任务","任务"),("/executors","执行器","执行器")]
    links += [("/projects","项目","项目"),("/manage","管理","管理")]
    links += [("/settings","设置","设置"),("/connect","接入","连接")]
    logo='<svg viewBox="0 0 32 32" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true"><rect x="3.5" y="8" rx="2" width="10" height="16"/><rect x="19" y="5" rx="2" width="9.5" height="9"/><rect x="19" y="18" rx="2" width="9.5" height="9"/><path d="M13.5 16h3v-6.5H19M16.5 16v6.5H19"/></svg>'
    header='<header class="top"><div class="top-inner"><div class="brand">'+logo+'B2K Agent Hub</div>'+('<nav class="nav" aria-label="主导航">'+''.join('<a href="'+path+'"'+(' aria-current="page"' if (active or title)==key else '')+'>'+label+'</a>' for path,label,key in links)+'</nav><span class="console-version">v'+VERSION+'</span>' if nav else '')+'</div></header>'
    nonce=secrets.token_urlsafe(24) if nav else None
    csp="default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'"+("; script-src 'nonce-"+nonce+"'" if nonce else "")
    return HTMLResponse('<!doctype html><html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>'+e(title)+' · B2K Agent Hub</title><style>'+CSS+'</style></head><body class="'+('console' if nav else 'auth')+'">'+header+'<main>'+body+'<footer class="footer"><span>Agent Hub v'+VERSION+'</span></footer></main>'+('<script nonce="'+nonce+'">'+UI_SCRIPT+'</script>' if nonce else '')+'</body></html>',httpcode,headers={"Cache-Control":"no-store","X-Content-Type-Options":"nosniff","X-Frame-Options":"DENY","Content-Security-Policy":csp,"Referrer-Policy":"strict-origin"})
def approval_complete(redirect):
    # A form POST must NOT redirect cross-origin: some browsers apply form-action
    # to redirect targets, blocking the valid OAuth callback after consuming the
    # approval. Render a separate document with a normal navigation + fallback.
    nonce=secrets.token_urlsafe(24)
    body='<div class="login"><section><h1>授权已确认</h1><p>正在返回客户端完成连接。如果没有自动跳转，请点击下方链接。</p><p><a id="oauth-return" href="'+e(redirect)+'" rel="noreferrer">返回客户端完成授权</a></p><p class="muted">请勿关闭此页面，授权码有效期为 5 分钟。</p></section></div>'
    body+='<script nonce="'+nonce+'">setTimeout(function(){window.location.replace(document.getElementById("oauth-return").href);},350);</script>'
    response=page("授权已确认",body,False)
    response.headers["Content-Security-Policy"]+="; script-src 'nonce-"+nonce+"'"
    response.headers["Referrer-Policy"]="no-referrer"
    return response

FIELD_LIMITS={"title":240,"instruction":32000,"name":100,"repo":240,"branch":250,"token":500,"rules":12000,"knowledge_bank":100,"q":240,"note":4000,"challenge":128}
BYTE_LIMITS={"title":240,"instruction":32000}
NUMBER_LIMITS={"concurrency":(1,4),"daily_limit":(1,100),"timeout":(30,7200),"log_retention_days":(1,90),"max_turns":(1,100),"git_change_limit":(1,64)}
ERR_MAP={"Invalid Git change limit":("git_change_limit","Git 变更文件数上限为 1–64。"),"Invalid concurrency":("concurrency","并发上限为 1–4。"),"Invalid daily_limit":("daily_limit","每日任务上限为 1–100。"),"Invalid timeout":("timeout","超时为 30–7200 秒。"),"Invalid log_retention_days":("log_retention_days","日志保留为 1–90 天。"),"Max turns must be 1–100":("max_turns","最大回合数为 1–100。"),"Invalid repo or branch":("repo","请检查仓库 owner/repo 和目标分支格式。"),"Project token required":("token","请输入有效的 GitHub Token。"),"Select registered project":("project_id","请选择已启用的项目。"),"Project mode required":("project_id","只有 GitHub 项目任务可关联项目。"),"Unknown or disabled project":("project_id","项目不存在或已停用。"),"Select an enabled model":("model","请选择已勾选且可用的模型。"),"Enable at least one discovered model":("enabled_models","启用白名单时至少勾选一个已发现的模型。"),"Selected model does not advertise that effort":("effort","所选模型不支持此推理强度。"),"Selected model does not advertise that context window":("context_window","所选模型不支持此上下文窗口。"),"Context window must be auto/default/max or 32k–16m":("context_window","请输入 auto/default/max 或 32k–16m 范围内的窗口。"),"Create a new project for a different repository or base branch":("repo","仓库或分支变更需要添加新项目。"),"请选择通过或需修改。":("verdict","请选择通过或需修改。")}
def err_info(message):
    for name,label in (("title","任务名称"),("instruction","执行要求")):
        if str(message)==name.capitalize()+" must be nonempty and ≤ "+str(BYTE_LIMITS[name])+" bytes":
            return name,label+"不能为空，UTF-8 最多 "+str(BYTE_LIMITS[name])+" 字节。"
    return ERR_MAP.get(str(message),(None,str(message)))
def err_banner(message):return '<div class="error" role="alert">'+e(err_info(message)[1])+'</div>' if message else ''
def error_for(name,error):
    return '<span class="field-message">'+e(err_info(error)[1])+'</span>' if error and err_info(error)[0]==name else ''
def field(name,label,value="",kind="text",required=False,error=None,readonly=False):
    bounds=(' min="'+str(NUMBER_LIMITS[name][0])+'" max="'+str(NUMBER_LIMITS[name][1])+'" step="1"' if kind=="number" and name in NUMBER_LIMITS else '')
    limit=' data-byte-limit="'+str(BYTE_LIMITS[name])+'"' if name in BYTE_LIMITS else ' maxlength="'+str(FIELD_LIMITS[name])+'"' if name in FIELD_LIMITS else ''
    autocomplete=' autocomplete="current-password"' if name=="password" else ' autocomplete="off"' if name in ("token","challenge") else ''
    msg=error_for(name,error)
    return '<label class="field'+(' has-error' if msg else '')+'">'+e(label)+f'<input name="{e(name)}" type="{kind}" value="{e(value)}" {"required" if required else ""}'+bounds+limit+autocomplete+(' readonly' if readonly else '')+(' aria-invalid="true"' if msg else '')+'>'+('<span class="row-label" data-byte-count>UTF-8 最多 '+str(BYTE_LIMITS[name])+' 字节</span>' if name in BYTE_LIMITS else '')+msg+'</label>'
def area(name,label,value="",required=False,error=None):
    msg=error_for(name,error)
    return '<label class="field'+(' has-error' if msg else '')+'">'+e(label)+'<textarea name="'+e(name)+'" '+('required' if required else '')+(' data-byte-limit="'+str(BYTE_LIMITS[name])+'"' if name in BYTE_LIMITS else ' maxlength="'+str(FIELD_LIMITS[name])+'"' if name in FIELD_LIMITS else '')+(' aria-invalid="true"' if msg else '')+'>'+e(value)+'</textarea>'+('<span class="row-label" data-byte-count>UTF-8 最多 '+str(BYTE_LIMITS[name])+' 字节</span>' if name in BYTE_LIMITS else '')+msg+'</label>'
def select(name,label,choices,value="",error=None,required=False):
    msg=error_for(name,error);return '<label class="field'+(' has-error' if msg else '')+'">'+e(label)+'<select name="'+e(name)+'"'+(' required' if required else '')+(' aria-invalid="true"' if msg else '')+'>'+''.join('<option value="'+e(v)+'" '+('selected' if str(v)==str(value) else '')+'>'+e(t)+'</option>' for v,t in choices)+'</select>'+msg+'</label>'
def exec_fields(st,current=None,inherit=True,include_model=True,error=None):
    current=current or {}
    def val(k):return current.get(k,"" if inherit else st[k])
    models=[(m["id"],m["name"]+" · "+m["id"]) for m in st["catalog"] if not st["model_policy"] or m["id"] in st["enabled_models"]]
    old=val("model")
    if old and old not in [i[0] for i in models]:models.append((old,old+"（当前不可用）"))
    model=select("model","模型",[("","继承默认" if inherit else "CLI 默认")]+models,old,error) if include_model else ""
    context_choices=([("","继承默认")] if inherit else [])+[("project","精简项目上下文"),("independent","独立任务")]
    if val("context_mode") not in [v for v,_ in context_choices]:
        context_choices.append((val("context_mode"),"当前设置（保留值）"))
    efforts=([("","继承默认"),("cli-default","CLI 默认")] if inherit else [("","CLI 默认")])+[(x,x) for x in EFFORTS]
    effort=val("effort")
    # Saved options use the existing wire semantics: absent key inherits;
    # a present empty value explicitly omits the CLI effort switch.
    # Submitted Web forms distinguish these using a Web-only choice.
    if inherit and not isinstance(current,FormData) and "effort" in current and effort=="":effort="cli-default"
    return '<div class="options">'+model+field("context_window","上下文窗口（auto / default / 64k / max）",val("context_window"),error=error)+field("max_turns","最大回合数",val("max_turns"),"number",error=error)+select("effort","推理强度",efforts,effort,error)+select("context_mode","上下文来源",context_choices,val("context_mode"),error)+'</div>'
def read_exec(f):
    result={k:(int(f[k]) if k=="max_turns" else str(f[k])) for k in ("model","context_window","max_turns","effort","context_mode") if f.get(k) not in ("",None)}
    if result.get("effort")=="cli-default":result["effort"]=""
    return result
def web_instruction(value):
    # HTML textarea submits CRLF regardless of its logical LF value. Apply
    # the same logical byte limit and fingerprint only at the Web entry point.
    return value.replace("\r\n","\n").replace("\r","\n")
def scroll_table(headers,rows,empty="暂无记录",classes="wide-table",label="记录表"):
    return '<div class="scroll" tabindex="0" role="region" aria-label="'+e(label)+'"><table class="'+e(classes)+'"><thead><tr>'+''.join('<th>'+e(h)+'</th>' for h in headers)+'</tr></thead><tbody>'+(''.join(rows) or '<tr><td class="empty" colspan="'+str(len(headers))+'">'+e(empty)+'</td></tr>')+'</tbody></table></div>'
def folded(label,body,opened=False):return '<details'+(' open' if opened else '')+'><summary>'+e(label)+'</summary>'+body+'</details>'
def link(path,label,button=False,style=""):
    return '<a'+(' class="button '+e(style)+'"' if button else '')+' href="'+e(path)+'">'+e(label)+'</a>'
def action_group(*forms):return '<div class="actions">'+''.join(forms)+'</div>'
def request_field(value=None):return '<input type="hidden" name="request_id" value="'+e(value or secrets.token_hex(16))+'">'
def hidden(op,id=""):
    return '<input type="hidden" name="do" value="'+e(op)+'"><input type="hidden" name="id" value="'+e(id)+'">'
def form(csrf,action,content,button,style="primary",attrs=""):
    return '<form method="post" action="'+e(action)+'" '+attrs+'><input type="hidden" name="csrf" value="'+e(csrf)+'">'+content+'<div class="form-footer"><button type="submit" class="'+e(style)+'">'+e(button)+'</button></div></form>'
def panel(heading,body,extra="",cls=""):
    return '<div class="panel '+e(cls)+'"><div class="panel-head"><h2>'+e(heading)+'</h2>'+extra+'</div><div class="panel-body">'+body+'</div></div>'
def heading(title,actions="",subtitle=""):
    return '<div class="heading"><div><h1>'+e(title)+'</h1>'+('<p class="sub">'+e(subtitle)+'</p>' if subtitle else '')+'</div><div class="actions">'+actions+'</div></div>'
def bytes_text(size):
    n=Decimal(size)
    for unit in ("B","KiB","MiB","GiB","TiB"):
        if n<1024 or unit=="TiB":return (str(int(n)) if unit=="B" else f"{n:.1f}")+" "+unit
        n/=1024

def filter_params(params):
    out={"q":str(params.get("q", ""))[:240],"status":str(params.get("status", "")),"project":str(params.get("project", ""))}
    if out["status"] not in LABEL:out["status"]=""
    if not re.fullmatch(r"[a-f0-9]{32}",out["project"]):out["project"]=""
    raw=str(params.get("offset","0"));out["offset"]=str(min(100000,int(raw))//50*50 if raw.isdecimal() and len(raw)<=10 else 0)
    return out
def list_url(params):
    values=filter_params(params);return '/?'+urlencode({k:v for k,v in values.items() if v and (k!='offset' or v!='0')}) if any(v for k,v in values.items() if k!='offset' or v!='0') else '/'
def back_params(value):
    # Only a canonical local task list URL; never trust an arbitrary redirect.
    if not isinstance(value,str) or len(value)>4096:return filter_params({})
    try:
        u=urlsplit(value)
        if u.scheme or u.netloc or u.path!='/' or u.fragment:return filter_params({})
        return filter_params(dict(parse_qsl(u.query,keep_blank_values=True,max_num_fields=8)))
    except ValueError:return filter_params({})
def task_url(task_id,params,log=False):
    values=filter_params(params);q={k:v for k,v in values.items() if v and (k!='offset' or v!='0')}
    if log:q['log']='1'
    return '/task/'+quote(task_id,safe='')+('?' + urlencode(q) if q else '')
# This UI only submits text forms. Keep public credential forms especially
# small, and allow percent-encoded UTF-8 instructions/project rules on /action.
AUTH_FORM_LIMIT=16*1024
ACTION_FORM_LIMIT=256*1024
FORM_FIELDS=256  # up to 200 selected models plus the ordinary settings fields

async def bounded_form(req,limit):
    """Cap the aggregate request before any form parsing (including chunked HTTP)."""
    data=await bounded_body(req,limit,"Form")
    content_type=req.headers.get("content-type","")
    kind=content_type.split(";",1)[0].strip().lower()
    if not data and kind!="multipart/form-data":return FormData()
    if kind=="application/x-www-form-urlencoded":
        try:
            text=data.decode("utf-8")
            if re.search(r"%(?![0-9a-fA-F]{2})",text):raise ValueError("Malformed escape")
            return FormData(parse_qsl(text,keep_blank_values=True,strict_parsing=True,
                                      encoding="utf-8",errors="strict",max_num_fields=FORM_FIELDS))
        except (ValueError,UnicodeError) as exc:
            raise HTTPException(400,"Malformed form") from exc
    if kind=="multipart/form-data":
        # Preserve ordinary text-only multipart forms. The pinned parser's
        # finalize() does not itself require END, and ignores everything after
        # the first close boundary; do not authenticate with a partial form.
        payload=bytes(data)
        try:
            options=parse_options_header(content_type)[1]
            boundary=options.get(b"boundary",b"")
            if options.get(b"charset",b"utf-8").lower() not in (b"utf-8",b"utf8"):
                raise ValueError("Text forms require UTF-8")
            payload.decode("utf-8")  # no silent Latin-1 fallback for text fields
            if not 1<=len(boundary)<=70 or b"\r" in boundary or b"\n" in boundary:
                raise ValueError("Invalid multipart boundary")
            close=b"--"+boundary+b"--"
            marker=b"\r\n"+close
            start=0 if payload.startswith(close) else payload.find(marker)
            end=len(close) if payload.startswith(close) else start+len(marker)
            if start<0 or payload[end:] not in (b"",b"\r\n"):
                raise ValueError("Missing closing boundary or unexpected trailing data")
            ended=False
            def on_end():
                nonlocal ended
                ended=True
            validator=MultipartParser(boundary,{"on_end":on_end},max_size=limit)
            if validator.write(payload)!=len(payload):
                raise ValueError("Incomplete multipart data")
            validator.finalize()
            if not ended or validator.state!=MultipartState.END:
                raise ValueError("Incomplete multipart form")
            async def receive():return {"type":"http.request","body":payload,"more_body":False}
            return await Request(req.scope,receive).form(max_files=0,max_fields=FORM_FIELDS,max_part_size=limit)
        except (ValueError,TypeError) as exc:
            raise HTTPException(400,"Malformed form") from exc
    raise HTTPException(415,"Unsupported form encoding")

class _PasswordBudget:
    """Bounded one-minute confirmation window, per purpose not per address."""
    def __init__(self):
        self._attempts=[];self._lock=Lock()
    def take(self, stamp=None):
        stamp=time.monotonic() if stamp is None else stamp
        with self._lock:
            self._attempts[:]=[x for x in self._attempts if x>stamp-60]
            if len(self._attempts)>=10:return False
            self._attempts.append(stamp);return True

def install_web(mcp,s,p,oauth,base,management=None):
    def render(title,body,nav=True,httpcode=200,active=None):return page(title,body,nav,httpcode,active)
    base=canonical_origin(base,allow_trailing_slash=True)
    if base is None or not base.startswith("https://"):raise ValueError("Invalid HTTPS owner Web origin")
    https_management=management is not None
    def origin_ok(req,required=False):
        origins=req.headers.getlist("origin")
        # Preserve existing missing-Origin compatibility for ordinary forms;
        # sensitive management actions always require one explicit origin.
        return (not origins and not required) or (len(origins)==1 and same_origin(origins[0],base))
    def strict_origin(req):
        hosts=req.headers.getlist("host")
        return https_management and origin_ok(req,True) and len(hosts)==1 and same_host(hosts[0],base)
    def owner_key(req):
        return hash_key(req.cookies.get("b2k_session",""))
    def input_hidden(name,value):
        return '<input type="hidden" name="'+e(name)+'" value="'+e(value)+'">'
    def management_fields():
        labels={"admin.read":"状态与操作记录","skills.read":"Skill 清单与核验","skills.write":"审核 Skill 管理","models.write":"模型目录与策略","config.read":"读取设置","config.write":"修改设置","queue.write":"队列管理","maintenance.read":"存储状态","maintenance.write":"清理缓存"}
        return '<details><summary>权限范围与期限（默认全部，30 天）</summary>'+select("manage_mode","管理权限",[("all","全部管理权限"),("custom","仅勾选的权限组")],"all")+select("manage_days","有效期",[("1","1 天"),("7","7 天"),("30","30 天")],"30")+''.join('<label><input type="checkbox" name="manage_group" value="'+e(g)+'"> '+e(labels[g])+'</label>' for g in AP.GROUPS)+'</details>'
    def management_choices(f):
        days=int(f.get("manage_days","30"))
        if days not in (1,7,30):raise ValueError("无效的管理授权期限")
        mode=f.get("manage_mode","all")
        groups=list(AP.GROUPS) if mode=="all" else f.getlist("manage_group") if mode=="custom" else []
        if not groups or len(set(groups))!=len(groups) or not set(groups)<=set(AP.GROUPS):raise ValueError("请选择有效的权限组")
        return groups,days*86400
    def mg_redirect(result,default="/manage"):
        if result.get("proposal_id") and result.get("state")=="awaiting_approval":
            return RedirectResponse("/manage/approve/"+result["proposal_id"],303)
        return RedirectResponse(default,303)
    def oauth_nonce(request_id,details,expiry,random):
        raw=AP.canonical({"request":request_id,"details":details,"expires":expiry,"random":random})
        return hmac.new(oauth.password.encode(),raw,hashlib.sha256).hexdigest()

    # Both windows remain bounded independently. The owner window can be
    # consumed only after authenticated same-origin, CSRF-checked confirmation.
    public_budget=_PasswordBudget();owner_budget=_PasswordBudget()
    def allowed():return public_budget.take()
    def session(req):
        token=req.cookies.get("b2k_session","")
        a=s.auth_get("admin",hash_key(token)) if token else None
        return a if a and same_origin(a.get("origin"),base) else None
    def csrf(req,fields,auth):
        return auth and equal(fields.get("csrf"),auth["csrf"]) and origin_ok(req)
    def safe_next(value):
        if not isinstance(value,str) or len(value)>2048:return "/"
        try:
            u=urlsplit(value)
            if u.scheme or u.netloc or u.fragment:return "/"
            if not re.fullmatch(r"/(?:|executors|projects|settings|connect|connect/revoke|task/(?:new|[a-f0-9]{32})|manage(?:/(?:audit|confirm|approve/[a-f0-9]{32}|operation/[a-f0-9]{32}))?)",u.path):return "/"
            pairs=parse_qsl(u.query,keep_blank_values=True,max_num_fields=12)
            allowed={"q","status","project","offset","back","edit","new","help","log","cursor","client","do","enabled","family_id"}
            return u.path+('?' + urlencode([(k,v[:480]) for k,v in pairs if k in allowed]) if pairs else '')
        except ValueError:return "/"
    def login_redirect(req):
        if req.method!="GET":return RedirectResponse("/login",303)
        nxt=safe_next(req.url.path+('?' + req.url.query if req.url.query else ''))
        return RedirectResponse("/login"+('?' + urlencode({'next':nxt}) if nxt!="/" else ''),303)
    def login_page(message="",httpcode=200,nxt="/"):
        return render("登录",'<div class="login"><section><h1>管理控制台</h1>'+err_banner(message)+'<form method="post" action="/login">'+input_hidden("next",safe_next(nxt))+field("password","管理员密码",kind="password",required=True)+'<button class="primary" type="submit">登录</button></form></section></div>',False,httpcode)
    @mcp.custom_route("/login",methods=["GET","POST"])
    async def login(req):
        if req.method=="GET":return login_page(nxt=req.query_params.get("next","/"))
        if not origin_ok(req):return login_page("请求来源与配置地址不一致，请使用正确域名并刷新页面后重试。",403)
        f=await bounded_form(req,AUTH_FORM_LIMIT);nxt=safe_next(f.get("next","/"))
        if not allowed():return login_page("登录尝试过多，请等待 60 秒后重试。",429,nxt)
        if not equal(f.get("password"),oauth.password):return login_page("管理员密码不正确。",401,nxt)
        token=secrets.token_urlsafe(32)
        await asyncio.to_thread(s.auth_put,"admin",hash_key(token),{"csrf":secrets.token_urlsafe(32),"origin":base},now()+86400)
        r=RedirectResponse(nxt,303);r.set_cookie("b2k_session",token,max_age=86400,httponly=True,secure=True,samesite="strict");return r
    @mcp.custom_route("/oauth/approve",methods=["GET","POST"])
    async def approve(req):
        request_id=req.query_params.get("request","")
        message="";httpcode=200
        if req.method=="POST":
            if not origin_ok(req):
                return render("拒绝","<section>请求来源不一致，请刷新授权页后重试。</section>",False,403)
            f=await bounded_form(req,AUTH_FORM_LIMIT);request_id=str(f.get("request",""))
            if not allowed():message="授权尝试过多，请等待 60 秒后重试。";httpcode=429
            else:
                groups=None;ttl=None
                if f.get("manage_all")=="yes":
                    details=await asyncio.to_thread(oauth.approval_details,request_id)
                    value=str(f.get("manage_nonce",""));parts=value.split(".")
                    ok=(strict_origin(req) and details and details["manage_allowed"] and req.cookies.get("b2k_manage_nonce")==value and
                        len(parts)==3 and parts[0].isdecimal() and now()<=int(parts[0])<=now()+180 and
                        AP.ID.fullmatch(parts[1]) and hmac.compare_digest(parts[2],oauth_nonce(request_id,details,int(parts[0]),parts[1])))
                    if not ok:return render("拒绝","<section>管理授权已过期或来源不符，请重新打开授权页。</section>",False,403)
                    try:
                        groups,ttl=management_choices(f)
                    except (TypeError,ValueError):
                        return render("拒绝","<section>请选择有效的权限组和期限。</section>",False,400)
                redirect=await oauth.approve(request_id,f.get("password"),groups,ttl)
                if redirect:return approval_complete(redirect)
                message="管理员密码不正确或授权请求失效。";httpcode=401
        state=await asyncio.to_thread(oauth.approval_status,request_id)
        if state=="expired":return render("授权","<section><h1>授权请求已过期</h1><p>请返回 ChatGPT 重新发起连接。</p></section>",False,400)
        if state=="completed":return render("授权","<section><h1>授权码已被客户端使用</h1><p>请返回 ChatGPT 完成工具扫描，若连接仍失败，请重新发起连接。</p></section>",False)
        if state=="approved_management":
            return render("授权",'<section><h1>管理授权已确认</h1><p>若原授权页面仍打开，请使用其中的客户端回跳链接。若返回客户端失败，请重新发起连接并确认新的授权请求。</p></section>',False)
        notice='<div class="error">'+e(message)+'</div>' if message else ''
        if state=="approved":notice+='<p>此前已确认授权。如果返回客户端失败，可再输入密码重试回跳。</p>'
        details=await asyncio.to_thread(oauth.approval_details,request_id)
        extra="";nonce=None
        if details:
            extra='<p>客户端：'+e(details["client_name"] or "MCP client")+'<br><small>'+e(details["client_id"])+'</small></p>'
            extra+='<p>请求权限：'+e(" · ".join(details["scopes"]))+'<br><small>回跳地址：'+e(details["redirect_uri"])+'</small></p>'
            if https_management and details["manage_allowed"]:
                expires=now()+180;random=secrets.token_hex(16)
                nonce=str(expires)+"."+random+"."+oauth_nonce(request_id,details,expires,random)
                extra+=input_hidden("manage_nonce",nonce)+'<label><input type="checkbox" name="manage_all" value="yes"> 同时授予 WorkBuddy 管理权限</label><p>高风险操作仍需确认；可随时撤销。</p>'+management_fields()
        response=render("授权",'<div class="login"><section><h1>授权 MCP 客户端</h1>'+notice+'<p>授权后，该客户端可提交任务、读取成果及操作已登记的项目。不会获得宿主机权限。</p><form method="post" action="/oauth/approve"><input type="hidden" name="request" value="'+e(request_id)+'">'+extra+field("password","管理员密码",kind="password",required=True)+'<button>确认授权</button></form></section></div>',False,httpcode)
        if nonce:response.set_cookie("b2k_manage_nonce",nonce,max_age=180,httponly=True,secure=True,samesite="strict",path="/oauth/approve")
        return response
    def task_form(a,settings,choices,back,data=None,error=None):
        data=data or {};v=lambda k,d="":data.get(k,d)
        modes=[("workspace","文件 / 工作区"),("text","文本"),("project","GitHub 项目")]
        opts=[("","请选择项目")]+[(x["id"],x["name"]) for x in choices if x["enabled"]]
        if v("project_id") and v("project_id") not in [x[0] for x in opts]:opts.append((v("project_id"),"当前项目不可用"))
        content='<div class="stack">'+err_banner(error)+hidden("submit")+request_field(v("request_id"))+input_hidden("back",back)+field("title","任务名称",v("title"),required=True,error=error)+area("instruction","执行要求",v("instruction"),required=True,error=error)+select("mode","任务类型",modes,v("mode","workspace"),error)
        content+='<div data-project-wrap>'+select("project_id","关联项目",opts,v("project_id"),error)+'</div>'
        content+=folded("执行参数",exec_fields(settings,data,error=error),bool(error and err_info(error)[0] in ("model","effort","max_turns","context_window")))+'</div>'
        return form(a["csrf"],"/action",content,"提交任务",attrs='data-task-form')
    def new_task_page(req,a,data=None,error=None):
        params=back_params(data.get("back","/") if data else req.query_params.get("back","/"));back=list_url(params)
        r=s.web_snapshot();choices=p.choices()
        notice='<div class="error">维护锁生效，暂不可提交任务。</div>' if r['status']['maintenance'] else ''
        return render("新建任务",heading("新建任务",link(back,"返回任务",True))+notice+panel("任务要求",task_form(a,r["settings"],choices,back,data,error)),True,400 if error else 200,active="任务")
    @mcp.custom_route("/task/new",methods=["GET"])
    @offload
    def new_task(req):
        a=session(req)
        if not a:return login_redirect(req)
        return new_task_page(req,a)
    @mcp.custom_route("/",methods=["GET"])
    @offload
    def dashboard(req):
        a=session(req)
        if not a:return login_redirect(req)
        snap=s.web_snapshot(usage=True);r=snap["status"];c=r["counts"];settings=snap["settings"]
        u=snap["usage"];tot=u["totals"];cc=u["credit_status_counts"];nc=u["counter_reported_tasks"]
        credits=snap.get("usage_credits_display")
        shown=credit_text(credits)+( "（部分）" if cc["partial"] or cc["unknown"] else "") if credits is not None else "未知"
        metrics='<div class="panel overview">'+''.join('<div class="metric"><span class="metric-label">'+e(k)+'</span><span class="metric-value num">'+e(v)+'</span></div>' for k,v in (("执行中",c.get("running",0)+c.get("publishing",0)),("排队中",c.get("queued",0)),("今日启动任务",str(r["today_started"])+" / "+str(settings["daily_limit"]))))+'<button class="metric metric-button" data-open-dialog="usage-dialog" type="button" aria-label="查看今日已报告积分详情"><span class="metric-label">今日已报告积分 <span class="metric-link">详情</span></span><span class="metric-value num">'+e(shown)+'</span></button></div>'
        choices=p.choices();names={x['id']:x['name'] for x in choices}
        raw=req.query_params;params=filter_params(raw);q=params['q'];filter_status=params['status'];pid=params['project'];offset=int(params['offset']);invalid=(bool(raw.get('status')) and not filter_status) or (bool(raw.get('project')) and (not pid or pid not in names))
        if pid not in names:params['project']=pid=''
        current=list_url(params);newurl='/task/new?'+urlencode({'back':current});filters='<form class="toolbar" method="get" action="/"><div class="search"><input name="q" aria-label="搜索任务标题" placeholder="搜索任务标题" value="'+e(q)+'" maxlength="240"></div><select name="status" aria-label="任务状态">'+''.join('<option value="'+e(k)+'" '+('selected' if k==filter_status else '')+'>'+e(v)+'</option>' for k,v in [("","所有状态"),*LABEL.items()])+'</select>'+('<select name="project" aria-label="项目">'+''.join('<option value="'+e(k)+'" '+('selected' if k==pid else '')+'>'+e(v)+'</option>' for k,v in [("","所有项目"),*[(x['id'],x['name']) for x in choices]])+'</select>')+'<button type="submit" class="primary filter-submit">筛选</button>'+link('/',"重置",True,"quiet")+'</form>'
        results=s.list(51,filter_status or None,offset,pid or None,q or None);items=results[:50];next_page=len(results)>50
        rows=[]
        for x in items:
            title='<a class="task-title" href="'+e(task_url(x['id'],params))+'">'+e(x['title'])+'</a>';project=names.get(x['project_id'])
            if project:title+='<div class="task-project">'+e(project)+'</div>'
            rows.append('<tr><td>'+title+'</td><td data-label="状态">'+status(x['status'])+'</td><td class="rowmodel" data-label="请求模型">'+e(x['options'].get('model') or 'CLI 默认')+'</td><td data-label="消耗积分" class="amount num">'+e(task_credits(x['usage']))+'</td><td data-label="创建时间" class="task-date num">'+dt(x['created'])+'</td><td data-label="来源">'+e({'web':'网页','chatgpt':'ChatGPT'}.get(x['origin'],x['origin']))+'</td></tr>')
        usage_detail='<p>按北京时间今日启动任务统计。CLI 报告 '+str(u["reported_tasks"])+' / '+str(u["tasks"])+' 个任务；完整积分 '+str(cc["known"])+'，部分 '+str(cc["partial"])+'，未知 '+str(cc["unknown"])+'。</p>'
        if "input_tokens" in tot:usage_detail+='<p>输入 '+e(tot["input_tokens"])+' token（'+str(nc["input_tokens"])+' 单）</p>'
        if "output_tokens" in tot:usage_detail+='<p>输出 '+e(tot["output_tokens"])+' token（'+str(nc["output_tokens"])+' 单）</p>'
        usage_detail+='<p>非完整账单；账户余额请在 WorkBuddy 查询。</p>'
        # The inline details remain available without JavaScript; the main action opens a dialog.
        usage_dialog='<dialog id="usage-dialog"><div class="dialog-head"><h2>今日积分详情</h2><button type="button" data-close-dialog>关闭</button></div><div class="dialog-body"><strong class="num">'+e(shown)+'</strong>'+usage_detail+'</div></dialog><noscript>'+folded('今日用量明细',usage_detail)+'</noscript>'
        reasons=snap.get('claim_blocked',[]);worker='<span class="status '+('ok' if r['workers'] else 'fail')+'">Worker '+('已连接' if r['workers'] else '离线')+'</span>'
        block_labels={"maintenance":"维护锁生效，暂不可提交或领取任务。","health":"独立健康锁生效，请前往管理页核对故障。","paused":"队列已暂停。确认执行条件恢复后，在设置取消暂停并保存。","management":"管理操作进行中，任务领取已暂停。","catalog":"正在刷新模型目录。","daily_limit":"今日任务数已达上限。","concurrency":"执行并发已达上限。","worker_version":"全部近期 Worker 版本不匹配或尚未上报版本，请同时重建 Hub 与 Worker。","storage_reserve":"Hub 控制预留未就绪，已停止领取；请核对存储状态。","storage_space":"Hub 磁盘或 inode 可用空间不足，已停止领取。","storage_wal":"Hub SQLite WAL 达到保护上限，已停止领取。","storage_unknown":"Hub 无法核验存储可用性，请检查存储后再执行任务。"}
        # All are actual current conditions, not a guarantee that the Worker has a valid CLI/model.
        alerts=''.join('<div class="'+('error' if v in ('maintenance','health','storage_reserve','storage_space','storage_wal','storage_unknown') else 'notice-inline')+'">'+e(block_labels.get(v,v))+'</div>' for v in reasons)
        if r['workers'] and any(w['worker_version']!=VERSION for w in r['workers']) and 'worker_version' not in reasons:
            alerts+='<p class="notice-inline">部分 Worker 版本不匹配，请核对部署；当前有同版本 Worker。</p>'
        if invalid:alerts+='<p class="notice-inline">部分筛选条件已失效，已清除。</p>'
        nexturl=list_url({**params,'offset':str(offset+50)});prevurl=list_url({**params,'offset':str(max(0,offset-50))})
        pagination='<div class="pagination"><span>第 '+str(offset//50+1)+' 页 · '+(str(offset+1)+'–'+str(offset+len(items))+' 条' if items else '无记录')+'</span><div class="actions">'+(link(prevurl,"上一页",True) if offset else '<button disabled>上一页</button>')+(link(nexturl,"下一页",True) if next_page else '<button disabled>下一页</button>')+'</div></div>'
        newaction='<button disabled>新建任务</button>' if r['maintenance'] else '<a class="button primary" href="'+e(newurl)+'" data-open-dialog="task-dialog">＋ 新建任务</a>'
        dialog='<dialog id="task-dialog"><div class="dialog-head"><h2>新建任务</h2><button type="button" data-close-dialog>关闭</button></div><div class="dialog-body">'+task_form(a,settings,choices,current)+'</div></dialog>'
        body='<div class="heading"><div><h1>任务中心</h1><div class="sub">'+worker+('<span class="desktop-only">　Hub 未发现领取拦截</span>' if r['workers'] and not reasons else '')+'</div></div><div class="actions">'+link(current,"刷新",True)+newaction+'</div></div>'+alerts+metrics+'<div class="panel"><div class="panel-head"><h2>任务记录</h2><span class="muted">本页 '+str(len(items))+' 条</span></div>'+filters+scroll_table(["任务","状态","请求模型","消耗积分","创建时间","来源"],rows,"没有匹配任务，调整筛选条件后重试。" if q or pid or filter_status else "暂无任务", "task-table","任务记录")+pagination+'</div>'+usage_dialog+dialog
        return render("任务",body)
    def task_detail_page(req,a,task_id,data=None,error=None):
        params=back_params(data.get('back','/') if data else list_url(req.query_params));showlog=req.query_params.get('log')=='1'
        try:t=s.web_task_detail(task_id,showlog)
        except ValueError:return render("未找到",heading('任务不存在',link(list_url(params),'返回任务',True)),True,404,active='任务')
        back=list_url(params);data=data or {};carry=input_hidden('back',back)
        def files(rows,downloadable=True):return '<ul class="plain-list">'+''.join('<li>'+('<a href="/artifact/'+e(f['id'])+'">'+e(f['name'])+'</a>' if downloadable else e(f['name']))+' <span class="muted">'+e(bytes_text(f['size']))+'</span></li>' for f in rows)+'</ul>' if rows else '<p class="muted">暂无文件</p>'
        actions=''
        if t['status']=='running' and t['cancel']:actions='<p class="notice-inline">取消请求已提交，等待 Worker 确认。</p>'
        elif t['status'] in ('queued','running'):actions=form(a['csrf'],'/action',hidden('cancel',t['id'])+carry,'取消任务','danger')
        if t['status']=='succeeded':
            choices=[('pending','待审查'),('accepted','通过'),('changes_requested','需修改')]
            actions+=form(a['csrf'],'/action',hidden('review',t['id'])+carry+select('verdict','验收结果',choices,data.get('verdict',t['review']),error)+area('note','审查备注',data.get('note',t['review_note']),error=error),'保存审查')
        if t['status'] in ('failed','cancelled','interrupted') and not (t['mode']=='project' and t['base_commit']):actions+=form(a['csrf'],'/action',hidden('retry',t['id'])+carry+request_field(data.get('request_id')),'重新执行')
        if t['status'] in TERMINAL and (t['mode']!='project' or (t['status']=='succeeded' and t['delivery_commit'] and t['pr_url'])):
            selected=set(data.getlist('artifacts')) if hasattr(data,'getlist') and data.get('do')=='follow' else {f['id'] for f in t['artifacts']} if t['mode']!='project' else set()
            checks=''.join('<label class="check-label"><input type="checkbox" name="artifacts" value="'+e(f['id'])+'" '+('checked' if f['id'] in selected else '')+'> '+e(f['name'])+'</label>' for f in t['artifacts'])
            actions+=folded('续接任务（新会话 / 原草稿 PR）',form(a['csrf'],'/action',hidden('follow',t['id'])+carry+request_field(data.get('request_id'))+area('instruction','追加要求',data.get('instruction',''),True,error)+checks,'提交续接'),data.get('do')=='follow')
        recorded=usage(t['usage']);project=next((x['name'] for x in p.choices() if x['id']==t['project_id']),'独立任务' if not t['project_id'] else '原项目');duration=(t['finished']-t['started']) if t['finished'] and t['started'] and t['finished']>=t['started'] else None
        meta='<div class="task-meta">'+''.join('<div><span>'+e(k)+'</span><strong>'+e(v)+'</strong></div>' for k,v in (("项目",project),("请求模型",t['options'].get('model') or 'CLI 默认'),("已报告积分",task_credits(recorded)),("来源",{'web':'网页','chatgpt':'ChatGPT'}.get(t['origin'],t['origin'])),("开始时间",dt(t['started'])),("执行耗时",str(duration)+' 秒' if duration is not None else '—')))+'</div>'
        result='<p>创建时间 '+dt(t['created'])+' · 已报告积分 '+e(task_credits(recorded))+'</p>'+('<div class="error">'+e(t['error'])+'</div>' if t['error'] else '')+'<div class="task-result">'+e(t['summary'] or '暂无结果')+'</div>'
        if t['pr_url'].startswith('https://github.com/'):result+=link(t['pr_url'],'打开 GitHub 草稿 PR',True)
        if t['base_commit']:result+='<p>基线提交 <code>'+e(t['base_commit'][:12])+'</code></p>'
        if t['delivery_commit']:result+='<p>交付分支 <code>'+e(t['delivery_branch'])+'</code> · 提交 <code>'+e(t['delivery_commit'][:12])+'</code></p>'
        evidence=folded('执行参数','<pre>'+e(json.dumps(t['options'],ensure_ascii=False,indent=2))+'</pre>')+folded('任务要求','<pre>'+e(t['instruction'])+'</pre>')
        if t['handoff']:evidence+=folded('上下文快照','<pre>'+e(t['handoff'])+'</pre>')
        if t['parent_id']:evidence+='<p>'+link(task_url(t['parent_id'],params),'查看前序任务')+'</p>'
        evidence+='<h3>CLI 已报告用量</h3><p>'+('实际报告模型：'+e(', '.join(recorded['actual_models']))+'；' if recorded.get('actual_models') else '')+'已报告积分 '+e(task_credits(recorded))+'</p>'
        if recorded:evidence+=folded('计量详情','<pre>'+e(json.dumps(recorded,ensure_ascii=False,indent=2))+'</pre>')
        else:evidence+='<p class="muted">尚无可验证的用量记录。</p>'
        evidence+=('<h3 id="log">执行日志（最多末尾 16,000 字符）</h3><pre>'+e(t.get('log','') or '暂无日志或已按保留策略清理')+'</pre>' if showlog else link(task_url(t['id'],params,True)+'#log','按需查看日志',True))
        body=heading(t['title'],link(back,'返回任务',True)+status(t['status']))+err_banner(error)+panel('任务概况',meta)+panel('执行结果',result)+panel('成果文件',files(t['artifacts']))+panel('输入文件',files(t['inputs'],False))+(panel('任务操作',actions) if actions else '')+panel('任务详情',evidence)
        return render(t['title'],body,True,400 if error else 200,active='任务')
    @mcp.custom_route('/task/{id}',methods=['GET'])
    @offload
    def detail(req):
        a=session(req)
        if not a:return login_redirect(req)
        return task_detail_page(req,a,req.path_params['id'])
    @mcp.custom_route("/artifact/{id}",methods=["GET"])
    @offload
    def download(req):
        if not session(req):return RedirectResponse("/login",303)
        try:r=s.artifact(req.path_params["id"])
        except ValueError:return Response("Not found",404)
        return Response(r["data"],media_type="application/octet-stream",headers={"Content-Disposition":"attachment; filename*=UTF-8''"+quote(r["name"].split("/")[-1],safe=""),"X-Content-Type-Options":"nosniff","Cache-Control":"no-store"})
    def project_editor(a,target='',data=None,error=None):
        try:x=p.web_get(target) if target else {}
        except ValueError:return render('项目',heading('项目不存在',link('/projects','返回项目',True)),True,404)
        data=data or {};v=lambda k,d='':data.get(k,x.get(k,d));st=s.settings();opts=data if data else x.get('options',{})
        enabled='enabled' in data if data else x.get('enabled',True)
        b='<div class="stack">'+err_banner(error)+hidden('project',target)+field('name','项目名称',v('name'),required=True,error=error)+field('repo','仓库 owner/repo',x['repo'] if target else v('repo'),required=True,error=error,readonly=bool(target))+field('branch','目标分支',x['branch'] if target else v('branch','main'),required=True,error=error,readonly=bool(target))
        if target:b+='<p class="muted">仓库与目标分支固定；更换请添加新项目。</p>'
        b+=field('token','GitHub Token（编辑时留空保留）',kind='password',required=not target,error=error)
        if error and data.get('token'):b+='<p class="notice-inline">令牌未回显；若需更新，请重新输入。</p>'
        b+=folded('Token 权限说明','<p>限定单个仓库：Contents 与 Pull requests 读写，Metadata 只读。令牌仅保存在 Hub，不发送给 WorkBuddy。</p>')+'<h3>项目约束与执行参数</h3>'+field('knowledge_bank','Hindsight 文档库 ID',v('knowledge_bank'),error=error)+area('rules','项目约束',v('rules'),error=error)+exec_fields(st,opts,error=error)+'<label class="check-label"><input type="checkbox" name="enabled" '+('checked' if enabled else '')+'> 启用项目</label></div>'
        return render('项目',heading('编辑项目' if target else '添加项目',link('/projects','返回项目',True))+panel('项目信息',form(a['csrf'],'/action',b,'保存项目')),True,400 if error else 200)
    @mcp.custom_route('/projects',methods=['GET'])
    @offload
    def projects(req):
        a=session(req)
        if not a:return login_redirect(req)
        target=req.query_params.get('edit','');adding=req.query_params.get('new')=='1'
        if target or adding:return project_editor(a,target)
        rows=[]
        for x in p.web_list():
            check=x['last_check'];check_text='<span class="status '+('ok' if check.get('ok') else 'fail')+'">'+('仓库及分支可读' if check.get('ok') else '检查失败')+'</span><p class="status-detail">'+e(check.get('message',''))+'</p><p class="status-detail">'+dt(check.get('time'))+'</p>' if check else '<span class="status">尚未检查</span>'
            rows.append('<tr><td><strong>'+e(x['name'])+'</strong><div class="project-row-meta">'+e(x['repo'])+' / '+e(x['branch'])+'</div></td><td data-label="状态"><span class="status '+('ok' if x['enabled'] else '')+'">'+('已启用' if x['enabled'] else '已停用')+'</span></td><td data-label="授权检查">'+check_text+'</td><td>'+action_group(link('/projects?edit='+quote(x['id']),'编辑',True),form(a['csrf'],'/action',hidden('check_project',x['id']),'检查授权',''))+'</td></tr>')
        body=heading('授权项目',link('/projects?new=1','＋ 添加项目',True,'primary'))+'<div class="panel">'+scroll_table(['项目 / 仓库','状态','授权检查','操作'],rows,'暂无项目，添加授权项目后即可分派项目任务。',label='授权项目')+'</div>'
        return render('项目',body)
    def pending_config(kind):
        fields=set(AP.MODEL_FIELDS if kind=='models' else AP.SETTINGS_FIELDS+AP.QUEUE_FIELDS+('paused',));rows=[]
        with s.web_db() as c:
            for row in c.execute("SELECT proposal_id,payload FROM mgmt_proposals WHERE operation='owner.config' AND state='awaiting_approval' AND expires>=? ORDER BY created DESC LIMIT 20",(now(),)):
                payload=json.loads(row['payload'])
                if set(payload)&fields:rows.append(link('/manage/approve/'+row['proposal_id'],'查看待确认变更'))
        return '<div class="notice-inline">有 '+str(len(rows))+' 项变更待确认：'+' · '.join(rows)+'</div>' if rows else ''
    def executors_page(req,a,data=None,error=None):
        snap=s.web_snapshot(catalog=True);r=snap['status'];st=snap['settings'];catalog=snap['catalog'];data=data or {}
        workers=''.join('<div class="executor-identity"><strong class="identity">Worker '+e(w['worker_version'] or '版本未上报')+'</strong><span class="muted">CLI '+e(w['version'] or '未知')+'</span><span class="muted">最近连接 '+dt(w['seen'])+'</span></div><p class="muted">'+e({'running':'执行中','catalog':'刷新模型中'}.get(w['info'],w['info']))+'</p>' for w in r['workers']) or '<p class="muted">没有近期 Worker 心跳。</p>'
        if any(w['worker_version']!=VERSION for w in r['workers']):workers+='<div class="error">Hub 与 Worker 版本不一致，请同时重建两个服务。</div>'
        refresh=catalog['latest_attempt'];observed=catalog.get('observed_at');refreshed='<p class="sub">最近成功刷新：'+dt(observed)+'</p>' if observed else '<p class="sub">尚无成功刷新记录。</p>'
        if refresh.get('status')=='unknown':refreshed+='<p class="sub">最近刷新顺序无法确定。</p>'
        if refresh.get('finished') and (refresh['finished']!=observed or refresh.get('status')=='failed'):refreshed+='<p class="sub">上次刷新尝试：'+dt(refresh['finished'])+'</p>'
        if refresh.get('error'):refreshed+='<p class="error">'+e(refresh['error'])+'</p>'
        if refresh.get('status')=='needs_recovery':refreshed+='<p class="notice-inline">模型刷新待核对，请前往管理页检查。</p>'
        if refresh.get('status') in ('queued','draining','running'):refreshed+='<p class="notice-inline">模型目录刷新中，完成后请刷新页面。</p>'
        help_body='<pre>cd /opt/b2k-agent-hub\ndocker compose exec --user 10001:10001 -e HOME=/home/buddy worker env -u WORKER_TOKEN -u HUB_INTERNAL_URL codebuddy</pre><p>登录后刷新模型；在线仅代表 Worker 已连接。</p><p>修复登录或额度后，在设置取消暂停并保存；若另有健康锁，须先按恢复证据处理。</p>'+form(a['csrf'],'/action',hidden('test')+request_field(),'提交最小调用测试（消耗积分）','')
        body=heading('执行器',link('/executors?help=1','登录与测试',True),'WorkBuddy')+'<div class="panel executor-info"><div><span class="status '+('ok' if r['workers'] else 'fail')+'">'+('已连接' if r['workers'] else '离线')+'</span>'+workers+refreshed+'</div><div class="actions">'+form(a['csrf'],'/action',hidden('catalog')+request_field(),'刷新账户模型（不发起推理）','')+'</div></div>'
        if req.query_params.get('help')=='1':body+=panel('登录与测试',help_body)
        else:body+='<noscript>'+panel('登录与测试',help_body)+'</noscript>'
        enabled=set(data.getlist('enabled_models')) if hasattr(data,'getlist') else set(st['enabled_models']);policy='model_policy' in data if data else st['model_policy'];current=data.get('model',st['model']);model_rows=[]
        for m in catalog['models']:
            on=m['id'] in enabled;rate=m.get('credits');label='已启用' if on and policy else '已勾选' if on else '未启用' if policy else '未勾选'
            model_rows.append('<tr><td><strong>'+e(m['name'])+'</strong><div class="model-id">'+e(m['id'])+'</div></td><td class="model-rate">'+e(rate if rate not in ('',None) else '未知')+'</td><td><label><input name="enabled_models" type="checkbox" value="'+e(m['id'])+'" '+('checked' if on else '')+' aria-label="'+e('勾选模型 '+m['name']+' · '+m['id'])+'"> <span data-model-label>'+label+'</span></label></td><td>'+((e(m['max_input'])+' token') if m.get('max_input') is not None else '')+'</td><td>'+e(', '.join(m.get('efforts',[])))+'</td></tr>')
        model_table='<div class="scroll" tabindex="0" aria-label="模型目录" role="region"><table class="model-table model-table-scroll"><thead><tr><th scope="col">模型 / ID</th><th scope="col">积分倍率</th><th scope="col">选择</th><th scope="col">最大输入</th><th scope="col">推理强度</th></tr></thead><tbody>'+(''.join(model_rows) or '<tr><td colspan="5" class="empty">尚未获取账户模型。</td></tr>')+'</tbody></table></div>'
        defaults=[('','CLI 默认')]+[(m['id'],m['name']+' · '+m['id']) for m in catalog['models']]
        if current and current not in {key for key,_ in defaults}:defaults.append((current,current+'（当前不可用）'))
        warning=err_banner(error)+('<div class="error">'+e(catalog['warning'])+'。请重新选择默认模型、窗口和推理强度。</div>' if catalog['warning'] else '')
        pending=pending_config('models') if https_management else ''
        model_select='<label class="field">默认模型<select name="model">'+''.join('<option value="'+e(key)+'" '+('selected ' if key==current else '')+('disabled' if policy and (not key or key not in enabled or key not in {m['id'] for m in catalog['models']}) else '')+'>'+e(label)+'</option>' for key,label in defaults)+'</select>'+error_for('model',error)+'</label>'
        fields=hidden('models')+request_field(data.get('request_id'))+'<div class="model-settings">'+model_select+field('context_window','全局上下文窗口',data.get('context_window',st['context_window']),required=True,error=error)+select('effort','全局推理强度',[("","CLI 默认")]+[(v,v) for v in EFFORTS],data.get('effort',st['effort']),error)+'<div class="field policy-field"><span>模型白名单</span><label class="check-label"><input name="model_policy" type="checkbox" '+('checked' if policy else '')+'> 仅使用已勾选模型</label></div></div>'+model_table+error_for('enabled_models',error)+'<div class="catalog-note">积分倍率来自账户模型目录，不等于实际任务积分。'+folded('模型说明','<p>Auto 和 Fast 的实际模型由 WorkBuddy 选择。关闭白名单不限制到勾选项。</p>')+'</div>'
        body+=pending+warning+'<div class="panel"><form data-model-form'+(' data-initial-draft="true"' if error else '')+' method="post" action="/action"><input type="hidden" name="csrf" value="'+e(a['csrf'])+'"><div class="panel-head model-policy-head"><h2>模型策略</h2><div class="actions"><span data-draft-state class="'+('state-unsaved' if error else 'state-saved')+'">'+('未保存' if error else '已保存')+'</span><button class="primary" type="submit" data-save>保存模型策略</button></div></div>'+fields+'</form></div>'
        return render('执行器',body,True,400 if error else 200)
    @mcp.custom_route('/executors',methods=['GET'])
    @offload
    def executors(req):
        a=session(req)
        if not a:return login_redirect(req)
        return executors_page(req,a)
    def settings_page(a,data=None,error=None):
        st=s.settings();data=data or {};v=lambda k:data.get(k,st[k]);paused=('paused' in data) if data else st['paused']
        if data and data.get('initial_paused') in ('0','1') and paused==(data['initial_paused']=='1'):
            paused=st['paused']  # unchanged draft follows the latest operator pause
        fields='<div class="stack">'+err_banner(error)+hidden('settings')+input_hidden('initial_paused',int(st['paused']))+request_field(data.get('request_id'))+'<div class="options">'+''.join(field(k,l,v(k),'number',True,error=error) for k,l in [('concurrency','并发上限（1–4）'),('daily_limit','每日任务数上限'),('timeout','单任务超时（秒）'),('log_retention_days','日志保留天数'),('git_change_limit','Git 变更文件数上限（1–64）')])+'</div><h3>执行参数</h3>'+exec_fields(st,data or st,inherit=False,include_model=False,error=error)+'<label class="check-label"><input type="checkbox" name="paused" '+('checked' if paused else '')+'> 暂停领取新任务</label></div>'
        deployed=deployment_settings()
        profile={"light":"轻量","standard":"标准","custom":"自定义"}[deployed["profile"]]
        effective=min(st["concurrency"],deployed["slots"])
        resources_line=panel("部署资源",'<dl class="details-list"><div><dt>配置档位</dt><dd>'+e(profile)+'</dd></div>'+
            '<div><dt>Hub / Worker</dt><dd>'+e(deployed["hub_memory"])+' / '+e(deployed["worker_memory"])+'</dd></div>'+
            '<div><dt>临时工作区</dt><dd>'+e(deployed["workspace"])+'</dd></div>'+
            '<div><dt>当前有效并发 / 本地槽位</dt><dd>'+str(effective)+' / '+str(deployed["slots"])+'</dd></div></dl>')
        storage=s.storage_status();stats=''.join('<div><dt>'+e({'input':'输入文件','output':'成果文件'}.get(k,k))+'</dt><dd>'+str(v['count'])+' 个 · '+e(bytes_text(v['bytes']))+'</dd></div>' for k,v in storage['files'].items());storage_line=panel('存储','<dl class="details-list"><div><dt>SQLite（数据库及 WAL）</dt><dd>'+e(bytes_text(storage['db_bytes']))+'</dd></div>'+stats+'</dl>'+folded('精确字节数','<p>SQLite（数据库及 WAL）：'+str(storage['db_bytes'])+' B</p>'+''.join('<p>'+e(k)+'：'+str(v['bytes'])+' B</p>' for k,v in storage['files'].items()))+'<p class="muted">附件、历史事件和未解决结果不随日志自动删除；请定期备份。</p>')
        return render('设置',heading('运行设置')+(pending_config('settings') if https_management else '')+panel('运行参数',form(a['csrf'],'/action',fields,'保存设置'))+resources_line+storage_line+panel('会话',form(a['csrf'],'/action',hidden('logout'),'退出登录','')),True,400 if error else 200)
    @mcp.custom_route('/settings',methods=['GET'])
    @offload
    def settings(req):
        a=session(req)
        if not a:return login_redirect(req)
        return settings_page(a)
    @mcp.custom_route('/connect',methods=['GET'])
    @offload
    def connect(req):
        a=session(req)
        if not a:return login_redirect(req)
        clients=[]
        for x in s.clients():
            clients.append('<tr><td><strong>'+e(x['name'])+'</strong>'+folded('客户端 ID','<code>'+e(x['id'])+'</code>')+'</td><td data-label="有效刷新令牌"><span class="status '+('ok' if x['active'] else '')+'">'+(str(x['active'])+' 个有效令牌' if x['active'] else '无有效刷新令牌')+'</span></td><td>'+link('/connect/revoke?client='+quote(x['id']),'撤销连接授权',True,'danger')+'</td></tr>')
        return render('连接',heading('MCP 接入')+panel('Streamable HTTP','<div class="copy-box"><input id="mcp-address" readonly aria-label="MCP 地址" value="'+e(base+'/mcp')+'"><button type="button" data-copy="mcp-address">复制</button></div><p>在支持自定义 MCP 的客户端添加此地址，按 OAuth 提示授权。</p>')+'<div class="panel"><div class="panel-head"><h2>已注册 MCP 客户端</h2></div>'+scroll_table(['客户端','凭据状态','操作'],clients,'暂无客户端',label='MCP 客户端')+'<div class="panel-body"><p class="muted">撤销连接后需重新连接；不会取消已提交任务。只撤管理权限请在管理页操作。</p></div></div>')
    @mcp.custom_route('/connect/revoke',methods=['GET'])
    @offload
    def connect_revoke(req):
        a=session(req)
        if not a:return login_redirect(req)
        x=next((x for x in s.clients() if x['id']==req.query_params.get('client')),None)
        if not x:return render('连接',heading('客户端不存在',link('/connect','返回接入',True)),True,404)
        return render('连接',heading('撤销连接授权',link('/connect','取消',True))+panel('确认撤销','<p>客户端：<strong>'+e(x['name'])+'</strong></p><p>撤销该客户端的连接权限，需重新连接；不会取消已提交任务。</p>'+folded('客户端 ID','<code>'+e(x['id'])+'</code>')+form(a['csrf'],'/action',hidden('revoke_client',x['id']),'确认撤销','danger')))
    OP_LABEL={'skills.install':'安装 / 启用 Skill','skills.disable':'禁用 Skill','skills.update':'更新 Skill','skills.remove':'移除 Skill','skills.rollback':'回滚 Skill','skills.verify':'核验 Skill','models.refresh':'刷新模型目录','models.configure':'修改模型策略','owner.config':'修改运行配置','settings.update':'修改设置','queue.configure':'调整并发','queue.pause':'暂停队列','queue.resume':'恢复队列','queue.clear_health':'解除健康锁','storage.inspect':'检查托管存储','cache.cleanup':'清理可重建缓存','operation.cancel':'取消管理操作','management.enable':'启用远程管理','management.disable':'关闭远程管理','client.revoke':'撤销连接授权'}
    STATE_LABEL={'succeeded':('ok','已完成'),'committed_confirmed':('ok','已完成'),'failed':('fail','失败'),'failed_no_effect':('fail','失败（未生效）'),'rolled_back_confirmed':('warn','已回滚'),'cancelled':('','已取消'),'cancelled_unapplied':('','已取消'),'expired_unapplied':('warn','已过期'),'queued':('warn','排队中'),'draining':('warn','等待队列排空'),'claimed_no_permit':('active','准备执行'),'permit_issued':('active','执行中'),'running':('active','执行中'),'needs_recovery':('fail','需要恢复'),'awaiting_approval':('warn','待确认')}
    GROUP_LABEL={'admin.read':'状态与操作记录','skills.read':'Skill 清单与核验','skills.write':'审核 Skill 管理','models.write':'模型目录与策略','config.read':'读取设置','config.write':'修改设置','queue.write':'队列管理','maintenance.read':'存储状态','maintenance.write':'清理缓存'}
    def op_label(op):return OP_LABEL.get(op,op)
    def mg_status(state,phase=None):
        cls,label=STATE_LABEL.get(phase or state,STATE_LABEL.get(state,('',state)))
        return '<span class="status '+e(cls)+'">'+e(label)+'</span>'
    def mg_form(a,operation,payload,label,style='',blocked=False):
        b=input_hidden('do','request')+input_hidden('operation',operation)+request_field()
        for k,v in payload.items():b+=input_hidden(k,v)
        if blocked:return '<button type="button" disabled title="当前状态不允许操作">'+e(label)+'</button>'
        return form(a['csrf'],'/manage/action',b,label,style)
    @mcp.custom_route('/manage',methods=['GET'])
    @offload
    def manage_page(req):
        if not https_management:return Response('HTTPS management unavailable',404)
        a=session(req)
        if not a:return login_redirect(req)
        try:v=management.owner_view(owner_key(req),summary=True)
        except ValueError:return RedirectResponse('/login',303)
        st=v['status'];w=st['worker'] or {};enabled=st['enabled'];notice=''
        if not w.get('compatible'):notice+='<div class="error">Worker 管理能力未核验。</div>'
        if st.get('admission')!='open':notice+='<div class="error">维护写栅栏：'+e({'freezing':'正在冻结','sealed':'已密封','recovery':'恢复中'}.get(st.get('admission'),st.get('admission')))+'</div>'
        if st.get('health_fence'):notice+='<div class="error">独立健康锁仍生效，请确认故障已修复。</div>'
        versions=' · '.join(x for x in ('Hub '+st['hub_version'],('Worker '+w['release']) if w.get('release') else '',('CLI '+w['cli_version']) if w.get('cli_version') else '') if x)
        toggle=link('/manage/confirm?do=enable&enabled='+str(int(not enabled)),'关闭远程管理' if enabled else '启用远程管理',True,'danger' if enabled else 'primary')
        body=heading('WorkBuddy 管理',link('/manage/audit','审计记录',True),'远程权限与执行环境')+notice+'<div class="panel management-status"><div><div class="management-title"><h2>远程管理</h2><span class="status '+('ok' if enabled else '')+'">'+('已启用' if enabled else '已关闭')+'</span><span class="muted">'+str(len(v['grants']))+' 个连接已授权</span></div><p class="sub">'+e(versions)+'</p></div>'+toggle+'</div>'
        if v['proposals']:
            prs=''.join('<li>'+link('/manage/approve/'+e(x['proposal_id']),op_label(x['operation']))+'　到期 '+dt(x['expires'])+'</li>' for x in v['proposals'])
            body+=panel('待确认操作','<ul class="plain-list">'+prs+'</ul>')
        grants=[]
        for g in v['grants']:
            groups=g['groups'] if isinstance(g['groups'],list) else json.loads(g['groups']);group_text='全部管理权限' if set(groups)==set(AP.GROUPS) else '、'.join(GROUP_LABEL.get(x,x) for x in groups)
            grants.append('<div class="grant"><div class="grant-info"><div><strong>'+e(g['client_name'])+'</strong><p class="grant-id">连接 …'+e(g['family_id'][-6:])+' <span class="status ok">'+('已配对' if g['authorization']=='paired' else 'OAuth 管理授权')+'</span></p></div>'+link('/manage/confirm?do=revoke&family_id='+quote(g['family_id']),'撤销管理权限',True,'danger')+'</div><div class="grant-details"><div><span>管理权限</span><b>'+e(group_text)+'</b></div><div><span>到期时间</span><b class="num">'+dt(g['expires'])+'</b></div></div>'+folded('连接详情','<p>连接 ID：<code>'+e(g['family_id'])+'</code></p><p>客户端 ID：<code>'+e(g['client_id'])+'</code></p><p>'+e('、'.join(GROUP_LABEL.get(x,x) for x in groups))+'</p>')+'</div>')
        pairing=form(a['csrf'],'/manage/action',input_hidden('do','pair_preview')+field('challenge','新连接配对码',required=True),'核对连接','') if enabled else ''
        grants_body=('<div class="rule"></div>'.join(grants) or '<p class="muted">暂无管理授权。普通任务连接不受影响。</p>')+('<div class="rule"></div>'+pairing+'<p class="sub">调用 manage_workbuddy(status) 获取配对码，无需重新连接。</p>' if enabled else '<p class="muted">先启用远程管理，再为连接配对授权。</p>')
        inv=v['inventory'].get('inventory') or {};g=inv.get('generation','');stale=v['inventory']['stale'];skillrows=[];blocked=stale or not w.get('compatible') or st.get('admission')!='open' or bool(st.get('health_fence'))
        for item in inv.get('skills',[]):
            name=item['skill_id'];pkg=AP.PACKAGE_DIGESTS[name];primary='';extra=mg_form(a,'skills.verify',{'skill_id':name},'验证发现','',blocked=not w.get('compatible') or st.get('admission')!='open')
            if g:
                fields={'skill_id':name,'expected_generation':g}
                if not item['enabled']:primary=mg_form(a,'skills.install',{**fields,'package_digest':pkg},'启用' if item['installed'] else '安装','',blocked)
                if item['enabled']:primary=mg_form(a,'skills.disable',fields,'禁用','',blocked)
                if item['installed']:extra+=mg_form(a,'skills.update',{**fields,'package_digest':pkg},'核准更新','',blocked)+mg_form(a,'skills.remove',fields,'移除','danger',blocked)
                extra+=mg_form(a,'skills.rollback',{**fields,'package_digest':pkg},'回滚','',blocked)
            label='已启用' if item['enabled'] else '已禁用' if item['installed'] else '未安装'
            skillrows.append('<div class="skillrow"><div class="skilltext"><strong>'+e(name)+'</strong><span class="status '+('ok' if item['enabled'] else '')+'">'+e(label)+'</span></div><div class="skillactions">'+primary+folded('更多操作',extra)+'</div></div>')
        skills='<div class="panel"><div class="panel-head"><h2>托管 Skills</h2><span class="status '+('warn' if stale else 'ok')+'">'+('清单已过期' if stale else '清单已上报')+'</span></div>'+(''.join(skillrows) or '<p class="empty">等待兼容 Worker 上报</p>')+'<div class="panel-body">'+( '<p class="notice-inline">等待新鲜 Worker 清单后再执行变更。</p>' if blocked else '')+folded('核验说明','<p>核验托管包字节与 ACP 发现，不代表模型实际调用。</p>')+'</div></div>'
        body+='<div class="mg-grid">'+panel('连接授权',grants_body,'<span class="muted">'+str(len(v['grants']))+' 个管理连接</span>')+skills+'</div>'
        queue=mg_form(a,'queue.resume',{},'恢复队列','',st.get('admission')!='open' or bool(st.get('health_fence'))) if st['operator_paused'] else mg_form(a,'queue.pause',{},'暂停队列','')
        body+='<div class="panel queue"><div><h2>队列与维护</h2><div class="compact-status"><span class="status '+('warn' if st['operator_paused'] else 'ok')+'">'+('操作员已暂停' if st['operator_paused'] else '未暂停')+'</span><span>维护锁：'+('未启用' if st['admission']=='open' else e(st['admission']))+'</span><span>健康锁：'+('生效' if st.get('health_fence') else '未启用')+'</span></div></div><div class="actions queue-actions">'+queue+mg_form(a,'models.refresh',{},'刷新模型目录','')+mg_form(a,'storage.inspect',{},'检查托管存储','')+'</div></div>'
        if st.get('health_fence'):body+=panel('健康锁恢复',mg_form(a,'queue.clear_health',{},'申请解除健康锁','danger'))
        ops=[]
        for x in v['operations']:
            b=link('/manage/operation/'+quote(x['operation_id']),'查看证据',True)
            if x['phase'] in ('queued','draining','claimed_no_permit'):b+=mg_form(a,'operation.cancel',{'operation_id':x['operation_id']},'取消（尚未发许可）','')
            ops.append('<tr><td>'+e(op_label(x['operation']))+'</td><td data-label="状态">'+mg_status(x['state'],x['phase'])+'</td><td data-label="时间">'+dt(x['created'])+'</td><td>'+action_group(b)+'</td></tr>')
        body+='<div class="panel"><div class="panel-head"><h2>最近管理操作</h2>'+link('/manage/audit','全部记录',True,'quiet')+'</div>'+scroll_table(['操作','状态','时间','详情'],ops,'暂无操作',label='管理操作')+'</div>'
        return render('管理',body+action_group(link('/executors','模型策略 / 积分倍率'),link('/settings','运行设置')))
    @mcp.custom_route('/manage/confirm',methods=['GET'])
    @offload
    def manage_confirm(req):
        if not https_management:return Response('HTTPS management unavailable',404)
        a=session(req)
        if not a:return login_redirect(req)
        v=management.owner_view(owner_key(req),summary=True);do=req.query_params.get('do')
        if do=='enable' and req.query_params.get('enabled') in ('0','1'):
            value=req.query_params['enabled'];enable=value=='1';enabled=v['status']['enabled']
            if enable==enabled:return render('管理',heading('管理状态已变化',link('/manage','返回管理',True)),True,409)
            title='启用远程管理' if enable else '关闭远程管理';desc='开启管理能力后，还需为指定连接配对授权。' if enable else '将撤销现有远程管理授权；普通任务连接及任务记录保留。'
            b=input_hidden('do','enable')+input_hidden('enabled',value)+input_hidden('nonce',owner_nonce(a['csrf'],'enable:'+value))
        elif do=='revoke':
            fam=req.query_params.get('family_id');g=next((g for g in v['grants'] if g['family_id']==fam),None)
            if not g:return render('管理',heading('该授权已变化',link('/manage','返回管理',True)),True,409)
            title='撤销管理权限';desc='客户端 '+g['client_name']+'，连接 …'+fam[-6:]+'。仅撤销管理权限，普通任务仍可用。'
            b=input_hidden('do','revoke')+input_hidden('family_id',fam)+input_hidden('nonce',owner_nonce(a['csrf'],'revoke:'+fam))
        else:return render('管理',heading('无效确认请求',link('/manage','返回管理',True)),True,400)
        b+=field('password','管理员密码',kind='password',required=True)
        return render('管理',heading(title,link('/manage','取消',True))+panel('确认操作','<p>'+e(desc)+'</p><p class="muted">此确认有效期为 2 分钟；过期后重新打开本页。</p>'+form(a['csrf'],'/manage/action',b,'确认'+title,'danger' if do=='revoke' or value=='0' else 'primary')))
    @mcp.custom_route('/manage/operation/{id}',methods=['GET'])
    @offload
    def manage_operation(req):
        if not https_management:return Response('HTTPS management unavailable',404)
        a=session(req)
        if not a:return login_redirect(req)
        try:x=management.owner_operation(owner_key(req),req.path_params['id'])
        except ValueError:return render('管理',heading('操作不存在或无权访问',link('/manage','返回管理',True)),True,404)
        result=x['result'];actions=''
        if x['operation']=='storage.inspect' and result.get('cache_plan_id') and result.get('reclaimable_count',0)>0:actions=mg_form(a,'cache.cleanup',{'cache_plan_id':result['cache_plan_id']},'申请清理可重建缓存','danger')
        if x['phase'] in ('queued','draining','claimed_no_permit'):actions+=mg_form(a,'operation.cancel',{'operation_id':x['operation_id']},'取消（尚未发许可）','')
        details='<p>'+mg_status(x['state'],x['phase'])+' · '+dt(x['created'])+'</p>'
        if 'reclaimable_count' in result:details+='<p>可重建缓存：'+e(result['reclaimable_count'])+' 个 · '+e(bytes_text(result.get('reclaimable_bytes',0)))+'</p>'
        details+=folded('技术状态','<p>state：<code>'+e(x['state'])+'</code> / phase：<code>'+e(x['phase'])+'</code></p>')+folded('完整结果 / 证据','<pre>'+e(json.dumps(result,ensure_ascii=False,indent=2))+'</pre>',True)+actions
        return render('管理',heading(op_label(x['operation']),link('/manage','返回管理',True))+panel('操作详情',details))
    @mcp.custom_route('/manage/approve/{id}',methods=['GET'])
    @offload
    def manage_approval(req):
        if not https_management:return Response('HTTPS management unavailable',404)
        a=session(req)
        if not a:return login_redirect(req)
        pid=req.path_params['id']
        try:v=management.owner_preview(owner_key(req),pid)
        except ValueError as exc:return render('管理',heading('操作已变化',link('/manage','返回管理',True))+err_banner(exc),True,409)
        b=input_hidden('do','approve')+input_hidden('proposal_id',pid)
        for k in ('expires','effect_digest','signature'):b+=input_hidden(k,v[k])
        b+=field('password','管理员密码（确认此项高风险操作）',kind='password',required=True)
        before,after=v['before'],v['after'];diff=[]
        if v['operation'] in ('owner.config','settings.update','models.configure','queue.configure','queue.pause','queue.resume'):
            labels={'model':'默认模型','enabled_models':'勾选模型','model_policy':'模型白名单','context_window':'上下文窗口','effort':'推理强度','max_turns':'最大回合数','context_mode':'上下文来源','concurrency':'并发上限','daily_limit':'每日任务上限','timeout':'超时','log_retention_days':'日志保留','git_change_limit':'Git 变更文件数上限','paused':'暂停领取'}
            for k in sorted(set(before)|set(after)):
                if before.get(k)!=after.get(k):diff.append('<tr><td>'+e(labels.get(k,k))+'</td><td data-label="当前">'+e(json.dumps(before.get(k),ensure_ascii=False))+'</td><td data-label="变更后">'+e(json.dumps(after.get(k),ensure_ascii=False))+'</td></tr>')
        diff_view=scroll_table(['设置项','当前','变更后'],diff,'无配置差异',label='待确认变更') if diff else '<p>操作：<strong>'+e(op_label(v['operation']))+'</strong></p>'
        exact=folded('完整当前状态','<pre>'+e(json.dumps(before,ensure_ascii=False,indent=2))+'</pre>',not diff)+folded('完整精确变更','<pre>'+e(json.dumps(after,ensure_ascii=False,indent=2))+'</pre>',not diff)
        body=heading('确认 '+op_label(v['operation']),link('/manage','返回管理',True))+'<div class="notice">仅批准以下精确变更。状态或版本变化后须重新确认。模型或别名价格可能变化；每日限额按任务数计。</div>'+panel('变更内容',diff_view+exact+'<p>确认有效期至 '+dt(v['expires'])+'。'+link('/manage/approve/'+quote(pid),'重新核对')+'</p>')+panel('批准或拒绝',form(a['csrf'],'/manage/action',b,'确认执行')+form(a['csrf'],'/manage/action',input_hidden('do','deny')+input_hidden('proposal_id',pid),'拒绝','danger'))
        return render('管理',body)
    @mcp.custom_route('/manage/audit',methods=['GET'])
    @offload
    def manage_audit(req):
        if not https_management:return Response('HTTPS management unavailable',404)
        a=session(req)
        if not a:return login_redirect(req)
        from .management import _actor_owner
        raw=req.query_params.get('cursor','0');cursor=int(raw) if raw.isdecimal() and len(raw)<19 else 0
        with s.web_db() as c:
            _actor_owner(c,owner_key(req))
            # Web displays a bounded four-column projection; the MCP audit
            # result budget must not shrink a page and invalidate its cursor.
            records=c.execute('SELECT seq,created,effect,state,target FROM mgmt_audit WHERE seq>? ORDER BY seq LIMIT 31',(cursor,)).fetchall()
            items=records[:30];last=items[-1]['seq'] if items else None;more=len(records)>30
            prev=c.execute('SELECT seq FROM mgmt_audit WHERE seq<=? ORDER BY seq DESC LIMIT 1 OFFSET 30',(cursor,)).fetchone() if cursor else None
        rows=['<tr><td>'+dt(x['created'])+'</td><td data-label="操作">'+e(op_label(x['effect']))+'</td><td data-label="状态">'+mg_status(x['state'])+'</td><td>'+e(x['target'])+'</td></tr>' for x in items]
        pagination='<div class="pagination"><span>本页 '+str(len(rows))+' 条记录</span><div class="actions">'+(link('/manage/audit?cursor='+str(prev[0] if prev else 0),'上一页',True) if cursor else '<button disabled>上一页</button>')+(link('/manage/audit?cursor='+str(last),'下一页',True) if more else '<button disabled>下一页</button>')+'</div></div>'
        return render('管理',heading('管理审计',link('/manage','返回管理',True))+'<div class="panel">'+scroll_table(['时间','操作','状态','对象'],rows,'暂无审计记录',label='管理审计')+pagination+'</div>')
    @mcp.custom_route("/manage/action",methods=["POST"])
    async def manage_action(req):
        if not strict_origin(req):return Response("HTTPS same-origin required",403)
        a=await asyncio.to_thread(session,req)
        if not a:return login_redirect(req)
        f=await bounded_form(req,AUTH_FORM_LIMIT)
        do=f.get("do")
        if not csrf(req,f,a) or any(len(f.getlist(k))!=1 for k in f.keys() if not (do=="pair_approve" and k=="manage_group")):return Response("Invalid management form",403)
        try:
            key=owner_key(req)
            if do in ("enable","revoke","approve","pair_approve"):
                if not owner_budget.take():return render("管理",heading("管理员确认过多",link("/manage","返回管理",True))+err_banner("请等待 60 秒后重新确认。"),True,429)
                if not equal(f.get("password"),oauth.password):return render("管理",heading("管理员确认失败",link("/manage","返回管理",True))+err_banner("管理员密码不正确，请重新核对。"),True,403)
            if do=="pair_preview":
                if set(f.keys())!={"csrf","do","challenge"}:raise ValueError("Invalid pairing form")
                challenge=str(f["challenge"]).strip()
                v=await asyncio.to_thread(management.owner_pair_preview,key,f["csrf"],challenge)
                detail=v["details"]
                b=input_hidden("do","pair_approve")+input_hidden("challenge",challenge)+input_hidden("nonce",v["nonce"])
                b+=management_fields()+field("password","管理员密码",kind="password",required=True)
                body='<h1>确认当前连接</h1><section><p>客户端：'+e(detail.get("client_name") or "MCP client")+'</p><p>客户端 ID：<code>'+e(detail["client_id"])+'</code></p><p>连接 ID：<code>'+e(detail["family_id"])+'</code></p><p>授权只适用于上方连接。高风险操作仍需确认。</p>'+form(a["csrf"],"/manage/action",b,"授予管理权限")+'</section><a href="/manage">取消</a>'
                return render("确认连接",body,active="管理")
            elif do=="pair_approve":
                if not {"csrf","do","challenge","nonce","password"}<=set(f.keys()) or set(f.keys())-{"csrf","do","challenge","nonce","password","manage_mode","manage_days","manage_group"}:raise ValueError("Invalid pairing form")
                groups,ttl=management_choices(f)
                await asyncio.to_thread(management.owner_pair_approve,key,f["csrf"],f["challenge"],f["nonce"],groups,ttl)
            elif do=="enable":
                if f.get("enabled") not in ("0","1"):raise ValueError("Invalid management toggle")
                await asyncio.to_thread(management.owner_enable,key,f["csrf"],f["enabled"]=="1",f["nonce"])
            elif do=="revoke":await asyncio.to_thread(management.owner_revoke,key,f["csrf"],f["family_id"],f["nonce"])
            elif do=="approve":await asyncio.to_thread(management.owner_approve,key,f["csrf"],f["proposal_id"],int(f["expires"]),f["effect_digest"],f["signature"])
            elif do=="deny":await asyncio.to_thread(management.owner_deny,key,f["csrf"],f["proposal_id"])
            elif do=="request":
                operation=str(f["operation"])
                payload={k:f[k] for k in ("skill_id","package_digest","expected_generation","cache_plan_id","operation_id") if k in f}
                if set(f.keys())-{"csrf","do","operation","request_id",*payload.keys()}:raise ValueError("Unknown management form field")
                result=await asyncio.to_thread(management.owner_request,key,f["csrf"],operation,payload,f["request_id"])
                return mg_redirect(result)
            else:raise ValueError("Unknown management action")
            return RedirectResponse("/manage",303)
        except (ValueError,KeyError,TypeError) as exc:
            text="确认已过期，请重新核对后再执行。" if "confirmation expired" in str(exc).lower() else str(exc)
            dest="/manage"
            if do=="enable" and f.get("enabled") in ("0","1"):dest="/manage/confirm?do=enable&enabled="+f["enabled"]
            elif do=="revoke" and AP.ID.fullmatch(str(f.get("family_id",""))):dest="/manage/confirm?do=revoke&family_id="+f["family_id"]
            elif do=="approve" and AP.ID.fullmatch(str(f.get("proposal_id",""))):dest="/manage/approve/"+f["proposal_id"]
            return render("管理",heading("管理操作未完成",link("/manage","返回管理",True))+err_banner(text)+link(dest,"重新核对" if dest!="/manage" else "返回管理",True),True,400)

    @mcp.custom_route("/action",methods=["POST"])
    async def action(req):
        a=await asyncio.to_thread(session,req)
        if not a:return login_redirect(req)
        if not origin_ok(req):return render("拒绝","<section>无效请求。</section>",True,403)
        f=await bounded_form(req,ACTION_FORM_LIMIT)
        if not csrf(req,f,a):return render("拒绝","<section>无效请求。</section>",True,403)
        if https_management and f.get("do") in ("catalog","models","settings","revoke_client") and not strict_origin(req):return render("拒绝","<section>需要 HTTPS 同源请求。</section>",True,403)
        return await apply_action(req,f)

    @offload
    def apply_action(req,f):
        try:
            op=f.get("do")
            if op=="submit":
                t=s.submit(f["title"],web_instruction(f["instruction"]),f["mode"],"web",project_id=f.get("project_id") or None,execution=read_exec(f),request_id=f.get("request_id") or None)
                return RedirectResponse(task_url(t["id"],back_params(f.get("back","/"))),303)
            if op=="catalog":
                if https_management:management.owner_catalog_refresh(owner_key(req),f["csrf"])
                else:s.catalog_request()
                return RedirectResponse("/executors",303)
            if op=="models":
                capabilities={k:f[k] for k in ("context_window","effort") if k in f}
                values=dict(enabled_models=f.getlist("enabled_models"),model=f.get("model",""),model_policy="model_policy" in f,**capabilities)
                if https_management:return mg_redirect(management.owner_legacy_request(owner_key(req),f["csrf"],values,f.get("request_id") or secrets.token_hex(16)),"/executors")
                s.configure(**values)
                return RedirectResponse("/executors",303)
            if op=="test":
                t=s.submit("WorkBuddy 调用测试","仅回复 B2K_OK，不调用任何工具，不读取文件。","text","web",execution={"max_turns":1,"context_mode":"independent"},request_id=f.get("request_id") or None)
                return RedirectResponse(task_url(t["id"],back_params(f.get("back","/"))),303)
            if op=="retry":
                t=s.retry(f["id"],request_id=f.get("request_id") or None);return RedirectResponse(task_url(t["id"],back_params(f.get("back","/"))),303)
            if op=="follow":
                t=s.follow_up(f["id"],web_instruction(f["instruction"]),"web",f.getlist("artifacts"),request_id=f.get("request_id") or None);return RedirectResponse(task_url(t["id"],back_params(f.get("back","/"))),303)
            if op=="check_project":
                p.check(f["id"]);return RedirectResponse("/projects",303)
            if op=="cancel":s.cancel(f["id"]);return RedirectResponse(task_url(f["id"],back_params(f.get("back","/"))),303)
            if op=="review":
                if f.get("verdict")=="pending":raise ValueError("请选择通过或需修改。")
                s.review(f["id"],f["verdict"],f.get("note",""))
                return RedirectResponse(task_url(f["id"],back_params(f.get("back","/"))),303)
            if op=="settings":
                values=dict(**{k:int(f[k]) for k in ("concurrency","daily_limit","timeout","log_retention_days")},**{**read_exec(f),"effort":f.get("effort","")})
                # Preserve an already-rendered legacy form without the new
                # field; current forms validate the owner's new value.
                if "git_change_limit" in f:values["git_change_limit"]=int(f["git_change_limit"])
                desired="paused" in f
                # A form that did not intentionally change the pause control
                # must not implicitly resume a queue or overwrite a newer pause.
                if f.get("initial_paused") not in ("0","1") or desired!=(f.get("initial_paused")=="1"):values["paused"]=desired
                if https_management:return mg_redirect(management.owner_legacy_request(owner_key(req),f["csrf"],values,f.get("request_id") or secrets.token_hex(16)),"/settings")
                s.configure(**values)
                return RedirectResponse("/settings",303)
            if op=="project":
                p.save(f["name"],f["repo"],f["branch"],f.get("token",""),f.get("rules",""),f.get("knowledge_bank",""),f.get("id") or None,read_exec(f), "enabled" in f)
                return RedirectResponse("/projects",303)
            if op=="revoke_client":s.revoke_client(f["id"]);return RedirectResponse("/connect",303)
            if op=="logout":
                s.auth_del("admin",hash_key(req.cookies.get("b2k_session","")))
                r=RedirectResponse("/login",303);r.delete_cookie("b2k_session");return r
            raise ValueError("Unknown action")
        except (ValueError,KeyError,TypeError) as exc:
            # Render the relevant form from the already validated owner request.
            # Passwords and GitHub tokens never enter a value attribute.
            a=session(req)
            if not a:return login_redirect(req)
            op=f.get("do")
            if op=="submit":return new_task_page(req,a,f,exc)
            if op=="models":return executors_page(req,a,f,exc)
            if op=="settings":return settings_page(a,f,exc)
            if op=="project":return project_editor(a,f.get("id",""),f,exc)
            if op in ("cancel","retry","follow","review") and AP.ID.fullmatch(str(f.get("id",""))):return task_detail_page(req,a,f["id"],f,exc)
            dest,label={"catalog":("/executors","返回执行器"),"test":("/executors","返回执行器"),"check_project":("/projects","返回项目"),"revoke_client":("/connect","返回接入"),"logout":("/settings","返回设置")}.get(op,("/","返回任务"))
            return render("操作失败",heading("操作未完成",link(dest,label,True))+err_banner(exc),True,400)
