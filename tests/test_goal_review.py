from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import os
import sqlite3
import subprocess
import sys
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

from desk_case import BIN, GOAL_PARTS, DeskCase  # noqa: E402


def days_ago(n: int) -> str:
    return (datetime.now().astimezone() - timedelta(days=n)).isoformat(timespec="milliseconds")


def day(offset: int = 0) -> str:
    return (date.today() + timedelta(days=offset)).isoformat()


class GoalReviewTest(DeskCase):
    def setUp(self) -> None:
        super().setUp()
        self.start_board()
        self.n_cards = 0

    def ready(self) -> None:
        self.open_desk()

    def desk_db(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.tmp / "desk.sqlite3")
        conn.row_factory = sqlite3.Row
        self.addCleanup(conn.close)
        return conn

    def board_db(self, sql: str, *args) -> None:
        with sqlite3.connect(self.tmp / "board.sqlite3") as conn:
            conn.execute(sql, args)

    def goal(self, key: str, *, created_days_ago: int = 0, last_progress_days_ago: int | None = None, cards: tuple[str, ...] = (),
             has_all_parts: bool = True, **fields) -> None:
        if has_all_parts:
            fields = {"done_when": "公開を確認できる", "deadline": day(30), **fields}
        self.board.goals.upsert(key, {"title": f"架空の目的 {key}", "created_by": "orchestrator-test", **fields})
        if has_all_parts:
            self.add_undated_step(key)
        self.board_db("UPDATE goals SET created_at=? WHERE key=?", days_ago(created_days_ago), key)
        if last_progress_days_ago is not None:
            progress = [{"at": days_ago(last_progress_days_ago), "text": f"{key} の進捗"}]
            self.board_db("UPDATE goals SET progress_json=? WHERE key=?", json.dumps(progress, ensure_ascii=False), key)
        for state in cards:
            self.n_cards += 1
            card_key = f"card-{self.n_cards}"
            self.put_card(card_key)
            self.board.goals.link_card(key, card_key)
            self.board_db("UPDATE cards SET state=?, decided_at=updated_at WHERE key=?", state, card_key)

    def add_undated_step(self, key: str) -> None:
        self.board.goals.add_step(key, {"title": "下書きを見せる"})

    def run_review(self, check: bool = True) -> subprocess.CompletedProcess:
        return self.run_cli("x", "goal-review", check=check, via_hook=False)

    def review_events(self) -> list[sqlite3.Row]:
        return self.desk_db().execute("SELECT * FROM events WHERE actor='goal-review' ORDER BY id").fetchall()

    def review_sends(self) -> list[str]:
        return [s for s in self.sends_to("t-1") if "goal review" in s]

    def full_month(self):
        return self.desk_db().execute("SELECT goal_full_month FROM desks").fetchone()[0]

    def mark_full_done(self) -> None:
        with sqlite3.connect(self.tmp / "desk.sqlite3") as conn:
            conn.execute("UPDATE desks SET goal_full_month=?", (date.today().strftime("%Y-%m"),))

    def picked(self) -> str:
        events = self.review_events()
        self.assertEqual(len(events), 1, "event が1件のはず")
        return events[0]["body"]

    def test_weekly_picks_only_the_three_conditions_at_their_boundaries(self) -> None:
        self.ready()
        self.mark_full_done()
        self.goal("moved-2d", created_days_ago=9, last_progress_days_ago=2)
        self.goal("moved-3d", created_days_ago=9, last_progress_days_ago=3)
        self.goal("no-progress-3d", created_days_ago=3)
        self.goal("no-progress-2d", created_days_ago=2)
        self.goal("due-today", deadline=day(0))
        self.goal("due-yesterday", deadline=day(-1))
        self.goal("cards-none")
        self.goal("cards-judged", cards=("delivered", "withdrawn"))
        self.goal("cards-mixed", cards=("delivered", "open"))
        self.goal("cards-open", cards=("failed",))
        self.run_review()
        body = self.picked()
        for key in ("moved-3d", "no-progress-3d", "due-yesterday", "cards-judged"):
            self.assertIn(f"[goal {key}]", body)
        for key in ("moved-2d", "no-progress-2d", "due-today", "cards-none", "cards-mixed", "cards-open"):
            self.assertNotIn(f"[goal {key}]", body)
        self.assertIn("週次の棚卸し、対象 4件", body)
        self.assertEqual(len(self.review_sends()), 1)
        self.assertIn("ゴールの棚卸し（週次）4件", self.review_sends()[0])

    def test_updated_at_does_not_count_as_movement(self) -> None:
        self.ready()
        self.mark_full_done()
        self.goal("old", created_days_ago=10, last_progress_days_ago=8)
        self.board.goals.upsert("old", {"title": "題を直した", "created_by": "orchestrator-test"})
        self.run_review()
        self.assertIn("[goal old]", self.picked())

    def test_body_gives_material_without_judging(self) -> None:
        self.ready()
        self.mark_full_done()
        self.goal("g1", created_days_ago=9, last_progress_days_ago=5, deadline=day(-2), cards=("delivered", "open", "withdrawn"),
                  done_when="公開を確認できる\n関係者が見られる", verify_at="架空の管理画面",
                  description="資料を出す。\n公開まで見る。")
        self.goal("g2", created_days_ago=9, last_progress_days_ago=4, has_all_parts=False)
        self.run_review()
        body = self.picked()
        self.assertTrue(body.startswith("これは判断ボードの記載だけを並べた材料で、ゴールを達成したかは判定していない。"))
        self.assertIn("当たった条件: 期限切れ／", body)
        self.assertIn(f"期限: {day(-2)}", body)
        self.assertIn(f"3日以上動きが無い（最後の動き {day(-5)}、5日前）", body)
        self.assertIn("説明: 資料を出す。\n       公開まで見る。", body)
        self.assertIn("達成条件: 公開を確認できる\n       関係者が見られる", body)
        self.assertIn("確かめる場所: 架空の管理画面", body)
        self.assertIn("カード: 開いている card-2（open） / 閉じた 2枚", body)
        self.assertIn(f"最新の進捗: {day(-5)} g1 の進捗", body)
        self.assertIn("達成条件: 未記入\n   確かめる場所: 未記入", body)
        self.assertIn("当たった条件: 完了条件・期限・次の工程が無い（書き足すか、ゴールから外す）／", body)
        self.assertEqual(self.review_events()[0]["kind"], "request")

    def test_next_check_in_the_future_is_excluded_and_listed_today_is_back(self) -> None:
        self.ready()
        self.mark_full_done()
        self.goal("tomorrow", created_days_ago=9)
        self.goal("today", created_days_ago=9)
        self.goal("later", created_days_ago=9)
        self.board.goals.set_next_check("tomorrow", {"next_check": day(1)})
        self.board.goals.set_next_check("today", {"next_check": day(0)})
        self.board.goals.set_next_check("later", {"next_check": day(30)})
        self.run_review()
        body = self.picked()
        picked_part, _, deferred_part = body.partition("次に確かめる日の前なので除いたゴール:")
        self.assertIn("[goal today]", picked_part)
        self.assertNotIn("[goal tomorrow]", picked_part)
        self.assertIn(f"架空の目的 tomorrow（次に確かめる日 {day(1)}）", deferred_part)
        self.assertIn(f"架空の目的 later（次に確かめる日 {day(30)}）", deferred_part)
        self.assertNotIn("架空の目的 today", deferred_part)
        self.assertIn("対象 1件", body)

    def test_goal_without_parts_is_picked_even_before_next_check(self) -> None:
        self.ready()
        self.mark_full_done()
        self.goal("complete")
        self.goal("bare", has_all_parts=False)
        for key in ("complete", "bare"):
            self.board.goals.set_next_check(key, {"next_check": day(9)})
        self.run_review()
        body = self.picked()
        self.assertIn("対象 1件", body)
        self.assertIn("当たった条件: 完了条件・期限・次の工程が無い", body)

    def test_first_run_of_the_month_is_full_then_weekly(self) -> None:
        self.ready()
        self.goal("fresh")
        self.goal("old", created_days_ago=9)
        self.run_review()
        self.assertIn("（全件）2件", self.review_sends()[0])
        body = self.review_events()[0]["body"]
        self.assertIn("[goal fresh]", body)
        self.assertIn("当たった条件: なし（全件の回のため）", body)
        self.assertEqual(self.full_month(), date.today().strftime("%Y-%m"))
        self.run_review()
        self.assertEqual(len(self.review_sends()), 2)
        self.assertIn("（週次）1件", self.review_sends()[1])
        self.assertNotIn("[goal fresh]", self.review_events()[1]["body"])

    def test_a_previous_month_gets_a_full_round_again(self) -> None:
        self.ready()
        with sqlite3.connect(self.tmp / "desk.sqlite3") as conn:
            conn.execute("UPDATE desks SET goal_full_month='2020-01'")
        self.goal("fresh")
        self.run_review()
        self.assertIn("（全件）1件", self.review_sends()[0])

    def test_nothing_to_review_sends_nothing_and_records_nothing(self) -> None:
        self.ready()
        self.run_review()
        self.goal("fresh")
        self.board.goals.set_next_check("fresh", {"next_check": day(2)})
        self.run_review()
        self.assertEqual((self.review_sends(), self.review_events(), self.full_month()), ([], [], None))

    def test_failed_send_leaves_no_event_and_next_run_is_still_full(self) -> None:
        self.ready()
        self.goal("old", created_days_ago=9)
        failing = self.tmp / "t3-fail"
        failing.write_text("#!/bin/sh\necho 通信できない >&2\nexit 1\n")
        failing.chmod(0o755)
        good = self.env["AGENT_DESK_T3"]
        self.env["AGENT_DESK_T3"] = str(failing)
        p = self.run_review(check=False)
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("次の回で送り直す", p.stderr)
        self.assertEqual((self.review_events(), self.full_month()), ([], None))
        self.env["AGENT_DESK_T3"] = good
        self.run_review()
        self.assertIn("（全件）1件", self.review_sends()[0])
        self.assertEqual(len(self.review_events()), 1)

    def test_send_timeout_keeps_the_event_and_the_month(self) -> None:
        self.ready()
        self.goal("old", created_days_ago=9)
        env = {name: value for name, value in self.env.items() if name != "T3CODE_THREAD_ID"}
        with mock.patch.dict(os.environ, env, clear=True):
            loader = importlib.machinery.SourceFileLoader("agent_desk_goal_review", str(BIN))
            module = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
            loader.exec_module(module)
            with mock.patch.object(module, "t3_send", side_effect=subprocess.TimeoutExpired("t3", 30)):
                module.cmd_goal_review(None)
        self.assertEqual(len(self.review_events()), 1)
        self.assertEqual(self.full_month(), date.today().strftime("%Y-%m"))

    def test_an_impossible_stored_deadline_does_not_stop_the_review(self) -> None:
        self.ready()
        self.mark_full_done()
        self.goal("odd")
        self.board_db("UPDATE goals SET deadline='2020-02-31' WHERE key='odd'")
        self.run_review()
        self.assertIn("[goal odd]", self.picked())

    def test_hook_denies_the_internal_command(self) -> None:
        self.ready()
        for command in ("agent-desk goal-review", "bash -c 'agent-desk goal-review'"):
            out = self.hook("t-1", "pre-tool", {"tool_name": "Bash", "tool_input": {"command": command}})
            self.assertEqual(out["permissionDecision"], "deny", command)

    def test_refuses_to_run_from_a_thread(self) -> None:
        self.ready()
        self.goal("old", created_days_ago=9)
        p = subprocess.run([sys.executable, str(BIN), "goal-review"], text=True, capture_output=True,
                           env={**self.env, "T3CODE_THREAD_ID": "t-1"})
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("定期実行だけ", p.stderr)
        self.assertEqual((self.review_sends(), self.review_events()), ([], []))

    def test_no_desk_or_no_orchestrator_is_a_quiet_success(self) -> None:
        self.run_review()
        out = self.hook("front", "user-prompt", {"prompt": "agent-desk front", "cwd": "/tmp"})
        self.assertIn("front として登録", out["additionalContext"])
        self.goal("old", created_days_ago=9)
        self.assertIn("orchestrator がいない", self.run_review().stdout)
        self.assertEqual((self.sends(), self.review_events()), ([], []))

    def test_unreadable_board_fails_without_sending(self) -> None:
        self.ready()
        self.env["DECISION_INBOX_URL"] = "http://127.0.0.1:9"
        p = self.run_review(check=False)
        self.assertNotEqual(p.returncode, 0)
        self.assertEqual((self.review_sends(), self.review_events(), self.full_month()), ([], [], None))

    def test_unanswered_review_request_is_reminded_once_by_cleanup(self) -> None:
        self.ready()
        self.goal("old", created_days_ago=9)
        self.run_review()
        self.run_cli("x", "tick", via_hook=False)
        self.assertTrue(any("答えた記録の無い依頼" in s and "ゴールの棚卸し" in s for s in self.sends_to("t-1")))


class GoalCliFieldsTest(DeskCase):
    def setUp(self) -> None:
        super().setUp()
        self.start_board()
        self.open_desk()

    def stored(self) -> dict:
        return self.board.goals.get("g1")

    def test_put_options_next_check_and_list(self) -> None:
        self.seed_goal_without_parts("g1", "架空の目的")
        self.run_cli("t-1", "goal", "put", "g1", "架空の目的", "--done-when", "公開を確認できる", "--verify-at", "架空の画面")
        self.run_cli("t-1", "goal", "next-check", "g1", day(7))
        self.run_cli("t-1", "goal", "put", "g1", "架空の目的を直した")
        goal = self.stored()
        self.assertEqual((goal["done_when"], goal["verify_at"], goal["next_check"]),
                         ("公開を確認できる", "架空の画面", day(7)))
        listed = self.run_cli("front", "goal", "list").stdout
        self.assertIn("達成条件: 公開を確認できる", listed)
        self.assertIn("確かめる場所: 架空の画面", listed)
        self.assertIn(f"次に確かめる日: {day(7)}", listed)
        self.assertNotIn("達成条件", self.hook("front", "user-prompt", {"prompt": "どう？"})["additionalContext"])
        p = self.run_cli("t-1", "goal", "put", "g1", "架空の目的を直した", "--done-when", "", check=False)
        self.assertIn("消せない", p.stderr)
        self.run_cli("t-1", "goal", "next-check", "g1", "none")
        goal = self.stored()
        self.assertEqual((goal["done_when"], goal["verify_at"], goal["next_check"]), ("公開を確認できる", "架空の画面", None))

    def test_adding_only_done_when_keeps_description_and_deadline(self) -> None:
        self.seed_goal_without_parts("g1", "架空の目的")
        self.run_cli("t-1", "goal", "put", "g1", "架空の目的", "--description", "架空の要点", "--deadline", day(5))
        self.run_cli("t-1", "goal", "put", "g1", "架空の目的", "--done-when", "公開を確認できる")
        goal = self.stored()
        self.assertEqual((goal["description"], goal["deadline"], goal["done_when"]),
                         ("架空の要点", day(5), "公開を確認できる"))
        self.assertIn("説明: 架空の要点", self.run_cli("front", "goal", "list").stdout)
        p = self.run_cli("t-1", "goal", "put", "g1", "架空の目的", "--deadline", "", check=False)
        self.assertIn("消せない", p.stderr)
        self.run_cli("t-1", "goal", "put", "g1", "架空の目的", "--description", "")
        goal = self.stored()
        self.assertEqual((goal["description"], goal["deadline"], goal["done_when"]), ("", day(5), "公開を確認できる"))

    def test_new_goal_needs_done_when_deadline_and_a_next_step(self) -> None:
        def put(*args):
            return self.run_cli("t-1", "goal", "put", "g1", "架空の目的", *args, check=False)

        for i in range(0, len(GOAL_PARTS), 2):
            p = put(*GOAL_PARTS[:i], *GOAL_PARTS[i + 2:])
            self.assertNotEqual(p.returncode, 0)
            self.assertIn(f"{GOAL_PARTS[i]} が無い", p.stderr)
        for next_step_at in ("2099-02-01", "1/10"):
            self.assertNotEqual(put(*GOAL_PARTS[:-1], next_step_at).returncode, 0)
        self.assertEqual(self.board.goals.list(), [])
        self.assertEqual(put(*GOAL_PARTS).returncode, 0)
        steps = self.run_cli("t-1", "goal", "step", "list", "g1").stdout
        self.assertIn("下書きを見せる", steps)
        self.assertNotIn("要確認", steps)
        self.assertEqual(put(*GOAL_PARTS).returncode, 0)
        self.assertEqual(self.run_cli("t-1", "goal", "step", "list", "g1").stdout.count("下書きを見せる"), 1)
        self.assertIn("step add", put("--next-step", "もう1つ", "--next-step-at", "2099-01-20").stderr)
        self.assertIn("step set", put("--next-step", "下書きを見せる", "--next-step-at", "2099-01-20").stderr)

    def test_rejected_first_step_leaves_no_goal(self) -> None:
        for flag, value in (("--next-step", "長" * 90), ("--next-step-at", "20990110")):
            p = self.run_cli("t-1", "goal", "put", "g1", "架空の目的", *GOAL_PARTS, flag, value, check=False)
            self.assertNotEqual(p.returncode, 0, flag)
        self.assertEqual(self.board.goals.list(), [])

    def test_next_check_rejects_impossible_date_and_non_orchestrator(self) -> None:
        self.seed_goal_without_parts("g1", "架空の目的")
        self.run_cli("t-1", "goal", "put", "g1", "架空の目的")
        p = self.run_cli("t-1", "goal", "next-check", "g1", "2026-02-31", check=False)
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("next_check", p.stderr)
        p = self.run_cli("front", "goal", "next-check", "g1", day(1), check=False)
        self.assertNotEqual(p.returncode, 0)
        self.assertIsNone(self.stored()["next_check"])
