"""IP-only dashboard and deployment mode switching regression tests."""
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest

ROOT=pathlib.Path(__file__).resolve().parents[1]
class SetupModeTests(unittest.TestCase):
    def test_ip_dashboard_no_public_mcp(self):
        script=r"""
import re
from starlette.testclient import TestClient
from hub.server import app,store
from hub import VERSION
lost=store.submit("old","offline")
store.claim("offline")
with store.db(True) as db:db.execute("UPDATE tasks SET lease_until=1")
with TestClient(app,base_url="http://203.0.113.10:8765") as c:
    assert store.get(lost["id"])["status"]=="interrupted"
    assert c.get('/healthz').json()['mode']=='setup'
    for path in ('/mcp','/mcp/','/register','/authorize','/token','/revoke','/oauth/approve','/.well-known/oauth-protected-resource/mcp','/.well-known/oauth-authorization-server','/projects'):
        assert c.get(path,follow_redirects=False).status_code==404,path
        assert c.post(path,follow_redirects=False).status_code==404,path
    assert c.post('/worker/claim',json={'worker':'w'}).status_code==401
    assert c.get('/',follow_redirects=False).status_code==303
    r=c.post('/login',data={'password':'a'*24},follow_redirects=False)
    assert r.status_code==303,r.text
    assert 'secure' not in r.headers['set-cookie'].lower()
    page=c.get('/').text
    assert '临时 HTTP 测试模式' in page
    assert 'value="project"' not in page and 'href="/projects"' not in page
    token=re.search(r'name="csrf" value="([^"]+)"',page)[1]
    assert c.post('/action',data={'csrf':token,'do':'project'}).status_code==400
    assert c.post('/action',data={'csrf':token,'do':'submit','title':'x','instruction':'x','mode':'project'}).status_code==400
    resp=c.post('/action',data={'csrf':token,'do':'submit','title':'test','instruction':'OK','mode':'text'},follow_redirects=False)
    assert resp.status_code==303,resp.text
    headers={'Authorization':'Bearer '+'b'*40}
    task=c.post('/worker/claim',headers=headers,json={'worker':'w','worker_version':VERSION}).json()['task']
    assert task['title']=='test'
    done=c.post('/worker/finish',headers=headers,json={'worker':'w','id':task['id'],'lease':task['lease'],'status':'succeeded','summary':'OK'})
    assert done.status_code==200,done.text
    assert 'OK' in c.get(resp.headers['location']).text
    assert 'bash install.sh --upgrade' in c.get('/connect').text
    assert c.get('/',headers={'Host':'wrong.example'}).status_code==400
"""
        with tempfile.TemporaryDirectory() as d:
            env=dict(os.environ,HUB_MODE="setup",HUB_BASE_URL="http://203.0.113.10:8765",ADMIN_PASSWORD="a"*24,WORKER_TOKEN="b"*40,HUB_DB=d+"/hub.sqlite3")
            r=subprocess.run([sys.executable,"-c",script],cwd=ROOT,env=env,capture_output=True,text=True,timeout=25)
            self.assertEqual(r.returncode,0,r.stderr+r.stdout)
    def test_install_and_upgrade_with_stub_docker(self):
        with tempfile.TemporaryDirectory() as d:
            root=pathlib.Path(d);home=root/"install";home.mkdir();(home/".git").mkdir()
            for path in ("compose.yaml","hub/server.py","worker/runner.py"):
                p=home/path;p.parent.mkdir(parents=True,exist_ok=True);p.touch()
            (home/"hub/__init__.py").write_bytes((ROOT/"hub/__init__.py").read_bytes())
            binary=root/"bin";binary.mkdir()
            for name in ("docker","chown"):
                p=binary/name;p.write_text("#!/bin/sh\nexit 0\n");p.chmod(0o755)
            (binary/"docker").write_text("""#!/bin/sh
echo "$*" >> docker.log
if [ "$4" = worker ]; then echo local-worker; fi
if [ "$4" = hub ]; then exit "${CHECK_EXIT:-0}"; fi
""")
            env=dict(os.environ,PATH=str(binary)+":"+os.environ["PATH"],INSTALL_DIR=str(home),HUB_BASE_URL="http://203.0.113.10:18888",ENABLE_CADDY="0")
            env.pop("CODEBUDDY_VERSION",None)
            def invoke(flag,url):
                return subprocess.run(["bash",str(ROOT/"install.sh"),flag],cwd=home,env=dict(env,HUB_BASE_URL=url),capture_output=True,text=True,timeout=15)
            def values():return dict(x.split("=",1) for x in (home/".env").read_text().splitlines() if "=" in x)
            r=invoke("--setup","http://127.0.0.1:18888")
            self.assertEqual(r.returncode,0,r.stderr)
            self.assertEqual(values()["HUB_BIND"],"127.0.0.1")
            from hub import VERSION
            self.assertIn("hub.check "+VERSION+" 2.192.0 local-worker",(home/"docker.log").read_text())
            self.assertIn(values()["ADMIN_PASSWORD"],r.stdout)
            failure=subprocess.run(["bash",str(ROOT/"install.sh")],cwd=home,
                                   env=dict(env,HUB_BASE_URL="",CHECK_EXIT="1"),capture_output=True,text=True,timeout=15)
            self.assertNotEqual(failure.returncode,0)
            self.assertNotIn(values()["ADMIN_PASSWORD"],failure.stdout+failure.stderr)
            (home/".env").write_text((home/".env").read_text().replace("HUB_BIND=127.0.0.1","HUB_BIND=0.0.0.0"))
            r=subprocess.run(["bash",str(ROOT/"install.sh")],cwd=home,env=dict(env,HUB_BASE_URL=""),capture_output=True,text=True,timeout=15)
            self.assertEqual(r.returncode,0,r.stderr)
            self.assertEqual(values()["HUB_BIND"],"127.0.0.1")
            r=invoke("--setup","http://203.0.113.10:18888")
            self.assertEqual(r.returncode,0,r.stderr+r.stdout)
            old=values();self.assertEqual(old["HUB_BIND"],"0.0.0.0");self.assertEqual(old["HUB_PORT"],"18888");self.assertEqual(old["HUB_MODE"],"setup")
            (home/"data/worker/session").write_text("login")
            (home/"data/hub/db").write_text("tasks")
            r=invoke("--https","https://hub.example.com")
            self.assertEqual(r.returncode,0,r.stderr+r.stdout)
            new=values()
            self.assertEqual(new["HUB_BIND"],"127.0.0.1");self.assertEqual(new["HUB_MODE"],"https");self.assertEqual(new["HUB_PORT"],"18888")
            self.assertEqual(new["WORKER_TOKEN"],old["WORKER_TOKEN"])
            self.assertNotEqual(new["ADMIN_PASSWORD"],old["ADMIN_PASSWORD"])
            self.assertEqual((home/"data/worker/session").read_text(),"login")
            self.assertEqual((home/"data/hub/db").read_text(),"tasks")
            self.assertNotEqual(invoke("--setup","http://203.0.113.10:18888").returncode,0)

if __name__=="__main__":unittest.main()
