"""ゴールの保存と API のテスト。架空のプロジェクトとキーだけを使う。"""
from __future__ import annotations

import contextlib
import json
import os
import sqlite3
import tempfile
import threading
import unittest
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock

from app.delivery import DeliveryService
from app.goals import GoalStore
from app.server import DecisionInboxServer
from app.store import CardStore, ConflictError, NotFoundError, ValidationError

CARD = {
    "project": "架空プロダクトA",
    "title": "公開範囲を選ぶ",
    "context": "架空の資料の公開範囲を決める。",
    "recommendation": "社内だけに公開する。",
    "issues": [{"question": "誰に見せるか"}],
    "options": [{"id": "internal", "label": "社内だけ", "effect": "社内だけに公開する"}],
    "reply_to": {"kind": "file", "path": "/tmp/decision-inbox-test-reply.json"},
    "created_by": "orchestrator-test",
}
GOAL = {"title": "架空の資料を公開できる状態にする", "description": "達成の条件: 公開を確認できたとき。",
        "created_by": "orchestrator d-test"}
REPLY = {"kind": "t3", "thread_id": "thread-orch-test"}


class GoalStoreTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.cards = CardStore(db_path=self.tmp / "board.sqlite3")
        self.goals = GoalStore(self.cards.db_path)

    def test_store_keeps_one_connection_open_between_reads(self) -> None:
        self.goals.list()
        self.cards.list_cards()
        with contextlib.closing(sqlite3.connect(str(self.cards.db_path), timeout=0)) as conn:
            with self.assertRaisesRegex(sqlite3.OperationalError, "locked"):
                conn.execute("PRAGMA journal_mode=DELETE")
            self.cards.close()
            self.assertEqual(conn.execute("PRAGMA journal_mode=DELETE").fetchone()[0], "delete")

    def test_put_creates_then_updates_without_touching_progress(self) -> None:
        goal, created = self.goals.upsert("g1", GOAL)
        self.assertTrue(created)
        self.assertEqual(goal["status"], "active")
        self.goals.add_progress("g1", "下書きを作った")
        goal, created = self.goals.upsert("g1", {**GOAL, "title": "架空の資料を公開する", "deadline": "2026-12-11"})
        self.assertFalse(created)
        self.assertEqual(goal["title"], "架空の資料を公開する")
        self.assertEqual(goal["deadline"], "2026-12-11")
        self.assertEqual([p["text"] for p in goal["progress"]], ["下書きを作った"])

    def test_put_rejects_missing_title_bad_deadline_and_multiline_title(self) -> None:
        for payload, word in (({**GOAL, "title": ""}, "title"), ({**GOAL, "deadline": "12/11"}, "deadline"),
                              ({**GOAL, "title": "一行目\n二行目"}, "1行")):
            with self.assertRaises(ValidationError) as ctx:
                self.goals.upsert("g1", payload)
            self.assertIn(word, " ".join(ctx.exception.details))

    def test_progress_needs_existing_active_goal(self) -> None:
        with self.assertRaises(NotFoundError):
            self.goals.add_progress("nope", "進んだ")
        self.goals.upsert("g1", GOAL)
        with self.assertRaises(ValidationError):
            self.goals.add_progress("g1", "")

    def test_card_belongs_to_one_goal_and_must_exist(self) -> None:
        self.cards.upsert_card("c1", CARD)
        self.goals.upsert("g1", GOAL)
        self.goals.upsert("g2", GOAL)
        with self.assertRaises(NotFoundError):
            self.goals.link_card("g1", "missing")
        self.goals.link_card("g1", "c1")
        self.assertEqual(self.goals.link_card("g1", "c1")["card_keys"], ["c1"])  # 2回目は増やさない
        with self.assertRaises(ConflictError):
            self.goals.link_card("g2", "c1")

    def test_complete_requires_reason_and_keeps_it_in_progress(self) -> None:
        self.goals.upsert("g1", GOAL)
        with self.assertRaises(ValidationError):
            self.goals.complete("g1", "")
        goal = self.goals.complete("g1", "利用者が「終わった」と言った")
        self.assertEqual(goal["status"], "completed")
        self.assertEqual(goal["progress"][-1]["text"], "完了: 利用者が「終わった」と言った")
        with self.assertRaises(ConflictError):
            self.goals.complete("g1", "もう一度")
        with self.assertRaises(ConflictError):
            self.goals.add_progress("g1", "閉じた後の進捗")

    def test_move_relinks_card_only_when_asked(self) -> None:
        self.cards.upsert_card("c1", CARD)
        self.goals.upsert("g1", GOAL)
        self.goals.upsert("g2", GOAL)
        self.goals.link_card("g1", "c1")
        with self.assertRaises(ConflictError) as ctx:
            self.goals.link_card("g2", "c1")
        self.assertIn("move", str(ctx.exception))
        self.assertEqual(self.goals.link_card("g2", "c1", move=True)["card_keys"], ["c1"])
        self.assertEqual(self.goals.get("g1")["card_keys"], [])

    def test_closed_goal_takes_no_cards(self) -> None:
        self.cards.upsert_card("c1", CARD)
        self.goals.upsert("g1", GOAL)
        self.goals.cancel("g1", "利用者が「やめた」と言った")
        with self.assertRaises(ConflictError):
            self.goals.link_card("g1", "c1")

    def test_cancel_is_kept_apart_from_completed(self) -> None:
        self.goals.upsert("g1", GOAL)
        with self.assertRaises(ValidationError):
            self.goals.cancel("g1", "")
        goal = self.goals.cancel("g1", "利用者が「やめた」と言った")
        self.assertEqual(goal["status"], "cancelled")
        self.assertIsNotNone(goal["completed_at"])
        self.assertEqual(goal["progress"][-1]["text"], "取りやめ: 利用者が「やめた」と言った")
        with self.assertRaises(ConflictError):
            self.goals.complete("g1", "やっぱり完了")
        self.assertEqual(self.goals.list(["active"]), [])
        self.assertEqual([g["key"] for g in self.goals.list(["completed", "cancelled"])], ["g1"])

    def test_put_keeps_reply_to_when_omitted(self) -> None:
        self.assertIsNone(self.goals.upsert("g1", GOAL)[0]["reply_to"])
        self.assertEqual(self.goals.upsert("g1", {**GOAL, "reply_to": REPLY})[0]["reply_to"], REPLY)
        self.assertEqual(self.goals.upsert("g1", GOAL)[0]["reply_to"], REPLY)
        with self.assertRaises(ValidationError):
            self.goals.upsert("g1", {**GOAL, "reply_to": {"kind": "t3"}})

    def test_close_request_needs_reply_to_and_active_goal(self) -> None:
        self.goals.upsert("g1", GOAL)
        with self.assertRaises(ConflictError) as ctx:
            self.goals.request_close("g1", "complete", 5)
        self.assertIn("reply_to", str(ctx.exception))
        self.goals.upsert("g1", {**GOAL, "reply_to": REPLY})
        with self.assertRaises(ValidationError):
            self.goals.request_close("g1", "delete", 5)
        goal = self.goals.request_close("g1", "cancel", 5)
        self.assertEqual(goal["status"], "active")  # ボードは閉じない
        self.assertEqual((goal["close_request"]["state"], goal["close_request"]["label"]), ("decided", "やめる"))
        with self.assertRaises(ConflictError):
            self.goals.request_close("g1", "complete", 5)  # 送信待ちの間は重ねない
        self.assertIsNone(self.goals.undo_close("g1")["close_request"])

    def test_closing_goal_drops_unsent_request(self) -> None:
        self.goals.upsert("g1", {**GOAL, "reply_to": REPLY})
        self.goals.request_close("g1", "complete", 5)
        goal = self.goals.complete("g1", "マージを確かめた")
        self.assertIsNone(goal["close_request"])
        self.assertIsNone(self.goals.claim_close("g1"))

    def test_old_goals_table_gets_new_columns(self) -> None:
        path = self.tmp / "old.sqlite3"
        with sqlite3.connect(path) as conn:
            conn.executescript("""
                CREATE TABLE goals (key TEXT PRIMARY KEY, title TEXT NOT NULL, description TEXT NOT NULL DEFAULT '',
                  status TEXT NOT NULL DEFAULT 'active', deadline TEXT, progress_json TEXT NOT NULL DEFAULT '[]',
                  card_keys_json TEXT NOT NULL DEFAULT '[]', created_by TEXT NOT NULL, created_at TEXT NOT NULL,
                  updated_at TEXT NOT NULL, completed_at TEXT);
                INSERT INTO goals(key, title, created_by, created_at, updated_at) VALUES ('old', '旧ゴール', 'o', 't', 't');
            """)
        CardStore(db_path=path)
        goal = GoalStore(path).get("old")
        self.assertEqual((goal["title"], goal["reply_to"], goal["close_request"]), ("旧ゴール", None, None))
        self.assertEqual((goal["done_when"], goal["verify_at"], goal["next_check"]), (None, None, None))

    def test_put_again_keeps_done_when_verify_at_and_next_check(self) -> None:
        self.goals.upsert("g1", {**GOAL, "done_when": "公開を確認できる\n関係者が見られる", "verify_at": "架空の管理画面"})
        self.goals.set_next_check("g1", {"next_check": "2026-12-21"})
        goal, _ = self.goals.upsert("g1", {**GOAL, "title": "題を直した"})
        self.assertEqual(goal["done_when"], "公開を確認できる\n関係者が見られる")
        self.assertEqual((goal["verify_at"], goal["next_check"]), ("架空の管理画面", "2026-12-21"))
        goal, _ = self.goals.upsert("g1", {**GOAL, "done_when": "新しい条件"})
        self.assertEqual((goal["done_when"], goal["verify_at"]), ("新しい条件", "架空の管理画面"))

    def test_empty_or_null_clears_done_when_and_verify_at(self) -> None:
        self.goals.upsert("g1", {**GOAL, "done_when": "条件", "verify_at": "場所"})
        goal, _ = self.goals.upsert("g1", {**GOAL, "done_when": "", "verify_at": None})
        self.assertEqual((goal["done_when"], goal["verify_at"]), (None, None))
        self.assertEqual(goal["description"], GOAL["description"])

    def test_text_fields_reject_non_string_and_long_lines(self) -> None:
        for payload in ({**GOAL, "done_when": 3}, {**GOAL, "verify_at": "あ" * 90}):
            with self.assertRaises(ValidationError):
                self.goals.upsert("g1", payload)

    def test_next_check_rules(self) -> None:
        self.goals.upsert("g1", GOAL)
        for bad in ({}, {"next_check": "2026-02-31"}, {"next_check": "12/21"}, {"next_check": 5}):
            with self.assertRaises(ValidationError):
                self.goals.set_next_check("g1", bad)
        with self.assertRaises(ValidationError):
            self.goals.upsert("g1", {**GOAL, "deadline": "2026-02-31"})
        self.goals.set_next_check("g1", {"next_check": "2026-12-21"})
        self.assertIsNone(self.goals.set_next_check("g1", {"next_check": None})["next_check"])
        with self.assertRaises(NotFoundError):
            self.goals.set_next_check("none", {"next_check": None})
        self.goals.complete("g1", "終わった")
        with self.assertRaises(ConflictError):
            self.goals.set_next_check("g1", {"next_check": "2026-12-21"})

    def test_restart_resends_waiting_request_and_fails_interrupted_one(self) -> None:
        for key in ("waiting", "sending"):
            self.goals.upsert(key, {**GOAL, "reply_to": REPLY})
            self.goals.request_close(key, "complete", 0)
        self.goals.claim_close("sending")  # 送信中に止まった
        sent: list = []
        delivery = DeliveryService(self.cards, grace_seconds=0, t3_sender=lambda t, m: sent.append(m))
        self.addCleanup(delivery.shutdown)
        delivery.recover_pending()
        for _ in range(100):
            if sent:
                break
            threading.Event().wait(0.05)
        self.assertEqual(sent, ["[decision-inbox] goal=waiting\nゴールを閉じる依頼: 完了にする（option=complete）\n"])
        self.assertEqual(self.goals.get("sending")["close_request"]["state"], "failed")

    def test_withdrawn_card_does_not_close_goal(self) -> None:
        self.cards.upsert_card("c1", CARD)
        self.goals.upsert("g1", GOAL)
        self.goals.link_card("g1", "c1")
        self.cards.withdraw_card("c1")
        self.assertEqual([g["key"] for g in self.goals.list(["active"])], ["g1"])

    def test_list_puts_nearest_deadline_first_and_filters_status(self) -> None:
        self.goals.upsert("later", {**GOAL, "deadline": "2026-12-20"})
        self.goals.upsert("none", GOAL)
        self.goals.upsert("soon", {**GOAL, "deadline": "2026-12-11"})
        self.goals.upsert("done", GOAL)
        self.goals.complete("done", "結果を確かめた")
        self.assertEqual([g["key"] for g in self.goals.list(["active"])], ["soon", "later", "none"])
        self.assertEqual([g["key"] for g in self.goals.list(["completed"])], ["done"])


class GoalApiTest(unittest.TestCase):
    def setUp(self) -> None:
        env = mock.patch.dict(os.environ, {"DECISION_INBOX_QUIET": "1"})
        env.start()
        self.addCleanup(env.stop)
        tmp = Path(tempfile.mkdtemp())
        store = CardStore(db_path=tmp / "board.sqlite3")
        delivery = DeliveryService(store, grace_seconds=0, delivery_mode="dry-run")
        self.server = DecisionInboxServer(("127.0.0.1", 0), store, delivery)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self._stop)
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"
        store.upsert_card("c1", CARD)

    def _stop(self) -> None:
        self.server.shutdown()
        self.server.delivery.shutdown()
        self.server.server_close()

    def call(self, method, path, payload=None, headers=None):
        data = json.dumps(payload).encode() if payload is not None else None
        req = urllib.request.Request(self.base + path, data=data, method=method,
                                     headers={"Content-Type": "application/json", **(headers or {})})
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            with opener.open(req, timeout=10) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            with e:
                return e.code, json.loads(e.read())

    def test_put_link_progress_list_and_complete(self) -> None:
        key = urllib.parse.quote("goal:架空", safe="")
        self.assertEqual(self.call("PUT", f"/api/goals/{key}", GOAL)[0], 201)
        self.assertEqual(self.call("POST", f"/api/goals/{key}/cards", {"card_key": "c1"})[0], 200)
        self.assertEqual(self.call("POST", f"/api/goals/{key}/progress", {"text": "公開範囲を聞いた"})[0], 200)
        status, res = self.call("GET", "/api/goals?status=active")
        self.assertEqual(status, 200)
        goal = res["goals"][0]
        self.assertEqual(goal["key"], "goal:架空")
        self.assertEqual([c["key"] for c in goal["cards"]], ["c1"])  # カードの中身を添える
        self.assertEqual(goal["cards"][0]["title"], "公開範囲を選ぶ")
        self.assertEqual(self.call("POST", f"/api/goals/{key}/complete", {"reason": "公開を確かめた"})[0], 200)
        self.assertEqual(self.call("GET", "/api/goals?status=active")[1]["goals"], [])
        self.assertEqual(self.call("GET", f"/api/goals/{key}")[1]["goal"]["status"], "completed")

    def board(self, tab):
        status, res = self.call("GET", f"/api/board?tab={tab}")
        self.assertEqual(status, 200, res)
        return {c["key"]: c for c in res["cards"]}, {g["key"]: g for g in res["goals"]}

    def test_board_splits_open_and_closed_items_and_keeps_the_goal_of_each_card(self) -> None:
        store = self.server.store
        for key in ("c2", "c3"):
            store.upsert_card(key, CARD)
        for goal, card in (("g-active", "c1"), ("g-active", "c2"), ("g-done", "c3")):
            self.call("PUT", f"/api/goals/{goal}", GOAL)
            self.call("POST", f"/api/goals/{goal}/cards", {"card_key": card})
        self.call("POST", "/api/goals/g-active/progress", {"text": "1つ目"})
        self.call("POST", "/api/goals/g-active/progress", {"text": "公開範囲を聞いた"})
        self.call("POST", "/api/goals/g-done/complete", {"reason": "確かめた"})
        store.withdraw_card("c2")

        cards, goals = self.board("active")
        self.assertEqual(set(cards), {"c1", "c3"})
        self.assertEqual(cards["c1"], self.call("GET", "/api/cards/c1")[1]["card"])
        self.assertEqual(set(goals), {"g-active", "g-done"})
        self.assertEqual(goals["g-active"]["open_card_count"], 1)
        self.assertEqual(goals["g-active"]["latest_progress"]["text"], "公開範囲を聞いた")
        self.assertEqual(goals["g-active"]["card_keys"], ["c1", "c2"])

        cards, goals = self.board("history")
        self.assertEqual(set(cards), {"c2"})
        self.assertEqual((cards["c2"]["state"], cards["c2"]["partial"]), ("withdrawn", True))
        self.assertEqual(set(goals), {"g-active", "g-done"})
        self.assertEqual(self.call("GET", "/api/board?tab=other")[0], 400)

    def test_board_does_not_grow_with_the_bodies_of_closed_cards(self) -> None:
        self.call("PUT", "/api/goals/g1", GOAL)
        self.call("POST", "/api/goals/g1/cards", {"card_key": "c1"})
        self.server.store.withdraw_card("c1")
        res = json.dumps([self.call("GET", f"/api/board?tab={tab}")[1] for tab in ("active", "history")], ensure_ascii=False)
        self.assertNotIn(CARD["context"], res)

    def test_goal_list_keeps_card_order_and_skips_deleted_cards(self) -> None:
        self.call("PUT", "/api/goals/g1", GOAL)
        for key in ("c3", "c2", "c1"):
            self.server.store.upsert_card(key, CARD)
            self.call("POST", "/api/goals/g1/cards", {"card_key": key})
        self.server.store.delete_card("c2")
        self.assertEqual([c["key"] for c in self.call("GET", "/api/goals")[1]["goals"][0]["cards"]], ["c3", "c1"])

    def test_simultaneous_connections_are_all_answered(self) -> None:
        barrier = threading.Barrier(30)

        def get(_: int) -> int:
            barrier.wait()
            return self.call("GET", "/api/goals")[0]

        with ThreadPoolExecutor(30) as pool:
            for _ in range(5):
                self.assertEqual(set(pool.map(get, range(30))), {200})

    def test_errors_are_reported_with_status(self) -> None:
        self.assertEqual(self.call("PUT", "/api/goals/g1", {**GOAL, "deadline": "明日"})[0], 400)
        self.assertEqual(self.call("POST", "/api/goals/missing/progress", {"text": "進んだ"})[0], 404)
        self.call("PUT", "/api/goals/g1", GOAL)
        self.assertEqual(self.call("POST", "/api/goals/g1/unknown", {})[0], 404)
        self.assertEqual(self.call("GET", "/api/goals?status=closed")[0], 400)

    def test_next_check_endpoint_is_not_close_retry(self) -> None:
        self.call("PUT", "/api/goals/g1", {**GOAL, "reply_to": REPLY})
        status, res = self.call("POST", "/api/goals/g1/next-check", {"next_check": "2026-12-21"})
        self.assertEqual((status, res["goal"]["next_check"]), (200, "2026-12-21"))
        self.assertIsNone(res["goal"]["close_request"])
        self.assertEqual(self.call("PUT", "/api/goals/g1", GOAL)[1]["goal"]["next_check"], "2026-12-21")
        status, res = self.call("POST", "/api/goals/g1/next-check", {"next_check": None})
        self.assertEqual((status, res["goal"]["next_check"]), (200, None))

    def test_next_check_endpoint_errors(self) -> None:
        self.call("PUT", "/api/goals/g1", GOAL)
        self.assertEqual(self.call("POST", "/api/goals/g1/next-check", {})[0], 400)
        self.assertEqual(self.call("POST", "/api/goals/g1/next-check", {"next_check": "2026-02-31"})[0], 400)
        self.assertEqual(self.call("POST", "/api/goals/missing/next-check", {"next_check": None})[0], 404)
        self.call("POST", "/api/goals/g1/cancel", {"reason": "やめた"})
        self.assertEqual(self.call("POST", "/api/goals/g1/next-check", {"next_check": None})[0], 409)

    def test_put_over_api_returns_and_clears_new_fields(self) -> None:
        status, res = self.call("PUT", "/api/goals/g1", {**GOAL, "done_when": "条件", "verify_at": "場所"})
        self.assertEqual((res["goal"]["done_when"], res["goal"]["verify_at"]), ("条件", "場所"))
        self.assertEqual(self.call("PUT", "/api/goals/g1", {**GOAL, "done_when": ""})[1]["goal"]["done_when"], None)
        self.assertEqual(self.call("PUT", "/api/goals/g1", {**GOAL, "deadline": "2026-02-31"})[0], 400)

    def test_close_buttons_wait_grace_then_send_to_reply_to(self) -> None:
        sent: list[tuple[str, str]] = []
        self.server.delivery._t3_sender = lambda thread, msg: sent.append((thread, msg))
        self.server.delivery.grace_seconds = 0.3
        self.call("PUT", "/api/goals/g1", {**GOAL, "reply_to": REPLY})
        status, res = self.call("POST", "/api/goals/g1/close", {"option": "complete"})
        self.assertEqual((status, res["goal"]["close_request"]["state"]), (200, "decided"))
        self.assertEqual(sent, [])  # 猶予の間は送らない
        self._wait(lambda: sent)
        self.assertEqual(sent, [("thread-orch-test",
                                 "[decision-inbox] goal=g1\nゴールを閉じる依頼: 完了にする（option=complete）\n")])
        goal = self.call("GET", "/api/goals/g1")[1]["goal"]
        self.assertEqual((goal["status"], goal["close_request"]["state"]), ("active", "delivered"))

    def test_undo_within_grace_sends_nothing(self) -> None:
        sent: list = []
        self.server.delivery._t3_sender = lambda thread, msg: sent.append(msg)
        self.server.delivery.grace_seconds = 0.3
        self.call("PUT", "/api/goals/g1", {**GOAL, "reply_to": REPLY})
        self.call("POST", "/api/goals/g1/close", {"option": "cancel"})
        status, res = self.call("POST", "/api/goals/g1/close-undo", {})
        self.assertEqual((status, res["goal"]["close_request"]), (200, None))
        threading.Event().wait(0.6)
        self.assertEqual(sent, [])

    def test_failed_send_can_be_retried(self) -> None:
        calls: list = []

        def flaky(thread, msg):
            calls.append(msg)
            if len(calls) == 1:
                raise RuntimeError("t3 が応答しない")
        self.server.delivery._t3_sender = flaky
        self.call("PUT", "/api/goals/g1", {**GOAL, "reply_to": REPLY})
        self.call("POST", "/api/goals/g1/close", {"option": "complete"})
        self._wait(lambda: self.call("GET", "/api/goals/g1")[1]["goal"]["close_request"]["state"] == "failed")
        self.assertIn("t3 が応答しない", self.call("GET", "/api/goals/g1")[1]["goal"]["close_request"]["error"])
        self.assertEqual(self.call("POST", "/api/goals/g1/close-retry", {})[0], 200)
        self._wait(lambda: self.call("GET", "/api/goals/g1")[1]["goal"]["close_request"]["state"] == "delivered")
        self.assertEqual(len(calls), 2)

    def test_close_without_reply_to_is_conflict(self) -> None:
        self.call("PUT", "/api/goals/g1", GOAL)
        self.assertEqual(self.call("POST", "/api/goals/g1/close", {"option": "complete"})[0], 409)

    def test_cancel_and_move_over_api(self) -> None:
        self.call("PUT", "/api/goals/g1", GOAL)
        self.call("PUT", "/api/goals/g2", GOAL)
        self.call("POST", "/api/goals/g1/cards", {"card_key": "c1"})
        self.assertEqual(self.call("POST", "/api/goals/g2/cards", {"card_key": "c1"})[0], 409)
        status, res = self.call("POST", "/api/goals/g2/cards", {"card_key": "c1", "move": True})
        self.assertEqual((status, res["goal"]["card_keys"]), (200, ["c1"]))
        self.assertEqual(self.call("POST", "/api/goals/g1/cancel", {"reason": "利用者が「やめた」と言った"})[0], 200)
        closed = self.call("GET", "/api/goals?status=completed,cancelled")[1]["goals"]
        self.assertEqual([(g["key"], g["status"]) for g in closed], [("g1", "cancelled")])
        self.assertEqual([g["key"] for g in self.call("GET", "/api/goals?status=active")[1]["goals"]], ["g2"])

    @staticmethod
    def _wait(cond, timeout: float = 5.0) -> None:
        end = threading.Event()
        for _ in range(int(timeout / 0.05)):
            if cond():
                return
            end.wait(0.05)
        raise AssertionError("時間内に条件を満たさなかった")

    def test_foreign_origin_cannot_write(self) -> None:
        status, _ = self.call("PUT", "/api/goals/g1", GOAL, headers={"Origin": "https://evil.example.com"})
        self.assertEqual(status, 403)


if __name__ == "__main__":
    unittest.main()
