import hashlib
import io
import json
from pathlib import Path
import ssl
import tempfile
import unittest
import urllib.error
from unittest.mock import Mock, patch

from launchpad import autonomous, wheel_cache
from launchpad.demo_phases import PhaseFailure
from launchpad.demo_runtime import DemoRuntime
from launchpad.replay import RuntimeFailure
from launchpad.spec import Cancelled


class WheelResumeTests(unittest.TestCase):
    def test_interrupted_resolver_reuses_only_verified_wheels(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "retry-worker"
            root.mkdir()
            transferred = []
            interrupt = True
            def registry(url, timeout):
                if url.endswith("/json"):
                    name = url.split("/")[-2]
                    filename = name + "-1.0-py3-none-any.whl"
                    data = filename.encode()
                    doc = {"info":{"version":"1.0"}, "urls":[{"filename":filename, "size":len(data),
                           "digests":{"sha256":hashlib.sha256(data).hexdigest()},
                           "url":"https://files.pythonhosted.org/p/" + filename}]}
                    return io.BytesIO(json.dumps(doc).encode())
                filename = url.split("/")[-1]
                if interrupt and filename.startswith("leaf-"):
                    raise Cancelled("interrupt during dependency download")
                transferred.append(filename)
                return io.BytesIO(filename.encode())
            def docker(*args, **kwargs):
                if args[:2] == ("image", "inspect"):
                    return "amd64"
                cache, = root.glob("wheels-*")
                if "--no-index" in args:
                    for name in ("middle", "leaf"):
                        if not list(cache.glob(name + "-*.whl")):
                            raise RuntimeFailure("ERROR: No matching distribution found for " + name + ">=1,<2")
                if "--index-url" in args:
                    self.fail("offline closure should suffice")
                if "-c" in args:
                    resolved = cache / "resolved"
                    resolved.mkdir(exist_ok=True)
                    for path in cache.glob("*.whl"):
                        (resolved/path.name).write_bytes(path.read_bytes())
                return ""
            def runtime():
                rt = DemoRuntime(root, lambda: None, {})
                rt.image = lambda _: "python-image"
                rt.docker = docker
                return rt
            with patch("launchpad.wheel_cache.urllib.request.build_opener") as opener:
                opener.return_value.open.side_effect = registry
                with self.assertRaises(Cancelled):
                    runtime()._wheels(["parent"])
                cache, = root.glob("wheels-*")
                self.assertFalse(wheel_cache.complete(cache))
                self.assertEqual(len(transferred), 2)
                interrupt = False
                mount = runtime()._wheels(["parent"])
                self.assertIn("resolved,target=/wheels,readonly", mount[-1])
                self.assertEqual(len(transferred), 3)
                self.assertTrue(wheel_cache.complete(cache))
                (cache/"resolved"/transferred[-1]).write_bytes(b"bad")
                self.assertFalse(wheel_cache.complete(cache))
                (cache/transferred[-1]).write_bytes(b"bad")
                runtime()._wheels(["parent"])
                self.assertEqual(transferred.count(transferred[-1]), 2)
                self.assertTrue(wheel_cache.complete(cache))

    def test_untrusted_or_ambiguous_requirement_does_not_select_download_url(self):
        self.assertEqual(wheel_cache.missing_requirement(
            "ERROR: Could not find a version that satisfies the requirement example[http]<3,>=2 (from top)"),
            "example[http]<3,>=2")
        self.assertIsNone(wheel_cache.missing_requirement("No matching distribution found for https://other/a.whl"))
        self.assertIsNone(wheel_cache.missing_requirement("No matching distribution found for example @ https://other/a.whl"))
        self.assertIsNone(wheel_cache.missing_requirement("Conflicting dependencies: X or Y"))

    def test_constrained_transitive_requirement_can_use_an_older_public_release(self):
        data = b"release"
        filename = "example-1.8-py3-none-any.whl"
        wheel = {"filename":filename, "packagetype":"bdist_wheel", "size":len(data),
                 "url":"https://files.pythonhosted.org/p/" + filename, "digests":{"sha256":hashlib.sha256(data).hexdigest()}}
        metadata = {"info":{"version":"3.0"}, "urls":[], "releases":{"1.8":[wheel], "1.9":[{**wheel, "yanked":True}]}}
        spec = "example[extra]>=1,<2"
        with tempfile.TemporaryDirectory() as tmp, patch("launchpad.wheel_cache.urllib.request.build_opener") as opener:
            opener.return_value.open.side_effect = [io.BytesIO(json.dumps(metadata).encode()), io.BytesIO(data)]
            self.assertEqual(wheel_cache.seed(Path(tmp), [spec], "amd64", lambda:None), {spec:filename})

    def test_large_registry_history_uses_the_bounded_version_endpoint(self):
        from pip._vendor.packaging.specifiers import SpecifierSet
        large = io.BytesIO(b'{"info":{"version":"2.3"},"releases":{' + b" " * 800_000)
        large.headers = {"Content-Length":"9000000"}
        release = io.BytesIO(b'{"info":{"version":"2.3"},"urls":[]}')
        opener = Mock()
        opener.open.side_effect = [large, release]
        data = wheel_cache.registry_metadata(opener, "example", SpecifierSet(">=2"))
        self.assertEqual(data["info"]["version"], "2.3")
        self.assertEqual(opener.open.call_args.args[0], "https://pypi.org/pypi/example/2.3/json")

    def test_chunked_registry_history_is_readable_without_a_content_length(self):
        from pip._vendor.packaging.specifiers import SpecifierSet
        head = io.BytesIO(b'{"info":{"version":"3.2"},"releases":{' + b" " * 96_000)
        opener = Mock()
        opener.open.side_effect = [head, io.BytesIO(b'{"info":{"version":"3.2"},"urls":[]}')]
        self.assertEqual(wheel_cache.registry_metadata(opener, "example", SpecifierSet())["info"]["version"], "3.2")

    def test_interrupted_release_retries_only_its_endpoint(self):
        from pip._vendor.packaging.specifiers import SpecifierSet
        index = io.BytesIO(b'{"info":{"version":"2.3"},"releases":{' + b" " * 96_000)
        release = io.BytesIO(b'{"info":')
        release.headers = {"Content-Length": "150"}
        opener = Mock()
        opener.open.side_effect = [index, release]
        def transfer(args, timeout, cancel):
            cancel()
            self.assertEqual(args[-1], "https://pypi.org/pypi/example/2.3/json")
            self.assertNotIn("--range", args)
            Path(args[args.index("--output") + 1]).write_bytes(b'{"info":{"version":"2.3"},"urls":[]}')
            return "200"
        with patch.object(wheel_cache.shutil, "which", return_value="curl"), patch.object(
                wheel_cache, "command", side_effect=transfer) as native:
            doc = wheel_cache.registry_metadata(opener, "example", SpecifierSet())
        self.assertEqual(doc["info"]["version"], "2.3")
        self.assertEqual(opener.open.call_count, 2)
        native.assert_called_once()

    def test_certificate_errors_and_cancellation_do_not_trigger_another_transport(self):
        opener = Mock()
        url = "https://pypi.org/pypi/example/json"
        with patch.object(wheel_cache, "command") as native:
            opener.open.side_effect = urllib.error.URLError(ssl.SSLCertVerificationError())
            with self.assertRaises(urllib.error.URLError):
                wheel_cache.read_public(opener, url, 8, 4096, json.load, lambda: None)
            opener.open.side_effect = ConnectionResetError()
            with self.assertRaises(Cancelled):
                wheel_cache.read_public(opener, url, 8, 4096, json.load, Mock(side_effect=Cancelled()))
            native.assert_not_called()

    def test_truncated_wheel_alternate_must_match_registry_hash(self):
        filename = "example-1.0-py3-none-any.whl"
        good = b"official"
        entry = {"filename": filename, "url": "https://files.pythonhosted.org/p/" + filename,
                 "size": len(good), "digests": {"sha256": hashlib.sha256(good).hexdigest()}}
        meta = json.dumps({"info":{"version":"1.0"}, "urls":[entry]}).encode()
        for payload in (b"tampered", good):
            with self.subTest(payload=payload), tempfile.TemporaryDirectory() as tmp:
                opener = Mock()
                opener.open.side_effect = [io.BytesIO(meta), io.BytesIO(good[:2])]
                def transfer(args, timeout, cancel):
                    self.assertEqual(args[-1], entry["url"])
                    self.assertEqual(args[args.index("--max-filesize") + 1], str(len(good)))
                    Path(args[args.index("--output") + 1]).write_bytes(payload)
                    return "200"
                with patch.object(wheel_cache.urllib.request, "build_opener", return_value=opener), patch.object(
                        wheel_cache.shutil, "which", return_value="curl"), patch.object(wheel_cache, "command", side_effect=transfer):
                    saved = wheel_cache.seed(Path(tmp), ["example"], "amd64", lambda: None)
                self.assertEqual(saved, {"example":filename} if payload == good else {})
                self.assertEqual((Path(tmp) / filename).exists(), payload == good)
                self.assertFalse(list(Path(tmp).glob("*.part")))

    def test_download_timeout_reuses_the_recipe_without_another_model_plan(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            runtime = Mock(revision="test", ids={})
            runtime.dependency_bytes.return_value = 0
            runtime.execute.side_effect = [PhaseFailure("dependency_download","connection reset"), [{"output":"4"}]]
            model = Mock()
            model.ask.side_effect = [{"runtime":"python", "packages":["example"], "script":"python double.py"},
                                     {"passed": True, "reason":"computed double"}]
            history = []
            result = autonomous.run_goal({"kind":"cli", "checks":[{"equals":"4"}]}, folder, folder, model, runtime,
                                         {"documents":{}}, history, lambda:None, lambda:None, {})
            self.assertEqual(result["status"], "passed")
            self.assertEqual(runtime.execute.call_count, 2)
            self.assertEqual(model.ask.call_count, 2)
            self.assertEqual(history[0]["recipe"], history[1]["recipe"])

    def test_interruption_before_the_first_attempt_is_recorded_preserves_the_recipe(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            goal = {"kind":"cli", "checks":[{"equals":"4"}]}
            runtime = Mock(revision="first", ids={})
            runtime.dependency_bytes.return_value = 0
            runtime.execute.side_effect = Cancelled("stopped")
            model = Mock()
            model.ask.return_value = {"runtime":"python", "packages":["example"], "script":"python double.py"}
            checkpoint, snapshots = {}, []
            with self.assertRaises(Cancelled):
                autonomous.run_goal(goal, folder, folder, model, runtime, {"documents":{}}, [],
                                    lambda:snapshots.append(json.loads(json.dumps(checkpoint))), lambda:None, checkpoint)
            restored = snapshots[-1]
            runtime.revision = "updated"
            runtime.execute.side_effect = None
            runtime.execute.return_value = [{"output":"4"}]
            reviewer = Mock()
            reviewer.ask.return_value = {"passed":True, "reason":"computed double"}
            result = autonomous.run_goal(goal, folder, folder, reviewer, runtime, {"documents":{}}, [],
                                         lambda:None, lambda:None, restored)
            self.assertEqual(result["status"], "passed")
            reviewer.ask.assert_called_once()
            self.assertNotIn("pending_wheel_recipe", restored)
