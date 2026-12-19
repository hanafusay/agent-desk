"""agent-desk の動作テスト。t3 は偽物に置き換え、送った内容をファイルへ記録する。"""
import importlib.machinery
import importlib.util
import json
import os
import shlex
import sqlite3
import subprocess
import sys
import tempfile
import time
import threading
import unittest
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
BIN = ROOT / "bin" / "agent-desk"
sys.path.insert(0, str(ROOT))

from app.delivery import DeliveryService  # noqa: E402
from app.server import DecisionInboxServer  # noqa: E402
from app.store import CardStore, compute_outbound_hash  # noqa: E402

FAKE_T3 = """#!/bin/sh
log="$FAKE_T3_LOG"
if [ "$2" = "show" ]; then
  if [ -n "$FAKE_T3_SHOW_JSON" ]; then echo "$FAKE_T3_SHOW_JSON"
  elif [ -n "$FAKE_T3_BUSY" ]; then echo '{"thread": {"activeRunId": "r1"}}'
  else echo '{"thread": {"activeRunId": null}}'; fi
  exit 0
fi
body=$(cat)
if [ "$2" = "start" ]; then
  echo "$@" >> "$log.args"
  n=$(grep -c '^start' "$log")
  printf 'start %s\\n' "$body" | tr '\\n' ' ' >> "$log"; echo >> "$log"
  echo "{\\"threadId\\": \\"t-$((n+1))\\"}"
else
  printf 'send %s %s\\n' "$3" "$body" | tr '\\n' ' ' >> "$log"; echo >> "$log"
fi
"""


ALLOW = {"decision": "allow"}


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
                    "AGENT_DESK_STALE_BLOCKED_SECONDS": "0", "AGENT_DESK_CLEANUP_INTERVAL_SECONDS": "0",
                    # 本番の判断ボードに届かないよう、使わないポートを既定にする。判断のテストは start_board で差し替える
                    "DECISION_INBOX_URL": "http://127.0.0.1:9",
                    "AGENT_DESK_T3_STATE_DB": str(self.tmp / "statev2.sqlite")}
        self.board = None

    def tearDown(self):
        if self.board:
            self.board.shutdown()
            self.board.delivery.shutdown()
            self.board.server_close()

    def start_board(self):
        """一時 DB・空きポートの判断ボード。返送は偽の t3 のログに書く。"""
        env = mock.patch.dict(os.environ, {"FAKE_T3_LOG": str(self.log), "DECISION_INBOX_QUIET": "1"})
        env.start()
        self.addCleanup(env.stop)
        store = CardStore(db_path=self.tmp / "board.sqlite3")
        delivery = DeliveryService(store, grace_seconds=0, delivery_mode="live", t3_bin=str(self.tmp / "t3"))
        self.board = DecisionInboxServer(("127.0.0.1", 0), store, delivery)
        threading.Thread(target=self.board.serve_forever, daemon=True).start()
        self.env["DECISION_INBOX_URL"] = f"http://127.0.0.1:{self.board.server_address[1]}"

    def board_call(self, method, key, action=None, payload=None):
        path = "/api/cards/" + urllib.parse.quote(key, safe="") + (f"/{action}" if action else "")
        data = json.dumps(payload).encode() if payload is not None else None
        req = urllib.request.Request(self.env["DECISION_INBOX_URL"] + path, data=data, method=method,
                                     headers={"Content-Type": "application/json"} if data else {})
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            with opener.open(req, timeout=10) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            with e:
                return e.code, json.loads(e.read())

    def put_card(self, key, **overrides):
        card = {"project": "架空プロダクトA", "title": "公開範囲を選ぶ", "context": "架空の資料の公開範囲を決める。",
                "recommendation": "社内だけに公開する。", "issues": [{"question": "誰に見せるか"}],
                "options": [{"id": "internal", "label": "社内だけ", "effect": "社内だけに公開する"},
                            {"id": "public", "label": "一般公開", "effect": "誰でも見られるようにする"}],
                "reply_to": {"kind": "t3", "thread_id": "t-1"}, "created_by": "orchestrator-test"}
        card.update(overrides)
        status, res = self.board_call("PUT", key, payload=card)
        self.assertIn(status, (200, 201), res)
        return res["card"]

    def wait_state(self, key, state):
        for _ in range(100):
            card = self.board_call("GET", key)[1]["card"]
            if card["state"] == state:
                return card
            time.sleep(0.05)
        self.fail(f"{key} が {state} にならない: {card['state']}")

    def replies(self, key):
        return [s for s in self.sends() if s.startswith(f"send t-1 [decision-inbox] key={key}")]

    def decision_open(self, key="c1", **card):
        """ボードにカードを出し、orchestrator が needs_decision を書き、起こされた front が題とリンクを受け取った状態にする。"""
        self.start_board()
        self.open_desk()
        self.put_card(key, **card)
        self.run_cli("t-1", "report", "needs_decision", "公開範囲を選ぶ", "--card", key)
        return self.hook("front", "user-prompt", {"prompt": "·"})["additionalContext"]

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

    def open_desk(self, cwd="/tmp"):
        out = self.hook("front", "user-prompt", {"prompt": "agent-desk front", "cwd": str(cwd)})
        self.assertIn("front として登録", out["additionalContext"])
        self.run_cli("front", "ask", "請求書の一覧を作って")
        # 偽の t3 は最初の start に t-1 を返す
        self.run_cli("t-1", "spawn", "エンジニア1", "一覧を作る")  # t-2

    def test_orchestrator_mode_command_leads_only_the_orchestrator_start(self):
        self.open_desk()
        starts = [l for l in self.log.read_text().splitlines() if l.startswith("start")]
        self.assertTrue(starts[0].startswith("start /dev:orchestrator-mode  請求書の一覧を作って"))
        self.assertTrue(starts[1].startswith("start 一覧を作る"))

    def start_args(self):
        return Path(str(self.log) + ".args").read_text().splitlines()

    def test_worker_uses_default_model_unless_given(self):
        self.open_desk()
        self.assertIn("--provider claudeAgent --model claude-opus-5-5", self.start_args()[1])
        self.run_cli("t-1", "spawn", "調査1", "資料を読む", "--provider", "antigravity", "--model", "gemini-4-neon")
        line = self.start_args()[2]
        self.assertIn("--provider antigravity --model gemini-4-neon", line)
        self.assertNotIn("claude", line)

    def git_repo(self, name, parent=None):
        repo = (parent or self.tmp) / name
        repo.mkdir()
        for cmd in (["init", "-q"], ["remote", "add", "origin", f"git@github.com:example-org/{name}.git"],
                    ["-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q", "--allow-empty", "-m", "i"]):
            subprocess.run(["git", "-C", str(repo), *cmd], check=True)
        return repo

    def spawn(self, name, task, *args, check=True):
        return self.run_cli("t-1", "spawn", name, task, *args, check=check)

    def assert_spawn_refused(self, name, task, *args, mentions):
        p = self.spawn(name, task, *args, check=False)
        self.assertNotEqual(p.returncode, 0)
        self.assertIn(f"別のリポジトリがある: {mentions}", p.stderr)
        self.assertIn(f"worker {name} はこの desk にいない", self.run_cli("t-1", "tell", name, "続き", check=False).stderr)

    def assert_started_in(self, project):
        self.assertIn(f"--json {project} -", self.start_args()[-1])

    def test_spawn_refuses_task_for_another_repository(self):
        app_a, app_b = self.git_repo("app-a"), self.git_repo("app-b")
        self.open_desk(cwd=app_a)
        self.assert_spawn_refused("修正1", f"対象は{app_b}/src/main.py:42 を直して PR を出す",
                                  mentions=f"{app_b}/src/main.py:42")
        self.assert_spawn_refused("修正1", "https://github.com/example-org/app-b/pull/12。QA を続ける",
                                  mentions="github.com/example-org/app-b")

    def test_spawn_reads_does_not_accept_the_parent_directory_of_a_repository(self):
        app_a, app_b = self.git_repo("app-a"), self.git_repo("app-b")
        self.open_desk(cwd=app_a)
        self.assert_spawn_refused("修正1", f"{app_b}/README.md を直す", "--reads", str(self.tmp),
                                  mentions=f"{app_b}/README.md")

    def test_spawn_refuses_repository_task_from_a_non_repository_project(self):
        app_a = self.git_repo("app-a")
        self.open_desk(cwd=self.tmp)
        p = self.spawn("修正1", f"{app_a}/src/main.py を直す", check=False)
        self.assertIn("--project は Git リポジトリのパスではない", p.stderr)

    def test_spawn_accepts_task_for_its_own_repository(self):
        app_a, app_b = self.git_repo("app-a"), self.git_repo("app-b")
        self.open_desk(cwd=app_a)
        self.spawn("修正1", f"{app_a}/src/main.py を直し github.com/example-org/app-aのPR #3 を更新")
        self.assert_started_in(app_a)
        self.spawn("修正2", f"{app_b}/README.md の手順を直す", "--project", str(app_b))
        self.assert_started_in(app_b)
        worktree = self.tmp / "app-a-wt"
        subprocess.run(["git", "-C", str(app_a), "worktree", "add", "-q", str(worktree)], check=True)
        self.spawn("修正3", f"{app_a}/src/main.py を直す", "--project", str(worktree))
        self.assert_started_in(worktree)

    def test_spawn_accepts_repositories_the_worker_only_reads(self):
        app_a, app_b = self.git_repo("app-a"), self.git_repo("app-b")
        agent_config = self.git_repo(".claude")
        self.open_desk(cwd=app_a)
        self.spawn("修正1", f"Read {agent_config}/skills/x/worker.md first. {app_b}/.agents/skills/y/SKILL.md に従う")
        self.assert_started_in(app_a)
        self.spawn("修正2", f"{app_b}/docs/a.md と https://github.com/example-org/app-c/issues/1 を読んで直す",
                   "--reads", str(app_b), "--reads", "https://github.com/example-org/app-c")
        self.assert_started_in(app_a)
        for i, mention in enumerate((f"{agent_config}の設定", f"{agent_config}: 設定", f"{app_b}/.claudeの設定")):
            with self.subTest(mention=mention):
                self.spawn(f"設定{i}", f"{mention} を読む")
                self.assert_started_in(app_a)
        self.spawn("修正3", "画像 https://github.com/user-attachments/assets/abc を PR に付ける")
        self.assert_started_in(app_a)

    def test_spawn_refuses_paths_under_dot_directories_that_are_not_agent_config(self):
        app_a, app_b = self.git_repo("app-a"), self.git_repo("app-b")
        self.open_desk(cwd=app_a)
        refused = [f"{app_b}/.gitignore", f"{app_b}/.github/workflows/ci.yml", f"{app_a}/../app-b/src/main.py"]
        for parent in (self.tmp / ".t3/worktrees", app_b / ".claude/worktrees"):
            worktree = parent / "fix"
            subprocess.run(["git", "-C", str(app_b), "worktree", "add", "-q", "-b", parent.parent.name.strip("."),
                            str(worktree)], check=True)
            refused += [f"{worktree}/src/main.py", f"{worktree}の変更"]
        for path in refused:
            with self.subTest(path=path):
                self.assert_spawn_refused("修正1", f"{path} を直す", mentions=path)
        self.spawn("修正1", f"{worktree}/.claude/skills/x/SKILL.md に従う")
        self.assert_started_in(app_a)

    def test_spawn_refuses_a_repository_root_followed_by_text(self):
        app_a, app_b = self.git_repo("app-a"), self.git_repo("app-b")
        self.open_desk(cwd=app_a)
        for mention in (f"{app_b}のREADME", f"{app_b}:", f"{app_b}.", f"{app_b}の{'説明' * 100}"):
            with self.subTest(mention=mention):
                self.assert_spawn_refused("修正1", f"{mention} を直す", mentions=mention)

    def test_spawn_accepts_relative_project_and_reads(self):
        app_a, app_b = self.git_repo("app-a"), self.git_repo("app-b")
        self.open_desk(cwd=app_a)
        relative_a, relative_b = os.path.relpath(app_a), os.path.relpath(app_b)
        self.spawn("修正1", f"{app_a}/x を直す。{app_b}/y は読むだけ", "--project", relative_a, "--reads", relative_b)
        self.assert_started_in(relative_a)

    def test_spawn_tells_which_reads_is_not_a_repository(self):
        app_a, app_b = self.git_repo("app-a"), self.git_repo("app-b")
        self.open_desk(cwd=app_a)
        p = self.spawn("修正1", f"{app_b}/y を読む", "--reads", "no-such-dir", check=False)
        self.assertIn("--reads no-such-dir はリポジトリのパスでも URL でもない", p.stderr)

    def test_spawn_does_not_take_a_project_id_for_the_current_directory(self):
        app_a = self.git_repo("app-a")
        self.open_desk(cwd=app_a)
        p = self.spawn("修正1", f"{app_a}/x を直す", "--project", "proj-123", check=False)
        self.assertIn("--project proj-123（--project は Git リポジトリのパスではない）", p.stderr)

    def test_spawn_ignores_github_com_inside_a_path_and_advisories(self):
        app_a = self.git_repo("app-a")
        self.open_desk(cwd=app_a)
        self.spawn("修正1", f"{self.tmp}/src/github.com/example-org/app-c/a.go と "
                   "https://github.com/advisories/GHSA-abcd-1234-abcd を読む")
        self.assert_started_in(app_a)

    def test_model_alone_keeps_default_provider(self):
        self.open_desk()
        self.run_cli("t-1", "spawn", "調査1", "資料を読む", "--model", "claude-sonnet-5-5")
        self.assertIn("--provider claudeAgent --model claude-sonnet-5-5", self.start_args()[2])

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
        self.start_board()
        self.open_desk()
        self.put_card("c1")
        self.run_cli("t-1", "report", "needs_decision", "公開範囲を選ぶ", "--card", "c1")
        ctx = self.hook("front", "user-prompt", {"prompt": "a"})["additionalContext"]
        self.assertIn("card c1", ctx.split("未解決")[1])
        self.run_cli("t-1", "report", "decided", "社内だけ", "--card", "c1")
        ctx = self.hook("front", "user-prompt", {"prompt": "b"})["additionalContext"]
        self.assertNotIn("card c1", ctx.split("未解決")[1])

    def test_needs_decision_wakes_front_with_title_and_board_link_only(self):
        outbound = [{"channel": "Slack", "to": "#架空チャンネル", "body": "1行目の本文。\n2行目の本文。"}]
        ctx = self.decision_open(outbound=outbound, deadline="2026-12-10")
        self.assertIn("send front ·", self.sends())
        for text in ("公開範囲を選ぶ（card c1）", "送信: Slack / 送り先 #架空チャンネル",
                     "判断ボード: " + self.env["DECISION_INBOX_URL"].rstrip("/") + "/", "agent-desk decide"):
            self.assertIn(text, ctx)
        for text in ("架空の資料の公開範囲を決める。", "社内だけに公開する。", "論点1: 誰に見せるか",
                     "internal: 社内だけ", "public: 一般公開", "1行目の本文。", "スマホで開く"):
            self.assertNotIn(text, ctx)  # カードの中身は判断ボードだけで読む
        ctx = self.hook("front", "user-prompt", {"prompt": "どう？"})["additionalContext"]
        self.assertNotIn("判断ボード: ", ctx)  # 題とリンクは1回だけ渡す
        self.assertIn("card c1", ctx.split("未解決")[1])  # 未解決には残る

    def test_card_notice_uses_public_url_as_the_only_link(self):
        png = self.tmp / "画面.png"
        png.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 64)
        self.env["DECISION_INBOX_PUBLIC_URL"] = "https://board.example.ts.net:18780/"
        ctx = self.decision_open(media=[{"path": str(png), "caption": "変更後の画面"}])
        self.assertIn("判断ボード: https://board.example.ts.net:18780/", ctx)
        self.assertEqual(ctx.count("判断ボード: http"), 1)  # PC とスマホでリンクを分けない
        self.assertNotIn(self.env["DECISION_INBOX_URL"], ctx)
        self.assertNotIn("変更後の画面", ctx)
        self.assertNotIn("![", ctx)

    def test_fingerprint_of_card_without_media_is_unchanged(self):
        """画像・動画を足す前に渡したカードを、更新後に書き換え扱いにしない。"""
        loader = importlib.machinery.SourceFileLoader("agent_desk_cli", str(BIN))
        cli = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
        loader.exec_module(cli)
        old = {"title": "t", "context": "c", "options": [], "outbound": []}
        self.assertEqual(cli.card_snapshot(old), cli.card_snapshot({**old, "media": []}))
        self.assertNotEqual(cli.card_snapshot(old), cli.card_snapshot({**old, "media": [{"id": "x"}]}))

    def test_needs_decision_requires_open_card(self):
        self.start_board()
        self.open_desk()
        self.assertNotEqual(self.run_cli("t-1", "report", "needs_decision", "x", check=False).returncode, 0)
        p = self.run_cli("t-1", "report", "needs_decision", "x", "--card", "none", check=False)
        self.assertIn("カード none が無い", p.stderr)
        self.put_card("w1", owner="agent", next_action="様子を見る")
        p = self.run_cli("t-1", "report", "needs_decision", "x", "--card", "w1", check=False)
        self.assertIn("判断待ちではない", p.stderr)
        self.put_card("x1", reply_to={"kind": "t3", "thread_id": "other-desk-orchestrator"})
        p = self.run_cli("t-1", "report", "needs_decision", "x", "--card", "x1", check=False)
        self.assertIn("返送先がこの desk の orchestrator ではない", p.stderr)  # 他の desk のカードは付けられない
        self.assertNotIn("send front ·", self.sends())  # 記録も起こしもしない

    def test_decide_is_refused_in_the_wake_turn(self):
        self.decision_open()
        p = self.run_cli("front", "decide", "c1", "internal", check=False)
        self.assertIn("利用者の発言がまだ無い", p.stderr)
        self.assertEqual(self.board_call("GET", "c1")[1]["card"]["state"], "open")

    def test_decide_after_user_answer_delivers_once(self):
        self.decision_open()
        self.hook("front", "user-prompt", {"prompt": "社内だけで"})
        out = self.run_cli("front", "decide", "c1", "internal", "--note", "社内だけで").stdout
        self.assertIn("「社内だけ」で決定した", out)
        card = self.wait_state("c1", "delivered")
        self.assertEqual(card["decision_note"], "社内だけで")
        self.assertEqual(len(self.replies("c1")), 1)

    def test_changed_outbound_is_refused_until_shown_again(self):
        outbound = [{"channel": "Slack", "to": "#架空チャンネル", "body": "最初の本文。"}]
        self.decision_open(outbound=outbound)
        changed = [{"channel": "Slack", "to": "#架空チャンネル", "body": "書き換えた本文。"}]
        self.put_card("c1", outbound=changed)
        self.hook("front", "user-prompt", {"prompt": "それで送って"})
        p = self.run_cli("front", "decide", "c1", "internal", check=False)
        self.assertIn("書き換えられた", p.stderr)
        self.assertIn("判断ボード: " + self.env["DECISION_INBOX_URL"].rstrip("/") + "/", p.stderr)  # 判断ボードで読み直してもらう
        self.assertNotIn("書き換えた本文。", p.stderr)
        self.assertEqual(self.board_call("GET", "c1")[1]["card"]["state"], "open")
        p = self.run_cli("front", "decide", "c1", "internal", check=False)
        self.assertIn("利用者の発言がまだ無い", p.stderr)  # 書き換えを知らせた後の返事が要る
        self.hook("front", "user-prompt", {"prompt": "新しい本文で送って"})
        self.run_cli("front", "decide", "c1", "internal")
        self.assertEqual(self.wait_state("c1", "delivered")["outbound_hash"], compute_outbound_hash(changed))

    def test_changed_context_without_outbound_is_refused(self):
        self.decision_open()
        self.put_card("c1", context="公開範囲の前提が変わった。")
        self.hook("front", "user-prompt", {"prompt": "社内だけで"})
        p = self.run_cli("front", "decide", "c1", "internal", check=False)
        self.assertIn("書き換えられた", p.stderr)
        self.assertNotIn("公開範囲の前提が変わった。", p.stderr)
        self.assertEqual(self.board_call("GET", "c1")[1]["card"]["state"], "open")

    def test_decide_refuses_card_whose_reply_to_was_changed(self):
        self.decision_open()
        self.put_card("c1", reply_to={"kind": "t3", "thread_id": "other-desk-orchestrator"})
        self.hook("front", "user-prompt", {"prompt": "社内だけで"})
        p = self.run_cli("front", "decide", "c1", "internal", check=False)
        self.assertIn("返送先がこの desk の orchestrator ではない", p.stderr)  # 渡した後に返送先を差し替えても決定させない
        self.assertEqual(self.board_call("GET", "c1")[1]["card"]["state"], "open")

    def test_board_first_then_conversation(self):
        self.decision_open()
        self.assertEqual(self.board_call("POST", "c1", "decide", {"option": "public"})[0], 200)
        self.wait_state("c1", "delivered")
        self.hook("front", "user-prompt", {"prompt": "社内だけで"})
        p = self.run_cli("front", "decide", "c1", "internal", check=False)
        self.assertIn("判断ボードで「一般公開」と回答済み", p.stderr)
        self.assertEqual(len(self.replies("c1")), 1)

    def test_conversation_first_then_board(self):
        self.decision_open()
        self.hook("front", "user-prompt", {"prompt": "社内だけで"})
        self.run_cli("front", "decide", "c1", "internal")
        self.wait_state("c1", "delivered")
        self.assertEqual(self.board_call("POST", "c1", "decide", {"option": "public"})[0], 409)
        self.assertEqual(len(self.replies("c1")), 1)

    def test_only_front_decides_cards_of_its_desk(self):
        self.decision_open()
        self.hook("front", "user-prompt", {"prompt": "社内だけで"})
        for thread in ("t-1", "t-2"):
            p = self.run_cli(thread, "decide", "c1", "internal", check=False)
            self.assertIn("front だけ", p.stderr)
        self.put_card("other")  # この desk の needs_decision に載っていないカード
        p = self.run_cli("front", "decide", "other", "internal", check=False)
        self.assertIn("判断待ちに無い", p.stderr)
        self.assertEqual(self.board_call("GET", "other")[1]["card"]["state"], "open")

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
        asks = [s for s in self.cleanup_sends() if "エンジニア1: event" in s]
        self.assertEqual(len(asks), 1)
        self.assertIn("(t-2)", asks[0])
        self.assertIn("t3_thread_organize（action settle）", asks[0])
        self.assertIn("`agent-desk settled <名前>...`", asks[0])
        self.assertNotIn("action archive", asks[0])
        self.run_cli("t-1", "tell", "エンジニア1", "続きもやって")  # 自動では閉じない
        self.run_cli("t-1", "settled", "エンジニア1")
        self.assertIn("閉じた worker 1 件", self.run_cli("t-1", "status").stdout)

    def test_close_and_cleanup_guide_settle_and_keep_archived_alias(self):
        self.open_desk()
        self.run_cli("t-1", "spawn", "調査1", "資料を読む")  # t-3
        role_out = self.run_cli("t-1", "role").stdout
        self.assertIn("action `settle`", role_out)
        self.assertIn("`agent-desk settled <名前>`", role_out)
        self.assertNotIn("archive", role_out)

        close_out = self.run_cli("t-1", "close", "エンジニア1", "--reason", "完了").stdout
        self.assertIn("t3_thread_organize（action settle）", close_out)
        self.assertIn("`agent-desk settled エンジニア1`", close_out)
        self.assertNotIn("action archive", close_out)

        self.env["AGENT_DESK_CLEANUP_RESEND_SECONDS"] = "0"
        self.run_cli("x", "tick")
        reminds = [s for s in self.cleanup_sends() if "閉じたがスレッドが残っている worker" in s]
        self.assertEqual(len(reminds), 1)
        self.assertIn("t3_thread_organize（action settle）", reminds[0])
        self.assertIn("`agent-desk settled <名前>...`", reminds[0])
        self.assertIn("エンジニア1: t-2", reminds[0])
        self.assertNotIn("action archive", reminds[0])

        self.run_cli("t-1", "settled", "エンジニア1")
        self.run_cli("x", "tick")
        reminds_after = [s for s in self.cleanup_sends() if "エンジニア1: t-2" in s]
        self.assertEqual(len(reminds_after), 1)

        # 旧名 archived も互換エイリアスとして受け付け、未 settle 通知から外れる
        self.run_cli("t-1", "close", "調査1", "--reason", "完了")
        self.run_cli("t-1", "archived", "調査1")
        self.run_cli("x", "tick")
        self.assertEqual([s for s in self.cleanup_sends() if "調査1: t-3" in s], [])

    def test_done_worker_cleanup_resends_after_interval_including_migrated_rows(self):
        self.open_desk()
        self.run_cli("t-2", "report", "done", "一覧を作成")
        self.run_cli("x", "tick")
        self.assertEqual(len([s for s in self.cleanup_sends() if "エンジニア1: event" in s]), 1)
        # 再送間隔（既定6時間）の経過前は重ねて送らない
        self.run_cli("x", "tick")
        self.assertEqual(len([s for s in self.cleanup_sends() if "エンジニア1: event" in s]), 1)
        # 再送間隔が過ぎたら知らせ直す（自動では閉じない）
        self.env["AGENT_DESK_CLEANUP_RESEND_SECONDS"] = "0"
        self.run_cli("x", "tick")
        self.assertEqual(len([s for s in self.cleanup_sends() if "エンジニア1: event" in s]), 2)
        # 移行前の既存行（stale_asked_event_id はあるが stale_asked_at が NULL）も経過後に知らせ直す
        conn = sqlite3.connect(self.env["AGENT_DESK_DB"])
        conn.execute("UPDATE sessions SET stale_asked_at=NULL WHERE thread_id='t-2'")
        conn.commit()
        conn.close()
        self.run_cli("x", "tick")
        self.assertEqual(len([s for s in self.cleanup_sends() if "エンジニア1: event" in s]), 3)

    def test_silent_failed_or_stopped_worker_is_reported_by_cleanup(self):
        self.open_desk()
        # 0 events のまま T3 スレッドが failed で止まった worker を拾う
        self.env["FAKE_T3_SHOW_JSON"] = json.dumps(
            {"thread": {"activeRunId": None, "status": "failed", "updatedAt": "2026-12-08T00:00:00Z"}})
        self.run_cli("x", "tick")
        self.run_cli("x", "tick")
        asks = [s for s in self.cleanup_sends() if "report なし（T3: failed） (t-2)" in s]
        self.assertEqual(len(asks), 1)
        # progress のまま completed で止まった worker も拾う（実行中は拾わない）
        self.run_cli("t-2", "report", "progress", "調査中")
        self.env["FAKE_T3_SHOW_JSON"] = json.dumps(
            {"thread": {"activeRunId": "r2", "status": "running", "updatedAt": "2026-12-08T00:00:00Z"}})
        self.run_cli("x", "tick")
        self.assertEqual(len([s for s in self.cleanup_sends() if "progress のまま停止" in s]), 0)
        self.env["FAKE_T3_SHOW_JSON"] = json.dumps(
            {"thread": {"activeRunId": None, "status": "completed", "updatedAt": "2026-12-08T00:00:00Z"}})
        self.run_cli("x", "tick")
        prog_asks = [s for s in self.cleanup_sends() if "progress のまま停止（T3: completed）: 調査中 (t-2)" in s]
        self.assertEqual(len(prog_asks), 1)

    def test_blocked_worker_is_not_flagged_while_busy(self):
        self.open_desk()
        self.run_cli("t-2", "report", "blocked", "確認待ち")
        self.env["FAKE_T3_BUSY"] = "1"
        self.run_cli("x", "tick")
        self.assertEqual(len([s for s in self.cleanup_sends() if "確認待ち" in s]), 0)
        del self.env["FAKE_T3_BUSY"]
        self.run_cli("x", "tick")
        self.assertEqual(len([s for s in self.cleanup_sends() if "確認待ち" in s]), 1)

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
                    "sqlite3 ~/.local/state/agent-desk/desk.sqlite3 'select 1'",
                    "sqlite3 ~/.t3/userdata/statev2.sqlite 'select 1'", "t3  thread  send t-1 hi"):
            self.assertTrue(deny(self.hook("t-2", "pre-tool", {"tool_name": "Bash", "tool_input": {"command": cmd}})), cmd)

    def test_one_command_can_call_agent_desk_twice(self):
        self.open_desk()
        cmd = "agent-desk close エンジニア1 && agent-desk settled エンジニア1"
        self.hook("t-1", "pre-tool", {"tool_name": "Bash", "tool_input": {"command": cmd}})
        self.run_cli("t-1", "close", "エンジニア1", via_hook=False)
        self.run_cli("t-1", "settled", "エンジニア1", via_hook=False)

    def codex_hook(self, native_id, event, payload):
        env = {k: v for k, v in self.env.items() if k != "T3CODE_THREAD_ID"}
        p = subprocess.run([sys.executable, str(BIN), "hook", event], text=True, capture_output=True, env=env,
                           input=json.dumps({**payload, "session_id": native_id}))
        self.assertEqual(p.returncode, 0, p.stderr)
        return json.loads(p.stdout)["hookSpecificOutput"] if p.stdout.strip() else None

    def map_codex_threads(self, mapping, provider="codex"):
        conn = sqlite3.connect(self.env["AGENT_DESK_T3_STATE_DB"])
        conn.execute("CREATE TABLE IF NOT EXISTS orchestration_v2_projection_provider_threads (provider_thread_id TEXT PRIMARY KEY,"
                     " thread_id TEXT, provider TEXT NOT NULL, updated_at TEXT NOT NULL, payload_json TEXT NOT NULL)")
        conn.executemany("INSERT INTO orchestration_v2_projection_provider_threads VALUES(?,?,?,?,?)",
                         [(f"pt-{provider}-{native}", thread, provider, "2026-12-10T00:00:00Z",
                           json.dumps({"nativeThreadRef": {"driver": provider, "nativeId": native}}))
                          for native, thread in mapping.items()])
        conn.commit()
        conn.close()

    def agy_hook(self, native_id, event, payload, thread_id=None):
        env = {k: v for k, v in self.env.items() if k != "T3CODE_THREAD_ID"}
        if thread_id is not None:
            env["T3CODE_THREAD_ID"] = thread_id
        p = subprocess.run([sys.executable, str(BIN), "hook", event, "--format", "antigravity"],
                           text=True, capture_output=True, env=env,
                           input=json.dumps({**payload, "conversationId": native_id}))
        self.assertEqual(p.returncode, 0, p.stderr)
        return json.loads(p.stdout)

    def test_antigravity_hooks_find_the_thread_from_conversation_id(self):
        self.map_codex_threads({"agy-front": "front", "agy-orch": "t-1"}, provider="antigravity")
        wrapped = ("<USER_REQUEST><t3_code_instructions>rules</t3_code_instructions>\n"
                   "<user_request>\nagent-desk front\n</user_request><runtime_info>info</runtime_info></USER_REQUEST>")
        out = self.agy_hook("agy-front", "user-prompt",
                            {"lastUserInput": wrapped, "invocationNum": 0, "cwd": "/tmp"})
        self.assertIn("front として登録", out["injectSteps"][0]["systemMessage"]["systemMessage"])
        # 同じターンの2回目以降のモデル呼び出しでは再注入しない
        self.assertEqual(self.agy_hook("agy-front", "user-prompt",
                                       {"lastUserInput": wrapped, "invocationNum": 1}), {})
        self.assertEqual(self.agy_hook("agy-front", "pre-tool",
                                       {"toolCall": {"name": "edit_file", "args": {}}})["decision"], "deny")
        self.assertEqual(self.agy_hook("agy-front", "pre-tool",
                                       {"toolCall": {"name": "run_command",
                                                     "args": {"CommandLine": "agent-desk ask 一覧を作って"}}}), ALLOW)
        self.run_cli("front", "ask", "一覧を作って", via_hook=False)
        self.run_cli("t-1", "spawn", "エンジニア1", "一覧を作る")
        sess_out = self.agy_hook("agy-orch", "session-start", {})
        self.assertIn("役割: orchestrator", sess_out["injectSteps"][0]["systemMessage"]["systemMessage"])
        self.assertEqual(self.agy_hook("agy-orch", "pre-tool",
                                       {"toolCall": {"name": "run_command",
                                                     "args": {"CommandLine": "agent-desk close エンジニア1 --reason '終わった'"}}}), ALLOW)
        self.run_cli("t-1", "close", "エンジニア1", "--reason", "終わった", via_hook=False)
        self.assertEqual(self.agy_hook("agy-other", "pre-tool",
                                       {"toolCall": {"name": "edit_file", "args": {}}}), ALLOW)

    def test_antigravity_role_guards(self):
        self.open_desk()
        self.map_codex_threads({"agy-front": "front", "agy-orch": "t-1", "agy-worker": "t-2"}, provider="antigravity")
        front_blocked = [
            {"name": "edit_file", "args": {}},
            {"name": "write_file", "args": {}},
            {"name": "invoke_subagent", "args": {}},
            {"name": "call_mcp_tool", "args": {"ServerName": "t3-code", "ToolName": "delegate_task", "Arguments": {}}},
            {"name": "call_mcp_tool", "args": {"ServerName": "t3-code", "ToolName": "tool_call",
                                               "Arguments": {"name": "t3_thread_send", "arguments": {}}}},
            {"name": "run_command", "args": {"CommandLine": "ls"}},
        ]
        for tc in front_blocked:
            self.assertEqual(self.agy_hook("agy-front", "pre-tool", {"toolCall": tc})["decision"], "deny", tc)
        self.assertEqual(self.agy_hook("agy-front", "pre-tool",
                                       {"toolCall": {"name": "run_command",
                                                     "args": {"CommandLine": "agent-desk status"}}}), ALLOW)
        for name in ("t3_thread_send", "t3_thread_launch", "create_threads"):
            tc = {"name": "call_mcp_tool", "args": {"ServerName": "t3-code", "ToolName": "tool_call",
                                                    "Arguments": {"name": name, "arguments": {}}}}
            self.assertEqual(self.agy_hook("agy-worker", "pre-tool", {"toolCall": tc})["decision"], "deny", name)
        self.assertEqual(self.agy_hook("agy-worker", "pre-tool",
                                       {"toolCall": {"name": "edit_file", "args": {}}}), ALLOW)
        self.assertEqual(self.agy_hook("agy-orch", "pre-tool",
                                       {"toolCall": {"name": "edit_file", "args": {}}}), ALLOW)

    def test_antigravity_desk_thread_is_blocked_when_t3_state_is_unreadable(self):
        self.map_codex_threads({"agy-front": "front"}, provider="antigravity")
        self.agy_hook("agy-front", "user-prompt", {"lastUserInput": "agent-desk front", "invocationNum": 0, "cwd": "/tmp"})
        self.agy_hook("agy-front", "pre-tool", {"toolCall": {"name": "read_file", "args": {}}})
        Path(self.env["AGENT_DESK_T3_STATE_DB"]).unlink()
        self.assertEqual(self.agy_hook("agy-front", "pre-tool",
                                       {"toolCall": {"name": "read_file", "args": {}}})["decision"], "deny")
        self.assertEqual(self.agy_hook("agy-other", "pre-tool",
                                       {"toolCall": {"name": "edit_file", "args": {}}}), ALLOW)

    def test_antigravity_pre_tool_always_returns_a_decision(self):
        # Antigravity は decision の無い出力（{} や空）をツールの拒否として扱うため、許可も明示する
        self.open_desk()
        self.map_codex_threads({"agy-front": "front", "agy-worker": "t-2"}, provider="antigravity")
        status = {"toolCall": {"name": "run_command", "args": {"CommandLine": "agent-desk status"}}}
        for native_id in ("agy-front", "agy-worker", "agy-other"):
            self.assertEqual(self.agy_hook(native_id, "pre-tool", status), ALLOW, native_id)
        # Claude Code の形式では、許可のときに何も出さない
        self.assertIsNone(self.hook("t-2", "pre-tool", {"tool_name": "Bash",
                                                         "tool_input": {"command": "agent-desk status"}}))

    def test_codex_hooks_find_the_thread_from_session_id(self):
        self.map_codex_threads({"codex-front": "front", "codex-orch": "t-1"})
        out = self.codex_hook("codex-front", "user-prompt", {"prompt": "agent-desk front", "cwd": "/tmp"})
        self.assertIn("front として登録", out["additionalContext"])
        self.assertEqual(self.codex_hook("codex-front", "pre-tool", {"tool_name": "Edit"})["permissionDecision"],
                         "deny")
        self.codex_hook("codex-front", "pre-tool", {"tool_name": "Bash",
                                                     "tool_input": {"command": "agent-desk ask 一覧を作って"}})
        self.run_cli("front", "ask", "一覧を作って", via_hook=False)
        self.run_cli("t-1", "spawn", "エンジニア1", "一覧を作る")
        self.assertIn("役割: orchestrator", self.codex_hook("codex-orch", "session-start", {})["additionalContext"])
        self.codex_hook("codex-orch", "pre-tool", {"tool_name": "Bash", "tool_input": {
            "command": "agent-desk close エンジニア1 --reason '終わった'"}})
        self.run_cli("t-1", "close", "エンジニア1", "--reason", "終わった", via_hook=False)
        self.assertIsNone(self.codex_hook("codex-other", "pre-tool", {"tool_name": "Edit"}))

    def test_desk_threads_cannot_run_hooks_from_bash(self):
        self.open_desk()
        for thread in ("front", "t-1", "t-2"):
            out = self.hook(thread, "pre-tool", {"tool_name": "Bash", "tool_input": {
                "command": "echo {} | agent-desk hook pre-tool"}})
            self.assertEqual(out["permissionDecision"], "deny", thread)

    def test_codex_desk_thread_is_blocked_when_t3_state_is_unreadable(self):
        self.map_codex_threads({"codex-front": "front"})
        self.codex_hook("codex-front", "user-prompt", {"prompt": "agent-desk front", "cwd": "/tmp"})
        self.codex_hook("codex-front", "pre-tool", {"tool_name": "Read"})
        Path(self.env["AGENT_DESK_T3_STATE_DB"]).unlink()
        self.assertEqual(self.codex_hook("codex-front", "pre-tool", {"tool_name": "Read"})["permissionDecision"],
                         "deny")
        self.assertIsNone(self.codex_hook("codex-other", "pre-tool", {"tool_name": "Edit"}))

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

    def test_intake_requires_env_var_while_other_commands_work(self):
        self.env.pop("AGENT_DESK_INTAKE_SCRIPT", None)
        p = self.run_cli("x", "intake", check=False)
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("AGENT_DESK_INTAKE_SCRIPT", p.stderr)
        self.assertIn("受付", p.stderr)
        # 未設定でも他のコマンドは普通に動く
        self.open_desk()
        self.run_cli("t-2", "report", "progress", "作業中")
        self.assertIn("作業中", self.run_cli("t-1", "status").stdout)
        self.run_cli("x", "tick")
        # 空白だけの場合も未設定と同じ扱い
        self.env["AGENT_DESK_INTAKE_SCRIPT"] = "   "
        p = self.run_cli("x", "intake", check=False)
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("AGENT_DESK_INTAKE_SCRIPT", p.stderr)
        self.assertEqual([s for s in self.sends() if "intake" in s], [])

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

    def test_codex_role_guards(self):
        self.open_desk()
        for tool in ("apply_patch", "spawn_agent", "collaborationspawn_agent", "mcp__t3_code__delegate_task",
                     "mcp__t3_code_direct__delegate_task", "mcp__t3_code__t3_thread_send"):
            self.assertEqual(self.hook("front", "pre-tool", {"tool_name": tool})["permissionDecision"], "deny")
        for tool in ("mcp__t3_code__t3_thread_send", "mcp__t3_code__t3_thread_launch"):
            self.assertEqual(self.hook("t-2", "pre-tool", {"tool_name": tool})["permissionDecision"], "deny")
        self.assertIsNone(self.hook("t-2", "pre-tool", {"tool_name": "apply_patch"}))
        # Codex の exec_command は hook に Bash / command 形式で届く。
        self.hook("front", "pre-tool", {"tool_name": "Bash", "tool_input": {"command": "agent-desk status"}})
        self.run_cli("front", "status", via_hook=False)
        self.assertNotEqual(self.run_cli("front", "status", via_hook=False, check=False).returncode, 0)

    def test_goal_stays_in_front_and_orchestrator_context_until_completed(self):
        self.start_board()
        self.open_desk()
        self.put_card("c1")
        self.run_cli("t-1", "goal", "put", "g1", "架空の資料を公開できる状態にする",
                     "--description", "達成の条件: 公開を確かめたとき", "--deadline", "2026-12-11")
        self.run_cli("t-1", "goal", "link", "g1", "c1")
        self.run_cli("t-1", "goal", "progress", "g1", "公開範囲を利用者に聞いた。返事待ち")
        self.board_call("POST", "c1", "withdraw")  # カードを閉じてもゴールは開いたまま
        for _ in range(2):  # 渡し済みの events と違い、毎ターン渡す
            ctx = self.hook("front", "user-prompt", {"prompt": "どう？"})["additionalContext"]
            self.assertIn("架空の資料を公開できる状態にする（期限 2026-12-11）", ctx)
            self.assertIn("公開範囲を利用者に聞いた。返事待ち [goal g1]", ctx)
        orch = self.hook("t-1", "user-prompt", {"prompt": "[agent-desk] worker:エンジニア1 done"})["additionalContext"]
        self.assertIn("[goal g1]", orch)
        worker = self.hook("t-2", "user-prompt", {"prompt": "続けて"})["additionalContext"]
        self.assertNotIn("[goal g1]", worker)
        listed = self.run_cli("front", "goal", "list").stdout
        self.assertIn("card c1 (withdrawn): 公開範囲を選ぶ", listed)
        self.run_cli("t-1", "goal", "complete", "g1", "--reason", "利用者が「終わった」と言った")
        ctx = self.hook("front", "user-prompt", {"prompt": "ほかは？"})["additionalContext"]
        self.assertNotIn("[goal g1]", ctx)

    def test_handover_moves_front_and_keeps_desk_records(self):
        self.decision_open("c1")  # 旧 front はカード c1 を受け取り済み
        self.run_cli("t-1", "goal", "put", "g1", "架空の資料を公開できる状態にする")
        self.run_cli("t-2", "report", "done", "一覧を作った")  # 旧 front が未読のまま引き継ぐ
        members = self.tmp / "members"
        self.assertTrue((members / "front").exists())
        for thread, target in (("t-2", "front-2"), ("front", "front-2")):  # orchestrator だけが使える
            self.assertNotEqual(self.run_cli(thread, "handover", target, check=False).returncode, 0)
        self.assertIn("登録されている", self.run_cli("t-1", "handover", "t-2", check=False).stderr)
        dry = self.run_cli("t-1", "handover", "front-2", "--dry-run").stdout
        self.assertIn("登録は変えていない", dry)
        self.assertIn("未読の events 1 件、判断待ちのカード 1 件", dry)
        self.assertIn("front: front", self.run_cli("t-1", "status").stdout)
        self.assertTrue((members / "front").exists())
        out = self.run_cli("t-1", "handover", "front-2").stdout
        self.assertIn("front から front-2 へ引き継いだ", out)

        self.assertIsNone(self.hook("front", "user-prompt", {"prompt": "どう？"}))
        self.assertFalse((members / "front").exists())  # 旧 front のツールを止めない
        self.assertTrue((members / "front-2").exists())
        first = self.hook("front-2", "user-prompt", {"prompt": "続きを頼む"})["additionalContext"]
        self.assertIn("# agent-desk: front", first)
        self.assertIn("引き継いだ", first)
        self.assertIn("一覧を作った", first)  # 未読の event
        self.assertIn("公開範囲を選ぶ", first)  # 旧 front へ渡し済みのカードも渡し直す
        self.assertIn("[goal g1]", first)
        second = self.hook("front-2", "user-prompt", {"prompt": "ほかは？"})["additionalContext"]
        self.assertNotIn("# agent-desk: front", second)
        self.assertIn("判断待ちのカードの題と判断ボードのリンク", first)
        self.assertNotIn("判断待ちのカードの題と判断ボードのリンク", second)  # 渡し直すのは最初の1回だけ

        status = self.run_cli("front-2", "status").stdout
        self.assertIn("front: front-2", status)
        self.assertIn("worker エンジニア1: t-2", status)
        self.assertIn("orchestrator: t-1", status)
        self.run_cli("front-2", "ask", "次の依頼")
        self.assertNotEqual(self.run_cli("front", "ask", "古い front から", check=False).returncode, 0)
        self.run_cli("t-2", "report", "blocked", "権限が無い")
        self.assertTrue(any(s.startswith("send front-2 ·") for s in self.sends()), self.sends())

    def test_goal_put_sets_reply_to_and_cancel_and_move_work(self):
        self.start_board()
        self.open_desk()
        self.put_card("c1")
        self.run_cli("t-1", "goal", "put", "g1", "架空の目的1")
        self.run_cli("t-1", "goal", "put", "g2", "架空の目的2")
        goal = self.board.goals.get("g1")
        self.assertEqual(goal["reply_to"], {"kind": "t3", "thread_id": "t-1"})  # 判断ボードの閉じる依頼の返送先
        self.run_cli("t-1", "goal", "link", "g1", "c1")
        p = self.run_cli("t-1", "goal", "link", "g2", "c1", check=False)
        self.assertIn("move", p.stderr)
        self.run_cli("t-1", "goal", "link", "g2", "c1", "--move")
        self.run_cli("t-1", "goal", "cancel", "g1", "--reason", "利用者が「やめた」と言った")
        listed = self.run_cli("front", "goal", "list", "--all").stdout
        self.assertIn("[cancelled] 架空の目的1", listed)
        self.assertIn("card c1", listed.split("架空の目的2")[1])
        self.assertNotIn("[goal g1]", self.hook("front", "user-prompt", {"prompt": "どう？"})["additionalContext"])

    def test_only_orchestrator_writes_goals(self):
        self.start_board()
        self.open_desk()
        for thread in ("front", "t-2"):
            p = self.run_cli(thread, "goal", "put", "g1", "架空の目的", check=False)
            self.assertNotEqual(p.returncode, 0)
            self.assertIn("orchestrator だけ", p.stderr)
        p = self.run_cli("t-1", "goal", "put", "g1", "架空の目的", "--deadline", "12/11", check=False)
        self.assertIn("YYYY-MM-DD", p.stderr)

    def test_goal_list_consumes_the_call_record(self):
        self.start_board()
        self.open_desk()
        self.run_cli("t-1", "goal", "put", "g1", "架空の目的")
        self.run_cli("t-1", "goal", "list")
        # list の直後に、hook を通さずに orchestrator を名乗っても書けない
        p = self.run_cli("t-1", "goal", "complete", "g1", "--reason", "なりすまし", check=False, via_hook=False)
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("[goal g1]", self.hook("front", "user-prompt", {"prompt": "どう？"})["additionalContext"])

    def test_unreachable_board_does_not_break_front_hook(self):
        self.open_desk()  # 判断ボードは起動しない
        ctx = self.hook("front", "user-prompt", {"prompt": "どう？"})["additionalContext"]
        self.assertIn("active のゴール", ctx)
        self.assertIn("- 読めない: 判断ボード", ctx)


if __name__ == "__main__":
    unittest.main()
