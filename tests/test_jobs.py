"""Task lifecycle, execution policy and legacy compatibility."""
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
import sqlite3
import time
import pathlib
from contextlib import nullcontext,contextmanager
from worker.runner import WorkBuddy
from worker.runner import result_text
from worker.runner import reported_usage
from worker.catalog import discover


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

    def test_web_snapshot_is_read_only_while_writer_holds_lock(self):
        # Expired lease and old auth/log data are not swept by owner GETs.
        # MCP status must still run the original sweep once the writer clears.
        t=self.s.submit("expired","fixture")
        running=self.s.claim("worker")
        self.assertEqual(t["id"],running["id"])
        old=self.s.submit("finished", "fixture")["id"]
        self.s.auth_put("fixture","old",{"x":1},int(time.time())-10)
        with self.s.db(True) as writer:
            writer.execute("UPDATE tasks SET lease_until=? WHERE id=?",(int(time.time())-10,t["id"]))
            writer.execute("UPDATE tasks SET status='succeeded',finished=?,log='old log' WHERE id=?",
                           (int(time.time())-30*86400,old))
        with self.s.db(True) as writer:
            writer.execute("UPDATE tasks SET summary='uncommitted' WHERE id=?",(t["id"],))
            with patch.object(self.s,"reap",side_effect=AssertionError("owner GET must not reap")):
                snap=self.s.web_snapshot(usage=True,catalog=True)
                self.assertEqual(snap["status"]["counts"],{"running":1,"succeeded":1})
                self.assertEqual(snap["status"]["today_started"],1)
                self.assertEqual(snap["usage"]["tasks"],1)
                self.assertEqual(self.s.web_task_detail(t["id"])["summary"],"")
                self.assertEqual(self.s.web_task_detail(old,True)["log"],"old log")
                self.assertIsNone(snap["catalog"]["observed_at"])
                self.assertNotIn("catalog_job",snap["settings"])
                self.assertNotIn("restore_recovery_proof",snap["settings"])
            self.assertIsNotNone(writer.execute("SELECT 1 FROM auth WHERE kind='fixture' AND key='old'").fetchone())
        with self.assertRaises(sqlite3.OperationalError), self.s.web_db() as c:
            c.execute("UPDATE tasks SET title='must-not-write'")
        self.assertEqual(self.s.status()["counts"],{"interrupted":1,"succeeded":1})
        self.assertEqual(self.s.web_task_detail(old,True)["log"],"")
        with self.s.db() as c:
            self.assertIsNone(c.execute("SELECT 1 FROM auth WHERE kind='fixture' AND key='old'").fetchone())

    def test_web_detail_and_project_projection_never_read_protected_or_heavy_fields(self):
        project=Projects(self.s)
        pid=project.save("fixture","owner/repo","main","secret-token-fixture",
                         rules="private-rules",knowledge_bank="test-bank")
        t=self.s.submit("fixture","prompt",mode="project",project_id=pid)["id"]
        with self.s.db(True) as c:
            c.execute("UPDATE tasks SET log=?,handoff='context',lease='secret-lease' WHERE id=?",("z"*25000,t))
            self.s._file(c,t,"output","result.txt",b"private-payload")
        expected=self.s.get(t);expected.update(instruction="prompt",handoff="context")
        protected=[]
        orig=self.s.db
        @contextmanager
        def traced(*args,**kwargs):
            with orig(*args,**kwargs) as c:
                def auth(action,table,column,*_):
                    if action==sqlite3.SQLITE_READ and (table,column) in {
                          ("projects","token"),("tasks","log"),("tasks","lease"),
                          ("tasks","lease_until"),("files","data")}:
                        protected.append((table,column))
                        return sqlite3.SQLITE_DENY
                    return sqlite3.SQLITE_OK
                c.set_authorizer(auth)
                yield c
        with patch.object(self.s,"db",traced):
            self.assertEqual(self.s.web_task_detail(t),expected)
            self.assertEqual(project.choices(),[{"id":pid,"name":"fixture","enabled":1}])
            listing=project.web_list()[0]
            self.assertNotIn("token",listing);self.assertNotIn("rules",listing)
            edit=project.web_get(pid)
            self.assertEqual(edit["rules"],"private-rules")
            self.assertNotIn("token",edit)
        self.assertEqual(protected,[])
        self.assertEqual(self.s.web_task_detail(t,True)["log"],"z"*16000)
        with self.assertRaises(ValueError):project.web_get("missing")
        with self.assertRaises(ValueError):self.s.web_task_detail("missing")

    def test_web_catalog_observed_at_retains_last_success_not_failure(self):
        self.catalog({"id":"m","credits":"x0.03"})
        before=self.s.web_snapshot(catalog=True)["catalog"]
        self.assertIsInstance(before["observed_at"],int)
        self.assertEqual(before["models"][0]["credits"],"x0.03")
        self.assertNotIn("max_input",before["models"][0])
        self.s.catalog_request()
        pending=self.s.web_snapshot(catalog=True)["catalog"]
        self.assertEqual(pending["observed_at"],before["observed_at"])
        job=self.s.catalog_claim("w","fake","ready")
        self.s.catalog_finish("w",job["id"],job["lease"],[],"fixture-error")
        after=self.s.web_snapshot(catalog=True)["catalog"]
        self.assertEqual(after["observed_at"],before["observed_at"])
        self.assertEqual(after["refresh"]["status"],"failed")
        self.assertEqual(after["models"],before["models"])
        # The original MCP catalog keys and legacy status contract remain.
        self.assertNotIn("observed_at",self.s.catalog_status())
        self.assertNotIn("health_fence",self.s.status())

    def test_web_worker_mixed_version_and_log_retention_index(self):
        from hub import VERSION
        self.assertNotIn('worker_version',self.s.web_snapshot()['claim_blocked'])
        with self.s.db(True) as c:
            self.s.worker_seen(c,'old','2.192.0','ready','0.4.3')
        self.assertIn('worker_version',self.s.web_snapshot()['claim_blocked'])
        self.assertNotIn('claim_blocked',self.s.status())
        with self.s.db(True) as c:self.s.worker_seen(c,'current','2.192.0','ready',VERSION)
        self.assertNotIn('worker_version',self.s.web_snapshot()['claim_blocked'])
        self.assertEqual({w['worker_version'] for w in self.s.web_snapshot()['status']['workers']},{VERSION,'0.4.3'})
        old=self.s.submit('old','fixture')['id'];new=self.s.submit('new','fixture')['id']
        with self.s.db(True) as c:
            c.execute("UPDATE tasks SET finished=?,log='retained',status='succeeded' WHERE id=?",(int(time.time())-30*86400,old))
            c.execute("UPDATE tasks SET finished=?,log='retained',status='succeeded' WHERE id=?",(int(time.time()),new))
            template=("INSERT INTO tasks(id,title,instruction,mode,executor,origin,status,created,timeout) VALUES(?,?,?,?,?,?,?,?,?)")
            c.executemany(template,((f'{100000+i:032x}','history','x','text','workbuddy','web','succeeded',1,30) for i in range(5000)))
            c.execute("DROP INDEX task_log_retention")
        again=Store(self.root/'jobs.db')
        with again.db() as c:
            plan=" ".join(str(r[-1]) for r in c.execute("EXPLAIN QUERY PLAN UPDATE tasks SET log='' WHERE finished<? AND log<>''",(int(time.time()),)))
            self.assertIn('task_log_retention',plan)
        again.reap()
        self.assertEqual(again.web_task_detail(old,True)['log'],'')
        self.assertEqual(again.web_task_detail(new,True)['log'],'retained')

    def test_mixed_catalog_attempts_preserve_event_order_and_mcp_contract(self):
        from hub import management as mg
        from hub.admin_protocol import canonical
        with patch('hub.store.now',return_value=1234567890),patch('hub.management.now',return_value=1234567890):
            self.s.catalog_request()
            job=self.s.catalog_claim('w','fixture','ready')
            self.s.catalog_finish('w',job['id'],job['lease'],[],'old failure')
            with self.s.db(True) as c:
                oid='a'*32
                epoch=mg.meta(c)['restore_epoch']
                c.execute("""INSERT INTO mgmt_ops(op_id,actor_kind,actor_key,request_id,fingerprint,operation,payload,expected_revision,catalog_generation,restore_epoch,state,created,deadline,result,finished)
                    VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",(oid,'owner','owner','fixture','a'*64,'models.refresh','{}',0,0,epoch,'committed_confirmed',1234567890,1234567990,'{}',1234567890))
                mg.audit(c,'worker','models.refresh',oid,'committed_confirmed')
            view=self.s.web_snapshot(catalog=True)['catalog']
            self.assertEqual(view['latest_attempt']['status'],'succeeded')
            self.assertEqual(view['refresh'],view['latest_attempt'])
            self.assertEqual(self.s.catalog_status()['refresh'],view['latest_attempt'])
            self.assertNotIn('latest_attempt',self.s.catalog_status())
            with self.s.db(True) as c:
                c.execute("UPDATE mgmt_ops SET state='failed_no_effect',result=? WHERE op_id=?",(json.dumps({'code':'fixture_failure'}),oid))
                mg.audit(c,'worker','models.refresh',oid,'failed_no_effect')
            self.s.catalog_request()
            self.assertEqual(self.s.web_snapshot(catalog=True)['catalog']['latest_attempt']['status'],'queued')
            job=self.s.catalog_claim('w','fixture','ready')
            self.s.catalog_finish('w',job['id'],job['lease'],[{'id':'fixture'}],'')
            self.assertEqual(self.s.web_snapshot(catalog=True)['catalog']['latest_attempt']['status'],'succeeded')
            with self.s.db(True) as c:c.execute("DELETE FROM mgmt_audit WHERE effect='models.refresh'")
            self.assertEqual(self.s.web_snapshot(catalog=True)['catalog']['latest_attempt']['status'],'unknown')

    def test_catalog_cross_second_terminal_sequence_and_expiry(self):
        from hub import management as mg
        with patch('hub.store.now',return_value=100),patch('hub.management.now',return_value=100):
            with self.s.db(True) as c:
                oid='b'*32;epoch=mg.meta(c)['restore_epoch']
                c.execute("""INSERT INTO mgmt_ops(op_id,actor_kind,actor_key,request_id,fingerprint,operation,payload,expected_revision,catalog_generation,restore_epoch,state,created,deadline,result,finished) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",(oid,'owner','owner','fixture-seq','b'*64,'models.refresh','{}',0,0,epoch,'committed_confirmed',100,200,'{}',100))
                mg.audit(c,'worker','models.refresh',oid,'committed_confirmed')
            self.s.catalog_request()
            job=self.s.catalog_claim('w','fixture','ready')
            with patch('hub.management.now',return_value=101):
                self.s.catalog_finish('w',job['id'],job['lease'],[],'latest failure')
            view=self.s.web_snapshot(catalog=True)['catalog']
            self.assertEqual(view['latest_attempt'],{'status':'failed','finished':100,'error':'latest failure'})
            self.assertEqual(self.s.catalog_status()['refresh'],view['latest_attempt'])
            self.assertNotIn('id',view['refresh']);self.assertNotIn('finish_seq',view['refresh'])
            # Legacy evidence remains bound to its own event, after audit trim.
            with self.s.db(True) as c:
                c.execute("DELETE FROM mgmt_audit WHERE effect='legacy.catalog.finish'")
            self.assertEqual(self.s.catalog_status()['refresh']['error'],'latest failure')
            self.s.catalog_request()
        before=self.s.settings()['catalog_job']
        with patch('hub.store.now',return_value=before['expires']+1):
            self.assertIsNone(self.s.catalog_claim('w','fixture','ready'))
        self.s.reap()
        current=self.s.settings()['catalog_job']
        self.assertEqual(current['id'],before['id'])
        self.assertGreater(current['finish_seq'],0)
        with self.s.db() as c:
            self.assertEqual(c.execute("SELECT COUNT(*) FROM mgmt_audit WHERE effect='legacy.catalog.expired' AND target=?",(before['id'],)).fetchone()[0],1)
        self.assertEqual(self.s.catalog_status()['refresh']['error'],'Catalog request expired')

    def test_claim_storage_diagnostic_matches_guard_without_mutation(self):
        from hub.control_space import LOW_BYTES,WAL_HIGH
        task=self.s.submit('pending','fixture')['id']
        ctl=self.s.control
        for values,expected in (((LOW_BYTES-1,100,0),'storage_space'),((LOW_BYTES+1,63,0),'storage_space'),((LOW_BYTES+1,100,WAL_HIGH+1),'storage_wal')):
            with self.subTest(expected=expected,values=values),patch.object(ctl,'pressure',return_value=values):
                before=ctl.valid()
                self.assertIn(expected,self.s.web_snapshot()['claim_blocked'])
                with self.assertRaises(ValueError):self.s.claim('w')
                self.assertEqual(ctl.valid(),before);self.assertEqual(self.s.get(task)['status'],'queued')
        with patch.object(ctl,'pressure',side_effect=OSError('fixture')):
            self.assertIn('storage_unknown',self.s.web_snapshot()['claim_blocked'])
        self.assertTrue(ctl.release('stoploss'))
        self.assertIn('storage_reserve',self.s.web_snapshot()['claim_blocked'])
        with self.assertRaises(ValueError):self.s.claim('w')
        self.assertTrue(ctl.group_valid('admin_reconcile'))

    def test_web_snapshot_indexes_and_client_counts(self):
        # Simulate the actual prior database with existing rows and no new
        # indexes, then reopen without dropping any business data.
        ids=[self.s.submit("same time "+str(i),"fixture")["id"] for i in range(3)]
        with self.s.db(True) as c:
            c.execute("UPDATE tasks SET created=0")
            for index in ("task_started","task_created","task_project_created","file_kind_size"):
                c.execute("DROP INDEX "+index)
        before=self.s.list()
        self.assertEqual([x["id"] for x in before],ids[::-1])
        again=Store(self.root/"jobs.db")
        self.assertEqual(again.list(),before)
        with again.db() as c:
            queries=[
                ("SELECT COUNT(*) FROM tasks WHERE started>=1","task_started"),
                ("SELECT id,title FROM tasks ORDER BY created DESC,rowid DESC LIMIT 50","task_created"),
                ("SELECT id,title FROM tasks WHERE project_id='p' ORDER BY created DESC,rowid DESC LIMIT 50","task_project_created"),
                ("SELECT kind,COUNT(*),COALESCE(SUM(size),0) FROM files GROUP BY kind","file_kind_size"),
            ]
            for sql,index in queries:
                plan=" ".join(r[3] for r in c.execute("EXPLAIN QUERY PLAN "+sql))
                self.assertIn(index,plan)
                self.assertNotIn("TEMP B-TREE",plan)
        now=int(time.time())
        for kind,key,value,expires in (
            ("client","a",{"client_name":"Alpha"},0),("client","b",{},0),
            ("refresh","r1",{"client_id":"a"},now+60),("refresh","r2",{"client_id":"a"},now+60),
            ("refresh","old",{"client_id":"b"},now-1),("refresh","elsewhere",{"client_id":"c"},now+60),
            ("access","not-refresh",{"client_id":"b"},now+60),
        ):self.s.auth_put(kind,key,value,expires)
        self.assertEqual(self.s.clients(),[{"id":"b","name":"MCP client","active":0},{"id":"a","name":"Alpha","active":2}])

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
        self.assertTrue(self.s.web_snapshot()["status"]["health_fence"])
        with self.assertRaises(ValueError):self.s.configure(paused=False)

    def test_classified_account_pause_allows_explicit_recovery_but_keeps_real_fence(self):
        for reason in ("account_login","account_credits"):
            self.s.submit("account check","fixture")
            next_id=self.s.submit("next","fixture")["id"]
            task=self.s.claim("w")
            self.s.finish(task["id"],task["lease"],"w","failed",pause=True,pause_reason=reason)
            self.assertTrue(self.s.settings()["paused"])
            self.assertFalse(self.s.web_snapshot()["status"]["health_fence"])
            self.assertIsNone(self.s.claim("w"))
            with self.s.db() as c:
                row=c.execute("SELECT detail FROM mgmt_audit WHERE effect='account.pause' AND target=?",(task["id"],)).fetchone()
                self.assertEqual(json.loads(row["detail"])["reason"],reason)
            self.s.configure(paused=False)
            next_task=self.s.claim("w");self.assertEqual(next_task["id"],next_id)
            self.s.finish(next_task["id"],next_task["lease"],"w","succeeded")
        self.s.configure(concurrency=2)
        self.s.submit("storage failure","fixture")
        self.s.submit("in-flight account failure","fixture")
        first=self.s.claim("a");second=self.s.claim("b")
        self.s.configure(paused=True)
        self.s.finish(first["id"],first["lease"],"a","failed",pause=True)
        with self.s.db() as c:
            original=c.execute("SELECT health_fence FROM mgmt_admission").fetchone()[0]
        self.s.finish(second["id"],second["lease"],"b","failed",pause=True,pause_reason="account_login")
        with self.s.db() as c:self.assertEqual(c.execute("SELECT health_fence FROM mgmt_admission").fetchone()[0],original)
        self.assertTrue(original)
        self.assertTrue(self.s.settings()["paused"])
        with self.assertRaises(ValueError):self.s.configure(paused=False)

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
        self.assertEqual(result["pause_reason"],"account_credits")

    def test_account_reason_requires_cli_diagnostic_and_complete_collection(self):
        result=self.execute("import sys; sys.exit('login required')")
        self.assertEqual(result["pause_reason"],"account_login")
        # An ordinary final narrative is not proof of an actual account error.
        self.assertEqual(runner.account_problem('{"type":"result","result":"login required"}',"",confirmed=True),"")
        with patch.object(runner,"collect_results",return_value="workspace storage failure"):
            failed=self.execute("import sys; sys.exit('login required')")
        self.assertTrue(failed["pause"])
        self.assertNotIn("pause_reason",failed)
        self.assertEqual(failed["error"],"Incomplete result collection: workspace storage failure")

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
            # The reserved filename must not mask a genuine ordinary storage
            # error, or permit an agent-supplied patch into the outcome.
            import io,errno
            from contextlib import redirect_stdout
            def storage_error(out,errors):
                errors.add(errno.EIO);return {"repo-review.patch":"bWFudWFs"}
            capture=io.StringIO()
            with patch.object(runner,"collect",side_effect=storage_error),redirect_stdout(capture):
                runner.collect_entry(root,"baseline","True")
            self.assertEqual(json.loads(capture.getvalue()),{"artifacts":{},"collection_error":"workspace storage failure"})

    def test_short_process_is_still_subject_to_output_limit(self):
        with patch.object(runner,"MAX_CLI_OUTPUT",64):
            result=self.execute("""import sys, json
print("x"*80,file=sys.stderr)
print(json.dumps({"type":"result","result":"OK"}))
""")
        self.assertEqual(result["status"],"failed")
        self.assertIn("output exceeded",result["error"])


class Version020(unittest.TestCase):
    def setUp(self):
        self.d=tempfile.TemporaryDirectory()
        self.addCleanup(self.d.cleanup)
        self.s=Store(self.d.name+"/db")
    def catalog(self,items=None):
        self.s.catalog_request()
        job=self.s.catalog_claim("w","2.192.0","ready")
        self.assertIsNotNone(job)
        self.assertIsNone(self.s.claim("other"))
        self.assertIsNone(self.s.catalog_claim("other","",""))
        with self.assertRaises(ValueError):self.s.catalog_finish("other",job["id"],job["lease"],[],"")
        self.s.catalog_finish("w",job["id"],job["lease"],items or [{"id":"fast","name":"Fast","efforts":["low"]},{"id":"slow","name":"Slow"}],"")
        self.assertNotIn("lease",self.s.catalog_status()["refresh"])
    def test_models_snapshot_and_drift(self):
        self.catalog()
        self.s.configure(model_policy=True,enabled_models=["fast"],model="fast",max_turns=8,context_window="64k",effort="low")
        with self.assertRaises(ValueError):self.s.submit("x","x",execution={"model":"slow"})
        with self.assertRaises(ValueError):self.s.submit("x","x",execution={"context_window":"1k"})
        with self.assertRaises(ValueError):self.s.submit("x","x",execution={"effort":"high"})
        a=self.s.submit("x","x");self.s.configure(max_turns=12)
        t=self.s.claim("w")
        self.assertEqual(t["model"],"fast");self.assertEqual(t["max_turns"],8)
        self.assertEqual(t["context_window"],"64k")
        cmd=WorkBuddy().command(t,"brief");self.assertIn("stream-json",cmd);self.assertIn("--effort",cmd);self.assertIn("--context-window",cmd)
        self.s.finish(a["id"],t["lease"],"w","succeeded",reported_usage={"input_tokens":21976,"output_tokens":4,"credits":0,"garbage":"secret"})
        u=self.s.usage_totals();self.assertEqual(u["totals"]["credits"],0);self.assertEqual(u["totals"]["input_tokens"],21976);self.assertEqual(u["reported_tasks"],1)
        b=self.s.submit("y","y");self.catalog([{"id":"slow","name":"Slow"}]);self.assertIsNone(self.s.claim("w"));self.assertEqual(self.s.get(b["id"])["status"],"failed")
    def test_context_and_cross_project(self):
        p=Projects(self.s)
        a=p.save("A","o/a","main","token")
        b=p.save("B","o/b","main","token")
        task=self.s.submit("accepted","x","project",project_id=a);t=self.s.claim("w")
        r=self.s.finish(task["id"],t["lease"],"w","succeeded",summary="approved context",artifacts={"a.txt":b"file"})
        self.s.review(task["id"],"accepted")
        with self.assertRaises(ValueError):self.s.submit("other","x","project",project_id=b,artifact_ids=[r["artifacts"][0]["id"]])
        x=self.s.submit("next","x","project",project_id=a);t=self.s.claim("w")
        self.assertIn("approved context",t["handoff"])
        self.s.finish(x["id"],t["lease"],"w","failed")
        self.s.submit("independent","x","project",project_id=a,execution={"context_mode":"independent"});t=self.s.claim("w")
        self.assertEqual(t["handoff"],"")
        self.s.finish(t["id"],t["lease"],"w","failed")
        p.save("A","o/a","main","",pid=a,enabled=False)
        with self.assertRaises(ValueError):self.s.submit("disabled","x","project",project_id=a)
    def test_migration(self):
        d=self.s.path
        with self.s.db(True) as c:
            for col in ("options","handoff","usage","delivery_repo","delivery_branch","delivery_commit","delivery_base"):
                c.execute("ALTER TABLE tasks DROP COLUMN "+col)
            for col in ("options","enabled","last_check"):c.execute("ALTER TABLE projects DROP COLUMN "+col)
            c.execute("INSERT INTO tasks(id,title,instruction,mode,executor,origin,status,created,timeout) VALUES('old','old','old','text','workbuddy','web','succeeded',0,30)")
            c.execute("INSERT INTO projects VALUES('p','test','o/r','main','old-token','','')")
            c.execute("INSERT INTO files VALUES('f','old','output','a',X'31',1,'hash')")
            c.execute("INSERT INTO auth VALUES('client','old-client','{}',0)")
        migrated=Store(d)
        self.assertEqual(migrated.get("old")["options"],{})
        self.assertEqual(migrated.artifact("f")["data"],b"1")
        self.assertEqual(Projects(migrated).get("p")["token"],"old-token")
        self.assertIsNotNone(migrated.auth_get("client","old-client"))
        self.assertEqual(Store(d).get("old")["status"],"succeeded")
    def test_stream_and_missing_cost(self):
        raw='{"type":"system"}\n'+json.dumps({"type":"result","result":"B2K_OK","session_id":"fake","usage":{"input_tokens":21976,"output_tokens":4,"cache_read_input_tokens":1280},"_meta":{"codebuddy.ai/sessionCost":{"totalCredits":0.25}}})+"\n"
        self.assertEqual(result_text(raw),("B2K_OK","fake"))
        self.assertEqual(reported_usage(raw)["credits"],0.25)
        self.assertNotIn("credits",reported_usage('{"type":"result","result":"ok","usage":{"input_tokens":2}}'))
        self.assertEqual(reported_usage("not json"),{})
        with self.assertRaises(ValueError):result_text('{"type":"system"}\n{"type":"tool_result","result":"not final"}')
    def test_acp_probe(self):
        from worker import runner
        root=pathlib.Path(self.d.name);binary=root/"codebuddy"
        binary.write_text("""#!/usr/bin/env python3
import sys,json,os
a=sys.argv[1:]
assert a==['--acp','--setting-sources','','--settings','{"disableAllHooks":true}','--strict-mcp-config','--mcp-config','{"mcpServers":{}}','--no-session-persistence'], a
assert 'NODE_OPTIONS' not in os.environ and 'WORKER_TOKEN' not in os.environ and 'CODEBUDDY_MCP_CONFIG' not in os.environ
assert os.path.basename(os.getcwd()).startswith('catalog-')
assert os.environ['TMPDIR']==os.getcwd()
for line in sys.stdin:
 m=json.loads(line)
 if m['method']=='initialize':r={'protocolVersion':1}
 elif m['method']=='session/new':
  assert m['params']['mcpServers']==[]
  r={'models':{'availableModels':[{'modelId':'verified','name':'Verified','credits':'x0.1','maxInputTokens':64000,'effortOptions':['low']}]}}
 else:raise SystemExit(99)
 print(json.dumps({'jsonrpc':'2.0','id':m['id'],'result':r}),flush=True)
""")
        binary.chmod(0o755)
        env=dict(os.environ,PATH=str(root)+":"+os.environ["PATH"],NODE_OPTIONS="ignored",WORKER_TOKEN="synthetic",CODEBUDDY_MCP_CONFIG="ignored")
        models=discover(root,env,{},lambda p:None,runner.kill)
        self.assertEqual(models[0]["id"],"verified")
    def test_draft_continuation(self):
        class Remote(Projects):
            head="old";draft=True
            def client(self,p):return nullcontext(None)
            def api(self,c,method,path,**kwargs):
                if path.endswith("/pulls/1"):return {"state":"open","draft":self.draft,"head":{"ref":"agent-hub/original","sha":self.head,"repo":{"full_name":"o/r"}},"base":{"ref":"main"}}
                if "/git/commits/" in path:return {"tree":{"sha":"tree"}}
                if path.endswith("/blobs"):return {"sha":"blob"}
                if path.endswith("/trees"):return {"sha":"tree2"}
                if path.endswith("/commits"):return {"sha":"new"}
                if method=="PATCH" and path.endswith("/agent-hub/original"):
                    assert kwargs["json"]["force"] is False
                    self.head=kwargs["json"]["sha"];return {}
                raise AssertionError((method,path))
        p=Remote(self.s);pid=p.save("repo","o/r","main","token")
        a=self.s.submit("original","x","project",project_id=pid);t=self.s.claim("w")
        self.s.finish(t["id"],t["lease"],"w","succeeded")
        with self.s.db(True) as c:c.execute("UPDATE tasks SET pr_url='https://github.com/o/r/pull/1',delivery_repo='o/r',delivery_branch='agent-hub/original',delivery_commit='old',delivery_base='main' WHERE id=?",(a["id"],))
        child=self.s.follow_up(a["id"],"fix",artifact_ids=[]);t=self.s.claim("w")
        with self.s.db(True) as c:c.execute("UPDATE tasks SET base_commit='old' WHERE id=?",(t["id"],))
        p.draft=False
        rejected=p.finish(t["id"],t["lease"],"w",[{"path":"README.md","base64":"YQ=="}],summary="fix")
        self.assertEqual(rejected["status"],"failed")
        self.assertIn("Draft PR changed",rejected["error"])
        self.assertEqual(p.head,"old")
        p.draft=True
        self.s.follow_up(a["id"],"fix",artifact_ids=[]);t=self.s.claim("w")
        with self.s.db(True) as c:c.execute("UPDATE tasks SET base_commit='old' WHERE id=?",(t["id"],))
        done=p.finish(t["id"],t["lease"],"w",[{"path":"README.md","base64":"YQ=="}],summary="fix")
        self.assertEqual(done["status"],"succeeded")
        self.assertEqual(done["pr_url"],"https://github.com/o/r/pull/1")
        self.assertEqual(p.head,"new")
        self.assertEqual(self.s.get(t["id"])["delivery_commit"],"new")
