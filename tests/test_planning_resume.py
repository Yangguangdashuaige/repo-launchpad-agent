import json
import io
import sys
from email.message import Message
from http.client import IncompleteRead
from http.server import BaseHTTPRequestHandler, HTTPServer
from contextlib import redirect_stdout
from threading import Thread
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError

from launchpad import autonomous, demo_tools, planning_evidence, replay
from launchpad.agents import Model, TransientModelError, read_completion
from launchpad.spec import LaunchError


class PlanningResumeTests(unittest.TestCase):
    def test_dependency_traceback_keeps_terminal_exception_for_repair(self):
        program = "print('ERROR: Exception:'); print('urllib3.exceptions.ProtocolError: peer closed'); raise SystemExit(2)"
        with self.assertRaisesRegex(replay.RuntimeFailure, "ProtocolError: peer closed"):
            replay.command([sys.executable, "-c", program])

    def test_async_http_flow_tracks_actual_id_and_polls_only_the_get(self):
        calls = []
        class Handler(BaseHTTPRequestHandler):
            def respond(self, status, obj):
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps(obj).encode())
            def do_POST(self):
                calls.append(("POST", self.path))
                self.respond(202, {"id": "42"})
            def do_GET(self):
                calls.append(("GET", self.path))
                self.respond(200, {"state": "done" if len(calls) == 3 else "pending"})
            def log_message(self, *args):
                pass
        raw = {"kind":"http", "source":"api.py", "quote":"create", "title":"异步导出", "expect":"状态变为 done",
               "port":8000, "checks":[{"contains":"id"},{"contains":"done"}], "requests":[
                   {"method":"POST", "path":"/exports", "status":202},
                   {"method":"GET", "path":"/exports/<id>", "status":200, "until":{"state":"done"}}]}
        goal, = autonomous.validate_goals({"goals":[raw]}, {"documents":{"api.py":"create"}})
        with HTTPServer(("127.0.0.1", 0), Handler) as server:
            thread = Thread(target=server.serve_forever)
            thread.start()
            try:
                with redirect_stdout(io.StringIO()) as output:
                    demo_tools.probe(server.server_port, goal["requests"])
            finally:
                server.shutdown()
                thread.join()
        self.assertEqual(calls, [("POST","/exports"), ("GET","/exports/42"), ("GET","/exports/42")])
        rows = [json.loads(line) for line in output.getvalue().splitlines()]
        for row in rows:
            row["output"] = row.pop("body")
        self.assertTrue(autonomous.assertions(goal, rows))
        goal["checks"][0] = {"json_equals":{"id":"{id}"}}
        self.assertTrue(autonomous.assertions(goal, rows))
        goal["checks"][0] = {"json_equals":{"id":"fixed"}}
        self.assertFalse(autonomous.assertions(goal, rows))
        goal["checks"][0] = {"contains":"id"}
        rows[-1]["path"] = "/exports/wrong"
        self.assertFalse(autonomous.assertions(goal, rows))
        for invalid in ["../escape", "http://other", ".", 3.4, None]:
            with self.assertRaises(ValueError):
                demo_tools.bound_path(goal["requests"][1], {"id":invalid})
        raw["requests"][0]["until"] = {"state":"done"}
        with self.assertRaises(LaunchError):
            autonomous.validate_goals({"goals":[raw]}, {"documents":{"api.py":"create"}})

    def test_visibility_requires_both_sides_of_the_transition(self):
        goal = {"kind":"http", "requests":[{"status":200}], "checks":[{"equals":"hidden"}],
                "browser":{"steps":[{"action":"press"}], "read":"visibility"}}
        row = {"status":200, "output":"hidden", "actions":1}
        for initial in (None, "hidden", "visible"):
            self.assertEqual(autonomous.assertions(goal, [{**row, "initial":initial}]), initial == "visible")

    def test_stream_collects_content_and_usage_only_after_completion(self):
        def stream(events):
            response = io.BytesIO(b"".join(b"data: " + json.dumps(event).encode() + b"\n\n" for event in events))
            response.headers = Message()
            response.headers["Content-Type"] = "text/event-stream; charset=utf-8"
            return response
        events = [{"choices": [{"delta": {"reasoning_content": "ignored"}}]},
                  {"choices": [{"delta": {"content": "{\"ok\":"}}]},
                  {"choices": [{"delta": {"content": "true}"}, "finish_reason": "stop"}]},
                  {"choices": [], "usage": {"completion_tokens": 3}}]
        with self.assertRaises(IncompleteRead):
            read_completion(stream(events[:2]), 1)
        outer = read_completion(stream(events), 1)
        self.assertEqual(outer["choices"][0]["message"]["content"], '{"ok":true}')
        self.assertEqual(outer["usage"], {"completion_tokens": 3})

    def test_truncated_stream_uses_json_on_the_existing_node_retry(self):
        model = Model({"LAUNCHPAD_MODEL_URL":"http://127.0.0.1:9/chat", "LAUNCHPAD_MODEL":"test"})
        requests = []
        def serve(request, timeout):
            payload = json.loads(request.data)
            requests.append(bool(payload.get("stream")))
            if len(requests) == 1:
                body = b'data: {"choices":[{"delta":{"content":"{}"}}]}\n\n'
                media = "text/event-stream"
            else:
                body = b'{"choices":[{"message":{"content":"{\\"complete\\":true}"}}]}'
                media = "application/json"
            response = io.BytesIO(body)
            response.headers = Message()
            response.headers["Content-Type"] = media
            response.getcode = lambda: 200
            return response
        with patch("launchpad.agents.urllib.request.build_opener") as opener:
            opener.return_value.open.side_effect = serve
            for _ in range(2):
                self.assertEqual(autonomous.ask(model, "repository research agent", "inspect", {}, dict),
                                 {"complete": True})
        self.assertEqual(requests, [True, False, True])

    def test_provider_can_explicitly_decline_streaming_and_keep_json_mode(self):
        model = Model({"LAUNCHPAD_MODEL_URL":"http://127.0.0.1:9/chat", "LAUNCHPAD_MODEL":"test"})
        requests = []
        def serve(request, timeout):
            payload = json.loads(request.data)
            requests.append(payload.get("stream"))
            if payload.get("stream"):
                raise HTTPError(request.full_url, 422, "unsupported", {}, io.BytesIO(b"stream is unsupported"))
            response = io.BytesIO(b'{"choices":[{"message":{"content":"{}"}}]}')
            response.getcode = lambda: 200
            response.headers = Message()
            return response
        with patch("launchpad.agents.urllib.request.build_opener") as opener:
            opener.return_value.open.side_effect = serve
            for _ in range(2):
                self.assertEqual(model.ask("repository research agent", "", {}), {})
        self.assertEqual(requests, [True, None, None])

    def test_resume_preserves_rejected_goal_and_validator_feedback(self):
        with tempfile.TemporaryDirectory() as folder:
            worker = Path(folder)
            source = worker / "source"
            source.mkdir()
            (source / "main.py").write_text("print('double')", encoding="utf-8")
            bad = {"kind": "cli", "source": "main.py", "quote": "unseen", "input": "4",
                   "expect": "Compute double", "title": "Double", "checks": [{"equals": "8"}]}
            memory, snapshots = {}, []
            def save(stage):
                snapshots.append(json.loads(json.dumps(memory)))
            model = Mock()
            model.ask.side_effect = [{"goals": [bad]}, TransientModelError("transport"), TransientModelError("transport")]
            with self.assertRaises(autonomous.TransientUnavailable):
                autonomous.run(model, Mock(), worker, "double", memory, save, Mock())
            restored = snapshots[-1]
            correction = restored["research_repair"]["correction"]
            self.assertTrue(correction)
            self.assertNotIn("transport", correction)
            self.assertNotIn("demo_goals", restored)
            second = Mock()
            second.ask.return_value = {"goals": [{**bad, "quote": "double"}]}
            with patch.object(autonomous, "run_goal", return_value={"status": "passed", "reason": "8"}):
                autonomous.run(second, Mock(), worker, "double", restored, save, Mock())
            context = second.ask.call_args.args[-1]
            self.assertEqual(context["previous_proposal"], {"goals": [bad]})
            self.assertEqual(context["correction"], correction)
            self.assertNotIn("research_repair", restored)
            self.assertEqual(restored["demo_goals"][0]["checks"], bad["checks"])

    def test_backend_templates_are_evidence_and_static_apps_still_bind(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "templates").mkdir()
            for name, html in {"page": "{% extends 'base' %}", "part": "<footer>docs</footer>",
                               "client": "<html><button>{{ count }}</button></html>"}.items():
                (root / "templates" / (name + ".html")).write_text(html)
            evidence = autonomous.inspect_source(root)
            self.assertEqual(set(evidence["server_templates"]), {"templates/page.html", "templates/part.html"})
            self.assertEqual(evidence["page_candidates"], ["templates/client.html"])
            self.assertEqual([row["path"] for row in evidence["entry_options"].values()], ["templates/client.html"])

    def test_exact_control_selectors_survive_summarization(self):
        controls = [{"tag": "BUTTON", "selector": f"main > button:nth-of-type({i})", "label": str(i)} for i in range(64)]
        evidence = {"index.html": {"controls": controls, "body": "Choose"}}
        view = planning_evidence.page_summaries(evidence)["index.html"]
        self.assertEqual(view["total_controls"], 64)
        self.assertEqual(view["controls"], controls[:20])
        self.assertEqual(len(evidence["index.html"]["controls"]), 64)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root/"index.html").write_text("<html></html>")
            model = Mock()
            model.ask.side_effect = [{"inspect_page":"index.html"}, {"inspect_page":"index.html", "offset":40}, {"done":True}]
            probe = Mock(return_value=evidence["index.html"])
            state = {"page_candidates":["index.html"], "documents":{}, "listings":{}}
            autonomous.consult(model, "research", "", {}, root, state, lambda answer: answer, inspect_page=probe)
            probe.assert_called_once()
            self.assertEqual(model.ask.call_args.args[-1]["inspected_pages"]["index.html"]["controls"], controls[40:60])

    def test_text_capture_requires_compatible_fixture_and_artifact(self):
        goal = {"kind": "file", "input_mode": "file", "entrypoint": "format.py"}
        for mode in ("inplace", "stdout"):
            recipe = autonomous.recipe_or_condition(
                {"runtime": "python", "entry_args": ["{input}"], "output_mode": mode}, goal)
            self.assertEqual(recipe["output_mode"], mode)
            self.assertIn("/tmp/result.txt", recipe["script"])
            with self.assertRaises(LaunchError):
                autonomous.recipe_or_condition({"runtime": "python", "entry_args": ["{input}", "{output}"],
                                                "output_mode": mode}, goal)
        with self.assertRaises(LaunchError):
            autonomous.recipe_or_condition({"runtime": "python", "entry_args": [], "output_mode": "inplace"},
                                           {**goal, "input_mode": "none"})
