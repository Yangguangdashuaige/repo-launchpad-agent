import hashlib
import io
import json
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import Mock, patch

from launchpad import release, replay
from launchpad.engine import Engine
from launchpad.spec import LaunchError, catalog


class Remote(io.BytesIO):
    def geturl(self):
        return "https://release-assets.githubusercontent.com/example?signed=test"


class ReleaseTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.entry = catalog()["https://github.com/stablyai/orca"]

    def test_release_checksum_and_cache(self):
        data = b"approved release input"
        web = b"approved web release input"
        artifact = {**self.entry["release"], "sha256": hashlib.sha256(data).hexdigest(),
                    "web": {**self.entry["release"]["web"], "sha256": hashlib.sha256(web).hexdigest()}}
        entry = {**self.entry, "release": artifact}
        opener = Mock()
        opener.open.side_effect = [Remote(data), Remote(web)]
        with patch("launchpad.release.urllib.request.build_opener", return_value=opener):
            context = release.prepare(entry, self.root / "cache", self.root, lambda: None)
            release.prepare(entry, self.root / "cache", self.root, lambda: None)
        self.assertEqual(opener.open.call_count, 2)
        self.assertEqual((context / release.ORCA_ASSET).read_bytes(), data)
        self.assertEqual((context / "orca-web-source.deb").read_bytes(), web)
        self.assertIn("--no-pairing --refuse-public", (context / "Dockerfile").read_text())

    def test_wrong_digest_never_moves_into_cache(self):
        target = self.root / "result.tar.gz"
        opener = Mock()
        opener.open.return_value = Remote(b"wrong body")
        with patch("launchpad.release.urllib.request.build_opener", return_value=opener), self.assertRaisesRegex(LaunchError, "SHA-256"):
            release.download(self.entry["url"], self.entry["release"], target, lambda: None)
        self.assertEqual(list(self.root.iterdir()), [])

    def test_only_tls_github_release_hosts_are_allowed(self):
        good = "https://release-assets.githubusercontent.com/path?signature=1"
        self.assertTrue(release.allowed_url(good))
        for wrong in ("http://github.com/", "https://github.com.bad.invalid/", "https://user@github.com/",
                      "https://github.com:abc/", "https://github.com:999/", "https://example.invalid/"):
            self.assertFalse(release.allowed_url(wrong))

    def test_runtime_budget_is_fixed_and_bound_to_orca_bundle(self):
        sandbox = replay.Sandbox("launchpad-orca-test-1")
        response = ["null", "", "", "", "", "", "127.0.0.1:53210"]
        with patch.object(sandbox, "down"), patch.object(sandbox, "docker", side_effect=response) as docker:
            sandbox.up("image", {"port": 6768, "env": {}}, "relay", "orca_web")
        flags = docker.call_args_list[3].args
        self.assertEqual(flags[flags.index("--memory") + 1], "768m")
        self.assertIn("--read-only", flags)
        with self.assertRaises(replay.RuntimeFailure):
            sandbox.up("image", {"port": 6768, "env": {}}, "relay", "unlimited")

        bundle = io.BytesIO()
        with zipfile.ZipFile(bundle, "w") as zf:
            zf.writestr("manifest.json", json.dumps({"schema": 1, "image_id": "sha256:" + "a" * 64,
                                                     "relay_id": "sha256:" + "b" * 64,
                                                     "repo": "https://github.com/example/demo", "runtime_profile": "orca_web"}))
        with zipfile.ZipFile(bundle) as zf, self.assertRaisesRegex(replay.RuntimeFailure, "runtime profile"):
            replay.manifest_from(zf)

    def test_runtime_state_summary_excludes_raw_runtime_messages(self):
        sandbox = replay.Sandbox("launchpad-orca-test-1")
        with patch.object(sandbox, "docker", return_value=json.dumps({"Status": "exited", "ExitCode": 137,
                                                                    "OOMKilled": True, "Error": "raw text"})):
            self.assertEqual(sandbox.state_summary(), {"state": "exited", "exit_code": 137, "oom_killed": True})

    def test_expanded_image_budget_does_not_increase_the_export_limit(self):
        sandbox = Mock()
        size = 564_910_288  # Measured reviewed Orca image in the real trial.

        def docker(*args, **_):
            if args[1] == "inspect":
                return str(size)
            Path(args[3]).write_bytes(b"archived image")

        sandbox.docker.side_effect = docker
        memory = {"image_id": "image", "relay_id": "relay", "deployment": {"port": 6768}, "checks": []}
        saved = self.root / "preview.zip"
        with self.assertRaisesRegex(LaunchError, "Image too large"):
            Engine.pack({"runtime_profile": "standard"}, sandbox, self.root, saved, memory, lambda: None)
        Engine.pack(self.entry, sandbox, self.root, saved, memory, lambda: None)
        with zipfile.ZipFile(saved) as bundle:
            self.assertEqual(json.loads(bundle.read("manifest.json"))["runtime_profile"], "orca_web")
        self.assertEqual(replay.MAX_IMAGE, 512 * 1024 * 1024)


if __name__ == "__main__":
    unittest.main()
