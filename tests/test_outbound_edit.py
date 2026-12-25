from __future__ import annotations

import json
import shutil
import sqlite3
import subprocess
import tempfile
import unittest
from pathlib import Path

from app.delivery import DeliveryService
from app.store import SCHEMA_SQL, CardStore, ConflictError, ValidationError, compute_outbound_hash

ROOT = Path(__file__).resolve().parent.parent
FIRST = {"channel": "Slack", "to": "#架空チャンネル", "body": "担当の文面1"}
SECOND = {"channel": "メール", "to": "架空 太郎", "body": "担当の文面2"}


class OutboundEditTest(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.store = CardStore(db_path=self.dir / "db.sqlite3")
        self.addCleanup(self.store.close)
        self.sent: list[str] = []
        self.delivery = DeliveryService(self.store, grace_seconds=0, t3_sender=lambda _thread, message: self.sent.append(message))

    def put(self, *outbound: dict, **overrides) -> dict:
        payload = {
            "project": "架空プロダクトA", "context": "架空の返信を送る。", "recommendation": "この文面で送る。",
            "issues": [{"question": "送るか"}], "options": [{"id": "send", "label": "送る", "effect": "送る"}],
            "reply_to": {"kind": "t3", "thread_id": "t-1"}, "created_by": "test-agent", "outbound": list(outbound),
        }
        return self.store.upsert_card("c1", {**payload, **overrides})[0]

    def edit(self, index: int, body: str) -> dict:
        return self.store.edit_outbound("c1", index, self.store.get_card("c1")["outbound"][index], body)

    def bodies(self) -> list[str]:
        return [item["body"] for item in self.store.get_card("c1")["outbound"]]

    def approve(self, confirmed: str | None = None) -> str:
        confirmed = confirmed or self.store.get_card("c1")["outbound_hash"]
        self.store.decide_card("c1", "send", confirmed_outbound_hash=confirmed)
        self.delivery.deliver_now("c1")
        return self.sent[-1]

    def test_approving_after_an_edit_returns_the_edited_text(self) -> None:
        before = self.put(FIRST, SECOND)
        self.edit(1, "利用者の文面\n\n2行目")
        edited = [FIRST, {**SECOND, "body": "利用者の文面\n\n2行目"}]
        with self.assertRaises(ValidationError):
            self.approve(before["outbound_hash"])
        message = self.approve(compute_outbound_hash(edited))
        self.assertIn(f"承認文案ハッシュ: {compute_outbound_hash(edited)}\n", message)
        self.assertIn("2件中1件の本文を書き直した", message)
        self.assertIn("--- 2件目の編集後の全文（メール / 宛先: 架空 太郎）ここから ---\n利用者の文面\n\n2行目\n--- 2件目", message)
        self.assertNotIn("担当の文面", message)

    def test_reply_is_unchanged_without_an_edit(self) -> None:
        card = self.put(FIRST)
        self.assertEqual(
            self.approve(), f"[decision-inbox] key=c1\n判断: 送る（option=send）\n承認文案ハッシュ: {card['outbound_hash']}\n"
        )

    def test_file_reply_carries_the_approved_outbound(self) -> None:
        out = self.dir / "reply.json"
        self.put(FIRST, reply_to={"kind": "file", "path": str(out)})
        self.edit(0, "利用者の文面")
        self.store.decide_card("c1", "send", confirmed_outbound_hash=self.store.get_card("c1")["outbound_hash"])
        self.delivery.deliver_now("c1")
        reply = json.loads(out.read_text(encoding="utf-8"))
        self.assertEqual(reply["outbound"], [{**FIRST, "body": "利用者の文面"}])
        self.assertTrue(reply["outbound_edited"])

    def test_restoring_the_original_text_leaves_no_edit(self) -> None:
        original = self.put(FIRST)
        self.edit(0, "利用者の文面")
        card = self.edit(0, FIRST["body"])
        self.assertEqual((card["outbound_edits"], card["outbound_hash"]), ([], original["outbound_hash"]))

    def test_reput_with_the_original_or_edited_text_keeps_the_edit(self) -> None:
        self.put(FIRST, SECOND)
        self.edit(0, "利用者の文面")
        for drafts in ([FIRST, SECOND], [SECOND, FIRST], [{**FIRST, "body": "利用者の文面"}], [FIRST]):
            with self.subTest(drafts=drafts):
                self.put(*drafts)
                self.assertIn("利用者の文面", self.bodies())
                self.assertNotIn(FIRST["body"], self.bodies())
        self.assertIn("利用者の文面", self.approve())

    def test_reput_with_another_text_blocks_the_decision_until_one_is_chosen(self) -> None:
        newer = {**FIRST, "body": "担当の新しい文面"}
        for chosen, noted in (("利用者の文面", True), ("担当の新しい文面", False)):
            with self.subTest(chosen=chosen):
                if self.sent:
                    self.store.delete_card("c1")
                self.put(FIRST)
                self.edit(0, "利用者の文面")
                card = self.put(newer)
                self.assertEqual(card["outbound"], [newer])
                self.assertEqual([e["body"] for e in card["outbound_edits"]], ["利用者の文面"])
                with self.assertRaises(ValidationError):
                    self.approve()
                self.edit(0, chosen)
                message = self.approve()
                self.assertEqual(self.bodies(), [chosen])
                self.assertEqual("利用者の文面" in message, noted)

    def test_edit_survives_a_reput_after_the_answer(self) -> None:
        self.put(FIRST)
        self.edit(0, "利用者の文面")
        self.approve()
        self.put(FIRST)
        self.assertEqual(self.bodies(), ["利用者の文面"])

    def test_removed_destination_blocks_the_decision_until_the_edit_is_discarded(self) -> None:
        self.put(FIRST, SECOND)
        self.edit(0, "利用者の文面")
        edit = self.put(SECOND)["outbound_edits"][0]
        self.assertEqual((edit["status"], edit["body"]), ("removed", "利用者の文面"))
        with self.assertRaises(ValidationError):
            self.approve()
        self.store.discard_removed_edit("c1", edit)
        self.assertNotIn("外部送信案の編集", self.approve())

    def test_edits_follow_their_own_text_when_destinations_repeat(self) -> None:
        other = {**FIRST, "body": "同じ宛先の別の文面"}
        self.put(FIRST, other)
        self.edit(1, "利用者の文面")
        self.put(other, FIRST)
        self.assertEqual(self.bodies(), ["利用者の文面", FIRST["body"]])

    def test_swapped_texts_survive_the_same_reput(self) -> None:
        other = {**FIRST, "body": "同じ宛先の別の文面"}
        self.put(FIRST, other)
        self.edit(1, FIRST["body"])
        self.edit(0, other["body"])
        self.put(FIRST, other)
        self.assertEqual(self.bodies(), [other["body"], FIRST["body"]])

    def test_removing_the_edited_text_leaves_its_neighbour_alone(self) -> None:
        other = {**FIRST, "body": "同じ宛先の別の文面"}
        self.put(FIRST, other)
        self.edit(0, "利用者の文面")
        card = self.put(other)
        self.assertEqual((card["outbound"], card["outbound_edits"][0]["status"]), ([other], "removed"))

    def test_edit_follows_its_text_when_only_the_order_changed(self) -> None:
        self.put(FIRST, SECOND)
        self.put(SECOND, FIRST)
        self.store.edit_outbound("c1", 0, FIRST, "利用者の文面")
        self.assertEqual(self.bodies(), [SECOND["body"], "利用者の文面"])

    def test_edit_started_from_an_older_text_is_rejected(self) -> None:
        self.put(FIRST)
        self.put({**FIRST, "body": "担当の新しい文面"})
        with self.assertRaises(ConflictError):
            self.store.edit_outbound("c1", 0, FIRST, "利用者の文面")
        self.assertEqual(self.bodies(), ["担当の新しい文面"])

    def test_answered_card_and_invalid_input_are_rejected(self) -> None:
        self.put(FIRST)
        for index, expected, body in ((0, FIRST, " \n"), ("0", FIRST, "利用者の文面"), (0, None, "利用者の文面")):
            with self.assertRaises(ValidationError):
                self.store.edit_outbound("c1", index, expected, body)
        self.approve()
        with self.assertRaises(ConflictError):
            self.edit(0, "利用者の文面")

    def test_existing_database_is_migrated(self) -> None:
        old_schema = SCHEMA_SQL.replace(",\n    outbound_edits_json TEXT NOT NULL DEFAULT '[]'", "")
        self.assertNotIn("outbound_edits_json", old_schema)
        db = self.dir / "old.sqlite3"
        with sqlite3.connect(db) as conn:
            conn.executescript(old_schema)
            conn.execute(
                "INSERT INTO cards (key, project, title, context, recommendation, issues_json, options_json,"
                " reply_to_json, created_by, created_at, updated_at, outbound_json) VALUES"
                " ('old', '架空プロダクトA', 't', 'c', 'r', '[]', '[]', '{}', 'test-agent', 'x', 'x', ?)",
                (json.dumps([FIRST]),),
            )
        conn.close()
        store = CardStore(db_path=db)
        self.addCleanup(store.close)
        self.assertEqual(store.get_card("old")["outbound_edits"], [])
        self.assertEqual(store.edit_outbound("old", 0, FIRST, "利用者の文面")["outbound"][0]["body"], "利用者の文面")


NODE_SCRIPT = r"""
const assert = require("node:assert/strict");
const { findSameDestination } = require(process.argv[1]);
const a = { channel: "Slack", to: "#a", body: "1" };
const b = { channel: "Slack", to: "#b", body: "2" };
assert.deepEqual(findSameDestination([b, a], 0, a), { index: 1, item: a });
assert.deepEqual(findSameDestination([{ ...a, body: "9" }, b], 0, a), { index: 0, item: { ...a, body: "9" } });
assert.deepEqual(findSameDestination([{ ...a, body: "9" }, { ...a, body: "8" }], 1, a).index, 1);
assert.equal(findSameDestination([b], 0, a), null);
"""


@unittest.skipUnless(shutil.which("node"), "node が無い")
class FindSameDestinationTest(unittest.TestCase):
    def test_editor_finds_the_same_destination_after_a_reput(self) -> None:
        proc = subprocess.run(
            ["node", "-e", NODE_SCRIPT, str(ROOT / "static" / "outbound.js")], capture_output=True, text=True, timeout=30
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)


if __name__ == "__main__":
    unittest.main()
