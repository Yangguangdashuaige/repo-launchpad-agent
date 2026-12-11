import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from launchpad import autonomous
from launchpad.demo_phases import PhaseFailure, attempts_used
from launchpad.demo_runtime import DemoRuntime, validate_recipe
from launchpad.replay import RuntimeFailure
from launchpad.script_preflight import check_python
from launchpad.spec import Cancelled


class DemoPhaseTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.work = Path(folder.name) / "test-job"
        self.work.mkdir()
        self.runtime = Mock(ids={}, revision="current")
        self.model = Mock()
        self.history = []
        self.goal = {"kind": "cli", "checks": [{"equals": "good"}]}
        self.recipe = {"runtime": "python", "script": "python main.py"}

    def run_goal(self, checkpoint=None):
        return autonomous.run_goal(self.goal, self.work, self.work, self.model, self.runtime,
                                   {"documents": {}}, self.history, lambda: None, lambda: None, checkpoint)

    def test_literal_python_blocks_are_compiled_without_execution(self):
        check_python("cat <<'DATA'\npython - <<'PY'\nif bad,\nPY\nDATA\n"
                     "python3 - <<-\"PY\"\n\traise Exception('must not run')\n\tPY\n")
        check_python("python - <<PY\n${generated}\nPY\n")
        with self.assertRaises(SyntaxError) as error:
            check_python("true\npython3 -I - <<'PY'\nif broken,\nPY\n")
        self.assertEqual(error.exception.lineno, 3)

    def test_download_error_identifies_packages_and_cancellation_propagates(self):
        rt = DemoRuntime(self.work, lambda: None, {})
        with patch.object(rt, "_wheels", side_effect=RuntimeFailure("docker exec exceeded 150s")):
            with self.assertRaises(PhaseFailure) as error:
                rt.wheels(["pillow", "svglib"])
        self.assertEqual(error.exception.phase, "dependency_download")
        self.assertIn("pillow, svglib", str(error.exception))
        with patch.object(rt, "_wheels", side_effect=Cancelled("stop")), self.assertRaises(Cancelled):
            rt.wheels(["pillow"])

    def test_empty_stdout_with_a_result_file_gives_actionable_capture_feedback(self):
        rt = DemoRuntime(self.work, lambda: None, {})
        with patch.object(rt, "docker", side_effect=["", "", "present\n"]), self.assertRaises(PhaseFailure) as error:
            rt.run_and_capture("demo", self.goal)
        self.assertEqual(error.exception.phase, "capture")
        self.assertIn("CLI 标准输出为空。检测到非空 /tmp/result.txt", str(error.exception))

    def test_staged_recipe_roundtrips_and_failure_keeps_exit_status(self):
        recipe = validate_recipe({"runtime": "python", "build_script": "prepare", "script": "launch"})
        self.assertEqual(validate_recipe(recipe), recipe)
        self.assertLess(recipe["script"].index("prepare"), recipe["script"].index("echo run"))
        rt = DemoRuntime(self.work, lambda: None, {})
        for detail in ("stage=build\ncompiler error", RuntimeFailure("container gone")):
            with patch.object(rt, "docker", side_effect=[RuntimeFailure("exited 7"), detail]), self.assertRaises(PhaseFailure) as error:
                rt.run_and_capture("demo", self.goal)
            self.assertIn("exited 7", str(error.exception))
            if isinstance(detail, str):
                self.assertIn(detail, str(error.exception))

    def test_preparation_repairs_leave_functional_budget_available(self):
        recipes = [{**self.recipe, "script": f"python main.py {i}"} for i in range(6)]
        self.model.ask.side_effect = recipes + [{"passed": True, "reason": "实际输出一致"}]
        self.runtime.execute.side_effect = [
            PhaseFailure("preflight", "line 48"), PhaseFailure("dependency_download", "pillow"),
            PhaseFailure("dependency_install", "pillow"), [{"output": "bad"}], [{"output": "bad"}], [{"output": "good"}],
        ]
        self.assertEqual(self.run_goal()["status"], "passed")
        self.assertEqual([attempts_used(self.history, group) for group in ("preflight", "environment", "execution")],
                         [1, 2, 3])
        feedback = self.model.ask.call_args_list[2].args[2]["previous_attempts"][-1]
        self.assertEqual(feedback["phase"], "dependency_download")
        self.assertIn("pillow", feedback["reason"])

    def test_same_environment_retry_is_bounded(self):
        self.model.ask.return_value = self.recipe
        self.runtime.execute.side_effect = PhaseFailure("dependency_download", "pillow")
        self.assertEqual(self.run_goal()["status"], "exhausted")
        self.assertEqual(self.runtime.execute.call_count, 3)
        self.assertEqual(attempts_used(self.history, "execution"), 0)

    def test_verifier_failure_resumes_with_the_original_png(self):
        self.goal = {"kind": "png", "checks": [{"dimensions": [1, 1]}]}
        captured = {"unreviewed": {"recipe": self.recipe, "rows": [{"dimensions": [1, 1], "output": "image",
                                                                     "png": "cG5n"}], "images": {}}}
        with patch.object(autonomous, "verify_image", side_effect=autonomous.VerifierUnavailable("校验器异常")):
            self.assertEqual(self.run_goal(captured)["status"], "exhausted")
        self.assertIn("unreviewed", captured)
        self.model.ask.return_value = {"passed": True, "reason": "独立读取成功"}
        with patch.object(autonomous, "verify_image", return_value={"observed": "measured"}):
            self.assertEqual(self.run_goal(captured)["status"], "passed")
        self.runtime.execute.assert_not_called()
        self.assertNotIn("unreviewed", captured)

    def test_measured_mismatch_is_distinct_from_checker_crash(self):
        fixture = self.work / "input"
        fixture.mkdir()
        (fixture / "sample.txt").write_text("original sample")
        self.model.ask.return_value = {"script": "python verify.py"}
        self.runtime.execute.return_value = [{"output": "MISMATCH: decoded different text"}]
        with self.assertRaisesRegex(autonomous.MeasurementMismatch, "decoded different text"):
            autonomous.verify_image(self.goal, {"png": "cG5n"}, self.model, self.runtime, fixture, lambda: None)
        self.runtime.execute.side_effect = RuntimeFailure("reader failed")
        with self.assertRaisesRegex(autonomous.VerifierUnavailable, "reader failed"):
            autonomous.verify_image(self.goal, {"png": "cG5n"}, self.model, self.runtime, fixture, lambda: None)
