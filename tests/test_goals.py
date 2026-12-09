"""ゴールの保存と API のテスト。架空のプロジェクトとキーだけを使う。"""
from __future__ import annotations

import json
import os
import tempfile
import threading
import unittest
import urllib.error
import urllib.parse
import urllib.request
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


class GoalStoreTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.cards = CardStore(db_path=self.tmp / "board.sqlite3")
        self.goals = GoalStore(self.cards.db_path)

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

    def test_withdrawn_card_does_not_close_goal(self) -> None:
        self.cards.upsert_card("c1", CARD)
        self.goals.upsert("g1", GOAL)
        self.goals.link_card("g1", "c1")
        self.cards.withdraw_card("c1")
        self.assertEqual([g["key"] for g in self.goals.list("active")], ["g1"])

    def test_list_puts_nearest_deadline_first_and_filters_status(self) -> None:
        self.goals.upsert("later", {**GOAL, "deadline": "2026-12-20"})
        self.goals.upsert("none", GOAL)
        self.goals.upsert("soon", {**GOAL, "deadline": "2026-12-11"})
        self.goals.upsert("done", GOAL)
        self.goals.complete("done", "結果を確かめた")
        self.assertEqual([g["key"] for g in self.goals.list("active")], ["soon", "later", "none"])
        self.assertEqual([g["key"] for g in self.goals.list("completed")], ["done"])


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

    def test_errors_are_reported_with_status(self) -> None:
        self.assertEqual(self.call("PUT", "/api/goals/g1", {**GOAL, "deadline": "明日"})[0], 400)
        self.assertEqual(self.call("POST", "/api/goals/missing/progress", {"text": "進んだ"})[0], 404)
        self.call("PUT", "/api/goals/g1", GOAL)
        self.assertEqual(self.call("POST", "/api/goals/g1/unknown", {})[0], 404)
        self.assertEqual(self.call("GET", "/api/goals?status=closed")[0], 400)

    def test_foreign_origin_cannot_write(self) -> None:
        status, _ = self.call("PUT", "/api/goals/g1", GOAL, headers={"Origin": "https://evil.example.com"})
        self.assertEqual(status, 403)


if __name__ == "__main__":
    unittest.main()
