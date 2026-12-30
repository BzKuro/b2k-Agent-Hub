"""Single-owner OAuth 2.1 authorization server using the official MCP SDK.
Opaque credentials, atomic code exchange and refresh, explicit management grants.
"""
import hashlib
import hmac
import json
import secrets
from functools import wraps
from urllib.parse import urlsplit, urlencode, urlunsplit, parse_qsl
from mcp.server.auth.provider import AuthorizationCode, AuthorizationParams, AccessToken, RefreshToken, TokenError, RegistrationError, AuthorizeError
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from .dispatch import offload
from .store import now
from .origin import canonical_origin,canonical_mcp_resource
from .admin_auth import (
    DEFAULT_SCOPES, VALID_SCOPES, MANAGE_SCOPE, MANAGE_GROUPS, MANAGE_TTL_MIN,
    MANAGE_TTL_MAX, JOBS_TTL, REGISTRATION_TTL, read_auth, current_meta, management_allowed,
    create_family, load_family, token_family_ok, valid_scopes, valid_groups,
    revoke_family, AuthCapacityError, auth_row_json, reap_auth, audit_family, revoke_pair, invalidate_pair_challenge, pair_refresh_valid,
)

def hash_key(v): return hashlib.sha256(v.encode()).hexdigest()
def equal(a,b): return isinstance(a,str) and isinstance(b,str) and hmac.compare_digest(a.encode(),b.encode())
def rand(): return secrets.token_urlsafe(32)

def save_auth(c,kind,key,value,expires):
    c.execute("INSERT INTO auth VALUES(?,?,?,?)",(kind,key,auth_row_json(c,kind,key,value,now()),expires))

def delete_auth(c,kind,key):
    c.execute("DELETE FROM auth WHERE kind=? AND key=?",(kind,key))

def approval_fingerprint(d,scopes,groups,expiry,epoch):
    return hash_key(json.dumps({"client_id":d["client_id"],"params":d["params"],"scopes":scopes,
        "groups":groups,"expires":expiry,"restore_epoch":epoch},sort_keys=True,separators=(",",":")))

def registered_redirect(client,uri):
    return bool(client and isinstance(client.get("redirect_uris"),list) and str(uri) in client["redirect_uris"])

class _OAuthError(Exception):
    """SDK errors are frozen dataclasses: rollback before raising one."""
    def __init__(self, error_type, *args):
        super().__init__(*args)
        self.error_type=error_type


def translate_errors(func):
    @wraps(func)
    def wrapped(*args,**kwargs):
        try:return func(*args,**kwargs)
        except _OAuthError as exc:raise exc.error_type(*exc.args) from None
        except AuthCapacityError:
            # SDK errors are raised after the surrounding SQLite transaction
            # has rolled back (including partially inserted code/receipt).
            if func.__name__=="register_client":
                raise RegistrationError("invalid_client_metadata","OAuth registration capacity or size limit reached") from None
            if func.__name__=="authorize":
                raise AuthorizeError("temporarily_unavailable","OAuth request capacity or size limit reached") from None
            if func.__name__=="approve":
                return None
            raise TokenError("invalid_grant","OAuth authorization capacity or size limit reached") from None
    return wrapped


class OAuth:
    def __init__(self, store, base_url, password, extra_redirects=()):
        self.store=store;self.base=canonical_origin(base_url.rstrip("/"))
        if self.base is None:raise ValueError("Invalid OAuth service origin")
        self.resource=self.base+"/mcp"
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
    @translate_errors
    def register_client(self,client_info):
        if not client_info.redirect_uris or any(not self.allowed(u) for u in client_info.redirect_uris):
            raise _OAuthError(RegistrationError,"invalid_redirect_uri","Use a ChatGPT callback or an expressly configured OAuth redirect.")
        if not client_info.client_id or not set((client_info.scope or "").split()) <= VALID_SCOPES:
            raise _OAuthError(RegistrationError,"invalid_client_metadata")
        with self.store.db(True) as c:
            reap_auth(c,now())
            if c.execute("SELECT 1 FROM auth WHERE kind='client' AND key=?",(client_info.client_id,)).fetchone():
                raise _OAuthError(RegistrationError,"invalid_client_metadata")
            save_auth(c,"client",client_info.client_id,client_info.model_dump(mode="json"),now()+REGISTRATION_TTL)
    @offload
    @translate_errors
    def authorize(self,client,params):
        if not self.allowed(params.redirect_uri) or (params.resource and canonical_mcp_resource(params.resource,allow_trailing_slash=True)!=self.resource):
            raise _OAuthError(AuthorizeError,"invalid_request","Unexpected redirect or resource")
        if params.scopes is not None and not valid_scopes(params.scopes):
            raise _OAuthError(AuthorizeError,"invalid_request","Invalid scope")
        request_id=rand()
        with self.store.db(True) as c:
            reap_auth(c,now())
            registered=read_auth(c,"client",client.client_id)
            if not registered_redirect(registered,params.redirect_uri):
                raise _OAuthError(AuthorizeError,"invalid_request","Invalid client or redirect")
            if params.scopes is not None and not set(params.scopes) <= set((registered.get("scope") or "").split()):
                raise _OAuthError(AuthorizeError,"invalid_request","Invalid scope")
            pending_expiry=now()+300
            save_auth(c,"pending",hash_key(request_id),
                {"client_id":client.client_id,"params":params.model_dump(mode="json")},pending_expiry)
            # A still-valid consent window must not outlive a temporary client.
            c.execute("UPDATE auth SET expires=max(expires,?) WHERE kind='client' AND key=? AND expires>0",
                      (pending_expiry,client.client_id))
        return self.base+"/oauth/approve?request="+request_id
    def approval_status(self,request_id):
        key=hash_key(request_id)
        with self.store.db() as c:
            receipt=read_auth(c,"approved",key)
            if receipt:
                return ("approved_management" if receipt.get("groups") else "approved") if read_auth(c,"code",receipt["code_key"]) else "completed"
            return "pending" if read_auth(c,"pending",key) else "expired"
    def approval_details(self,request_id):
        """Safe display-only data; never return code, credentials, state or PKCE challenge."""
        with self.store.db() as c:
            d=read_auth(c,"pending",hash_key(request_id))
            if not d:return None
            registered=read_auth(c,"client",d["client_id"])
            if not registered:return None
            p=AuthorizationParams.model_validate(d["params"])
            requested=list(p.scopes or DEFAULT_SCOPES)
            can_manage=(MANAGE_SCOPE in requested and "jobs" in requested
                and urlsplit(self.base).scheme=="https" and urlsplit(str(p.redirect_uri)).scheme=="https"
                and management_allowed(c) and registered_redirect(registered,p.redirect_uri))
            return {"client_id":d["client_id"],"client_name":str(registered.get("client_name") or "")[:240],
                "scope":requested,"scopes":requested,"redirect_uri":str(p.redirect_uri),
                "manage_allowed":bool(can_manage)}
    @offload
    @translate_errors
    def approve(self,request_id,password,manage_groups=None,manage_ttl=None):
        if not equal(password,self.password):return None
        groups=[] if manage_groups is None else manage_groups
        if groups and (not valid_groups(groups) or type(manage_ttl) is not int
                       or not MANAGE_TTL_MIN <= manage_ttl <= MANAGE_TTL_MAX):
            return None
        if not groups and manage_ttl is not None:return None
        groups=sorted(groups) if groups else []
        key=hash_key(request_id)
        # Atomic owner consent and single-use code; no grant yet.
        with self.store.db(True) as db:
            t=now()
            reap_auth(db,t)
            receipt=read_auth(db,"approved",key,t)
            if receipt:
                if receipt.get("groups",[])!=groups or receipt.get("manage_ttl")!=manage_ttl:return None
                return receipt["redirect"] if read_auth(db,"code",receipt["code_key"],t) else None
            d=read_auth(db,"pending",key,t)
            if not d:return None
            registered=read_auth(db,"client",d["client_id"],t)
            p=AuthorizationParams.model_validate(d["params"])
            if (not self.allowed(p.redirect_uri) or not registered_redirect(registered,p.redirect_uri)
                    or (p.resource and canonical_mcp_resource(p.resource,allow_trailing_slash=True)!=self.resource)):return None
            requested=list(p.scopes or DEFAULT_SCOPES)
            if not valid_scopes(requested):return None
            if p.scopes and not set(requested)<=set((registered.get("scope") or "").split()):return None
            scopes=[s for s in requested if s!=MANAGE_SCOPE]
            metadata={}
            if groups:
                meta=current_meta(db)
                if (MANAGE_SCOPE not in (p.scopes or []) or "jobs" not in scopes
                    or urlsplit(self.base).scheme!="https" or urlsplit(str(p.redirect_uri)).scheme!="https"
                    or not management_allowed(db)):return None
                scopes=list(requested)
                expiry=t+manage_ttl
                metadata={"management":{"groups":groups,"expires":expiry,
                    "restore_epoch":meta["restore_epoch"],"approval_hash":approval_fingerprint(
                    d,scopes,groups,expiry,meta["restore_epoch"])}}
            c=AuthorizationCode(code=rand(),client_id=d["client_id"],scopes=scopes,
                expires_at=t+300,code_challenge=p.code_challenge,redirect_uri=p.redirect_uri,
                redirect_uri_provided_explicitly=p.redirect_uri_provided_explicitly,resource=self.resource,subject="owner")
            code_key=hash_key(c.code)
            u=urlsplit(str(p.redirect_uri));q=parse_qsl(u.query,keep_blank_values=True)+[("code",c.code)]
            if p.state is not None:q.append(("state",p.state))
            redirect=urlunsplit((u.scheme,u.netloc,u.path,urlencode(q),""))
            save_auth(db,"code",code_key,{**c.model_dump(mode="json",exclude={"code"}),**metadata},int(c.expires_at))
            save_auth(db,"approved",key,{"redirect":redirect,"code_key":code_key,"client_id":d["client_id"],
                "groups":groups,"manage_ttl":manage_ttl},int(c.expires_at))
            # Owner consent and permanent registration become durable in the
            # same transaction; capacity errors leave both unchanged.
            db.execute("UPDATE auth SET expires=0 WHERE kind='client' AND key=?",(d["client_id"],))
            delete_auth(db,"pending",key)
            return redirect
    @offload
    def load_authorization_code(self,client,authorization_code):
        with self.store.db() as c:
            d=read_auth(c,"code",hash_key(authorization_code))
            if not d or d["client_id"]!=client.client_id or not read_auth(c,"client",client.client_id):return None
            return AuthorizationCode(code=authorization_code,**{k:v for k,v in d.items() if k!="management"})
    def _issue(self,c,client_id,scopes,t,family):
        access,refresh=rand(),rand()
        akey,rkey=hash_key(access),hash_key(refresh)
        expires=t+3600;refresh_expires=t+JOBS_TTL
        attrs={}
        if family:
            expires=min(expires,family["expires"]);refresh_expires=min(refresh_expires,family["expires"])
            attrs={k:family[k] for k in ("family_id","restore_epoch","grant_epoch")}
        if expires <= t or refresh_expires <= t:raise _OAuthError(TokenError,"invalid_grant")
        save_auth(c,"access",akey,dict(client_id=client_id,scopes=scopes,expires_at=expires,
            resource=self.resource,subject="owner",paired=rkey,**attrs),expires)
        save_auth(c,"refresh",rkey,dict(client_id=client_id,scopes=scopes,expires_at=refresh_expires,
            subject="owner",paired=akey,resource=self.resource,access_expires_at=expires,**attrs),refresh_expires)
        return OAuthToken(access_token=access,refresh_token=refresh,expires_in=expires-t,scope=" ".join(scopes))
    @translate_errors
    def issue(self,client_id,scopes):
        """Compatibility helper for jobs only; cannot mint management consent."""
        if not valid_scopes(scopes) or MANAGE_SCOPE in scopes:raise _OAuthError(TokenError,"invalid_scope")
        with self.store.db(True) as c:
            t=now()
            reap_auth(c,t)
            if not read_auth(c,"client",client_id,t):raise _OAuthError(TokenError,"invalid_grant")
            family=create_family(c,client_id,scopes,t)
            c.execute("UPDATE auth SET expires=0 WHERE kind='client' AND key=?",(client_id,))
            return self._issue(c,client_id,scopes,t,family)
    @offload
    @translate_errors
    def exchange_authorization_code(self,client,authorization_code):
        # SDK checks redirect and PKCE before this call; the exact SDK object
        # must match the unexpired immutable code row in this write transaction.
        key=hash_key(authorization_code.code)
        with self.store.db(True) as c:
            t=now()
            reap_auth(c,t)
            d=read_auth(c,"code",key,t)
            registered=read_auth(c,"client",client.client_id,t)
            if (not d or d["client_id"]!=client.client_id or
                not registered_redirect(registered,d.get("redirect_uri")) or
                not self.allowed(d["redirect_uri"]) or canonical_mcp_resource(d.get("resource"))!=self.resource):
                raise _OAuthError(TokenError,"invalid_grant")
            expected=authorization_code.model_dump(mode="json",exclude={"code"})
            if expected!={k:v for k,v in d.items() if k!="management"}:raise _OAuthError(TokenError,"invalid_grant")
            scopes=d["scopes"]
            if not valid_scopes(scopes):raise _OAuthError(TokenError,"invalid_scope")
            mg=d.get("management")
            if MANAGE_SCOPE in scopes:
                meta=current_meta(c)
                if (not isinstance(mg,dict) or not meta or mg.get("restore_epoch")!=meta["restore_epoch"]
                    or not management_allowed(c) or urlsplit(self.base).scheme!="https"
                    or urlsplit(d["redirect_uri"]).scheme!="https" or not valid_groups(mg.get("groups"))
                    or type(mg.get("expires")) is not int or mg["expires"]<=t or not mg.get("approval_hash")):
                    raise _OAuthError(TokenError,"invalid_grant")
                family=create_family(c,client.client_id,scopes,t,groups=mg["groups"],
                                     expires=mg["expires"],approval_hash=mg["approval_hash"])
            else:
                family=create_family(c,client.client_id,scopes,t)
            delete_auth(c,"code",key)
            return self._issue(c,client.client_id,scopes,t,family)
    @offload
    def load_refresh_token(self,client,refresh_token):
        with self.store.db() as c:
            t=now()
            d=read_auth(c,"refresh",hash_key(refresh_token),t)
            if (not d or d["client_id"]!=client.client_id or not read_auth(c,"client",client.client_id,t)
                or not token_family_ok(c,d,t)):return None
            return RefreshToken(token=refresh_token,**{k:d[k] for k in ("client_id","scopes","expires_at","subject") if k in d})
    @offload
    @translate_errors
    def exchange_refresh_token(self,client,refresh_token,scopes):
        key=hash_key(refresh_token.token)
        with self.store.db(True) as c:
            t=now()
            d=read_auth(c,"refresh",key,t)
            if (not d or d["client_id"]!=client.client_id or
                not read_auth(c,"client",client.client_id,t) or not token_family_ok(c,d,t)):
                raise _OAuthError(TokenError,"invalid_grant")
            if (not valid_scopes(scopes) or not set(scopes)<=set(d["scopes"])
                or (MANAGE_SCOPE in scopes and "jobs" not in scopes)):
                raise _OAuthError(TokenError,"invalid_scope")
            family=load_family(c,d,t)
            if family:
                # Rotation keeps stable identity; any removed scope can never be
                # recovered by a subsequent refresh. Management expiry is fixed.
                invalidate_pair_challenge(c,family["family_id"])
                if not pair_refresh_valid(c,family,key,t):
                    revoke_pair(c,family["family_id"])
                if set(scopes)!=set(family["scope"]):
                    revoke_pair(c,family["family_id"])
                    if MANAGE_SCOPE in family["scope"]:
                        audit_family(c,"oauth.grant.scope_narrowed",family,remaining_scopes=scopes)
                    family["scope"]=list(scopes);family["grant_epoch"]+=1
                    if MANAGE_SCOPE not in scopes:family["groups"]=[]
                if MANAGE_SCOPE not in family["scope"]:family["expires"]=t+JOBS_TTL
                c.execute("UPDATE mgmt_grants SET scope=?,groups=?,grant_epoch=?,expires=? WHERE family_id=?",
                    (json.dumps(family["scope"]),json.dumps(family["groups"]),family["grant_epoch"],
                     family["expires"],family["family_id"]))
            delete_auth(c,"refresh",key)
            delete_auth(c,"access",d["paired"])
            return self._issue(c,client.client_id,scopes,t,family)
    @offload
    def load_access_token(self,token):
        with self.store.db() as c:
            t=now()
            d=read_auth(c,"access",hash_key(token),t)
            if (not d or canonical_mcp_resource(d.get("resource"))!=self.resource or not read_auth(c,"client",d["client_id"],t)
                or not token_family_ok(c,d,t)):return None
            # The SDK sees the canonical equivalent resource. Durable old
            # access/refresh records are not rewritten independently.
            return AccessToken(token=token,resource=self.resource,**{k:d[k] for k in ("client_id","scopes","expires_at","subject") if k in d})
    @offload
    def revoke_token(self,token):
        kind="access" if isinstance(token,AccessToken) else "refresh"
        with self.store.db(True,kind="stoploss_check") as c:
            key=hash_key(token.token)
            t=now()
            d=read_auth(c,kind,key,t)
            if (not d or d["client_id"]!=token.client_id
                or not read_auth(c,"client",d["client_id"],t)
                or not token_family_ok(c,d,t)):return
            if hasattr(self.store,"control"):
                self.store.control.guard("stoploss")
            if d.get("family_id"):
                revoke_family(c,d["family_id"])
            else:
                delete_auth(c,kind,key)
                delete_auth(c,"refresh" if kind=="access" else "access",d["paired"])
