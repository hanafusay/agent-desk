from __future__ import annotations

import datetime as dt
import json
import re
import sqlite3
from typing import Any
from urllib.parse import urlsplit

from app.store import UNOPENABLE_HINT, ConflictError, NotFoundError, ValidationError, long_line_errors, now_iso

STEP_STATUSES = ("planned", "doing", "stopped", "done")
TEXT_FIELDS = ("title", "waiting_on", "card_key", "schedule_id", "note", "result")
STEP_FIELDS = (*TEXT_FIELDS, "at", "status", "next_check", "links", "needs_user")
# 既存の DB の goal_steps に、起動時に足す列。needs_user は、利用者の承認や操作が要る工程
STEPS_ADDED_COLUMNS = (("needs_user", "INTEGER NOT NULL DEFAULT 0"),)

STEPS_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS goal_steps (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    goal_key TEXT NOT NULL,
    title TEXT NOT NULL,
    at TEXT,
    status TEXT NOT NULL DEFAULT 'planned',
    waiting_on TEXT,
    next_check TEXT,
    card_key TEXT,
    schedule_id TEXT,
    schedule_at TEXT,
    links_json TEXT NOT NULL DEFAULT '[]',
    note TEXT,
    result TEXT,
    done_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_goal_steps_goal ON goal_steps(goal_key);
"""

_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_MINUTE = re.compile(r"^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}$")


def _line(field: str, value: Any, errors: list[str]) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        errors.append(f"{field} は文字列で指定してください")
        return None
    text = value.strip()
    if "\n" in text:
        errors.append(f"{field} は1行で書いてください")
    errors.extend(long_line_errors(field, text))
    return text or None


def iso_date(field: str, value: Any, errors: list[str]) -> str | None:
    if value in (None, ""):
        return None
    if isinstance(value, str) and _DATE.match(value):
        try:
            return dt.date.fromisoformat(value).isoformat()
        except ValueError:
            pass
    errors.append(f"{field} は実在する日付を YYYY-MM-DD で指定してください")
    return None


def _when(field: str, value: Any, errors: list[str]) -> str | None:
    if not (isinstance(value, str) and _MINUTE.match(value)):
        return iso_date(field, value, errors)
    try:
        return dt.datetime.fromisoformat(value).strftime("%Y-%m-%dT%H:%M")
    except ValueError:
        errors.append(f"{field} は実在する日時を YYYY-MM-DDTHH:MM で指定してください")
        return None


def _opens_from_board(url: str) -> bool:
    try:
        parts = urlsplit(url)
        return parts.scheme in ("https", "http") and bool(parts.hostname)
    except ValueError:
        return False


def _links(value: Any, errors: list[str]) -> str:
    if not isinstance(value, list) or not all(isinstance(url, str) for url in value):
        errors.append("links は URL の配列で指定してください")
        return "[]"
    errors.extend(f"links の {url} は、{UNOPENABLE_HINT}" for url in value if not _opens_from_board(url))
    return json.dumps(value, ensure_ascii=False)


def parse_step(payload: Any) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise ValidationError(["リクエスト本文は JSON オブジェクトで指定してください"])
    errors = [f"{name} は工程の項目ではありません" for name in payload if name not in STEP_FIELDS]
    fields: dict[str, Any] = {name: _line(name, payload[name], errors) for name in TEXT_FIELDS if name in payload}
    if "at" in payload:
        fields["at"] = _when("at", payload["at"], errors)
    if "next_check" in payload:
        fields["next_check"] = iso_date("next_check", payload["next_check"], errors)
    if "links" in payload:
        fields["links_json"] = _links(payload["links"], errors)
    if "needs_user" in payload:
        fields["needs_user"] = payload["needs_user"]
        if not isinstance(payload["needs_user"], bool):
            errors.append("needs_user は true か false で指定してください")
    if "status" in payload:
        fields["status"] = payload["status"]
        if payload["status"] not in STEP_STATUSES:
            errors.append(f"status は {', '.join(STEP_STATUSES)} のどれかで指定してください")
    if errors:
        raise ValidationError(errors)
    return fields


def _would_silence_overdue_reminder(step: dict[str, Any]) -> bool:
    due, check = step.get("at") or step.get("schedule_at"), step.get("next_check")
    return bool(due and check) and due >= now_iso()[:len(due)] and check > due[:10]


def _check(step: dict[str, Any]) -> None:
    errors = []
    is_done = step["status"] == "done"
    if not step.get("title"):
        errors.append("title は必須です")
    if is_done and not step.get("result"):
        errors.append("完了にするには result（確かめた結果）が必要です")
    if not is_done and step.get("result"):
        errors.append("result は status を done にするときだけ書けます")
    if not is_done and step.get("waiting_on") and not step.get("next_check"):
        errors.append("外の人の作業を待つ工程には next_check（次に確かめる日）が必要です")
    if not is_done and step.get("at") and step.get("schedule_id"):
        errors.append("予約の付いた工程の日時は、予約の時刻です。at を外すか、schedule_id を外してください")
    if not is_done and _would_silence_overdue_reminder(step):
        errors.append("next_check（次に確かめる日）は、工程の日時と同じ日か、それより前にしてください")
    if step["status"] == "stopped" and not step.get("note"):
        errors.append("止まっている工程には note（理由）が必要です")
    if errors:
        raise ValidationError(errors)


def _row(conn: sqlite3.Connection, goal_key: str, step_id: int) -> dict[str, Any]:
    row = conn.execute("SELECT * FROM goal_steps WHERE id = ? AND goal_key = ?", (step_id, goal_key)).fetchone()
    if row is None:
        raise NotFoundError(f"ゴール {goal_key} に工程 {step_id} はありません")
    return dict(row)


def insert_step(conn: sqlite3.Connection, goal_key: str, fields: dict[str, Any]) -> None:
    ts = now_iso()
    step = {"status": "planned", **fields, "goal_key": goal_key, "created_at": ts, "updated_at": ts}
    if step["status"] == "done":
        now, at = ts[:16], step.get("at")
        step["done_at"] = at if at and at <= now else now
    _check(step)
    same = conn.execute("SELECT id FROM goal_steps WHERE goal_key = ? AND title = ? AND at IS ? AND schedule_id IS ?",
                        (goal_key, step["title"], step.get("at"), step.get("schedule_id"))).fetchone()
    if same:
        raise ConflictError(f"同じ日時と題の工程が既にあります（工程 {same['id']}）")
    conn.execute(f"INSERT INTO goal_steps({', '.join(step)}) VALUES ({', '.join('?' * len(step))})", tuple(step.values()))


def change_step(conn: sqlite3.Connection, goal_key: str, step_id: int, fields: dict[str, Any]) -> None:
    before = _row(conn, goal_key, step_id)
    ts = now_iso()
    changed = {**fields, "updated_at": ts}
    if fields.get("schedule_id"):
        changed.setdefault("at", None)
    added = json.loads(fields.get("links_json", "[]"))
    if added:
        changed["links_json"] = json.dumps(list(dict.fromkeys([*json.loads(before["links_json"]), *added])))
    if fields.get("status", before["status"]) != "done":
        changed |= {"done_at": None, "result": fields.get("result")}
    elif before["status"] != "done":
        changed["done_at"] = ts[:16]
    elif fields.get("at"):
        changed["done_at"] = fields["at"]
    _check({**before, **changed})
    conn.execute(f"UPDATE goal_steps SET {', '.join(f'{name} = ?' for name in changed)} WHERE id = ?",
                 (*changed.values(), step_id))


def delete_step(conn: sqlite3.Connection, goal_key: str, step_id: int) -> None:
    _row(conn, goal_key, step_id)
    conn.execute("DELETE FROM goal_steps WHERE id = ?", (step_id,))


def pending_steps(conn: sqlite3.Connection, goal_key: str) -> list[sqlite3.Row]:
    return conn.execute("SELECT id, title, card_key FROM goal_steps WHERE goal_key = ? AND status != 'done' ORDER BY id",
                        (goal_key,)).fetchall()


def steps_by_goal(conn: sqlite3.Connection, goal_keys: list[str]) -> dict[str, list[dict[str, Any]]]:
    found: dict[str, list[dict[str, Any]]] = {}
    for row in conn.execute("SELECT * FROM goal_steps WHERE goal_key IN (SELECT value FROM json_each(?)) ORDER BY id",
                            (json.dumps(goal_keys),)):
        step = dict(row)
        step["links"] = json.loads(step.pop("links_json"))
        found.setdefault(step["goal_key"], []).append(step)
    return found
