from __future__ import annotations

import faulthandler
import json
import mimetypes
import os
import re
import signal
import sys
import threading
import time
import urllib.parse
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from app.blobs import attachment_size_errors, parse_attachment_ids
from app.delivery import DeliveryService
from app.goals import GOAL_STATUSES
from app.projects import Projects, read_project_names, read_projects
from app.schedules import DEFAULT_T3_STATE_DB, require_schedule
from app.search import search_board
from app.store import ACTIVE_STATES, ANSWERED_STATES, CardStore, ConflictError, NotFoundError, ValidationError
from app.timeline import attach_timelines

ROOT_DIR = Path(__file__).resolve().parent.parent
STATIC_DIR = ROOT_DIR / "static"
ALLOWED_LOOPBACK_HOSTS = ("127.0.0.1", "localhost", "::1")
_RANGE = re.compile(r"^bytes=(\d*)-(\d*)$")
_CHUNK = 1024 * 1024
# この秒数を超えた要求は、応答を書き終えた時点で所要時間をログに残す
SLOW_REQUEST_SECONDS = 1.0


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
    if len(parts) == 2 and parts[1] in ("decide", "undo", "retry", "withdraw", "outbound"):
        return urllib.parse.unquote(parts[0]), parts[1]
    return None, None


GOAL_ACTIONS = ("progress", "cards", "complete", "cancel", "close", "close-undo", "close-retry", "next-check", "steps")
_STEP_PATH = re.compile(r"^/api/goals/([^/]+)/steps/([1-9]\d*)$")


def _extract_goal_key(path: str) -> tuple[str | None, str | None]:
    prefix = "/api/goals/"
    if not path.startswith(prefix):
        return None, None
    parts = path[len(prefix) :].split("/")
    if not parts[0]:
        return None, None
    if len(parts) == 1:
        return urllib.parse.unquote(parts[0]), None
    if len(parts) == 2 and parts[1] in GOAL_ACTIONS:
        return urllib.parse.unquote(parts[0]), parts[1]
    return None, None


_ITEM_NUMBER = re.compile(r"^[1-9]\d*$")


def _extract_item_number(path: str, prefix: str, *, allow_trailing_slash: bool = False) -> int | None:
    if not path.startswith(prefix):
        return None
    rest = path[len(prefix) :]
    if allow_trailing_slash and rest.endswith("/"):
        rest = rest[:-1]
    if not _ITEM_NUMBER.match(rest):
        return None
    return int(rest)


def log(message: str) -> None:
    """標準エラーに、タイムゾーン付きの時刻を先頭に付けて1行書く。"""
    now = datetime.now().astimezone().isoformat(timespec="seconds")
    sys.stderr.write(f"{now} [decision-inbox] {message}\n")


class DecisionInboxServer(ThreadingHTTPServer):
    allow_reuse_address = True
    # 既定の5では、画面を同時に開くと接続が切られて app.js などが届かない
    request_queue_size = 128

    def __init__(
        self,
        server_address: tuple[str, int],
        store: CardStore,
        delivery: DeliveryService,
        allowed_hosts: tuple[str, ...] = (),
        desk_db: Path | None = None,
        t3_state_db: Path = Path(DEFAULT_T3_STATE_DB).expanduser(),
    ) -> None:
        host, _ = server_address
        if host not in ALLOWED_LOOPBACK_HOSTS:
            raise ValueError(f"セキュリティ制約により 127.0.0.1 のみ待ち受け可能です（指定: {host}）")
        self.store = store
        self.goals = delivery.goals
        self.delivery = delivery
        self.desk_db = desk_db
        self.t3_state_db = t3_state_db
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

    def handle_one_request(self) -> None:
        started = time.monotonic()
        try:
            super().handle_one_request()
        finally:
            elapsed = time.monotonic() - started
            if elapsed > SLOW_REQUEST_SECONDS and getattr(self, "requestline", ""):
                log(f"slow request {elapsed:.2f}s - {self.requestline!r}")

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        if os.environ.get("DECISION_INBOX_QUIET") == "1":
            return
        log(f"{self.address_string()} - {format % args}")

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

        if path == "/" or path == "/index.html" or _extract_item_number(path, "/items/", allow_trailing_slash=True) is not None:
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

        if path == "/api/board":
            tab = (urllib.parse.parse_qs(parsed.query).get("tab") or [""])[0]
            if tab == "active":
                card_states, goal_statuses = ACTIVE_STATES, ("active",)
                cards = self.server.store.list_cards(states=list(ACTIVE_STATES))
            elif tab == "history":
                card_states, goal_statuses = tuple(ANSWERED_STATES), ("completed", "cancelled")
                cards = self.server.store.list_closed_summaries()
            else:
                self._send_json(400, {"error": "validation_error", "details": ["tab は active か history で指定してください"]})
                return
            goals = self._with_timelines(self.server.goals.list_summaries(goal_statuses, card_states))
            self._send_json(200, {"cards": cards, "goals": goals,
                                  "projects": read_project_names(self.server.desk_db)})
            return

        if path == "/api/search":
            params = urllib.parse.parse_qs(parsed.query)
            query, project = ((params.get(name) or [""])[0] for name in ("q", "project"))
            names = read_project_names(self.server.desk_db)
            if project and project not in names:
                self._send_json(400, {"error": "validation_error",
                                      "details": [f"プロジェクト {project} が無いか、desk の記録を読めません"]})
                return
            projects = read_projects(self.server.desk_db) if project else Projects()
            found = search_board(self.server.store, self.server.goals, query, project, projects)
            self._send_json(200, {**found, "goals": self._with_timelines(found["goals"]), "projects": names})
            return

        if path == "/api/goals":
            raw = urllib.parse.parse_qs(parsed.query).get("status") or []
            statuses = [s.strip() for chunk in raw for s in chunk.split(",") if s.strip()]
            if any(s not in GOAL_STATUSES for s in statuses):
                self._send_json(400, {"error": "validation_error", "details": [f"status は {', '.join(GOAL_STATUSES)} のどれか"]})
                return
            goals = self._goals_with_cards(self.server.goals.list(statuses or None))
            self._send_json(200, {"goals": goals, "count": len(goals)})
            return

        if path.startswith("/api/items/"):
            num = _extract_item_number(path, "/api/items/")
            if num is None:
                self._send_json(404, {"error": "not_found"})
                return
            try:
                card = self.server.store.get_card_by_number(num)
                self._send_json(200, {"kind": "card", "number": num, "key": card["key"], "url": f"/items/{num}", "card": card})
                return
            except NotFoundError:
                pass
            try:
                goal = self._with_cards(self.server.goals.get_by_number(num))
                self._send_json(200, {"kind": "goal", "number": num, "key": goal["key"], "url": f"/items/{num}", "goal": goal})
                return
            except NotFoundError:
                self._send_json(404, {"error": "not_found", "message": f"item not found: #{num}"})
                return

        if path.startswith("/api/goals/"):
            goal_key, goal_action = _extract_goal_key(path)
            if goal_key and goal_action is None:
                self._handle_goal(lambda: self._with_cards(self.server.goals.get(goal_key)))
            else:
                self._send_json(404, {"error": "not_found"})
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

    def _with_cards(self, goal: dict[str, Any]) -> dict[str, Any]:
        return self._goals_with_cards([goal])[0]

    def _goals_with_cards(self, goals: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """ゴールに紐付くカードの中身を添える。消えたカードは飛ばす。"""
        cards = self.server.store.get_cards({key for goal in goals for key in goal["card_keys"]})
        return self._with_timelines(
            [{**goal, "cards": [cards[key] for key in goal["card_keys"] if key in cards]} for goal in goals])

    def _with_timelines(self, goals: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return attach_timelines(goals, self.server.goals, self.server.store, self.server.t3_state_db)

    def _handle_goal(self, action: Any, status: int = 200) -> None:
        try:
            self._send_json(status, {"goal": action()})
        except ValidationError as exc:
            self._send_json(400, {"error": "validation_error", "details": exc.details})
        except NotFoundError as exc:
            self._send_json(404, {"error": "not_found", "message": str(exc)})
        except ConflictError as exc:
            self._send_json(409, {"error": "conflict", "message": str(exc)})

    def _schedule_at(self, body: Any) -> str | None:
        schedule_id = body.get("schedule_id") if isinstance(body, dict) else None
        return require_schedule(self.server.t3_state_db, schedule_id) if isinstance(schedule_id, str) and schedule_id else None

    def _update_step(self, key: str, step_id: int) -> None:
        def _update() -> dict[str, Any]:
            body = self._read_json_body()
            return self._with_cards(self.server.goals.update_step(key, step_id, body, self._schedule_at(body)))
        self._handle_goal(_update)

    def _goal_write(self, method: str, path: str) -> None:
        key, action = _extract_goal_key(path)
        if not key or (method == "PUT") != (action is None):
            self._send_json(404, {"error": "not_found"})
            return
        try:
            body = self._read_json_body()
        except ValidationError as exc:
            self._send_json(400, {"error": "validation_error", "details": exc.details})
            return
        goals = self.server.goals
        if method == "PUT":
            try:
                goal, created = goals.upsert(key, body)
            except ValidationError as exc:
                self._send_json(400, {"error": "validation_error", "details": exc.details})
                return
            self._send_json(201 if created else 200, {"goal": self._with_cards(goal), "created": created})
            return
        body = body if isinstance(body, dict) else {}
        delivery = self.server.delivery
        if action == "progress":
            self._handle_goal(lambda: self._with_cards(goals.add_progress(key, body.get("text"))))
        elif action == "cards":
            self._handle_goal(lambda: self._with_cards(
                goals.link_card(key, body.get("card_key"), move=body.get("move") is True)))
        elif action in ("complete", "cancel"):
            close = goals.complete if action == "complete" else goals.cancel

            def _close() -> dict[str, Any]:
                goal = close(key, body.get("reason"))
                delivery.cancel_goal_close(key)
                return self._with_cards(goal)
            self._handle_goal(_close)
        elif action == "close":
            def _request() -> dict[str, Any]:
                goal = goals.request_close(key, body.get("option"), delivery.grace_seconds)
                delivery.schedule_goal_close(key)
                return self._with_cards(goal)
            self._handle_goal(_request)
        elif action == "close-undo":
            def _undo() -> dict[str, Any]:
                delivery.cancel_goal_close(key)
                return self._with_cards(goals.undo_close(key))
            self._handle_goal(_undo)
        elif action == "next-check":
            self._handle_goal(lambda: self._with_cards(goals.set_next_check(key, body)))
        elif action == "steps":
            self._handle_goal(lambda: self._with_cards(goals.add_step(key, body, self._schedule_at(body))), status=201)
        else:
            def _retry() -> dict[str, Any]:
                goal = goals.retry_close(key)
                delivery.schedule_goal_close(key, delay_seconds=0.0)
                return self._with_cards(goal)
            self._handle_goal(_retry)

    def do_PUT(self) -> None:
        if self._reject_untrusted(check_origin=True):
            return
        parsed = urllib.parse.urlsplit(self.path)
        if parsed.path.startswith("/api/goals/"):
            self._goal_write("PUT", parsed.path)
            return
        key, action = _extract_card_key(parsed.path)
        if not key or action is not None:
            self._send_json(404, {"error": "not_found"})
            return
        try:
            body = self._read_json_body()
            host = urllib.parse.urlsplit(f"//{self.headers.get('Host', '')}").hostname
            card, created = self.server.store.upsert_card(
                key, body, allow_local_paths=host in ALLOWED_LOOPBACK_HOSTS
            )
            self._send_json(201 if created else 200, {"card": card, "created": created})
        except ValidationError as exc:
            self._send_json(400, {"error": "validation_error", "details": exc.details})
        except ConflictError as exc:
            self._send_json(409, {"error": "conflict", "message": str(exc)})

    def _upload_attachment(self) -> None:
        try:
            raw_len = self.headers.get("Content-Length") or ""
            if not (raw_len.isascii() and raw_len.isdigit()):
                raise ValidationError(["Content-Length が必要です"])
            length = int(raw_len)
            size_errors = attachment_size_errors(length)
            if size_errors:
                raise ValidationError(size_errors)
            data = self.rfile.read(length)
            if len(data) != length:
                raise ValidationError(["画像のデータを最後まで受け取れませんでした"])
            attachment = self.server.store.save_attachment(data)
            self._send_json(201, {"attachment": attachment})
        except ValidationError as exc:
            self.close_connection = True
            self._send_json(400, {"error": "validation_error", "details": exc.details})

    def do_POST(self) -> None:
        if self._reject_untrusted(check_origin=True):
            return
        parsed = urllib.parse.urlsplit(self.path)
        if parsed.path == "/api/attachments":
            self._upload_attachment()
            return
        step = _STEP_PATH.match(parsed.path)
        if step:
            self._update_step(urllib.parse.unquote(step[1]), int(step[2]))
            return
        if parsed.path.startswith("/api/goals/"):
            self._goal_write("POST", parsed.path)
            return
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
                attachment_errors: list[str] = []
                attachment_ids = parse_attachment_ids(body.get("attachments"), attachment_errors)
                if attachment_errors:
                    raise ValidationError(attachment_errors)
                card = self.server.store.decide_card(
                    key,
                    option.strip(),
                    note=note if isinstance(note, str) else "",
                    grace_seconds=self.server.delivery.grace_seconds,
                    confirmed_outbound_hash=confirmed_hash if isinstance(confirmed_hash, str) else None,
                    attachments=attachment_ids,
                )
                self.server.delivery.schedule_delivery(key)
                self._send_json(200, {"card": card})
                return

            if action == "outbound":
                store = self.server.store
                if "discard" in body:
                    card = store.discard_removed_edit(key, body["discard"])
                else:
                    card = store.edit_outbound(key, body.get("index"), body.get("expected"), body.get("body"))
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
                reason = body.get("reason")
                card = self.server.store.withdraw_card(key, reason if isinstance(reason, str) and reason.strip() else None,
                                                       body.get("expected_updated_at"))
                self.server.delivery.cancel_scheduled(key)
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
        step = _STEP_PATH.match(parsed.path)
        if step:
            goal_key, step_id = urllib.parse.unquote(step[1]), int(step[2])
            self._handle_goal(lambda: self._with_cards(self.server.goals.remove_step(goal_key, step_id)))
            return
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
    desk_db = Path(os.environ.get("AGENT_DESK_DB", "~/.local/state/agent-desk/desk.sqlite3")).expanduser()
    t3_state_db = Path(os.environ.get("AGENT_DESK_T3_STATE_DB", DEFAULT_T3_STATE_DB)).expanduser()
    return DecisionInboxServer((host, port), store, delivery, allowed_hosts=allowed_hosts, desk_db=desk_db,
                               t3_state_db=t3_state_db)


def main() -> int:
    host = os.environ.get("HOST", "127.0.0.1")
    port = int(os.environ.get("PORT", "18780"))
    server = create_server(host=host, port=port)

    def _handle_stop(signum: int, _frame: Any) -> None:
        log(f"received signal {signum}, shutting down...")
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, _handle_stop)
    signal.signal(signal.SIGINT, _handle_stop)
    # 応答が止まったとき、再起動せずに `kill -USR1 <pid>` で全スレッドのスタックをログへ書く
    faulthandler.register(signal.SIGUSR1, file=sys.stderr, all_threads=True)

    log(
        f"listening on http://{host}:{port} db={server.store.db_path} mode={server.delivery.delivery_mode}"
        f" issue_hook={server.delivery.issue_hook or 'none'} allowed_hosts={','.join(sorted(server.allowed_hosts))}"
    )
    try:
        server.serve_forever()
    finally:
        server.delivery.shutdown()
        server.server_close()
        server.store.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
