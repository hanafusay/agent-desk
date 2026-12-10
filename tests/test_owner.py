from __future__ import annotations

import json
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path

from app.store import SCHEMA_SQL, CardStore, ConflictError, ValidationError

REPLY_TO = {"kind": "file", "path": "/tmp/decision-inbox-test-reply.json"}


def work_card(**overrides):
    base = {
        "project": "架空プロダクトB",
        "title": "テスト環境のデータ移行",
        "context": "架空プロダクトBのテスト環境でデータを移行している。",
        "recommendation": "移行スクリプトを dry-run してから本実行する。",
        "owner": "agent",
        "next_action": "dry-run の結果を確かめる",
        "reply_to": REPLY_TO,
        "created_by": "worker-mock",
    }
    base.update(overrides)
    return base


def decision_card(**overrides):
    base = {
        "project": "架空プロダクトA",
        "context": "架空プロダクトAの再開日を決める。",
        "recommendation": "12/10に再開する。",
        "issues": [{"question": "再開日をいつにするか"}],
        "options": [{"id": "approve", "label": "推奨どおり", "effect": "12/10に再開する"}],
        "reply_to": REPLY_TO,
        "created_by": "orchestrator-mock",
    }
    base.update(overrides)
    return base


class OwnerTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmpdir.name) / "test.sqlite3"
        self.store = CardStore(db_path=self.db_path)

    def tearDown(self) -> None:
        self.tmpdir.cleanup()

    def test_decision_card_defaults_to_human_owner(self) -> None:
        card, _ = self.store.upsert_card("decision", decision_card())
        self.assertEqual(card["owner"], "human")
        self.assertIsNone(card["next_action"])
        self.assertEqual(card["last_activity_at"], card["created_at"])

    def test_work_card_needs_no_options_or_issues(self) -> None:
        card, _ = self.store.upsert_card("work", work_card())
        self.assertEqual(card["owner"], "agent")
        self.assertEqual(card["options"], [])
        self.assertEqual(card["issues"], [])
        self.assertEqual(card["next_action"], "dry-run の結果を確かめる")

    def test_work_card_requires_next_action(self) -> None:
        with self.assertRaises(ValidationError) as ctx:
            self.store.upsert_card("work", work_card(next_action="  "))
        self.assertIn("next_action", " ".join(ctx.exception.details))

    def test_external_owner_requires_waiting_on(self) -> None:
        with self.assertRaises(ValidationError) as ctx:
            self.store.upsert_card("work", work_card(owner="external"))
        self.assertIn("waiting_on", " ".join(ctx.exception.details))
        card, _ = self.store.upsert_card("work", work_card(owner="external", waiting_on="架空商事"))
        self.assertEqual(card["waiting_on"], "架空商事")

    def test_waiting_on_is_dropped_unless_external(self) -> None:
        card, _ = self.store.upsert_card("work", work_card(waiting_on="架空商事"))
        self.assertIsNone(card["waiting_on"])

    def test_unknown_owner_is_rejected(self) -> None:
        with self.assertRaises(ValidationError):
            self.store.upsert_card("work", work_card(owner="someone"))

    def test_client_cannot_set_last_activity_at(self) -> None:
        card, _ = self.store.upsert_card("work", work_card(last_activity_at="2000-01-01T00:00:00+09:00"))
        self.assertEqual(card["last_activity_at"], card["created_at"])

    def test_last_activity_moves_only_when_owner_or_next_action_changes(self) -> None:
        first, _ = self.store.upsert_card("work", work_card())
        time.sleep(0.01)
        same, _ = self.store.upsert_card("work", work_card(context="文面だけ直した"))
        self.assertEqual(same["last_activity_at"], first["last_activity_at"])
        time.sleep(0.01)
        moved, _ = self.store.upsert_card("work", work_card(next_action="本実行する"))
        self.assertGreater(moved["last_activity_at"], first["last_activity_at"])
        time.sleep(0.01)
        handed, _ = self.store.upsert_card("work", work_card(next_action="本実行する", owner="external", waiting_on="架空商事"))
        self.assertGreater(handed["last_activity_at"], moved["last_activity_at"])

    def test_changing_who_we_wait_on_moves_last_activity(self) -> None:
        first, _ = self.store.upsert_card("work", work_card(owner="external", waiting_on="架空商事"))
        time.sleep(0.01)
        moved, _ = self.store.upsert_card("work", work_card(owner="external", waiting_on="架空工業"))
        self.assertGreater(moved["last_activity_at"], first["last_activity_at"])

    def test_list_puts_decisions_before_work(self) -> None:
        self.store.upsert_card("work", work_card(priority="high"))
        self.store.upsert_card("decision", decision_card())
        self.assertEqual([c["key"] for c in self.store.list_cards(["open"])], ["decision", "work"])

    def test_answered_tab_is_newest_answer_first(self) -> None:
        """返答済みは回答時刻の新しい順だけ。優先度・期限・担当・状態では分けない。"""
        self.store.upsert_card("old-high", decision_card(priority="high", deadline="2020-01-01"))
        self.store.decide_card("old-high", "approve", grace_seconds=0)
        self.store.mark_delivered("old-high")
        time.sleep(0.02)
        self.store.upsert_card("mid-work", work_card(priority="high", deadline="2020-01-02"))
        self.store.withdraw_card("mid-work")
        time.sleep(0.02)
        self.store.upsert_card("new-normal", decision_card(priority="normal"))
        self.store.decide_card("new-normal", "approve", grace_seconds=0)
        time.sleep(0.02)
        # 返送が後でも、並びは回答した時刻のまま
        self.store.mark_delivered("new-normal")
        self.store.mark_delivered("old-high")

        answered = self.store.list_cards(["withdrawn", "delivered"])
        self.assertEqual([c["key"] for c in answered], ["new-normal", "mid-work", "old-high"])
        self.assertEqual(
            [c["decided_at"] or c["updated_at"] for c in answered],
            sorted((c["decided_at"] or c["updated_at"] for c in answered), reverse=True),
        )

    def test_state_changes_move_last_activity(self) -> None:
        created, _ = self.store.upsert_card("work", work_card())
        time.sleep(0.01)
        withdrawn = self.store.withdraw_card("work")
        self.assertGreater(withdrawn["last_activity_at"], created["last_activity_at"])
        time.sleep(0.01)
        reopened, _ = self.store.upsert_card("work", work_card())
        self.assertGreater(reopened["last_activity_at"], withdrawn["last_activity_at"])

    def test_decide_moves_last_activity(self) -> None:
        created, _ = self.store.upsert_card("decision", decision_card())
        time.sleep(0.01)
        decided = self.store.decide_card("decision", "approve", grace_seconds=0)
        self.assertGreater(decided["last_activity_at"], created["last_activity_at"])

    def test_work_card_cannot_be_decided(self) -> None:
        self.store.upsert_card("work", work_card())
        with self.assertRaises(ConflictError):
            self.store.decide_card("work", "__other__", note="進めて")


class MigrationTest(unittest.TestCase):
    def test_existing_database_gains_owner_columns(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "old.sqlite3"
            old_schema = SCHEMA_SQL
            for line in (
                ",\n    owner TEXT NOT NULL DEFAULT 'human'",
                ",\n    waiting_on TEXT",
                ",\n    next_action TEXT",
                ",\n    last_activity_at TEXT",
            ):
                self.assertIn(line, old_schema)
                old_schema = old_schema.replace(line, "")
            conn = sqlite3.connect(db_path)
            conn.executescript(old_schema)
            conn.execute(
                """
                INSERT INTO cards (key, project, title, context, recommendation, issues_json, options_json,
                    reply_to_json, created_by, created_at, updated_at)
                VALUES ('old', '架空プロダクトA', '古いカード', '文脈', '推奨', '[]', ?, ?, 'mock', ?, ?)
                """,
                (
                    json.dumps([{"id": "approve", "label": "推奨どおり", "effect": "進める"}]),
                    json.dumps(REPLY_TO),
                    "2026-12-01T09:00:00.000+09:00",
                    "2026-12-02T09:00:00.000+09:00",
                ),
            )
            conn.commit()
            conn.close()

            card = CardStore(db_path=db_path).get_card("old")
            self.assertEqual(card["owner"], "human")
            self.assertEqual(card["last_activity_at"], "2026-12-02T09:00:00.000+09:00")
            self.assertEqual(card["options"][-1]["id"], "__other__")
            CardStore(db_path=db_path)


if __name__ == "__main__":
    unittest.main()
