import json
import sqlite3
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from launchpad.spec import catalog
from launchpad.store import Store
from launchpad.telemetry import Span, TraceDB, current, observe, trace_job, trace_label
from launchpad.trace_report import export_report, summarize, timing


class TraceTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name)
        self.store = Store(self.path)
        self.entry = next(iter(catalog().values()))

    def job(self, *, label="trial-418", requirement="", mode="model"):
        identity = self.store.create({"entry": self.entry, "mode": mode, "requirement": requirement,
                                      "trace_label": label, "ttl": 30})
        return self.store.read(identity)

    def test_span_tree_resume_and_privacy(self):
        secret = "ark-123456789012345678901234-test"
        job = self.job(requirement="private input " + secret)
        with trace_job(self.path, job) as first:
            with observe("source.checkout", prompt=secret, headers={"authorization": secret}):
                pass
            first.result("paused", phase="built")
        with trace_job(self.path, job, resumed=True) as run:
            with observe("graph.research") as node:
                self.assertIs(current(), node)
                with observe("model.chat", role="research", model=secret, input_tokens=12, output_tokens=4,
                             provided_usage=True, request_body=secret) as model:
                    model.add(http_status=200)
            self.assertIs(current(), run)
            run.result("ok", outcome="delivered", reused_image=True)
        with trace_job(self.path, job, "preview.reclaim"):
            pass
        data = TraceDB(self.path).snapshot(job_id=job["id"])
        self.assertEqual(len(data["traces"]), 1)
        spans = {s["id"]: s for s in data["spans"]}
        self.assertNotEqual(first.run_id, run.run_id)
        self.assertEqual(spans[model.id]["parent"], node.id)
        self.assertEqual(spans[node.id]["parent"], run.id)
        self.assertEqual(spans[model.id]["attrs"], {"role": "research", "input_tokens": 12, "output_tokens": 4,
                                                    "provided_usage": True, "http_status": 200})
        self.assertNotIn(secret, json.dumps(data))
        self.assertEqual(summarize(data)["overall"]["delivered"], 1)
        self.assertEqual(summarize(data)["jobs"][0]["invocations"], 2)
        self.assertEqual(trace_label(secret), "")

    def test_abandoned_run_is_visible_but_not_assigned_an_estimated_duration(self):
        job = self.job()
        db = TraceDB(self.path)
        old = Span(db, db.register(job), name="job.run")
        db.start(old)
        with trace_job(self.path, job, resumed=True) as root:
            root.result("ok", outcome="delivered")
        data = db.snapshot()
        self.assertEqual(data["spans"][0]["status"], "interrupted")
        self.assertIsNone(data["spans"][0]["elapsed_ms"])
        self.assertEqual(summarize(data)["overall"]["time"]["n"], 0)

    def test_report_success_first_trial_repair_usage_and_export(self):
        job = self.job(requirement="Verify 418")
        with trace_job(self.path, job) as root:
            with observe("graph.verify_app") as check:
                check.result("error", reason_code="assertion_mismatch")
            with observe("graph.repair_checks", route="verify"):
                with observe("model.chat", model="test-model", role="acceptance_repair"):
                    pass
            with observe("graph.verify_app"):
                pass
            root.result("ok", outcome="delivered")
        with trace_job(self.path, self.job(label="other", mode="policy")) as pending:
            pending.result("paused")
        with trace_job(self.path, self.job(label="other")) as fail:
            with observe("model.chat", role="research", model="test-model") as m:
                m.result("error", http_status=401, reason_code="provider_http")
            fail.result("error", outcome="failed", phase="built")
        db = TraceDB(self.path)
        summary = summarize(db.snapshot())
        numbers = summary["overall"]
        self.assertEqual((numbers["jobs"], numbers["resolved"], numbers["delivered"]), (3, 2, 1))
        self.assertEqual((numbers["first_trial_n"], numbers["first_trial_pass"], numbers["reworked_delivered"]), (1, 0, 1))
        self.assertEqual(summary["failure_reasons"], [("provider_http:401", 1)])
        self.assertTrue(all(m["usage_calls"] == 0 for m in summary["models"]))
        data = db.snapshot(label="trial-418", mode="model")
        artifact = self.path / "report.zip"
        export_report(artifact, data)
        with zipfile.ZipFile(artifact) as zf:
            self.assertEqual(set(zf.namelist()), {"效果总结.md", "jobs.csv", "spans.csv", "traces.json"})
            self.assertEqual(len(json.loads(zf.read("traces.json"))["summary"]["jobs"]), 1)
        self.assertEqual(timing([1, 2, 3, 4])["p95_ms"], 4)

    def test_storage_failure_does_not_mask_task_operation(self):
        with patch.object(TraceDB, "start", side_effect=sqlite3.OperationalError("readonly")):
            with trace_job(self.path, self.job()) as span:
                self.assertIsNone(span.db)
                span.result("ok")


if __name__ == "__main__":
    unittest.main()
