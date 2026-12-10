import json
from pathlib import Path
import runpy
import tempfile
import unittest


INSTALL = runpy.run_path(str(Path(__file__).resolve().parents[1] / "bin/install-antigravity-hooks"))["install"]


class AntigravityHooksTest(unittest.TestCase):
    def test_install_preserves_existing_hooks_and_is_idempotent(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "hooks.json"
            existing = {"other-hook": {"PreInvocation": [{"type": "command", "command": "echo hi"}]}}
            path.write_text(json.dumps(existing))
            self.assertTrue(INSTALL(path))
            first = path.read_bytes()
            data = json.loads(first)
            self.assertEqual(data["other-hook"], existing["other-hook"])
            spec = data["agent-desk"]
            self.assertEqual(set(spec.keys()), {"SessionStart", "PreInvocation", "PreToolUse"})
            self.assertEqual(spec["PreToolUse"][0]["matcher"], "*")
            self.assertIn("hook pre-tool --format antigravity", spec["PreToolUse"][0]["hooks"][0]["command"])
            self.assertFalse(INSTALL(path))
            self.assertEqual(path.read_bytes(), first)

    def test_invalid_json_is_not_overwritten(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "hooks.json"
            path.write_text("{invalid")
            with self.assertRaises(json.JSONDecodeError):
                INSTALL(path)
            self.assertEqual(path.read_text(), "{invalid")

    def test_new_config_dir(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config" / "hooks.json"
            self.assertTrue(INSTALL(path))
            data = json.loads(path.read_text())
            self.assertEqual(len(data["agent-desk"]), 3)
