import hashlib
import io
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from launchpad import autonomous, browser_image, browser_runtime, demo_entry
from launchpad.agents import TransientModelError
from launchpad.demo_runtime import DemoRuntime, validate_recipe
from launchpad.public_preview import PublicRepository, entry_for
from launchpad.engine import Engine
from launchpad.replay import RuntimeFailure
from launchpad.spec import LaunchError
from launchpad.store import Store


class BrowserWorkflowTests(unittest.TestCase):
    def test_entry_is_invoked_by_worker_and_mandatory_in_evidence(self):
        goal = {"source": "tool.py", "kind": "png", "input": "<html></html>", "checks": [{"dimensions": [2, 3]}]}
        demo_entry.bind(goal, {}, {"tool.py": "from playwright import chromium\nif __name__ == '__main__': ..."})
        self.assertEqual(goal["capability"], "chromium")
        recipe = autonomous.recipe_or_condition({"runtime": "chromium", "entry_args": ["/input/sample.txt", "{output}"]}, goal)
        self.assertEqual(recipe["argv"], ["python", "/repo/tool.py", "/tmp/launchpad-input/input.html", "/tmp/result.png"])
        with self.assertRaises(LaunchError):
            autonomous.recipe_or_condition({"runtime": "chromium", "script": "echo tool.py"}, goal)
        row = {"output": "image", "dimensions": [2, 3]}
        self.assertFalse(autonomous.assertions(goal, [row]))
        self.assertTrue(autonomous.assertions(goal, [{**row, "invocation": {"entrypoint": "tool.py"}}]))
        with self.assertRaises(LaunchError):
            demo_entry.bind(goal, {"entrypoint": "../tool.py"}, {})

    def test_pinned_browser_packages_and_offline_probe(self):
        recipe = {"runtime": "chromium", "script": "true", "packages": ["playwright==1.62.0", "Pillow"]}
        self.assertEqual(validate_recipe(recipe)["packages"], ["Pillow"])
        with self.assertRaises(LaunchError):
            validate_recipe({**recipe, "packages": ["playwright==1.50.0"]})
        runtime = Mock()
        image = "sha256:" + "2" * 64
        runtime.docker.side_effect = [image, ""]
        runtime.sandbox.name = "launchpad-test"
        self.assertEqual(browser_runtime.prepare(runtime, []), image)
        probe = runtime.docker.call_args.args
        self.assertIn("--network=none", probe)
        self.assertIn(image, probe)
        self.assertIn(".screenshot()", probe[-1])

    def test_browser_image_fallback_rejects_corrupt_blob(self):
        with tempfile.TemporaryDirectory() as temp:
            digest = "sha256:" + hashlib.sha256(b"good").hexdigest()
            with patch("urllib.request.urlopen", return_value=io.BytesIO(b"fake")), self.assertRaises(LaunchError):
                browser_image.download_blob(Path(temp), {"digest": digest, "size": 4}, lambda: None)

    def test_optional_discovery_can_change_before_freeze(self):
        for requirement, expected in [("", "cli"), ("请导出 PNG", "png")]:
            with self.subTest(requirement=requirement), tempfile.TemporaryDirectory() as tmp:
                work = Path(tmp)
                (work / "source").mkdir()
                (work / "source/tool.py").write_text("from playwright import chromium\nif __name__ == '__main__': ...")
                runtime, model = Mock(), Mock()
                runtime.image.side_effect = RuntimeFailure("browser unavailable")
                png = {"title": "图", "source": "tool.py", "kind": "png", "input": "", "quote": "playwright",
                       "expect": "image", "checks": [{"dimensions": [2, 3]}]}
                cli = {**png, "kind": "cli", "checks": [{"contains": "done"}]}
                model.ask.side_effect = [{"goals": [png]}, {"goals": [cli]}]
                memory = {}
                with patch.object(autonomous, "run_goal", return_value={"status": "unsupported", "reason": "test"}):
                    autonomous.run(model, runtime, work, requirement, memory, Mock(), Mock())
                self.assertEqual(memory["demo_goals"][0]["kind"], expected)
                self.assertFalse(memory["capability_probe"]["chromium"]["available"])

    def test_model_timeout_auto_retries_then_pauses_without_user_input(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(tmp)
            job = store.create({"entry": entry_for({}, "https://github.com/example/demo"), "mode": "model",
                                "requirement": "", "ttl": 30})
            runtime, model = Mock(), Mock()
            model.name = "test"
            model.ask.side_effect = TransientModelError("timeout")
            def checkout(entry, worker, stop):
                (worker / "source").mkdir()
                (worker / "source/README.md").write_text("demo")
            with patch.object(PublicRepository, "pin", return_value={"commit": "a" * 40}), \
                    patch.object(Engine, "checkout", side_effect=checkout), \
                    patch("launchpad.demo_runtime.DemoRuntime", return_value=runtime), \
                    patch("launchpad.engine.Model", return_value=model):
                state = Engine(store).run(job)
            self.assertEqual(state["stage"], "paused", store.events(job)[-2:])
            self.assertEqual(state["checkpoint"]["missing"], [])
            retries = [e["detail"] for e in store.events(job) if e["stage"] == "retrying"]
            self.assertEqual([e["seconds"] for e in retries], [2, 4])

    def test_transient_wheel_download_retries_locally(self):
        with tempfile.TemporaryDirectory() as tmp:
            rt = DemoRuntime(Path(tmp)/"1234567890ab", lambda: None, {})
            rt.on_retry = Mock()
            rt.docker = Mock()
            with patch.object(rt, "dependency_bytes", side_effect=[0, 1024]), \
                    patch.object(rt, "_wheels", side_effect=[RuntimeFailure("docker exec exceeded 150s"), ["ready"]]):
                self.assertEqual(rt.wheels(["Pillow"]), ["ready"])
            rt.on_retry.assert_called_once()

    def test_cached_reader_measures_the_new_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            fixture = Path(tmp) / "input"
            fixture.mkdir()
            (fixture / "sample.txt").write_text("same frozen input")
            model, runtime = Mock(), Mock()
            old = {"script": "python /input/check.py", "packages": [], "observed": "old measurement"}
            runtime.execute.return_value = [{"output": "new measurement"}]
            result = autonomous.verify_image({}, {"png": "YWJj", "sha256": "new hash"}, model, runtime, fixture,
                                             lambda: None, old)
            self.assertEqual(result["observed"], "new measurement")
            self.assertEqual((Path(tmp) / "input-review/result.png").read_bytes(), b"abc")
            self.assertTrue(result["reused_reader"])
            runtime.execute.assert_called_once()
            model.ask.assert_not_called()
