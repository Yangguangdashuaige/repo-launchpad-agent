import http.client
import json
import tempfile
import unittest
import zipfile
from html.parser import HTMLParser
from pathlib import Path
from unittest.mock import Mock, patch

from launchpad import replay, showcase
from launchpad.engine import Engine
from launchpad.public_preview import PublicRepository, entry_for
from launchpad.spec import LaunchError, catalog
from launchpad.store import Store
from launchpad.telemetry import TraceDB
from launchpad.trace_report import summarize


class Frames(HTMLParser):
    def handle_starttag(self, tag, attrs):
        if tag == "iframe":
            self.frame = dict(attrs)


def evidence(**kw):
    return {"commit": "a" * 40, "description": "<script>alert('doc')</script>", "language": "HTML", "license": "MIT",
            "readme": ("README.md", "# Recipe\nSee the actual fixed version of the README."),
            "static": None, "files": ["README.md"], **kw}


class ShowcaseTests(unittest.TestCase):
    def test_unlisted_repository_uses_no_docker_and_pins_trace(self):
        with tempfile.TemporaryDirectory() as folder:
            store = Store(folder)
            entry = entry_for(catalog(), "https://github.com/example/new")
            identity = store.create({"entry": entry, "mode": "policy", "requirement": "", "ttl": 120})
            with patch.object(PublicRepository, "pin", return_value={"commit": "a" * 40}), \
                 patch.object(PublicRepository, "inspect", return_value=evidence()), \
                 patch.object(replay.Sandbox, "docker") as docker, patch.object(replay.Sandbox, "down") as down:
                job = Engine(store).run(identity)
                self.assertEqual(job["stage"], "showcase_ready")
                self.assertIsNone(job["expires"])
                docker.assert_not_called()
                down.assert_not_called()
            checkpoint = job["checkpoint"]
            self.assertEqual(checkpoint["preview_kind"], "documentation")
            self.assertNotIn("preview", checkpoint)
            local = Path(checkpoint["showcase"]).read_text(encoding="utf-8")
            self.assertIn("文档导览", local)
            self.assertIn("&lt;script&gt;", local)
            self.assertNotIn("<script>", local)
            with zipfile.ZipFile(checkpoint["bundle"]) as archive:
                self.assertEqual(archive.read("preview.html").decode(), local)
                self.assertEqual(showcase.read_archive(archive)["commit"], "a" * 40)
                self.assertNotIn("image.tar", archive.namelist())
            trace = TraceDB(folder).snapshot(job_id=identity)
            self.assertEqual(trace["traces"][0]["revision"], "a" * 40)
            metrics = summarize(trace)["overall"]
            self.assertEqual((metrics["preview_delivered"], metrics["delivered"]), (1, 0))

    def test_unknown_inaccessible_is_not_presented_as_success(self):
        with tempfile.TemporaryDirectory() as folder:
            store = Store(folder)
            identity = store.create({"entry": entry_for({}, "https://github.com/example/missing"), "mode": "policy",
                                     "requirement": "", "ttl": 120})
            with patch.object(PublicRepository, "pin", side_effect=LaunchError("Not public")), patch.object(replay.Sandbox, "down") as down:
                job = Engine(store).run(identity)
            self.assertEqual(job["stage"], "failed")
            self.assertNotIn("bundle", job["checkpoint"])
            down.assert_not_called()

    def test_static_preserves_native_text_while_stripping_executable_content(self):
        body = ("""<head><meta http-equiv="refresh" content="0;url=https://example.com"></head>
        <h1 onclick="run()">Original heading of the real page</h1><script>escape()</script>
        <img src="https://example.com/x"><svg><script>other()</script></svg>
        <a href="https://example.com">External</a><a href="#section">Jump</a><p id="section">Actual body</p>""")
        entry = entry_for({}, "https://github.com/example/site")
        data = showcase.from_public(entry, evidence(static=("index.html", body)), None, lambda: None)
        self.assertEqual(data["kind"], "static_site")
        page = Frames()
        page.feed(showcase.render(data))
        self.assertEqual(page.frame["sandbox"], "")
        inner = page.frame["srcdoc"]
        self.assertIn("Original heading", inner)
        self.assertIn('href="#section"', inner)
        for value in ("<script", "onclick", "example.com", "escape()", "<svg", "<img"):
            self.assertNotIn(value, inner)

    def test_script_only_and_invalid_model_demote_or_fall_back(self):
        model = Mock()
        model.ask.return_value = {"indices": [-1]}
        entry = entry_for({}, "https://github.com/example/site")
        data = showcase.from_public(entry, evidence(static=("index.html", "<div></div><script>render()</script>")), model, lambda: None)
        self.assertEqual(data["kind"], "documentation")
        self.assertIn("# Recipe", data["blocks"][0]["text"])
        model.ask.assert_called_once()

    def test_orca_root_is_not_feature_proof_and_offline_has_no_stale_address(self):
        orca = catalog()["https://github.com/stablyai/orca"]
        proof = {"method": "GET", "path": "/", "status": 200, "expected_status": 200, "passed": True}
        data = showcase.from_runtime(orca, Path("."), [proof])
        self.assertEqual(data["kind"], "runtime_entry")
        local = showcase.render(data, "http://127.0.0.1:1515/")
        self.assertIn("http://127.0.0.1:1515/", local)
        self.assertIn("没有生成配对链接", local)
        self.assertNotIn("127.0.0.1", showcase.render(data))
        self.assertNotIn("attacker", showcase.render(data, "https://attacker.invalid"))

    def test_replay_checks_only_same_origin_javascript_with_real_mime(self):
        def response(body, mime):
            reply = Mock(status=200)
            reply.getheader.return_value = mime
            reply.read.return_value = body
            return reply

        page = response(b'<script src="//outside.example/x.js"></script><script type="module" src="./real.js"></script>',
                        "text/html")
        for mime, passes in (("text/javascript; charset=utf-8", True), ("text/html", False)):
            with patch.object(http.client, "HTTPConnection") as connect:
                connect.return_value.getresponse.side_effect = [page, response(b"export {}", mime)]
                if passes:
                    self.assertTrue(replay.verify_entry_asset(45555, lambda: None)["passed"])
                else:
                    with self.assertRaisesRegex(replay.RuntimeFailure, "JavaScript"):
                        replay.verify_entry_asset(45555, lambda: None)
                self.assertEqual([c.args for c in connect.return_value.request.call_args_list], [("GET", "/"), ("GET", "/real.js")])

    def test_catalog_failure_keeps_failure_and_delivers_offline_evidence(self):
        with tempfile.TemporaryDirectory() as folder:
            store = Store(folder)
            identity = store.create({"entry": catalog()["https://github.com/traefik/whoami"], "mode": "policy",
                                     "requirement": "", "ttl": 120})
            worker = store.work(identity)
            (worker / "source").mkdir()
            (worker / "source" / "README.md").write_text("Actual evidence", encoding="utf-8")
            store.update(identity, "source_ready", {"source_ready": True})
            with patch.object(replay.Sandbox, "down"):
                job = Engine(store).run(identity, resume=True)
            self.assertEqual(job["stage"], "failed")
            self.assertEqual(job["checkpoint"]["preview_kind"], "documentation")
            self.assertTrue(Path(job["checkpoint"]["bundle"]).is_file())

    def test_import_counts_oversized_json_without_reading_it(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "file.zip"
            with zipfile.ZipFile(path, "w") as archive:
                archive.writestr("showcase.json", json.dumps("x" * showcase.MAX_ARTIFACT))
            with zipfile.ZipFile(path) as archive, self.assertRaises(LaunchError):
                showcase.read_archive(archive)


if __name__ == "__main__":
    unittest.main()
