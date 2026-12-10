"""カード・ゴール共通の固定ID（#番号）と固有URL（/items/<number>）のテスト。"""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

from app.delivery import DeliveryService
from app.goals import GoalStore
from app.server import DecisionInboxServer
from app.store import CardStore

ROOT = Path(__file__).resolve().parent.parent

DECISION_CARD = {
    "project": "架空プロダクトA",
    "title": "公開範囲を選ぶ",
    "context": "架空の資料の公開範囲を決める。",
    "recommendation": "社内だけに公開する。",
    "issues": [{"question": "誰に見せるか"}],
    "options": [{"id": "internal", "label": "社内だけ", "effect": "社内だけに公開する"}],
    "reply_to": {"kind": "file", "path": "/tmp/decision-inbox-item-number-test.json"},
    "created_by": "orchestrator-mock",
}

WORK_CARD = {
    "project": "架空プロダクトB",
    "title": "検証を進める",
    "context": "架空の機能の検証を進めている。",
    "recommendation": "手順どおり確かめる。",
    "owner": "agent",
    "next_action": "テストを実行する",
    "reply_to": {"kind": "file", "path": "/tmp/decision-inbox-item-number-test.json"},
    "created_by": "worker-mock",
}

GOAL_PAYLOAD = {
    "title": "架空のリリースを完了する",
    "description": "達成の条件: 確認を終えたとき。",
    "created_by": "orchestrator-mock",
}


class ItemNumberStoreTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmpdir.name) / "board.sqlite3"
        self.cards = CardStore(db_path=self.db_path)
        self.goals = GoalStore(self.db_path)

    def tearDown(self) -> None:
        self.tmpdir.cleanup()

    def test_cards_and_goals_share_monotonic_fixed_numbers(self) -> None:
        c1, _ = self.cards.upsert_card("c1", DECISION_CARD)
        g1, _ = self.goals.upsert("g1", GOAL_PAYLOAD)
        c2, _ = self.cards.upsert_card("c2", WORK_CARD)
        self.assertEqual((c1["number"], g1["number"], c2["number"]), (1, 2, 3))

        # 同じキーの上書きでは番号を変えず、シーケンスも飛ばさない
        c1_updated, created = self.cards.upsert_card("c1", {**DECISION_CARD, "title": "公開範囲を決め直す"})
        self.assertFalse(created)
        self.assertEqual(c1_updated["number"], 1)

        g1_updated, g_created = self.goals.upsert("g1", {**GOAL_PAYLOAD, "title": "架空のリリースを仕上げる"})
        self.assertFalse(g_created)
        self.assertEqual(g1_updated["number"], 2)

        c3, _ = self.cards.upsert_card("c3", DECISION_CARD)
        self.assertEqual(c3["number"], 4)

        # 削除しても番号は再利用しない
        self.cards.delete_card("c3")
        g2, _ = self.goals.upsert("g2", GOAL_PAYLOAD)
        self.assertEqual(g2["number"], 5)

    def test_migration_assigns_numbers_without_altering_existing_data_or_order(self) -> None:
        legacy_db = Path(self.tmpdir.name) / "legacy.sqlite3"
        with sqlite3.connect(legacy_db) as conn:
            conn.executescript("""
                CREATE TABLE cards (
                    key TEXT PRIMARY KEY,
                    project TEXT NOT NULL,
                    title TEXT NOT NULL,
                    context TEXT NOT NULL,
                    recommendation TEXT NOT NULL,
                    issues_json TEXT NOT NULL,
                    options_json TEXT NOT NULL,
                    deadline TEXT,
                    priority TEXT NOT NULL DEFAULT 'normal',
                    sources_json TEXT NOT NULL DEFAULT '[]',
                    reply_to_json TEXT NOT NULL,
                    outbound_json TEXT NOT NULL DEFAULT '[]',
                    outbound_hash TEXT,
                    created_by TEXT NOT NULL,
                    issue_id TEXT,
                    issue_url TEXT,
                    state TEXT NOT NULL DEFAULT 'open',
                    decision_option TEXT,
                    decision_label TEXT,
                    decision_note TEXT,
                    decided_at TEXT,
                    grace_until TEXT,
                    delivering INTEGER NOT NULL DEFAULT 0,
                    t3_delivered INTEGER NOT NULL DEFAULT 0,
                    delivered_at TEXT,
                    notion_sync_status TEXT,
                    last_error TEXT,
                    retry_count INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    owner TEXT NOT NULL DEFAULT 'human',
                    waiting_on TEXT,
                    next_action TEXT,
                    last_activity_at TEXT,
                    media_json TEXT NOT NULL DEFAULT '[]'
                );
                CREATE TABLE goals (
                    key TEXT PRIMARY KEY,
                    title TEXT NOT NULL,
                    description TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'active',
                    deadline TEXT,
                    progress_json TEXT NOT NULL DEFAULT '[]',
                    card_keys_json TEXT NOT NULL DEFAULT '[]',
                    created_by TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    completed_at TEXT
                );
            """)
            conn.execute(
                """
                INSERT INTO cards (
                    key, project, title, context, recommendation, issues_json, options_json,
                    deadline, priority, reply_to_json, created_by, state,
                    decision_option, decision_label, decision_note, decided_at,
                    created_at, updated_at, owner, last_activity_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    "c-done", "架空A", "回答済みカード", "背景1", "推奨1", "[]", "[]",
                    None, "normal", '{"kind":"file","path":"/tmp/x"}', "agent-1", "delivered",
                    "approve", "承認", "問題なし", "2026-12-01T12:00:00+09:00",
                    "2026-12-01T10:00:00+09:00", "2026-12-01T12:05:00+09:00", "human", "2026-12-01T12:05:00+09:00",
                ),
            )
            conn.execute(
                """
                INSERT INTO goals (
                    key, title, description, status, deadline, progress_json, card_keys_json,
                    created_by, created_at, updated_at, completed_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    "g-old", "既存ゴール", "条件", "active", "2026-12-15",
                    '[{"at":"2026-12-02T09:00:00+09:00","text":"着手"}]', '["c-open"]',
                    "orch-1", "2026-12-02T09:00:00+09:00", "2026-12-02T09:30:00+09:00", None,
                ),
            )
            conn.execute(
                """
                INSERT INTO cards (
                    key, project, title, context, recommendation, issues_json, options_json,
                    deadline, priority, reply_to_json, created_by, state,
                    created_at, updated_at, owner, next_action, last_activity_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    "c-work", "架空B", "進行中カード", "背景2", "推奨2", "[]", "[]",
                    None, "normal", '{"kind":"file","path":"/tmp/x"}', "agent-2", "open",
                    "2026-12-03T08:00:00+09:00", "2026-12-03T08:00:00+09:00", "agent", "対応中", "2026-12-03T08:00:00+09:00",
                ),
            )
            conn.execute(
                """
                INSERT INTO cards (
                    key, project, title, context, recommendation, issues_json, options_json,
                    deadline, priority, reply_to_json, created_by, state,
                    created_at, updated_at, owner, last_activity_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    "c-open", "架空A", "判断待ちカード", "背景3", "推奨3", "[]", "[]",
                    "2026-12-10", "high", '{"kind":"file","path":"/tmp/x"}', "agent-1", "open",
                    "2026-12-04T08:00:00+09:00", "2026-12-04T08:10:00+09:00", "human", "2026-12-04T08:10:00+09:00",
                ),
            )

        cards_store = CardStore(db_path=legacy_db)
        goals_store = GoalStore(legacy_db)

        # 作成順（created_at 昇順）に 1..4 が振られる
        self.assertEqual(cards_store.get_card("c-done")["number"], 1)
        self.assertEqual(goals_store.get("g-old")["number"], 2)
        self.assertEqual(cards_store.get_card("c-work")["number"], 3)
        self.assertEqual(cards_store.get_card("c-open")["number"], 4)

        # 既存の内容・回答・状態・時刻は一切変更されない
        done = cards_store.get_card("c-done")
        self.assertEqual(
            (done["state"], done["decision_option"], done["decision_label"], done["decision_note"],
             done["decided_at"], done["updated_at"], done["last_activity_at"]),
            ("delivered", "approve", "承認", "問題なし",
             "2026-12-01T12:00:00+09:00", "2026-12-01T12:05:00+09:00", "2026-12-01T12:05:00+09:00"),
        )
        goal = goals_store.get("g-old")
        self.assertEqual((goal["status"], goal["updated_at"], goal["card_keys"]),
                         ("active", "2026-12-02T09:30:00+09:00", ["c-open"]))

        # 既存の並び順も維持（active は判断待ちが先、進行中が後）
        self.assertEqual([c["key"] for c in cards_store.list_cards(["open", "decided", "failed"])], ["c-open", "c-work"])

        # 再起動しても番号は変わらず、新規は 5 になる
        cards_store2 = CardStore(db_path=legacy_db)
        goals_store2 = GoalStore(legacy_db)
        self.assertEqual(cards_store2.get_card("c-open")["number"], 4)
        self.assertEqual(goals_store2.get("g-old")["number"], 2)
        c_new, _ = cards_store2.upsert_card("c-new", DECISION_CARD)
        self.assertEqual(c_new["number"], 5)


class ItemUrlApiAndCliTest(unittest.TestCase):
    def setUp(self) -> None:
        self._env = mock.patch.dict(os.environ, {"DECISION_INBOX_QUIET": "1"})
        self._env.start()
        self.addCleanup(self._env.stop)
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)
        self.store = CardStore(db_path=Path(self.tmpdir.name) / "board.sqlite3")
        self.delivery = DeliveryService(self.store, grace_seconds=0, delivery_mode="dry-run")
        self.server = DecisionInboxServer(("127.0.0.1", 0), self.store, self.delivery)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self._stop)
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"

    def _stop(self) -> None:
        self.server.shutdown()
        self.server.delivery.shutdown()
        self.server.server_close()

    def get(self, path: str) -> tuple[int, str, str]:
        req = urllib.request.Request(self.base + path, method="GET")
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            with opener.open(req, timeout=10) as r:
                return r.status, r.headers.get("Content-Type", ""), r.read().decode("utf-8")
        except urllib.error.HTTPError as e:
            with e:
                return e.code, e.headers.get("Content-Type", ""), e.read().decode("utf-8")

    def test_item_api_and_spa_route_and_cli(self) -> None:
        c1, _ = self.store.upsert_card("card-1", DECISION_CARD)
        g1, _ = self.delivery.goals.upsert("goal-1", GOAL_PAYLOAD)
        self.delivery.goals.link_card("goal-1", "card-1")
        c2, _ = self.store.upsert_card("card-2", WORK_CARD)
        self.store.withdraw_card("card-2")

        # カード（open）とゴールと閉じたカードすべてを /api/items/<number> で取得できる
        st1, _, body1 = self.get(f"/api/items/{c1['number']}")
        self.assertEqual(st1, 200)
        d1 = json.loads(body1)
        self.assertEqual((d1["kind"], d1["number"], d1["key"], d1["url"]), ("card", 1, "card-1", "/items/1"))
        self.assertEqual(d1["card"]["number"], 1)

        st2, _, body2 = self.get(f"/api/items/{g1['number']}")
        self.assertEqual(st2, 200)
        d2 = json.loads(body2)
        self.assertEqual((d2["kind"], d2["number"], d2["key"], d2["url"]), ("goal", 2, "goal-1", "/items/2"))
        self.assertEqual(d2["goal"]["cards"][0]["number"], 1)

        st3, _, body3 = self.get(f"/api/items/{c2['number']}")
        self.assertEqual(st3, 200)
        self.assertEqual(json.loads(body3)["card"]["state"], "withdrawn")

        # 存在しない番号・不正パスは 404
        for bad in ("/api/items/999", "/api/items/0", "/api/items/abc", "/items/0", "/items/abc"):
            st, _, _ = self.get(bad)
            self.assertEqual(st, 404, bad)

        # /items/<number> は index.html を返す
        for ok_path in ("/items/1", "/items/2/", "/items/999"):
            st, ctype, html = self.get(ok_path)
            self.assertEqual(st, 200, ok_path)
            self.assertIn("text/html", ctype)
            self.assertIn("id=\"app\"", html)

        # CLI show で #番号 と URL の両方が引ける
        cli = str(ROOT / "bin" / "decision-inbox")
        for ref, expected_key in (("#1", "card-1"), (f"{self.base}/items/2", "goal-1"), ("card-1", "card-1")):
            p = subprocess.run([sys.executable, cli, "--url", self.base, "show", ref],
                               capture_output=True, text=True, timeout=10)
            self.assertEqual(p.returncode, 0, p.stderr)
            out = json.loads(p.stdout)
            actual_key = out.get("key") or out.get("card", {}).get("key")
            self.assertEqual(actual_key, expected_key)


NODE_URL_TEST = r"""
const assert = require("node:assert/strict");
const { isValidItemNumber, formatItemId, itemPath, parseItemNumber } = require(process.argv[1]);

assert.equal(isValidItemNumber(1), true);
assert.equal(isValidItemNumber(42), true);
assert.equal(isValidItemNumber(0), false);
assert.equal(isValidItemNumber(-1), false);
assert.equal(isValidItemNumber(1.5), false);
assert.equal(isValidItemNumber("42"), false);

assert.equal(formatItemId(42), "#42");
assert.equal(formatItemId(null), "");
assert.equal(itemPath(42), "/items/42");
assert.equal(itemPath(null), "/");

assert.equal(parseItemNumber("/items/42", "", ""), 42);
assert.equal(parseItemNumber("/items/42/", "", ""), 42);
assert.equal(parseItemNumber("/", "?id=7", ""), 7);
assert.equal(parseItemNumber("/", "?item=15", ""), 15);
assert.equal(parseItemNumber("/", "", "#99"), 99);
assert.equal(parseItemNumber("/items/0", "", ""), null);
assert.equal(parseItemNumber("/items/abc", "", ""), null);
assert.equal(parseItemNumber("/", "", ""), null);
assert.equal(parseItemNumber("/", "?id=0", ""), null);
console.log("ok");
"""


@unittest.skipUnless(shutil.which("node"), "node が無い")
class StaticUrlHelperTest(unittest.TestCase):
    def test_url_and_id_helpers(self) -> None:
        p = subprocess.run(
            ["node", "-e", NODE_URL_TEST, str(ROOT / "static" / "api.js")],
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(p.stdout.strip(), "ok")


if __name__ == "__main__":
    unittest.main()
