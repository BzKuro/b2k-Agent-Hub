"""Offline contract tests. No external services or WorkBuddy credits needed."""
import concurrent.futures
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from hub.projects import Projects
from hub.store import Store
from worker import runner


class JobTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.s = Store(self.root / "jobs.db")

    def catalog(self, *items):
        self.s.catalog_request()
        j = self.s.catalog_claim("w", "fake", "ready")
        self.s.catalog_finish("w", j["id"], j["lease"], list(items), "")

    def test_pause_survives_disappearing_default(self):
        self.catalog({"id": "old"})
        self.s.configure(model_policy=True, enabled_models=["old"], model="old")
        self.catalog({"id": "new"})
        self.assertTrue(self.s.configure(paused=True)["paused"])
        with self.assertRaises(ValueError):
            self.s.submit("stale", "reply OK")
        self.s.configure(model="new", enabled_models=["new"], paused=False)
        self.s.submit("new", "reply OK")
        self.assertEqual(self.s.claim("w")["model"], "new")

    def test_effort_rechecked_before_cli(self):
        self.catalog({"id": "m", "efforts": ["low", "high"]})
        self.s.configure(model_policy=True, model="m", enabled_models=["m"])
        t = self.s.submit("frozen", "reply OK", execution={"effort": "high"})
        self.catalog({"id": "m", "efforts": ["low"]})
        self.assertIsNone(self.s.claim("w"))
        self.assertEqual(self.s.get(t["id"])["status"], "failed")
        self.assertEqual(self.s.status()["today_started"], 0)

    def test_concurrent_claim_and_daily_limit(self):
        self.s.configure(concurrency=4, daily_limit=1)
        job = self.s.submit("only", "reply OK")
        with concurrent.futures.ThreadPoolExecutor(4) as pool:
            results = list(pool.map(self.s.claim, ["a", "b", "c", "d"]))
        self.assertEqual([r["id"] for r in results if r], [job["id"]])
        self.s.submit("second", "reply OK")
        self.assertIsNone(self.s.claim("w"))
        self.assertEqual(self.s.status()["today_started"], 1)

    def test_lease_expiry_is_terminal_once(self):
        t = self.s.submit("lost", "test")
        job = self.s.claim("w")
        with self.s.db(True) as c:
            c.execute("UPDATE tasks SET lease_until=1")
        restarted = Store(self.s.path)
        restarted.reap()
        restarted.reap()
        self.assertEqual(restarted.get(t["id"])["status"], "interrupted")
        self.assertIsNone(restarted.claim("w"))
        with self.assertRaises(ValueError):
            restarted.finish(t["id"], job["lease"], "w", "succeeded")
        self.assertEqual(sum(e["event"] == "task.interrupted" for e in restarted.events()), 1)

    def test_chinese_follow_up_with_max_title(self):
        self.s.submit("复" * 80, "test", files={"a": b"old"})
        t = self.s.claim("w")
        self.s.finish(t["id"], t["lease"], "w", "succeeded", artifacts={"a": b"new"})
        self.s.follow_up(t["id"], "check")
        child = self.s.claim("w")
        self.assertLessEqual(len(child["title"].encode()), 240)
        self.assertTrue(child["title"].startswith("Follow-up: 复"))
        self.assertEqual(child["files"], [{"name": "a", "base64": "bmV3"}])

    def test_conflicting_inputs_are_rejected_before_queuing(self):
        for files in ({"a": b"a", "a/b": b"b"}, {"a/b": b"b", "a": b"a"}, {"文" * 86: b"x"}):
            with self.assertRaises(ValueError):
                self.s.submit("invalid", "test", files=files)
        self.assertFalse(self.s.list())

    def test_bad_catalog_does_not_discard_last_good_or_block_queue(self):
        self.catalog({"id": "ok"})
        self.catalog({"id": "bad", "windows": 3})
        status = self.s.catalog_status()
        self.assertEqual(status["refresh"]["status"], "failed")
        self.assertEqual(status["models"][0]["id"], "ok")
        self.s.submit("ok", "test")
        self.assertIsNotNone(self.s.claim("w"))

    def test_failed_project_check_exposes_no_request_secrets(self):
        p = Projects(self.s)
        pid = p.save("repo", "owner/repo", "main", "demo-placeholder")
        with patch.object(p, "client", side_effect=RuntimeError("sensitive-placeholder")):
            self.assertFalse(p.check(pid)["ok"])
        self.assertNotIn("sensitive-placeholder", str(p.list()))

    def test_aggregate_artifact_limits_and_duplicate_names(self):
        outputs=[]
        for name in ("a","b"):
            self.s.submit(name,"check")
            t=self.s.claim("w")
            done=self.s.finish(t["id"],t["lease"],"w","succeeded",artifacts={name:b"1234"})
            outputs.append(done["artifacts"][0]["id"])
        with patch("hub.store.MAX_TOTAL",7):
            with self.assertRaises(ValueError):
                self.s.submit("oversize","check",artifact_ids=outputs)
        for files in ({"a":b"old"},{"a/b":b"old"}):
            with self.assertRaises(ValueError):
                self.s.submit("conflict","check",files=files,artifact_ids=outputs)
        self.assertIsNone(self.s.claim("w"))

    def test_pause_on_account_failure_stops_next_job(self):
        self.s.submit("first","check")
        self.s.submit("second","check")
        t=self.s.claim("w")
        self.s.finish(t["id"],t["lease"],"w","failed",pause=True)
        self.assertIsNone(self.s.claim("w"))
        self.assertEqual(self.s.status()["counts"], {"failed":1,"queued":1})

    def test_workers_table_remains_compatible_with_previous_release(self):
        self.s.claim("worker","v2","ready","0.2.1")
        with self.s.db(True) as c:
            c.execute("INSERT OR REPLACE INTO workers VALUES('worker',strftime('%s','now'),'v1','ready')")
        old=self.s.status()["workers"][0]
        self.assertEqual((old["version"],old["worker_version"]),("v1",""))

    def test_personal_knowledge_bank_never_allowed(self):
        with self.assertRaises(ValueError):
            Projects(self.s).save("test","owner/repo","main","fixture",knowledge_bank="Personal")


class RunnerTests(unittest.TestCase):
    def execute(self, script, heartbeat=lambda: False, timeout=5):
        class Stub:
            def command(self, task, prompt):
                return [sys.executable, "-c", script]
        with tempfile.TemporaryDirectory() as d, patch.object(runner, "ROOT", Path(d)):
            task = {"mode": "text", "instruction": "ok", "timeout": timeout}
            result = runner.run_task(task, heartbeat, Stub())
            self.assertEqual(list(Path(d).iterdir()), [])
            return result

    def test_intermediate_event_not_counted_or_accepted(self):
        for event in ({"type": "assistant", "message": "partial"},
                      {"type": "tool_result", "result": "incomplete"},
                      {"type": "system", "text": "initializing"}):
            raw = json.dumps({**event, "usage": {"input_tokens": 40}})
            with self.assertRaises(ValueError):
                runner.result_text(raw)
            self.assertEqual(runner.reported_usage(raw), {})
        self.assertEqual(runner.result_text('{"result":"legacy"}')[0], "legacy")

    def test_cancel_and_lost_lease_prevent_process_start(self):
        def disconnected():
            raise ConnectionError()
        for check, status in ((lambda: True, "cancelled"), (disconnected, "failed")):
            with patch.object(runner.subprocess, "Popen", side_effect=AssertionError("started")) as proc:
                result = self.execute("pass", check)
                proc.assert_not_called()
                self.assertEqual(result["status"], status)

    def test_timeout_and_login_pause(self):
        result = self.execute("import time; time.sleep(10)", timeout=0.25)
        self.assertEqual(result["status"], "failed")
        self.assertIn("timed out", result["error"])
        result = self.execute("import sys; sys.exit('积分不足')")
        self.assertEqual(result["status"], "failed")
        self.assertTrue(result["pause"])

    def test_output_and_telemetry_are_separate(self):
        result = self.execute("""import json, sys
print(json.dumps({"type":"assistant","message":"internal-placeholder"}))
print(json.dumps({"type":"result","result":"OK","usage":{"input_tokens":7}}))
print("Authorization: Bearer sample-placeholder", file=sys.stderr)
""")
        self.assertEqual(result["status"], "succeeded")
        self.assertEqual(result["usage"]["input_tokens"], 7)
        self.assertNotIn("internal-placeholder", result["log"])
        self.assertNotIn("sample-placeholder", result["log"])
        self.assertTrue(result["log"])

    def test_normal_text_about_quota_does_not_pause_queue(self):
        result = self.execute("""import json
print(json.dumps({"type":"assistant","message":"testing quota exceeded"}))
print(json.dumps({"type":"result","is_error":True,"result":"ordinary build failure"}))
""")
        self.assertEqual(result["status"], "failed")
        self.assertFalse(result["pause"])

    def test_account_errors_can_precede_a_final_result(self):
        event={"type":"error","error":{"message":"login required"}}
        self.assertEqual(runner.account_problem(json.dumps(event),""),"login")
        self.assertEqual(runner.account_problem('{"type":"error","message":"额度不足"}',""),"credits")
        self.assertEqual(runner.account_problem('{"type":"tool_result","result":"quota exceeded"}',""),"")

    def test_worker_secrets_are_not_passed_to_cli(self):
        with patch.dict(os.environ, WORKER_TOKEN="fake", ADMIN_PASSWORD="fake", HINDSIGHT_TOKEN="fake"):
            self.assertFalse(set(runner.user_env()) & {"WORKER_TOKEN", "ADMIN_PASSWORD", "HINDSIGHT_TOKEN"})

    def test_only_collector_can_supply_project_review_patch(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d)
            (root/"out").mkdir()
            (root/"workspace").mkdir()
            (root/"out/repo-review.patch").write_text("manual")
            with self.assertRaises(SystemExit) as e:
                runner.collect_entry(root,"baseline","True")
            self.assertEqual(e.exception.code,65)

    def test_short_process_is_still_subject_to_output_limit(self):
        with patch.object(runner,"MAX_CLI_OUTPUT",64):
            result=self.execute("""import sys, json
print("x"*80,file=sys.stderr)
print(json.dumps({"type":"result","result":"OK"}))
""")
        self.assertEqual(result["status"],"failed")
        self.assertIn("output exceeded",result["error"])
