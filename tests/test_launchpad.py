import dataclasses
import json
import tempfile
import threading
import unittest
import zipfile
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest.mock import patch

from launchpad import replay
from launchpad.agents import AcceptanceAgent, DeployAgent, Model
from launchpad.engine import Engine, remove_managed, safe_unpack
from launchpad.spec import LaunchError, catalog, checks, plan, repo_url
from launchpad.store import Store


@dataclasses.dataclass
class ModelStub:
    result: dict

    def ask(self, *_):
        return self.result


class Handler(BaseHTTPRequestHandler):
    writes = 0

    def log_message(self, *_):
        pass

    def do_GET(self):
        self.send_response(302 if self.path == "/redirect" else 200)
        self.send_header("Location", "https://example.com/")
        self.end_headers()
        self.wfile.write(b'{"ok":true}')

    def do_POST(self):
        type(self).writes += 1
        self.send_response(201)
        self.end_headers()


class ModelHandler(BaseHTTPRequestHandler):
    calls = []

    def log_message(self, *_):
        pass

    def do_POST(self):
        payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        role = payload["messages"][0]["content"]
        type(self).calls.append((self.path, role))
        result = ({"port": 8080, "env": {}} if "deployment agent" in role
                  else {"checks": [{"method": "GET", "path": "/health", "status": 200}]})
        response = json.dumps({"choices": [{"message": {"content": json.dumps(result)}}]}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(response)


def entry():
    return next(iter(catalog().values()))


class TestSpec(unittest.TestCase):
    def test_catalog_and_normalization(self):
        self.assertEqual(repo_url("https://github.com/Org/Project.git/"), "https://github.com/org/project")
        self.assertRegex(entry()["commit"], r"^[a-z0-9]{40}$")
        for invalid in ("file:///tmp/repo", "https://github.com.evil.test/org/repo", "https://github.com/org/repo?x=1"):
            with self.assertRaises(LaunchError):
                repo_url(invalid)

    def test_model_cannot_inject_runtime_configuration(self):
        for v in ({"port": 22}, {"port": 8080, "command": "id"}, {"port": 8080, "env": {"PATH": "x"}}):
            with self.assertRaises(LaunchError):
                plan(v, entry())
        for p in ("//external.invalid/a", "http://example.com/", "/\r\nx:y", "/\\bad"):
            with self.assertRaises(LaunchError):
                checks([{"method": "GET", "path": p, "status": 200}])

    def test_expected_5xx_is_a_valid_assertion_not_an_automatic_success(self):
        probe = {"method": "GET", "path": "/health", "status": 503}
        self.assertEqual(checks([probe]), [probe])
        with self.assertRaises(LaunchError):
            checks([{**probe, "status": 600}])

    def test_acceptance_independent_and_bounded(self):
        cfg = entry()
        deploy = DeployAgent()
        self.assertNotEqual(deploy.propose(cfg, {}), deploy.propose(cfg, {}, deploy.propose(cfg, {})))
        extra = {"method": "GET", "path": "/health", "status": 200}
        self.assertEqual(AcceptanceAgent(ModelStub({"checks": [extra]})).design(cfg, {}, "Check health"), cfg["checks"] + [extra])
        with self.assertRaises(LaunchError):
            AcceptanceAgent().design(cfg, {}, "not supported in policy mode")
        self.assertEqual(AcceptanceAgent(ModelStub({"checks": [cfg["checks"][0]]})).design(cfg, {}, "Run the same root check"), cfg["checks"])
        with self.assertRaises(LaunchError):
            AcceptanceAgent(ModelStub({"checks": []})).design(cfg, {}, "more checks")

    def test_two_roles_use_independent_model_requests(self):
        server = HTTPServer(("127.0.0.1", 0), ModelHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with patch.dict("os.environ", {"LAUNCHPAD_MODEL_URL": f"http://127.0.0.1:{server.server_port}/chat",
                                           "LAUNCHPAD_MODEL": "local-contract-test", "LAUNCHPAD_MODEL_KEY": ""}):
                model = Model()
                self.assertEqual(DeployAgent(model).propose(entry(), {})["port"], 8080)
                self.assertEqual(AcceptanceAgent(model).design(entry(), {}, ""), entry()["checks"])
                self.assertEqual(AcceptanceAgent(model).design(entry(), {}, "Check /health")[-1]["path"], "/health")
            self.assertEqual([c[0] for c in ModelHandler.calls], ["/chat", "/chat"])
            self.assertIn("deployment agent", ModelHandler.calls[0][1])
            self.assertIn("acceptance agent", ModelHandler.calls[1][1])
        finally:
            server.shutdown()
            server.server_close()
            thread.join()

    def test_zip_traversal_and_managed_cleanup(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            for member in ("../escape", "C:/escape", ".git/config", "folder\\escape"):
                arc = root / "input.zip"
                with zipfile.ZipFile(arc, "w") as zf:
                    zf.writestr(member.replace("\\", "!"), "no")
                if "\\" in member:
                    arc.write_bytes(arc.read_bytes().replace(member.replace("\\", "!").encode(), member.encode()))
                with self.assertRaises(LaunchError):
                    safe_unpack(arc, root / "source")
            with self.assertRaises(LaunchError):
                remove_managed(root, root.parent)


class TestRuntime(unittest.TestCase):
    def test_health_status_and_post_once(self):
        server = HTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            port = server.server_port
            results = replay.verify(port, [{"method": "GET", "path": "/", "status": 200, "json_equals": {"ok": True}},
                                           {"method": "POST", "path": "/", "status": 201},
                                           {"method": "GET", "path": "/redirect", "status": 200}])
            self.assertEqual([r["passed"] for r in results], [True, True, False])
            self.assertEqual(results[-1]["status"], 302)
            self.assertEqual(Handler.writes, 1)
        finally:
            server.shutdown()
            server.server_close()
            thread.join()

    def test_runtime_flags_are_not_agent_controlled(self):
        sandbox = replay.Sandbox("launchpad-test-001")
        with patch.object(sandbox, "down"), patch.object(sandbox, "docker", side_effect=["null", "", "", "", "", "", "127.0.0.1:54321"]) as commands:
            self.assertEqual(sandbox.up("sha256:app", {"port": 8080, "env": {}}, "sha256:relay"), 54321)
        app = commands.call_args_list[3].args
        proxy = commands.call_args_list[4].args
        self.assertIn("--read-only", app)
        self.assertNotIn("--publish", app)
        self.assertIn("--internal", commands.call_args_list[1].args)
        self.assertIn("127.0.0.1::8080", proxy)

    def test_dockerfile_volume_is_rejected(self):
        sandbox = replay.Sandbox("launchpad-test-001")
        with patch.object(sandbox, "down"), patch.object(sandbox, "docker", return_value='{"/data":{}}') as docker:
            with self.assertRaisesRegex(replay.RuntimeFailure, "writable volumes"):
                sandbox.up("sha256:app", {"port": 8080, "env": {}}, "sha256:relay")
        self.assertEqual(docker.call_count, 1)

    def test_archive_checksum_rejects_before_loading(self):
        with tempfile.TemporaryDirectory() as folder:
            archive = Path(folder) / "bundle.zip"
            with zipfile.ZipFile(archive, "w") as bundle:
                bundle.writestr("manifest.json", json.dumps({"schema": 1, "image_id": "sha256:" + "a" * 64,
                                                                    "relay_id": "sha256:" + "b" * 64,
                                                                    "image_sha256": "mismatch"}))
                bundle.writestr("image.tar", b"image bytes")
            sandbox = replay.Sandbox("launchpad-test-001")
            with patch.object(sandbox, "docker") as cli, self.assertRaisesRegex(replay.RuntimeFailure, "checksum"):
                replay.load_image(archive, sandbox)
            cli.assert_not_called()


class TestLifecycle(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = Store(self.tmp.name)
        self.id = self.store.create({"entry": entry(), "mode": "policy", "requirement": "", "ttl": 30})

    def test_worker_lease_and_pending_cancel(self):
        with self.store.lease(self.id), self.assertRaisesRegex(LaunchError, "holds"):
            with self.store.lease(self.id):
                pass
        self.store.cancellation(self.id, True)
        with patch.object(replay.Sandbox, "down"):
            state = Engine(self.store).run(self.id)
        self.assertEqual(state["stage"], "cancelled")
        self.assertEqual([e["stage"] for e in self.store.events(self.id)], ["queued", "cancelled"])

    def test_resume_revision_clean_replay_then_expiry(self):
        work = self.store.work(self.id)
        (work / "source").mkdir()
        self.store.update(self.id, "paused", {"source_ready": True, "image_id": "sha256:" + "a" * 64})

        def pack(_, __, ___, path, memory, stop):
            with zipfile.ZipFile(path, "w") as zf:
                zf.writestr("manifest.json", "test fixture")

        failed, passed = ([{"passed": False, "status": None}] * len(entry()["checks"]),
                          [{"passed": True, "status": 200}] * len(entry()["checks"]))
        manifest = {"repo": entry()["url"], "commit": entry()["commit"], "image_id": "sha256:" + "a" * 64}
        engine = Engine(self.store)
        with patch.object(replay.Sandbox, "down"), patch.object(replay.Sandbox, "docker", return_value="sha256:" + "b" * 64), \
                patch.object(replay.Sandbox, "up", return_value=12345), patch.object(replay, "verify", side_effect=[failed, passed]), \
                patch.object(engine, "pack", side_effect=pack), patch.object(replay, "reproduce", return_value=(manifest, 12346, passed)):
            job = engine.run(self.id, resume=True)
            self.assertEqual(job["stage"], "delivered")
            self.assertEqual(job["checkpoint"]["attempt"], 2)
            self.assertTrue(engine.expire(self.id, force=True))
        events = [e["stage"] for e in self.store.events(self.id)]
        for stage in ("image_reused", "rejected", "revised", "clean_room", "delivered", "expired"):
            self.assertIn(stage, events)
        self.assertNotIn("building", events)
        self.assertTrue((work / "delivery.zip").is_file())
        self.assertFalse((work / "source").exists())


if __name__ == "__main__":
    unittest.main()
