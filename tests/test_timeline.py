from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
import sys
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from desk_case import ROOT, DeskCase  # noqa: E402
from app.timeline import _link_label  # noqa: E402

GOAL = "架空の目的"
TASK = "scheduled-task:test:1"


def minute(**delta: int) -> str:
    return (datetime.now() + timedelta(**delta)).strftime("%Y-%m-%dT%H:%M")


def day(offset: int = 0) -> str:
    return (date.today() + timedelta(days=offset)).isoformat()


def utc(local: str) -> str:
    return datetime.fromisoformat(local).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")


class StepCase(DeskCase):
    def setUp(self) -> None:
        super().setUp()
        self.start_board()
        self.t3_db = self.tmp / "t3-state.sqlite"
        self.board.t3_state_db = self.t3_db
        with sqlite3.connect(self.t3_db) as conn:
            conn.execute("CREATE TABLE scheduled_tasks (task_id TEXT PRIMARY KEY, enabled INTEGER, schedule_json TEXT, "
                         "next_run_at TEXT, last_run_at TEXT, last_run_status TEXT, last_run_error TEXT)")
        self.open_desk()
        self.seed_goal_without_parts("g1", GOAL)
        self.run_cli("t-1", "goal", "put", "g1", GOAL)

    def schedule(self, run_at: str, *, task: str = TASK, **columns) -> None:
        row = {"task_id": task, "enabled": 1, "schedule_json": json.dumps({"type": "once", "runAt": utc(run_at)}),
               "next_run_at": utc(run_at), "last_run_at": None, "last_run_status": "never", "last_run_error": None, **columns}
        with sqlite3.connect(self.t3_db) as conn:
            conn.execute(f"INSERT OR REPLACE INTO scheduled_tasks({', '.join(row)}) VALUES ({', '.join('?' * len(row))})",
                         tuple(row.values()))

    def delete_schedule(self, task: str = TASK) -> None:
        with sqlite3.connect(self.t3_db) as conn:
            conn.execute("DELETE FROM scheduled_tasks WHERE task_id = ?", (task,))

    def set_step(self, step: int, **columns) -> None:
        with sqlite3.connect(self.tmp / "board.sqlite3") as conn:
            conn.execute(f"UPDATE goal_steps SET {', '.join(f'{name} = ?' for name in columns)} WHERE id = ?",
                         (*columns.values(), step))

    def step(self, *args: str, thread: str = "t-1", check: bool = True) -> subprocess.CompletedProcess:
        return self.run_cli(thread, "goal", "step", *args, check=check)

    def add(self, title: str, *args: str) -> None:
        self.step("add", "g1", title, *args)

    def refused(self, *args: str) -> str:
        p = self.step(*args, check=False)
        self.assertNotEqual(p.returncode, 0, p.stdout)
        return p.stderr

    def timeline(self, key: str = "g1") -> dict:
        return self.board_get(f"/api/goals/{key}")[1]["goal"]["timeline"]

    def only(self) -> dict:
        rows = self.timeline()["upcoming"]
        self.assertEqual(len(rows), 1, rows)
        return rows[0]

    def summary(self, key: str = "g1") -> dict:
        return next(g for g in self.board_get("/api/board?tab=active")[1]["goals"] if g["key"] == key)["timeline"]

    def assert_row(self, state: str, problem: str | None) -> dict:
        row = self.only()
        self.assertEqual((row["state"], row["problem"] and row["problem"]["kind"]), (state, problem), row)
        return row


class TimelineViewTest(StepCase):
    def test_goal_without_steps_has_no_timeline(self) -> None:
        self.assertNotIn("timeline", self.board_get("/api/goals/g1")[1]["goal"])

    def test_date_without_schedule_or_card_is_flagged_until_covered(self) -> None:
        self.add("架空の資料を出す", "--at", day(3))
        self.assert_row("planned", "uncovered")
        self.step("set", "g1", "1", "--next-check", day(1))
        self.assert_row("planned", None)

    def test_board_shows_a_segment_per_step_and_marks_the_users_turn(self) -> None:
        self.add("架空の資料を出す", "--at", day(1), "--next-check", day(1))
        self.add("架空の承認をもらう", "--at", day(2), "--next-check", day(2))
        self.step("set", "g1", "2", "--needs-user", "yes")
        self.assertIn("利用者の番", self.step("list", "g1").stdout)
        self.step("done", "g1", "1", "出した")
        self.assertEqual(self.summary()["track"], [{"state": "done", "needs_user": False}, {"state": "planned", "needs_user": True}])

    def test_overdue_boundaries_for_day_and_minute(self) -> None:
        self.add("架空の作業", "--at", day(-1), "--next-check", day(5))
        for at, state, problem in ((day(0), "planned", None), (day(-1), "stopped", "overdue"), (minute(minutes=-50), "planned", None),
                                   (minute(minutes=-61), "stopped", "overdue")):
            with self.subTest(at=at):
                self.set_step(1, at=at)
                self.assert_row(state, problem)

    def test_schedule_gives_the_time_and_follows_changes(self) -> None:
        self.schedule(minute(days=2))
        self.add("架空の連絡をする", "--schedule", TASK)
        self.assertEqual(self.assert_row("scheduled", None)["at"], minute(days=2))
        self.schedule(minute(days=4))
        self.assertEqual(self.only()["at"], minute(days=4))
        self.delete_schedule()
        self.assertEqual(self.assert_row("stopped", "schedule_missing")["at"], minute(days=4))

    def test_schedule_added_later_replaces_the_old_date(self) -> None:
        self.add("架空の作業", "--at", day(-1))
        self.schedule(minute(days=2))
        self.step("set", "g1", "1", "--schedule", TASK)
        self.assertEqual(self.assert_row("scheduled", None)["at"], minute(days=2))
        self.assertIn("予約の時刻", self.refused("set", "g1", "1", "--at", day(5)))

    def test_schedule_record_of_unknown_shape_does_not_break_the_board(self) -> None:
        self.schedule(minute(days=1))
        self.add("架空の作業", "--schedule", TASK)
        self.schedule(minute(days=1), schedule_json='{"type": "once", "runAt": null}')
        self.assertIn("予約の今の状態を読めない", self.assert_row("scheduled", None)["notes"])

    def test_finished_schedule_never_completes_the_step(self) -> None:
        at = minute(minutes=-10)
        self.schedule(minute(days=1))
        self.add("架空の連絡をする", "--schedule", TASK)
        self.schedule(at, next_run_at=None, last_run_at=utc(at), last_run_status="succeeded")
        self.assertIn("予約は動いた。結果の報告待ち", self.assert_row("doing", None)["notes"])
        # T3 は無事に終わった1回だけの予約を消す
        self.delete_schedule()
        self.assertIn("予約は動いた。結果の報告待ち", self.assert_row("doing", None)["notes"])
        self.set_step(1, schedule_at=minute(hours=-2))
        self.assertEqual(self.assert_row("stopped", "overdue")["problem"]["text"], "予約は動いたが、結果の報告が無い")
        self.step("done", "g1", "1", "架空の相手から受け取りの返事が来た")
        timeline = self.timeline()
        self.assertEqual(timeline["upcoming"], [])
        self.assertEqual(timeline["past"][0]["notes"], ["架空の相手から受け取りの返事が来た"])

    def test_broken_schedules_stop_the_step(self) -> None:
        self.schedule(minute(days=1))
        self.add("架空の連絡をする", "--schedule", TASK, "--next-check", day(1))
        past = minute(minutes=-5)
        cases = (({"next_run_at": None, "last_run_at": utc(past), "last_run_status": "failed", "last_run_error": "架空の失敗"},
                  "schedule_failed"),
                 ({"next_run_at": None, "enabled": 0}, "schedule_off"), ({"next_run_at": None}, "schedule_missed"))
        for columns, problem in cases:
            with self.subTest(problem):
                self.schedule(past, **columns)
                self.assertTrue(self.assert_row("stopped", problem)["problem"]["notify"])

    def test_manual_early_run_does_not_use_up_the_schedule(self) -> None:
        self.schedule(minute(days=1), last_run_at=utc(minute(minutes=-5)), last_run_status="failed")
        self.add("架空の連絡をする", "--schedule", TASK)
        self.assert_row("scheduled", None)

    def test_unreadable_t3_is_not_reported_as_a_missing_schedule(self) -> None:
        self.schedule(minute(days=1))
        self.add("架空の連絡をする", "--schedule", TASK)
        self.t3_db.unlink()
        self.assertIn("予約の今の状態を読めない", self.assert_row("scheduled", None)["notes"])
        self.assertIn("T3 の予約を読めない", self.refused("add", "g1", "別の連絡", "--schedule", TASK))

    def test_only_existing_one_time_schedules_are_accepted(self) -> None:
        self.assertIn("T3 にありません", self.refused("add", "g1", "架空の連絡", "--schedule", "nope"))
        self.schedule(minute(days=1), schedule_json=json.dumps({"type": "interval", "everyMs": 60000}))
        self.assertIn("繰り返しの予約", self.refused("add", "g1", "架空の連絡", "--schedule", TASK))

    def test_card_on_a_step_is_linked_and_answer_is_not_completion(self) -> None:
        self.put_card("c1")
        self.add("架空の承認をもらう", "--at", day(2), "--card", "c1")
        self.assertEqual(self.board_get("/api/goals/g1")[1]["goal"]["card_keys"], ["c1"])
        self.assertIn("判断待ち", self.assert_row("doing", None)["notes"])
        before = self.summary()["digest"]
        self.board_call("POST", "c1", "decide", {"option": "internal"})
        self.wait_state("c1", "delivered")
        self.assertIn("判断済み。結果の報告待ち", self.assert_row("doing", None)["notes"])
        self.assertNotEqual(self.summary()["digest"], before)

    def test_withdrawn_card_no_longer_covers_the_step(self) -> None:
        self.put_card("c1")
        self.add("架空の承認をもらう", "--at", day(2), "--card", "c1")
        self.board_call("POST", "c1", "withdraw", {})
        self.assert_row("planned", "uncovered")

    def test_open_card_stays_upcoming_after_its_step_is_done(self) -> None:
        self.put_card("c1")
        self.add("架空の承認をもらう", "--card", "c1")
        self.step("done", "g1", "1", "確かめた")
        self.assertEqual((self.only()["card"]["key"], self.only()["notes"]), ("c1", ["判断待ち"]))

    def test_card_used_by_an_unfinished_step_cannot_move_to_another_goal(self) -> None:
        self.put_card("c1")
        self.add("架空の承認をもらう", "--at", day(2), "--card", "c1")
        self.seed_goal_without_parts("g2", "別の目的")
        self.run_cli("t-1", "goal", "put", "g2", "別の目的")
        p = self.run_cli("t-1", "goal", "link", "g2", "c1", "--move", check=False)
        self.assertIn("先に工程からカードを外してください", p.stderr)
        self.assert_row("doing", None)
        self.step("set", "g1", "1", "--card", "none")
        self.run_cli("t-1", "goal", "link", "g2", "c1", "--move")

    def test_card_of_a_cancelled_goal_can_move(self) -> None:
        self.put_card("c1")
        self.add("架空の承認をもらう", "--card", "c1")
        self.run_cli("t-1", "goal", "cancel", "g1", "--reason", "要らなくなった")
        self.seed_goal_without_parts("g2", "別の目的")
        self.run_cli("t-1", "goal", "put", "g2", "別の目的")
        self.run_cli("t-1", "goal", "link", "g2", "c1", "--move")
        self.assertEqual(self.board_get("/api/goals/g2")[1]["goal"]["card_keys"], ["c1"])

    def test_other_cards_of_the_goal_appear_by_themselves(self) -> None:
        self.add("架空の作業", "--at", day(3), "--next-check", day(1))
        for key in ("open", "answered", "withdrawn"):
            self.put_card(key, title=f"カード {key}", **({"deadline": day(1)} if key == "open" else {}))
            self.run_cli("t-1", "goal", "link", "g1", key)
        self.board_call("POST", "answered", "decide", {"option": "internal"})
        self.wait_state("answered", "delivered")
        self.board_call("POST", "withdrawn", "withdraw", {})
        timeline = self.timeline()
        self.assertEqual([row["title"] for row in timeline["upcoming"]], ["カード open", "架空の作業"])
        self.assertEqual([(row["title"], row["notes"]) for row in timeline["past"]], [("カード answered", ["判断: 社内だけ"])])
        self.assertEqual(timeline["next"]["title"], "架空の作業")

    def test_external_step_needs_a_check_date_and_is_flagged_on_it(self) -> None:
        self.assertIn("next_check", self.refused("add", "g1", "架空の会社の作業", "--waiting-on", "架空商事"))
        self.add("架空の会社の作業", "--waiting-on", "架空商事", "--next-check", day(1))
        self.assertIn("架空商事の作業を待っている", self.assert_row("planned", None)["notes"])
        self.assertTrue(self.summary()["next"]["is_check"])
        self.step("set", "g1", "1", "--next-check", day(0))
        self.assertEqual(self.assert_row("planned", "check_due")["problem"],
                         {"kind": "check_due", "text": "今日確かめる", "notify": True, "is_alert": False})
        self.assertEqual((self.summary()["problem_count"], self.summary()["check_today_count"]), (0, 1))
        self.set_step(1, next_check=day(-1))
        self.assertTrue(self.assert_row("planned", "check_overdue")["problem"]["is_alert"])
        self.assertEqual((self.summary()["problem_count"], self.summary()["check_today_count"]), (1, 0))
        self.assertTrue(self.summary()["next"]["is_late"])
        self.set_step(1, at=day(9))
        self.assertEqual((self.summary()["next"]["is_late"], self.summary()["next"]["days_left"]), (False, 9))

    def test_order_and_next_step_in_the_list(self) -> None:
        self.add("日時の決まらない作業")
        self.add("後の作業", "--at", day(9), "--next-check", day(8))
        self.add("先の作業", "--at", day(4), "--next-check", day(3))
        self.add("前の結果", "--at", day(-8), "--done", "架空の画面で確かめた")
        self.add("後の結果", "--at", day(-2), "--done", "架空の画面で確かめた")
        timeline = self.timeline()
        self.assertEqual([r["title"] for r in timeline["upcoming"]], ["先の作業", "後の作業", "日時の決まらない作業"])
        self.assertEqual([(r["title"], r["at"]) for r in timeline["past"]], [("後の結果", day(-2)), ("前の結果", day(-8))])
        self.assertEqual(self.summary()["next"],
                         {"at": day(4), "title": "先の作業", "is_check": False, "is_late": False, "days_left": 4})

    def test_links_are_added_and_must_open_from_the_board(self) -> None:
        self.add("架空の変更を出す", "--link", "https://github.com/example-org/app/pull/12")
        self.step("done", "g1", "1", "本番の画面で確かめた", "--link", "https://example.slack.com/archives/C0/p1")
        self.assertEqual([link["label"] for link in self.timeline()["past"][0]["links"]], ["PR #12", "Slack"])
        self.assertIn("ボードから開けません", self.refused("add", "g1", "別の作業", "--link", "/Users/example/a.md"))
        for broken in ("https://example.com：説明", "https://", "https://[example"):
            self.assertIn("ボードから開けません", self.refused("add", "g1", "別の作業", "--link", broken))


class StepWriteTest(StepCase):
    def test_done_needs_a_result_and_can_be_reopened(self) -> None:
        self.add("架空の作業", "--at", day(1), "--next-check", day(1))
        status, res = self.board_request("POST", "/api/goals/g1/steps/1", {"status": "done"})
        self.assertEqual(status, 400, res)
        self.step("done", "g1", "1", "確かめた")
        self.step("set", "g1", "1", "--status", "doing")
        self.assertEqual(self.assert_row("doing", None)["notes"], [])

    def test_bad_values_and_repeated_add_are_refused(self) -> None:
        self.assertIn("at は", self.refused("add", "g1", "架空の作業", "--at", "2026-02-30"))
        self.assertIn("at は", self.refused("add", "g1", "架空の作業", "--at", "2026-12-01T25:00"))
        self.assertIn("理由", self.refused("add", "g1", "架空の作業", "--status", "stopped"))
        self.add("架空の作業", "--at", day(1))
        self.assertIn("既にあります（工程 1）", self.refused("add", "g1", "架空の作業", "--at", day(1)))
        self.schedule(minute(days=1))
        self.schedule(minute(days=2), task="scheduled-task:test:2")
        for task in (TASK, "scheduled-task:test:2"):
            self.add("架空の作業", "--schedule", task)

    def test_check_date_after_a_coming_deadline_is_refused(self) -> None:
        self.assertIn("next_check", self.refused("add", "g1", "架空の作業", "--at", day(3), "--next-check", day(4)))
        self.schedule(minute(days=3))
        self.assertIn("next_check", self.refused("add", "g1", "架空の作業", "--schedule", TASK, "--next-check", day(4)))

    def test_far_future_date_is_kept(self) -> None:
        self.add("架空の作業", "--at", "9999-12-31T23:30")
        self.assert_row("planned", "uncovered")

    def test_date_of_a_finished_step_can_be_corrected(self) -> None:
        self.add("架空の作業", "--done", "確かめた")
        self.step("set", "g1", "1", "--at", day(-4))
        self.assertEqual(self.timeline()["past"][0]["at"], day(-4))

    def test_goal_cannot_complete_with_unfinished_steps(self) -> None:
        self.add("架空の作業")
        p = self.run_cli("t-1", "goal", "complete", "g1", "--reason", "終わった", check=False)
        self.assertIn("終わっていない工程がある", p.stderr)
        self.step("remove", "g1", "1")
        self.run_cli("t-1", "goal", "complete", "g1", "--reason", "終わった")
        self.assertIn("工程を変えられません", self.refused("add", "g1", "別の作業"))

    def test_cancelled_goal_keeps_steps_without_alerts(self) -> None:
        self.add("架空の作業", "--at", day(-3))
        self.run_cli("t-1", "goal", "cancel", "g1", "--reason", "要らなくなった")
        self.assertIsNone(self.only()["problem"])

    def test_step_of_another_goal_is_not_reachable(self) -> None:
        self.add("架空の作業")
        self.seed_goal_without_parts("g2", "別の目的")
        self.run_cli("t-1", "goal", "put", "g2", "別の目的")
        self.assertIn("工程 1 はありません", self.refused("done", "g2", "1", "確かめた"))

    def test_worker_can_read_but_not_write(self) -> None:
        self.add("架空の作業")
        self.assertIn("工程 1: 日時なし [予定] 架空の作業", self.step("list", "g1", thread="t-2").stdout)
        self.assertNotEqual(self.step("done", "g1", "1", "確かめた", thread="t-2", check=False).returncode, 0)


class ListSummaryTest(StepCase):
    def summary(self) -> dict:
        return next(g for g in self.board_get("/api/board?tab=active")[1]["goals"] if g["key"] == "g1")["timeline"]

    def turn(self) -> str | None:
        turn = self.summary()["user_turn"]
        return turn and turn["title"]

    def test_users_step_waits_for_its_day_and_stays_after_it_passes(self) -> None:
        self.add("架空の承認", "--at", day(3), "--needs-user", "yes")
        self.assertIsNone(self.turn())
        for at in (day(0), day(-1)):
            self.set_step(1, at=at)
            self.assertEqual(self.turn(), "架空の承認")
        self.set_step(1, at=day(3), status="doing")
        self.assertEqual(self.turn(), "架空の承認")
        self.step("done", "g1", "1", "承認した")
        self.assertIsNone(self.turn())
        self.assertNotIn("利用者の番", self.step("list", "g1").stdout)

    def test_users_step_is_found_behind_another_step_in_progress(self) -> None:
        self.add("担当の作業", "--at", day(1), "--status", "doing")
        self.add("架空の承認", "--at", day(2), "--status", "doing", "--needs-user", "yes")
        self.assertEqual(self.turn(), "架空の承認")

    def test_users_work_remains_after_the_linked_card_is_answered(self) -> None:
        self.board_request("PUT", "/api/cards/c1", {
            "project": "架空", "context": "架空の判断", "recommendation": "進める", "issues": [{"question": "進めるか"}],
            "options": [{"id": "go", "label": "進める", "effect": "続ける"}], "reply_to": {"kind": "t3", "thread_id": "t-1"},
            "created_by": "demo", "goal": "g1"})
        self.add("架空の会議で話す", "--card", "c1")
        self.assertEqual(self.turn(), "架空の会議で話す")
        with sqlite3.connect(self.tmp / "board.sqlite3") as conn:
            conn.execute("UPDATE cards SET state = 'delivered', decided_at = updated_at WHERE key = 'c1'")
        self.assertIsNone(self.turn())
        self.step("set", "g1", "1", "--needs-user", "yes")
        self.assertEqual(self.turn(), "架空の会議で話す")

    def test_stopped_and_lost_schedule_are_not_called_on_track(self) -> None:
        self.add("架空の作業", "--at", day(2))
        self.assertIsNone(self.summary()["blocked"])
        self.set_step(1, status="stopped")
        self.assertEqual(self.summary()["blocked"], {"label": "止まり", "title": "架空の作業"})
        self.set_step(1, next_check=day(1))
        self.assertIsNone(self.summary()["blocked"])
        self.set_step(1, status="planned", next_check=None, schedule_id=TASK, schedule_at=minute(days=1))
        self.schedule(minute(days=1), last_run_status="never")
        self.assertIsNone(self.summary()["blocked"])
        self.delete_schedule()
        self.assertEqual(self.summary()["blocked"]["label"], "止まり")
        self.set_step(1, schedule_id=None, schedule_at=None, at=day(-1))
        self.assertEqual(self.summary()["blocked"]["label"], "遅れ")


class DeadlineKindTest(StepCase):
    def kind(self) -> str:
        return self.board_get("/api/goals/g1")[1]["goal"]["deadline_kind"]

    def test_moving_an_agreed_deadline_needs_a_new_agreement(self) -> None:
        self.run_cli("t-1", "goal", "put", "g1", GOAL, "--deadline", day(5), "--deadline-kind", "agreed")
        self.assertIn("期限の種類: 合意済み", self.run_cli("t-1", "goal", "list").stdout)
        self.run_cli("t-1", "goal", "put", "g1", GOAL, "--deadline", day(5))
        self.assertEqual(self.kind(), "agreed")
        self.run_cli("t-1", "goal", "put", "g1", GOAL, "--deadline", day(9))
        self.assertEqual(self.kind(), "tentative")


class StepReminderTest(StepCase):
    def tick(self) -> None:
        self.run_cli("x", "tick", via_hook=False)

    def reminders(self, thread: str = "t-1") -> list[str]:
        return [s for s in self.sends_to(thread) if "確認の要る工程" in s]

    def test_same_problem_is_told_once_per_interval_and_again_when_it_changes(self) -> None:
        self.add("架空の作業", "--at", day(2))
        self.tick()
        self.tick()
        self.assertEqual(len(self.reminders()), 1)
        self.assertIn("[goal g1] 工程 1", self.reminders()[0])
        self.assertIn("予約もカードも付いていない", self.reminders()[0])
        self.step("set", "g1", "1", "--at", day(-1))
        self.tick()
        self.assertIn("日時を過ぎたが、完了の報告が無い", self.reminders()[1])
        with sqlite3.connect(self.env["AGENT_DESK_DB"]) as conn:
            conn.execute("UPDATE step_reminders SET told_at = told_at - 21601")
        self.tick()
        self.assertEqual(len(self.reminders()), 3)

    def test_future_check_date_quiets_overdue_but_screen_still_shows_it(self) -> None:
        self.add("架空の作業", "--at", day(-1), "--next-check", day(3))
        self.tick()
        self.assertEqual(self.reminders(), [])
        self.assert_row("stopped", "overdue")

    def test_check_date_is_told_on_the_day_and_again_after_it_passes(self) -> None:
        self.add("架空の作業", "--next-check", day(0))
        self.tick()
        self.assertIn("今日確かめる", self.reminders()[0])
        self.assertNotIn("要確認:", self.reminders()[0])
        self.set_step(1, next_check=day(-1))
        self.tick()
        self.assertIn("要確認: 確かめる日を過ぎた", self.reminders()[1])

    def test_owner_project_is_told_instead_of_orchestrator(self) -> None:
        repo = self.git_repo("app-a")
        self.run_cli("t-1", "project", "add", "app-a", "t-app", "--path", str(repo))
        self.run_cli("t-1", "goal", "assign", "g1", "app-a")
        self.add("架空の作業", "--at", day(-1))
        self.tick()
        self.assertEqual((len(self.reminders("t-app")), len(self.reminders())), (1, 0))

    def test_unsent_reminder_is_tried_again(self) -> None:
        self.add("架空の作業", "--at", day(-1))
        nosend = Path(f"{self.log}.nosend")
        nosend.touch()
        self.tick()
        nosend.unlink()
        self.tick()
        self.assertEqual(len(self.reminders()), 1)

    def test_goal_review_leaves_dated_steps_to_the_reminder(self) -> None:
        old = (datetime.now().astimezone() - timedelta(days=9)).isoformat()
        with sqlite3.connect(self.tmp / "board.sqlite3") as conn:
            conn.execute("UPDATE goals SET created_at = ?, done_when = '公開を確認できる', deadline = '2099-01-31'", (old,))
        with sqlite3.connect(self.env["AGENT_DESK_DB"]) as conn:
            conn.execute("UPDATE desks SET goal_full_month = ?", (date.today().strftime("%Y-%m"),))
        self.add("架空の作業", "--at", day(5), "--next-check", day(4))
        self.assertIn("確かめるゴールは無い", self.run_cli("x", "goal-review", via_hook=False).stdout)
        self.add("日時の決まらない作業")
        self.assertIn("1件", self.run_cli("x", "goal-review", via_hook=False).stdout)


@unittest.skipUnless(shutil.which("node"), "node が必要")
class TimelineScriptTest(unittest.TestCase):
    def test_only_alerts_are_shown_as_needing_attention(self) -> None:
        script = ("require(process.argv[2]); const t = require(process.argv[1]).create({escapeHtml: String, linkify: String, formatItemId: String});"
                  "const row = (problem) => ({at: null, next_check: '2026-12-26', state: 'planned', state_label: '予定',"
                  " title: '架空の作業', notes: [], links: [], card: null, problem});"
                  "console.log(JSON.stringify([{kind: 'check_due', text: '今日確かめる', is_alert: false},"
                  " {kind: 'check_overdue', text: '確かめる日を過ぎた', is_alert: true}]"
                  ".map((problem) => t.renderTimeline({upcoming: [row(problem)], past: []}))));")
        out = subprocess.run(["node", "-e", script, str(ROOT / "static" / "timeline.js"), str(ROOT / "static" / "icons.js")],
                             check=True, text=True, capture_output=True).stdout
        today, late = json.loads(out)
        self.assertIn("今日確かめる", today)
        self.assertNotIn("要確認", today)
        self.assertNotIn("次に確かめる日", today)
        self.assertIn("確かめる日を過ぎた", late)
        self.assertIn("要確認", late)

    def test_times_are_shown_as_written_in_any_time_zone(self) -> None:
        script = ("const t = require(process.argv[1]);"
                  "console.log(JSON.stringify([t.formatWhen('2026-12-28T10:00'), t.formatWhen('2027-01-25')]))")
        for tz in ("Asia/Tokyo", "America/Los_Angeles"):
            out = subprocess.run(["node", "-e", script, str(ROOT / "static" / "timeline.js")], check=True, text=True,
                                 capture_output=True, env={**os.environ, "TZ": tz}).stdout
            self.assertEqual(json.loads(out), ["12/28（月） 10:00", "1/25（月）"])


class LinkLabelTest(unittest.TestCase):
    def test_links_are_named_after_what_they_open(self) -> None:
        labels = {
            "http://127.0.0.1:18780/items/12": "判断ボード #12",
            "http://127.0.0.1:18780/": "判断ボード",
            "https://mac.example.ts.net/items/12": "判断ボード #12",
            "http://localhost:3000/orders": "手元の画面",
            "https://github.com/example/app/pull/1209": "PR #1209",
            "https://example.atlassian.net/browse/DEMO-7": "DEMO-7",
            "https://docs.google.com/spreadsheets/d/abc": "スプレッドシート",
            "https://example.com/a": "example.com",
        }
        self.assertEqual({url: _link_label(url) for url in labels}, labels)


@unittest.skipUnless(shutil.which("node"), "node が必要")
class GoalScriptTest(unittest.TestCase):
    def run_js(self, script: str) -> object:
        paths = [str(ROOT / "static" / name) for name in ("goals.js", "timeline.js", "icons.js")]
        out = subprocess.run(["node", "-e", script, *paths], check=True, text=True, capture_output=True).stdout
        return json.loads(out)

    def test_goal_lacking_deadline_or_next_step_names_what_is_missing(self) -> None:
        got = self.run_js("const {missingParts: m} = require(process.argv[1]); const next = {at: '2027-01-08'};"
                          "console.log(JSON.stringify([m({}), m({done_when: 'x', deadline: '2027-01-08'}),"
                          "m({done_when: 'x', deadline: '2027-01-08', timeline: {next}})]))")
        self.assertEqual(got, [["達成条件", "期限", "次の工程"], ["次の工程"], []])

    def test_report_drops_only_the_date_it_was_recorded_on(self) -> None:
        got = self.run_js("const {dropRecordedDate: r} = require(process.argv[1]); const at = '2026-12-26T12:00:00';"
                          "console.log(JSON.stringify(['12/26 1:08 直した', '12/25 送った', '12/26', '直した']"
                          ".map((text) => r({at, text}))))")
        self.assertEqual(got, ["直した", "12/25 送った", "12/26", "直した"])

    def test_only_agreed_deadlines_count_as_late(self) -> None:
        got = self.run_js(
            "require(process.argv[2]); require(process.argv[3]); const id = String;"
            "const view = require(process.argv[1]).create({escapeHtml: id, linkify: id, formatItemId: id, timeline: {},"
            " idBadgeHtml: () => '', statusBadge: () => '', fold: () => '', renderCardItem: () => ''});"
            "console.log(JSON.stringify(['fixed', 'agreed', 'tentative', null].map((deadline_kind) => view.renderListItem("
            "{key: 'g', title: 't', status: 'active', deadline: '2020-01-08', deadline_kind}, {}))))")
        for html, is_agreed in zip(got, (True, True, False, False)):
            self.assertEqual("日遅れ" in html, is_agreed)
            self.assertEqual("仮 " in html, not is_agreed)

    def test_only_the_users_turn_late_stopped_and_today_come_first(self) -> None:
        got = self.run_js(
            "require(process.argv[2]); require(process.argv[3]);"
            "const view = require(process.argv[1]).create({});"
            "const next = {title: '架空の作業', days_left: 3};"
            "const goal = (timeline, more) => ({status: 'active', timeline: {next, ...timeline}, ...more});"
            "const blocked = {title: 'x', label: '止まり'};"
            "console.log(JSON.stringify([goal({user_turn: {title: '架空の判断', count: 2}, blocked}), goal({blocked}),"
            " goal({}, {deadline: '2020-01-08', deadline_kind: 'agreed'}), goal({next: {...next, days_left: 0}}),"
            " goal({}), goal({}, {deadline: '2020-01-08', deadline_kind: 'tentative'})]"
            ".map((g) => { const a = view.attentionOf(g); return a && `${a.label} ${a.text}`; })))")
        self.assertEqual(got, ["あなたの番 架空の判断（ほか1件）", "止まり x", "遅れ 架空の作業", "今日 架空の作業", None, None])

    def test_history_mixes_steps_and_reports_and_folds_all_but_three(self) -> None:
        got = self.run_js(
            "require(process.argv[3]); const t = require(process.argv[2]).create({escapeHtml: String, linkify: String, formatItemId: String});"
            "const step = (title, at) => ({title, at, state: 'done', notes: [], links: [], card: null, problem: null});"
            "const html = t.renderTimeline({upcoming: [], past: [step('工程D', '2027-01-04'), step('工程B', '2027-01-02')]},"
            " {reports: [{at: '2027-01-03T10:00:00.000+09:00', text: '報告C'}, {at: '2027-01-01T10:00:00.000+09:00', text: '報告A'}],"
            " fold: (name, label) => `[${label}]`});"
            "console.log(JSON.stringify(['工程D', '報告C', '工程B', '[以前の1件]', '報告A'].map((x) => html.indexOf(x))))")
        self.assertEqual(got[:4], sorted(got[:4]))
        self.assertGreater(got[0], 0)
        self.assertEqual(got[4], -1)

    def test_steps_after_the_deadline_come_after_the_goal_row(self) -> None:
        got = self.run_js(
            "require(process.argv[3]); const t = require(process.argv[2]).create({escapeHtml: String, linkify: String, formatItemId: String});"
            "const row = (title, at) => ({title, at, state: 'planned', notes: [], links: [], card: null, problem: null});"
            "const html = t.renderTimeline({past: [], upcoming: [row('前の作業', '2027-01-05'), row('後の作業', '2027-01-13'),"
            " row('未定の作業', null)]}, {end: {deadline: '2027-01-08', doneWhen: '渡した'}});"
            "console.log(JSON.stringify(['前の作業', '未定の作業', '渡した', '後の作業'].map((x) => html.indexOf(x))))")
        self.assertEqual(got, sorted(got))
        self.assertGreater(got[0], 0)


if __name__ == "__main__":
    unittest.main()
