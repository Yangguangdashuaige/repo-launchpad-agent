import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from launchpad.agents import AcceptanceAgent, TransientModelError
from launchpad.evidence import collect
from launchpad.spec import LaunchError, catalog
from launchpad.workflow import TrialFlow


WRONG = {"method": "GET", "path": "/?status=418", "status": 418}
RIGHT = {"method": "GET", "path": "/?x-set-response-status-code=418", "status": 418}


class FakeSandbox:
    def __init__(self):
        self.starts = 0

    def up(self, *_):
        self.starts += 1
        return 12345

    def logs(self):
        return "Listening"


class ScriptedModel:
    def __init__(self, on_deploy=()):
        self.calls = []
        self.on_deploy = list(on_deploy)

    def ask(self, role, objective, context):
        if "repository research agent" in role:
            self.calls.append("research")
            source = next(key for key, text in context.items() if "x-set-response-status-code" in text)
            return {"findings": [{"source": source, "fact": "x-set-response-status-code sets the requested HTTP status."}]}
        if "deployment agent" in role:
            self.calls.append("deploy")
            if self.on_deploy:
                raise self.on_deploy.pop(0)
            return {"port": 8080, "env": {}}
        if "repairing a flawed" in role:
            self.calls.append("repair")
            return {"checks": [RIGHT]}
        if "independent acceptance" in role:
            self.calls.append("acceptance")
            return {"checks": [WRONG]}
        self.calls.append("diagnosis")
        source = context["observations"]["findings"][0]["source"]
        return {"route": "acceptance", "reason": "The documentation uses a different query parameter.",
                "evidence": [source], "check_indices": [2]}


def verification(port, items, stop):
    return [{"path": item["path"], "passed": item != WRONG, "status": 200 if item == WRONG else item["status"]} for item in items]


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.entry = next(iter(catalog().values()))
        docs = "Intro\n" + "Unrelated filler which should not outrank API evidence.\n" * 240
        docs += "\n## Custom status code\nPass x-set-response-status-code as a query parameter to adjust the HTTP status.\n"
        (self.root / "README.md").write_text(docs, encoding="utf-8")
        self.events = []
        self.sandbox = FakeSandbox()

    def flow(self, model, requirement="Validate HTTP 418", sandbox=None):
        return TrialFlow(self.entry, self.root, requirement, model, sandbox or self.sandbox, "image", "relay", lambda: None,
                         lambda stage, **detail: self.events.append((stage, detail)))

    def test_evidence_search_finds_documentation_past_the_old_prefix(self):
        source = collect(self.root, self.entry, "Validate HTTP 418")
        self.assertTrue(any("x-set-response-status-code" in excerpt for excerpt in source.values()))

    def test_blank_requirement_only_runs_baseline(self):
        model = ScriptedModel()
        with patch("launchpad.workflow.replay.verify", side_effect=verification):
            result = self.flow(model, "").run(self.root / "graph.sqlite3", "job")
        self.assertTrue(result["passed"])
        self.assertEqual(model.calls, ["research", "deploy"])
        self.assertEqual(result["checks"], self.entry["checks"])

    def test_failed_extra_get_is_corrected_without_relaunch_or_replaying_post(self):
        model = ScriptedModel()
        with patch("launchpad.workflow.replay.verify", side_effect=verification) as verifier:
            result = self.flow(model).run(self.root / "graph.sqlite3", "job")
        self.assertTrue(result["passed"])
        self.assertEqual(result["checks"], self.entry["checks"] + [RIGHT])
        self.assertEqual([call.args[1] for call in verifier.call_args_list], [self.entry["checks"] + [WRONG], [RIGHT]])
        self.assertEqual(self.sandbox.starts, 1)
        self.assertEqual(model.calls, ["research", "deploy", "acceptance", "diagnosis", "repair"])
        self.assertEqual(result["check_repairs"], 1)
        self.assertNotIn("deploy_repairs", result)

    def test_repair_cannot_change_user_expected_status(self):
        model = unittest.mock.Mock()
        model.ask.return_value = {"checks": [{**RIGHT, "status": 200}]}
        with self.assertRaisesRegex(LaunchError, "不能放宽"):
            AcceptanceAgent(model).revise([WRONG], [0], {}, "Must be 418", {})

    def test_transient_model_error_retries_only_its_node(self):
        model = ScriptedModel([TransientModelError("Temporary model outage")])
        with patch("launchpad.workflow.replay.verify", side_effect=verification):
            result = self.flow(model, "").run(self.root / "graph.sqlite3", "job")
        self.assertTrue(result["passed"])
        self.assertEqual(model.calls, ["research", "deploy", "deploy"])

    def test_durable_resume_does_not_repeat_saved_research(self):
        database = self.root / "graph.sqlite3"
        first = ScriptedModel([LaunchError("Invalid provider configuration")])
        with self.assertRaisesRegex(LaunchError, "Invalid provider"):
            self.flow(first, "").run(database, "job")
        second = ScriptedModel()
        with patch("launchpad.workflow.replay.verify", side_effect=verification):
            result = self.flow(second, "").run(database, "job")
            self.assertTrue(result["passed"])
            self.assertEqual(self.flow(second, "").run(database, "job")["attempt"], 1)
        self.assertEqual(first.calls, ["research", "deploy"])
        self.assertEqual(second.calls, ["deploy"])

    def test_matching_read_only_baseline_proves_status_mismatch_without_model_rework(self):
        self.entry = catalog()["https://github.com/traefik/whoami"]
        expected = {"method": "GET", "path": "/health", "status": 503}
        model = Mock()
        model.ask.side_effect = [{"findings": []}, {"port": 80, "env": {}}, {"checks": [expected]}]
        with patch("launchpad.workflow.replay.verify", return_value=[{"passed": True, "status": 200},
                   {"passed": True, "status": 200}, {"passed": False, "status": 200}]):
            result = self.flow(model, "Read default /health without affecting its state; expect 503").run(self.root / "graph.sqlite3", "job")
        self.assertFalse(result["passed"])
        self.assertEqual(result["failure_code"], "diagnosis_unmet")
        self.assertEqual(result["checks"][-1], expected)
        self.assertEqual(model.ask.call_count, 3)
        self.assertEqual(self.sandbox.starts, 1)


if __name__ == "__main__":
    unittest.main()
