import json
import sqlite3
import sys
import time
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from desk_case import DeskCase  # noqa: E402

ROOT_TS = "1700000000.000100"
THREAD = f"https://example.slack.com/archives/C0EXAMPLE1/p{ROOT_TS.replace('.', '')}"


def reply_url(at: float, root: str = ROOT_TS, channel: str = "C0EXAMPLE1") -> str:
    return (f"https://example.slack.com/archives/{channel}/p{int(at)}000200"
            f"?thread_ts={root}&cid={channel}")


class SweepCase(DeskCase):
    def setUp(self) -> None:
        super().setUp()
        (self.tmp / "intake.py").write_text("")
        self.env["AGENT_DESK_INTAKE_SCRIPT"] = str(self.tmp / "intake.py")
        self.env["AGENT_DESK_INTAKE_SWEEP_SECONDS"] = "0"
        self.path = str(self.git_repo("app-a"))
        self.open_desk()
        self.run_cli("t-1", "project", "add", "受付係", "proj", "--path", self.path, "--intake")
        self.run_cli("proj", "spawn", "見回り1", "見回りの担当", "--project", self.path)

    def assign(self) -> None:
        self.run_cli("proj", "sweep", "assign", "見回り1")

    def intake(self, check=True):
        return self.run_cli("x", "intake", check=check)

    def asked(self) -> list[str]:
        return [s for s in self.sends_to("t-3") if s.startswith("[agent-desk] sweep:")]

    def warnings(self, thread: str) -> list[str]:
        return [s for s in self.sends_to(thread) if "sweep を頼めない" in s]

    def db(self, sql: str, *args) -> None:
        with sqlite3.connect(self.env["AGENT_DESK_DB"]) as conn:
            conn.execute(sql, args)

    def mark(self, name: str, *threads: str) -> None:
        Path(f"{self.log}.{name}").write_text("\n".join(threads) + "\n")

    def unmark(self, name: str) -> None:
        Path(f"{self.log}.{name}").unlink()


class SweepRequestTest(SweepCase):
    def test_sweep_goes_only_to_the_sweeper(self) -> None:
        self.assign()
        self.intake()
        self.assertEqual(len(self.asked()), 1)
        self.assertFalse([s for s in self.sends_to("proj") if "sweep" in s])
        self.assertFalse([s for s in self.sends_to("t-1") if "sweep" in s])

    def test_sweep_is_asked_once_per_interval(self) -> None:
        self.env["AGENT_DESK_INTAKE_SWEEP_SECONDS"] = "3600"
        self.assign()
        self.intake()
        self.intake()
        self.assertEqual(len(self.asked()), 1)

    def test_only_the_sweeper_reads_the_sweep_guide(self) -> None:
        guide = "# agent-desk: 見回り"
        self.assertNotIn(guide, self.run_cli("t-3", "role").stdout)
        self.assign()
        self.assertIn(guide, self.run_cli("t-3", "role").stdout)
        self.assertNotIn(guide, self.run_cli("t-2", "role").stdout)

    def test_receiver_is_told_when_there_is_no_sweeper(self) -> None:
        self.intake()
        self.assertIn("担当が決まっていない", self.warnings("proj")[0])

    def test_receiver_is_told_when_the_sweeper_is_closed(self) -> None:
        self.assign()
        self.run_cli("proj", "settled", "見回り1")
        self.intake()
        self.assertIn("片付け済み", self.warnings("proj")[0])
        self.assertEqual(self.asked(), [])

    def test_receiver_is_told_when_the_sweeper_cannot_be_read_or_reached(self) -> None:
        self.assign()
        self.mark("unreadable", "t-3")
        self.intake()
        self.assertIn("読めない", self.warnings("proj")[0])
        self.unmark("unreadable")
        self.mark("nosend-to", "t-3")
        self.intake()
        self.assertIn("始められなかった", self.warnings("proj")[1])

    def test_orchestrator_is_told_when_the_receiver_cannot_be_reached_either(self) -> None:
        self.mark("nosend-to", "proj")
        self.intake()
        self.assertEqual(len(self.warnings("t-1")), 1)

    def test_range_before_the_first_assignment_is_not_lost(self) -> None:
        self.db("UPDATE desks SET sweep_at=?", datetime(2026, 1, 5, 9, 0).timestamp())
        self.intake()
        self.intake()
        self.assign()
        self.intake()
        self.assertIn("2026-01-05 09:00 から今まで", self.asked()[0])

    def test_failed_warning_is_sent_again_on_the_next_run(self) -> None:
        self.env["AGENT_DESK_INTAKE_SWEEP_SECONDS"] = "3600"
        self.mark("nosend")
        self.assertNotEqual(self.intake(check=False).returncode, 0)
        self.unmark("nosend")
        self.intake()
        self.assertEqual(len(self.warnings("proj")), 1)

    def test_running_sweep_is_not_asked_again_and_is_asked_when_it_ends(self) -> None:
        self.assign()
        self.mark("running", "t-3")
        self.intake()
        self.assertEqual(self.asked(), [])
        self.unmark("running")
        self.intake()
        self.assertEqual(len(self.asked()), 1)

    def test_long_running_sweep_is_reported_once(self) -> None:
        self.env["AGENT_DESK_SWEEP_STUCK_SECONDS"] = "0"
        self.assign()
        self.mark("running", "t-3")
        for _ in range(3):
            self.intake()
        self.assertEqual(len([s for s in self.sends_to("proj") if "終わらない" in s]), 1)

    def test_range_moves_on_only_after_done(self) -> None:
        self.assign()
        self.db("UPDATE desks SET sweep_since=?", datetime(2026, 1, 5, 9, 0).timestamp())
        self.intake()
        self.intake()
        self.assertTrue(all("2026-01-05 09:00 から今まで" in s for s in self.asked()))
        self.run_cli("t-3", "sweep", "done", "新着0件、閉じたカード0件")
        self.intake()
        self.assertEqual(len(self.asked()), 3)
        self.assertNotIn("2026-01-05", self.asked()[-1])

    def test_sweep_without_done_twice_is_reported(self) -> None:
        self.assign()
        for _ in range(3):
            self.intake()
        self.assertTrue([s for s in self.sends_to("proj") if "2回続けて途中で止まった" in s])

    def test_done_does_not_wake_the_receiver(self) -> None:
        self.assign()
        self.intake()
        before = len(self.sends())
        self.run_cli("t-3", "sweep", "done", "新着0件")
        self.assertEqual(len(self.sends()), before)

    def test_new_sweeper_takes_over_the_unfinished_range(self) -> None:
        self.assign()
        self.db("UPDATE desks SET sweep_since=?", datetime(2026, 1, 5, 9, 0).timestamp())
        self.intake()
        self.run_cli("proj", "settled", "見回り1")
        self.run_cli("proj", "spawn", "見回り2", "見回りの担当", "--project", self.path)
        self.run_cli("proj", "sweep", "assign", "見回り2")
        self.intake()
        self.assertIn("2026-01-05 09:00 から今まで", self.sends_to("t-4")[-1])

    def test_model_is_reset_to_the_worker_default(self) -> None:
        self.assign()
        self.show(status="completed", model="claude-opus-5-6")
        self.intake()
        configured = [line for line in self.log.read_text().splitlines() if line.startswith("configure")]
        self.assertEqual(len(configured), 1)
        self.assertIn("t-3 --provider claudeAgent --model sonnet", configured[0])
        self.show(status="completed", model="claude-sonnet-5-6")
        self.intake()
        self.assertEqual(self.log.read_text().count("configure"), 1)
        self.assertEqual(len(self.asked()), 2)

    def test_idle_sweeper_is_not_a_cleanup_candidate(self) -> None:
        self.assign()
        self.intake()
        self.run_cli("t-3", "sweep", "done", "新着0件")
        self.db("UPDATE sessions SET cycle_at=1")
        self.show(status="completed", updatedAt="2026-01-01T00:00:00Z")
        self.run_cli("x", "tick")
        self.assertFalse([s for s in self.sends_to("proj") if "見回り1" in s and "cleanup" in s])

    def test_other_workers_cannot_assign_or_use_sweep(self) -> None:
        self.assertNotEqual(self.run_cli("t-2", "sweep", "assign", "見回り1", check=False).returncode, 0)
        self.assign()
        for args in (("cards",), ("done", "x"), ("close", "c1", "--reply", THREAD, "--reason", "x")):
            self.assertIn("見回りの担当だけ", self.run_cli("t-2", "sweep", *args, check=False).stderr)


class SweepWaitTest(SweepCase):
    def setUp(self) -> None:
        super().setUp()
        self.assign()

    def sweep(self, *args, check=True):
        return self.run_cli("t-3", "sweep", *args, check=check)

    def test_wait_is_listed_until_answered(self) -> None:
        self.sweep("wait", THREAD, "--what", "架空さんにレビューを依頼")
        self.sweep("wait", THREAD, "--what", "架空さんに承認を依頼")
        listed = self.sweep("waits").stdout
        self.assertEqual(listed.count(THREAD), 1)
        self.assertIn("承認を依頼", listed)
        self.sweep("answered", THREAD)
        self.assertNotIn(THREAD, self.sweep("waits").stdout)

    def test_answered_wait_does_not_come_back(self) -> None:
        self.assertIn("まだ1件も", self.sweep("waits").stdout)
        self.sweep("wait", THREAD, "--what", "レビューを依頼")
        self.sweep("answered", THREAD)
        self.sweep("wait", THREAD, "--what", "レビューを依頼")
        self.assertEqual(self.sweep("waits").stdout.strip(), "返事待ちの投稿は無い。")

    def test_wait_is_read_in_full_until_a_sweep_finishes(self) -> None:
        self.sweep("wait", THREAD, "--what", "レビューを依頼")
        self.assertIn("全部読む", self.sweep("waits").stdout)
        self.sweep("done", "新着0件")
        self.assertNotIn("全部読む", self.sweep("waits").stdout)

    def test_old_wait_is_shown_once_more_then_drops_off(self) -> None:
        self.sweep("wait", THREAD, "--what", "レビューを依頼")
        self.sweep("done", "新着0件")
        self.db("UPDATE sweep_waits SET added_at=?", time.time() - 15 * 86400)
        self.assertIn("期限切れ", self.sweep("waits").stdout)
        self.sweep("done", "新着0件")
        self.assertNotIn(THREAD, self.sweep("waits").stdout)

    def test_only_a_slack_link_and_only_the_sweeper(self) -> None:
        self.assertIn("Slack の投稿のリンクではない",
                      self.sweep("wait", "https://example.com/x", "--what", "x", check=False).stderr)
        self.assertIn("見回りの担当だけ", self.run_cli("t-2", "sweep", "waits", check=False).stderr)


class SweepCardTest(SweepCase):
    def setUp(self) -> None:
        super().setUp()
        self.assign()
        self.start_board()
        self.put("c1")
        self.reply = reply_url(time.time() + 60)

    def put(self, key: str, **card) -> None:
        self.put_card(key, **{"sources": [{"label": "元の投稿", "url": THREAD}],
                              "reply_to": {"kind": "t3", "thread_id": "proj"}, **card})

    def close(self, key="c1", url=None, check=True):
        return self.run_cli("t-3", "sweep", "close", key, "--reply", url or self.reply,
                            "--reason", "社内だけでよいと返信している", check=check)

    def tell(self, url: str):
        return self.run_cli("t-3", "sweep", "tell", "c1", "--post", url, "--reason", "期限だけに答えている")

    def card(self, key="c1") -> dict:
        return self.board_call("GET", key)[1]["card"]

    def assert_refused(self, message: str, key="c1", url=None) -> None:
        self.assertIn(message, self.close(key, url, check=False).stderr)
        self.assertEqual(self.sends_to("proj"), [])

    def test_close_leaves_the_reason_and_tells_the_owner(self) -> None:
        self.run_cli("proj", "report", "needs_decision", "公開範囲", "--card", "c1", "--for", "0")
        self.close()
        card = self.card()
        self.assertEqual(card["state"], "withdrawn")
        self.assertIsNone(card["decision_option"])
        for text in ("社内だけでよいと返信している", self.reply):
            self.assertIn(text, card["withdraw_reason"])
        told, = [s for s in self.sends_to("proj") if "見回りがカードを閉じた" in s]
        for text in ("[card c1]", self.reply, "承認したという意味ではない"):
            self.assertIn(text, told)
        self.assertNotIn("c1", self.run_cli("t-1", "status").stdout.split("最近の events")[0].split("未解決:")[1])

    def test_close_can_be_repeated_until_the_owner_is_told(self) -> None:
        self.mark("nosend")
        self.assertIn("もう一度実行する", self.close(check=False).stderr)
        self.assertEqual(self.card()["state"], "withdrawn")
        self.unmark("nosend")
        self.close()
        self.assertEqual(len([s for s in self.sends_to("proj") if "見回りがカードを閉じた" in s]), 1)
        self.assertIn("答え待ちではない", self.close(check=False).stderr)

    def test_board_refuses_to_withdraw_a_card_updated_since_it_was_read(self) -> None:
        before = self.card()["updated_at"]
        self.put("c1", title="問いを直した件")
        status, _ = self.board_call("POST", "c1", "withdraw", {"expected_updated_at": before})
        self.assertEqual((status, self.card()["state"]), (409, "open"))

    def test_registering_again_reopens_a_closed_card(self) -> None:
        self.close()
        self.put("c1")
        self.assertEqual((self.card()["state"], self.card()["withdraw_reason"]), ("open", None))

    def test_reply_outside_the_card_thread_does_not_close(self) -> None:
        later = time.time() + 60
        self.assert_refused("指すスレッドへの返信ではない", url=reply_url(later, root="1700000001.000100"))
        self.assert_refused("指すスレッドへの返信ではない", url=reply_url(later, channel="C0EXAMPLE2"))
        self.assertEqual(self.card()["state"], "open")

    def test_thread_linked_only_from_the_message_body_does_not_count(self) -> None:
        self.put("c2", sources=[], outbound=[{"channel": "slack", "to": "架空さん", "body": f"参考: {THREAD}"}])
        self.assert_refused("指すスレッドへの返信ではない", key="c2")

    def test_thread_written_as_channel_and_ts_in_the_destination_counts(self) -> None:
        self.put("c2", sources=[], outbound=[{"channel": "slack", "to": f"C0EXAMPLE1 のスレッド {ROOT_TS}", "body": "承知しました"}])
        self.close("c2")
        self.assertEqual(self.card("c2")["state"], "withdrawn")

    def test_thread_linked_only_from_the_background_does_not_count(self) -> None:
        self.put("c2", sources=[], context=f"参考の別件: {THREAD}")
        self.assert_refused("指すスレッドへの返信ではない", key="c2")

    def test_reply_before_the_last_update_or_in_the_future_does_not_close(self) -> None:
        self.assert_refused("より前にある", url=reply_url(time.time() - 60))
        self.assert_refused("先の日時", url=reply_url(time.time() + 3600))
        self.assertEqual(self.card()["state"], "open")

    def test_cards_that_are_not_waiting_for_an_answer_are_left_alone(self) -> None:
        self.put("work", owner="external", waiting_on="架空商事", next_action="返事を待つ")
        self.assert_refused("答え待ちではない", key="work")
        self.assert_refused("答え待ちではない", key="missing")
        self.board_call("POST", "c1", "withdraw")
        self.assert_refused("答え待ちではない")

    def test_reply_must_be_a_slack_link(self) -> None:
        self.assert_refused("Slack の投稿のリンクではない", url="https://example.com/archives/C0EXAMPLE1/p1700000000000100")

    def test_tell_keeps_the_card_open_and_tells_once_per_post(self) -> None:
        self.tell(self.reply)
        self.tell(self.reply.split("&")[0])
        self.assertEqual(len([s for s in self.sends_to("proj") if "期限だけに答えている" in s]), 1)
        self.assertEqual(self.card()["state"], "open")
        self.tell(reply_url(time.time() + 120))
        self.assertEqual(len([s for s in self.sends_to("proj") if "期限だけに答えている" in s]), 2)

    def test_orchestrator_is_told_when_the_owner_cannot_be_reached(self) -> None:
        self.mark("nosend-to", "proj")
        self.close()
        self.assertTrue([s for s in self.sends_to("t-1") if "見回りがカードを閉じた" in s and "送れなかった" in s])

    def test_cards_lists_only_waiting_cards_with_a_slack_thread(self) -> None:
        self.put("no-link", title="リンクの無い件", sources=[])
        self.put("work", title="作業の記録", owner="external", waiting_on="架空商事", next_action="返事を待つ")
        self.tell(self.reply)
        listed = self.run_cli("t-3", "sweep", "cards").stdout
        for text in ("[card c1]", THREAD, "誰に見せるか", self.reply.split("?")[0]):
            self.assertIn(text, listed)
        for text in ("[card work]", "架空商事"):
            self.assertIn(text, listed)
        self.assertNotIn("no-link", listed)

    def test_reply_to_an_external_wait_is_told_to_the_owner(self) -> None:
        self.put("work", owner="external", waiting_on="架空商事", next_action="返事を待つ")
        self.run_cli("t-3", "sweep", "tell", "work", "--post", self.reply, "--reason", "承認したと返信している")
        self.assertEqual(len([s for s in self.sends_to("proj") if "承認したと返信している" in s]), 1)
        self.assertEqual(self.card("work")["state"], "open")

    def test_each_new_reaction_on_the_same_post_is_told(self) -> None:
        self.put("work", owner="external", waiting_on="架空商事", next_action="返事を待つ")
        for reaction, reason in (("eyes:U1", "見ると反応した"), ("done:U1", "終わったと反応した"), ("done:U1", "二度目")):
            self.run_cli("t-3", "sweep", "tell", "work", "--post", self.reply, "--reaction", reaction, "--reason", reason)
        told = "".join(self.sends_to("proj"))
        self.assertIn("終わったと反応した", told)
        self.assertNotIn("二度目", told)

    def test_workers_cannot_run_the_card_commands_directly(self) -> None:
        for thread in ("t-2", "t-3"):
            for command in ("bin/decision-inbox put c.json", "bin/decision-inbox withdraw c1", "bin/decision-inbox retry c1",
                            "bin/decision-inbox --url http://127.0.0.1:1 withdraw c1", '"bin/decision-inbox" "withdraw" c1',
                            "bin/decision-inbox \\\n  --ur 'http://127.0.0.1:1' withdraw c1"):
                out = self.hook(thread, "pre-tool", {"tool_name": "Bash", "tool_input": {"command": command}})
                self.assertEqual(out["permissionDecision"], "deny", (thread, command))
            for command in ("bin/decision-inbox show c1", "cat bin/decision-inbox\ngrep -n retry README.md"):
                self.assertIsNone(self.hook(thread, "pre-tool", {"tool_name": "Bash", "tool_input": {"command": command}}))
        self.assertIsNone(self.hook("proj", "pre-tool", {"tool_name": "Bash", "tool_input": {
            "command": "bin/decision-inbox withdraw c1"}}))


if __name__ == "__main__":
    import unittest
    unittest.main()
