"""Single-owner OAuth 2.1 authorization server using the official MCP SDK.
Opaque rotating credentials; SDK handles DCR, redirect validation, and PKCE.
"""
import hashlib
import hmac
import secrets
from urllib.parse import urlsplit, urlencode, urlunsplit, parse_qsl
from mcp.server.auth.provider import AuthorizationCode, AuthorizationParams, AccessToken, RefreshToken, TokenError, RegistrationError, AuthorizeError
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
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
        if s in self.extra:return True
        return (u.scheme=="https" and u.netloc in ("chatgpt.com","chat.openai.com")
                and (u.path.startswith("/connector/oauth/") or u.path=="/connector_platform_oauth_redirect")
                and not u.query and not u.fragment)
    async def get_client(self, client_id):
        d=self.store.auth_get("client",client_id)
        return OAuthClientInformationFull.model_validate(d) if d else None
    async def register_client(self,client_info):
        if not client_info.redirect_uris or any(not self.allowed(u) for u in client_info.redirect_uris):
            raise RegistrationError("invalid_redirect_uri","Use a ChatGPT callback or an expressly configured OAuth redirect.")
        if not client_info.client_id:raise RegistrationError("invalid_client_metadata")
        self.store.auth_put("client",client_info.client_id,client_info.model_dump(mode="json"))
    async def authorize(self,client,params):
        if not self.allowed(params.redirect_uri) or (params.resource and params.resource.rstrip("/")!=self.resource):
            raise AuthorizeError("invalid_request","Unexpected redirect or resource")
        request_id=rand()
        self.store.auth_put("pending",hash_key(request_id),
            {"client_id":client.client_id,"params":params.model_dump(mode="json")},now()+300)
        return self.base+"/oauth/approve?request="+request_id
    async def approve(self,request_id,password):
        if not equal(password,self.password): return None
        d=self.store.auth_get("pending",hash_key(request_id),pop=True)
        if not d:return None
        p=AuthorizationParams.model_validate(d["params"])
        c=AuthorizationCode(code=rand(),client_id=d["client_id"],scopes=p.scopes or ["jobs","offline_access"],
            expires_at=now()+120,code_challenge=p.code_challenge,redirect_uri=p.redirect_uri,
            redirect_uri_provided_explicitly=p.redirect_uri_provided_explicitly,resource=self.resource,subject="owner")
        self.store.auth_put("code",hash_key(c.code),c.model_dump(mode="json",exclude={"code"}),int(c.expires_at))
        u=urlsplit(str(p.redirect_uri));q=parse_qsl(u.query,keep_blank_values=True)+[("code",c.code)]
        if p.state is not None:q.append(("state",p.state))
        return urlunsplit((u.scheme,u.netloc,u.path,urlencode(q),""))
    async def load_authorization_code(self,client,authorization_code):
        d=self.store.auth_get("code",hash_key(authorization_code))
        return AuthorizationCode(code=authorization_code,**d) if d and d["client_id"]==client.client_id else None
    def issue(self,client_id,scopes):
        access,refresh=rand(),rand()
        # Persist token digests, not bearer strings. Pair keys allow revocation.
        akey,rkey=hash_key(access),hash_key(refresh)
        self.store.auth_put("access",akey,dict(client_id=client_id,scopes=scopes,expires_at=now()+3600,
            resource=self.resource,subject="owner",paired=rkey),now()+3600)
        self.store.auth_put("refresh",rkey,dict(client_id=client_id,scopes=scopes,expires_at=now()+30*86400,
            subject="owner",paired=akey),now()+30*86400)
        return OAuthToken(access_token=access,refresh_token=refresh,expires_in=3600,scope=" ".join(scopes))
    async def exchange_authorization_code(self,client,authorization_code):
        d=self.store.auth_get("code",hash_key(authorization_code.code),pop=True)
        if not d or d["client_id"]!=client.client_id:raise TokenError("invalid_grant")
        return self.issue(client.client_id,authorization_code.scopes)
    async def load_refresh_token(self,client,refresh_token):
        d=self.store.auth_get("refresh",hash_key(refresh_token))
        return RefreshToken(token=refresh_token,**{k:v for k,v in d.items() if k!="paired"}) if d and d["client_id"]==client.client_id else None
    async def exchange_refresh_token(self,client,refresh_token,scopes):
        d=self.store.auth_get("refresh",hash_key(refresh_token.token),pop=True)
        if not d or d["client_id"]!=client.client_id:raise TokenError("invalid_grant")
        self.store.auth_del("access",d["paired"])
        return self.issue(client.client_id,scopes)
    async def load_access_token(self,token):
        d=self.store.auth_get("access",hash_key(token))
        if not d or d["resource"]!=self.resource:return None
        return AccessToken(token=token,**{k:v for k,v in d.items() if k!="paired"})
    async def revoke_token(self,token):
        kind="access" if isinstance(token,AccessToken) else "refresh"
        d=self.store.auth_get(kind,hash_key(token.token),pop=True)
        if d:self.store.auth_del("refresh" if kind=="access" else "access",d["paired"])
