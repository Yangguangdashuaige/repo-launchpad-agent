import tempfile
import io
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from launchpad import replay, snapshots
from launchpad.engine import Engine
from launchpad.spec import Cancelled, LaunchError
from launchpad.store import Store


class PublicCheckoutTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.entry = {"url": "https://github.com/Example/Widget", "commit": "a" * 40, "intake": "public"}
        self.engine = Engine(Store(self.root))

    def checkout(self, name):
        worker = self.root / name
        worker.mkdir()
        return self.engine.checkout(self.entry, worker, lambda: None)

    def archive(self, entry, path, stop):
        prefix = "Widget-" + entry["commit"] + "/"
        with zipfile.ZipFile(path, "w") as z:
            z.comment = entry["commit"].encode()
            z.writestr(prefix, "")
            z.writestr(prefix + "src/app.py", "demo")

    def test_git_failure_falls_back_then_new_job_reuses_validated_cache(self):
        with patch.object(snapshots, "git_archive", side_effect=replay.RuntimeFailure("connection reset")) as git, \
                patch.object(snapshots, "download", side_effect=self.archive) as download:
            self.assertEqual(self.checkout("one"), "github")
            self.assertEqual(self.checkout("two"), "cache")
            self.assertEqual((self.root / "two/source/src/app.py").read_text(), "demo")
            git.assert_called_once()
            download.assert_called_once()
            cached, = (self.root / "source-cache").rglob("*.zip")
            cached.write_bytes(b"incomplete")
            self.assertEqual(self.checkout("three"), "github")
            self.assertEqual(self.checkout("four"), "cache")
            self.entry["commit"] = "b" * 40
            self.assertEqual(self.checkout("five"), "github")
            self.entry["url"] = "https://github.com/other/widget"
            self.assertEqual(self.checkout("six"), "github")

    def test_git_archive_cache_retains_original_layout(self):
        def git(entry, git_dir, path, stop, **kwargs):
            with zipfile.ZipFile(path, "w") as z:
                z.comment = entry["commit"].encode()
                z.writestr("README.md", "hello")
        with patch.object(snapshots, "git_archive", side_effect=git), patch.object(snapshots, "download") as network:
            self.assertEqual(self.checkout("one"), "git")
            self.assertEqual(self.checkout("two"), "cache")
            self.assertTrue((self.root / "two/source/README.md").is_file())
            network.assert_not_called()

    def test_rejects_mismatched_revision_prefix_and_escaped_path(self):
        for i, (commit, name) in enumerate([
            ("b"*40, "Widget-" + "a"*40 + "/valid"),
            ("a"*40, "other/valid"),
            ("a"*40, "Widget-" + "a"*40 + "/../outside"),
        ]):
            def invalid(entry, path, stop):
                with zipfile.ZipFile(path, "w") as z:
                    z.comment = commit.encode()
                    z.writestr(name, "unused")
            with self.subTest(i=i), patch.object(snapshots, "git_archive", side_effect=replay.RuntimeFailure("timeout")), \
                    patch.object(snapshots, "download", side_effect=invalid):
                with self.assertRaises(LaunchError):
                    self.checkout(str(i))
                self.assertFalse((self.root / str(i) / "source").exists())
                self.assertEqual(list((self.root / "source-cache").rglob("*.zip")), [])

    def test_cancellation_never_starts_fallback(self):
        with patch.object(snapshots, "git_archive", side_effect=Cancelled("cancel")), \
                patch.object(snapshots, "download") as network:
            with self.assertRaises(Cancelled):
                self.checkout("one")
            network.assert_not_called()

    def test_failed_download_records_both_transports_and_leaves_no_cache(self):
        def fail(entry, path, stop):
            path.write_bytes(b"partial")
            raise ConnectionError("archive reset")
        with patch.object(snapshots, "git_archive", side_effect=replay.RuntimeFailure("git reset connection")), \
                patch.object(snapshots, "download", side_effect=fail):
            with self.assertRaisesRegex(LaunchError, "git reset connection.*archive reset"):
                self.checkout("one")
        self.assertEqual(list((self.root / "source-cache").rglob("*.zip")), [])
        self.assertFalse((self.root / "one/source").exists())
        self.assertFalse((self.root / "one/source.zip").exists())

    def test_partial_http_transfer_restarts_with_clean_file(self):
        short, full = io.BytesIO(b"old"), io.BytesIO(b"complete")
        for stream in (short, full):
            stream.headers = {"Content-Length": "8"}
        path = self.root / "download.zip"
        with patch("urllib.request.build_opener") as build:
            build.return_value.open.side_effect = [short, full]
            snapshots.download(self.entry, path, lambda: None)
        self.assertEqual(path.read_bytes(), b"complete")
