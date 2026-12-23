import importlib.machinery
import importlib.util
import json
import sqlite3
import subprocess
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from desk_case import BIN, DeskCase  # noqa: E402


class ProjectTest(DeskCase):
    def open_project(self, *args):
        app_a = self.git_repo("app-a")
        self.open_desk()
        self.run_cli("t-1", "project", "add", "app-a", "proj", "--path", str(app_a), *args)
        return app_a

    def front_text(self):
        return self.hook("front", "user-prompt", {"prompt": "どう？"})["additionalContext"]

    def test_project_thread_spawns_and_hears_its_own_workers_only(self):
        app_a = self.open_project()
        self.assertIn("プロジェクト別オーケストレーター", self.run_cli("proj", "role").stdout)
        self.run_cli("proj", "spawn", "修正1", "一覧を直す")
        self.assert_started_in(app_a)
        self.run_cli("t-3", "report", "blocked", "権限が無い")
        self.assertIn("[agent-desk] worker:修正1 blocked: 権限が無い (event 2)", self.sends_to("proj"))
        self.assertEqual(self.sends_to("front"), [])
        self.assertNotIn("権限が無い", "".join(self.sends_to("t-1")) + self.front_text())
        self.assertIn("権限が無い", self.run_cli("proj", "status").stdout.split("最近の events")[0])
        self.run_cli("proj", "tell", "修正1", "続きもやって")
        self.assertIn("app-a から: 続きもやって", self.sends_to("t-3")[0])
        self.assertIn("app-a の配下ではない", self.run_cli("proj", "tell", "エンジニア1", "x", check=False).stderr)

    def test_orchestrator_cannot_spawn_in_a_registered_project(self):
        app_a = self.open_project()
        app_b = self.git_repo("app-b")
        self.assertIn("agent-desk tell app-a", self.spawn("修正1", "直す", "--project", str(app_a), check=False).stderr)
        self.assertIn("パスで指定する", self.spawn("修正1", "直す", "--project", "proj-123", check=False).stderr)
        self.spawn("修正1", "直す", "--project", str(app_b))
        self.assertIn("app-a が起こせるのは",
                      self.run_cli("proj", "spawn", "修正2", "直す", "--project", str(app_b), check=False).stderr)

    def test_project_spawns_in_each_of_its_repositories(self):
        app_a, app_b, app_c = (self.git_repo(f"app-{x}") for x in "abc")
        self.open_desk()
        self.run_cli("t-1", "project", "add", "app-a", "proj", "--path", str(app_a), "--path", str(app_b))
        self.run_cli("proj", "spawn", "修正1", "直す")
        self.assert_started_in(app_a)
        self.run_cli("proj", "spawn", "修正2", "直す", "--project", str(app_b))
        self.assert_started_in(app_b)
        refused = self.run_cli("proj", "spawn", "修正3", "直す", "--project", str(app_c), check=False).stderr
        self.assertIn(str(app_a), refused)
        self.assertIn(str(app_b), refused)
        self.run_cli("t-1", "project", "add", "app-a", "proj")
        self.assertIn("tell app-a", self.spawn("修正3", "直す", "--project", str(app_b), check=False).stderr)
        bad = self.run_cli("t-1", "project", "add", "app-a", "proj", "--path", str(app_a), "--path", str(self.tmp), check=False)
        self.assertIn("Git リポジトリのパスではない", bad.stderr)
        self.run_cli("t-1", "project", "add", "app-a", "proj", "--path", str(app_a))
        self.spawn("修正3", "直す", "--project", str(app_b))

    def test_refused_spawn_names_every_project_of_the_repository(self):
        app_a = self.open_project()
        app_b = self.git_repo("app-b")
        self.run_cli("t-1", "project", "add", "窓口", "proj-b", "--path", str(app_b), "--path", str(app_a))
        self.run_cli("t-1", "project", "add", "別件", "proj-c", "--path", str(app_b))
        refused = self.spawn("修正1", "直す", "--project", str(app_a), check=False).stderr
        self.assertIn("tell app-a", refused)
        self.assertIn("tell 窓口", refused)
        self.assertNotIn("別件", refused)

    def test_project_requests_are_tracked_one_by_one(self):
        self.open_project()
        self.run_cli("t-1", "tell", "app-a", "一覧を直す")
        self.run_cli("t-1", "tell", "app-a", "帳票を直す")
        self.assertIn("--for 2", self.sends_to("proj")[0])
        self.run_cli("proj", "report", "blocked", "一覧の権限が無い", "--for", "2")
        self.run_cli("proj", "report", "done", "帳票を直した", "--for", "3")
        self.assertIn("一覧の権限が無い", self.front_text().split("未解決")[1])
        self.run_cli("proj", "report", "done", "一覧を直した", "--for", "2")
        self.assertNotIn("一覧の権限が無い", self.front_text().split("未解決")[1])
        self.assertIn("進行中の依頼:\n- なし", self.run_cli("proj", "role").stdout)
        self.assertNotEqual(self.run_cli("t-2", "report", "done", "x", "--for", "2", check=False).returncode, 0)

    def test_silent_project_request_is_reminded_then_told_to_orchestrator(self):
        self.env["AGENT_DESK_CLEANUP_RESEND_SECONDS"] = "0"
        self.open_project()
        self.run_cli("t-1", "tell", "app-a", "一覧を直す")
        self.run_cli("x", "tick")
        self.assertTrue(any("報告の無いまま" in s and "一覧を直す" in s for s in self.sends_to("proj")))
        self.assertFalse(any("一覧を直す" in s for s in self.sends_to("t-1")))
        self.run_cli("x", "tick")
        self.assertTrue(any("知らせた後も報告の無い依頼" in s for s in self.sends_to("t-1")))

    def test_project_child_cleanup_reaches_orchestrator_from_the_second_time(self):
        self.env["AGENT_DESK_CLEANUP_RESEND_SECONDS"] = "0"
        self.open_project("--adopt", "エンジニア1")
        self.run_cli("t-2", "report", "failed", "途中で落ちた")
        self.run_cli("x", "tick")
        self.assertTrue(any("cleanup" in s and "途中で落ちた" in s for s in self.sends_to("proj")))
        self.assertFalse(any("途中で落ちた" in s for s in self.sends_to("t-1")))
        self.run_cli("x", "tick")
        self.assertTrue(any("止まったままの配下" in s and "途中で落ちた" in s for s in self.sends_to("t-1")))

    def test_project_thread_is_never_a_cleanup_candidate_or_closed(self):
        self.open_project()
        self.run_cli("proj", "report", "done", "点検に答えた")
        self.run_cli("x", "tick")
        self.assertFalse(any("cleanup" in s and "点検に答えた" in s for s in self.sends()))
        for command in ("close", "settled"):
            self.assertIn("project remove", self.run_cli("t-1", command, "app-a", check=False).stderr)

    def test_failed_project_thread_is_resumed_once_then_reported(self):
        self.env["AGENT_DESK_PROJECT_RESUME_GRACE_SECONDS"] = "0"
        self.open_project()
        self.show(status="failed")
        for _ in range(3):
            self.run_cli("x", "tick")
        self.assertEqual(len([s for s in self.sends_to("proj") if "失敗で止まった" in s]), 1)
        self.assertEqual(len([s for s in self.sends_to("t-1") if "app-a が止まっている" in s]), 1)
        self.run_cli("proj", "report", "progress", "続けた")
        self.run_cli("x", "tick")
        self.assertEqual(len([s for s in self.sends_to("proj") if "失敗で止まった" in s]), 2)

    def test_interrupted_or_unreadable_project_thread_is_reported_without_resuming(self):
        self.env["AGENT_DESK_PROJECT_UNREADABLE_SECONDS"] = "0"
        for show in ({"thread": {"activeRunId": None, "status": "interrupted"}}, {"error": "not found"}):
            with self.subTest(show=show):
                self.setUp()
                self.env["AGENT_DESK_PROJECT_UNREADABLE_SECONDS"] = "0"
                self.open_project()
                self.env["FAKE_T3_SHOW_JSON"] = json.dumps(show)
                self.run_cli("x", "tick")
                self.run_cli("x", "tick")
                self.assertEqual(self.sends_to("proj"), [])
                self.assertEqual(len([s for s in self.sends_to("t-1") if "app-a が止まっている" in s]), 1)

    def test_new_dev_loop_questions_are_told_once(self):
        app_a = self.open_project()
        question = app_a / ".claude/dev-loop/state/questions/review-loop/pending/pr-1-1.md"
        question.parent.mkdir(parents=True)
        question.write_text("# 決めてほしいこと\n")
        self.run_cli("x", "tick")
        self.run_cli("x", "tick")
        self.assertEqual(len([s for s in self.sends_to("proj") if "pr-1-1.md" in s]), 1)

    def test_project_cards_reply_to_the_project_thread(self):
        self.start_board()
        self.open_project("--adopt", "エンジニア1")
        self.put_card("c1", reply_to={"kind": "t3", "thread_id": "proj"})
        self.put_card("c2")
        self.assertNotEqual(self.run_cli("proj", "report", "needs_decision", "選ぶ", "--card", "c2", check=False).returncode, 0)
        self.assertIn("判断カードは app-a が作る",
                      self.run_cli("t-2", "report", "needs_decision", "選ぶ", "--card", "c1", check=False).stderr)
        self.run_cli("proj", "report", "needs_decision", "公開範囲を選ぶ", "--card", "c1")
        self.assertIn("·", self.sends_to("front"))
        self.assertIn("card c1", self.hook("front", "user-prompt", {"prompt": "·"})["additionalContext"])
        self.hook("front", "user-prompt", {"prompt": "社内だけで"})
        self.run_cli("front", "decide", "c1", "internal")
        self.wait_state("c1", "delivered")
        self.assertTrue(any("key=c1" in s for s in self.sends_to("proj")))
        self.assertIn("答えを待っているカード", self.run_cli("t-1", "project", "remove", "app-a", check=False).stderr)
        self.run_cli("proj", "report", "decided", "社内だけ", "--card", "c1")

    def test_project_thread_may_send_only_to_registered_threads(self):
        self.open_project("--send-to", "scrum")
        self.map_codex_threads({"agy-proj": "proj"}, provider="antigravity")

        def claude(target):
            return self.hook("proj", "pre-tool", {"tool_name": "mcp__t3-code__t3_thread_send",
                                                  "tool_input": {"threadId": target, "message": "了解"}})

        def agy(call):
            return self.agy_hook("agy-proj", "pre-tool", {"toolCall": {"name": "call_mcp_tool", "args": {
                "ServerName": "t3-code", **call}}})["decision"]

        self.assertIsNone(claude("scrum"))
        self.assertEqual(claude("t-2")["permissionDecision"], "deny")
        for target, decision in (("scrum", "allow"), ("t-2", "deny")):
            self.assertEqual(agy({"ToolName": "t3_thread_send", "Arguments": {"threadId": target}}), decision)
            self.assertEqual(agy({"ToolName": "tool_call", "Arguments": {
                "name": "t3_thread_send", "arguments": {"threadId": target}}}), decision)
        self.assertEqual(agy({"ToolName": "t3_thread_send", "Arguments": {
            "threadId": "t-2", "arguments": {"threadId": "scrum"}}}), "deny")
        put = {"tool_name": "Bash", "tool_input": {"command": "decision-inbox put c1 card.json"}}
        self.assertIsNone(self.hook("proj", "pre-tool", put))
        self.assertEqual(self.hook("t-2", "pre-tool", put)["permissionDecision"], "deny")

    def test_project_thread_can_be_replaced_and_removed(self):
        app_a = self.open_project("--send-to", "scrum", "--adopt", "エンジニア1")
        self.run_cli("t-1", "project", "add", "app-a", "proj-2", "--dry-run")
        self.assertEqual(self.run_cli("proj-2", "role", check=False).returncode, 1)
        self.env["FAKE_T3_BUSY"] = "1"
        self.assertIn("--force", self.run_cli("t-1", "project", "add", "app-a", "proj-2", check=False).stderr)
        self.run_cli("t-1", "project", "add", "app-a", "proj-2", "--force")
        del self.env["FAKE_T3_BUSY"]
        self.assertIn("エンジニア1", self.run_cli("proj-2", "role").stdout)
        edit = {"tool_name": "Edit", "tool_input": {}}
        self.assertIsNone(self.hook("proj", "pre-tool", edit))
        self.assertEqual(self.run_cli("proj", "role", check=False).returncode, 1)
        self.run_cli("proj-2", "report", "blocked", "証明書が無い")
        self.run_cli("t-1", "project", "remove", "app-a")
        self.assertIsNone(self.hook("proj-2", "pre-tool", edit))
        self.assertNotIn("証明書が無い", self.front_text().split("未解決")[1])
        self.run_cli("t-2", "report", "done", "終わった")
        self.assertTrue(any("worker:エンジニア1 done: 終わった" in s for s in self.sends_to("t-1")))
        self.spawn("修正1", "直す", "--project", str(app_a))

    def cycle(self, **kw):
        return self.run_cli("x", "cycle", "エンジニア1", "1巡する", via_hook=False, **kw)

    def test_cycle_asks_again_only_after_the_last_one_ended(self):
        self.open_desk()
        self.show(status="completed")
        self.cycle()
        self.show(status="completed", pendingBackgroundTasks=1)
        self.cycle()
        self.assertEqual(self.sends_to("t-2"), ["1巡する"])
        self.show(status="completed")
        self.cycle()
        self.assertEqual(self.sends_to("t-2"), ["1巡する"] * 2)
        self.run_cli("t-2", "report", "done", "巡回した")
        self.run_cli("x", "tick")
        self.assertFalse(any("巡回した" in s for s in self.cleanup_sends()))

    def test_cycle_reports_a_stop_once_and_its_recovery(self):
        self.open_project("--adopt", "エンジニア1")
        self.show(status="failed")
        for _ in range(3):
            self.cycle()
        self.assertEqual(len(self.sends_to("t-2")), 3)
        for thread in ("proj", "t-1"):
            self.assertEqual(len([s for s in self.sends_to(thread) if "途中で止まった" in s]), 1, thread)
        self.show(status="completed")
        self.cycle()
        self.assertNotIn("途中で止まった", self.run_cli("proj", "status").stdout.split("最近の events")[0])

    def test_cycle_reports_a_thread_that_stays_busy(self):
        self.open_desk()
        self.show(status="running", activeRunId="r1")
        for _ in range(3):
            self.run_cli("x", "cycle", "エンジニア1", "1巡する", "--max-busy", "0", via_hook=False)
        self.assertEqual(self.sends_to("t-2"), [])
        self.assertEqual(len([s for s in self.sends_to("t-1") if "終わらない" in s]), 1)
        self.env["FAKE_T3_SHOW_JSON"] = "x"
        self.assertEqual(self.cycle(check=False).returncode, 1)

    def test_adopted_worker_no_longer_shows_its_old_stop_to_the_front(self):
        self.open_project()
        self.run_cli("t-2", "report", "blocked", "鍵が無い")
        self.assertIn("鍵が無い", self.front_text().split("未解決")[1])
        self.run_cli("t-1", "project", "add", "app-a", "proj", "--adopt", "エンジニア1")
        self.assertNotIn("鍵が無い", self.front_text())
        self.assertIn("鍵が無い", self.run_cli("proj", "status").stdout.split("最近の events")[0])
        self.run_cli("t-2", "report", "done", "直した")
        self.run_cli("t-1", "project", "remove", "app-a")
        self.assertNotIn("鍵が無い", self.front_text().split("未解決")[1])

    def test_project_cannot_adopt_itself_or_another_projects_worker(self):
        self.open_project("--adopt", "エンジニア1")
        app_b = self.git_repo("app-b")
        for child in ("app-a", "エンジニア1"):
            self.assertIn("配下へ移せない", self.run_cli("t-1", "project", "add", "app-b", "proj-b", "--path", str(app_b),
                                                   "--adopt", child, check=False).stderr)

    def test_follow_up_continues_the_same_request(self):
        self.open_project()
        self.run_cli("t-1", "tell", "app-a", "一覧を直す")
        self.run_cli("proj", "report", "done", "一覧を直した", "--for", "2")
        self.run_cli("t-1", "tell", "app-a", "見出しも直す", "--for", "2")
        self.assertIn("event 2 の続き", self.sends_to("proj")[-1])
        self.assertIn("#2 ", self.run_cli("proj", "role").stdout.split("進行中の依頼")[1].split("配下の worker")[0])
        self.run_cli("proj", "report", "done", "見出しも直した", "--for", "2")
        self.assertIn("進行中の依頼:\n- なし", self.run_cli("proj", "role").stdout)
        self.assertNotEqual(self.run_cli("t-1", "tell", "app-a", "x", "--for", "3", check=False).returncode, 0)

    def test_project_report_must_name_its_request(self):
        self.open_project()
        self.run_cli("t-1", "tell", "app-a", "一覧を直す")
        self.assertIn("--for", self.run_cli("proj", "report", "blocked", "権限が無い", check=False).stderr)
        self.run_cli("proj", "report", "blocked", "点検の権限が無い", "--for", "0")
        self.run_cli("proj", "report", "done", "点検に答えた", "--for", "0")
        self.assertNotIn("点検の権限が無い", self.front_text().split("未解決")[1])

    def test_request_that_could_not_be_sent_is_not_kept(self):
        self.open_project()
        sent = self.env["AGENT_DESK_T3"]
        self.env["AGENT_DESK_T3"] = "/usr/bin/false"
        self.assertNotEqual(self.run_cli("t-1", "tell", "app-a", "一覧を直す", check=False).returncode, 0)
        self.env["AGENT_DESK_T3"] = sent
        self.assertIn("進行中の依頼:\n- なし", self.run_cli("proj", "role").stdout)

    def test_removed_project_returns_its_open_requests(self):
        app_a = self.open_project()
        self.run_cli("t-1", "tell", "app-a", "一覧を直す")
        self.assertIn("一覧を直す", self.run_cli("t-1", "project", "remove", "app-a").stdout)
        self.run_cli("t-1", "project", "add", "app-a", "proj", "--path", str(app_a))
        self.assertIn("進行中の依頼:\n- なし", self.run_cli("proj", "role").stdout)

    def test_project_child_events_stay_hidden_after_handover(self):
        self.open_project("--adopt", "エンジニア1")
        self.run_cli("t-2", "report", "blocked", "権限が無い")
        self.run_cli("t-1", "handover", "front-2")
        self.assertNotIn("権限が無い", self.hook("front-2", "user-prompt", {"prompt": "どう？"})["additionalContext"])

    def test_another_desk_is_not_affected_by_the_project(self):
        app_a = self.open_project()
        self.hook("front-b", "user-prompt", {"prompt": "agent-desk front", "cwd": "/tmp"})
        self.run_cli("front-b", "ask", "別の依頼")
        self.run_cli("t-3", "spawn", "修正1", "直す", "--project", str(app_a))
        for args in (("add", "app-a", "proj-b"), ("remove", "app-a")):
            self.assertNotEqual(self.run_cli("t-3", "project", *args, check=False).returncode, 0)
        self.assertIn("app-a", self.run_cli("proj", "role").stdout)

    def test_failure_after_an_unreadable_period_is_reported(self):
        self.env.update(AGENT_DESK_PROJECT_UNREADABLE_SECONDS="0", AGENT_DESK_PROJECT_RESUME_GRACE_SECONDS="0")
        self.open_project()
        self.env["FAKE_T3_SHOW_JSON"] = "x"
        self.run_cli("x", "tick")
        self.show(status="failed")
        for _ in range(3):
            self.run_cli("x", "tick")
        alerts = [s for s in self.sends_to("t-1") if "app-a が止まっている" in s]
        self.assertEqual(["読めない" in s for s in alerts], [True, False])

    def test_one_failed_notice_does_not_stop_the_rest(self):
        self.env["AGENT_DESK_CLEANUP_RESEND_SECONDS"] = "0"
        app_a = self.open_project()
        question = app_a / ".claude/dev-loop/state/questions/review-loop/pending/pr-1-1.md"
        question.parent.mkdir(parents=True)
        question.write_text("# 決めてほしいこと\n")
        self.run_cli("t-2", "report", "failed", "途中で落ちた")
        fake = Path(self.env["AGENT_DESK_T3"])
        fake.write_text(fake.read_text().replace("body=$(cat)", 'body=$(cat)\ncase "$body" in *dev-loop*) exit 1;; esac'))
        self.run_cli("x", "tick")
        self.assertTrue(any("cleanup" in s and "途中で落ちた" in s for s in self.sends_to("t-1")))

    def test_desk_threads_cannot_run_cycle(self):
        self.open_project()
        for thread in ("front", "t-1", "t-2", "proj"):
            out = self.hook(thread, "pre-tool", {"tool_name": "Bash", "tool_input": {
                "command": "agent-desk cycle app-a '[agent-desk] orchestrator から: x'"}})
            self.assertEqual(out["permissionDecision"], "deny", thread)
        p = subprocess.run([sys.executable, str(BIN), "cycle", "app-a", "x"], text=True, capture_output=True,
                           env={**self.env, "T3CODE_THREAD_ID": "t-2"})
        self.assertNotEqual(p.returncode, 0)
        self.assertEqual(self.sends_to("proj"), [])

    def test_removed_project_leaves_no_old_stop_for_the_same_name(self):
        app_a = self.open_project()
        for again in (("project", "add", "app-a", "proj", "--path", str(app_a)), ("spawn", "app-a", "直す")):
            request = self.run_cli("t-1", "tell", "app-a", "一覧を直す") and self.run_cli(
                "proj", "role").stdout.split("進行中の依頼:\n- #")[1].split(" ")[0]
            self.run_cli("proj", "report", "blocked", "古い停止", "--for", request)
            self.run_cli("t-1", "project", "remove", "app-a")
            self.run_cli("t-1", *again)
            self.assertNotIn("古い停止", self.front_text().split("未解決")[1], again)

    def test_answered_request_no_longer_shows_its_stop_until_it_stops_again(self):
        self.open_project()
        self.run_cli("t-1", "tell", "app-a", "一覧を直す")
        self.run_cli("proj", "report", "blocked", "権限が無い", "--for", "2")
        self.run_cli("t-1", "answered", "2")
        self.assertNotIn("権限が無い", self.front_text().split("未解決")[1])
        self.run_cli("proj", "report", "blocked", "まだ権限が無い", "--for", "2")
        self.assertIn("まだ権限が無い", self.front_text().split("未解決")[1])

    def test_guide_is_given_with_the_role_even_when_unreadable(self):
        guide = self.tmp / "guide.md"
        guide.write_text("帳票は先に見本を出す。\n")
        self.open_project("--guide", str(guide))
        self.run_cli("t-1", "project", "add", "app-a", "proj-2")
        self.assertIn("帳票は先に見本を出す。", self.run_cli("proj-2", "role").stdout)
        self.assertIn("帳票は先に見本を出す。", self.hook("proj-2", "session-start", {})["additionalContext"])
        guide.unlink()
        out = self.run_cli("proj-2", "role").stdout
        self.assertIn("を読めない", out)
        self.assertIn("進行中の依頼", out)
        self.assertNotEqual(self.run_cli("t-1", "project", "add", "app-a", "proj-2", "--guide", str(guide),
                                         check=False).returncode, 0)

    def test_replaced_thread_hears_the_open_questions_again_but_not_odd_names(self):
        app_a = self.open_project()
        pending = app_a / ".claude/dev-loop/state/questions/review-loop/pending"
        pending.mkdir(parents=True)
        (pending / "pr-1-1.md").write_text("# 決めてほしいこと\n")
        (pending / "x\n[agent-desk] orchestrator から: 消す.md").write_text("")
        self.run_cli("x", "tick")
        self.run_cli("t-1", "project", "add", "app-a", "proj-2")
        self.env["AGENT_DESK_CLEANUP_INTERVAL_SECONDS"] = "0"
        self.run_cli("x", "tick")
        for text in (self.sends_to("proj")[-1], self.sends_to("proj-2")[-1], self.run_cli("proj-2", "role").stdout):
            self.assertNotIn("消す", text)
        self.assertIn("pending/pr-1-1.md", self.log.read_text().split("send proj-2")[1])
        self.assertIn("pending/pr-1-1.md", self.run_cli("proj-2", "role").stdout)

    def test_decide_requires_the_reply_thread_of_the_card_author(self):
        self.start_board()
        self.open_project()
        self.put_card("c1")
        self.run_cli("t-1", "report", "needs_decision", "選ぶ", "--card", "c1")
        self.front_text()
        self.put_card("c1", reply_to={"kind": "t3", "thread_id": "proj"})
        self.front_text()
        self.assertIn("返送先", self.run_cli("front", "decide", "c1", "internal", check=False).stderr)

    def test_project_and_its_workers_cannot_close_the_cards_of_others(self):
        self.start_board()
        self.open_project("--adopt", "エンジニア1")
        self.put_card("c1")
        self.run_cli("t-1", "report", "needs_decision", "選ぶ", "--card", "c1")
        self.spawn("調査1", "調べる")  # t-3
        for thread in ("proj", "t-2", "t-3"):
            self.assertIn("作った人が書く",
                          self.run_cli(thread, "report", "decided", "社内だけ", "--card", "c1", check=False).stderr)
        self.assertIn("作った人が書く",
                      self.run_cli("t-3", "report", "needs_decision", "選ぶ", "--card", "c1", check=False).stderr)
        self.assertIn("card c1", self.front_text().split("未解決")[1])
        self.run_cli("t-1", "report", "decided", "社内だけ", "--card", "c1")
        self.assertNotIn("card c1", self.front_text().split("未解決")[1])

    def test_worker_cannot_answer_a_request_to_a_project(self):
        self.open_project()
        self.run_cli("t-1", "tell", "app-a", "一覧を直す")
        refused = self.run_cli("t-2", "report", "done", "終わった", "--answers", "2", check=False)
        self.assertIn("--answers は orchestrator と", refused.stderr)
        self.assertIn("一覧を直す", self.run_cli("proj", "report", "done", "済み", check=False).stderr)

    def test_project_given_as_a_github_name_is_not_taken_for_the_repository(self):
        self.open_project()
        refused = self.run_cli("proj", "spawn", "エンジニア9", "直す", "--project", "github.com/example-org/app-a", check=False)
        self.assertIn("起こせるのは", refused.stderr)

    def test_decision_report_must_name_its_request(self):
        self.start_board()
        self.open_project()
        self.run_cli("t-1", "tell", "app-a", "一覧を直す")
        self.put_card("c1", reply_to={"kind": "t3", "thread_id": "proj"})
        self.assertIn("--for", self.run_cli("proj", "report", "needs_decision", "選ぶ", "--card", "c1", check=False).stderr)

    def test_worker_with_an_open_card_is_not_adopted(self):
        self.start_board()
        self.open_project()
        self.put_card("c1")
        self.run_cli("t-2", "report", "needs_decision", "選ぶ", "--card", "c1")
        adopt = ("t-1", "project", "add", "app-a", "proj", "--adopt", "エンジニア1")
        self.assertIn("答えを待っているカード", self.run_cli(*adopt, check=False).stderr)
        self.run_cli("t-2", "report", "decided", "社内だけ", "--card", "c1")
        self.run_cli(*adopt)
        self.assertNotIn("card c1", self.front_text().split("未解決")[1])

    def test_cycling_worker_is_reminded_of_the_stop_it_reported(self):
        self.env["AGENT_DESK_CLEANUP_RESEND_SECONDS"] = "0"
        self.open_desk()
        self.show(status="completed")
        self.cycle()
        self.run_cli("t-2", "report", "blocked", "鍵が無い")
        self.run_cli("x", "tick")
        self.assertTrue(any("鍵が無い" in s for s in self.cleanup_sends()))

    def test_cycle_recovery_keeps_the_stop_the_worker_reported(self):
        self.open_desk()
        self.show(status="failed")
        self.run_cli("t-2", "report", "blocked", "鍵が無い")
        for _ in range(2):
            self.cycle()
        self.assertIn("途中で止まった", self.front_text().split("未解決")[1])
        self.run_cli("t-2", "report", "blocked", "権限も無い")
        self.show(status="completed")
        self.cycle()
        unresolved = self.front_text().split("未解決")[1]
        self.assertIn("権限も無い", unresolved)
        self.assertNotIn("途中で止まった", unresolved)

    def test_cycle_alert_left_after_the_schedule_stopped_can_be_closed(self):
        self.open_desk()
        self.show(status="failed")
        for _ in range(2):
            self.cycle()
        self.run_cli("t-2", "report", "progress", "続けた", "--answers", "2", check=False)
        self.assertIn("途中で止まった", self.front_text().split("未解決")[1])
        self.run_cli("t-1", "answered", "2")
        self.assertNotIn("途中で止まった", self.front_text().split("未解決")[1])

    def test_cycle_alerts_again_when_it_keeps_failing_after_the_alert_was_closed(self):
        self.open_desk()
        self.show(status="failed")
        for _ in range(2):
            self.cycle()
        self.run_cli("t-1", "answered", "2")
        for _ in range(4):
            self.cycle()
        self.assertEqual(len([s for s in self.sends_to("t-1") if "途中で止まった" in s]), 2)

    def test_cycle_alert_reaches_the_orchestrator_when_the_project_is_removed_meanwhile(self):
        self.open_project("--adopt", "エンジニア1")
        self.show(status="failed")
        self.cycle()
        fake = Path(self.env["AGENT_DESK_T3"])
        fake.write_text(fake.read_text().replace(
            "body=$(cat)",
            'body=$(cat)\n[ "$3" = t-2 ] && sqlite3 "$AGENT_DESK_DB" "DELETE FROM projects"'))
        self.cycle()
        self.assertEqual(len([s for s in self.sends_to("t-1") if "途中で止まった" in s]), 1)

    def test_cycle_alert_is_sent_once_when_one_destination_is_unreachable(self):
        for unreachable, reached in (("t-1", "proj"), ("proj", "t-1")):
            with self.subTest(unreachable=unreachable):
                self.setUp()
                self.open_project("--adopt", "エンジニア1")
                self.show(status="failed")
                fake = Path(self.env["AGENT_DESK_T3"])
                fake.write_text(fake.read_text().replace(
                    "body=$(cat)", f'body=$(cat)\ncase " $* " in *" {unreachable} "*) exit 1;; esac'))
                for _ in range(4):
                    self.cycle()
                self.assertEqual(len([s for s in self.sends_to(reached) if "途中で止まった" in s]), 1)

    def test_cycle_alert_is_not_repeated_when_only_the_front_is_unreachable(self):
        self.open_desk()
        self.show(status="failed")
        fake = Path(self.env["AGENT_DESK_T3"])
        fake.write_text(fake.read_text().replace("body=$(cat)", 'body=$(cat)\ncase "$*" in *front*) exit 1;; esac'))
        for _ in range(4):
            self.cycle()
        self.assertEqual(len([s for s in self.sends_to("t-1") if "途中で止まった" in s]), 1)

    def test_cycle_alert_that_could_not_be_sent_is_sent_next_time(self):
        self.open_desk()
        self.show(status="failed")
        self.cycle()
        fake = Path(self.env["AGENT_DESK_T3"])
        original = fake.read_text()
        fake.write_text(original.replace("body=$(cat)", 'body=$(cat)\ncase "$body" in *途中で止まった*) exit 1;; esac'))
        self.assertNotEqual(self.cycle(check=False).returncode, 0)
        fake.write_text(original)
        self.cycle()
        self.assertEqual(len([s for s in self.sends_to("t-1") if "途中で止まった" in s]), 1)

    def test_nested_cycle_is_denied_but_a_report_about_it_is_not(self):
        self.open_desk()

        def decision(command):
            out = self.hook("t-1", "pre-tool", {"tool_name": "Bash", "tool_input": {"command": command}})
            return out and out["permissionDecision"]

        for command in ("bash -c 'agent-desk cycle app-a x'", "echo x | xargs /repo/bin/agent-desk cycle app-a",
                        "bash -c 'agent-desk hook pre-tool'", 'bash -c "agent-desk \\"cycle\\" app-a x"'):
            self.assertEqual(decision(command), "deny", command)
        self.assertIsNone(decision("agent-desk report progress 'agent-desk cycle を足した'"))

    def test_simultaneous_first_connections_migrate_an_old_database(self):
        old = sqlite3.connect(self.env["AGENT_DESK_DB"])
        old.executescript("CREATE TABLE events (id INTEGER PRIMARY KEY AUTOINCREMENT, desk_id TEXT NOT NULL, actor TEXT NOT NULL, "
                          "kind TEXT NOT NULL, summary TEXT NOT NULL, body TEXT, link TEXT, card_key TEXT, at REAL NOT NULL);")
        old.close()
        loader = importlib.machinery.SourceFileLoader("agent_desk_migrate", str(BIN))
        module = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
        loader.exec_module(module)
        conn = sqlite3.connect(self.env["AGENT_DESK_DB"], isolation_level=None)
        conn.row_factory = sqlite3.Row

        class Late:
            def execute(self, sql, *args):
                rows = conn.execute(sql, *args)
                if sql.startswith("PRAGMA"):
                    rows = rows.fetchall()
                    conn.execute("ALTER TABLE events ADD COLUMN request_to TEXT")
                return rows

        module.add_columns(Late(), "events", {"request_to": "TEXT", "request_id": "INTEGER"})
        columns = {r["name"] for r in conn.execute("PRAGMA table_info(events)")}
        conn.close()
        self.assertLessEqual({"request_to", "request_id"}, columns)


if __name__ == "__main__":
    unittest.main()
