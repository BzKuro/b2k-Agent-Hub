"""Artifact slicing, execution options and reported usage."""
import base64
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from hub.artifacts import artifact_slice
from hub.artifacts import CHUNK
from hub.artifacts import MAX_PAGE
from hub.store import Store
import json
from hub.options import clean_catalog
from hub.options import options
from hub.options import usage
from hub.usage import aggregate_usage
from worker.runner import reported_usage


class TrackingBlob:
    def __init__(self, blob, reads):
        self.blob = blob
        self.reads = reads

    def __enter__(self):
        self.blob.__enter__()
        return self

    def __exit__(self, *args):
        return self.blob.__exit__(*args)

    def __len__(self):
        return len(self.blob)

    def seek(self, offset):
        return self.blob.seek(offset)

    def read(self, length):
        self.reads.append(length)
        return self.blob.read(length)


class TrackingConnection:
    def __init__(self, conn, reads):
        self.conn = conn
        self.reads = reads

    def execute(self, sql, args=()):
        if sql.startswith("SELECT"):
            assert sql.startswith("SELECT rowid AS blob_rowid,name,size,sha256 "), sql
        return self.conn.execute(sql, args)

    def blobopen(self, *args, **kwargs):
        return TrackingBlob(self.conn.blobopen(*args, **kwargs), self.reads)


class ArtifactSliceTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = Store(Path(self.temp.name) / "hub.db")
        self.id = self.store.submit("fixtures", "offline")["id"]
        self.reads = []

    def put(self, name, data, kind="output"):
        with self.store.db(True) as c:
            self.store._file(c, self.id, kind, name, data)
            return c.execute("SELECT id FROM files WHERE task_id=? AND kind=? AND name=?",
                             (self.id, kind, name)).fetchone()["id"]

    def page(self, aid, offset=0, length=6000, encoding="text"):
        @contextmanager
        def track():
            with self.store.db() as c:
                yield TrackingConnection(c, self.reads)

        class Proxy:
            db = staticmethod(track)

        return artifact_slice(Proxy(), aid, offset, length, encoding)

    def test_utf8_character_offsets_and_split_codepoint(self):
        text = "a" * (CHUNK - 1) + "中🙂\x00文é" + "b" * (CHUNK + 30)
        raw = text.encode("utf-8")
        aid = self.put("中文.txt", raw)
        page = self.page(aid, CHUNK - 2, 7)
        self.assertEqual(page["data"], text[CHUNK - 2:CHUNK + 5])
        self.assertEqual(page["offset"], CHUNK - 2)
        self.assertEqual(page["next_offset"], CHUNK + 5)
        self.assertEqual(page["size"], len(raw))
        self.assertEqual(page["sha256"], self.store.artifact(aid)["sha256"])
        self.assertTrue(self.reads)
        self.assertLessEqual(max(self.reads), CHUNK)
        self.assertEqual(self.page(aid, len(text)-1, 12)["data"], "b")
        self.assertIsNone(self.page(aid, len(text), 12)["next_offset"])
        self.assertEqual(self.page(aid, len(text)+10, 12)["data"], "")

    def test_binary_page_reads_only_requested_range(self):
        raw = bytes(range(256)) * 16384
        aid = self.put("binary.bin", raw)
        offset = 1024 * 1024 + 23
        page = self.page(aid, offset, 39, "base64")
        self.assertEqual(base64.b64decode(page["data"]), raw[offset:offset+39])
        self.assertEqual(page["next_offset"], offset+39)
        self.assertEqual(self.reads, [39])
        self.assertEqual(self.page(aid, len(raw)+9, 39, "base64")["data"], "")
        self.assertIsNone(self.page(aid, len(raw), 39, "base64")["next_offset"])

    def test_invalid_trailing_utf8_even_if_requested_page_is_valid(self):
        aid = self.put("bad.txt", b"a" * (CHUNK + 1) + b"\xf0\x9f")
        with self.assertRaisesRegex(ValueError, "Binary artifact"):
            self.page(aid, 0, 10)

    def test_empty_artifact_and_page_limits(self):
        empty = self.put("empty", b"")
        for encoding in ("text", "base64"):
            page = self.page(empty, -10, 0, encoding)
            self.assertEqual(page["offset"], 0)
            self.assertEqual(page["data"], "")
            self.assertIsNone(page["next_offset"])
        aid = self.put("long.txt", b"z" * (MAX_PAGE+5))
        self.assertEqual(len(self.page(aid, -1, 99_999)["data"]), MAX_PAGE)
        self.assertEqual(self.page(aid, 0, -1)["next_offset"], 1)

    def test_follow_up_explicit_output_selection_preserves_legacy_default(self):
        parent = self.store.submit("parent", "synthetic", files={"input.txt": b"original"})
        claim = self.store.claim("fixture")
        self.assertEqual(claim["id"], self.id)
        self.store.finish(claim["id"], claim["lease"], "fixture", "succeeded")
        claim = self.store.claim("fixture")
        self.assertEqual(claim["id"], parent["id"])
        self.store.finish(claim["id"], claim["lease"], "fixture", "succeeded",
                          artifacts={"a.txt": b"a", "b.txt": b"b"})
        outputs = self.store.get(parent["id"])["artifacts"]
        selected = next(x["id"] for x in outputs if x["name"] == "b.txt")
        for selection, expected in ((None, {"input.txt", "a.txt", "b.txt"}),
                                    ([], {"input.txt"}),
                                    ([selected], {"input.txt", "b.txt"})):
            child = self.store.follow_up(parent["id"], "synthetic follow-up",
                                         artifact_ids=selection)
            names = {x["name"] for x in self.store.get(child["id"])["inputs"]}
            self.assertEqual(names, expected)

    def test_reject_input_and_bad_encoding(self):
        aid = self.put("input.txt", b"input", kind="input")
        with self.assertRaisesRegex(ValueError, "Artifact not found"):
            self.page(aid)
        with self.assertRaisesRegex(ValueError, "Invalid encoding"):
            self.page(aid, encoding="other")


def result(total, stages=None, **extra):
    return json.dumps({
        "type":"result", "result":"ok", "usage":{"input_tokens":999,"output_tokens":999},
        "_meta":{"codebuddy.ai/sessionCost":{"totalCredits":99},
                 "codebuddy.ai/turnUsage":{"kind":"snapshot","total":total,"stages":stages or []}},
        **extra})

class UsageV030(unittest.TestCase):
    def test_new_snapshot_wins_not_added_to_old_or_usage_update(self):
        raw='{"type":"system","subtype":"usage_update"}\n'+result(
            {"usage":{"input_tokens":12,"output_tokens":3},"credits":0,"creditStatus":"known"},
            [{"source":"model","model":"actual-fast"},{"source":"model","model":"actual-fast"},
             {"source":"model","model":"actual-other"},{"source":"tool","model":"ignore-tool"}],
            modelUsage={"prior":{"inputTokens":40}})
        got=reported_usage(raw)
        self.assertEqual(got["input_tokens"],12)
        self.assertEqual(got["credits"],0)
        self.assertEqual(got["credit_status"],"known")
        self.assertEqual(got["actual_models"],["actual-fast","actual-other"])
    def test_partial_unknown_and_no_old_fallback(self):
        partial=reported_usage(result({"usage":{"output_tokens":1},"credits":1.5,"creditStatus":"partial"}))
        unknown=reported_usage(result({"usage":{"output_tokens":2},"creditStatus":"unknown"}))
        missing=reported_usage(result({"usage":{},"credits":False,"creditStatus":"known"}))
        self.assertEqual(partial["credit_status"],"partial")
        for u in (unknown,missing):
            self.assertNotIn("credits",u)
            self.assertEqual(u["credit_status"],"unknown")
        self.assertNotIn("input_tokens",unknown)
        self.assertNotIn("actual_models",unknown)
    def test_legacy_and_model_attribution(self):
        legacy=reported_usage(json.dumps({"type":"result","result":"ok","usage":{"input_tokens":10},
             "_meta":{"codebuddy.ai/sessionCost":{"totalCredits":0}},"modelUsage":{"routed":{"inputTokens":10}}}))
        self.assertEqual(legacy["credit_status"],"known")
        self.assertEqual(legacy["actual_models"],["routed"])
        self.assertEqual(legacy["credits"],0)
        self.assertEqual(usage({"actual_models":["valid",{}, "invalid token", "valid"],"credits":-5})["actual_models"],["valid"])
    def test_aggregate_completeness(self):
        rows=[{"input_tokens":2,"credits":0},{"output_tokens":3},
              {"credits":2,"credit_status":"partial","actual_models":["model-a","model-a"]},{}]
        a=aggregate_usage(rows)
        self.assertEqual(a["tasks"],4)
        self.assertEqual(a["reported_tasks"],3)
        self.assertEqual(a["credit_status_counts"],{"known":1,"partial":1,"unknown":2})
        self.assertEqual(a["counter_reported_tasks"]["credits"],2)
        self.assertEqual(a["totals"]["credits"],2)
        self.assertEqual(a["actual_model_tasks"],1)
        self.assertEqual(a["actual_model_task_counts"],{"model-a":1})
        self.assertIsNone(a["balance"])
    def test_web_task_records_display_reported_task_credits(self):
        # Real owner HTTP dashboard and detail using isolated SQLite and
        # the same CLI terminal snapshot parser as the Worker. No inference.
        import os,subprocess,sys
        script=r"""
import json,re
from html import unescape
from starlette.testclient import TestClient
from hub.server import app,store
from worker.runner import reported_usage
from hub.web import task_credits
def record(title,status,total):
    job=store.submit(title,"offline fixture")
    task=store.claim("fixture")
    assert task["id"]==job["id"]
    raw=json.dumps({"type":"result","result":"fixture","_meta":{
        "codebuddy.ai/turnUsage":{"kind":"snapshot","total":total,"stages":[]}}})
    store.finish(task["id"],task["lease"],"fixture",status,reported_usage=reported_usage(raw))
    return job["id"]
cases={
 "credit-case-zero":(record("credit-case-zero","succeeded",{"credits":0,"creditStatus":"known"}),"0"),
 "credit-case-paid":(record("credit-case-paid","succeeded",{"credits":0.4,"creditStatus":"known"}),"0.4"),
 "credit-case-partial":(record("credit-case-partial","failed",{"credits":0.4,"creditStatus":"partial"}),"0.4（部分）"),
 "credit-case-unknown":(record("credit-case-unknown","failed",{"credits":999,"creditStatus":"unknown","usage":{"input_tokens":1000}}),"未知"),
 "credit-case-cancelled":(record("credit-case-cancelled","cancelled",{"creditStatus":"unknown","usage":{"output_tokens":1}}),"未知"),
 "credit-case-cancelled-reported":(record("credit-case-cancelled-reported","cancelled",{"credits":0.4,"creditStatus":"known"}),"0.4"),
 "credit-case-null":(record("credit-case-null","succeeded",{"credits":None,"creditStatus":"known"}),"未知"),
}
# A genuine historical row without a usage report and one old-style
# CLI result whose persisted evidence predates credit_status.
j=store.submit("credit-case-history","offline fixture")
task=store.claim("fixture")
store.finish(task["id"],task["lease"],"fixture","succeeded")
cases["credit-case-history"]=(j["id"],"未知")
j=store.submit("credit-case-legacy-value","offline fixture")
task=store.claim("fixture");store.finish(task["id"],task["lease"],"fixture","succeeded")
with store.db(True) as db:
    db.execute("UPDATE tasks SET usage=? WHERE id=?",(json.dumps({"credits":0.4}),j["id"]))
cases["credit-case-legacy-value"]=(j["id"],"0.4")
j=store.submit("credit-case-interrupted","offline fixture")
task=store.claim("fixture")
with store.db(True) as db:db.execute("UPDATE tasks SET lease_until=1 WHERE id=?",(j["id"],))
store.reap()
cases["credit-case-interrupted"]=(j["id"],"未知")
assert task_credits(None)=="未知"
assert task_credits({"credit_status":"known","credits":False})=="未知"
assert task_credits({"credit_status":"partial","credits":0})=="0（部分）"
with TestClient(app,base_url="https://credit-fixture.invalid") as c:
    assert c.get("/",follow_redirects=False).status_code==303
    assert c.get("/task/"+cases["credit-case-paid"][0],follow_redirects=False).status_code==303
    r=c.post("/login",headers={"Origin":"https://credit-fixture.invalid"},data={"password":"f"*24},follow_redirects=False)
    assert r.status_code==303
    page=c.get("/?q=credit-case-").text
    assert "<th>消耗积分</th>" in page
    def strip(text):return unescape(re.sub(r"<[^>]*>","",text))
    rows={}
    for row in re.findall(r"<tr>(.*?)</tr>",page,re.S):
        cells=re.findall(r"<td[^>]*>(.*?)</td>",row,re.S)
        if len(cells)==6:rows[strip(cells[0])]=strip(cells[3])
    assert rows=={title:value for title,(_,value) in cases.items()},rows
    for title,(id,value) in cases.items():
        detail=c.get("/task/"+id).text
        assert "已报告积分 "+value+"</p>" in detail,(title,value)
    assert 'colspan="6"' in c.get("/?q=does-not-exist").text
"""
        with tempfile.TemporaryDirectory() as d:
            env={**os.environ,"HUB_DB":str(Path(d)/"credits.sqlite3"),"HUB_MODE":"https","HUB_BASE_URL":"https://credit-fixture.invalid",
                 "ADMIN_PASSWORD":"f"*24,"WORKER_TOKEN":"a"*40,"ALLOW_HTTP_DEV":"0","PYTHONDONTWRITEBYTECODE":"1"}
            p=subprocess.run([sys.executable,"-c",script],cwd=Path(__file__).resolve().parents[1],env=env,
                             capture_output=True,text=True,timeout=30)
            self.assertEqual(p.returncode,0,p.stdout+"\n"+p.stderr)
    def test_advertised_windows_only(self):
        settings={"model":"m","catalog":clean_catalog([{"id":"m","windows":["auto",65536,"128k"],"credits":0}])}
        self.assertEqual(settings["catalog"][0]["credits"],"0")
        self.assertEqual(options(settings,override={"context_window":"64k"})["context_window"],"64k")
        with self.assertRaisesRegex(ValueError,"context window"):
            options(settings,override={"context_window":"256k"})
        self.assertEqual(options(settings,override={"context_window":"default"})["context_window"],"default")
        settings["catalog"]=clean_catalog([{"id":"m","windows":[]}])
        self.assertEqual(options(settings,override={"context_window":"256k"})["context_window"],"256k")


if __name__ == "__main__":
    unittest.main()
