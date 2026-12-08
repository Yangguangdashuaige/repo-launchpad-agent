"""Deterministic tests for immutable plans, agent validation and durable human input."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from launchpad import core_acceptance as core
from launchpad import replay
from launchpad.engine import Engine
from launchpad.spec import catalog
from launchpad.store import Store


def plan_fixture():
    return {"schema": 1, "digest": "kept", "scenarios": [
        {"id": "C1", "title": "Read a service result", "goal": "Check an actual result",
         "source": "README.md:1-2", "quote": "Return a sample response.",
         "steps": [
             {"id": "C1.1", "operation": "http", "expect": "The sample response is OK",
              "check": {"method": "GET", "path": "/status", "status": 200, "contains": "OK"}},
             {"id": "C1.2", "operation": "git_worktree", "expect": "A real workspace exists"},
         ]}]}


class TestCoreAcceptance(unittest.TestCase):
    def test_discovery_requires_real_quotes_and_planner_cannot_drop_capabilities(self):
        evidence = {"README.md:1-2": "Return a sample response."}
        reply = {"capabilities": [{"title": "Read service result", "goal": "Respond", "source": "README.md:1-2",
                                   "quote": "not in source"}]}
        with self.assertRaises(core.PlanError):
            core.validate_discovery(reply, evidence)
        reply["capabilities"][0]["quote"] = evidence["README.md:1-2"]
        candidates = core.validate_discovery(reply, evidence)
        for draft in ({"scenarios": []}, {"scenarios": [{"id": "C1", "steps": [
            {"operation": "http", "expect": "HTTP works", "check": {"method": "POST", "path": "/", "status": 200}},
        ]}]}, {"scenarios": [{"id": "C1", "steps": [{"operation": "pair_client", "expect": "ok", "command": "pwd"}]}]}):
            with self.assertRaises(core.PlanError):
                core.validate_plan(draft, candidates)

    def test_blocked_step_resumes_without_running_the_passed_http_again(self):
        plan = plan_fixture()
        with patch.object(replay, "request", return_value={"passed": True, "method": "GET", "path": "/status",
                                                          "expected_status": 200, "status": 200}) as http, \
             patch("launchpad.orca_acceptance.execute", side_effect=[
                 {"status": "blocked", "condition": "orca_git", "detail": "Git missing"},
                 {"status": "passed", "detail": "Checked a real worktree"},
             ]) as execute:
            args = (55555, Mock(), "image", {"runtime_profile": "orca_web"}, {}, lambda: None, lambda _rows: None)
            first = core.evaluate(plan, [], *args)
            self.assertEqual(core.verdict(plan, first), "blocked")
            second = core.evaluate(plan, first, *args)
            self.assertEqual(core.verdict(plan, second), "passed")
            http.assert_called_once()
            self.assertEqual(execute.call_count, 2)
            self.assertEqual(plan["digest"], "kept")

    def test_missing_model_writes_a_restartable_task_and_does_not_build(self):
        with tempfile.TemporaryDirectory() as folder:
            store = Store(folder)
            entry = catalog()["https://github.com/traefik/whoami"]
            identity = store.create({"entry": entry, "core_acceptance": True, "mode": "model", "requirement": "", "ttl": 30})
            def checkout(_entry, worker, _stop):
                source = worker / "source"
                source.mkdir()
                (source / "README.md").write_text("Actual repo evidence", encoding="utf-8")

            with patch.object(Engine, "checkout", side_effect=checkout) as source, \
                 patch.object(replay.Sandbox, "docker", return_value="version") as docker:
                job = Engine(store, settings={}).run(identity)
                self.assertEqual(job["stage"], "waiting_input")
                self.assertEqual(job["checkpoint"]["missing"][0]["code"], "model_configuration")
                self.assertTrue(Path(job["checkpoint"]["bundle"]).is_file())
                job = Engine(Store(folder), settings={}).run(identity, resume=True)
                self.assertEqual(job["stage"], "waiting_input")
                self.assertNotIn("image_id", job["checkpoint"])
                source.assert_called_once()
                self.assertEqual([c.args[0] for c in docker.call_args_list], ["version", "version"])

    def test_non_http_unknown_browser_action_does_not_count_as_a_pass(self):
        plan = plan_fixture()
        plan["scenarios"][0]["steps"] = [{"id": "C1.1", "operation": "browser_interaction", "expect": "See auth page"}]
        rows = core.evaluate(plan, [], None, Mock(), "image", {}, {}, lambda: None, lambda _: None)
        self.assertEqual(rows[0]["status"], "unsupported")
        self.assertEqual(core.verdict(plan, rows), "incomplete")

    def test_mutating_plan_requires_allowlist_and_restores_original_state(self):
        plan = plan_fixture()
        item = plan["scenarios"][0]
        draft = {"scenarios": [{"id": "C1", "steps": [
            {"operation": "http_transition", "expect": "Switch to 503 and restore",
             "check": {"path": "/health", "status": 503}}
        ]}]}
        with self.assertRaises(core.PlanError):
            core.validate_plan(draft, [item])
        core.validate_plan(draft, [item], ("/health",))
        observations = [{"passed": True, "status": code} for code in (200, 200, 503, 200, 200)]
        with patch.object(replay, "request", side_effect=observations) as http:
            actual = core.health_transition(54000, {"path": "/health", "status": 503}, lambda: None)
        self.assertEqual(actual["status"], "passed")
        self.assertEqual((actual["actual"]["initial"], actual["actual"]["changed"], actual["actual"]["restored"]), (200, 503, 200))
        self.assertEqual([k.args[1]["body"] for k in http.call_args_list if "body" in k.args[1]], [503, 200])

    def test_missing_manual_step_does_not_turn_followup_into_failure(self):
        plan = plan_fixture()
        rows = plan["scenarios"][0]["steps"]
        rows.insert(0, {"id": "C1.0", "operation": "manual", "expect": "Change temporary state"})
        with patch.object(replay, "request") as http:
            results = core.evaluate(plan, [], 4444, None, None, {}, {}, lambda: None, lambda _: None)
        http.assert_not_called()
        self.assertEqual([r["status"] for r in results], ["unsupported", "not_run", "not_run"])
        self.assertEqual(core.verdict(plan, results), "incomplete")


if __name__ == "__main__":
    unittest.main()
