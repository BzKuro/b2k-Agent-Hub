"""Offline usage and catalog protocol regressions (no CLI or network)."""
import json
import unittest

from hub.options import clean_catalog, options, usage
from hub.usage import aggregate_usage
from worker.runner import reported_usage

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
    def test_advertised_windows_only(self):
        settings={"model":"m","catalog":clean_catalog([{"id":"m","windows":["auto",65536,"128k"],"credits":0}])}
        self.assertEqual(settings["catalog"][0]["credits"],"0")
        self.assertEqual(options(settings,override={"context_window":"64k"})["context_window"],"64k")
        with self.assertRaisesRegex(ValueError,"context window"):
            options(settings,override={"context_window":"256k"})
        self.assertEqual(options(settings,override={"context_window":"default"})["context_window"],"default")
        settings["catalog"]=clean_catalog([{"id":"m","windows":[]}])
        self.assertEqual(options(settings,override={"context_window":"256k"})["context_window"],"256k")

if __name__=="__main__":unittest.main()

