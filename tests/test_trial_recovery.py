import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
import zipfile
from pathlib import Path
from unittest.mock import Mock, patch

from launchpad import autonomous, demo_entry, demo_tools, replay, showcase, snapshots
from launchpad.demo_phases import PhaseFailure
from launchpad.spec import LaunchError


class TrialRecoveryTests(unittest.TestCase):
    def test_planning_options_only_bind_existing_sources_and_keep_compose_context(self):
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder)
            files = {"package.json": json.dumps({"bin": {"demo": "bin/run.js", "missing": "other.js"},
                     "exports": {".": {"import": "./lib.mjs", "types": "./other.d.ts"}}}),
                     "bin/run.js": "console.log('demo')", "lib.mjs": "export default 42",
                     "pyproject.toml": '[project.scripts]\ntool = "widget.command:execute"',
                     "src/widget/command.py": "def execute(): pass", "compose.yml": "services: {}",
                     "examples/wrap.rs": "fn main() {}", "bad/package.json": "broken json"}
            for name, body in files.items():
                path = source / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(body, encoding="utf-8")
            options = autonomous.inspect_source(source)["entry_options"]
            actual = {(row["kind"], row["path"]) for row in options.values()}
            self.assertEqual(actual, {("cli","bin/run.js"), ("library","lib.mjs"), ("library","src/widget/command.py"),
                                      ("compose","compose.yml"), ("compiled","examples/wrap.rs")})

    def test_entry_reference_keeps_the_model_selected_goal_and_repairs_conflicts(self):
        with tempfile.TemporaryDirectory() as tmp:
            worker = Path(tmp)
            source = worker / "source"
            source.mkdir()
            (source / "package.json").write_text('{"main":"library.mjs"}')
            (source / "library.mjs").write_text("export const twice = x => x * 2")
            raw = {"entry_ref": "E1", "kind": "cli", "title": "翻倍", "expect": "输出 16", "quote": "x * 2",
                   "input": "8", "checks": [{"equals": "16"}]}
            model = Mock()
            model.ask.side_effect = [{"goals": [{**raw, "module_path":"other.js"}]}, {"goals": [raw.copy()]}]
            memory = {}
            with patch.object(autonomous, "run_goal", return_value={"status":"passed","reason":"16"}):
                autonomous.run(model, Mock(), worker, "翻倍", memory, Mock(), Mock())
            self.assertIn("library.mjs", model.ask.call_args.args[-1]["correction"])
            goal = memory["demo_goals"][0]
            self.assertEqual((goal["module_path"], goal["input"], goal["checks"]),
                             ("library.mjs", "8", [{"equals":"16"}]))

    def test_planner_can_bind_a_real_file_beyond_the_initial_directory_sample(self):
        with tempfile.TemporaryDirectory() as tmp:
            worker = Path(tmp)
            source = worker / "source"
            (source / "examples").mkdir(parents=True)
            (source / "README.md").write_text("Sort sample rows.")
            (source / "examples/sort_rows.py").write_text("def sort_rows(rows): return sorted(rows)")
            for i in range(405):
                (source / f"note{i}.txt").touch()
            self.assertNotIn("examples/sort_rows.py", autonomous.inspect_source(source)["paths"])
            goal = {"kind": "cli", "title": "排序", "source": "./README.md", "quote": "Sort sample rows.",
                    "expect": "排序后的数字", "entry_kind": "library", "module_path": "/repo/examples/sort_rows.py",
                    "checks": [{"equals": "1,2"}], "input": "2,1"}
            model = Mock()
            model.ask.return_value = {"goals": [goal]}
            memory = {}
            with patch.object(autonomous, "run_goal", return_value={"status": "passed", "reason": "sorted"}):
                autonomous.run(model, Mock(), worker, "", memory, Mock(), Mock())
            self.assertEqual(memory["demo_goals"][0]["module_path"], "examples/sort_rows.py")
            model.ask.assert_called_once()
            for invalid in ("/repo/../secret", "C:\\private.txt", "/outside", ".git/config"):
                with self.subTest(invalid=invalid), self.assertRaises(LaunchError):
                    autonomous.repository_path(invalid)

    def test_machine_response_keeps_complete_json_and_separates_warnings(self):
        child = [sys.executable, "-c", "import json,sys;print('tool warning',file=sys.stderr);print(json.dumps(['x'*16000]))"]
        self.assertEqual(json.loads(replay.command(child, complete_stdout=True)), ["x" * 16000])
        self.assertLessEqual(len(replay.command(child)), 12000)
        with patch.object(replay, "MAX_RESPONSE_BYTES", 100), self.assertRaisesRegex(replay.RuntimeFailure, "上限 100"):
            replay.command(child, complete_stdout=True)

    def test_alternative_after_exhaustion_requires_a_distinct_route_and_keeps_evidence(self):
        with tempfile.TemporaryDirectory() as tmp:
            worker = Path(tmp)
            source = worker / "source"
            source.mkdir()
            for name in ("primary.py", "example.py"):
                (source / name).write_text("# doubles a number")
            goal = {"kind": "cli", "source": "primary.py", "quote": "doubles a number", "entrypoint": "primary.py",
                    "title": "主入口", "expect": "输入数字后翻倍", "input": "21", "checks": [{"equals": "42"}]}
            other = {**goal, "source": "example.py", "entrypoint": "example.py", "title": "独立示例"}
            model, runtime = Mock(), Mock()
            model.ask.side_effect = [{"goals": [goal]}, {"goals": [{**goal, "title": "新名字"}]}, {"goals": [other]}]
            memory = {}
            with patch.object(autonomous, "run_goal", side_effect=[{"status": "exhausted", "reason": "执行失败"},
                                                                  {"status": "passed", "reason": "观测到 42"}]):
                rows = autonomous.run(model, runtime, worker, "", memory, Mock(), Mock())
            self.assertEqual(rows["1"]["status"], "passed")
            self.assertIn("该入口", model.ask.call_args.args[-1]["correction"])
            memory.update(core_status="passed", public_pin={})
            data = showcase.from_demo({"url": "repo", "commit": "abc", "name": "example"}, memory)
            self.assertEqual(data["demos"][0]["source"], "example.py")
            self.assertIn("主入口", data["limits"][0])
            self.assertIn("执行失败", data["limits"][0])

    def test_alternative_preserves_requirements_pending_review_and_saved_plan(self):
        for requirement, row, prior in [
                ("必须编译应用", {"status": "exhausted"}, {}), ("", {"status": "blocked"}, {}),
                ("", {"status": "exhausted", "unreviewed": {"rows": ["actual"]}}, {}),
                ("", {"status": "unsupported"}, {"goals": ["previous"]})]:
            with self.subTest(requirement=requirement, row=row, prior=prior):
                memory = {"demo_goals": [{"title": "original"}], "demo_results": {"1": row}, "prior_demo_plan": prior}
                with patch.object(autonomous, "_run_scenarios", return_value=memory["demo_results"]) as attempt:
                    autonomous.run(Mock(), Mock(), Path("."), requirement, memory, Mock(), Mock())
                attempt.assert_called_once()
                self.assertEqual(memory["demo_goals"][0]["title"], "original")

    def test_browser_repairs_one_field_and_preserves_assertion(self):
        with tempfile.TemporaryDirectory() as tmp:
            worker = Path(tmp)
            (worker/"source").mkdir()
            (worker/"source/app.html").write_text("<title>Editor</title>", encoding="utf-8")
            model, runtime = Mock(), Mock(revision="v11")
            goal = {"kind":"http","page":"app.html","title":"编辑","expect":"Editing",
                    "source":"app.html","quote":"Editor","checks":[{"contains":"Editing"}],
                    "browser":{"steps":[{"action":"click","selector":"#edit"}],"selector":"#output"}}
            model.ask.side_effect = [{"goals":[goal]},{"browser_patch":{"goal":0,"browser":{"read":"text"}}}]
            runtime.inspect_page.side_effect = [{"controls":[{"id":"edit"}],"body":"Editor"},{"output":"Editing"}]
            memory = {}
            with patch.object(autonomous,"run_goal",return_value={"status":"passed","reason":"tested"}):
                autonomous.run(model,runtime,worker,"编辑",memory,Mock(),Mock())
            self.assertEqual(memory["demo_goals"][0]["browser"]["expected"], "Editing")
            self.assertIn("app.html", model.ask.call_args.args[-1]["inspected_pages"])
            self.assertEqual(runtime.inspect_page.call_count,2)

    def test_secondary_browser_goal_keeps_failed_primary(self):
        with tempfile.TemporaryDirectory() as tmp:
            worker = Path(tmp)
            (worker/"source").mkdir()
            (worker/"source/app.html").write_text("<title>Timer</title>",encoding="utf-8")
            model,runtime = Mock(),Mock(revision="v11")
            goal = {"kind":"http","page":"app.html","source":"app.html","quote":"Timer","title":"计算",
                    "expect":"5","checks":[{"contains":"5"}],"browser":{"read":"text","selector":"#out",
                    "steps":[{"action":"click","selector":"#calculate"}]}}
            alternative = {"page":"app.html","title":"秒表","steps":[{"action":"click","selector":"#start"}],
                           "selector":"#start","read":"text","expected":"Stop"}
            model.ask.side_effect = [{"goals":[goal]}]*3 + [alternative]
            runtime.inspect_page.side_effect = [{"controls":[{"id":"start"}],"body":"Timer"}]+[
                replay.RuntimeFailure("observed Error")]*3+[{"output":"Stop"}]
            memory = {}
            with patch.object(autonomous,"run_goal",return_value={"status":"passed","reason":"tested"}):
                autonomous.run(model,runtime,worker,"",memory,Mock(),Mock())
            self.assertEqual(memory["demo_goals"][0]["title"],"秒表")
            self.assertEqual(memory["browser_trial_failures"][0]["title"],"计算")
            self.assertIn("observed Error",memory["browser_trial_failures"][0]["reason"])
            model.ask.side_effect = [{"goals":[goal]}]*3
            runtime.inspect_page.side_effect = [{"controls":[{"id":"start"}],"body":"Timer"}]+[
                replay.RuntimeFailure("observed Error")]*3
            explicit = {}
            with self.assertRaises(LaunchError):
                autonomous.run(model,runtime,worker,"验证算术",explicit,Mock(),Mock())
            self.assertNotIn("demo_goals",explicit)
            self.assertEqual(explicit["browser_trial_failures"][0]["title"],"计算")
    @unittest.skipUnless(os.name == "nt", "Windows file sharing semantics")
    def test_timed_out_worker_releases_descendant_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            child = "import time; f=open('locked','wb'); f.write(b'ok'); f.flush(); time.sleep(15)"
            parent = "import subprocess,sys,time; subprocess.Popen([sys.executable,'-c',sys.argv[1]]); time.sleep(15)"
            with self.assertRaisesRegex(replay.RuntimeFailure, "exceeded"):
                replay.command([sys.executable, "-c", parent, child], cwd=root, timeout=1.5)
            self.assertEqual((root/"locked").read_bytes(), b"ok")
            (root/"locked").unlink()

    @unittest.skipUnless(os.name == "nt", "Windows Job Object lifetime")
    def test_crashed_worker_closes_job_and_releases_handle(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            worker = """import os, sys, tempfile, time
from pathlib import Path
from launchpad.replay import managed_process
folder = Path(sys.argv[1])
child = "import time;f=open('locked','wb');f.write(b'ok');f.flush();time.sleep(15)"
with tempfile.TemporaryFile() as output, managed_process([sys.executable,'-c',child],output,folder):
    while not (folder/'locked').is_file():
        time.sleep(.01)
    os._exit(0)
"""
            subprocess.run([sys.executable,"-c",worker,str(root)],check=True,timeout=10)
            deadline = time.monotonic()+2
            while True:
                try:
                    (root/"locked").unlink()
                    break
                except PermissionError:
                    if time.monotonic() >= deadline:
                        raise
                    time.sleep(.02)

    @unittest.skipUnless(shutil.which("git"), "requires git")
    def test_pinned_fetch_head_can_be_archived_without_remote(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root/"repo"
            subprocess.run(["git","init","-q",str(repo)], check=True)
            (repo/"demo.txt").write_text("actual contents")
            git = ["git","-C",str(repo)]
            subprocess.run([*git,"add","demo.txt"], check=True)
            subprocess.run([*git,"-c","user.name=Test","-c","user.email=test@example.org","commit","-qm","demo"], check=True)
            commit = subprocess.check_output([*git,"rev-parse","HEAD"], text=True).strip()
            bare = root/"fetch.git"
            subprocess.run(["git","clone","--bare","--quiet",str(repo),str(bare)], check=True)
            (bare/"FETCH_HEAD").write_text(commit+"\n", encoding="ascii")
            archive = root/"source.zip"
            snapshots.git_archive({"url":"invalid://remote","commit":commit,"intake":"public"},bare,archive,lambda:None)
            with zipfile.ZipFile(archive) as z:
                self.assertEqual(z.comment.decode(),commit)
                self.assertEqual(z.read("demo.txt"),b"actual contents")

    def test_stalled_install_pauses_and_resume_executes_again(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp)
            model, runtime = Mock(), Mock(ids={},revision="v11")
            recipe = {"runtime":"node","npm_dir":".","script":"node demo.js"}
            model.ask.side_effect = [recipe, {**recipe,"script":"node ./demo.js"}, recipe, {"passed":True,"reason":"actual output"}]
            runtime.dependency_bytes.return_value = 0
            runtime.execute.side_effect = [PhaseFailure("dependency_install","npm timed out"), [{"output":"4"}]]
            history, checkpoint = [], {}
            args = ({"kind":"cli","checks":[{"equals":"4"}]},p,p,model,runtime,{"documents":{}},history,lambda:None,lambda:None,checkpoint)
            with self.assertRaises(autonomous.TransientUnavailable):
                autonomous.run_goal(*args)
            self.assertEqual(runtime.execute.call_count,1)
            self.assertTrue(checkpoint["dependency_paused"])
            self.assertEqual(history[0]["cache_growth_bytes"],0)
            self.assertEqual(autonomous.run_goal(*args)["status"],"passed")

    def test_sdk_and_compiled_sources_stay_distinct_from_cli(self):
        for kind, path in [("library","index.js"),("compiled","examples/wrap.rs")]:
            goal = {"kind":"cli","source":"README.md"}
            demo_entry.bind(goal,{"entry_kind":kind,"entrypoint":path},{path:"source"})
            self.assertNotIn("entrypoint",goal)
            self.assertEqual(goal["module_path"],path)
        goal = {"kind":"cli","entrypoint":"demo.py","input":"hello world","input_mode":"argv"}
        _, args = demo_entry.invocation(goal,{"entry_args":["--query","hello world"]})
        self.assertEqual(args[-1],"{value}")
        goal["input_mode"] = "directory"
        script, args = demo_entry.invocation(goal,{"entry_args":["--stdout","{directory}"]})
        self.assertEqual(args[-1],"/tmp/launchpad-input")
        self.assertIn('cp "$src" /tmp/launchpad-input/sample.txt',script)

    def test_cargo_fallback_preserves_required_features_and_dependencies(self):
        goal = {"kind":"cli","entry_kind":"compiled","module_path":"examples/show.rs"}
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root/"src").mkdir()
            (root/"examples").mkdir()
            (root/"src/lib.rs").write_text("pub fn answer() -> u32 { 42 }")
            (root/"examples/show.rs").write_text("fn main() { println!(\"{}\", demo::answer()); }")
            config = root/"Cargo.toml"
            base = '[package]\nname="demo"\nversion="0.1.0"\nedition="2021"\n'
            config.write_text(base)
            self.assertIn("--example show",demo_entry.cargo_example(goal,root)["script"])
            self.assertIn("--extern demo=",demo_entry.cargo_example(goal,root,minimal=True)["script"])
            for extra in ['[dependencies]\nneeded="1"\n','[[example]]\nname="show"\nrequired-features=["extra"]\n']:
                config.write_text(base+extra)
                self.assertIsNone(demo_entry.cargo_example(goal,root,minimal=True))

    def test_javascript_wrapper_needing_build_is_bound_to_its_package(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root/"app/bin").mkdir(parents=True)
            (root/"app/bin/tool.js").write_text('import "../dist/cli.js";')
            (root/"app/package.json").write_text('{"scripts":{"build":"tsc"}}')
            goal = {"entrypoint":"app/bin/tool.js", "kind":"cli"}
            demo_entry.bind_package(goal,root)
            recipe = autonomous.recipe_or_condition({"runtime":"node","entry_args":[]},goal)
            self.assertEqual(recipe["npm_dir"], "app")
            self.assertTrue(recipe["npm_build"] and recipe["npm_dev"])
            (root/"app/dist").mkdir()
            (root/"app/dist/cli.js").write_text("export {};")
            existing = {"entrypoint":"app/bin/tool.js","kind":"cli"}
            demo_entry.bind_package(existing,root)
            self.assertNotIn("npm_build",existing)

    def test_registry_reuses_verified_tarball_and_refetches_corruption(self):
        with tempfile.TemporaryDirectory() as tmp:
            handler = Mock(path="/pkg/-/pkg-1.0.tgz",headers={},cache_lock=demo_tools.PackageRegistry.cache_lock)
            handler.server.cache_dir = Path(tmp)
            handler.wfile = io.BytesIO()
            with patch.object(demo_tools.http.client,"HTTPSConnection") as client:
                upstream = client.return_value.getresponse.return_value
                upstream.status = 200
                upstream.getheader.side_effect = lambda key, default=None: "3" if key=="Content-Length" else default
                upstream.read.return_value = b"pkg"
                for _ in range(2):
                    demo_tools.PackageRegistry.do_GET(handler)
                self.assertEqual(client.return_value.request.call_count,1)
                next(Path(tmp).glob("*.tgz")).write_bytes(b"bad")
                demo_tools.PackageRegistry.do_GET(handler)
                self.assertEqual(client.return_value.request.call_count,2)
                self.assertEqual(handler.wfile.getvalue(),b"pkg"*3)
