"""Small server-rendered owner console; no frontend build or external assets."""
from html import escape
from urllib.parse import quote
import secrets,time
from datetime import datetime
from zoneinfo import ZoneInfo
from starlette.responses import HTMLResponse, RedirectResponse, Response
from .auth import hash_key,equal
from .store import now

CSS="""*{box-sizing:border-box}body{margin:0;background:#f4f6f9;color:#182538;font:14px/1.6 system-ui,-apple-system,'Microsoft YaHei',sans-serif}header{background:#152338;color:#fff;padding:17px max(22px,calc((100vw - 1100px)/2));display:flex;align-items:center;gap:28px;flex-wrap:wrap}header strong{font-size:18px;letter-spacing:.2px}header a{color:#c9d5e5;text-decoration:none}header a:hover{color:white}main{max-width:1100px;margin:32px auto;padding:0 20px}h1{font-size:26px;margin:0 0 19px}h2{font-size:17px;margin:0 0 16px}section{background:white;border:1px solid #dce2eb;border-radius:9px;padding:21px;margin-bottom:18px}label{display:block;color:#44556b;font-weight:600;margin:12px 0 4px}input,textarea,select{width:100%;border:1px solid #cdd6e1;background:#fff;border-radius:5px;padding:9px;font:inherit;color:inherit}textarea{min-height:100px}input[type=checkbox]{width:auto}button{background:#263e61;color:white;border:0;border-radius:5px;padding:9px 15px;font:inherit;cursor:pointer;margin-top:12px}button:hover{background:#142d4f}a{color:#305e9b}table{width:100%;border-collapse:collapse}th,td{text-align:left;border-bottom:1px solid #e7ebf1;padding:12px 8px;vertical-align:top}th{color:#52647c;font-size:13px}tr:last-child td{border-bottom:0}.scroll{overflow:auto}.metrics{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:12px;margin-bottom:18px}.metric{border:1px solid #dce2eb;background:white;border-radius:8px;padding:16px}.metric b{display:block;font-size:25px;line-height:1.2;margin-top:6px}.muted,small{color:#65768d}.pill{padding:3px 8px;border-radius:4px;background:#e8eef5;white-space:nowrap}.succeeded{background:#dcefe5;color:#22623e}.failed,.interrupted{background:#fae5e3;color:#9b332e}.running,.publishing{background:#dfe9fb;color:#245aa1}.grid{display:grid;grid-template-columns:1fr 1fr;gap:18px}.error{color:#a22828;background:#fce9e8;padding:12px;margin-bottom:16px;border-radius:6px}pre{white-space:pre-wrap;overflow-wrap:anywhere;background:#f2f5fa;padding:14px;border-radius:5px}details{margin:12px 0}.login{max-width:440px;margin:10vh auto}form.inline{display:inline}form.inline button{margin:0}.align{display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:12px}footer{color:#65768d;font-size:12px;padding:10px 0 25px}@media(max-width:700px){.grid{grid-template-columns:1fr}header{gap:13px}main{margin:20px auto}section{padding:15px}th,td{min-width:80px}}"""
LABEL={"queued":"排队中","running":"执行中","publishing":"发布中","succeeded":"成功","failed":"失败","cancelled":"已取消","interrupted":"中断"}
def e(v):return escape(str(v or ""),quote=True)
def dt(t):return datetime.fromtimestamp(t,ZoneInfo("Asia/Shanghai")).strftime("%m-%d %H:%M:%S") if t else "—"
def status(v):return '<span class="pill '+e(v)+'">'+e(LABEL.get(v,v))+'</span>'
def page(title,body,nav=True,httpcode=200,setup=False):
    # In browser form POSTs, no-referrer can turn Origin into "null".
    # strict-origin preserves same-origin CSRF protection and omits paths/query data.
    header='<header><strong>B2K Agent Hub</strong>'+(('<a href="/">任务</a>'+('' if setup else '<a href="/projects">项目</a>')+'<a href="/settings">设置</a><a href="/connect">接入</a>') if nav else '')+'</header>'
    return HTMLResponse('<!doctype html><html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>'+e(title)+' · B2K Agent Hub</title><style>'+CSS+'</style>'+header+'<main>'+('<div class="error">临时 HTTP 测试模式：仅用于 WorkBuddy 测试，不要输入项目令牌或敏感数据。MCP 未启用。</div>' if setup else '')+body+'<footer>Agent Hub v0.1.4</footer></main></html>',httpcode,headers={"Cache-Control":"no-store","X-Content-Type-Options":"nosniff","X-Frame-Options":"DENY","Content-Security-Policy":"default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'","Referrer-Policy":"strict-origin"})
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
    return f'<label for="{e(name)}">{e(label)}</label><input id="{e(name)}" name="{e(name)}" type="{kind}" value="{e(value)}" {"required" if required else ""}>'
def area(name,label,value="",required=False):
    return f'<label for="{e(name)}">{e(label)}</label><textarea id="{e(name)}" name="{e(name)}" {"required" if required else ""}>{e(value)}</textarea>'
def form(csrf,action,content,button):
    return '<form method="post" action="'+e(action)+'"><input type="hidden" name="csrf" value="'+e(csrf)+'">'+content+'<button>'+e(button)+'</button></form>'
def install_web(mcp,s,p,oauth,base,dev,setup=False):
    def render(title,body,nav=True,httpcode=200):return page(title,body,nav,httpcode,setup)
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
        f=await req.form()
        if req.headers.get("origin",base)!=base:return login_page("请求来源与配置地址不一致，请使用正确域名并刷新页面后重试。",403)
        if not allowed():return login_page("登录尝试过多，请等待 60 秒后重试。",429)
        if not equal(f.get("password"),oauth.password):return login_page("管理员密码不正确。",401)
        token=secrets.token_urlsafe(32);s.auth_put("admin",hash_key(token),{"csrf":secrets.token_urlsafe(32),"origin":base},now()+86400)
        r=RedirectResponse("/",303);r.set_cookie("b2k_session",token,max_age=86400,httponly=True,secure=not dev,samesite="strict");return r
    @mcp.custom_route("/oauth/approve",methods=["GET","POST"])
    async def approve(req):
        request_id=req.query_params.get("request","")
        message="";httpcode=200
        if req.method=="POST":
            f=await req.form();request_id=str(f.get("request",""))
            if req.headers.get("origin",base)!=base:message="请求来源不一致，请刷新授权页后重试。";httpcode=403
            elif not allowed():message="授权尝试过多，请等待 60 秒后重试。";httpcode=429
            else:
                redirect=await oauth.approve(request_id,f.get("password"))
                if redirect:return approval_complete(redirect)
                message="管理员密码不正确或授权请求失效。";httpcode=401
        state=oauth.approval_status(request_id)
        if state=="expired":return render("授权","<section><h1>授权请求已过期</h1><p>请返回 ChatGPT 重新发起连接。</p></section>",False,400)
        if state=="completed":return render("授权","<section><h1>授权码已被客户端使用</h1><p>请返回 ChatGPT 完成工具扫描，若连接仍失败，请重新发起连接。</p></section>",False)
        notice='<div class="error">'+e(message)+'</div>' if message else ''
        if state=="approved":notice+='<p>此前已确认授权。如果返回客户端失败，可再输入密码重试回跳。</p>'
        return render("授权",'<div class="login"><section><h1>授权 MCP 客户端</h1>'+notice+'<p>授权后，该客户端可提交任务、读取成果及操作已登记的项目。不会获得宿主机权限。</p><form method="post" action="/oauth/approve"><input type="hidden" name="request" value="'+e(request_id)+'">'+field("password","管理员密码",kind="password",required=True)+'<button>确认授权</button></form></section></div>',False,httpcode)
    @mcp.custom_route("/",methods=["GET"])
    async def dashboard(req):
        a=session(req)
        if not a:return RedirectResponse("/login",303)
        r=s.status();c=r["counts"];settings=r["settings"]
        metrics=f'<div class="metrics"><div class="metric">执行中<b>{c.get("running",0)+c.get("publishing",0)}</b></div><div class="metric">排队<b>{c.get("queued",0)}</b></div><div class="metric">今日任务<b>{r["today_started"]} / {settings["daily_limit"]}</b></div><div class="metric">Worker<b>{"在线" if r["workers"] else "离线"}</b></div></div>'
        options='<option value="">无项目</option>'+''.join('<option value="'+e(x["id"])+'">'+e(x["name"])+'</option>' for x in p.list())
        project_mode='' if setup else '<option value="project">GitHub 项目</option>'
        project_select='' if setup else '<label>关联项目</label><select name="project_id">'+options+'</select>'
        submit=form(a["csrf"],"/action",'<input type="hidden" name="do" value="submit">'+field("title","任务名称",required=True)+area("instruction","执行要求",required=True)+'<label>任务类型</label><select name="mode"><option value="workspace">文件 / 工作区</option><option value="text">文本</option>'+project_mode+'</select>'+project_select,"提交任务")
        rows=''.join('<tr><td><a href="/task/'+e(x["id"])+'">'+e(x["title"])+'</a></td><td>'+status(x["status"])+'</td><td>'+e(x["mode"])+'</td><td>'+e(x["origin"])+'</td><td>'+dt(x["created"])+'</td></tr>' for x in s.list(50))
        return render("任务",'<div class="align"><h1>任务</h1><a href="/">刷新</a></div>'+metrics+('<div class="error">队列已暂停。可在设置中恢复。</div>' if settings["paused"] else '')+'<section><details><summary>新建任务</summary>'+submit+'</details></section><section><h2>最近任务</h2><div class="scroll"><table><thead><tr><th>任务</th><th>状态</th><th>类型</th><th>来源</th><th>创建时间</th></tr></thead><tbody>'+ (rows or '<tr><td colspan="5" class="muted">暂无任务</td></tr>')+'</tbody></table></div></section>')
    @mcp.custom_route("/task/{id}",methods=["GET"])
    async def detail(req):
        a=session(req)
        if not a:return RedirectResponse("/login",303)
        try:t=s.get(req.path_params["id"],True)
        except ValueError:return render("未找到","<section>任务不存在。</section>",True,404)
        fs=''.join('<li><a href="/artifact/'+e(f["id"])+'">'+e(f["name"])+'</a> · '+str(f["size"])+' B</li>' for f in t["artifacts"])
        actions=""
        if t["status"] in ("queued","running"):actions=form(a["csrf"],"/action",'<input type="hidden" name="do" value="cancel"><input type="hidden" name="id" value="'+e(t["id"])+'">',"取消任务")
        if t["status"]=="succeeded":actions=form(a["csrf"],"/action",'<input type="hidden" name="do" value="review"><input type="hidden" name="id" value="'+e(t["id"])+'"><label>验收结果</label><select name="verdict"><option value="accepted">通过</option><option value="changes_requested">需修改</option></select>'+area("note","审查备注",t["review_note"]),"保存审查")
        pr='<p><a href="'+e(t["pr_url"])+'">打开 GitHub 草稿 PR</a></p>' if t["pr_url"].startswith("https://github.com/") else ""
        return render(t["title"],'<p><a href="/">返回任务</a></p><h1>'+e(t["title"])+'</h1><section>'+status(t["status"])+' <span class="muted">'+dt(t["created"])+'</span>'+pr+'<h2>执行结果</h2><pre>'+e(t["summary"] or "暂无结果")+'</pre>'+('<div class="error">'+e(t["error"])+'</div>' if t["error"] else '')+'<h2>成果文件</h2><ul>'+fs+'</ul>'+actions+'<details><summary>执行日志</summary><pre>'+e(t["log"])+'</pre></details></section>')
    @mcp.custom_route("/artifact/{id}",methods=["GET"])
    async def download(req):
        if not session(req):return RedirectResponse("/login",303)
        try:r=s.artifact(req.path_params["id"])
        except ValueError:return Response("Not found",404)
        return Response(r["data"],media_type="application/octet-stream",headers={"Content-Disposition":"attachment; filename*=UTF-8''"+quote(r["name"].split("/")[-1],safe=""),"X-Content-Type-Options":"nosniff","Cache-Control":"no-store"})
    @mcp.custom_route("/projects",methods=["GET"])
    async def projects(req):
        a=session(req)
        if not a:return RedirectResponse("/login",303)
        def edit(x):
            b='<input type="hidden" name="do" value="project"><input type="hidden" name="id" value="'+e(x.get("id"))+'">'+field("name","项目名称",x.get("name"),required=True)+field("repo","仓库 owner/repo",x.get("repo"),required=True)+field("branch","目标分支",x.get("branch","main"),required=True)+field("token","细粒度 GitHub Token（编辑时留空保留）",kind="password",required=not x.get("id"))+field("knowledge_bank","Hindsight 文档库 ID（可选）",x.get("knowledge_bank"))+area("rules","项目约束",x.get("rules"))
            return form(a["csrf"],"/action",b,"保存项目")
        return render("项目",'<h1>授权项目</h1><section><h2>添加项目</h2>'+edit({})+'</section>'+''.join('<section><details><summary>'+e(x["name"])+' · '+e(x["repo"])+'</summary>'+edit(x)+'</details></section>' for x in p.list()))
    @mcp.custom_route("/settings",methods=["GET"])
    async def settings(req):
        a=session(req)
        if not a:return RedirectResponse("/login",303)
        st=s.settings()
        body='<input type="hidden" name="do" value="settings">'+''.join(field(k,l,st[k],"number",True) for k,l in [("concurrency","并发上限（1–4）"),("daily_limit","每日任务数上限"),("timeout","单任务超时（秒）"),("log_retention_days","日志保留天数")])+field("model","CLI 模型（空白使用 CLI 默认）",st["model"])+'<label><input type="checkbox" name="paused" '+('checked' if st["paused"] else '')+'> 暂停领取新任务</label>'
        return render("设置",'<h1>运行设置</h1><section>'+form(a["csrf"],"/action",body,"保存设置")+'</section><section><h2>会话</h2>'+form(a["csrf"],"/action",'<input type="hidden" name="do" value="logout">',"退出登录")+'</section>')
    @mcp.custom_route("/connect",methods=["GET"])
    async def connect(req):
        if not session(req):return RedirectResponse("/login",303)
        if setup:return render("连接",'<h1>MCP 接入</h1><section><h2>暂未启用</h2><p>当前可以正常测试 WorkBuddy。准备好 HTTPS 域名后，在安装目录执行：</p><pre>bash install.sh --https</pre><p>任务和 WorkBuddy 登录目录保留；管理员密码将重新生成。</p></section>')
        return render("连接",'<h1>MCP 接入</h1><section><h2>Streamable HTTP</h2><pre>'+e(base+'/mcp')+'</pre><p>在支持自定义 MCP 的客户端添加此地址，按 OAuth 提示输入管理员密码授权。</p><p>Worker 登录与真实积分验收见 GitHub README。积分余额不由本服务估算。</p></section>')
    @mcp.custom_route("/action",methods=["POST"])
    async def action(req):
        a=session(req)
        if not a:return RedirectResponse("/login",303)
        f=await req.form()
        if not csrf(req,f,a):return render("拒绝","<section>无效请求。</section>",True,403)
        try:
            op=f.get("do")
            if setup and (op=="project" or (op=="submit" and (f.get("mode")=="project" or f.get("project_id")))):
                raise ValueError("HTTPS mode required for GitHub projects")
            if op=="submit":
                t=s.submit(f["title"],f["instruction"],f["mode"],"web",project_id=f.get("project_id") or None)
                return RedirectResponse("/task/"+t["id"],303)
            if op=="cancel":s.cancel(f["id"]);return RedirectResponse("/task/"+f["id"],303)
            if op=="review":s.review(f["id"],f["verdict"],f.get("note",""));return RedirectResponse("/task/"+f["id"],303)
            if op=="settings":
                s.configure(**{k:int(f[k]) for k in ("concurrency","daily_limit","timeout","log_retention_days")},model=f.get("model",""),paused="paused" in f)
                return RedirectResponse("/settings",303)
            if op=="project":
                p.save(f["name"],f["repo"],f["branch"],f.get("token",""),f.get("rules",""),f.get("knowledge_bank",""),f.get("id") or None)
                return RedirectResponse("/projects",303)
            if op=="logout":
                s.auth_del("admin",hash_key(req.cookies.get("b2k_session","")))
                r=RedirectResponse("/login",303);r.delete_cookie("b2k_session");return r
            raise ValueError("Unknown action")
        except (ValueError,KeyError,TypeError) as exc:return render("操作失败",'<section class="error">'+e(exc)+'</section><a href="/">返回</a>',True,400)
