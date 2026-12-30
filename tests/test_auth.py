"""OAuth, authorization grants, refresh, revocation and registration."""
import asyncio
import hashlib
import json
import sqlite3
import tempfile
import unittest
from unittest.mock import patch
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import parse_qs
from urllib.parse import urlsplit
from mcp.server.auth.provider import AuthorizationParams
from mcp.server.auth.provider import TokenError
from mcp.server.auth.provider import AuthorizeError
from mcp.server.auth.provider import RegistrationError
from mcp.server.auth.provider import AccessToken
from mcp.shared.auth import OAuthClientInformationFull
from hub.auth import OAuth
from hub.auth import hash_key
from hub.admin_auth import init_auth_schema
from hub.admin_auth import resolve_actor
from hub.admin_auth import revoke_client
from hub.admin_auth import revoke_family
from hub.admin_auth import invalidate_restored_auth
from hub.admin_auth import downgrade_management
from hub.store import now
import base64
import re
import httpx
from starlette.requests import Request
from fixture_app import app
from hub.server import BASE as WIRE_BASE
from hub.server import oauth
from hub.store import Store
from hub.uploads import REGISTRATION_LIMIT, OAUTH_FORM_LIMIT


REDIRECT="https://chatgpt.com/connector_platform_oauth_redirect"
BASE="https://fixture.invalid"
PASSWORD="owner-password-test-fictional"


class AuthDB:
    """Single SQLite DB fixture; schema and admission signature match Store."""
    def __init__(self,path):
        self.path=path
        with self.db(True) as c:
            c.execute("CREATE TABLE auth(kind TEXT NOT NULL,key TEXT NOT NULL,value TEXT NOT NULL,expires INTEGER NOT NULL,PRIMARY KEY(kind,key))")
            c.execute("CREATE TABLE mgmt_meta(owner_id TEXT,restore_epoch TEXT,enabled INTEGER)")
            c.execute("INSERT INTO mgmt_meta VALUES('owner','0123456789abcdef0123456789abcdef',1)")
            init_auth_schema(c)
    @contextmanager
    def db(self,write=False,kind="new"):
        c=sqlite3.connect(self.path,timeout=4);c.row_factory=sqlite3.Row
        try:
            if write:c.execute("BEGIN IMMEDIATE")
            yield c
            c.commit()
        except BaseException:
            c.rollback()
            raise
        finally:c.close()
    def auth_get(self,kind,key):
        from hub.admin_auth import read_auth
        with self.db() as c:return read_auth(c,kind,key)


class AdminAuthTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp=self.enterContext(tempfile.TemporaryDirectory())
        self.s=AuthDB(Path(tmp)/"auth.db")
        self.o=OAuth(self.s,BASE,PASSWORD)
        self.cid=OAuthClientInformationFull(client_id="test-client",redirect_uris=[REDIRECT],
            token_endpoint_auth_method="none",scope="jobs offline_access worker.manage")
        await self.o.register_client(self.cid)
    async def pending(self,scopes=None,oauth=None):
        oauth=oauth or self.o
        p=AuthorizationParams(state="fictional-state",scopes=scopes,
            code_challenge="fictional-PKCE-challenge",redirect_uri=REDIRECT,
            redirect_uri_provided_explicitly=True,resource=oauth.resource)
        url=await oauth.authorize(self.cid,p)
        return parse_qs(urlsplit(url).query)["request"][0]
    async def code(self,rid,groups=None,ttl=None,oauth=None):
        oauth=oauth or self.o
        redirect=await oauth.approve(rid,PASSWORD,groups,ttl)
        self.assertIsNotNone(redirect)
        code=parse_qs(urlsplit(redirect).query)["code"][0]
        return await oauth.load_authorization_code(self.cid,code)
    def actor(self,token):
        with self.s.db() as c:return resolve_actor(c,token)
    async def grant(self,groups=("skills.read","skills.write"),ttl=7200):
        rid=await self.pending(["jobs","offline_access","worker.manage"])
        code=await self.code(rid,groups,ttl)
        return await self.o.exchange_authorization_code(self.cid,code)

    async def test_default_registration_and_scope_request_do_not_grant_management(self):
        for scopes in (None,["jobs","offline_access","worker.manage"]):
            rid=await self.pending(scopes)
            details=self.o.approval_details(rid)
            self.assertIn("client_id",details)
            self.assertNotIn("state",details)
            self.assertNotIn("code_challenge",details)
            code=await self.code(rid)
            self.assertNotIn("worker.manage",code.scopes)
            token=await self.o.exchange_authorization_code(self.cid,code)
            actor=self.actor(token.access_token)
            self.assertEqual((actor["kind"],actor["groups"]),("jobs",[]))
        with self.assertRaises(TokenError):
            self.o.issue(self.cid.client_id,["jobs","worker.manage"])

    async def test_management_approval_status_distinguishes_non_replayable_prompt(self):
        rid=await self.pending(["jobs","worker.manage"])
        code=await self.code(rid,["skills.read"],7200)
        self.assertEqual(self.o.approval_status(rid),"approved_management")
        self.assertIsNone(await self.o.approve(rid,PASSWORD))
        await self.o.exchange_authorization_code(self.cid,code)
        self.assertEqual(self.o.approval_status(rid),"completed")
        rid=await self.pending(["jobs"])
        await self.code(rid)
        self.assertEqual(self.o.approval_status(rid),"approved")
        self.assertIsNotNone(await self.o.approve(rid,PASSWORD))
    async def test_required_https_real_requested_scope_groups_and_ttl(self):
        rid=await self.pending(["jobs"])
        self.assertIsNone(await self.o.approve(rid,PASSWORD,["skills.write"],7200))
        rid=await self.pending(["jobs","worker.manage"])
        self.assertIsNone(await self.o.approve(rid,PASSWORD,["unknown"],7200))
        self.assertIsNone(await self.o.approve(rid,PASSWORD,["skills.write"],100*86400))
        self.assertIsNone(await self.o.approve(rid,PASSWORD,["skills.write"],True))
        self.assertIsNone(await self.o.approve(rid,"incorrect",["skills.write"],7200))
        insecure=OAuth(self.s,"http://localhost:8080",PASSWORD)
        rid=await self.pending(["jobs","worker.manage"],insecure)
        self.assertFalse(insecure.approval_details(rid)["manage_allowed"])
        self.assertIsNone(await insecure.approve(rid,PASSWORD,["skills.write"],7200))
        with self.s.db(True) as c:c.execute("UPDATE mgmt_meta SET enabled=0")
        rid=await self.pending(["jobs","worker.manage"])
        self.assertFalse(self.o.approval_details(rid)["manage_allowed"])
        self.assertIsNone(await self.o.approve(rid,PASSWORD,["skills.write"],7200))

    async def test_default_port_equivalent_legacy_resource_code_and_tokens(self):
        legacy=BASE+":443/mcp"
        # A legitimate client may have serialized the prior configured port.
        o=OAuth(self.s,BASE+":443",PASSWORD)
        self.assertEqual(o.resource,BASE+"/mcp")
        params=AuthorizationParams(state=None,scopes=["jobs","offline_access"],code_challenge="fixture",
            redirect_uri=REDIRECT,redirect_uri_provided_explicitly=True,resource=legacy)
        rid=parse_qs(urlsplit(await o.authorize(self.cid,params)).query)["request"][0]
        code=await self.code(rid,oauth=o)
        # Earlier releases persisted the explicit standard port in issued codes.
        with self.s.db(True) as c:
            k=hash_key(code.code);v=json.loads(c.execute("SELECT value FROM auth WHERE kind='code' AND key=?",(k,)).fetchone()[0])
            v["resource"]=legacy;c.execute("UPDATE auth SET value=? WHERE kind='code' AND key=?",(json.dumps(v),k))
        code=await o.load_authorization_code(self.cid,code.code)
        self.assertEqual(code.resource,legacy)
        tokens=await o.exchange_authorization_code(self.cid,code)
        with self.s.db(True) as c:
            for kind,raw in (("access",tokens.access_token),("refresh",tokens.refresh_token)):
                k=hash_key(raw);v=json.loads(c.execute("SELECT value FROM auth WHERE kind=? AND key=?",(kind,k)).fetchone()[0])
                v["resource"]=legacy;c.execute("UPDATE auth SET value=? WHERE kind=? AND key=?",(json.dumps(v),kind,k))
        access=await o.load_access_token(tokens.access_token)
        self.assertEqual(access.resource,BASE+"/mcp")
        identity=self.actor(tokens.access_token)
        other=OAuth(self.s,BASE+":8443",PASSWORD)
        self.assertIsNone(await other.load_access_token(tokens.access_token))
        old=await o.load_refresh_token(self.cid,tokens.refresh_token)
        rotated=await o.exchange_refresh_token(self.cid,old,old.scopes)
        self.assertEqual(self.actor(rotated.access_token),identity)
        self.assertEqual((await o.load_access_token(rotated.access_token)).resource,BASE+"/mcp")
        with self.assertRaises(AuthorizeError):
            await o.authorize(self.cid,params.model_copy(update={"resource":BASE+":8443/mcp"}))

    async def test_periodic_reaper_preserves_waiting_and_historical_client_references(self):
        from hub import admin_auth
        tmp=self.enterContext(tempfile.TemporaryDirectory())
        s=Store(Path(tmp)/"periodic.db");o=OAuth(s,BASE,PASSWORD)
        client=self.cid.model_copy(update={"client_id":"waiting"})
        abandoned=self.cid.model_copy(update={"client_id":"abandoned-periodic"})
        legacy=self.cid.model_copy(update={"client_id":"legacy-permanent"})
        for x in (client,abandoned,legacy):await o.register_client(x)
        params=AuthorizationParams(state=None,scopes=["jobs"],code_challenge="fixture",redirect_uri=REDIRECT,
            redirect_uri_provided_explicitly=True,resource=o.resource)
        rid=parse_qs(urlsplit(await o.authorize(client,params)).query)["request"][0]
        with s.db(True) as c:
            c.execute("UPDATE auth SET expires=? WHERE kind='client' AND key=?",(now()-1,abandoned.client_id))
            c.execute("UPDATE auth SET expires=0 WHERE kind='client' AND key=?",(legacy.client_id,))
            # A persisted older expiry cannot override a still-live consent
            # reference during periodic sweep. Test the preservation rule itself.
            c.execute("UPDATE auth SET expires=? WHERE kind='client' AND key=?",(now()-1,client.client_id))
        s.reap()
        with s.db() as c:
            self.assertIsNotNone(c.execute("SELECT 1 FROM auth WHERE kind='client' AND key=?",(client.client_id,)).fetchone())
            self.assertIsNotNone(c.execute("SELECT 1 FROM auth WHERE kind='pending' AND key=?",(hash_key(rid),)).fetchone())
            self.assertIsNone(c.execute("SELECT 1 FROM auth WHERE kind='client' AND key=?",(abandoned.client_id,)).fetchone())
        # An actual owner can explicitly retire an unused legacy registration;
        # the normal registration capacity becomes available without deleting history.
        with patch.object(admin_auth,"AUTH_ROW_CAPS",dict(admin_auth.AUTH_ROW_CAPS,client=(2,None))):
            with self.assertRaises(RegistrationError):
                await o.register_client(self.cid.model_copy(update={"client_id":"replacement"}))
            s.revoke_client(legacy.client_id)
            await o.register_client(self.cid.model_copy(update={"client_id":"replacement"}))
        self.assertIsNotNone(await o.get_client("replacement"))

    async def test_management_code_exchange_and_refresh_stable_and_scope_narrows(self):
        token=await self.grant()
        a=self.actor(token.access_token)
        self.assertEqual(a["kind"],"grant")
        self.assertEqual(a["groups"],["skills.read","skills.write"])
        self.assertNotIn("token",a)
        old=await self.o.load_refresh_token(self.cid,token.refresh_token)
        replacement=await self.o.exchange_refresh_token(self.cid,old,old.scopes)
        self.assertIsNone(self.actor(token.access_token))
        self.assertEqual(self.actor(replacement.access_token),a)
        fresh=await self.o.load_refresh_token(self.cid,replacement.refresh_token)
        narrowed=await self.o.exchange_refresh_token(self.cid,fresh,["jobs"])
        b=self.actor(narrowed.access_token)
        self.assertEqual((b["kind"],b["key"],b["groups"]),("jobs",a["key"],[]))
        self.assertGreater(b["grant_epoch"],a["grant_epoch"])
        current=await self.o.load_refresh_token(self.cid,narrowed.refresh_token)
        with self.assertRaises(TokenError):
            await self.o.exchange_refresh_token(self.cid,current,["jobs","worker.manage"])
        self.assertIsNotNone(self.actor(narrowed.access_token))

    async def test_legacy_access_and_refresh_never_gain_proposal_actor_or_management(self):
        t=now();a="legacy-access-fixture";r="legacy-refresh-fixture"
        d=dict(client_id=self.cid.client_id,scopes=["jobs","offline_access"],expires_at=t+3600,subject="owner")
        with self.s.db(True) as c:
            c.execute("INSERT INTO auth VALUES('access',?,?,?)",(hash_key(a),json.dumps(dict(d,resource=self.o.resource,paired=hash_key(r))),t+3600))
            c.execute("INSERT INTO auth VALUES('refresh',?,?,?)",(hash_key(r),json.dumps(dict(d,paired=hash_key(a))),t+3600))
        self.assertIsNotNone(await self.o.load_access_token(a))
        self.assertIsNone(self.actor(a))
        rt=await self.o.load_refresh_token(self.cid,r)
        with self.assertRaises(TokenError):
            await self.o.exchange_refresh_token(self.cid,rt,["jobs","worker.manage"])
        out=await self.o.exchange_refresh_token(self.cid,rt,["jobs"])
        self.assertIsNotNone(await self.o.load_access_token(out.access_token))
        self.assertIsNone(self.actor(out.access_token))
        self.assertIsNone(await self.o.load_access_token(a))

    async def test_concurrent_code_exchange_refresh_single_winner(self):
        rid=await self.pending(["jobs","worker.manage"])
        code=await self.code(rid,["skills.read"],7200)
        results=await asyncio.gather(*(self.o.exchange_authorization_code(self.cid,code) for _ in range(6)),return_exceptions=True)
        ok=[x for x in results if not isinstance(x,Exception)]
        self.assertEqual(len(ok),1)
        self.assertTrue(all(isinstance(x,TokenError) for x in results if isinstance(x,Exception)))
        rt=await self.o.load_refresh_token(self.cid,ok[0].refresh_token)
        results=await asyncio.gather(*(self.o.exchange_refresh_token(self.cid,rt,rt.scopes) for _ in range(6)),return_exceptions=True)
        self.assertEqual(sum(not isinstance(x,Exception) for x in results),1)
        self.assertTrue(all(isinstance(x,TokenError) for x in results if isinstance(x,Exception)))
        with self.s.db() as c:
            self.assertEqual(c.execute("SELECT COUNT(*) FROM mgmt_grants").fetchone()[0],1)
            self.assertEqual(c.execute("SELECT COUNT(*) FROM auth WHERE kind IN ('access','refresh')").fetchone()[0],2)

    async def test_wrong_client_and_changed_code_record_do_not_consume(self):
        rid=await self.pending(["jobs","worker.manage"])
        code=await self.code(rid,["skills.read"],7200)
        other=OAuthClientInformationFull(client_id="other",redirect_uris=[REDIRECT],
            token_endpoint_auth_method="none",scope="jobs worker.manage")
        await self.o.register_client(other)
        with self.assertRaises(TokenError):await self.o.exchange_authorization_code(other,code)
        changed=code.model_copy(update={"scopes":["jobs"]})
        with self.assertRaises(TokenError):await self.o.exchange_authorization_code(self.cid,changed)
        self.assertIsNotNone(await self.o.exchange_authorization_code(self.cid,code))

    async def test_family_revocation_client_revocation_and_restore_invalidate(self):
        t=await self.grant()
        actor=self.actor(t.access_token)
        rid=await self.pending(["jobs","worker.manage"])
        pending=await self.code(rid,["skills.read"],7200)
        with self.s.db(True) as c:revoke_family(c,actor["family_id"])
        self.assertIsNone(self.actor(t.access_token))
        self.assertIsNone(await self.o.load_refresh_token(self.cid,t.refresh_token))
        t=await self.o.exchange_authorization_code(self.cid,pending)
        rid=await self.pending(["jobs","worker.manage"])
        pending=await self.code(rid,["skills.read"],7200)
        with self.s.db(True) as c:revoke_client(c,self.cid.client_id)
        self.assertIsNone(self.actor(t.access_token))
        self.assertIsNone(await self.o.load_authorization_code(self.cid,pending.code))
        await self.o.register_client(self.cid)
        t=await self.grant()
        rid=await self.pending(["jobs","worker.manage"])
        pending=await self.code(rid,["skills.read"],7200)
        rid2=await self.pending(["jobs","worker.manage"])
        with self.s.db(True) as c:
            c.execute("INSERT INTO auth VALUES('admin','fictional-session','{}',?)",(now()+600,))
            invalidate_restored_auth(c)
            c.execute("UPDATE mgmt_meta SET restore_epoch='abcdef0123456789abcdef0123456789'")
        self.assertIsNotNone(await self.o.get_client(self.cid.client_id))
        self.assertIsNone(self.actor(t.access_token))
        self.assertIsNone(await self.o.load_authorization_code(self.cid,pending.code))
        self.assertIsNone(self.o.approval_details(rid2))
        with self.s.db() as c:
            self.assertEqual(c.execute("SELECT COUNT(*) FROM auth WHERE kind!='client'").fetchone()[0],0)

    async def test_grant_revoke_race_refresh_no_surviving_token(self):
        tok=await self.grant()
        family=self.actor(tok.access_token)["family_id"]
        rt=await self.o.load_refresh_token(self.cid,tok.refresh_token)
        def revoke():
            with self.s.db(True) as c:revoke_family(c,family)
        results=await asyncio.gather(self.o.exchange_refresh_token(self.cid,rt,rt.scopes),
                                    asyncio.to_thread(revoke),return_exceptions=True)
        self.assertIsNone(self.actor(tok.access_token))
        if not isinstance(results[0],Exception):
            self.assertIsNone(self.actor(results[0].access_token))
            self.assertIsNone(await self.o.load_refresh_token(self.cid,results[0].refresh_token))

    async def test_manage_expiry_and_restore_epoch_checked_on_every_access(self):
        tok=await self.grant(ttl=60)
        actor=self.actor(tok.access_token)
        with self.s.db(True) as c:c.execute("UPDATE mgmt_grants SET expires=? WHERE family_id=?",(now()-1,actor["family_id"]))
        self.assertIsNone(self.actor(tok.access_token))
        self.assertIsNone(await self.o.load_access_token(tok.access_token))
        tok=await self.grant()
        with self.s.db(True) as c:c.execute("UPDATE mgmt_meta SET restore_epoch='changed'")
        self.assertIsNone(self.actor(tok.access_token))
        self.assertIsNone(await self.o.load_refresh_token(self.cid,tok.refresh_token))


    async def test_global_management_disable_preserves_jobs_and_invalidates_pending_consent(self):
        token=await self.grant()
        before=self.actor(token.access_token)
        stolen_scope=await self.o.load_refresh_token(self.cid,token.refresh_token)
        rid=await self.pending(["jobs","worker.manage"])
        code=await self.code(rid,["skills.write"],7200)
        waiting=await self.pending(["jobs","worker.manage"])
        jobs_pending=await self.pending(["jobs"])
        jobs_code=await self.code(jobs_pending)
        with self.s.db(True) as c:
            self.assertEqual(downgrade_management(c),1)
            c.execute("UPDATE mgmt_meta SET enabled=0")
        jobs=await self.o.load_access_token(token.access_token)
        self.assertEqual(jobs.scopes,["jobs","offline_access"])
        actor=self.actor(token.access_token)
        self.assertEqual((actor["kind"],actor["key"],actor["groups"]),("jobs",before["key"],[]))
        self.assertGreater(actor["grant_epoch"],before["grant_epoch"])
        self.assertIsNone(await self.o.load_authorization_code(self.cid,code.code))
        self.assertIsNone(self.o.approval_details(waiting))
        self.assertEqual(self.o.approval_status(rid),"expired")
        self.assertIsNotNone(await self.o.load_authorization_code(self.cid,jobs_code.code))
        with self.s.db(True) as c:
            c.execute("UPDATE mgmt_meta SET enabled=1")
        self.assertEqual(self.actor(token.access_token)["kind"],"jobs")
        with self.assertRaises(TokenError):
            await self.o.exchange_authorization_code(self.cid,code)
        with self.assertRaises(TokenError):
            await self.o.exchange_refresh_token(self.cid,stolen_scope,stolen_scope.scopes)
        rt=await self.o.load_refresh_token(self.cid,token.refresh_token)
        self.assertNotIn("worker.manage",rt.scopes)
        renewed=await self.o.exchange_refresh_token(self.cid,rt,rt.scopes)
        self.assertEqual(self.actor(renewed.access_token)["key"],before["key"])
        self.assertEqual(self.actor(renewed.access_token)["kind"],"jobs")
        self.assertEqual((await self.o.load_access_token(renewed.access_token)).scopes,["jobs","offline_access"])

    async def test_selective_management_revoke_preserves_jobs_but_oauth_revoke_is_full(self):
        one=await self.grant()
        two=await self.grant()
        one_family=self.actor(one.access_token)["family_id"]
        waiting=await self.pending(["jobs","worker.manage"])
        code=await self.code(waiting,["skills.write"],7200)
        with self.s.db(True) as c:
            self.assertEqual(downgrade_management(c,one_family),1)
            self.assertEqual(downgrade_management(c,one_family),0)
        self.assertEqual(self.actor(one.access_token)["kind"],"jobs")
        self.assertEqual(self.actor(two.access_token)["kind"],"grant")
        self.assertIsNone(await self.o.load_authorization_code(self.cid,code.code))
        access=await self.o.load_access_token(one.access_token)
        await self.o.revoke_token(access)
        self.assertIsNone(await self.o.load_access_token(one.access_token))
        self.assertIsNone(await self.o.load_refresh_token(self.cid,one.refresh_token))
        self.assertEqual(self.actor(two.access_token)["kind"],"grant")

    async def test_downgrade_refresh_race_no_management_survives(self):
        token=await self.grant()
        family=self.actor(token.access_token)["family_id"]
        refresh=await self.o.load_refresh_token(self.cid,token.refresh_token)
        def downgrade():
            with self.s.db(True) as c:downgrade_management(c,family)
        results=await asyncio.gather(self.o.exchange_refresh_token(self.cid,refresh,refresh.scopes),
                                    asyncio.to_thread(downgrade),return_exceptions=True)
        surviving=token if isinstance(results[0],Exception) else results[0]
        self.assertEqual(self.actor(surviving.access_token)["kind"],"jobs")
        rt=await self.o.load_refresh_token(self.cid,surviving.refresh_token)
        self.assertIsNotNone(rt)
        self.assertNotIn("worker.manage",rt.scopes)


    async def test_anonymous_dcr_capacity_and_record_size(self):
        from hub import admin_auth
        with patch.object(admin_auth,"AUTH_ROW_CAPS",dict(admin_auth.AUTH_ROW_CAPS,client=(3,None))):
            for n in range(2):
                client=self.cid.model_copy(update={"client_id":f"new-{n}"})
                await self.o.register_client(client)
            with self.assertRaises(RegistrationError):
                await self.o.register_client(self.cid.model_copy(update={"client_id":"overflow"}))
            with self.s.db() as c:
                self.assertEqual(c.execute("SELECT count(*) FROM auth WHERE kind='client'").fetchone()[0],3)
        with self.assertRaises(RegistrationError):
            await self.o.register_client(self.cid.model_copy(update={"client_id":"huge","client_name":"x"*9000}))
        self.assertIsNone(await self.o.get_client("huge"))

    async def test_temporary_registration_reclaims_only_expired_unapproved_clients(self):
        from hub import admin_auth
        with self.s.db(True) as c:
            c.execute("UPDATE auth SET expires=? WHERE kind='client' AND key=?",(now()+10,self.cid.client_id))
        rid=await self.pending(["jobs"])
        with self.s.db() as c:
            client_expiry=c.execute("SELECT expires FROM auth WHERE kind='client' AND key=?",(self.cid.client_id,)).fetchone()[0]
            pending_expiry=c.execute("SELECT expires FROM auth WHERE kind='pending'").fetchone()[0]
            self.assertGreaterEqual(client_expiry,pending_expiry)
        code=await self.code(rid)
        self.assertIsNotNone(code)
        with self.s.db() as c:
            self.assertEqual(c.execute("SELECT expires FROM auth WHERE kind='client' AND key=?",(self.cid.client_id,)).fetchone()[0],0)
        abandoned=self.cid.model_copy(update={"client_id":"abandoned"})
        await self.o.register_client(abandoned)
        with self.s.db(True) as c:
            c.execute("UPDATE auth SET expires=? WHERE kind='client' AND key='abandoned'",(now()-1,))
            # Legacy registration has no trustworthy approval timestamp; keep it.
            c.execute("INSERT INTO auth VALUES('client','legacy',?,0)",(json.dumps(self.cid.model_dump(mode="json")),))
        with patch.object(admin_auth,"AUTH_ROW_CAPS",dict(admin_auth.AUTH_ROW_CAPS,client=(3,None))):
            await self.o.register_client(self.cid.model_copy(update={"client_id":"replacement"}))
        self.assertIsNone(await self.o.get_client("abandoned"))
        self.assertIsNotNone(await self.o.get_client(self.cid.client_id))
        with self.s.db() as c:
            self.assertIsNotNone(c.execute("SELECT 1 FROM auth WHERE kind='client' AND key='legacy'").fetchone())

    async def test_pending_flood_caps_global_per_client_and_expiry_reclaims(self):
        from hub import admin_auth
        with patch.object(admin_auth,"AUTH_ROW_CAPS",dict(admin_auth.AUTH_ROW_CAPS,pending=(3,2))):
            await self.pending(["jobs"])
            await self.pending(["jobs"])
            with self.assertRaises(AuthorizeError):await self.pending(["jobs"])
            other=self.cid.model_copy(update={"client_id":"other"})
            await self.o.register_client(other)
            args=AuthorizationParams(state=None,scopes=["jobs"],code_challenge="fixture",
                redirect_uri=REDIRECT,redirect_uri_provided_explicitly=True,resource=self.o.resource)
            await self.o.authorize(other,args)
            with self.assertRaises(AuthorizeError):await self.o.authorize(other,args)
            with self.s.db(True) as c:
                c.execute("UPDATE auth SET expires=? WHERE kind='pending' AND json_extract(value,'$.client_id')=?",(now()-1,self.cid.client_id))
            await self.pending(["jobs"])
            with self.s.db() as c:
                self.assertEqual(c.execute("SELECT count(*) FROM auth WHERE kind='pending'").fetchone()[0],2)
        huge=args.model_copy(update={"state":"x"*9000})
        with self.assertRaises(AuthorizeError):await self.o.authorize(other,huge)

    async def test_approved_receipt_cap_never_partially_inserts_or_removes_pending(self):
        from hub import admin_auth
        rid=await self.pending(["jobs"])
        first=await self.code(rid)
        rid2=await self.pending(["jobs"])
        with patch.object(admin_auth,"AUTH_ROW_CAPS",dict(admin_auth.AUTH_ROW_CAPS,approved=(1,1))):
            self.assertIsNone(await self.o.approve(rid2,PASSWORD))
            self.assertEqual(self.o.approval_status(rid2),"pending")
            with self.s.db() as c:
                self.assertEqual(c.execute("SELECT count(*) FROM auth WHERE kind='code'").fetchone()[0],1)
            await self.o.exchange_authorization_code(self.cid,first)
            # Completed but unexpired receipt still exists, preventing a repeat.
            self.assertEqual(self.o.approval_status(rid),"completed")
            self.assertIsNone(await self.o.approve(rid2,PASSWORD))
            with self.s.db(True) as c:
                c.execute("UPDATE auth SET expires=? WHERE kind='approved'",(now()-1,))
            self.assertIsNotNone(await self.o.approve(rid2,PASSWORD))

    async def test_active_and_historical_family_caps_do_not_block_rotation_or_revocation(self):
        from hub import admin_auth
        first=await self.grant()
        rid=await self.pending(["jobs"])
        code=await self.code(rid)
        with patch.object(admin_auth,"MAX_ACTIVE_FAMILIES",1):
            with self.assertRaises(TokenError):await self.o.exchange_authorization_code(self.cid,code)
            self.assertIsNotNone(await self.o.load_authorization_code(self.cid,code.code))
            old=await self.o.load_refresh_token(self.cid,first.refresh_token)
            still=await self.o.exchange_refresh_token(self.cid,old,old.scopes)
            self.assertEqual(self.actor(still.access_token)["kind"],"grant")
            with patch.object(admin_auth,"MAX_TOTAL_FAMILIES",1):
                act=await self.o.load_access_token(still.access_token)
                await self.o.revoke_token(act)
                self.assertIsNone(await self.o.load_access_token(still.access_token))
                with self.assertRaises(TokenError):await self.o.exchange_authorization_code(self.cid,code)
                self.assertIsNotNone(await self.o.load_authorization_code(self.cid,code.code))
        second=await self.o.exchange_authorization_code(self.cid,code)
        self.assertIsNotNone(self.actor(second.access_token))
        with patch.object(admin_auth,"MAX_CLIENT_FAMILIES",1):
            with self.assertRaises(TokenError):self.o.issue(self.cid.client_id,["jobs"])
            old=await self.o.load_refresh_token(self.cid,second.refresh_token)
            self.assertIsNotNone(await self.o.exchange_refresh_token(self.cid,old,old.scopes))


    async def test_real_store_grant_lifecycle_audit_is_minimal_and_atomic(self):
        from hub.store import Store
        tmp=self.enterContext(tempfile.TemporaryDirectory())
        self.s=Store(Path(tmp)/"real.db")
        self.o=OAuth(self.s,BASE,PASSWORD)
        with self.s.db(True) as c:c.execute("UPDATE mgmt_meta SET enabled=1")
        await self.o.register_client(self.cid)
        rid=await self.pending(["jobs","worker.manage"])
        code=await self.code(rid,["skills.read"],7200)
        with patch("hub.management.audit",side_effect=RuntimeError("audit fixture failed")):
            with self.assertRaises(RuntimeError):
                await self.o.exchange_authorization_code(self.cid,code)
        # Audit failure rolls back both the family and code consumption.
        with self.s.db() as c:
            self.assertEqual(c.execute("SELECT count(*) FROM mgmt_grants").fetchone()[0],0)
        self.assertIsNotNone(await self.o.load_authorization_code(self.cid,code.code))
        token=await self.o.exchange_authorization_code(self.cid,code)
        family=self.actor(token.access_token)["family_id"]
        with self.s.db(True) as c:downgrade_management(c,family)
        access=await self.o.load_access_token(token.access_token)
        await self.o.revoke_token(access)
        token2=await self.grant()
        with self.s.db(True) as c:revoke_client(c,self.cid.client_id)
        with self.s.db() as c:
            rows=[dict(r) for r in c.execute("SELECT effect,target,detail FROM mgmt_audit ORDER BY seq")]
        self.assertEqual([r["effect"] for r in rows],["oauth.grant.created","oauth.grant.downgraded",
            "oauth.family.revoked","oauth.grant.created","oauth.client.family_revoked"])
        self.assertEqual(rows[0]["target"],family)
        detail=json.loads(rows[0]["detail"])
        self.assertEqual((detail["client_id"],detail["groups"]),("test-client",["skills.read"]))
        self.assertIn("expires",detail)
        serialized=json.dumps(rows)
        for secret in (token.access_token,token.refresh_token,token2.access_token,token2.refresh_token,
                       code.code,"fictional-state","fictional-PKCE-challenge",PASSWORD,REDIRECT):
            self.assertNotIn(secret,serialized)


    async def test_real_management_budget_denies_new_grants_not_jobs_or_control_writes(self):
        from hub.store import Store
        tmp=self.enterContext(tempfile.TemporaryDirectory())
        self.s=Store(Path(tmp)/"real-budget.db")
        self.o=OAuth(self.s,BASE,PASSWORD)
        with self.s.db(True) as c:c.execute("UPDATE mgmt_meta SET enabled=1")
        await self.o.register_client(self.cid)
        with patch("hub.management.ensure_management_budget",return_value=None,create=True) as budget:
            existing=await self.grant()
            self.assertEqual(budget.call_count,1)
        actor=self.actor(existing.access_token)
        for reason in ("dbstat unavailable","management budget full"):
            rid=await self.pending(["jobs","worker.manage"])
            code=await self.code(rid,["skills.read"],7200)
            with patch("hub.management.ensure_management_budget",side_effect=ValueError(reason),create=True) as budget:
                with self.assertRaises(TokenError):
                    await self.o.exchange_authorization_code(self.cid,code)
                self.assertEqual(budget.call_count,1)
                # The rejected grant has no new family or audit/receipt side
                # effects, and does not consume the authorization code.
                self.assertIsNotNone(await self.o.load_authorization_code(self.cid,code.code))
                self.assertEqual(self.actor(existing.access_token),actor)
                temp=self.o.issue(self.cid.client_id,["jobs"])
                self.assertEqual(self.actor(temp.access_token)["kind"],"jobs")
                self.assertEqual(budget.call_count,1)
                rt=await self.o.load_refresh_token(self.cid,existing.refresh_token)
                existing=await self.o.exchange_refresh_token(self.cid,rt,rt.scopes)
                self.assertEqual(self.actor(existing.access_token),actor)
                self.assertEqual(budget.call_count,1)
        with patch("hub.management.ensure_management_budget",side_effect=ValueError("budget full"),create=True) as budget:
            with self.s.db(True) as c:downgrade_management(c,actor["family_id"])
            access=await self.o.load_access_token(existing.access_token)
            self.assertEqual(access.scopes,["jobs","offline_access"])
            await self.o.revoke_token(access)
            self.assertIsNone(await self.o.load_access_token(existing.access_token))
            self.assertEqual(budget.call_count,0)


    async def test_invalid_standard_revocation_cannot_consume_stoploss_reserve(self):
        from hub.store import Store
        tmp=self.enterContext(tempfile.TemporaryDirectory())
        self.s=Store(Path(tmp)/"real-stoploss.db")
        self.o=OAuth(self.s,BASE,PASSWORD)
        await self.o.register_client(self.cid)
        issued=self.o.issue(self.cid.client_id,["jobs"])
        access=await self.o.load_access_token(issued.access_token)
        missing=AccessToken(token="fictional-missing-token",client_id=self.cid.client_id,scopes=["jobs"])
        wrong=access.model_copy(update={"client_id":"another-client"})
        with patch.object(self.s.control,"guard",wraps=self.s.control.guard) as guard:
            await self.o.revoke_token(missing)
            await self.o.revoke_token(wrong)
            self.assertFalse(any(args.args==("stoploss",) for args in guard.call_args_list))
            self.assertIsNotNone(await self.o.load_access_token(issued.access_token))
            await self.o.revoke_token(access)
            self.assertEqual(sum(args.args==("stoploss",) for args in guard.call_args_list),1)
            await self.o.revoke_token(access)
            self.assertEqual(sum(args.args==("stoploss",) for args in guard.call_args_list),1)
        self.assertIsNone(await self.o.load_access_token(issued.access_token))


class PairLifecycleTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp=self.enterContext(tempfile.TemporaryDirectory())
        self.s=AuthDB(Path(self.tmp)/"pair.db")
        self.o=OAuth(self.s,BASE,PASSWORD)
        self.cid=OAuthClientInformationFull(client_id="pair-client",redirect_uris=[REDIRECT],
            token_endpoint_auth_method="none",scope="jobs offline_access")
        await self.o.register_client(self.cid)
    def issue(self):
        return self.o.issue(self.cid.client_id,["jobs","offline_access"])
    def actor(self,token):
        with self.s.db() as c:return resolve_actor(c,token)
    def challenge(self,token):
        from hub.admin_auth import issue_pair_challenge
        with self.s.db(True) as c:return issue_pair_challenge(c,token)["challenge"]
    def approve(self,code):
        from hub.admin_auth import approve_pair
        with self.s.db(True) as c:return approve_pair(c,code,["skills.read"],3600)
    async def test_old_explicit_default_port_pair_survives_normal_refresh(self):
        token=self.issue()
        with self.s.db(True) as c:
            for kind,raw in (("access",token.access_token),("refresh",token.refresh_token)):
                k=hash_key(raw);v=json.loads(c.execute("SELECT value FROM auth WHERE kind=? AND key=?",(kind,k)).fetchone()[0])
                v["resource"]=BASE+":443/mcp";c.execute("UPDATE auth SET value=? WHERE kind=? AND key=?",(json.dumps(v),kind,k))
        self.approve(self.challenge(token.access_token))
        authority=self.actor(token.access_token)
        self.assertEqual(authority["kind"],"paired")
        refresh=await self.o.load_refresh_token(self.cid,token.refresh_token)
        new=await self.o.exchange_refresh_token(self.cid,refresh,refresh.scopes)
        self.assertEqual(self.actor(new.access_token),authority)
        self.assertEqual((await self.o.load_access_token(new.access_token)).resource,BASE+"/mcp")

    async def test_pair_has_separate_fixed_authority_preserves_oauth_jobs(self):
        from hub.admin_auth import paired_authority_valid,revoke_pair
        token=self.issue();before=self.actor(token.access_token)
        code=self.challenge(token.access_token);pair=self.approve(code)
        a=self.actor(token.access_token)
        self.assertEqual(a["kind"],"paired")
        self.assertNotEqual(a["key"],before["key"])
        access=await self.o.load_access_token(token.access_token)
        self.assertEqual(access.scopes,["jobs","offline_access"])
        r={"actor_key":a["key"],"family_id":a["family_id"],"grant_epoch":a["grant_epoch"],"restore_epoch":a["restore_epoch"]}
        with self.s.db() as c:self.assertTrue(paired_authority_valid(c,r,"skills.read"))
        refresh=await self.o.load_refresh_token(self.cid,token.refresh_token)
        renewed=await self.o.exchange_refresh_token(self.cid,refresh,refresh.scopes)
        self.assertEqual(self.actor(renewed.access_token),a)
        with self.s.db(True) as c:revoke_pair(c,a["family_id"])
        self.assertEqual(self.actor(renewed.access_token)["kind"],"jobs")
        self.approve(self.challenge(renewed.access_token))
        self.assertNotEqual(self.actor(renewed.access_token)["key"],a["key"])
        with self.s.db() as c:self.assertFalse(paired_authority_valid(c,r,"skills.read"))
    async def test_invalid_replaced_expired_rotated_and_cross_family_challenges(self):
        from hub.admin_auth import pair_challenge_details
        one=self.issue();two=self.issue()
        old=self.challenge(one.access_token)
        with self.assertRaisesRegex(ValueError,"retry in 3 seconds"):self.challenge(one.access_token)
        with self.s.db(True) as c:
            c.execute("UPDATE mgmt_pair_challenges SET expires=expires-3")
        new=self.challenge(one.access_token)
        other=self.challenge(two.access_token)
        for bad in (old,"x"*43,"wrong"):
            with self.assertRaises(ValueError):self.approve(bad)
        with self.s.db() as c:
            self.assertEqual(pair_challenge_details(c,new)["family_id"],self.actor(one.access_token)["family_id"])
            self.assertEqual(pair_challenge_details(c,other)["family_id"],self.actor(two.access_token)["family_id"])
        rt=await self.o.load_refresh_token(self.cid,one.refresh_token)
        renewed=await self.o.exchange_refresh_token(self.cid,rt,rt.scopes)
        with self.assertRaises(ValueError):self.approve(new)
        with self.s.db(True) as c:c.execute("UPDATE mgmt_pair_challenges SET expires=0")
        with self.assertRaises(ValueError):self.approve(other)
        fresh=self.challenge(renewed.access_token);self.approve(fresh)
        with self.assertRaises(ValueError):self.approve(fresh)
        self.assertEqual(self.actor(two.access_token)["kind"],"jobs")
    async def test_disable_restore_and_scope_narrowing_do_not_revive(self):
        from hub.admin_auth import downgrade_management,invalidate_restored_auth
        tok=self.issue();self.approve(self.challenge(tok.access_token))
        rt=await self.o.load_refresh_token(self.cid,tok.refresh_token)
        narrow=await self.o.exchange_refresh_token(self.cid,rt,["jobs"])
        self.assertEqual(self.actor(narrow.access_token)["kind"],"jobs")
        self.approve(self.challenge(narrow.access_token))
        waiting=self.issue();pending=self.challenge(waiting.access_token)
        with self.s.db(True) as c:
            downgrade_management(c);c.execute("UPDATE mgmt_meta SET enabled=0")
        self.assertEqual(self.actor(narrow.access_token)["kind"],"jobs")
        with self.s.db(True) as c:c.execute("UPDATE mgmt_meta SET enabled=1")
        with self.assertRaises(ValueError):self.approve(pending)
        self.approve(self.challenge(narrow.access_token))
        with self.s.db(True) as c:invalidate_restored_auth(c)
        self.assertIsNone(self.actor(narrow.access_token))
    async def test_no_legacy_invalid_or_expired_pairing(self):
        from hub.admin_auth import issue_pair_challenge
        tok=self.issue();self.approve(self.challenge(tok.access_token))
        with self.s.db(True) as c:c.execute("UPDATE mgmt_pairs SET expires=0")
        self.assertEqual(self.actor(tok.access_token)["kind"],"jobs")
        with self.assertRaises(ValueError):self.challenge("not-a-token")
        with self.s.db(True) as c:
            d=json.loads(c.execute("SELECT value FROM auth WHERE kind='access' AND key=?",(hash_key(tok.access_token),)).fetchone()[0])
            for k in ("family_id","grant_epoch","restore_epoch"):d.pop(k)
            c.execute("UPDATE auth SET value=? WHERE kind='access' AND key=?",(json.dumps(d),hash_key(tok.access_token)))
        self.assertIsNotNone(await self.o.load_access_token(tok.access_token))
        with self.assertRaises(ValueError):self.challenge(tok.access_token)

    async def test_pair_requires_unique_mutual_credentials_and_legacy_upgrade(self):
        from hub.admin_auth import paired_authority_valid
        tok=self.issue();ak,rk=hash_key(tok.access_token),hash_key(tok.refresh_token)
        with self.s.db(True) as c:
            original=dict(c.execute("SELECT * FROM auth WHERE kind='refresh' AND key=?",(rk,)).fetchone())
            legacy=json.loads(original["value"])
            legacy.pop("resource");legacy.pop("access_expires_at")
            c.execute("UPDATE auth SET value=? WHERE kind='refresh' AND key=?",(json.dumps(legacy),rk))
        for fault in ("wrong-link","wrong-resource","wrong-epoch","wrong-scope","missing","duplicate"):
            with self.subTest(fault=fault):
                with self.s.db(True) as c:
                    c.execute("DELETE FROM auth WHERE kind='refresh'")
                    bad=dict(legacy)
                    if fault=="wrong-link":bad["paired"]="f"*64
                    if fault=="wrong-resource":bad["resource"]="https://other.invalid/mcp"
                    if fault=="wrong-epoch":bad["grant_epoch"]+=1
                    if fault=="wrong-scope":bad["scopes"]=["jobs"]
                    if fault!="missing":
                        c.execute("INSERT INTO auth VALUES(?,?,?,?)",("refresh",rk,json.dumps(bad),original["expires"]))
                    if fault=="duplicate":
                        c.execute("INSERT INTO auth VALUES(?,?,?,?)",("refresh","e"*64,json.dumps(bad),original["expires"]))
                with self.assertRaises(ValueError):self.challenge(tok.access_token)
                self.assertEqual(self.actor(tok.access_token)["kind"],"jobs")
        with self.s.db(True) as c:
            c.execute("DELETE FROM auth WHERE kind='refresh'")
            c.execute("INSERT INTO auth VALUES(?,?,?,?)",("refresh",rk,json.dumps(legacy),original["expires"]))
        self.approve(self.challenge(tok.access_token));actor=self.actor(tok.access_token)
        r={"actor_key":actor["key"],"family_id":actor["family_id"],"grant_epoch":actor["grant_epoch"],"restore_epoch":actor["restore_epoch"]}
        with self.s.db() as c:
            self.assertTrue(paired_authority_valid(c,r,"skills.read"))
            upgraded=json.loads(c.execute("SELECT value FROM auth WHERE kind='refresh' AND key=?",(rk,)).fetchone()[0])
            self.assertIn("resource",upgraded);self.assertIn("access_expires_at",upgraded)
        with self.s.db(True) as c:
            c.execute("DELETE FROM auth WHERE kind='access' AND key=?",(ak,))
            self.assertFalse(paired_authority_valid(c,r,"skills.read"))
            upgraded["access_expires_at"]=1
            c.execute("UPDATE auth SET value=? WHERE kind='refresh' AND key=?",(json.dumps(upgraded),rk))
            self.assertTrue(paired_authority_valid(c,r,"skills.read"))
        refresh=await self.o.load_refresh_token(self.cid,tok.refresh_token)
        new=await self.o.exchange_refresh_token(self.cid,refresh,refresh.scopes)
        self.assertEqual(self.actor(new.access_token),actor)
        with self.s.db(True) as c:
            c.execute("DELETE FROM auth WHERE kind='refresh'")
            self.assertFalse(paired_authority_valid(c,r,"skills.read"))
        self.assertEqual(self.actor(new.access_token)["kind"],"jobs")

    async def test_inconsistent_refresh_rotation_cannot_revive_pair(self):
        tok=self.issue();self.approve(self.challenge(tok.access_token));actor=self.actor(tok.access_token)
        rk=hash_key(tok.refresh_token)
        with self.s.db(True) as c:
            row=c.execute("SELECT value FROM auth WHERE kind='refresh' AND key=?",(rk,)).fetchone()
            d=json.loads(row[0]);d["resource"]="https://other.invalid/mcp"
            c.execute("UPDATE auth SET value=? WHERE kind='refresh' AND key=?",(json.dumps(d),rk))
        self.assertEqual(self.actor(tok.access_token)["kind"],"jobs")
        refresh=await self.o.load_refresh_token(self.cid,tok.refresh_token)
        new=await self.o.exchange_refresh_token(self.cid,refresh,refresh.scopes)
        self.assertEqual(self.actor(new.access_token)["kind"],"jobs")
        self.approve(self.challenge(new.access_token))
        self.assertNotEqual(self.actor(new.access_token)["key"],actor["key"])


class RegistrationTests(unittest.IsolatedAsyncioTestCase):
    async def register(self, chunks, headers=(), method="POST", path="/register", content_type=b"application/json"):
        scope = dict(type="http", method=method, path=path, scheme="http",
                     query_string=b"", headers=[(b"host", b"localhost:8080"),
                                                (b"content-type", content_type), *headers])
        sent = []
        reads = 0

        async def receive():
            nonlocal reads
            reads += 1
            return {"type": "http.request", "body": chunks[reads - 1], "more_body": reads < len(chunks)}

        async def send(message):
            sent.append(message)

        await app(scope, receive, send)
        return sent[0]["status"], reads, json.loads(sent[1]["body"])

    async def test_rejects_oversized_input_before_sdk_json_and_stops_reading(self):
        chunks = [b" " * REGISTRATION_LIMIT, b" ", b"never read"]
        with patch.object(Request, "json", side_effect=AssertionError("SDK parsed an oversized request")):
            for method, headers, reads in (
                ("POST", [(b"content-length", str(REGISTRATION_LIMIT + 1).encode())], 0),
                ("POST", [(b"transfer-encoding", b"chunked")], 2),
                ("POST", [], 2),
                ("POST", [(b"content-length", b"1")], 2),
                ("OPTIONS", [], 2),
            ):
                with self.subTest(method=method, headers=headers):
                    status, count, result = await self.register(chunks, headers, method)
                    self.assertEqual((status, count), (413, reads))
                    self.assertEqual(result["error"], "invalid_client_metadata")

    async def test_rejects_ambiguous_or_incomplete_lengths(self):
        length = (b"content-length", b"2")
        for headers, reads in (([length, length], 0), ([length, (b"transfer-encoding", b"chunked")], 0),
                               ([(b"content-length", b"-1")], 0), ([(b"content-length", b"3")], 1)):
            with self.subTest(headers=headers):
                self.assertEqual((await self.register([b"{}"], headers))[:2], (400, reads))

    async def test_oauth_form_routes_total_body_limit(self):
        # Normal form-sized request boundary: both routes report an OAuth
        # invalid_request before parsing when total declared bytes exceed cap.
        for path in ("/token","/revoke"):
            with self.subTest(path=path):
                status,reads,result=await self.register([b""],
                    [(b"content-length",str(OAUTH_FORM_LIMIT+1).encode())],
                    path=path,content_type=b"application/x-www-form-urlencoded")
                self.assertEqual((status,reads),(413,0))
                self.assertEqual(result["error"],"invalid_request")

    async def test_oauth_form_streams_actual_total_boundary(self):
        # A conventional form payload with a harmless trailing separator.
        # At the bound, the SDK may reject an unknown client normally; only
        # exceeding the actual body total should give 413.
        form=b"client_id=fixture-unregistered&grant_type=refresh_token&refresh_token=fixture"
        full=form.ljust(OAUTH_FORM_LIMIT,b"&")
        for path in ("/token","/revoke"):
            with self.subTest(path=path):
                status,reads,_=await self.register([full[:4096],full[4096:]],[],
                    path=path,content_type=b"application/x-www-form-urlencoded")
                self.assertNotEqual(status,413);self.assertEqual(reads,2)
                status,reads,result=await self.register([full[:4096],full[4096:],b"&"],[],
                    path=path,content_type=b"application/x-www-form-urlencoded")
                self.assertEqual((status,reads,result["error"]),(413,3,"invalid_request"))

    async def test_chunked_registration_at_limit_and_reauthorization(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.object(oauth, "store", Store(Path(tmp) / "auth.db")))
        redirect = "https://chatgpt.com/connector_platform_oauth_redirect"
        metadata = dict(client_name="离线", redirect_uris=[redirect], token_endpoint_auth_method="none",
                        grant_types=["authorization_code", "refresh_token"], response_types=["code"])
        body = json.dumps(metadata, ensure_ascii=False).encode().ljust(REGISTRATION_LIMIT)
        split = body.index("离".encode()) + 1
        status, reads, info = await self.register([body[:split], body[split:]], [(b"transfer-encoding", b"chunked")])
        self.assertEqual((status, reads, info["client_name"]), (201, 2, "离线"))
        client_id = info["client_id"]
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=WIRE_BASE) as client:
            preflight = await client.options("/register", headers={"Origin": WIRE_BASE, "Access-Control-Request-Method": "POST"})
            self.assertEqual(preflight.status_code, 200)
            for verifier in ("v" * 64, "w" * 64):
                challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
                auth = await client.get("/authorize", params=dict(
                    client_id=client_id, redirect_uri=redirect, response_type="code", scope="jobs offline_access",
                    code_challenge=challenge, code_challenge_method="S256", resource=WIRE_BASE + "/mcp"))
                request_id = parse_qs(urlsplit(auth.headers["location"]).query)["request"][0]
                approved = await client.post("/oauth/approve", data={"request": request_id, "password": oauth.password})
                self.assertEqual(approved.status_code, 200)
                code = re.search(r'id="oauth-return" href="[^"]+\?code=([^"&]+)', approved.text)[1]
                token = await client.post("/token", data=dict(client_id=client_id, grant_type="authorization_code",
                    redirect_uri=redirect, code=code, code_verifier=verifier))
                self.assertEqual(token.status_code, 200)
                self.assertTrue(token.json()["refresh_token"])

            # The separate 24 MiB SDK limit still applies to authenticated MCP uploads.
            response = await client.post("/mcp", headers={
                "Authorization": "Bearer " + token.json()["access_token"],
                "Content-Length": str(24 * 1024 * 1024 + 1),
            }, json={})
            self.assertEqual(response.status_code, 413)
            rotated=await client.post("/token",data=dict(client_id=client_id,grant_type="refresh_token",refresh_token=token.json()["refresh_token"]))
            self.assertEqual(rotated.status_code,200,rotated.text)
            rt=rotated.json()
            self.assertIsNotNone(await oauth.load_access_token(rt["access_token"]))
            revoked=await client.post("/revoke",data=dict(client_id=client_id,token=rt["refresh_token"],token_type_hint="refresh_token",client_secret=""))
            self.assertEqual(revoked.status_code,200,revoked.text)
            self.assertIsNone(await oauth.load_access_token(rt["access_token"]))
