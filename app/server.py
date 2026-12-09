from __future__ import annotations

import json
import mimetypes
import os
import re
import signal
import sys
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from app.delivery import DeliveryService
from app.store import CardStore, ConflictError, NotFoundError, ValidationError

ROOT_DIR = Path(__file__).resolve().parent.parent
STATIC_DIR = ROOT_DIR / "static"
ALLOWED_LOOPBACK_HOSTS = ("127.0.0.1", "localhost", "::1")
_PROXY_HEADERS = ("X-Forwarded-For", "X-Forwarded-Host", "Forwarded", "Tailscale-Headers-Info", "Tailscale-User-Login")
_RANGE = re.compile(r"^bytes=(\d*)-(\d*)$")
_CHUNK = 1024 * 1024


def parse_range(header: str | None, size: int) -> tuple[int, int] | None | bool:
    """Range ヘッダーを (先頭, 末尾) にする。ヘッダーが無ければ None、満たせない範囲なら False。"""
    if not header:
        return None
    m = _RANGE.match(header.strip())
    if not m or (not m.group(1) and not m.group(2)):
        return False
    if m.group(1):
        start = int(m.group(1))
        end = min(int(m.group(2)), size - 1) if m.group(2) else size - 1
    else:
        start = max(size - int(m.group(2)), 0)
        end = size - 1
    if start > end or start >= size:
        return False
    return start, end


def _extract_card_key(path: str) -> tuple[str | None, str | None]:
    prefix = "/api/cards/"
    if not path.startswith(prefix):
        return None, None
    rest = path[len(prefix) :]
    if not rest:
        return None, None
    parts = rest.split("/")
    if len(parts) == 1:
        return urllib.parse.unquote(parts[0]), None
    if len(parts) == 2 and parts[1] in ("decide", "undo", "retry", "withdraw"):
        return urllib.parse.unquote(parts[0]), parts[1]
    return None, None


class DecisionInboxServer(ThreadingHTTPServer):
    allow_reuse_address = True

    def __init__(
        self,
        server_address: tuple[str, int],
        store: CardStore,
        delivery: DeliveryService,
        allowed_hosts: tuple[str, ...] = (),
    ) -> None:
        host, _ = server_address
        if host not in ALLOWED_LOOPBACK_HOSTS:
            raise ValueError(f"セキュリティ制約により 127.0.0.1 のみ待ち受け可能です（指定: {host}）")
        self.store = store
        self.delivery = delivery
        self.allowed_hosts = {*ALLOWED_LOOPBACK_HOSTS, *(h.strip().lower() for h in allowed_hosts if h.strip())}
        super().__init__(server_address, RequestHandler)


class RequestHandler(BaseHTTPRequestHandler):
    server: DecisionInboxServer

    def _reject_untrusted(self, *, check_origin: bool) -> bool:
        host_header = self.headers.get("Host", "")
        if urllib.parse.urlsplit(f"//{host_header}").hostname not in self.server.allowed_hosts:
            self._send_json(403, {"error": "forbidden_host", "host": host_header})
            return True
        origin = self.headers.get("Origin")
        if check_origin and origin is not None and urllib.parse.urlsplit(origin).netloc.lower() != host_header.lower():
            self._send_json(403, {"error": "forbidden_origin", "origin": origin})
            return True
        return False

    def _from_local_agent(self) -> bool:
        """同じマシンのエージェントが直接送った登録か。Mac のファイルを読み書きさせるのはこの登録だけ。

        Host ヘッダーは tailscale serve 経由でも書き換えられる。tailscale serve などのプロキシは
        X-Forwarded-For を必ず付け、利用者はこのヘッダーを消せないので、転送のヘッダーがあれば外からの登録とみなす。
        """
        host = urllib.parse.urlsplit(f"//{self.headers.get('Host', '')}").hostname
        forwarded = any(self.headers.get(h) is not None for h in _PROXY_HEADERS)
        return host in ALLOWED_LOOPBACK_HOSTS and not forwarded

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        if os.environ.get("DECISION_INBOX_QUIET") == "1":
            return
        sys.stderr.write(f"[decision-inbox] {self.address_string()} - {format % args}\n")

    def _send_json(self, status: int, payload: Any) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _send_file(self, file_path: Path) -> None:
        if not file_path.is_file():
            self._send_json(404, {"error": "not_found"})
            return
        data = file_path.read_bytes()
        ctype, _ = mimetypes.guess_type(str(file_path))
        if ctype is None:
            ctype = "application/octet-stream"
        if ctype.startswith("text/") or ctype in ("application/javascript", "application/json"):
            ctype = f"{ctype}; charset=utf-8"
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(data)

    def _send_media(self, name: str) -> None:
        """カードの画像・動画を返す。iPhone の Safari は Range に 206 で答えないと動画を再生しない。"""
        found = self.server.store.media_file(name)
        if found is None:
            self._send_json(404, {"error": "not_found"})
            return
        path, mime = found
        size = path.stat().st_size
        rng = parse_range(self.headers.get("Range"), size)
        if rng is False:
            self.send_response(416)
            self.send_header("Content-Range", f"bytes */{size}")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        start, end = rng if rng else (0, size - 1)
        self.send_response(206 if rng else 200)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(end - start + 1))
        self.send_header("Accept-Ranges", "bytes")
        if rng:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Cache-Control", "private, max-age=31536000, immutable")
        self.end_headers()
        with path.open("rb") as f:
            f.seek(start)
            remaining = end - start + 1
            try:
                while remaining > 0:
                    chunk = f.read(min(_CHUNK, remaining))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    remaining -= len(chunk)
            except (BrokenPipeError, ConnectionResetError):
                pass  # ブラウザは動画の読み込み中に接続を切り、別の Range で読み直す

    def _read_json_body(self) -> Any:
        raw_len = self.headers.get("Content-Length")
        if not raw_len:
            return {}
        try:
            length = int(raw_len)
        except ValueError as exc:
            raise ValidationError(["Content-Length が不正です"]) from exc
        if length > 2 * 1024 * 1024:
            raise ValidationError(["リクエスト本文が大きすぎます（上限 2MB）"])
        raw = self.rfile.read(length)
        if not raw:
            return {}
        try:
            return json.loads(raw.decode("utf-8"))
        except (ValueError, RecursionError) as exc:
            raise ValidationError([f"JSON の解析に失敗しました: {exc}"]) from exc

    def do_GET(self) -> None:
        if self._reject_untrusted(check_origin=False):
            return
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path

        if path == "/" or path == "/index.html":
            self._send_file(STATIC_DIR / "index.html")
            return

        if path.startswith("/static/"):
            rel = path[len("/static/") :]
            candidate = (STATIC_DIR / rel).resolve()
            if not str(candidate).startswith(str(STATIC_DIR.resolve())):
                self._send_json(403, {"error": "forbidden"})
                return
            self._send_file(candidate)
            return

        if path.startswith("/media/"):
            self._send_media(path[len("/media/") :])
            return

        if path == "/api/health":
            self._send_json(
                200,
                {
                    "ok": True,
                    "delivery_mode": self.server.delivery.delivery_mode,
                    "grace_seconds": self.server.delivery.grace_seconds,
                    "issue_label": self.server.delivery.issue_label,
                    "issue_hook": self.server.delivery.issue_hook is not None,
                },
            )
            return

        if path == "/api/cards":
            qs = urllib.parse.parse_qs(parsed.query)
            raw_states = qs.get("state")
            states: list[str] | None = None
            if raw_states:
                states = [s.strip() for chunk in raw_states for s in chunk.split(",") if s.strip()]
            cards = self.server.store.list_cards(states=states)
            self._send_json(200, {"cards": cards, "count": len(cards)})
            return

        key, action = _extract_card_key(path)
        if key and action is None:
            try:
                card = self.server.store.get_card(key)
                self._send_json(200, {"card": card})
            except NotFoundError as exc:
                self._send_json(404, {"error": "not_found", "message": str(exc)})
            return

        self._send_json(404, {"error": "not_found"})

    def do_PUT(self) -> None:
        if self._reject_untrusted(check_origin=True):
            return
        parsed = urllib.parse.urlsplit(self.path)
        key, action = _extract_card_key(parsed.path)
        if not key or action is not None:
            self._send_json(404, {"error": "not_found"})
            return
        try:
            body = self._read_json_body()
            card, created = self.server.store.upsert_card(key, body, allow_local_paths=self._from_local_agent())
            self._send_json(201 if created else 200, {"card": card, "created": created})
        except ValidationError as exc:
            self._send_json(400, {"error": "validation_error", "details": exc.details})
        except ConflictError as exc:
            self._send_json(409, {"error": "conflict", "message": str(exc)})

    def do_POST(self) -> None:
        if self._reject_untrusted(check_origin=True):
            return
        parsed = urllib.parse.urlsplit(self.path)
        key, action = _extract_card_key(parsed.path)
        if not key or not action:
            self._send_json(404, {"error": "not_found"})
            return

        try:
            body = self._read_json_body()
            if not isinstance(body, dict):
                raise ValidationError(["リクエスト本文は JSON オブジェクトで指定してください"])

            if action == "decide":
                option = body.get("option")
                if not isinstance(option, str) or not option.strip():
                    raise ValidationError(["option は必須です"])
                note = body.get("note", "")
                confirmed_hash = body.get("confirmed_outbound_hash")
                card = self.server.store.decide_card(
                    key,
                    option.strip(),
                    note=note if isinstance(note, str) else "",
                    grace_seconds=self.server.delivery.grace_seconds,
                    confirmed_outbound_hash=confirmed_hash if isinstance(confirmed_hash, str) else None,
                )
                self.server.delivery.schedule_delivery(key)
                self._send_json(200, {"card": card})
                return

            if action == "undo":
                self.server.delivery.cancel_scheduled(key)
                card = self.server.store.undo_card(key)
                self._send_json(200, {"card": card})
                return

            if action == "retry":
                card = self.server.store.prepare_retry(key)
                self.server.delivery.schedule_delivery(key, delay_seconds=0.0)
                self._send_json(200, {"card": card})
                return

            if action == "withdraw":
                self.server.delivery.cancel_scheduled(key)
                card = self.server.store.withdraw_card(key)
                self._send_json(200, {"card": card})
                return

        except ValidationError as exc:
            self._send_json(400, {"error": "validation_error", "details": exc.details})
        except NotFoundError as exc:
            self._send_json(404, {"error": "not_found", "message": str(exc)})
        except ConflictError as exc:
            self._send_json(409, {"error": "conflict", "message": str(exc)})

    def do_DELETE(self) -> None:
        if self._reject_untrusted(check_origin=True):
            return
        parsed = urllib.parse.urlsplit(self.path)
        key, action = _extract_card_key(parsed.path)
        if not key or action is not None:
            self._send_json(404, {"error": "not_found"})
            return
        try:
            self.server.delivery.cancel_scheduled(key)
            self.server.store.delete_card(key)
            self._send_json(200, {"deleted": True, "key": key})
        except NotFoundError as exc:
            self._send_json(404, {"error": "not_found", "message": str(exc)})


def create_server(
    host: str = "127.0.0.1",
    port: int = 18780,
    db_path: Path | str | None = None,
    grace_seconds: float | None = None,
    delivery_mode: str | None = None,
) -> DecisionInboxServer:
    store = CardStore(db_path=db_path)
    delivery = DeliveryService(store, grace_seconds=grace_seconds, delivery_mode=delivery_mode)
    delivery.recover_pending()
    allowed_hosts = tuple(os.environ.get("DECISION_INBOX_ALLOWED_HOSTS", "").split(","))
    return DecisionInboxServer((host, port), store, delivery, allowed_hosts=allowed_hosts)


def main() -> int:
    host = os.environ.get("HOST", "127.0.0.1")
    port = int(os.environ.get("PORT", "18780"))
    server = create_server(host=host, port=port)

    def _handle_stop(signum: int, _frame: Any) -> None:
        sys.stderr.write(f"[decision-inbox] received signal {signum}, shutting down...\n")
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, _handle_stop)
    signal.signal(signal.SIGINT, _handle_stop)

    sys.stderr.write(
        f"[decision-inbox] listening on http://{host}:{port} db={server.store.db_path} mode={server.delivery.delivery_mode}"
        f" issue_hook={server.delivery.issue_hook or 'none'} allowed_hosts={','.join(sorted(server.allowed_hosts))}\n"
    )
    try:
        server.serve_forever()
    finally:
        server.delivery.shutdown()
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
