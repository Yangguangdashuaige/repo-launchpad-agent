import base64
import hashlib
import io
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import Mock, patch

from launchpad import autonomous, demo_entry, partial_source, presentation, showcase
from launchpad.spec import LaunchError
from launchpad.replay import RuntimeFailure


class PreviewContractTests(unittest.TestCase):
    def test_cli_input_channel(self):
        goal = {"kind": "cli", "source": "test.py", "entrypoint": "test.py"}
        demo_entry.bind(goal, goal, {"test.py": "print(input())"})
        recipe = autonomous.recipe_or_condition({"runtime": "python", "entry_args": []}, goal)
        self.assertEqual(recipe["input_mode"], "stdin")
        self.assertIn('exec python /repo/test.py < "$src"', recipe["script"])
        self.assertIn("/input/user.txt", recipe["script"])
        goal["input_mode"] = "file"
        with self.assertRaises(LaunchError):
            demo_entry.invocation(goal, {"entry_args": []})
        goal["input_mode"] = "argv"
        self.assertIn('"$value"', demo_entry.invocation(goal, {"entry_args": ["{value}"]})[0])

    def test_partial_fetch_checks_git_objects_and_relative_resources(self):
        files = {"site/index.html": b'<link rel="stylesheet" href="../ui.css"><script src="https://example.com/x"></script>',
                 "ui.css": b'b{background:url(img/a.png)}', "img/a.png": b"image", "unused.bin": b"irrelevant"}
        def oid(value):
            return hashlib.sha1(f"blob {len(value)}\0".encode() + value).hexdigest()
        tree = [{"type": "blob", "mode": "100644", "path": n, "size": len(v), "sha": oid(v)} for n,v in files.items()]
        bodies = {oid(v): {"encoding":"base64","content":base64.b64encode(v).decode()} for v in files.values()}
        def get(path, *_):
            return {"tree": tree} if path.startswith("/git/trees/") else bodies[path.rsplit("/",1)[1]]
        with tempfile.TemporaryDirectory() as temp, patch.object(partial_source.PublicRepository, "_get", side_effect=get):
            target = Path(temp)/"selection.zip"
            args = ({"url":"https://github.com/test/demo","commit":"1"*40}, target, lambda:None,
                    lambda paths, validate: validate({"paths":["site/index.html"]}))
            meta = partial_source.acquire(*args)
            self.assertEqual(set(meta["files"]), {"ui.css","img/a.png","site/index.html"})
            bodies[oid(files["ui.css"])]["content"] = "YmFk"
            with self.assertRaises(LaunchError):
                partial_source.acquire(*args)

    def test_cli_inside_python_package_invokes_module(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp)
            package = source / "src" / "app"
            package.mkdir(parents=True)
            (package / "__init__.py").touch()
            (package / "cli.py").touch()
            (package / "types.py").touch()
            (source / "pyproject.toml").write_text(
                "[project]\ndependencies = [\"typing-extensions>=4\",\"pillow>=12; python_version >= '3.11'\","
                "\"pillow<11; python_version < '3.11'\"]", encoding="utf-8")
            goal = {"kind":"cli", "entrypoint":"src/app/cli.py"}
            demo_entry.bind_package(goal, source)
            script, argv = demo_entry.invocation(goal, {"entry_args":[]})
            self.assertEqual(argv, ["python", "-m", "app.cli"])
            self.assertIn("exec python -m app.cli", script)
            recipe = autonomous.recipe_or_condition({"runtime":"python", "entry_args":argv}, goal)
            self.assertEqual(recipe["packages"], ["typing-extensions>=4", "pillow>=12"])
            self.assertEqual(recipe["argv"], argv)

    def test_browser_plan_needs_real_page_controls_and_a_measurement(self):
        raw = {"title":"格式化", "source":"tool.html", "quote":"Format", "expect":"JSON",
               "kind":"http", "page":"tool.html", "checks":[{"equals":"42"}],
               "browser":{"steps":[{"action":"click","selector":"#go"}], "read":"value","selector":"#result"}}
        evidence = {"documents":{"tool.html":"Format"}}
        with self.assertRaises(LaunchError):
            autonomous.validate_goals({"goals":[raw]},evidence)
        evidence["inspected_pages"] = {"tool.html":{"controls":["go"]}}
        result = autonomous.validate_goals({"goals":[raw]},evidence)[0]
        self.assertEqual(result["requests"], [{"method":"GET","status":200,"path":"/tool.html"}])
        self.assertEqual(result["browser"]["expected"], "42")

    def test_browser_proposal_alias_preserves_action_measurement_and_assertion(self):
        steps = [{"action":"fill", "selector":"#input", "value":"blue"}]
        canonical = {"title":"颜色", "source":"index.html", "quote":"Color", "expect":"blue",
                     "kind":"http", "page":"index.html", "checks":[{"contains":"blue"}],
                     "browser":{"steps":steps, "selector":"#output", "read":"text"}}
        alternate = {**canonical, "kind":"browser", "browser":{"steps":steps}, "selector":"#output", "read":"text"}
        evidence = {"documents":{"index.html":"Color"}, "inspected_pages":{"index.html":{"controls":["input"]}}}
        def validate(raw):
            return autonomous.validate_goals({"goals":[raw]}, evidence)[0]
        self.assertEqual(validate(alternate), validate(canonical))
        for changes in ({"browser":{"steps":steps, "read":"visibility"}}, {"selector":""},
                        {"requests":[{"path":"/other"}]}, {"checks":[{"equals":"blue"}]}):
            with self.subTest(changes=changes), self.assertRaises(LaunchError):
                validate({**alternate, **changes})

    def test_binary_package_carries_real_slide_text_and_bytes(self):
        buf = io.BytesIO()
        p, r, a, rel = [ns[1:-1] for ns in (presentation.P,presentation.R,presentation.A,presentation.REL)]
        with zipfile.ZipFile(buf,"w") as ppt:
            ppt.writestr("[Content_Types].xml", f'<Types xmlns="{presentation.CT[1:-1]}"><Override PartName="/ppt/presentation.xml" ContentType="application/vnd.openxmlformats-officedocument.presentationml.presentation.main+xml"/><Override PartName="/ppt/slides/slide1.xml" ContentType="application/vnd.openxmlformats-officedocument.presentationml.slide+xml"/></Types>')
            ppt.writestr("_rels/.rels", f'<Relationships xmlns="{rel}"><Relationship Id="main" Target="ppt/presentation.xml" Type="{r}/officeDocument"/></Relationships>')
            ppt.writestr("ppt/presentation.xml", f'<p:presentation xmlns:p="{p}" xmlns:r="{r}"><p:sldIdLst><p:sldId r:id="s1"/></p:sldIdLst></p:presentation>')
            ppt.writestr("ppt/_rels/presentation.xml.rels", f'<Relationships xmlns="{rel}"><Relationship Id="s1" Target="slides/slide1.xml" Type="{r}/slide"/></Relationships>')
            ppt.writestr("ppt/slides/slide1.xml", f'<p:sld xmlns:p="{p}" xmlns:a="{a}"><a:t>Quarterly results</a:t></p:sld>')
        raw = buf.getvalue()
        row = presentation.inspect(raw)
        self.assertIn("Quarterly results",row["output"])
        with self.assertRaises(LaunchError):
            presentation.inspect(b"ppt/slides/slide1.xml")
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            name = f'results/{row["pptx_sha256"]}.pptx'
            (root/"results").mkdir()
            (root/name).write_bytes(raw)
            data = {"schema":1,"demos":[{"status":"passed","observed":[row]}]}
            bundle = root/"bundle.zip"
            with patch.object(showcase,"render",return_value="preview"), zipfile.ZipFile(bundle,"w") as z:
                showcase.archive_showcase(z,data,root)
            dest = root/"import"
            dest.mkdir()
            with zipfile.ZipFile(bundle) as z:
                showcase.read_archive(z,dest)
            self.assertEqual((dest/name).read_bytes(),raw)

    def test_page_action_must_work_before_freeze(self):
        with tempfile.TemporaryDirectory() as tmp:
            worker = Path(tmp)
            (worker/"source").mkdir()
            (worker/"source/app.html").write_text("<title>Editor</title>", encoding="utf-8")
            def proposal(button):
                return {"goals":[{"title":"打开编辑器", "source":"app.html", "quote":"Editor", "expect":"Editing",
                         "kind":"http", "page":"app.html", "checks":[{"contains":"Editing"}],
                         "browser":{"steps":[{"action":"click","selector":button}],
                                    "selector":"#state","read":"text"}}]}
            model, runtime = Mock(), Mock()
            model.ask.side_effect = [{"inspect_page":"app.html"}, proposal("button"), proposal("#edit")]
            runtime.inspect_page.side_effect = [{"controls":["edit"]}, RuntimeFailure("strict mode violation"), {"output":"Editing"}]
            memory = {}
            with patch.object(autonomous,"run_goal", return_value={"status":"passed","reason":"test"}):
                autonomous.run(model,runtime,worker,"",memory,Mock(),Mock())
            self.assertEqual(runtime.inspect_page.call_count, 3)
            self.assertEqual(memory["demo_goals"][0]["browser"]["steps"][0]["selector"], "#edit")
            self.assertIn("strict mode",model.ask.call_args.args[-1]["correction"])
