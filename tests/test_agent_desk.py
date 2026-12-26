"""agent-desk の動作テスト。"""
import importlib.machinery
import importlib.util
import json
import os
import sqlite3
import subprocess
import sys
import unittest
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from desk_case import GOAL_PARTS, ALLOW, BIN, compute_outbound_hash, DeskCase  # noqa: E402


class AgentDeskTest(DeskCase):
    def test_orchestrator_mode_command_leads_only_the_orchestrator_start(self):
        self.open_desk()
        starts = [l for l in self.log.read_text().splitlines() if l.startswith("start")]
        self.assertTrue(starts[0].startswith("start /dev:orchestrator-mode  請求書の一覧を作って"))
        self.assertTrue(starts[1].startswith("start 一覧を作る"))

    def test_worker_uses_default_model_unless_given(self):
        self.open_desk()
        self.assertIn("--provider claudeAgent --model opus --option effort=medium", self.start_args()[0])
        self.assertIn("--provider claudeAgent --model sonnet --option effort=medium", self.start_args()[1])
        self.run_cli("t-1", "spawn", "調査1", "資料を読む", "--provider", "antigravity", "--model", "gemini-4-neon")
        line = self.start_args()[2]
        self.assertIn("--provider antigravity --model gemini-4-neon", line)
        self.assertNotIn("claude", line)
        self.assertNotIn("effort=", line)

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
        self.run_cli("t-1", "spawn", "設計1", "方針を決める", "--model", "claude-opus-5-5")
        self.assertIn("--provider claudeAgent --model claude-opus-5-5 --option effort=medium", self.start_args()[2])
        self.run_cli("t-1", "spawn", "難問1", "深く検討する", "--model", "claude-opus-5-5", "--option", "effort=high")
        line = self.start_args()[3]
        self.assertIn("--provider claudeAgent --model claude-opus-5-5 --option effort=high", line)
        self.assertNotIn("effort=medium", line)
        self.run_cli("t-1", "spawn", "設計2", "方針を決める", "--model", "opus")
        self.assertIn("--provider claudeAgent --model opus --option effort=medium", self.start_args()[-1])

    def test_worker_start_args_env_overrides_default_independently(self):
        self.env["AGENT_DESK_T3_WORKER_START_ARGS"] = "--provider claudeAgent --model claude-opus-5-5"
        self.open_desk()
        self.assertIn("--provider claudeAgent --model opus --option effort=medium", self.start_args()[0])
        self.assertIn("--provider claudeAgent --model claude-opus-5-5", self.start_args()[1])
        self.assertNotIn("effort=medium", self.start_args()[1])

    def test_start_args_env_alone_applies_to_both_roles(self):
        self.env["AGENT_DESK_T3_START_ARGS"] = "--provider claudeAgent --model claude-opus-5-5"
        self.open_desk()
        self.assertIn("--provider claudeAgent --model claude-opus-5-5", self.start_args()[0])
        self.assertIn("--provider claudeAgent --model claude-opus-5-5", self.start_args()[1])
        self.assertNotIn("effort=medium", self.start_args()[1])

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

    def report_cards(self, *keys):
        self.start_board()
        self.open_desk()
        for key in keys:
            self.put_card(key)
            self.run_cli("t-1", "report", "needs_decision", "公開範囲を選ぶ", "--card", key)

    def unresolved_texts(self):
        status = self.run_cli("front", "status").stdout.split("未解決:")[1].split("最近の events:")[0]
        prompt = self.hook("front", "user-prompt", {"prompt": "どう？"})["additionalContext"]
        start = self.hook("front", "session-start", {})["additionalContext"]
        return [status, *(ctx.split("未解決（止まった作業・判断待ちのカード）:")[1] for ctx in (prompt, start))]

    def test_cards_closed_on_the_board_leave_unresolved_without_a_decided_report(self):
        self.report_cards("card-open", "card-withdrawn", "card-answered")
        self.board_call("POST", "card-withdrawn", "withdraw")
        self.board_call("POST", "card-answered", "decide", {"option": "internal"})
        self.wait_state("card-answered", "delivered")
        for text in self.unresolved_texts():
            self.assertIn("card-open", text)
            self.assertNotIn("card-withdrawn", text)
            self.assertNotIn("card-answered", text)
        self.put_card("card-withdrawn")
        for text in self.unresolved_texts():
            self.assertIn("card-withdrawn", text)

    def test_cards_stay_unresolved_while_the_board_cannot_confirm_they_are_closed(self):
        self.report_cards("card-open", "card-withdrawn", "card-deleted")
        self.board_call("POST", "card-withdrawn", "withdraw")
        self.board_call("DELETE", "card-deleted")
        for text in self.unresolved_texts():
            self.assertIn("card-deleted", text)
        self.env["DECISION_INBOX_URL"] = "http://127.0.0.1:9"
        for text in self.unresolved_texts():
            for key in ("card-open", "card-withdrawn", "card-deleted"):
                self.assertIn(key, text)

    def test_event_written_while_the_board_answers_is_shown_on_the_next_turn(self):
        self.report_cards("card-open")
        get_card = self.board.store.get_card

        def report_then_get(key):
            self.board.store.get_card = get_card
            self.run_cli("t-2", "report", "done", "待つ間の報告")
            return get_card(key)

        self.board.store.get_card = report_then_get
        first = self.hook("front", "user-prompt", {"prompt": "a"})["additionalContext"]
        self.assertNotIn("待つ間の報告", first)
        self.assertIn("待つ間の報告", self.hook("front", "user-prompt", {"prompt": "b"})["additionalContext"])

    def test_needs_decision_wakes_front_with_title_and_board_link_only(self):
        outbound = [{"channel": "Slack", "to": "#架空チャンネル", "body": "1行目の本文。\n2行目の本文。"}]
        ctx = self.decision_open(outbound=outbound, deadline="2026-12-10")
        self.assertIn("send front ·", self.sends())
        for text in ("公開範囲を選ぶ（card c1）", "送信: Slack / 送り先 #架空チャンネル",
                     "判断ボード: " + self.env["DECISION_INBOX_URL"] + "/items/1", "agent-desk decide"):
            self.assertIn(text, ctx)
        for text in ("架空の資料の公開範囲を決める。", "社内だけに公開する。", "論点1: 誰に見せるか",
                     "internal: 社内だけ", "public: 一般公開", "1行目の本文。", "スマホで開く"):
            self.assertNotIn(text, ctx)  # カードの中身は判断ボードだけで読む
        ctx = self.hook("front", "user-prompt", {"prompt": "どう？"})["additionalContext"]
        self.assertNotIn("判断ボード: ", ctx)  # 題とリンクは1回だけ渡す
        self.assertIn("card c1", ctx.split("未解決")[1])  # 未解決には残る

    def test_card_notice_shows_mac_and_mobile_links(self):
        png = self.tmp / "画面.png"
        png.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 64)
        self.env["DECISION_INBOX_PUBLIC_URL"] = "https://board.example.ts.net:18780/"
        outbound = [{"channel": "Slack", "to": "#架空チャンネル", "body": "本文。"}]
        ctx = self.decision_open(outbound=outbound, media=[{"path": str(png), "caption": "変更後の画面"}])
        self.assertIn("\n".join([
            "- 判断待ち: 公開範囲を選ぶ（card c1）",
            "  - 送信: Slack / 送り先 #架空チャンネル（本文は判断ボードで読む）",
            f"  - 判断ボード（Mac）: {self.env['DECISION_INBOX_URL']}/items/1",
            "  - 判断ボード（iPad・スマホ）: https://board.example.ts.net:18780/items/1",
        ]), ctx)
        self.assertNotIn("変更後の画面", ctx)
        self.assertNotIn("![", ctx)

    def use_settings_file(self, content: bytes):
        del self.env["DECISION_INBOX_PUBLIC_URL"]
        self.env["HOME"] = str(self.tmp)
        path = self.tmp / ".config/agent-desk/board-public-url"
        path.parent.mkdir(parents=True)
        path.write_bytes(content)

    def test_mobile_link_comes_from_user_settings_file(self):
        self.use_settings_file(b"https://board.example.ts.net:18780/\n")
        ctx = self.decision_open()
        self.assertIn("判断ボード（iPad・スマホ）: https://board.example.ts.net:18780/items/1\n", ctx + "\n")
        role = self.run_cli("front", "role").stdout
        self.assertIn(f"判断ボード（Mac）: {self.env['DECISION_INBOX_URL']}/", role)
        self.assertIn("判断ボード（iPad・スマホ）: https://board.example.ts.net:18780/", role)
        self.assertNotIn("{board_links}", role)

    def test_antigravity_front_gets_both_links_after_tick(self):
        self.use_settings_file(b"https://board.example.ts.net:18780\n")
        self.start_board()
        self.open_desk()
        self.map_codex_threads({"agy-front": "front"}, provider="antigravity")
        for key in ("c1", "c2"):
            self.put_card(key)
            self.run_cli("t-1", "report", "needs_decision", "公開範囲を選ぶ", "--card", key)
        self.run_cli("front", "tick")
        out = self.agy_hook("agy-front", "user-prompt", {"lastUserInput": "·", "invocationNum": 0})
        ctx = out["injectSteps"][0]["systemMessage"]["systemMessage"]
        mac, mobile = self.env["DECISION_INBOX_URL"], "https://board.example.ts.net:18780"
        self.assertIn("\n".join(line for number, key in ((1, "c1"), (2, "c2")) for line in (
            f"- 判断待ち: 公開範囲を選ぶ（card {key}）",
            f"  - 判断ボード（Mac）: {mac}/items/{number}",
            f"  - 判断ボード（iPad・スマホ）: {mobile}/items/{number}")), ctx)
        for number, key in ((1, "c1"), (2, "c2")):
            self.assertIn(f"[card {key}] {mac}/items/{number} {mobile}/items/{number}", ctx.split("未解決")[1])

    def test_unreadable_settings_file_keeps_the_mac_link(self):
        self.use_settings_file(b"\xff\xfe")
        ctx = self.decision_open()
        self.assertIn(f"判断ボード: {self.env['DECISION_INBOX_URL']}/items/1", ctx)

    def forget_card_numbers(self):
        conn = sqlite3.connect(self.env["AGENT_DESK_DB"])
        with conn:
            conn.execute("UPDATE decision_cards SET number=NULL")
        conn.close()

    def test_card_links_do_not_need_the_board_once_reported(self):
        self.report_cards("c1", "c2")
        self.env["DECISION_INBOX_URL"] = "http://127.0.0.1:9"
        ctx = self.hook("front", "user-prompt", {"prompt": "a"})["additionalContext"]
        for number, key in ((1, "c1"), (2, "c2")):
            self.assertIn(f"（card {key}）\n  - 判断ボード: http://127.0.0.1:9/items/{number}\n", ctx + "\n")
            self.assertIn(f"[card {key}] http://127.0.0.1:9/items/{number}", ctx.split("未解決")[1])

    def test_cards_reported_before_numbers_were_stored_get_their_links(self):
        self.report_cards("c1")
        self.forget_card_numbers()
        ctx = self.hook("front", "user-prompt", {"prompt": "a"})["additionalContext"]
        url = f"{self.env['DECISION_INBOX_URL']}/items/1"
        self.assertIn(f"  - 判断ボード: {url}", ctx)
        self.assertIn(f"[card c1] {url}", ctx)

    def test_card_links_fall_back_to_the_board_top_when_the_number_is_unknown(self):
        self.report_cards("c1")
        self.forget_card_numbers()
        self.env["DECISION_INBOX_URL"] = "http://127.0.0.1:9"
        ctx = self.hook("front", "user-prompt", {"prompt": "a"})["additionalContext"]
        self.assertIn("（card c1）\n  - 判断ボード: http://127.0.0.1:9/\n", ctx + "\n")
        self.assertIn("[card c1] http://127.0.0.1:9/", ctx)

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
        self.assertIn("- 判断待ち: 公開範囲を選ぶ（card c1）\n  - 送信: Slack", p.stderr)
        self.assertIn("  - 判断ボード: " + self.env["DECISION_INBOX_URL"] + "/items/1", p.stderr)
        self.assertNotIn("書き換えた本文。", p.stderr)
        self.assertEqual(self.board_call("GET", "c1")[1]["card"]["state"], "open")
        p = self.run_cli("front", "decide", "c1", "internal", check=False)
        self.assertIn("利用者の発言がまだ無い", p.stderr)  # 書き換えを知らせた後の返事が要る
        self.hook("front", "user-prompt", {"prompt": "新しい本文で送って"})
        self.run_cli("front", "decide", "c1", "internal")
        self.assertEqual(self.wait_state("c1", "delivered")["outbound_hash"], compute_outbound_hash(changed))

    def test_outbound_edited_by_the_user_is_approved_after_one_more_reply(self):
        outbound = [{"channel": "Slack", "to": "#架空チャンネル", "body": "最初の本文。"}]
        self.decision_open(outbound=outbound)
        edited = [{**outbound[0], "body": "利用者が直した本文。"}]
        status, _ = self.board_call("POST", "c1", "outbound", {"index": 0, "expected": outbound[0], "body": edited[0]["body"]})
        self.assertEqual(status, 200)
        self.hook("front", "user-prompt", {"prompt": "それで送って"})
        p = self.run_cli("front", "decide", "c1", "internal", check=False)
        self.assertIn("利用者が判断ボードで送る本文を編集した場合を含む", p.stderr)
        self.hook("front", "user-prompt", {"prompt": "直した本文で送って"})
        self.run_cli("front", "decide", "c1", "internal")
        self.assertEqual(self.wait_state("c1", "delivered")["outbound_hash"], compute_outbound_hash(edited))
        self.assertIn("利用者が直した本文。", self.replies("c1")[0])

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
                                       {"toolCall": {"name": "edit_file", "args": {}}})["decision"], "deny")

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
        self.assertEqual(len([s for s in self.sends() if "sweep を頼めない" in s]), 1)  # sweep は間隔ごとに1回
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
        self.assertTrue(deny(self.hook("t-1", "pre-tool", {"tool_name": "Edit"})))

    def test_front_can_send_only_to_its_orchestrator_even_without_db(self):
        self.open_desk()
        send = lambda thread, target, tool="mcp__t3-code__t3_thread_send": self.hook(
            thread, "pre-tool", {"tool_name": tool, "tool_input": {"threadId": target, "message": "x"}})
        self.assertIn("t-1", self.hook("front", "user-prompt", {"prompt": "続き"})["additionalContext"])

        def check():
            self.assertIsNone(send("front", "t-1"))
            self.assertIsNone(send("front", "t-1", "mcp__t3_code__t3_thread_send"))
            self.assertEqual(send("front", "t-2")["permissionDecision"], "deny")
            self.assertEqual(send("front", None)["permissionDecision"], "deny")
            self.assertEqual(send("front", "t-1", "mcp__t3-code__delegate_task")["permissionDecision"], "deny")
            self.assertEqual(send("t-2", "t-1")["permissionDecision"], "deny")

        check()
        for extra in ({"mode": "restart"}, {"freshContext": True}, {"environmentId": "e"}):
            out = self.hook("front", "pre-tool", {"tool_name": "mcp__t3-code__t3_thread_send",
                                                  "tool_input": {"threadId": "t-1", "message": "x", **extra}})
            self.assertEqual(out["permissionDecision"], "deny", extra)
        self.assertEqual(send("front", ["t-1"])["permissionDecision"], "deny")
        self.break_db()
        check()
        out = self.hook("front", "pre-tool", {"tool_name": "Bash", "tool_input": {"command": "agent-desk status"}})
        self.assertIn("orchestrator のスレッド t-1 へ送る", out["permissionDecisionReason"])

    def break_db(self, content=b"broken" * 1000):
        db = Path(self.env["AGENT_DESK_DB"])
        for suffix in ("", "-wal", "-shm"):
            Path(str(db) + suffix).unlink(missing_ok=True)
        if content:
            db.write_bytes(content)

    def direct_send(self, target):
        return self.hook("front", "pre-tool", {"tool_name": "mcp__t3-code__t3_thread_send",
                                               "tool_input": {"threadId": target, "message": "x"}})

    def test_direct_send_works_right_after_first_ask_and_when_db_is_gone(self):
        self.open_desk()
        for content in (b"broken" * 1000, None):
            self.break_db(content)
            self.assertIsNone(self.direct_send("t-1"))
            self.assertEqual(self.direct_send("t-2")["permissionDecision"], "deny")

    def test_direct_send_follows_orchestrator_handover_without_db(self):
        self.open_desk()
        self.run_cli("t-1", "handover", "o-2", "--role", "orchestrator")
        self.break_db()
        self.assertIsNone(self.direct_send("o-2"))
        self.assertEqual(self.direct_send("t-1")["permissionDecision"], "deny")

    def test_unreadable_member_file_still_blocks_tools(self):
        self.open_desk()
        member = self.tmp / "members" / "front"
        edit = lambda: self.hook("front", "pre-tool", {"tool_name": "Edit"})["permissionDecision"]
        member.chmod(0)
        self.assertEqual(edit(), "deny")
        self.break_db()
        for broken in (lambda: member.write_bytes(b"\xff\xfe"), lambda: member.chmod(0)):
            broken()
            self.assertEqual(edit(), "deny")
            self.assertEqual(self.direct_send("t-1")["permissionDecision"], "deny")

    def test_antigravity_front_sends_directly_only_to_its_orchestrator(self):
        self.open_desk()
        self.map_codex_threads({"agy-front": "front"}, provider="antigravity")

        def send(call):
            return self.agy_hook("agy-front", "pre-tool", {"toolCall": {"name": "call_mcp_tool", "args": {
                "ServerName": "t3-code", **call}}})["decision"]

        def check():
            for target, decision in (("t-1", "allow"), ("t-2", "deny")):
                args = {"threadId": target, "message": "x"}
                self.assertEqual(send({"ToolName": "t3_thread_send", "Arguments": args}), decision)
                self.assertEqual(send({"ToolName": "tool_call", "Arguments": {
                    "name": "t3_thread_send", "arguments": args}}), decision)

        check()
        self.break_db()
        check()

    def test_front_stays_blocked_when_db_is_locked_and_member_file_is_missing(self):
        self.open_desk()
        (self.tmp / "members" / "front").unlink()
        lock = sqlite3.connect(self.env["AGENT_DESK_DB"], isolation_level=None)
        self.addCleanup(lock.close)
        lock.execute("BEGIN IMMEDIATE")
        out = self.hook("front", "pre-tool", {"tool_name": "Bash", "tool_input": {"command": "rm x; agent-desk status"}})
        self.assertEqual(out["permissionDecision"], "deny")

    def test_unreadable_members_directory_leaves_the_role_check_working(self):
        self.open_desk()
        members = self.tmp / "members"
        members.chmod(0)
        self.addCleanup(members.chmod, 0o755)
        self.assertEqual(self.hook("front", "pre-tool", {"tool_name": "Edit"})["permissionDecision"], "deny")
        self.assertIsNone(self.hook("unrelated", "pre-tool", {"tool_name": "Edit"}))

    def test_cli_parses_on_macos_system_python(self):
        python = "/usr/bin/python3"
        if not os.path.exists(python):
            self.skipTest("macOS の Python が無い")
        p = subprocess.run([python, str(BIN), "--help"], text=True, capture_output=True, env=self.env)
        self.assertEqual(p.returncode, 0, p.stderr)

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
        self.seed_goal_without_parts("g1", "架空の資料を公開できる状態にする")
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
        self.put_card("c2")
        self.run_cli("t-1", "goal", "link", "g1", "c2")
        self.run_cli("t-1", "goal", "complete", "g1", "--reason", "利用者が「終わった」と言った")
        ctx = self.hook("front", "user-prompt", {"prompt": "ほかは？"})["additionalContext"]
        self.assertNotIn("[goal g1]", ctx)

    def test_handover_moves_front_and_keeps_desk_records(self):
        self.decision_open("c1")  # 旧 front はカード c1 を受け取り済み
        self.seed_goal_without_parts("g1", "架空の資料を公開できる状態にする")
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

    def test_handover_orchestrator_rotates_to_new_or_existing_thread(self):
        self.decision_open("c1")
        members = self.tmp / "members"
        dry = self.run_cli("t-1", "handover", "--role", "orchestrator", "--new", "--dry-run").stdout
        self.assertIn("登録は変えていない", dry)
        self.assertIn("新規スレッド", dry)
        self.assertIn("c1", dry)
        before_starts = len(self.start_args())

        out = self.run_cli("t-1", "handover", "--role", "orchestrator", "--new").stdout
        self.assertEqual(len(self.start_args()), before_starts + 1)
        self.assertIn("--provider claudeAgent --model opus --option effort=medium", self.start_args()[-1])
        self.assertIn(f"--title orchestrator {date.today():%Y%m%d} --json", self.start_args()[-1])
        self.assertIn("t-1 から t-3 へ引き継いだ", out)
        self.assertIn("c1", out)
        self.assertFalse((members / "t-1").exists())
        self.assertTrue((members / "t-3").exists())
        self.assertIn("orchestrator: t-3", self.run_cli("front", "status").stdout)

        self.assertNotEqual(self.run_cli("t-1", "spawn", "調査1", "調べる", check=False).returncode, 0)
        self.run_cli("t-3", "spawn", "調査1", "調べる")
        self.assertIn("--model sonnet", self.start_args()[-1])

        for bad_args in (
            ("handover", "--new"),
            ("handover", "--role", "orchestrator"),
            ("handover", "orch-x", "--role", "orchestrator", "--new"),
        ):
            self.assertNotEqual(self.run_cli("t-3", *bad_args, check=False).returncode, 0)
        out2 = self.run_cli("t-3", "handover", "orch-existing", "--role", "orchestrator").stdout
        self.assertIn("t-3 から orch-existing へ引き継いだ", out2)
        self.assertTrue(any(s.startswith("send orch-existing /dev:orchestrator-mode") and "c1" in s for s in self.sends()), self.sends())

    def test_goal_put_sets_reply_to_and_cancel_and_move_work(self):
        self.start_board()
        self.open_desk()
        self.put_card("c1")
        self.seed_goal_without_parts("g1", "架空の目的1")
        self.run_cli("t-1", "goal", "put", "g1", "架空の目的1")
        self.seed_goal_without_parts("g2", "架空の目的2")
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
            self.assertIn("ゴールを書けるのは", p.stderr)
        p = self.run_cli("t-1", "goal", "put", "g1", "架空の目的", *GOAL_PARTS, "--deadline", "12/11", check=False)
        self.assertIn("YYYY-MM-DD", p.stderr)

    def test_goal_list_consumes_the_call_record(self):
        self.start_board()
        self.open_desk()
        self.seed_goal_without_parts("g1", "架空の目的")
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
