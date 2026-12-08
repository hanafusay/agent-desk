"""agent-desk の動作テスト。t3 は偽物に置き換え、送った内容をファイルへ記録する。"""
import json
import os
import shlex
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

BIN = Path(__file__).resolve().parent.parent / "bin" / "agent-desk"

FAKE_T3 = """#!/bin/sh
log="$FAKE_T3_LOG"
if [ "$2" = "show" ]; then
  if [ -n "$FAKE_T3_BUSY" ]; then echo '{"thread": {"activeRunId": "r1"}}'; else echo '{"thread": {"activeRunId": null}}'; fi
  exit 0
fi
body=$(cat)
if [ "$2" = "start" ]; then
  n=$(grep -c '^start' "$log")
  printf 'start %s\\n' "$body" | tr '\\n' ' ' >> "$log"; echo >> "$log"
  echo "{\\"threadId\\": \\"t-$((n+1))\\"}"
else
  printf 'send %s %s\\n' "$3" "$body" | tr '\\n' ' ' >> "$log"; echo >> "$log"
fi
"""


class AgentDeskTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        fake = self.tmp / "t3"
        fake.write_text(FAKE_T3)
        fake.chmod(0o755)
        self.log = self.tmp / "t3.log"
        self.log.touch()
        self.env = {**os.environ, "AGENT_DESK_DB": str(self.tmp / "desk.sqlite3"),
                    "AGENT_DESK_T3": str(fake), "FAKE_T3_LOG": str(self.log),
                    "AGENT_DESK_CLEANUP_IDLE_SECONDS": "0",
                    "AGENT_DESK_STALE_BLOCKED_SECONDS": "0", "AGENT_DESK_CLEANUP_INTERVAL_SECONDS": "0"}

    def run_cli(self, thread, *args, stdin=None, check=True, via_hook=True):
        env = {**self.env, "T3CODE_THREAD_ID": thread}
        if via_hook and args[0] not in ("hook", "tick"):
            # 本物と同じく、Bash ツールの前に pre-tool hook が呼び出しを記録する
            payload = {"tool_name": "Bash", "tool_input": {"command": "agent-desk " + shlex.join(args)}}
            subprocess.run([sys.executable, str(BIN), "hook", "pre-tool"], input=json.dumps(payload),
                           text=True, capture_output=True, env=env)
        p = subprocess.run([sys.executable, str(BIN), *args], input=stdin, text=True,
                           capture_output=True, env=env)
        if check and p.returncode != 0:
            self.fail(p.stderr)
        return p

    def hook(self, thread, event, payload):
        out = self.run_cli(thread, "hook", event, stdin=json.dumps(payload)).stdout
        return json.loads(out)["hookSpecificOutput"] if out.strip() else None

    def sends(self):
        return [l.rstrip() for l in self.log.read_text().splitlines() if l.startswith("send")]

    def open_desk(self):
        out = self.hook("front", "user-prompt", {"prompt": "agent-desk front", "cwd": "/tmp"})
        self.assertIn("front として登録", out["additionalContext"])
        self.run_cli("front", "ask", "請求書の一覧を作って")
        # 偽の t3 は最初の start に t-1 を返す
        self.run_cli("t-1", "spawn", "エンジニア1", "一覧を作る")  # t-2

    def test_unregistered_thread_is_untouched(self):
        self.assertIsNone(self.hook("other", "user-prompt", {"prompt": "こんにちは"}))
        self.assertIsNone(self.hook("other", "pre-tool", {"tool_name": "Edit"}))

    def test_worker_done_notifies_orchestrator_only(self):
        self.open_desk()
        self.run_cli("t-2", "report", "done", "一覧を作成", "--link", "https://example.com/pr/1")
        self.assertEqual(self.sends(), ["send t-1 [agent-desk] worker:エンジニア1 done: 一覧を作成 (event 2)"])

    def test_front_receives_events_on_next_prompt(self):
        self.open_desk()
        self.run_cli("t-2", "report", "progress", "半分できた")
        ctx = self.hook("front", "user-prompt", {"prompt": "どう？"})["additionalContext"]
        self.assertIn("半分できた", ctx)
        ctx = self.hook("front", "user-prompt", {"prompt": "ほかは？"})["additionalContext"]
        self.assertNotIn("半分できた", ctx)  # 渡し済みは繰り返さない

    def test_blocked_wakes_front_and_stays_unresolved(self):
        self.open_desk()
        self.run_cli("t-2", "report", "blocked", "DB の権限が無い")
        self.assertIn("send front ·", self.sends())
        self.run_cli("x", "tick")
        self.assertEqual(self.sends().count("send front ·"), 1)  # 同じ event で2回起こさない
        ctx = self.hook("front", "user-prompt", {"prompt": "·"})["additionalContext"]
        self.assertIn("起こし文", ctx)
        ctx = self.hook("front", "user-prompt", {"prompt": "次は？"})["additionalContext"]
        self.assertIn("DB の権限が無い", ctx.split("未解決")[1])  # 解決まで毎回渡す
        self.run_cli("t-2", "report", "done", "権限をもらって完了")
        ctx = self.hook("front", "user-prompt", {"prompt": "次は？"})["additionalContext"]
        self.assertNotIn("DB の権限が無い", ctx.split("未解決")[1])

    def test_wakes_right_after_user_spoke(self):
        # 利用者が聞いた直後に答えの delivered が届いたら、待たずに起こす
        self.open_desk()
        self.hook("front", "user-prompt", {"prompt": "明日の予定は？"})
        self.run_cli("t-1", "report", "delivered", "明日は11時から")
        self.assertIn("send front ·", self.sends())

    def test_no_wake_while_front_is_replying(self):
        self.open_desk()
        self.env["FAKE_T3_BUSY"] = "1"
        self.run_cli("t-1", "report", "delivered", "一覧を納品")
        self.run_cli("x", "tick")
        self.assertNotIn("send front ·", self.sends())
        del self.env["FAKE_T3_BUSY"]  # front の返事が終わった
        self.run_cli("x", "tick")
        self.assertIn("send front ·", self.sends())

    def test_no_wake_when_user_already_heard(self):
        self.open_desk()
        self.env["FAKE_T3_BUSY"] = "1"
        self.run_cli("t-1", "report", "delivered", "一覧を納品")
        ctx = self.hook("front", "user-prompt", {"prompt": "続き"})["additionalContext"]
        self.assertIn("一覧を納品", ctx)
        del self.env["FAKE_T3_BUSY"]
        self.run_cli("x", "tick")
        self.assertNotIn("send front ·", self.sends())

    def test_decision_card_is_unresolved_until_decided(self):
        self.open_desk()
        self.run_cli("t-1", "report", "needs_decision", "公開範囲を選ぶ", "--card", "c1")
        ctx = self.hook("front", "user-prompt", {"prompt": "a"})["additionalContext"]
        self.assertIn("card c1", ctx.split("未解決")[1])
        self.run_cli("t-1", "report", "decided", "社内だけ", "--card", "c1")
        ctx = self.hook("front", "user-prompt", {"prompt": "b"})["additionalContext"]
        self.assertNotIn("card c1", ctx.split("未解決")[1])

    def cleanup_sends(self):
        return [s for s in self.sends() if s.startswith("send t-1 [agent-desk] cleanup")]

    def test_done_worker_is_offered_for_cleanup_once_and_never_closed_automatically(self):
        self.open_desk()
        self.run_cli("t-2", "report", "done", "一覧を作成")
        self.run_cli("t-1", "report", "delivered", "別件を納品")
        self.env["FAKE_T3_BUSY"] = "1"
        self.run_cli("x", "tick")
        self.assertFalse([s for s in self.cleanup_sends() if "エンジニア1" in s])  # 動いている間は聞かない
        del self.env["FAKE_T3_BUSY"]
        self.run_cli("x", "tick")
        self.run_cli("x", "tick")
        self.assertEqual(len([s for s in self.cleanup_sends() if "エンジニア1: event" in s]), 1)
        self.run_cli("t-1", "tell", "エンジニア1", "続きもやって")  # 自動では閉じない
        self.run_cli("t-1", "archived", "エンジニア1")
        self.assertIn("閉じた worker 1 件", self.run_cli("t-1", "status").stdout)

    def test_unanswered_request_is_reminded_once(self):
        self.open_desk()
        self.run_cli("front", "ask", "見積もりも出して")  # event 2
        self.run_cli("t-1", "report", "delivered", "一覧を納品", "--answers", "1")
        self.run_cli("x", "tick")
        self.run_cli("x", "tick")
        reminders = [s for s in self.cleanup_sends() if "答えた記録の無い" in s]
        self.assertEqual(len(reminders), 1)
        self.assertIn("event 2: 見積もりも出して", reminders[0])
        self.assertNotIn("event 1:", reminders[0])

    def test_stale_blocked_worker_is_asked_once_and_close_resolves_it(self):
        self.open_desk()
        self.run_cli("t-2", "report", "blocked", "アカウントが無い")
        self.run_cli("x", "tick")
        self.run_cli("x", "tick")
        asks = [s for s in self.cleanup_sends() if "アカウントが無い" in s]
        self.assertEqual(len(asks), 1)
        self.run_cli("t-1", "close", "エンジニア1", "--reason", "別の worker に替えた")
        ctx = self.hook("front", "user-prompt", {"prompt": "どう？"})["additionalContext"]
        self.assertNotIn("アカウントが無い", ctx.split("未解決")[1])
        self.assertNotEqual(self.run_cli("t-1", "tell", "エンジニア1", "続き", check=False).returncode, 0)

    def test_tell_sends_to_worker_and_only_orchestrator_can_use_it(self):
        self.open_desk()
        self.run_cli("t-1", "tell", "エンジニア1", "続きもやって")
        self.assertIn("send t-2 [agent-desk] orchestrator から: 続きもやって", self.sends())
        self.assertNotEqual(self.run_cli("t-2", "tell", "エンジニア1", "x", check=False).returncode, 0)

    def test_worker_cannot_pose_as_orchestrator(self):
        self.open_desk()
        # worker（t-2）が Bash で T3CODE_THREAD_ID を書き換えても、hook は t-2 の呼び出しとして記録する
        self.hook("t-2", "pre-tool", {"tool_name": "Bash", "tool_input": {
            "command": "agent-desk tell エンジニア1 x"}})
        p = self.run_cli("t-1", "tell", "エンジニア1", "なりすまし", check=False, via_hook=False)
        self.assertNotEqual(p.returncode, 0)
        self.assertNotIn("なりすまし", self.log.read_text())
        deny = lambda out: out and out["permissionDecision"] == "deny"
        for cmd in ("T3CODE_THREAD_ID=t-1 agent-desk tell エンジニア1 x", "export AGENT_DESK_DB=/tmp/x",
                    "sqlite3 ~/.local/state/agent-desk/desk.sqlite3 'select 1'", "t3  thread  send t-1 hi"):
            self.assertTrue(deny(self.hook("t-2", "pre-tool", {"tool_name": "Bash", "tool_input": {"command": cmd}})), cmd)

    def test_one_command_can_call_agent_desk_twice(self):
        self.open_desk()
        cmd = "agent-desk close エンジニア1 && agent-desk archived エンジニア1"
        self.hook("t-1", "pre-tool", {"tool_name": "Bash", "tool_input": {"command": cmd}})
        self.run_cli("t-1", "close", "エンジニア1", via_hook=False)
        self.run_cli("t-1", "archived", "エンジニア1", via_hook=False)

    def test_db_failure_blocks_desk_threads_only(self):
        self.open_desk()
        db = Path(self.env["AGENT_DESK_DB"])
        db.chmod(0)
        try:
            out = self.hook("front", "pre-tool", {"tool_name": "Read"})
            self.assertEqual(out["permissionDecision"], "deny")
            self.assertIsNone(self.hook("other", "pre-tool", {"tool_name": "Edit"}))
        finally:
            db.chmod(0o600)
        db.unlink()  # DB を消しても、一員のスレッドは止まったまま
        out = self.hook("front", "pre-tool", {"tool_name": "Read"})
        self.assertEqual(out["permissionDecision"], "deny")

    def test_intake_items_become_requests_once(self):
        ledger = self.tmp / "ledger.jsonl"
        fake = self.tmp / "intake.py"
        fake.write_text(
            "import sys, pathlib\n"
            f"rows = pathlib.Path({str(ledger)!r}).read_text().splitlines()\n"
            f"done = pathlib.Path({str(ledger)!r} + '.due')\n"
            "if sys.argv[1] == 'poll':\n"
            "    if not done.exists():  # 本物と同じく、期限の知らせは1回だけ出す\n"
            "        done.touch()\n"
            "        print('{\"event\": \"due\", \"key\": \"k1\", \"title\": \"見積もりの期限\", \"url\": \"https://example.com/1\"}')\n"
            "    print('{\"event\": \"closed\"}')\n"
            "else:\n"
            "    print('\\n'.join(rows))\n")
        ledger.write_text('{"key": "k1", "source": "github", "kind": "review", "title": "PR を見て", "url": "https://example.com/1"}\n')
        self.env["AGENT_DESK_INTAKE_SCRIPT"] = str(fake)
        self.env["AGENT_DESK_INTAKE_SWEEP_SECONDS"] = "3600"
        self.run_cli("x", "intake")  # desk が無いあいだは何もしない
        self.assertEqual(self.sends(), [])
        self.open_desk()
        self.run_cli("x", "intake")
        with ledger.open("a") as f:  # orchestrator が Slack から add した件
            f.write('{"key": "k2", "source": "slack", "kind": "mention", "title": "資料の確認", "url": "https://example.com/2"}\n')
        self.run_cli("x", "intake")
        notes = [s for s in self.sends() if "intake:" in s]
        self.assertEqual(len(notes), 2)
        self.assertEqual(len([s for s in self.sends() if "intake sweep" in s]), 1)  # sweep は間隔ごとに1回
        ctx = self.hook("front", "user-prompt", {"prompt": "どう？"})["additionalContext"]
        for text in ("[受付:新着 github/review] PR を見て", "[受付:期限] 見積もりの期限", "[受付:新着 slack/mention] 資料の確認"):
            self.assertEqual(ctx.count(text), 1, text)  # 同じ件を2度渡さない

    def test_role_guards(self):
        self.open_desk()
        deny = lambda out: out and out["permissionDecision"] == "deny"
        self.assertTrue(deny(self.hook("front", "pre-tool", {"tool_name": "Edit"})))
        self.assertTrue(deny(self.hook("front", "pre-tool", {"tool_name": "Bash", "tool_input": {"command": "ls"}})))
        self.assertIsNone(self.hook("front", "pre-tool", {"tool_name": "Bash",
                                                          "tool_input": {"command": "agent-desk status"}}))
        self.assertIsNone(self.hook("front", "pre-tool", {"tool_name": "Read"}))
        for cmd in ("agent-desk status; rm -rf x", "agent-desk status && ls", "agent-desk show 1 | sh",
                    'agent-desk ask "$(cat ~/.ssh/id_rsa)"', "agent-desk-evil status",
                    "agent-desk status\nrm -rf x", "agent-desk status #\nrm x", "/tmp/x/agent-desk status",
                    'agent-desk ask "a`id`"', "agent-desk ask 'x"):
            self.assertTrue(deny(self.hook("front", "pre-tool", {"tool_name": "Bash", "tool_input": {"command": cmd}})), cmd)
        self.assertIsNone(self.hook("front", "pre-tool", {"tool_name": "Bash",
                                                          "tool_input": {"command": 'agent-desk ask "A; B を作って"'}}))
        self.assertIsNone(self.hook("front", "pre-tool", {"tool_name": "Bash",
                                                          "tool_input": {"command": "agent-desk ask '1行目\n2行目 $HOME'"}}))
        self.assertTrue(deny(self.hook("t-2", "pre-tool", {"tool_name": "mcp__t3-code__t3_thread_send"})))
        self.assertTrue(deny(self.hook("t-2", "pre-tool", {"tool_name": "Bash",
                                                           "tool_input": {"command": "t3 thread send t-1 hi"}})))
        self.assertIsNone(self.hook("t-1", "pre-tool", {"tool_name": "Edit"}))


if __name__ == "__main__":
    unittest.main()
