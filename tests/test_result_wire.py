"""Binary result wire: exact legacy receipts, bounded input and atomic files."""
import asyncio
import errno
import base64
import hashlib
import json
import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from starlette.testclient import TestClient
from starlette.datastructures import Headers
from fixture_app import H
from fixtures import MockGitHub
from hub import server
from hub.store import Store,json_digest
from hub.result_wire import MEDIA_TYPE,make_wire,wire_chunks,canonical_hash,inspect_manifest,BytesBlob,large_result
from hub.result_receive import BodyReader,SpoolBudget,receive,disk,discard_cache
from hub.control_space import DeferredDelivery


class BinaryResultTests(unittest.TestCase):
    def setUp(self):
        self.root=Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.s=Store(self.root/"db")
        self.p=MockGitHub(self.s)
        self.enterContext(patch.object(server,"store",self.s))
        self.enterContext(patch.object(server,"projects",self.p))
        self.enterContext(patch.object(server,"_result_budget",SpoolBudget()))
        self.client=TestClient(server.app,base_url=server.BASE)
        self.addCleanup(self.client.close)

    def task(self,project=False):
        pid=self.p.save("test","owner/repo","main","fixture") if project else None
        self.s.submit("result","result","project" if project else "workspace",project_id=pid)
        t=self.s.claim("wire")
        if project:
            with self.s.db(True) as c:c.execute("UPDATE tasks SET base_commit='base' WHERE id=?",(t["id"],))
        return {k:t[k] for k in ("worker","id","lease")}

    @staticmethod
    def frame(body):
        prefix,encoded,n=make_wire(body)
        data=b"".join(wire_chunks(prefix,encoded))
        assert len(data)==n
        return data

    def post(self,data):
        return self.client.post("/worker/finish-v2",headers={**H,"Content-Type":MEDIA_TYPE},content=data)

    def test_binary_exact_digest_artifacts_and_legacy_ack(self):
        identity=self.task()
        data=b"\x00\xffabc"*100003+b"xy"
        body={**identity,"status":"succeeded","summary":"测试🙂","log":"legacy 🧪","usage":{"credits":0.25},
              "artifacts":{"foo/bar":base64.b64encode(data).decode(),"empty":""},"changes":[],
              "extra":{"f":-0.0,"nested":[None,True,"剌\\\n"]}}
        before=json.dumps(body,sort_keys=True)
        self.assertEqual(canonical_hash(body),json_digest(body))
        frame=self.frame(body)
        self.assertEqual(json.dumps(body,sort_keys=True),before)
        r=self.post(frame)
        self.assertEqual(r.status_code,200,r.text)
        self.assertEqual(r.json()["state"],"acknowledged")
        task=self.s.get(identity["id"])
        for f in task["artifacts"]:
            raw=self.s.artifact(f["id"])["data"]
            self.assertEqual(raw,data if f["name"]=="foo/bar" else b"")
            self.assertEqual(f["sha256"],hashlib.sha256(raw).hexdigest())
        expected=self.s.result_receipt(identity["id"],identity["lease"],identity["worker"],json_digest(body))
        self.assertEqual(expected["state"],"acknowledged")
        self.assertEqual(self.client.post("/worker/finish",headers=H,json=body).json(),expected)
        self.assertEqual(self.post(frame).json(),expected)
        self.assertEqual(server._result_budget.count,0)
        self.assertFalse([p for p in self.root.iterdir() if "spool" in p.name])

    def test_malformed_and_conflicting_wire_no_terminal_or_external_effect(self):
        identity=self.task()
        body={**identity,"status":"succeeded","artifacts":{"file":base64.b64encode(b"abcdef").decode()},"changes":[]}
        encoded=self.frame(body)
        for bad in (encoded[:-1],encoded[:-1]+b"x",encoded+b"x",b"\x00\x00\x00\x00"):
            with self.subTest(bad_size=len(bad)):
                r=self.post(bad)
                self.assertEqual(r.status_code,400,r.text)
                self.assertEqual(self.s.get(identity["id"])["status"],"running")
                self.assertEqual(server._result_budget.count,0)
        prefix,parts,n=make_wire(body)
        manifest=json.loads(prefix[4:])
        manifest["payload_hash"]="0"*64
        raw=json.dumps(manifest).encode()
        tampered=len(raw).to_bytes(4,"big")+raw+b"abcdef"
        self.assertEqual(self.post(tampered).status_code,400)
        self.assertEqual(self.s.get(identity["id"])["status"],"running")
        self.assertEqual(self.post(encoded).status_code,200)
        self.assertEqual(self.post(tampered).status_code,400)
        self.assertEqual(server._result_budget.count,0)

    def test_wrong_auth_and_capacity_defer_without_spool(self):
        identity=self.task()
        body={**identity,"status":"succeeded","artifacts":{"file":"YQ=="}}
        frame=self.frame(body)
        self.assertEqual(self.client.post("/worker/finish-v2",content=frame).status_code,401)
        with patch.object(self.s.control,"pressure",return_value=(48*1024*1024,1000,0)):
            r=self.post(frame)
            self.assertEqual(r.status_code,503,r.text)
        self.assertEqual(self.s.get(identity["id"])["status"],"running")
        self.assertEqual(server._result_budget.count,0)
        self.assertEqual(self.post(frame).status_code,200)

    def test_project_validates_all_changes_then_publishes_exactly_once(self):
        identity=self.task(project=True)
        data=b"\x00\xff"*30001
        body={**identity,"status":"succeeded","summary":"fixture","artifacts":{"report":"YQ=="},
              "changes":[{"path":"source.bin","mode":"100755","base64":base64.b64encode(data).decode()},
                         {"path":"old.txt","delete":True}]}
        r=self.post(self.frame(body))
        self.assertEqual(r.status_code,200,r.text)
        self.assertEqual(r.json()["status"],"succeeded",r.text)
        calls=len(self.p.calls)
        self.assertGreater(calls,0)
        blobs=[body for _,path,body in self.p.calls if path.endswith("/blobs")]
        self.assertEqual(len(blobs),1)
        self.assertEqual(base64.b64decode(blobs[0]["content"]),data)
        self.assertEqual(self.post(self.frame(body)).status_code,200)
        self.assertEqual(len(self.p.calls),calls)
        self.assertEqual(server._result_budget.count,0)

    def test_fragmented_frames_and_canonical_padding(self):
        identity=self.task()
        body={**identity,"status":"succeeded","artifacts":{"a":base64.b64encode(b"ab"*70001).decode()}}
        frame=self.frame(body)
        class Request:
            headers=Headers({"Content-Length":str(len(frame))})
            async def stream(self):
                for i in range(0,len(frame),257):
                    yield frame[i:i+257]
        budget=SpoolBudget()
        async def run():
            async def pending(body,digest):return {"state":"pending"}
            receipt,restored,digest,spool=await receive(Request(),self.s,budget,pending)
            try:
                self.assertIsNone(receipt)
                self.assertEqual(canonical_hash(restored),json_digest(body))
                self.assertEqual(digest,json_digest(body))
            finally:spool.close()
        asyncio.run(run())
        self.assertEqual(budget.count,0)
        with self.assertRaises(ValueError):make_wire({**body,"artifacts":{"a":"YR=="}})


    def test_repeated_cancel_keeps_disk_operation_descriptor_and_reservation(self):
        started=threading.Event();release=threading.Event();done=threading.Event()
        def blocked(fd):
            started.set()
            if not release.wait(3):raise RuntimeError("Fixture timed out")
            os.pwrite(fd,b"OLD",0)
            done.set()
        async def run():
            with tempfile.TemporaryFile() as old:
                old.write(b"xxx");old.flush()
                task=asyncio.create_task(disk(blocked,old.fileno()))
                try:
                    self.assertTrue(await asyncio.to_thread(started.wait,2))
                    task.cancel()
                    await asyncio.sleep(0.01)
                    task.cancel()
                    await asyncio.sleep(0.01)
                    self.assertFalse(task.done())
                    self.assertFalse(done.is_set())
                    with tempfile.TemporaryFile() as newer:
                        newer.write(b"NEW");newer.flush()
                        release.set()
                        with self.assertRaises(asyncio.CancelledError):await task
                        self.assertTrue(done.is_set())
                        newer.seek(0);self.assertEqual(newer.read(),b"NEW")
                    old.seek(0);self.assertEqual(old.read(),b"OLD")
                finally:release.set()
        asyncio.run(run())

    def test_old_claim_json_binary_ranges_exact_and_transport_threshold(self):
        files={"unicode/文":b"\x00\xff"*100003+b"z","one":b"a","two":b"xy","empty":b""}
        self.s.submit("stream","stream",files=files)
        t=self.s.claim("wire",stream_files=True)
        self.assertTrue(all(isinstance(f["base64"],BytesBlob) for f in t["files"]))
        t["project"]={"archive":BytesBlob(bytearray(b"\x00\xff"*70001+b"x")),"rules":"🙂"}
        async def render():
            return b"".join([part async for part in server.claim_json(t)])
        result=json.loads(asyncio.run(render()))["task"]
        self.assertEqual({f["name"]:base64.b64decode(f["base64"]) for f in result["files"]},files)
        self.assertEqual(base64.b64decode(result["project"]["archive"]),b"\x00\xff"*70001+b"x")
        self.assertEqual(result["project"]["rules"],"🙂")
        self.assertFalse(large_result({"artifacts":{"a":"YQ=="}}))
        self.assertTrue(large_result({"artifacts":{"a":"A"*1048576}}))


    def test_receipt_capability_is_opt_in_and_outbox_never_guesses(self):
        from worker.outbox import Outbox
        identity=self.task()
        body={**identity,"status":"succeeded","artifacts":{"large":base64.b64encode(b"x"*900000).decode()}}
        small={**identity,"payload_hash":json_digest(body)}
        plain=self.client.post("/worker/receipt",headers=H,json=small).json()
        self.assertEqual(plain,{"state":"pending"})
        capable=self.client.post("/worker/receipt",headers=H,json={**small,"result_wire":2}).json()
        self.assertEqual(capable,{"state":"pending","result_wire":2})
        for advertised,expected in ((False,"finish"),(True,"finish-v2")):
            box=Outbox(self.root/("old" if not advertised else "new"))
            path=box.save(body)
            actions=[]
            def api(action,payload):
                actions.append(action)
                if action=="receipt":
                    self.assertEqual(payload["payload_hash"],json_digest(body))
                    return {"state":"pending",**({"result_wire":2} if advertised else {})}
                if action=="heartbeat":return {"cancel":False}
                self.assertEqual(action,expected)
                self.assertEqual(payload,body)
                return {"state":"acknowledged","status":"succeeded","pr_url":""}
            self.assertTrue(box.reconcile(api))
            self.assertFalse(path.exists())
            self.assertIn(expected,actions)

    def test_cache_advice_optional_not_sync_or_io_errors(self):
        with tempfile.TemporaryFile() as f:
            with patch("hub.result_receive.os.posix_fadvise",side_effect=OSError(errno.EOPNOTSUPP,"fixture")):
                discard_cache(f.fileno(),0,4096)
            with patch("hub.result_receive.os.posix_fadvise",side_effect=OSError(errno.EIO,"fixture")):
                with self.assertRaises(OSError):discard_cache(f.fileno(),0,4096)

    def test_acknowledged_replay_checks_actual_canonical_metadata_and_raw(self):
        identity=self.task()
        body={**identity,"status":"succeeded","summary":"original","artifacts":{"x":"YQ==","empty":""},"changes":[]}
        self.assertEqual(self.post(self.frame(body)).status_code,200)
        old_hash=json_digest(body)
        for changed in ({**body,"summary":"changed"},
                        {**body,"artifacts":{"x":"Yg==","empty":""}}):
            prefix,values,_=make_wire(changed)
            manifest=json.loads(prefix[4:])
            manifest["payload_hash"]=old_hash
            meta=json.dumps(manifest,sort_keys=True,separators=(",",":"),ensure_ascii=True).encode()
            frame=len(meta).to_bytes(4,"big")+meta+b"".join(chunk for value in values for chunk in [base64.b64decode(value)])
            with patch.object(server._result_budget,"open",side_effect=AssertionError("ACK replay must not spool")):
                reply=self.post(frame)
                self.assertEqual(reply.status_code,400,reply.text)
        stored=self.s.get(identity["id"])
        self.assertEqual(stored["summary"],"original")
        artifact=next(x for x in stored["artifacts"] if x["name"]=="x")
        self.assertEqual(self.s.artifact(artifact["id"])["data"],b"a")
        with patch.object(server._result_budget,"open",side_effect=AssertionError("Valid ACK replay must not spool")):
            self.assertEqual(self.post(self.frame(body)).status_code,200)
