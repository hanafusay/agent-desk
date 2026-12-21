"""補足に添える画像のアップロード、判断への紐付け、返信の本文、掃除のテスト。画像はテストの中で作る。"""
from __future__ import annotations

import hashlib
import json
import os
import socket
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from app.blobs import IMAGE_EXTENSIONS, MAX_ATTACHMENTS_PER_DECISION, parse_attachment_ids
from app.delivery import format_reply_message
from app.store import ADDED_COLUMNS, ATTACHMENT_RETENTION_SECONDS, SCHEMA_SQL, CardStore, ValidationError
from media_case import PNG, ServerCase, card

JPEG = b"\xff\xd8\xff\xe0" + bytes(range(200))
DAY = 24 * 3600


class AttachmentTest(ServerCase):
    grace_seconds = 60
    allowed_hosts = ("desk.example.ts.net",)

    def upload(self, data: bytes, headers=None):
        return self.call("POST", "/api/attachments", raw=data, headers=headers)

    def raw_upload(self, head: bytes, body: bytes = b"") -> tuple[int, dict]:
        """http.client では作れない不正なヘッダーや、途中で切れた本文を、ソケットで直接送る。"""
        with socket.create_connection(("127.0.0.1", self.port), timeout=5) as sock:
            sock.sendall(b"POST /api/attachments HTTP/1.1\r\nHost: 127.0.0.1\r\n" + head + b"\r\n\r\n" + body)
            sock.shutdown(socket.SHUT_WR)
            data = b""
            while chunk := sock.recv(4096):
                data += chunk
        status = int(data.split(b" ", 2)[1])
        return status, json.loads(data.split(b"\r\n\r\n", 1)[1])

    def put_card(self, key: str = "c1") -> None:
        status, _ = self.call("PUT", f"/api/cards/{key}", card())
        self.assertEqual(status, 201)

    def decide(self, key: str, **body):
        return self.call("POST", f"/api/cards/{key}/decide", {"option": "a", **body})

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
        self.assertEqual([p.name for p in path.parent.iterdir()], [att["id"]])

    def test_upload_rejects_non_images_and_oversize(self) -> None:
        mp4 = b"\x00\x00\x00\x18ftypisom" + bytes(100)
        for data in (b"just text, not an image", mp4, b""):
            status, res = self.upload(data)
            self.assertEqual((status, res["error"]), (400, "validation_error"))
        with mock.patch("app.blobs.MAX_ATTACHMENT_BYTES", 100):
            status, res = self.upload(PNG)
        self.assertEqual((status, res["error"]), (400, "validation_error"))
        self.assertEqual(list((self.dir / "state").glob("attachments/*")), [])

    def test_upload_requires_a_plain_content_length(self) -> None:
        for head in (b"", b"Content-Length: abc", b"Content-Length: -5", b"Content-Length: \xb2"):
            status, res = self.raw_upload(head)
            self.assertEqual((status, res["error"]), (400, "validation_error"), head)

    def test_truncated_body_is_rejected_and_not_stored(self) -> None:
        status, res = self.raw_upload(f"Content-Length: {len(PNG)}".encode(), PNG[:50])
        self.assertEqual((status, res["error"]), (400, "validation_error"))
        self.assertFalse((self.dir / "state" / "attachments").exists())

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
        self.assertEqual(self.http("GET", f"/media/{name}")[0], 404)
        self.assertEqual(self.http("GET", f"/api/attachments/{name}")[0], 404)

    def test_decide_with_attachments_adds_lines_to_reply(self) -> None:
        self.put_card()
        _, a = self.upload(PNG)
        _, b = self.upload(JPEG)
        ids = [a["attachment"]["id"], b["attachment"]["id"]]
        status, res = self.decide("c1", note="この画面", attachments=ids)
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
        _, res = self.decide("c1", note="条件つき")
        self.assertEqual(res["card"]["decision_attachments"], [])
        self.assertEqual(
            format_reply_message(res["card"]),
            "[decision-inbox] key=c1\n判断: 案A（option=a）\n補足: 条件つき\n",
        )

    def test_file_payload_carries_attachment_paths(self) -> None:
        out = self.dir / "reply.json"
        status, _ = self.call("PUT", "/api/cards/c2", card(reply_to={"kind": "file", "path": str(out)}))
        self.assertEqual(status, 201)
        _, a = self.upload(PNG)
        self.decide("c2", attachments=[a["attachment"]["id"]])
        self.delivery.deliver_now("c2")
        payload = json.loads(out.read_text(encoding="utf-8"))
        self.assertEqual(payload["attachments"], [a["attachment"]["path"]])

    def test_bad_attachment_ids_are_rejected(self) -> None:
        self.put_card()
        missing = f"{'0' * 64}.png"
        too_many = [f"{i:064x}.png" for i in range(MAX_ATTACHMENTS_PER_DECISION + 1)]
        for bad in ([missing], ["../../etc/passwd"], ["/etc/passwd"], [f"{'a' * 64}.exe"], "x", [1], too_many):
            status, res = self.decide("c1", attachments=bad)
            self.assertEqual((status, res["error"]), (400, "validation_error"), bad)
        self.assertEqual(self.store.get_card("c1")["state"], "open")

    def test_other_option_still_needs_note(self) -> None:
        self.put_card()
        _, a = self.upload(PNG)
        status, res = self.call(
            "POST", "/api/cards/c1/decide",
            {"option": "__other__", "note": "  ", "attachments": [a["attachment"]["id"]]},
        )
        self.assertEqual((status, res["error"]), (400, "validation_error"))

    def test_undo_and_reput_clear_attachments(self) -> None:
        self.put_card()
        _, a = self.upload(PNG)
        ids = [a["attachment"]["id"]]
        self.decide("c1", attachments=ids)
        status, res = self.call("POST", "/api/cards/c1/undo", {})
        self.assertEqual((status, res["card"]["decision_attachments"]), (200, []))
        self.decide("c1", attachments=ids)
        self.store.mark_failed("c1", "テスト用の失敗")
        status, res = self.call("PUT", "/api/cards/c1", card())
        self.assertEqual(status, 200, res)
        self.assertEqual(res["card"]["decision_attachments"], [])
        self.assertTrue(Path(a["attachment"]["path"]).is_file())


class ParseAttachmentIdsTest(unittest.TestCase):
    def test_collects_every_error_instead_of_stopping_at_the_first(self) -> None:
        errors: list[str] = []
        good = f"{'a' * 64}.png"
        result = parse_attachment_ids([good, "../x", 5, good, f"{'b' * 64}.exe"], errors)
        self.assertEqual(result, [good])
        self.assertEqual(len(errors), 3)

    def test_allowed_extensions_come_from_the_sniff_table(self) -> None:
        for ext in IMAGE_EXTENSIONS:
            self.assertEqual(parse_attachment_ids([f"{'c' * 64}{ext}"], []), [f"{'c' * 64}{ext}"])
        for ext in (".mp4", ".mov", ".webm"):
            errors: list[str] = []
            parse_attachment_ids([f"{'c' * 64}{ext}"], errors)
            self.assertEqual(len(errors), 1, ext)

    def test_missing_is_empty_and_non_list_is_an_error(self) -> None:
        errors: list[str] = []
        self.assertEqual(parse_attachment_ids(None, errors), [])
        self.assertEqual(errors, [])
        parse_attachment_ids("x", errors)
        self.assertEqual(len(errors), 1)


class StoreAttachmentTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        self.db = self.dir / "state" / "db.sqlite3"

    def age(self, path: str | Path, days: float) -> None:
        old = time.time() - days * DAY
        os.utime(path, (old, old))

    def test_existing_database_without_column_is_migrated_and_decides_with_attachments(self) -> None:
        self.db.parent.mkdir()
        old_schema = SCHEMA_SQL.replace(",\n    decision_attachments_json TEXT NOT NULL DEFAULT '[]'", "")
        self.assertNotIn("decision_attachments_json", old_schema)
        now = "2026-01-01T00:00:00+09:00"
        with sqlite3.connect(self.db) as conn:
            conn.executescript(old_schema)
            conn.execute(
                "INSERT INTO cards (key, project, title, context, recommendation, issues_json, options_json,"
                " reply_to_json, created_by, created_at, updated_at) VALUES"
                " ('old', '架空プロダクトA', 't', 'c', 'r', '[]', '[{\"id\": \"a\", \"label\": \"案A\"}]',"
                " '{\"kind\": \"file\", \"path\": \"/dev/null\"}', 'test-agent', ?, ?)",
                (now, now),
            )
        store = CardStore(db_path=self.db)
        self.assertIn("decision_attachments_json", dict(ADDED_COLUMNS))
        self.assertEqual(store.get_card("old")["decision_attachments"], [])
        att = store.save_attachment(PNG)
        decided = store.decide_card("old", "a", attachments=[att["id"]])
        self.assertEqual(decided["decision_attachments"], [{"id": att["id"], "path": att["path"]}])
        self.assertEqual(store.get_card("old")["decision_attachments"], decided["decision_attachments"])

    def test_decide_rejects_ids_that_were_never_uploaded(self) -> None:
        store = CardStore(db_path=self.db)
        store.upsert_card("c1", card())
        with self.assertRaises(ValidationError) as ctx:
            store.decide_card("c1", "a", attachments=[f"{'0' * 64}.png", f"{'1' * 64}.png"])
        self.assertEqual(len(ctx.exception.details), 2)

    def test_startup_removes_only_old_unreferenced_attachments(self) -> None:
        store = CardStore(db_path=self.db)
        store.upsert_card("c1", card())
        old_unused = store.save_attachment(PNG)
        used = store.save_attachment(JPEG)
        fresh_unused = store.save_attachment(PNG + b"fresh")
        store.decide_card("c1", "a", attachments=[used["id"]])
        for att in (old_unused, used):
            self.age(att["path"], 8)
        self.age(fresh_unused["path"], 6)
        CardStore(db_path=self.db)
        self.assertFalse(Path(old_unused["path"]).exists())
        self.assertTrue(Path(used["path"]).is_file())
        self.assertTrue(Path(fresh_unused["path"]).is_file())
        self.assertEqual(ATTACHMENT_RETENTION_SECONDS, 7 * DAY)

    def test_uploading_the_same_image_again_keeps_it_from_cleanup(self) -> None:
        store = CardStore(db_path=self.db)
        att = store.save_attachment(PNG)
        self.age(att["path"], 30)
        store.save_attachment(PNG)
        CardStore(db_path=self.db)
        self.assertTrue(Path(att["path"]).is_file())


if __name__ == "__main__":
    unittest.main()
