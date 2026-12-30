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
from .auth import hash_key,equal
from .dispatch import offload
from .store import now, TERMINAL
from .options import EFFORTS,usage
from .uploads import bounded_body
from . import admin_protocol as AP
from .management import owner_nonce

CSS="""*{box-sizing:border-box}body{margin:0;background:#f4f6f8;color:#202b39;font:14px/1.55 system-ui,-apple-system,'Microsoft YaHei',sans-serif}header{background:#fff;border-right:1px solid #dce2eb;display:flex;flex-wrap:wrap;align-items:center;gap:5px;padding:14px 16px}header strong{font-size:17px;margin:0 4px 8px}header a{color:#43536b;text-decoration:none;padding:8px 11px;border-radius:5px}header a:hover,header a:focus-visible,header a[aria-current=page]{background:#e7eff6;color:#215f91}main{max-width:1100px;margin:24px auto;padding:0 18px;min-width:0}h1{font-size:23px;margin:0 0 16px;letter-spacing:-.3px}h2{font-size:16px;margin:0 0 12px}h1,code,p,td{overflow-wrap:anywhere}section{background:white;border:1px solid #dce2eb;border-radius:7px;padding:18px;margin:0 0 14px;min-width:0}label{display:block;font-weight:600;color:#43536b;margin:10px 0 4px;min-width:0}input,textarea,select{width:100%;max-width:100%;min-width:0;border:1px solid #cdd6e1;background:#fff;border-radius:5px;padding:9px;font:inherit;color:inherit}label input:not([type=checkbox]),label textarea,label select{display:block;margin-top:4px;font-weight:400}textarea{min-height:100px}input[type=checkbox]{width:auto}button,.button{display:inline-block;max-width:100%;border:1px solid transparent;border-radius:5px;background:#215f91;color:white;text-decoration:none;font:inherit;cursor:pointer;padding:8px 14px;margin-top:12px;text-align:center}button:hover,.button:hover{background:#17476e}button.secondary,.secondary button,.button.secondary{background:#fff;border-color:#cdd6e1;color:#215f91}button.danger,.danger button{background:#fff;border-color:#d8a5a5;color:#a22828}input:focus-visible,textarea:focus-visible,select:focus-visible,button:focus-visible,a:focus-visible,summary:focus-visible,.scroll:focus-visible{outline:2px solid #5183ad;outline-offset:2px}a{color:#215f91}table{width:100%;border-collapse:collapse}th,td{text-align:left;vertical-align:top;padding:11px 9px;border-bottom:1px solid #e7ebf1}th{color:#52647c;font-weight:600;white-space:nowrap}tr:last-child td{border-bottom:0}.scroll{overflow:auto;max-width:100%;min-width:0}.wide-table{min-width:590px}.model-table{min-width:580px}.model-table label{display:flex;align-items:center;gap:8px;margin:0;white-space:nowrap}.model-table .model-rate,.amount{font-weight:650;font-variant-numeric:tabular-nums;white-space:nowrap}.model-id{overflow-wrap:anywhere;color:#43536b;margin-top:3px}.metrics{display:grid;grid-template-columns:repeat(auto-fit,minmax(115px,1fr));gap:0;border:1px solid #dce2eb;background:#fff;border-radius:7px;margin:0 0 14px}.metric{padding:12px 14px;border-right:1px solid #e7ebf1}.metric:last-child{border:0}.metric b{display:block;font-size:20px;font-variant-numeric:tabular-nums;margin-top:4px}.muted,small{color:#65768d}.pill{display:inline-block;padding:3px 7px;border-radius:4px;background:#e8eef5;white-space:nowrap}.succeeded{background:#dcefe5;color:#22623e}.failed,.interrupted{background:#fae5e3;color:#9b332e}.running,.publishing{background:#dfe9fb;color:#245aa1}.error{color:#a22828;background:#fce9e8;padding:11px;border-radius:5px;margin:0 0 12px}.grid,.options{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:0 16px}.grid>*,.options>*{min-width:0}.align,.actions{display:flex;align-items:center;gap:9px;flex-wrap:wrap}.align{justify-content:space-between}.align h1,.align h2{margin:0}.align{margin:0 0 12px}.actions form,.actions details{margin:0}.actions button,.actions .button{margin:0}.actions details summary{color:#215f91}.actions details[open]{width:100%}.filters{display:flex;align-items:end;gap:8px;flex-wrap:wrap;margin-bottom:10px}.filters>*{flex:1;min-width:110px}.filters button{flex:0;min-width:65px}.filters label{margin-top:0}.readout{display:flex;gap:16px;flex-wrap:wrap;align-items:center;margin:0 0 10px}.readout p{margin:0}.login{max-width:440px;margin:8vh auto}pre{white-space:pre-wrap;overflow-wrap:anywhere;background:#f2f5fa;padding:12px;border-radius:5px;max-width:100%}details{margin:8px 0}summary{cursor:pointer;font-weight:600}.section-head{margin-top:20px;border-top:1px solid #e7ebf1;padding-top:16px}.plain-list{margin:0;padding-left:20px}.plain-list li{margin:6px 0}.task-table{min-width:610px}footer{color:#65768d;font-size:12px;padding:6px 0 22px}.auth header{position:static;width:auto}.auth main{max-width:600px}.auth .login{margin:8vh auto}@media(min-width:900px){body:not(.auth) header{position:fixed;left:0;top:0;bottom:0;width:176px;padding:23px 12px;flex-direction:column;align-items:stretch;flex-wrap:nowrap}body:not(.auth) main{margin:24px 27px 0 200px;max-width:1250px}}@media(max-width:899px){header strong{width:100%}main{margin:18px auto}}@media(max-width:600px){main{padding:0 10px}section{padding:12px}.grid,.options{grid-template-columns:1fr}.metric{padding:9px 10px}.metrics{grid-template-columns:repeat(2,minmax(0,1fr))}.metric:nth-child(2n){border-right:0}.metric:nth-child(-n+2){border-bottom:1px solid #e7ebf1}.task-table{min-width:0;display:block}.task-table thead{position:absolute;clip-path:inset(50%);width:1px;height:1px;overflow:hidden}.task-table tbody,.task-table tr{display:block}.task-table tr{display:grid;grid-template-columns:minmax(0,1fr) minmax(0,1fr);gap:3px 12px;padding:10px 0;border-bottom:1px solid #e7ebf1}.task-table tr:last-child{border-bottom:0}.task-table td{padding:2px 0;border:0;min-width:0}.task-table td:first-child{grid-column:1/-1;font-weight:600}.task-table td[colspan]{grid-column:1/-1}.task-table td[data-label]::before{content:attr(data-label);display:block;color:#65768d;font-size:12px}.task-table td.amount{white-space:normal}.task-table td:nth-child(5){grid-column:1/-1}.metrics .metric:last-child:nth-child(odd){grid-column:1/-1;border-top:1px solid #e7ebf1}.model-table{display:block;min-width:0}.model-table thead{position:absolute;clip-path:inset(50%);width:1px;height:1px;overflow:hidden}.model-table tbody{display:block}.model-table tr{display:grid;grid-template-columns:minmax(0,1fr) minmax(0,1fr);gap:6px 14px;padding:12px 0;border-bottom:1px solid #e7ebf1}.model-table tr:last-child{border-bottom:0}.model-table td{padding:2px 0;min-width:0;border:0}.model-table td:first-child,.model-table td[colspan]{grid-column:1/-1}.model-table td:nth-child(2)::before,.model-table td:nth-child(3)::before,.model-table td:nth-child(4):not(:empty)::before,.model-table td:nth-child(5):not(:empty)::before{display:block;color:#65768d;font-size:12px;font-weight:400}.model-table td:nth-child(2)::before{content:"积分倍率"}.model-table td:nth-child(3)::before{content:"启用状态"}.model-table td:nth-child(4):not(:empty)::before{content:"最大输入"}.model-table td:nth-child(5):not(:empty)::before{content:"推理强度"}.model-table td:empty{display:none}.model-table label{white-space:normal}.model-table .model-id{overflow-wrap:anywhere}.align{align-items:flex-start}}"""
LABEL={"queued":"排队中","running":"执行中","publishing":"发布中","succeeded":"成功","failed":"失败","cancelled":"已取消","interrupted":"中断"}
def e(v):return escape(str(v if v is not None else ""),quote=True)
def dt(t):return datetime.fromtimestamp(t,ZoneInfo("Asia/Shanghai")).strftime("%m-%d %H:%M:%S") if t else "—"
def status(v):return '<span class="pill '+e(v)+'">'+e(LABEL.get(v,v))+'</span>'
def task_credits(value):
    # Same sanitized CLI evidence as task detail and aggregate usage;
    # zero is a reported value, not a placeholder for missing accounting.
    recorded=usage(value)
    if "credits" not in recorded:return "未知"
    amount=recorded["credits"]
    return ("0" if amount==0 else str(amount))+("（部分）" if recorded["credit_status"]=="partial" else "")
def page(title,body,nav=True,httpcode=200,setup=False):
    # In browser form POSTs, no-referrer can turn Origin into "null".
    # strict-origin preserves same-origin CSRF protection and omits paths/query data.
    links=[("/","任务中心","任务"),("/executors","执行器","执行器")]
    if not setup:links += [("/projects","项目","项目"),("/manage","管理","管理")]
    links += [("/settings","设置","设置"),("/connect","接入","连接")]
    header='<header><strong>B2K Agent Hub</strong>'+(''.join('<a href="'+path+'"'+(' aria-current="page"' if title==active else '')+'>'+label+'</a>' for path,label,active in links) if nav else '')+'</header>'
    return HTMLResponse('<!doctype html><html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>'+e(title)+' · B2K Agent Hub</title><style>'+CSS+'</style><body class="'+('console' if nav else 'auth')+'">'+header+'<main>'+('<div class="error">临时 HTTP 测试模式：仅用于 WorkBuddy 测试，不要输入项目令牌或敏感数据。MCP 未启用。</div>' if setup else '')+body+'<footer>Agent Hub v'+VERSION+'</footer></main></body></html>',httpcode,headers={"Cache-Control":"no-store","X-Content-Type-Options":"nosniff","X-Frame-Options":"DENY","Content-Security-Policy":"default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'","Referrer-Policy":"strict-origin"})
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

def field(name,label,value="",kind="text",required=False):
    return f'<label>{e(label)}<input name="{e(name)}" type="{kind}" value="{e(value)}" {"required" if required else ""}></label>'
def area(name,label,value="",required=False):
    return f'<label>{e(label)}<textarea name="{e(name)}" {"required" if required else ""}>{e(value)}</textarea></label>'
def select(name,label,choices,value=""):
    return '<label>'+e(label)+'<select name="'+e(name)+'">'+''.join('<option value="'+e(v)+'" '+('selected' if str(v)==str(value) else '')+'>'+e(t)+'</option>' for v,t in choices)+'</select></label>'
def exec_fields(st,current=None,inherit=True,include_model=True,allow_project=True):
    current=current or {}
    def val(k):return current.get(k,"" if inherit else st[k])
    models=[(m["id"],m["name"]+" · "+m["id"]) for m in st["catalog"] if m["id"] in st["enabled_models"]]
    old=val("model")
    if old and old not in [i[0] for i in models]:models.append((old,old+"（未启用）"))
    model=select("model","模型",[( "","继承默认" if inherit else "CLI 默认")]+models,old) if include_model else ""
    return '<div class="options">'+model+field("context_window","上下文窗口（default / 64k / 128k / max）",val("context_window"))+field("max_turns","最大回合数",val("max_turns"),"number")+select("effort","推理强度",[("","继承 / CLI 默认")]+[(x,x) for x in EFFORTS],val("effort"))+select("context_mode","上下文来源",([("","继承默认")] if inherit else [])+([("project","精简项目上下文")] if allow_project else [])+[("independent","独立任务")],val("context_mode"))+'</div>'
def read_exec(f):
    return {k:(int(f[k]) if k=="max_turns" else str(f[k])) for k in ("model","context_window","max_turns","effort","context_mode") if f.get(k) not in ("",None)}
def scroll_table(headers,rows,empty="暂无记录",classes="wide-table"):
    return '<div class="scroll" tabindex="0" role="region" aria-label="表格"><table class="'+e(classes)+'"><thead><tr>'+''.join('<th>'+e(h)+'</th>' for h in headers)+'</tr></thead><tbody>'+(''.join(rows) or '<tr><td colspan="'+str(len(headers))+'">'+e(empty)+'</td></tr>')+'</tbody></table></div>'
def folded(label,body):return '<details><summary>'+e(label)+'</summary>'+body+'</details>'
def link(path,label,button=False):return '<a'+(' class="button secondary"' if button else '')+' href="'+e(path)+'">'+e(label)+'</a>'
def action_group(*forms):return '<div class="actions">'+''.join(forms)+'</div>'
def request_field():return '<input type="hidden" name="request_id" value="'+secrets.token_hex(16)+'">'
def hidden(op,id=""):
    return '<input type="hidden" name="do" value="'+e(op)+'"><input type="hidden" name="id" value="'+e(id)+'">'
def form(csrf,action,content,button):
    return '<form method="post" action="'+e(action)+'"><input type="hidden" name="csrf" value="'+e(csrf)+'">'+content+'<button>'+e(button)+'</button></form>'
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

def install_web(mcp,s,p,oauth,base,dev,setup=False,management=None):
    def render(title,body,nav=True,httpcode=200):return page(title,body,nav,httpcode,setup)
    https_management=not setup and base.startswith("https://") and management is not None
    def strict_origin(req):
        return https_management and req.headers.get("origin")==base and req.headers.get("host")==urlsplit(base).netloc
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

    # Global bounded password attempts. No account names or password in logs.
    attempts=[]
    def allowed():
        attempts[:]=[x for x in attempts if x>time.monotonic()-60]
        if len(attempts)>=10:return False
        attempts.append(time.monotonic());return True
    def session(req):
        token=req.cookies.get("b2k_session","")
        a=s.auth_get("admin",hash_key(token)) if token else None
        return a if a and a.get("origin")==base else None
    def csrf(req,fields,auth):
        return auth and equal(fields.get("csrf"),auth["csrf"]) and req.headers.get("origin",base)==base
    def login_page(message="",httpcode=200):
        return render("登录",'<div class="login"><section><h1>管理控制台</h1>'+('<div class="error">'+e(message)+'</div>' if message else '')+'<form method="post" action="/login">'+field("password","管理员密码",kind="password",required=True)+'<button>登录</button></form></section></div>',False,httpcode)
    @mcp.custom_route("/login",methods=["GET","POST"])
    async def login(req):
        if req.method=="GET":return login_page()
        if req.headers.get("origin",base)!=base:return login_page("请求来源与配置地址不一致，请使用正确域名并刷新页面后重试。",403)
        f=await bounded_form(req,AUTH_FORM_LIMIT)
        if not allowed():return login_page("登录尝试过多，请等待 60 秒后重试。",429)
        if not equal(f.get("password"),oauth.password):return login_page("管理员密码不正确。",401)
        token=secrets.token_urlsafe(32)
        await asyncio.to_thread(s.auth_put,"admin",hash_key(token),{"csrf":secrets.token_urlsafe(32),"origin":base},now()+86400)
        r=RedirectResponse("/",303);r.set_cookie("b2k_session",token,max_age=86400,httponly=True,secure=not dev,samesite="strict");return r
    @mcp.custom_route("/oauth/approve",methods=["GET","POST"])
    async def approve(req):
        request_id=req.query_params.get("request","")
        message="";httpcode=200
        if req.method=="POST":
            if req.headers.get("origin",base)!=base:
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
    @mcp.custom_route("/",methods=["GET"])
    @offload
    def dashboard(req):
        a=session(req)
        if not a:return RedirectResponse("/login",303)
        snap=s.web_snapshot(usage=True);r=snap["status"];c=r["counts"];settings=snap["settings"]
        u=snap["usage"];tot=u["totals"];cc=u["credit_status_counts"];nc=u["counter_reported_tasks"]
        credits=tot.get("credits");shown=task_credits({"credits":credits,"credit_status":"partial" if cc["partial"] or cc["unknown"] else "known"})
        metrics='<div class="metrics">'+''.join('<div class="metric">'+e(key)+'<b>'+e(value)+'</b></div>' for key,value in (("执行中",c.get("running",0)+c.get("publishing",0)),("排队",c.get("queued",0)),("今日任务",str(r["today_started"])+" / "+str(settings["daily_limit"])),("Worker","在线" if r["workers"] else "离线"),("今日已报告积分",shown)))+'</div>'
        choices=[] if setup else p.choices()
        options='<option value="">无项目</option>'+''.join('<option value="'+e(x["id"])+'">'+e(x["name"])+'</option>' for x in choices if x["enabled"])
        project_mode='' if setup else '<option value="project">GitHub 项目</option>'
        project_select='' if setup else '<label>关联项目<select name="project_id">'+options+'</select></label>'
        submit=form(a["csrf"],"/action",'<input type="hidden" name="do" value="submit">'+request_field()+field("title","任务名称",required=True)+area("instruction","执行要求",required=True)+'<label>任务类型<select name="mode"><option value="workspace">文件 / 工作区</option><option value="text">文本</option>'+project_mode+'</select></label>'+project_select+folded("执行参数",exec_fields(settings,allow_project=not setup)),"提交任务")
        q=req.query_params.get("q","");filter_status=req.query_params.get("status","");pid=req.query_params.get("project","")
        raw_offset=req.query_params.get("offset","0");offset=min(100000,int(raw_offset)) if len(raw_offset)<=10 and raw_offset.isdecimal() else 0
        filters='<form class="filters" method="get" action="/"><div>'+field("q","搜索任务",q)+'</div><div>'+select("status","状态",[("","全部")]+list(LABEL.items()),filter_status)+'</div>'+('' if setup else '<div>'+select("project","项目",[("","全部")]+[(x["id"],x["name"]) for x in choices],pid)+'</div>')+'<button>筛选</button></form>'
        # Credits in the list are still task-local CLI facts; never infer them from model rates.
        items=s.list(50,filter_status or None,offset,pid or None,q or None)
        rows=['<tr><td><a href="/task/'+e(x["id"] )+'">'+e(x["title"])+'</a></td><td data-label="状态">'+status(x["status"])+'</td><td data-label="请求模型">'+e(x["options"].get("model") or "CLI 默认")+'</td><td data-label="消耗积分" class="amount">'+e(task_credits(x["usage"]))+'</td><td data-label="创建时间">'+dt(x["created"])+'</td><td data-label="来源">'+e(x["origin"])+'</td></tr>' for x in items]
        usage_detail='<p>CLI 报告：'+str(u["reported_tasks"])+' / '+str(u["tasks"])+' 个任务；完整积分 '+str(cc["known"])+' · 部分 '+str(cc["partial"])+' · 未知 '+str(cc["unknown"])+'</p>'
        if "input_tokens" in tot:usage_detail+='<p>输入 '+e(tot["input_tokens"])+' token（'+str(nc["input_tokens"])+' 单）</p>'
        if "output_tokens" in tot:usage_detail+='<p>输出 '+e(tot["output_tokens"])+' token（'+str(nc["output_tokens"])+' 单）</p>'
        usage_detail+='<p>非完整账单；账户余额请在 WorkBuddy 查询。</p>'
        alerts=('<div class="error">维护锁生效，暂不可提交或领取任务。</div>' if r["maintenance"] else '')+('<div class="error">独立健康锁生效，请前往管理页核对故障。</div>' if r.get("health_fence") else '')+('<div class="error">队列已暂停。</div>' if settings["paused"] else '')
        query='q='+quote(q)+'&status='+quote(filter_status)+'&project='+quote(pid)+'&offset='
        pagination='<div class="actions">'+(link('/?'+query+str(max(0,offset-50)),"上一页") if offset else '')+(link('/?'+query+str(offset+50),"下一页") if len(items)==50 else '')+'</div>'
        body='<div class="align"><h1>任务中心</h1>'+link('/',"刷新")+'</div>'+alerts+metrics+'<section>'+folded("新建任务",submit)+'</section><section><div class="align"><h2>任务记录</h2>'+folded("今日用量明细",usage_detail)+'</div>'+filters+scroll_table(["任务","状态","请求模型","消耗积分","创建时间","来源"],rows,"暂无任务","task-table")+pagination+'</section>'
        return render("任务",body)
    @mcp.custom_route("/task/{id}",methods=["GET"])
    @offload
    def detail(req):
        a=session(req)
        if not a:return RedirectResponse("/login",303)
        try:t=s.web_task_detail(req.path_params["id"],req.query_params.get("log")=="1")
        except ValueError:return render("未找到","<section>任务不存在。</section>",True,404)
        fs=''.join('<li><a href="/artifact/'+e(f["id"])+'">'+e(f["name"])+'</a> · '+str(f["size"])+' B</li>' for f in t["artifacts"])
        actions=""
        if t["status"]=="running" and t["cancel"]:
            actions='<p class="muted">取消请求已提交，正在等待 Worker 确认。</p>'
        elif t["status"] in ("queued","running"):actions=form(a["csrf"],"/action",'<input type="hidden" name="do" value="cancel"><input type="hidden" name="id" value="'+e(t["id"])+'">',"取消任务")
        if t["status"]=="succeeded":
            verdict=select("verdict","验收结果",[("pending","待审查"),("accepted","通过"),("changes_requested","需修改")],t["review"])
            actions=form(a["csrf"],"/action",hidden("review",t["id"])+verdict+area("note","审查备注",t["review_note"]),"保存审查")
        if t["status"] in ("failed","cancelled","interrupted") and not (t["mode"]=="project" and t["base_commit"]):
            actions+=form(a["csrf"],"/action",hidden("retry",t["id"])+request_field(),"重新执行")
        if t["status"] in TERMINAL and (t["mode"]!="project" or (t["status"]=="succeeded" and t["delivery_commit"] and t["pr_url"])):
            checks=''.join('<label><input type="checkbox" name="artifacts" value="'+e(f["id"])+'" '+("checked" if t["mode"]!="project" else "")+'> '+e(f["name"])+'</label>' for f in t["artifacts"])
            actions+='<details><summary>续接任务（新会话 / 原草稿 PR）</summary>'+form(a["csrf"],"/action",hidden("follow",t["id"])+request_field()+area("instruction","追加要求",required=True)+checks,"提交续接")+'</details>'
        meta=folded("执行参数",'<pre>'+e(json.dumps(t["options"],ensure_ascii=False,indent=2))+'</pre>')+folded("任务要求",'<pre>'+e(t["instruction"])+'</pre>')
        if t["base_commit"]:
            meta+='<p>基线提交 <code>'+e(t["base_commit"][:12])+'</code></p>'
        if t["delivery_commit"]:
            meta+='<p>交付分支 <code>'+e(t["delivery_branch"])+'</code> · 提交 <code>'+e(t["delivery_commit"][:12])+'</code></p>'
        if t["handoff"]:meta+=folded("上下文快照",'<pre>'+e(t["handoff"])+'</pre>')
        recorded=usage(t["usage"])
        meta+='<h2 class="section-head">CLI 已报告用量</h2><p>'+(('实际报告模型：'+e(", ".join(recorded["actual_models"]))+'；') if recorded.get("actual_models") else '')+'已报告积分 '+e(task_credits(recorded))+'</p>'
        if recorded:meta+='<details><summary>计量详情</summary><pre>'+e(json.dumps(recorded,ensure_ascii=False,indent=2))+'</pre></details>'
        else:meta+='<p class="muted">该任务尚无可验证的用量记录。</p>'
        if t["parent_id"]:meta+='<p><a href="/task/'+e(t["parent_id"])+'">查看前序任务</a></p>'
        pr='<p><a href="'+e(t["pr_url"])+'">打开 GitHub 草稿 PR</a></p>' if t["pr_url"].startswith("https://github.com/") else ""
        return render(t["title"],'<div class="align">'+link('/',"返回任务")+status(t["status"])+'</div><h1>'+e(t["title"])+'</h1><section><p>'+dt(t["created"])+' · 请求模型 '+e(t["options"].get("model") or "CLI 默认")+' · 已报告积分 '+e(task_credits(recorded))+'</p>'+pr+('<div class="error">'+e(t["error"])+'</div>' if t["error"] else '')+'<h2>执行结果</h2><pre>'+e(t["summary"] or "暂无结果")+'</pre><h2>成果文件</h2>'+('<ul class="plain-list">'+fs+'</ul>' if fs else '<p>暂无成果文件</p>')+actions+'</section><section><h2>任务详情</h2>'+meta+('<details open><summary>执行日志</summary><pre>'+e(t.get('log',''))+'</pre></details>' if 'log' in t else '<p><a href="?log=1">按需查看日志</a></p>')+'</section>')
    @mcp.custom_route("/artifact/{id}",methods=["GET"])
    @offload
    def download(req):
        if not session(req):return RedirectResponse("/login",303)
        try:r=s.artifact(req.path_params["id"])
        except ValueError:return Response("Not found",404)
        return Response(r["data"],media_type="application/octet-stream",headers={"Content-Disposition":"attachment; filename*=UTF-8''"+quote(r["name"].split("/")[-1],safe=""),"X-Content-Type-Options":"nosniff","Cache-Control":"no-store"})
    @mcp.custom_route("/projects",methods=["GET"])
    @offload
    def projects(req):
        a=session(req)
        if not a:return RedirectResponse("/login",303)
        if setup:return Response("HTTPS project access required",404)
        target=req.query_params.get("edit","");adding=req.query_params.get("new")=="1"
        if target or adding:
            try:x=p.web_get(target) if target else {}
            except ValueError:return render("项目",'<section class="error">项目不存在。</section>'+link('/projects',"返回项目"),True,404)
            st=s.settings()
            b='<input type="hidden" name="do" value="project"><input type="hidden" name="id" value="'+e(x.get("id"))+'">'+field("name","项目名称",x.get("name"),required=True)+field("repo","仓库 owner/repo",x.get("repo"),required=True)+field("branch","目标分支",x.get("branch","main"),required=True)+field("token","细粒度 GitHub Token（编辑时留空保留）",kind="password",required=not x.get("id"))+folded("Token 权限说明",'<p>限定单个仓库：Contents 与 Pull requests 读写，Metadata 只读。令牌仅保存在 Hub，不发送给 WorkBuddy。</p>')+folded("项目约束与执行参数",field("knowledge_bank","Hindsight 文档库 ID",x.get("knowledge_bank"))+area("rules","项目约束",x.get("rules"))+exec_fields(st,x.get("options")))+'<label><input type="checkbox" name="enabled" '+("checked" if x.get("enabled",True) else "")+'> 启用项目</label>'
            return render("项目",'<div class="align"><h1>'+('编辑项目' if target else '添加项目')+'</h1>'+link('/projects',"返回项目")+'</div><section>'+form(a["csrf"],"/action",b,"保存项目")+'</section>')
        rows=[]
        for x in p.web_list():
            check=x["last_check"].get("message") or "尚未检查"
            rows.append('<tr><td><strong>'+e(x["name"])+'</strong><div>'+e(x["repo"])+' / '+e(x["branch"])+'</div></td><td>'+('已启用' if x['enabled'] else '已停用')+'</td><td>'+e(check)+'</td><td>'+action_group(link('/projects?edit='+quote(x['id']),"编辑",True),form(a['csrf'],'/action',hidden('check_project',x['id']),'检查授权'))+'</td></tr>')
        return render("项目",'<div class="align"><h1>授权项目</h1>'+link('/projects?new=1',"添加项目",True)+'</div><section>'+scroll_table(["项目 / 仓库","状态","授权检查","操作"],rows,"暂无项目")+'</section>')
    @mcp.custom_route("/executors",methods=["GET"])
    @offload
    def executors(req):
        a=session(req)
        if not a:return RedirectResponse("/login",303)
        snap=s.web_snapshot(catalog=True);r=snap["status"];st=snap["settings"];catalog=snap["catalog"]
        workers="</p><p>".join(
            "<strong>Worker "+e(w["worker_version"] or "版本未上报")+"</strong> · CLI "+e(w["version"] or "未知")+
            " · 最近连接 "+dt(w["seen"])+"<br>"+e({"running":"执行中","catalog":"刷新模型中"}.get(w["info"],w["info"]))
            for w in r["workers"]) or "离线"
        if any(w["worker_version"]!=VERSION for w in r["workers"]):
            workers+='</p><p class="error">请核对 Hub 与 Worker 版本，升级时需同时重建两个服务。'
        refresh=catalog["refresh"]
        observed=catalog.get('observed_at')
        refreshed=('<p>最近成功刷新：'+dt(observed)+'</p>' if observed else '')
        if refresh.get('finished') and refresh['finished']!=observed:refreshed+='<p>上次刷新尝试：'+dt(refresh['finished'])+'</p>'
        refresh_state=('<p class="error">'+e(refresh.get("error"))+'</p>' if refresh.get("error") else '')
        if refresh.get("status") in ("queued","running"):refresh_state+='<p>模型目录刷新中。</p>'
        body='<div class="align"><h1>执行器</h1>'+('<span class="pill succeeded">在线</span>' if r["workers"] else '<span class="pill failed">离线</span>')+'</div><section><div class="readout"><p>'+workers+'</p></div>'+refreshed+refresh_state+action_group(form(a["csrf"],"/action",hidden("catalog")+request_field(),"刷新账户模型（不发起推理）"),folded("登录与测试",'<pre>cd /opt/b2k-agent-hub\ndocker compose exec --user 10001:10001 -e HOME=/home/buddy worker env -u WORKER_TOKEN -u HUB_INTERNAL_URL codebuddy</pre><p>登录后刷新模型；在线仅代表 Worker 已连接。</p>'+form(a["csrf"],"/action",hidden("test")+request_field(),"提交最小调用测试（消耗积分）")))+'</section>'
        model_rows=[]
        for m in catalog["models"]:
            enabled=m["id"] in st["enabled_models"]
            rate=m.get("credits")
            model_rows.append('<tr><td><strong>'+e(m["name"])+'</strong><div class="model-id">'+e(m["id"])+'</div></td>'
                +'<td class="model-rate">'+e(rate if rate not in ("",None) else "未知")+'</td>'
                +'<td><label><input name="enabled_models" type="checkbox" value="'+e(m["id"])+'" '
                +('checked' if enabled else '')+' aria-label="'+e("启用模型 "+m["name"]+" · "+m["id"])+'"> '
                +("已启用" if enabled else "未启用")+'</label></td>'
                +'<td>'+((e(m["max_input"])+" token") if m.get("max_input") is not None else '')+'</td><td>'+e(", ".join(m.get("efforts",[])))+'</td></tr>')
        model_table=('<div class="scroll"><table class="model-table"><thead><tr><th scope="col">模型 / ID</th>'
                     '<th scope="col">积分倍率</th><th scope="col">启用状态</th><th scope="col">最大输入</th>'
                     '<th scope="col">推理强度</th></tr></thead><tbody>'+("".join(model_rows) or
                     '<tr><td colspan="5">尚未获取账户模型。</td></tr>')+'</tbody></table></div>')
        defaults=[("","CLI 默认")]+[(m["id"],m["name"]+" · "+m["id"]) for m in catalog["models"]]
        if st["model"] and st["model"] not in {key for key,_ in defaults}:
            defaults.append((st["model"],st["model"]+"（当前不可用）"))
        warning=('<p class="error">'+e(catalog["warning"])+'。请重新选择默认模型、窗口和推理强度。</p>'
                 if catalog["warning"] else "")
        fields=(hidden("models")+request_field()+model_table
                +'<div class="options">'+select("model","默认模型",defaults,st["model"])
                +field("context_window","全局上下文窗口",st["context_window"],required=True)
                +select("effort","全局推理强度",[("","CLI 默认")]+[(x,x) for x in EFFORTS],st["effort"])+'</div>'
                +'<label><input name="model_policy" type="checkbox" '+("checked" if st["model_policy"] or not st["enabled_models"] else "")+'> 强制使用勾选模型</label>')
        body+='<section><h2>模型策略</h2>'+warning+form(a["csrf"],"/action",fields,"保存模型策略")+folded("模型与积分说明",'<p>白名单仅允许勾选的模型。Auto 和 Fast 的实际模型由 WorkBuddy 选择；倍率不是任务实际积分。</p>')+'</section>'
        return render("执行器",body)
    @mcp.custom_route("/settings",methods=["GET"])
    @offload
    def settings(req):
        a=session(req)
        if not a:return RedirectResponse("/login",303)
        st=s.settings()
        body='<input type="hidden" name="do" value="settings">'+request_field()+'<div class="options">'+''.join(field(k,l,st[k],"number",True) for k,l in [("concurrency","并发上限（1–4）"),("daily_limit","每日任务数上限"),("timeout","单任务超时（秒）"),("log_retention_days","日志保留天数")])+'</div>'+folded("高级执行参数",exec_fields(st,inherit=False,include_model=False,allow_project=not setup))+'<label><input type="checkbox" name="paused" '+('checked' if st["paused"] else '')+'> 暂停领取新任务</label>'
        storage=s.storage_status()
        stats=''.join('<li>'+e(k)+'：'+str(v["count"])+' 个，'+str(v["bytes"])+' B</li>' for k,v in storage["files"].items())
        storage_line='<section><h2>存储</h2><p>SQLite（数据库及 WAL） '+str(storage["db_bytes"])+' B</p><ul>'+stats+'</ul><p>附件、历史事件和未解决结果不随日志自动删除；请定期备份。</p></section>'
        return render("设置",'<h1>运行设置</h1><section>'+form(a["csrf"],"/action",body,"保存设置")+'</section>'+storage_line+'<section><h2>会话</h2>' +form(a["csrf"],"/action",'<input type="hidden" name="do" value="logout">',"退出登录")+'</section>')
    @mcp.custom_route("/connect",methods=["GET"])
    @offload
    def connect(req):
        a=session(req)
        if not a:return RedirectResponse("/login",303)
        if setup:return render("连接",'<h1>MCP 接入</h1><section><h2>暂未启用</h2><p>准备好 HTTPS 域名并关闭外部及本机入站入口后，在安装目录执行：</p><pre>HUB_BASE_URL=https://你的域名 bash install.sh --upgrade-auto --confirm-ingress-blocked --https</pre><p>任务和 WorkBuddy 登录目录保留；管理员密码将重新生成。</p></section>')
        clients=''.join('<tr><td>'+e(x["name"])+'<br><small>'+e(x["id"])+'</small></td><td>'+str(x["active"])+'</td><td>'+form(a["csrf"],"/action",hidden("revoke_client",x["id"]),"撤销连接授权")+'</td></tr>' for x in s.clients())
        return render("连接",'<h1>MCP 接入</h1><section><h2>Streamable HTTP</h2><pre>'+e(base+'/mcp')+'</pre><p>在支持自定义 MCP 的客户端添加此地址，按 OAuth 提示输入管理员密码授权。</p></section><section><h2>已注册 MCP 客户端</h2><p>撤销连接后需重新连接；不会取消已提交任务。只撤管理权限请在管理页操作。</p><div class="scroll"><table><thead><tr><th>客户端</th><th>有效刷新令牌</th><th>操作</th></tr></thead><tbody>'+(clients or '<tr><td colspan="3">暂无客户端</td></tr>')+'</tbody></table></div></section>')
    def mg_form(a,operation,payload,label):
        b=input_hidden("do","request")+input_hidden("operation",operation)+request_field()
        for k,v in payload.items():b+=input_hidden(k,v)
        return form(a["csrf"],"/manage/action",b,label)
    @mcp.custom_route("/manage",methods=["GET"])
    @offload
    def manage_page(req):
        if not https_management:return Response("HTTPS management unavailable",404)
        a=session(req)
        if not a:return RedirectResponse("/login",303)
        try:v=management.owner_view(owner_key(req),summary=True)
        except ValueError:return RedirectResponse("/login",303)
        st=v["status"];w=st["worker"] or {};enabled=st["enabled"]
        nonce=owner_nonce(a["csrf"],"enable:"+str(int(not enabled)))
        label="远程管理已开启" if enabled else "远程管理已关闭"
        toggle=form(a["csrf"],"/manage/action",input_hidden("do","enable")+input_hidden("enabled",int(not enabled))+input_hidden("nonce",nonce)+field("password","管理员密码",kind="password",required=True),"关闭远程管理" if enabled else "启用远程管理")
        flag='远程管理已开启' if enabled else '远程管理已关闭'
        versions=' · '.join(x for x in ('Hub '+st["hub_version"],('Worker '+w['release']) if w.get('release') else '',('CLI '+w['cli_version']) if w.get('cli_version') else '') if x)
        notice=''
        if not w.get("compatible"):notice+='<div class="error">Worker 管理能力未核验。</div>'
        if st.get("admission")!="open":notice+='<div class="error">维护写栅栏：'+e(st.get("admission"))+'</div>'
        if st.get("health_fence"):notice+='<div class="error">独立健康锁仍生效，请确认故障已修复。</div>'
        body='<div class="align"><h1>WorkBuddy 管理</h1>'+link('/manage/audit',"审计记录")+'</div>'+notice+'<section><div class="align"><h2>管理权限</h2><span class="pill '+("succeeded" if enabled else "failed")+'">'+e(flag)+'</span></div><div class="readout"><p>'+e(versions)+'</p><p>已授权连接 '+str(len(v['grants']))+'</p></div>'+folded("关闭远程管理" if enabled else "启用远程管理",'<p>开关不会自动授予任何连接管理权限。</p>'+toggle)+'</section>'
        prs=''.join('<li><a href="/manage/approve/'+e(x["proposal_id"])+'">'+e(x["operation"])+'</a> · '+dt(x["expires"])+'</li>' for x in v["proposals"])
        if prs:body+='<section><h2>待确认操作</h2><ul class="plain-list">'+prs+'</ul></section>'
        grants=[]
        for g in v["grants"]:
            revoke_nonce=owner_nonce(a["csrf"],"revoke:"+g["family_id"])
            revoke=form(a["csrf"],"/manage/action",input_hidden("do","revoke")+input_hidden("family_id",g["family_id"])+input_hidden("nonce",revoke_nonce)+field("password","管理员密码",kind="password",required=True),"撤销管理权限（保留任务）")
            groups=g["groups"] if isinstance(g["groups"],list) else json.loads(g["groups"])
            grants.append('<tr><td><strong>'+e(g["client_name"])+'</strong>'+folded("连接详情",'<p>连接 '+e(g["family_id"])+'</p><p>客户端 '+e(g["client_id"])+'</p><p>'+e(" · ".join(groups))+'</p>')+'</td><td>'+('已配对' if g["authorization"]=="paired" else 'OAuth 管理授权')+'</td><td>'+dt(g["expires"])+'</td><td>'+folded("撤销管理权限",'<div class="danger">'+revoke+'</div>')+'</td></tr>')
        pairing=form(a["csrf"],"/manage/action",input_hidden("do","pair_preview")+field("challenge","当前 MCP 连接的配对码",required=True),"核对连接") if enabled else ""
        body+='<section><h2>连接管理授权</h2>'+('<p>调用 manage_workbuddy(status) 获取配对码。无需重新连接。</p>'+pairing if enabled else '')+scroll_table(["连接","授权状态","到期时间","操作"],grants,"暂无管理授权")+'</section>'
        inv=v["inventory"].get("inventory") or {};g=inv.get("generation","");skillrows=[]
        for item in inv.get("skills",[]):
            name=item["skill_id"];pkg=AP.PACKAGE_DIGESTS[name];primary='';extra=mg_form(a,"skills.verify",{"skill_id":name},"验证发现")
            if g:
                fields={"skill_id":name,"expected_generation":g}
                if not item["enabled"]:primary=mg_form(a,"skills.install",{**fields,"package_digest":pkg},"安装 / 启用")
                if item["enabled"]:primary=mg_form(a,"skills.disable",fields,"禁用")
                if item["installed"]:extra+=mg_form(a,"skills.update",{**fields,"package_digest":pkg},"核准更新")+'<div class="danger">'+mg_form(a,"skills.remove",fields,"移除")+'</div>'
                extra+=mg_form(a,"skills.rollback",{**fields,"package_digest":pkg},"回滚")
            skillrows.append('<tr><td><strong>'+e(name)+'</strong></td><td>'+('已启用' if item["enabled"] else '已禁用' if item["installed"] else '未安装')+'</td><td>'+action_group(primary,folded("更多操作",extra))+'</td></tr>')
        body+='<section><h2>托管 Skills</h2>'+('<p class="error">Worker 清单已过期</p>' if v["inventory"]["stale"] else '')+scroll_table(["Skill","状态","操作"],skillrows,"等待兼容 Worker 上报")+folded("核验说明",'<p>核验托管包字节与 ACP 发现，不代表模型实际调用。</p>')+'</section>'
        queue_action=mg_form(a,"queue.resume",{},"恢复队列") if st['operator_paused'] else mg_form(a,"queue.pause",{},"暂停队列")
        body+='<section><h2>队列与维护</h2><div class="readout"><p>操作员暂停：'+('是' if st["operator_paused"] else '否')+'</p><p>写栅栏 '+e(st["admission"])+'</p></div>'+action_group(queue_action,mg_form(a,"models.refresh",{},"刷新模型目录"),mg_form(a,"storage.inspect",{},"检查托管存储"))
        if st.get("health_fence"):body+=folded("解除健康锁",mg_form(a,"queue.clear_health",{},"申请解除健康锁"))
        body+='<div class="actions">'+link('/executors',"模型策略 / 积分倍率")+link('/settings',"运行设置")+'</div></section>'
        ops=[]
        for x in v["operations"]:
            b=link('/manage/operation/'+quote(x["operation_id"]),"查看证据",True)
            if x['phase'] in ('queued','draining','claimed_no_permit'):b+=mg_form(a,"operation.cancel",{"operation_id":x["operation_id"]},"取消（尚未发许可）")
            ops.append('<tr><td>'+e(x["operation"])+'</td><td>'+e(x["state"])+' / '+e(x["phase"])+'</td><td>'+dt(x["created"])+'</td><td>'+action_group(b)+'</td></tr>')
        return render("管理",body+'<section><h2>最近管理操作</h2>'+scroll_table(["操作","状态","时间","详情"],ops,"暂无操作")+'</section>')
    @mcp.custom_route("/manage/operation/{id}",methods=["GET"])
    @offload
    def manage_operation(req):
        if not https_management:return Response("HTTPS management unavailable",404)
        a=session(req)
        if not a:return RedirectResponse("/login",303)
        try:x=management.owner_operation(owner_key(req),req.path_params["id"])
        except ValueError:return render("管理",'<section class="error">操作不存在或无权访问。</section>'+link('/manage',"返回管理"),True,404)
        result=x['result'];actions=''
        if x['operation']=='storage.inspect' and result.get('cache_plan_id') and result.get('reclaimable_count',0)>0:
            actions='<div class="danger">'+mg_form(a,"cache.cleanup",{"cache_plan_id":result["cache_plan_id"]},"申请清理可重建缓存")+'</div>'
        if x['phase'] in ('queued','draining','claimed_no_permit'):actions+=mg_form(a,"operation.cancel",{"operation_id":x["operation_id"]},"取消（尚未发许可）")
        return render("管理",'<div class="align"><h1>'+e(x['operation'])+'</h1>'+link('/manage',"返回管理")+'</div><section><p>'+e(x['state'])+' / '+e(x['phase'])+' · '+dt(x['created'])+'</p><h2>结果 / 证据</h2><pre>'+e(json.dumps(result,ensure_ascii=False,indent=2))+'</pre>'+actions+'</section>')
    @mcp.custom_route("/manage/approve/{id}",methods=["GET"])
    @offload
    def manage_approval(req):
        if not https_management:return Response("HTTPS management unavailable",404)
        a=session(req)
        if not a:return RedirectResponse("/login",303)
        pid=req.path_params["id"]
        try:v=management.owner_preview(owner_key(req),pid)
        except ValueError as exc:return render("操作已变化",'<section>'+e(exc)+'</section><a href="/manage">返回</a>',True,409)
        b=input_hidden("do","approve")+input_hidden("proposal_id",pid)
        for k in ("expires","effect_digest","signature"):b+=input_hidden(k,v[k])
        b+=field("password","管理员密码（确认此项高风险操作）",kind="password",required=True)
        return render("确认管理操作",'<h1>确认 '+e(v["operation"])+'</h1><section><p>仅批准以下精确变更，状态或版本变化后须重新确认。</p><p class="muted">'+e(v["fee_warning"])+'</p><h2>当前</h2><pre>'+e(json.dumps(v["before"],ensure_ascii=False,indent=2))+'</pre><h2>变更</h2><pre>'+e(json.dumps(v["after"],ensure_ascii=False,indent=2))+'</pre>'+form(a["csrf"],"/manage/action",b,"确认执行")+form(a["csrf"],"/manage/action",input_hidden("do","deny")+input_hidden("proposal_id",pid),"拒绝")+'</section>')
    @mcp.custom_route("/manage/audit",methods=["GET"])
    @offload
    def manage_audit(req):
        if not https_management:return Response("HTTPS management unavailable",404)
        a=session(req)
        if not a:return RedirectResponse("/login",303)
        from .management import _actor_owner
        raw=req.query_params.get("cursor","0");cursor=int(raw) if raw.isdecimal() and len(raw)<19 else 0
        with s.db() as c:r=management._read(c,_actor_owner(c,owner_key(req)),"audit.list",{"cursor":cursor,"limit":30})
        rows=''.join('<tr><td>'+dt(x["created"])+'</td><td>'+e(x["effect"])+'</td><td>'+e(x["state"])+'</td><td>'+e(x["target"])+'</td></tr>' for x in r["items"])
        return render("审计",'<h1>管理审计</h1><section><div class="scroll"><table class="wide-table"><thead><tr><th>时间</th><th>操作</th><th>状态</th><th>对象</th></tr></thead><tbody>'+rows+'</tbody></table></div><p><a href="/manage/audit?cursor='+e(r["next_cursor"] or cursor)+'">下一页</a> · <a href="/manage">返回管理</a></p></section>')
    @mcp.custom_route("/manage/action",methods=["POST"])
    async def manage_action(req):
        if not strict_origin(req):return Response("HTTPS same-origin required",403)
        a=await asyncio.to_thread(session,req)
        if not a:return RedirectResponse("/login",303)
        f=await bounded_form(req,AUTH_FORM_LIMIT)
        do=f.get("do")
        if not csrf(req,f,a) or any(len(f.getlist(k))!=1 for k in f.keys() if not (do=="pair_approve" and k=="manage_group")):return Response("Invalid management form",403)
        try:
            key=owner_key(req)
            if do in ("enable","revoke","approve","pair_approve"):
                if not allowed() or not equal(f.get("password"),oauth.password):return render("拒绝","<section>管理员确认失败。</section>",True,403)
            if do=="pair_preview":
                if set(f.keys())!={"csrf","do","challenge"}:raise ValueError("Invalid pairing form")
                challenge=str(f["challenge"]).strip()
                v=await asyncio.to_thread(management.owner_pair_preview,key,f["csrf"],challenge)
                detail=v["details"]
                b=input_hidden("do","pair_approve")+input_hidden("challenge",challenge)+input_hidden("nonce",v["nonce"])
                b+=management_fields()+field("password","管理员密码",kind="password",required=True)
                body='<h1>确认当前连接</h1><section><p>客户端：'+e(detail.get("client_name") or "MCP client")+'</p><p>客户端 ID：<code>'+e(detail["client_id"])+'</code></p><p>连接 ID：<code>'+e(detail["family_id"])+'</code></p><p>授权只适用于上方连接。高风险操作仍需确认。</p>'+form(a["csrf"],"/manage/action",b,"授予管理权限")+'</section><a href="/manage">取消</a>'
                return render("确认连接",body)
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
        except (ValueError,KeyError,TypeError) as exc:return render("管理操作失败",'<section class="error">'+e(exc)+'</section><a href="/manage">返回管理</a>',True,400)

    @mcp.custom_route("/action",methods=["POST"])
    async def action(req):
        a=await asyncio.to_thread(session,req)
        if not a:return RedirectResponse("/login",303)
        if req.headers.get("origin",base)!=base:return render("拒绝","<section>无效请求。</section>",True,403)
        f=await bounded_form(req,ACTION_FORM_LIMIT)
        if not csrf(req,f,a):return render("拒绝","<section>无效请求。</section>",True,403)
        if https_management and f.get("do") in ("catalog","models","settings","revoke_client") and not strict_origin(req):return render("拒绝","<section>需要 HTTPS 同源请求。</section>",True,403)
        return await apply_action(req,f)

    @offload
    def apply_action(req,f):
        try:
            op=f.get("do")
            if setup and (op in ("project","check_project") or (op=="submit" and (f.get("mode")=="project" or f.get("project_id")))):
                raise ValueError("HTTPS mode required for GitHub projects")
            if op=="submit":
                t=s.submit(f["title"],f["instruction"],f["mode"],"web",project_id=f.get("project_id") or None,execution=read_exec(f),request_id=f.get("request_id") or None)
                return RedirectResponse("/task/"+t["id"],303)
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
                return RedirectResponse("/task/"+t["id"],303)
            if op=="retry":
                t=s.retry(f["id"],request_id=f.get("request_id") or None);return RedirectResponse("/task/"+t["id"],303)
            if op=="follow":
                t=s.follow_up(f["id"],f["instruction"],"web",f.getlist("artifacts"),request_id=f.get("request_id") or None);return RedirectResponse("/task/"+t["id"],303)
            if op=="check_project":
                p.check(f["id"]);return RedirectResponse("/projects",303)
            if op=="cancel":s.cancel(f["id"]);return RedirectResponse("/task/"+f["id"],303)
            if op=="review":
                if f.get("verdict")=="pending":raise ValueError("请选择通过或需修改。")
                s.review(f["id"],f["verdict"],f.get("note",""))
                return RedirectResponse("/task/"+f["id"],303)
            if op=="settings":
                values=dict(**{k:int(f[k]) for k in ("concurrency","daily_limit","timeout","log_retention_days")},paused="paused" in f,**{**read_exec(f),"effort":f.get("effort","")})
                if https_management:return mg_redirect(management.owner_legacy_request(owner_key(req),f["csrf"],values,f.get("request_id") or secrets.token_hex(16)),"/settings")
                s.configure(**values)
                return RedirectResponse("/settings",303)
            if op=="project":
                p.save(f["name"],f["repo"],f["branch"],f.get("token",""),f.get("rules",""),f.get("knowledge_bank",""),f.get("id") or None,read_exec(f), "enabled" in f)
                return RedirectResponse("/projects",303)
            if op=="revoke_client" and not setup:s.revoke_client(f["id"]);return RedirectResponse("/connect",303)
            if op=="logout":
                s.auth_del("admin",hash_key(req.cookies.get("b2k_session","")))
                r=RedirectResponse("/login",303);r.delete_cookie("b2k_session");return r
            raise ValueError("Unknown action")
        except (ValueError,KeyError,TypeError) as exc:return render("操作失败",'<section class="error">'+e(exc)+'</section><a href="/">返回</a>',True,400)
