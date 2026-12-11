import io
import hashlib
import json
import struct
import tempfile
import unittest
import zipfile
import zlib
from pathlib import Path
from unittest.mock import Mock, patch

from launchpad import autonomous, showcase
from launchpad.demo_runtime import DemoRuntime, png_observation, validate_recipe
from launchpad.replay import RuntimeFailure
from launchpad.engine import Engine
from launchpad.public_preview import PublicRepository, entry_for
from launchpad.spec import LaunchError
from launchpad.store import Store
from launchpad import go_modules, wheel_cache


def goal(title="转换文本"):
    return {"title": title, "source": "README.md", "quote": "Convert a sample.", "kind": "file",
            "input": "abc", "expect": "将样例转为大写", "checks": [{"equals": "ABC"}]}


def png():
    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 0, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(b"\0\xff")) + chunk(b"IEND", b""))


class AutonomousTests(unittest.TestCase):
    def test_frozen_goal_and_independent_assertions(self):
        evidence = {"documents": {"README.md": "Convert a sample."}}
        g = autonomous.validate_goals({"goals": [goal()]}, evidence)[0]
        self.assertTrue(autonomous.assertions(g, [{"output": "ABC"}]))
        self.assertFalse(autonomous.assertions(g, [{"output": "ABC", "excerpt": True}]))
        with self.assertRaises(LaunchError):
            autonomous.validate_goals({"goals": [{**g, "quote": "made up"}]}, evidence)
        g = {**g, "kind": "http", "checks": [{"json_equals": True}], "requests": [{"status": 200}]}
        self.assertFalse(autonomous.assertions(g, [{"output": "1", "status": 200}]))
        self.assertFalse(autonomous.assertions(g, [{"output": "true", "status": 401}]))

    def test_source_inspection_can_expand_a_monorepo(self):
        with tempfile.TemporaryDirectory() as scratch:
            root = Path(scratch)
            package = root / "packages" / "server"
            package.mkdir(parents=True)
            (package / "README.md").write_text("Convert a sample.")
            evidence = {"documents": {}, "paths": [], "listings": {}}
            model = Mock()
            model.ask.side_effect = [{"list": "packages/server"}, {"read": ["packages/server/README.md"]},
                                     {"goals": [{**goal(), "source": "packages/server/README.md"}]}]
            goals = autonomous.consult(model, "research", "", {}, root, evidence,
                                       lambda v: autonomous.validate_goals(v, evidence))
            self.assertEqual(goals[0]["quote"], "Convert a sample.")

    def test_restored_output_runs_only_the_review(self):
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder)
            model, runtime = Mock(), Mock()
            model.ask.return_value = {"passed": True, "reason": "实测一致。"}
            runtime.ids = {}
            captured = {"unreviewed": {"recipe": {"runtime": "python", "script": "python main.py"},
                                       "rows": [{"output": "ABC"}], "images": {"python": "original-image"}}}
            history = []
            status = autonomous.run_goal(goal(), source, source, model, runtime, {"documents": {}}, history,
                                         lambda: None, lambda: None, captured)
            runtime.execute.assert_not_called()
            self.assertEqual(status["status"], "passed")
            self.assertEqual(history[0]["images"]["python"], "original-image")
            self.assertNotIn("unreviewed", captured)

    def test_research_can_read_pinned_files_beyond_displayed_inventory(self):
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder)
            (source / "tool.py").write_text("example")
            model = Mock()
            model.ask.side_effect = [{"read": ["../elsewhere.py"]}, {"read": ["./tool.py"]}, {"done": True}]
            evidence = {"paths": [], "documents": {}, "listings": {}}
            result = autonomous.consult(model, "research", "", {}, source, evidence, lambda v: v)
            self.assertEqual(result, {"done": True})
            self.assertEqual(evidence["documents"], {"tool.py": "example"})

    def test_failure_releases_partially_started_environment(self):
        with tempfile.TemporaryDirectory() as folder:
            rt = DemoRuntime(Path(folder) / "1234567890ab", lambda: None, {})
            with patch.object(rt, "cleanup") as cleanup, patch.object(rt, "_execute", side_effect=RuntimeFailure("failed")):
                with self.assertRaises(RuntimeFailure):
                    rt.execute({}, {}, Path(folder), Path(folder))
            self.assertEqual(cleanup.call_count, 2)

    def test_generated_recipe_is_confined_to_the_runtime_contract(self):
        recipe = {"runtime": "python", "script": "python main.py", "packages": ["flask==3.1.3"],
                  "services": [{"image": "postgres:16", "alias": "db", "env": {"POSTGRES_DB": "demo"}}]}
        self.assertEqual(validate_recipe(recipe)["services"][0]["alias"], "db")
        for extra in ({"packages": ["-r /repo/requirements.txt"]}, {"runtime": "../images"},
                      {"services": [{"image": "localhost/service:test", "alias": "db"}]},
                      {"runtime": "node", "npm_dir": "../elsewhere", "packages": []}):
            with self.subTest(extra=extra), self.assertRaises(LaunchError):
                validate_recipe({**recipe, **extra})

    def test_prepared_module_cache_contains_only_pinned_paths(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "go.sum").write_text("example.org/Project v1.0.0 h1:demo\n")
            opener = Mock()
            opener.open.side_effect = lambda *a, **kw: io.BytesIO(b"public bytes")
            with patch("urllib.request.build_opener", return_value=opener):
                cache = go_modules.prepare(root, root, lambda: None)
                self.assertEqual((cache / "example.org/!project/@v/v1.0.0.zip").read_bytes(), b"public bytes")
                self.assertEqual(opener.open.call_count, 3)
                go_modules.prepare(root, root, lambda: None)
                self.assertEqual(opener.open.call_count, 3)
                (root / "go.sum").write_text("../sample v1.0.0 h1:demo\n")
                with self.assertRaises(LaunchError):
                    go_modules.prepare(root, root, lambda: None)

    def test_wheel_prefetch_requires_registry_hash(self):
        with tempfile.TemporaryDirectory() as folder:
            name = "example-1.0-py3-none-any.whl"
            wheel = b"sample"
            info = {"filename": name, "size": len(wheel), "url": "https://files.pythonhosted.org/p/" + name,
                    "digests": {"sha256": hashlib.sha256(wheel).hexdigest()}}
            package = {"info": {"version": "1.0"}, "urls": [info]}
            opener = Mock()
            with patch("urllib.request.build_opener", return_value=opener):
                opener.open.side_effect = [io.BytesIO(json.dumps(package).encode()), io.BytesIO(b"wrong!")]
                self.assertEqual(wheel_cache.seed(Path(folder), ["example"], "amd64", lambda: None), {})
                self.assertFalse((Path(folder) / name).exists())
                opener.open.side_effect = [io.BytesIO(json.dumps(package).encode()), io.BytesIO(wheel)]
                self.assertEqual(wheel_cache.seed(Path(folder), ["example"], "amd64", lambda: None), {"example": name})
                requests = opener.open.call_count
                self.assertEqual(wheel_cache.seed(Path(folder), ["example"], "amd64", lambda: None), {"example": name})
                self.assertEqual(opener.open.call_count, requests)
                (Path(folder) / name).write_bytes(b"corrupt")
                opener.open.side_effect = [io.BytesIO(json.dumps(package).encode()), io.BytesIO(wheel)]
                self.assertEqual(wheel_cache.seed(Path(folder), ["example"], "amd64", lambda: None), {"example": name})
                self.assertEqual((Path(folder) / name).read_bytes(), wheel)

    def test_fix_failed_attempt_then_retry_with_identical_goal(self):
        model, runtime = Mock(), Mock()
        model.ask.side_effect = [{"runtime": "python", "script": "python main.py"},
                                 {"runtime": "python", "script": "python main.py --uppercase"},
                                 {"passed": True, "reason": "结果与预期相同。"}]
        runtime.ids = {}
        runtime.execute.side_effect = [[{"output": "abc"}], [{"output": "ABC"}]]
        with tempfile.TemporaryDirectory() as folder:
            work = Path(folder)
            history = []
            r = autonomous.run_goal(goal(), work, work, model, runtime, {"documents": {}}, history,
                                    lambda: None, lambda: None)
            self.assertEqual(r["status"], "passed")
            self.assertEqual([a["passed"] for a in history], [False, True])
            for call in runtime.execute.call_args_list:
                self.assertEqual(call.args[1]["checks"], [{"equals": "ABC"}])

    def test_wait_keeps_other_proof_and_resumes_without_rerunning_it(self):
        with tempfile.TemporaryDirectory() as folder:
            store = Store(folder)
            ident = store.create({"entry": entry_for({}, "https://github.com/example/demo"),
                                  "mode": "model", "requirement": "", "ttl": 30})
            def checkout(entry, directory, stop):
                (directory / "source").mkdir()
                (directory / "source/README.md").write_text("Convert a sample.", encoding="utf-8")
            runtime, model = Mock(), Mock()
            runtime.ids, model.name = {}, "test"
            runtime.revision = "test-revision"
            runtime.inventory.return_value = []
            runtime.execute.return_value = [{"output": "ABC"}]
            recipe = {"runtime": "python", "script": "python main.py"}
            model.ask.side_effect = [{"goals": [goal("用户样本"), goal()]},
                                     {"blocked": "sample", "reason": "需要用户选取的文本。"},
                                     {"passed": True, "reason": "此场景要求用户指定文件。"}, recipe,
                                     {"passed": True, "reason": "已获取输出。"}, recipe,
                                     {"passed": True, "reason": "已执行另一场景。"}]
            with patch.object(PublicRepository, "pin", return_value={"commit": "a" * 40}), \
                    patch.object(Engine, "checkout", side_effect=checkout), \
                    patch("launchpad.demo_runtime.DemoRuntime", return_value=runtime), \
                    patch("launchpad.engine.Model", return_value=model):
                waiting = Engine(store).run(ident)
                self.assertEqual(waiting["stage"], "waiting_input")
                self.assertEqual(waiting["checkpoint"]["demo_results"]["2"]["status"], "passed")
                (store.work(ident) / "demo-input-1/user.txt").write_text("abc")
                final = Engine(store).run(ident, resume=True)
                self.assertEqual(final["stage"], "demo_ready")
                self.assertEqual(runtime.execute.call_count, 2)
                with zipfile.ZipFile(final["checkpoint"]["bundle"]) as archive:
                    self.assertEqual(archive.read("results/2-1.txt"), b"ABC")
                    self.assertNotIn("127.0.0.1", archive.read("preview.html").decode())

    def test_png_archive_and_stale_live_links(self):
        observation = png_observation(png())
        self.assertEqual(observation["dimensions"], [1, 1])
        with self.assertRaises(LaunchError):
            png_observation(png()[:-1] + b"X")
        entry = {"name": "Sample", "url": "https://github.com/example/sample", "commit": "a"*40}
        memory = {"core_status": "passed", "public_pin": {}, "demo_goals": [{**goal(), "kind": "png"}],
                  "demo_results": {"1": {"status": "passed", "attempts": [{"observed": [observation]}]}}}
        data = showcase.from_demo(entry, memory)
        with zipfile.ZipFile(io.BytesIO(), "w") as archive:
            showcase.archive_showcase(archive, data)
            self.assertEqual(archive.read("results/1-1.png"), png())
        self.assertIn("data:image/png;base64,", showcase.render(data))
        card = data["demos"][0]
        card.update(kind="http", requests=[{"method": "GET", "path": "/demo"}],
                    observed=[{"output": "<example>", "status": 200}])
        self.assertIn("http://127.0.0.1:12345/demo", showcase.render(data, "http://127.0.0.1:12345/"))
        offline = showcase.render(data)
        self.assertIn("&lt;example&gt;", offline)
        self.assertNotIn("127.0.0.1", offline)
