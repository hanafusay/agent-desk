"""画像・動画を扱うテスト（test_media・test_attachments）が共有する、カードの雛形とサーバー付きのテストの土台。"""
from __future__ import annotations

import http.client
import json
import tempfile
import threading
import unittest
from pathlib import Path

from app.delivery import DeliveryService
from app.server import DecisionInboxServer
from app.store import CardStore

PNG = b"\x89PNG\r\n\x1a\n" + bytes(range(256)) * 4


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


class ServerCase(unittest.TestCase):
    """一時ディレクトリの CardStore と、ループバックで待ち受けるサーバーを用意する。"""

    grace_seconds = 0.1
    allowed_hosts: tuple[str, ...] = ()

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.store = CardStore(db_path=self.dir / "state" / "db.sqlite3")
        self.delivery = DeliveryService(self.store, grace_seconds=self.grace_seconds, delivery_mode="dry-run")
        self.server = DecisionInboxServer(("127.0.0.1", 0), self.store, self.delivery, allowed_hosts=self.allowed_hosts)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def tearDown(self) -> None:
        self.delivery.shutdown()
        self.server.shutdown()
        self.server.server_close()
        self.tmp.cleanup()

    def http(self, method: str, path: str, body=None, headers=None, raw: bytes | None = None):
        """body は JSON として、raw はそのままのバイト列として送る。返り値は (状態, ヘッダー, 本文のバイト列)。"""
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            if raw is not None:
                data, base_headers = raw, {}
            else:
                data = json.dumps(body, ensure_ascii=False).encode() if body is not None else None
                base_headers = {"Content-Type": "application/json"}
            conn.request(method, path, body=data, headers={**base_headers, **(headers or {})})
            resp = conn.getresponse()
            return resp.status, dict(resp.getheaders()), resp.read()
        finally:
            conn.close()

    def call(self, method: str, path: str, body=None, headers=None, raw: bytes | None = None):
        """http と同じ送り方で、本文を JSON として読んだ (状態, 辞書) を返す。"""
        status, _, data = self.http(method, path, body, headers, raw)
        return status, json.loads(data) if data else None
