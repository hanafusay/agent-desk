"""カードに付けた画像・動画の取り込みと配信のテスト。ファイルはテストの中で作る。"""
from __future__ import annotations

import http.client
import importlib.machinery
import importlib.util
import json
import os
import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from app.delivery import DeliveryService
from app.server import DecisionInboxServer
from app.store import SCHEMA_SQL, CardStore

ROOT = Path(__file__).resolve().parent.parent
PNG = b"\x89PNG\r\n\x1a\n" + bytes(range(256)) * 4
MP4 = b"\x00\x00\x00\x18ftypisom" + bytes(range(200)) * 50
MOV = b"\x00\x00\x00\x14ftypqt  " + b"\x00" * 100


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


class MediaTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.store = CardStore(db_path=self.dir / "state" / "db.sqlite3")
        self.delivery = DeliveryService(self.store, grace_seconds=0.1, delivery_mode="dry-run")
        self.server = DecisionInboxServer(("127.0.0.1", 0), self.store, self.delivery)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def tearDown(self) -> None:
        self.delivery.shutdown()
        self.server.shutdown()
        self.server.server_close()
        self.tmp.cleanup()

    def file(self, name: str, data: bytes) -> str:
        path = self.dir / "src" / name
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(data)
        return str(path)

    def http(self, method: str, path: str, body=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            data = json.dumps(body, ensure_ascii=False).encode() if body is not None else None
            conn.request(method, path, body=data, headers={"Content-Type": "application/json", **(headers or {})})
            resp = conn.getresponse()
            return resp.status, dict(resp.getheaders()), resp.read()
        finally:
            conn.close()

    def put(self, key: str, **overrides):
        status, _, raw = self.http("PUT", f"/api/cards/{key}", card(**overrides))
        return status, json.loads(raw)

    def test_put_copies_files_and_serves_them_after_source_is_gone(self) -> None:
        png = self.file("画面.png", PNG)
        mp4 = self.file("操作.mp4", MP4)
        status, res = self.put("c1", media=[{"path": png, "caption": "変更後の画面"}, mp4])
        self.assertEqual(status, 201, res)
        image, video = res["card"]["media"]
        self.assertEqual((image["kind"], image["mime"], image["caption"], image["name"]),
                         ("image", "image/png", "変更後の画面", "画面.png"))
        self.assertEqual((video["kind"], video["mime"]), ("video", "video/mp4"))
        self.assertTrue(Path(image["path"]).is_file())
        os.remove(png)
        status, headers, body = self.http("GET", image["url"])
        self.assertEqual(status, 200)
        self.assertEqual(body, PNG)
        self.assertEqual(headers["Content-Type"], "image/png")
        self.assertEqual(headers["X-Content-Type-Options"], "nosniff")

    def test_video_supports_range_requests(self) -> None:
        url = self.put("c1", media=[self.file("a.mp4", MP4)])[1]["card"]["media"][0]["url"]
        status, headers, body = self.http("GET", url, headers={"Range": "bytes=0-1"})
        self.assertEqual((status, body), (206, MP4[:2]))
        self.assertEqual(headers["Content-Range"], f"bytes 0-1/{len(MP4)}")
        self.assertEqual(headers["Accept-Ranges"], "bytes")
        self.assertEqual(self.http("GET", url, headers={"Range": "bytes=100-"})[2], MP4[100:])
        self.assertEqual(self.http("GET", url, headers={"Range": "bytes=-10"})[2], MP4[-10:])
        status, headers, _ = self.http("GET", url, headers={"Range": f"bytes={len(MP4)}-"})
        self.assertEqual(status, 416)
        self.assertEqual(headers["Content-Range"], f"bytes */{len(MP4)}")

    def test_mov_is_served_as_quicktime(self) -> None:
        media = self.put("c1", media=[self.file("a.mov", MOV)])[1]["card"]["media"][0]
        self.assertEqual((media["kind"], media["mime"]), ("video", "video/quicktime"))

    def test_rejects_files_that_are_not_images_or_videos(self) -> None:
        svg = self.file("a.svg", b"<svg xmlns='http://www.w3.org/2000/svg'><script>alert(1)</script></svg>")
        fake_png = self.file("secret.png", b"not really a png")
        for path in (svg, fake_png, str(self.dir / "missing.png")):
            status, res = self.put("c1", media=[path])
            self.assertEqual(status, 400, res)
        status, res = self.put("c1", media=["relative.png"])
        self.assertEqual(status, 400)
        self.assertIn("絶対パス", res["details"][0])
        self.assertEqual(self.http("GET", "/api/cards/c1")[0], 404)

    def test_only_stored_media_names_are_served(self) -> None:
        self.put("c1", media=[self.file("a.png", PNG)])
        db = self.store.db_path.name
        for path in ("/media/../" + db, "/media/" + "0" * 64 + ".png", "/media/x.png", "/media/"):
            self.assertEqual(self.http("GET", path)[0], 404, path)
        self.assertEqual(self.http("GET", "/media/x.png", headers={"Host": "attacker.example"})[0], 403)

    def test_reput_with_id_keeps_media_and_unused_files_are_removed(self) -> None:
        media = self.put("c1", media=[self.file("a.png", PNG)])[1]["card"]["media"][0]
        status, res = self.put("c1", context="文面だけ直した。", media=[{"id": media["id"], "caption": "差し替え後"}])
        self.assertEqual(status, 200, res)
        self.assertEqual(res["card"]["media"][0]["caption"], "差し替え後")
        self.assertEqual(self.http("GET", media["url"])[0], 200)
        self.assertEqual(self.put("c1", media=[{"id": "f" * 64}])[0], 400)
        self.put("c1")
        self.assertFalse(Path(media["path"]).exists())
        self.assertEqual(self.http("GET", media["url"])[0], 404)

    def test_shared_file_survives_until_last_card_is_deleted(self) -> None:
        png = self.file("a.png", PNG)
        path = Path(self.put("c1", media=[png])[1]["card"]["media"][0]["path"])
        self.put("c2", media=[png])
        self.http("DELETE", "/api/cards/c1")
        self.assertTrue(path.is_file())
        self.http("DELETE", "/api/cards/c2")
        self.assertFalse(path.exists())

    def test_proxied_requests_cannot_read_or_write_local_files(self) -> None:
        """tailscale serve 経由の登録では、Host を 127.0.0.1 に偽っても Mac のファイルを読み書きさせない。"""
        self.server.allowed_hosts.add("board.example.ts.net")
        png = self.file("a.png", PNG)
        media_id = self.put("c0", media=[png])[1]["card"]["media"][0]["id"]
        t3 = {"kind": "t3", "thread_id": "t-1"}
        # tailscale serve が実際に付けるヘッダー。Host は利用者が書き換えられる
        for headers in ({"Host": "board.example.ts.net", "X-Forwarded-For": "100.64.0.1"},
                        {"Host": "127.0.0.1", "X-Forwarded-For": "100.64.0.1", "Tailscale-Headers-Info": "x"}):
            status, _, raw = self.http("PUT", "/api/cards/c1", card(media=[png], reply_to=t3), headers=headers)
            self.assertEqual(status, 400, raw)
            self.assertNotIn("a.png", raw.decode())
            status, _, raw = self.http("PUT", "/api/cards/c1", card(reply_to={"kind": "file", "path": "/tmp/x"}),
                                       headers=headers)
            self.assertEqual(status, 400, raw)
            status, _, raw = self.http("PUT", "/api/cards/c1", card(media=[{"id": media_id}], reply_to=t3),
                                       headers=headers)
            self.assertIn(status, (200, 201), raw)

    def test_caption_follows_line_length_rule(self) -> None:
        status, res = self.put("c1", media=[{"path": self.file("a.png", PNG), "caption": "あ" * 81}])
        self.assertEqual(status, 400)
        self.assertIn("media[0].caption", res["details"][0])


class MigrationTest(unittest.TestCase):
    def test_existing_database_without_media_column_opens(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "old.sqlite3"
            old_schema = SCHEMA_SQL.replace(",\n    media_json TEXT NOT NULL DEFAULT '[]'", "")
            self.assertNotIn("media_json", old_schema)
            with sqlite3.connect(db) as conn:
                conn.executescript(old_schema)
            created, _ = CardStore(db_path=db).upsert_card("c1", card())
            self.assertEqual(created["media"], [])


class CliTest(unittest.TestCase):
    def test_put_makes_relative_media_paths_absolute(self) -> None:
        loader = importlib.machinery.SourceFileLoader("decision_inbox_cli", str(ROOT / "bin" / "decision-inbox"))
        cli = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
        loader.exec_module(cli)
        api = mock.Mock(return_value=(200, {}))
        cwd = os.getcwd()
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(cli, "api_request", api), \
                mock.patch("builtins.print"):
            Path(tmp, "card.json").write_text(json.dumps(card(media=["a.png", {"path": "b.mp4", "caption": "x"}])))
            os.chdir(tmp)
            try:
                cli.main(["put", "card.json", "--key", "c1"])
            finally:
                os.chdir(cwd)
            real = Path(tmp).resolve()
        self.assertEqual(api.call_args.args[3]["media"], [str(real / "a.png"), {"path": str(real / "b.mp4"), "caption": "x"}])


if __name__ == "__main__":
    unittest.main()
