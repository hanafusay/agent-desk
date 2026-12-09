"""ゴール: 利用者の依頼の目的1つ。カードが閉じても、目的を達成するまで開いたまま残す。

カードは「今だれが動くか」、ゴールは「依頼の目的が達成されたか」を表す。
1つのゴールに複数のカードを紐付ける。保存先はカードと同じ SQLite で、desk ごとに分けない。
"""

from __future__ import annotations

import contextlib
import json
import re
import sqlite3
import threading
from pathlib import Path
from typing import Any, Iterator

from app.store import ConflictError, NotFoundError, ValidationError, long_line_errors, now_iso

GOAL_STATUSES = ("active", "completed")
_DEADLINE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS goals (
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
CREATE INDEX IF NOT EXISTS idx_goals_status ON goals(status);
"""


def _one_line(field: str, value: Any, errors: list[str], required: bool) -> str | None:
    if value is None or (isinstance(value, str) and not value.strip()):
        if required:
            errors.append(f"{field} は必須です")
        return None
    if not isinstance(value, str):
        errors.append(f"{field} は文字列で指定してください")
        return None
    text = value.strip()
    if "\n" in text:
        errors.append(f"{field} は1行で書いてください")
    errors.extend(long_line_errors(field, text))
    return text


def _deadline(value: Any, errors: list[str]) -> str | None:
    if value in (None, ""):
        return None
    if not isinstance(value, str) or not _DEADLINE.match(value):
        errors.append("deadline は YYYY-MM-DD で指定してください")
        return None
    return value


class GoalStore:
    def __init__(self, db_path: Path | str) -> None:
        self.db_path = Path(db_path)
        self._lock = threading.RLock()
        with self._connect() as conn:
            conn.executescript(SCHEMA_SQL)

    @contextlib.contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(str(self.db_path), timeout=10.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=5000;")
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    @staticmethod
    def _to_dict(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "key": row["key"],
            "title": row["title"],
            "description": row["description"],
            "status": row["status"],
            "deadline": row["deadline"],
            "progress": json.loads(row["progress_json"]),
            "card_keys": json.loads(row["card_keys_json"]),
            "created_by": row["created_by"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "completed_at": row["completed_at"],
        }

    def _row(self, conn: sqlite3.Connection, key: str) -> sqlite3.Row:
        row = conn.execute("SELECT * FROM goals WHERE key = ?", (key,)).fetchone()
        if row is None:
            raise NotFoundError(f"goal not found: {key}")
        return row

    def get(self, key: str) -> dict[str, Any]:
        with self._lock, self._connect() as conn:
            return self._to_dict(self._row(conn, key))

    def list(self, status: str | None = None) -> list[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            if status:
                rows = conn.execute("SELECT * FROM goals WHERE status = ?", (status,)).fetchall()
            else:
                rows = conn.execute("SELECT * FROM goals").fetchall()
        goals = [self._to_dict(r) for r in rows]
        # 期限の近い順、期限なしは後ろ。同じなら最近動いたものを先に
        goals.sort(key=lambda g: g["updated_at"], reverse=True)
        goals.sort(key=lambda g: g["deadline"] or "9999-12-31")
        return goals

    def upsert(self, key: str, payload: Any) -> tuple[dict[str, Any], bool]:
        """タイトル・説明・期限を作るか書き換える。状態・進捗・紐付くカードはここでは変えない。"""
        if not isinstance(payload, dict):
            raise ValidationError(["リクエスト本文は JSON オブジェクトで指定してください"])
        errors: list[str] = []
        if not key.strip():
            errors.append("key は必須です")
        title = _one_line("title", payload.get("title"), errors, required=True)
        description = payload.get("description") or ""
        if not isinstance(description, str):
            errors.append("description は文字列で指定してください")
            description = ""
        errors.extend(long_line_errors("description", description))
        deadline = _deadline(payload.get("deadline"), errors)
        created_by = _one_line("created_by", payload.get("created_by"), errors, required=True)
        if errors:
            raise ValidationError(errors)
        ts = now_iso()
        with self._lock, self._connect() as conn:
            exists = conn.execute("SELECT 1 FROM goals WHERE key = ?", (key,)).fetchone() is not None
            if exists:
                conn.execute(
                    "UPDATE goals SET title = ?, description = ?, deadline = ?, updated_at = ? WHERE key = ?",
                    (title, description.strip(), deadline, ts, key),
                )
            else:
                conn.execute(
                    "INSERT INTO goals(key, title, description, deadline, created_by, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (key, title, description.strip(), deadline, created_by, ts, ts),
                )
            return self._to_dict(self._row(conn, key)), not exists

    @staticmethod
    def _append_progress(row: sqlite3.Row, text: str, ts: str) -> str:
        progress = json.loads(row["progress_json"])
        progress.append({"at": ts, "text": text})
        return json.dumps(progress, ensure_ascii=False)

    def add_progress(self, key: str, text: Any) -> dict[str, Any]:
        errors: list[str] = []
        line = _one_line("text", text, errors, required=True)
        if errors:
            raise ValidationError(errors)
        ts = now_iso()
        with self._lock, self._connect() as conn:
            row = self._row(conn, key)
            if row["status"] != "active":
                raise ConflictError(f"ゴール {key} は {row['status']} のため、進捗を足せません")
            progress = self._append_progress(row, line, ts)
            conn.execute("UPDATE goals SET progress_json = ?, updated_at = ? WHERE key = ?",
                         (progress, ts, key))
            return self._to_dict(self._row(conn, key))

    def link_card(self, key: str, card_key: Any) -> dict[str, Any]:
        """カードをゴールに紐付ける。1枚のカードは1つのゴールにだけ属する。"""
        if not isinstance(card_key, str) or not card_key.strip():
            raise ValidationError(["card_key は必須です"])
        card_key = card_key.strip()
        with self._lock, self._connect() as conn:
            row = self._row(conn, key)
            if conn.execute("SELECT 1 FROM cards WHERE key = ?", (card_key,)).fetchone() is None:
                raise NotFoundError(f"card not found: {card_key}")
            for other in conn.execute("SELECT key, card_keys_json FROM goals WHERE key != ?", (key,)):
                if card_key in json.loads(other["card_keys_json"]):
                    raise ConflictError(f"カード {card_key} は既にゴール {other['key']} に紐付いています")
            card_keys = json.loads(row["card_keys_json"])
            if card_key not in card_keys:
                card_keys.append(card_key)
                conn.execute("UPDATE goals SET card_keys_json = ?, updated_at = ? WHERE key = ?",
                             (json.dumps(card_keys, ensure_ascii=False), now_iso(), key))
            return self._to_dict(self._row(conn, key))

    def complete(self, key: str, reason: Any) -> dict[str, Any]:
        """completed にする。理由（利用者の明言か、確認した結果）を進捗の最後に残す。"""
        errors: list[str] = []
        line = _one_line("reason", reason, errors, required=True)
        if errors:
            raise ValidationError(errors)
        ts = now_iso()
        with self._lock, self._connect() as conn:
            row = self._row(conn, key)
            if row["status"] == "completed":
                raise ConflictError(f"ゴール {key} は既に completed です")
            progress = self._append_progress(row, f"完了: {line}", ts)
            conn.execute(
                "UPDATE goals SET status = 'completed', progress_json = ?, completed_at = ?, updated_at = ? "
                "WHERE key = ?",
                (progress, ts, ts, key),
            )
            return self._to_dict(self._row(conn, key))
