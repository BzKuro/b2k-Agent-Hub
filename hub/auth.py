"""Single-owner OAuth 2.1 authorization server using the official MCP SDK.
Opaque rotating credentials; SDK handles DCR, redirect validation, and PKCE.
"""
import hashlib
import hmac
import json
import secrets
from urllib.parse import urlsplit, urlencode, urlunsplit, parse_qsl
from mcp.server.auth.provider import AuthorizationCode, AuthorizationParams, AccessToken, RefreshToken, TokenError, RegistrationError, AuthorizeError
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from .dispatch import offload
from .store import now

def hash_key(v): return hashlib.sha256(v.encode()).hexdigest()
def equal(a,b): return isinstance(a,str) and isinstance(b,str) and hmac.compare_digest(a.encode(),b.encode())
def rand(): return secrets.token_urlsafe(32)

class OAuth:
    def __init__(self, store, base_url, password, extra_redirects=()):
        self.store=store;self.base=base_url.rstrip("/");self.resource=self.base+"/mcp"
        self.password=password;self.extra=set(extra_redirects)
    def allowed(self,uri):
        s=str(uri); u=urlsplit(s)
        if s in self.extra:return not u.username and not u.fragment and (u.scheme=="https" or (u.scheme=="http" and u.hostname in ("localhost","127.0.0.1","::1")))
        return (u.scheme=="https" and u.netloc in ("chatgpt.com","chat.openai.com")
                and (u.path.startswith("/connector/oauth/") or u.path=="/connector_platform_oauth_redirect")
                and not u.query and not u.fragment)
    @offload
    def get_client(self, client_id):
        d=self.store.auth_get("client",client_id)
        return OAuthClientInformationFull.model_validate(d) if d else None
    @offload
    def register_client(self,client_info):
        if not client_info.redirect_uris or any(not self.allowed(u) for u in client_info.redirect_uris):
            raise RegistrationError("invalid_redirect_uri","Use a ChatGPT callback or an expressly configured OAuth redirect.")
        if not client_info.client_id:raise RegistrationError("invalid_client_metadata")
        self.store.auth_put("client",client_info.client_id,client_info.model_dump(mode="json"))
    @offload
    def authorize(self,client,params):
        if not self.allowed(params.redirect_uri) or (params.resource and params.resource.rstrip("/")!=self.resource):
            raise AuthorizeError("invalid_request","Unexpected redirect or resource")
        request_id=rand()
        self.store.auth_put("pending",hash_key(request_id),
            {"client_id":client.client_id,"params":params.model_dump(mode="json")},now()+300)
        return self.base+"/oauth/approve?request="+request_id
    def approval_status(self,request_id):
        key=hash_key(request_id)
        receipt=self.store.auth_get("approved",key)
        if receipt:
            return "approved" if self.store.auth_get("code",receipt["code_key"]) else "completed"
        return "pending" if self.store.auth_get("pending",key) else "expired"
    @offload
    def approve(self,request_id,password):
        if not equal(password,self.password):return None
        key=hash_key(request_id)
        # Atomically create the code and short-lived receipt, making double clicks
        # idempotent without issuing an extra authorization code.
        with self.store.db(True) as db:
            t=now()
            def get(kind,k):
                r=db.execute("SELECT value,expires FROM auth WHERE kind=? AND key=?",(kind,k)).fetchone()
                return json.loads(r["value"]) if r and r["expires"]>t else None
            receipt=get("approved",key)
            if receipt:
                return receipt["redirect"] if get("code",receipt["code_key"]) else None
            d=get("pending",key)
            if not d or not db.execute("SELECT 1 FROM auth WHERE kind='client' AND key=?",(d["client_id"],)).fetchone():return None
            p=AuthorizationParams.model_validate(d["params"])
            if not self.allowed(p.redirect_uri):return None
            c=AuthorizationCode(code=rand(),client_id=d["client_id"],scopes=p.scopes or ["jobs","offline_access"],
                expires_at=t+300,code_challenge=p.code_challenge,redirect_uri=p.redirect_uri,
                redirect_uri_provided_explicitly=p.redirect_uri_provided_explicitly,resource=self.resource,subject="owner")
            code_key=hash_key(c.code)
            u=urlsplit(str(p.redirect_uri));q=parse_qsl(u.query,keep_blank_values=True)+[("code",c.code)]
            if p.state is not None:q.append(("state",p.state))
            redirect=urlunsplit((u.scheme,u.netloc,u.path,urlencode(q),""))
            db.execute("INSERT INTO auth VALUES(?,?,?,?)",("code",code_key,json.dumps(c.model_dump(mode="json",exclude={"code"})),int(c.expires_at)))
            db.execute("INSERT INTO auth VALUES(?,?,?,?)",("approved",key,json.dumps({"redirect":redirect,"code_key":code_key}),int(c.expires_at)))
            db.execute("DELETE FROM auth WHERE kind='pending' AND key=?",(key,))
            return redirect
    @offload
    def load_authorization_code(self,client,authorization_code):
        d=self.store.auth_get("code",hash_key(authorization_code))
        return AuthorizationCode(code=authorization_code,**d) if d and d["client_id"]==client.client_id else None
    def issue(self,client_id,scopes):
        access,refresh=rand(),rand()
        # Persist token digests, not bearer strings. Pair keys allow revocation.
        akey,rkey=hash_key(access),hash_key(refresh)
        with self.store.db(True) as c:
            if not c.execute("SELECT 1 FROM auth WHERE kind='client' AND key=?",(client_id,)).fetchone():raise TokenError("invalid_grant")
            t=now()
            for kind,key,value,expires in (
                ("access",akey,dict(client_id=client_id,scopes=scopes,expires_at=t+3600,resource=self.resource,subject="owner",paired=rkey),t+3600),
                ("refresh",rkey,dict(client_id=client_id,scopes=scopes,expires_at=t+30*86400,subject="owner",paired=akey),t+30*86400)):
                c.execute("INSERT INTO auth VALUES(?,?,?,?)",(kind,key,json.dumps(value),expires))
        return OAuthToken(access_token=access,refresh_token=refresh,expires_in=3600,scope=" ".join(scopes))
    @offload
    def exchange_authorization_code(self,client,authorization_code):
        d=self.store.auth_get("code",hash_key(authorization_code.code),pop=True)
        if not d or d["client_id"]!=client.client_id:raise TokenError("invalid_grant")
        return self.issue(client.client_id,authorization_code.scopes)
    @offload
    def load_refresh_token(self,client,refresh_token):
        d=self.store.auth_get("refresh",hash_key(refresh_token))
        return RefreshToken(token=refresh_token,**{k:v for k,v in d.items() if k!="paired"}) if d and d["client_id"]==client.client_id else None
    @offload
    def exchange_refresh_token(self,client,refresh_token,scopes):
        d=self.store.auth_get("refresh",hash_key(refresh_token.token),pop=True)
        if not d or d["client_id"]!=client.client_id:raise TokenError("invalid_grant")
        self.store.auth_del("access",d["paired"])
        return self.issue(client.client_id,scopes)
    @offload
    def load_access_token(self,token):
        d=self.store.auth_get("access",hash_key(token))
        if not d or d["resource"]!=self.resource or not self.store.auth_get("client",d["client_id"]):return None
        return AccessToken(token=token,**{k:v for k,v in d.items() if k!="paired"})
    @offload
    def revoke_token(self,token):
        kind="access" if isinstance(token,AccessToken) else "refresh"
        d=self.store.auth_get(kind,hash_key(token.token),pop=True)
        if d:self.store.auth_del("refresh" if kind=="access" else "access",d["paired"])
