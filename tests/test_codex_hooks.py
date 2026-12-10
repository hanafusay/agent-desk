import json
from pathlib import Path
import runpy
import tempfile
import unittest


INSTALL = runpy.run_path(str(Path(__file__).resolve().parents[1] / "bin/install-codex-hooks"))["install"]


class CodexHooksTest(unittest.TestCase):
    def test_install_preserves_existing_settings_and_is_idempotent(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "hooks.json"
            existing = {"matcher": "Bash", "hooks": [{"type": "command", "command": "existing-check"}]}
            path.write_text(json.dumps({"description": "keep", "hooks": {"PreToolUse": [existing]}}))
            self.assertTrue(INSTALL(path))
            first = path.read_bytes()
            data = json.loads(first)
            self.assertEqual(data["description"], "keep")
            self.assertEqual(data["hooks"]["PreToolUse"][0], existing)
            for event in ("PreToolUse", "SessionStart", "UserPromptSubmit"):
                self.assertNotIn("matcher", data["hooks"][event][-1])
            self.assertFalse(INSTALL(path))
            self.assertEqual(path.read_bytes(), first)

    def test_invalid_json_is_not_overwritten(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "hooks.json"
            path.write_text("{invalid")
            with self.assertRaises(json.JSONDecodeError):
                INSTALL(path)
            self.assertEqual(path.read_text(), "{invalid")

    def test_new_home(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "new" / "hooks.json"
            self.assertTrue(INSTALL(path))
            self.assertEqual(len(json.loads(path.read_text())["hooks"]), 3)
