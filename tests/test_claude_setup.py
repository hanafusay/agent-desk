"""Claude Code の導入と、front の登録の条件。"""
import json
import subprocess
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from desk_case import ROOT, DeskCase  # noqa: E402

T3_PREFIX = "[T3 Code: this message came through T3 Code's tools, not from the user typing in this chat.]\n\n"


class ClaudeSetupTest(DeskCase):
    def test_installer_adds_three_hooks_once_and_keeps_other_settings(self):
        config = self.tmp / "install"
        config.mkdir()
        (config / "settings.json").write_text(json.dumps({"model": "x"}))
        env = {**self.env, "CLAUDE_CONFIG_DIR": str(config)}
        for _ in range(2):
            subprocess.run([sys.executable, str(ROOT / "bin" / "install-claude-hooks")], env=env, check=True,
                           capture_output=True)
        data = json.loads((config / "settings.json").read_text())
        self.assertEqual(data["model"], "x")
        self.assertEqual({k: len(v) for k, v in data["hooks"].items()},
                         {"SessionStart": 1, "UserPromptSubmit": 1, "PreToolUse": 1})
        self.assertEqual(data["hooks"]["SessionStart"][0]["matcher"], "compact")

    def test_orchestrator_command_is_omitted_without_the_plugin(self):
        (Path(self.env["CLAUDE_CONFIG_DIR"]) / "plugins" / "installed_plugins.json").unlink()
        self.open_desk()
        starts = [line for line in self.log.read_text().splitlines() if line.startswith("start")]
        self.assertTrue(starts[0].startswith("start 請求書の一覧を作って"), starts)

    def test_front_is_not_registered_from_a_tool_message(self):
        out = self.hook("th-tool", "user-prompt", {"prompt": T3_PREFIX + "agent-desk front"})
        self.assertIn("登録していない", out["additionalContext"])

    def test_antigravity_tool_message_does_not_register_front(self):
        out = self.agy_hook("agy-tool", "user-prompt",
                            {"lastUserInput": T3_PREFIX + "agent-desk front", "invocationNum": 0}, thread_id="th-agy")
        self.assertIn("登録していない", json.dumps(out, ensure_ascii=False))


if __name__ == "__main__":
    unittest.main()
