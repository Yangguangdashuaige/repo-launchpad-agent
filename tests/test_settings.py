import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from launchpad.agents import Model
from launchpad.settings import ensure_env, load_env
from launchpad.spec import LaunchError


class TestSettings(unittest.TestCase):
    def test_first_run_preserves_local_settings(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".env.example").write_text("LAUNCHPAD_MODEL=\n", encoding="utf-8")
            path = ensure_env(root)
            self.assertEqual(path.read_text(encoding="utf-8"), "LAUNCHPAD_MODEL=\n")
            path.write_text("LAUNCHPAD_MODEL=local-model\n", encoding="utf-8")
            ensure_env(root)
            self.assertEqual(load_env(path)["LAUNCHPAD_MODEL"], "local-model")

    def test_saved_config_overrides_environment_for_desktop_without_exporting_key(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / ".env"
            path.write_text('LAUNCHPAD_MODEL_URL=http://127.0.0.1:11434/v1/chat/completions\n'
                            'LAUNCHPAD_MODEL="from-file" # comment\n'
                            'LAUNCHPAD_MODEL_KEY="key # characters"\n'
                            'LAUNCHPAD_OFFICIAL_IMAGES_FROM_ECR=1\n', encoding="utf-8-sig")
            with patch.dict("os.environ", {"LAUNCHPAD_MODEL": "outside", "LAUNCHPAD_MODEL_KEY": "outside"}):
                model = Model(load_env(path))
                self.assertEqual(model.name, "from-file")
                self.assertEqual(model.key, "key # characters")
                self.assertEqual(load_env(path)["LAUNCHPAD_OFFICIAL_IMAGES_FROM_ECR"], "1")
                self.assertEqual(os.environ["LAUNCHPAD_MODEL_KEY"], "outside")

    def test_format_error_does_not_expose_values(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / ".env"
            path.write_text('LAUNCHPAD_MODEL_KEY="sensitive\n', encoding="utf-8")
            with self.assertRaises(LaunchError) as error:
                load_env(path)
            self.assertNotIn("sensitive", str(error.exception))


if __name__ == "__main__":
    unittest.main()
