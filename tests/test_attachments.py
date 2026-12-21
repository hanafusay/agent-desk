"""補足に添える画像のアップロード、判断への紐付け、返信の本文のテスト。画像はテストの中で作る。"""
from __future__ import annotations

import hashlib
import http.client
import json
import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from app.delivery import DeliveryService, format_reply_message
from app.server import DecisionInboxServer
from app.store import ADDED_COLUMNS, SCHEMA_SQL, CardStore

PNG = b"\x89PNG\r\n\x1a\n" + bytes(range(256)) * 4
JPEG = b"\xff\xd8\xff\xe0" + bytes(range(200))


def card(**overrides):
    base = {
        "project": "架空プロダクトA",
        "context": "架空の画面のレイアウトを決める。",
        "recommendation": "案Aにする。",
        "issues": [{"question": "どちらのレイアウトにするか"}],
        "options": [{"id": "a", "label": "案A", "effect": "案Aで実装する"}],
        "reply_to": {"kind": "file", "path": "/dev/null"},
        "created_by": "test-agent",
    }
    base.update(overrides)
    return base


class AttachmentTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.store = CardStore(db_path=self.dir / "state" / "db.sqlite3")
        self.delivery = DeliveryService(self.store, grace_seconds=60, delivery_mode="dry-run")
        self.server = DecisionInboxServer(
            ("127.0.0.1", 0), self.store, self.delivery, allowed_hosts=("desk.example.ts.net",)
        )
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def tearDown(self) -> None:
        self.delivery.shutdown()
        self.server.shutdown()
        self.server.server_close()
        self.tmp.cleanup()

    def request(self, method: str, path: str, body: bytes | None = None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            conn.request(method, path, body=body, headers=headers or {})
            resp = conn.getresponse()
            raw = resp.read()
            return resp.status, json.loads(raw) if raw else None
        finally:
            conn.close()

    def upload(self, data: bytes, headers=None):
        return self.request("POST", "/api/attachments", data, headers)

    def api(self, method: str, path: str, body: dict):
        return self.request(method, path, json.dumps(body, ensure_ascii=False).encode(),
                            {"Content-Type": "application/json"})

    def put_card(self, key: str = "c1") -> None:
        status, _ = self.api("PUT", f"/api/cards/{key}", card())
        self.assertEqual(status, 201)

    def test_upload_png_is_stored_under_attachments_and_deduped(self) -> None:
        status, res = self.upload(PNG)
        self.assertEqual(status, 201, res)
        att = res["attachment"]
        digest = hashlib.sha256(PNG).hexdigest()
        self.assertEqual(att["id"], f"{digest}.png")
        self.assertEqual(att["mime"], "image/png")
        self.assertEqual(att["size"], len(PNG))
        path = Path(att["path"])
        self.assertTrue(path.is_absolute())
        self.assertEqual(path.parent, (self.dir / "state" / "attachments").resolve())
        self.assertEqual(path.read_bytes(), PNG)
        status, again = self.upload(PNG)
        self.assertEqual((status, again["attachment"]["path"]), (201, att["path"]))

    def test_upload_rejects_non_images_and_limits(self) -> None:
        status, res = self.upload(b"just text, not an image")
        self.assertEqual(status, 400)
        self.assertIn("HEIC", res["details"][0])
        mp4 = b"\x00\x00\x00\x18ftypisom" + bytes(100)
        self.assertEqual(self.upload(mp4)[0], 400)
        self.assertEqual(self.upload(b"")[0], 400)
        with mock.patch("app.server.MAX_ATTACHMENT_BYTES", 100):
            status, res = self.upload(PNG)
        self.assertEqual(status, 400)
        self.assertIn("大きすぎ", res["details"][0])

    def test_upload_requires_content_length(self) -> None:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            conn.putrequest("POST", "/api/attachments")
            conn.endheaders()
            resp = conn.getresponse()
            self.assertEqual(resp.status, 400)
        finally:
            conn.close()

    def test_host_and_origin_checks(self) -> None:
        host = "desk.example.ts.net"
        status, _ = self.upload(PNG, {"Host": host, "Origin": f"http://{host}"})
        self.assertEqual(status, 201)
        status, res = self.upload(PNG, {"Origin": "http://evil.example"})
        self.assertEqual((status, res["error"]), (403, "forbidden_origin"))
        status, res = self.upload(PNG, {"Host": "other.example"})
        self.assertEqual((status, res["error"]), (403, "forbidden_host"))

    def test_attachments_are_never_served(self) -> None:
        _, res = self.upload(PNG)
        name = res["attachment"]["id"]
        self.assertEqual(self.request("GET", f"/media/{name}")[0], 404)
        self.assertEqual(self.request("GET", f"/api/attachments/{name}")[0], 404)

    def test_decide_with_attachments_adds_lines_to_reply(self) -> None:
        self.put_card()
        _, a = self.upload(PNG)
        _, b = self.upload(JPEG)
        ids = [a["attachment"]["id"], b["attachment"]["id"]]
        status, res = self.api("POST", "/api/cards/c1/decide", {"option": "a", "note": "この画面", "attachments": ids})
        self.assertEqual(status, 200, res)
        decided = res["card"]
        self.assertEqual(
            decided["decision_attachments"],
            [{"id": a["attachment"]["id"], "path": a["attachment"]["path"]},
             {"id": b["attachment"]["id"], "path": b["attachment"]["path"]}],
        )
        self.assertEqual(
            format_reply_message(decided),
            "[decision-inbox] key=c1\n判断: 案A（option=a）\n補足: この画面\n"
            f"添付画像: {a['attachment']['path']}\n添付画像: {b['attachment']['path']}\n",
        )

    def test_reply_without_attachments_is_unchanged(self) -> None:
        self.put_card()
        _, res = self.api("POST", "/api/cards/c1/decide", {"option": "a", "note": "条件つき"})
        self.assertEqual(res["card"]["decision_attachments"], [])
        self.assertEqual(
            format_reply_message(res["card"]),
            "[decision-inbox] key=c1\n判断: 案A（option=a）\n補足: 条件つき\n",
        )

    def test_file_payload_carries_attachment_paths(self) -> None:
        out = self.dir / "reply.json"
        status, _ = self.api("PUT", "/api/cards/c2", card(reply_to={"kind": "file", "path": str(out)}))
        self.assertEqual(status, 201)
        _, a = self.upload(PNG)
        self.api("POST", "/api/cards/c2/decide", {"option": "a", "attachments": [a["attachment"]["id"]]})
        self.delivery.deliver_now("c2")
        payload = json.loads(out.read_text(encoding="utf-8"))
        self.assertEqual(payload["attachments"], [a["attachment"]["path"]])

    def test_bad_attachment_ids_are_rejected(self) -> None:
        self.put_card()
        missing = f"{'0' * 64}.png"
        for bad in ([missing], ["../../etc/passwd"], ["/etc/passwd"], [f"{'a' * 64}.exe"], "x", [1], ["a"] * 11):
            status, _ = self.api("POST", "/api/cards/c1/decide", {"option": "a", "attachments": bad})
            self.assertEqual(status, 400, bad)
        self.assertEqual(self.store.get_card("c1")["state"], "open")

    def test_other_option_still_needs_note(self) -> None:
        self.put_card()
        _, a = self.upload(PNG)
        status, _ = self.api(
            "POST", "/api/cards/c1/decide",
            {"option": "__other__", "note": "  ", "attachments": [a["attachment"]["id"]]},
        )
        self.assertEqual(status, 400)

    def test_undo_and_reput_clear_attachments(self) -> None:
        self.put_card()
        _, a = self.upload(PNG)
        ids = [a["attachment"]["id"]]
        self.api("POST", "/api/cards/c1/decide", {"option": "a", "attachments": ids})
        status, res = self.api("POST", "/api/cards/c1/undo", {})
        self.assertEqual((status, res["card"]["decision_attachments"]), (200, []))
        self.api("POST", "/api/cards/c1/decide", {"option": "a", "attachments": ids})
        self.store.mark_failed("c1", "テスト用の失敗")
        status, res = self.api("PUT", "/api/cards/c1", card())
        self.assertEqual(status, 200, res)
        self.assertEqual(res["card"]["decision_attachments"], [])
        self.assertTrue(Path(a["attachment"]["path"]).is_file())

    def test_existing_database_without_column_is_migrated(self) -> None:
        path = self.dir / "old" / "db.sqlite3"
        path.parent.mkdir()
        old_schema = SCHEMA_SQL.replace(",\n    decision_attachments_json TEXT NOT NULL DEFAULT '[]'", "")
        self.assertNotIn("decision_attachments_json", old_schema)
        conn = sqlite3.connect(path)
        conn.executescript(old_schema)
        conn.close()
        store = CardStore(db_path=path)
        with store._connect() as c:
            columns = {r["name"] for r in c.execute("PRAGMA table_info(cards)")}
        self.assertIn("decision_attachments_json", columns)
        self.assertIn("decision_attachments_json", dict(ADDED_COLUMNS))


if __name__ == "__main__":
    unittest.main()
