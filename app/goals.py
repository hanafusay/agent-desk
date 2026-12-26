"""ゴール: 利用者の依頼の目的1つ。カードが閉じても、目的を達成するまで開いたまま残す。

カードは「今だれが動くか」、ゴールは「依頼の目的が達成されたか」を表す。
1つのゴールに複数のカードを紐付ける。保存先はカードと同じ SQLite で、desk ごとに分けない。
"""

from __future__ import annotations

import contextlib
import datetime as dt
import json
import sqlite3
import threading
from pathlib import Path
from typing import Any, Callable, Iterator, Sequence

from app.numbers import allocate_item_number, init_item_numbers
from app.steps import (STEPS_ADDED_COLUMNS, STEPS_SCHEMA_SQL, change_step, delete_step, insert_step, iso_date, parse_step,
                       pending_steps, steps_by_goal)
from app.store import (ConflictError, NotFoundError, ValidationError, local_now, long_line_errors, now_iso,
                       parse_reply_to)

GOAL_STATUSES = ("active", "completed", "cancelled")
# 判断ボードから orchestrator へ送る「閉じてほしい」の種類。ボードはゴールを直接閉じない
CLOSE_OPTIONS = {"complete": "完了にする", "cancel": "やめる"}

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
    completed_at TEXT,
    number INTEGER
);
CREATE INDEX IF NOT EXISTS idx_goals_status ON goals(status);
"""

# 既存の DB の goals に、起動時に足す列。completed_at は完了・取りやめのどちらでも閉じた時刻を入れる
ADDED_COLUMNS = (
    ("reply_to_json", "TEXT"),
    ("close_option", "TEXT"),
    ("close_state", "TEXT"),  # decided（猶予中）・delivered・failed
    ("close_delivering", "INTEGER NOT NULL DEFAULT 0"),
    ("close_requested_at", "TEXT"),
    ("close_grace_until", "TEXT"),
    ("close_error", "TEXT"),
    ("number", "INTEGER"),
    ("done_when", "TEXT"),
    ("verify_at", "TEXT"),
    ("next_check", "TEXT"),
    ("deadline_kind", "TEXT"),
)
# 動かせない期限・利用者と合意した期限・担当が仮に置いた目標時期。未登録（NULL）は合意の記録が無いので、画面では仮として出す
DEADLINE_KINDS = ("fixed", "agreed", "tentative")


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


def _optional_text(field: str, value: Any, errors: list[str]) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        errors.append(f"{field} は文字列で指定してください")
        return None
    errors.extend(long_line_errors(field, value))
    return value.strip() or None


class GoalStore:
    def __init__(self, db_path: Path | str) -> None:
        self.db_path = Path(db_path)
        self._lock = threading.RLock()
        with self._connect() as conn:
            conn.executescript(SCHEMA_SQL + STEPS_SCHEMA_SQL)
            for table, added in (("goals", ADDED_COLUMNS), ("goal_steps", STEPS_ADDED_COLUMNS)):
                existing = {row["name"] for row in conn.execute(f"PRAGMA table_info({table})")}
                for name, decl in added:
                    if name not in existing:
                        conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {decl}")
            init_item_numbers(conn)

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
    def _close_request(row: sqlite3.Row) -> dict[str, Any] | None:
        if row["close_state"] is None:
            return None
        return {
            "option": row["close_option"],
            "label": CLOSE_OPTIONS.get(row["close_option"], row["close_option"]),
            "state": row["close_state"],
            "delivering": bool(row["close_delivering"]),
            "requested_at": row["close_requested_at"],
            "grace_until": row["close_grace_until"],
            "error": row["close_error"],
        }

    @classmethod
    def _to_dict(cls, row: sqlite3.Row) -> dict[str, Any]:
        return {
            "key": row["key"],
            "number": row["number"],
            "title": row["title"],
            "description": row["description"],
            "status": row["status"],
            "deadline": row["deadline"],
            "deadline_kind": row["deadline_kind"],
            "done_when": row["done_when"],
            "verify_at": row["verify_at"],
            "next_check": row["next_check"],
            "progress": json.loads(row["progress_json"]),
            "card_keys": json.loads(row["card_keys_json"]),
            "created_by": row["created_by"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "completed_at": row["completed_at"],
            "reply_to": json.loads(row["reply_to_json"]) if row["reply_to_json"] else None,
            "close_request": cls._close_request(row),
        }

    def _row(self, conn: sqlite3.Connection, key: str) -> sqlite3.Row:
        row = conn.execute("SELECT * FROM goals WHERE key = ?", (key,)).fetchone()
        if row is None:
            raise NotFoundError(f"goal not found: {key}")
        return row

    def get(self, key: str) -> dict[str, Any]:
        with self._lock, self._connect() as conn:
            return self._to_dict(self._row(conn, key))

    def get_by_number(self, number: int) -> dict[str, Any]:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM goals WHERE number = ?", (number,)).fetchone()
            if row is None:
                raise NotFoundError(f"goal not found: #{number}")
            return self._to_dict(row)

    def list(self, statuses: list[str] | None = None) -> list[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            if statuses:
                marks = ",".join("?" * len(statuses))
                rows = conn.execute(f"SELECT * FROM goals WHERE status IN ({marks})", statuses).fetchall()
            else:
                rows = conn.execute("SELECT * FROM goals").fetchall()
        return self._sorted([self._to_dict(r) for r in rows])

    @staticmethod
    def _sorted(goals: list[dict[str, Any]]) -> list[dict[str, Any]]:
        # 期限の近い順、期限なしは後ろ。同じなら最近動いたものを先に
        goals.sort(key=lambda g: g["updated_at"], reverse=True)
        goals.sort(key=lambda g: g["deadline"] or "9999-12-31")
        return goals

    def list_summaries(self, statuses: Sequence[str], card_states: Sequence[str]) -> list[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                f"""
                SELECT goals.*, json_extract(progress_json, '$[#-1]') AS latest_progress_json,
                    count(CASE WHEN cards.state = 'open' THEN 1 END) AS open_card_count,
                    max(cards.updated_at) AS cards_updated_at
                FROM goals LEFT JOIN json_each(goals.card_keys_json) AS linked LEFT JOIN cards ON cards.key = linked.value
                GROUP BY goals.key
                HAVING goals.status IN ({",".join("?" * len(statuses))})
                    OR count(CASE WHEN cards.state IN ({",".join("?" * len(card_states))}) THEN 1 END) > 0
                """, (*statuses, *card_states)).fetchall()
        return self._sorted([self._to_summary(r) for r in rows])

    @classmethod
    def _to_summary(cls, row: sqlite3.Row) -> dict[str, Any]:
        latest = row["latest_progress_json"]
        return {
            **{name: row[name] for name in ("key", "number", "title", "status", "deadline", "deadline_kind", "done_when", "next_check", "updated_at", "completed_at",
                                            "open_card_count", "cards_updated_at")},
            "latest_progress": json.loads(latest) if latest else None,
            "card_keys": json.loads(row["card_keys_json"]),
            "close_request": cls._close_request(row),
            "partial": True,
        }

    def upsert(self, key: str, payload: Any) -> tuple[dict[str, Any], bool]:
        """タイトル・説明・期限・返送先を作るか書き換える。状態・進捗・紐付くカードはここでは変えない。"""
        if not isinstance(payload, dict):
            raise ValidationError(["リクエスト本文は JSON オブジェクトで指定してください"])
        errors: list[str] = []
        if not key.strip():
            errors.append("key は必須です")
        title = _one_line("title", payload.get("title"), errors, required=True)
        fields: dict[str, Any] = {"title": title}
        if "description" in payload:
            fields["description"] = _optional_text("description", payload["description"], errors) or ""
        if "deadline" in payload:
            fields["deadline"] = iso_date("deadline", payload["deadline"], errors)
        if "deadline_kind" in payload:
            fields["deadline_kind"] = payload["deadline_kind"]
            if payload["deadline_kind"] not in (None, *DEADLINE_KINDS):
                errors.append(f"deadline_kind は {', '.join(DEADLINE_KINDS)} のどれかで指定してください")
        for name in ("done_when", "verify_at"):
            if name in payload:
                fields[name] = _optional_text(name, payload[name], errors)
        created_by = _one_line("created_by", payload.get("created_by"), errors, required=True)
        if payload.get("reply_to") is not None:
            fields["reply_to_json"] = json.dumps(parse_reply_to(payload["reply_to"], errors), ensure_ascii=False)
        if errors:
            raise ValidationError(errors)
        ts = now_iso()
        with self._lock, self._connect() as conn:
            exists = conn.execute("SELECT 1 FROM goals WHERE key = ?", (key,)).fetchone() is not None
            fields["updated_at"] = ts
            if exists:
                # 合意した日を動かしたら、合意は取り直しになる。種類を書かずに日だけ変えたら、仮に戻す
                if "deadline" in fields and "deadline_kind" not in fields and fields["deadline"] != self._row(conn, key)["deadline"]:
                    fields["deadline_kind"] = None
                sets = ", ".join(f"{name} = ?" for name in fields)
                conn.execute(f"UPDATE goals SET {sets} WHERE key = ?", (*fields.values(), key))
            else:
                fields |= {"key": key, "created_by": created_by, "created_at": ts, "number": allocate_item_number(conn)}
                conn.execute(f"INSERT INTO goals({', '.join(fields)}) VALUES ({', '.join('?' * len(fields))})",
                             tuple(fields.values()))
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

    def set_next_check(self, key: str, payload: Any) -> dict[str, Any]:
        if not isinstance(payload, dict) or "next_check" not in payload:
            raise ValidationError(["next_check は必須です（日付か null）"])
        errors: list[str] = []
        value = iso_date("next_check", payload["next_check"], errors)
        if errors:
            raise ValidationError(errors)
        with self._lock, self._connect() as conn:
            row = self._row(conn, key)
            if row["status"] != "active":
                raise ConflictError(f"ゴール {key} は {row['status']} のため、次に確かめる日を変えられません")
            conn.execute("UPDATE goals SET next_check = ? WHERE key = ?", (value, key))
            return self._to_dict(self._row(conn, key))

    def link_card(self, key: str, card_key: Any, move: bool = False) -> dict[str, Any]:
        """カードをゴールに紐付ける。1枚のカードは1つのゴールにだけ属する。

        別のゴールに付いたカードは、move のときだけ元のゴールから外して付け替える。
        """
        if not isinstance(card_key, str) or not card_key.strip():
            raise ValidationError(["card_key は必須です"])
        with self._lock, self._connect() as conn:
            self._link_card(conn, key, card_key.strip(), move)
            return self._to_dict(self._row(conn, key))

    def _link_card(self, conn: sqlite3.Connection, key: str, card_key: str, move: bool) -> None:
        row = self._row(conn, key)
        if row["status"] != "active":
            raise ConflictError(f"ゴール {key} は {row['status']} のため、カードを紐付けられません")
        if conn.execute("SELECT 1 FROM cards WHERE key = ?", (card_key,)).fetchone() is None:
            raise NotFoundError(f"card not found: {card_key}")
        ts = now_iso()
        for other in conn.execute("SELECT key, status, card_keys_json FROM goals WHERE key != ?", (key,)).fetchall():
            other_keys = json.loads(other["card_keys_json"])
            if card_key not in other_keys:
                continue
            if not move:
                raise ConflictError(f"カード {card_key} は既にゴール {other['key']} に紐付いています。"
                                    "付け替えるときは move を指定してください（goal link --move）")
            steps = pending_steps(conn, other["key"]) if other["status"] == "active" else []
            in_use = next((step for step in steps if step["card_key"] == card_key), None)
            if in_use:
                raise ConflictError(f"カード {card_key} はゴール {other['key']} の工程 {in_use['id']}「{in_use['title']}」が"
                                    "使っています。先に工程からカードを外してください")
            other_keys.remove(card_key)
            conn.execute("UPDATE goals SET card_keys_json = ?, updated_at = ? WHERE key = ?",
                         (json.dumps(other_keys, ensure_ascii=False), ts, other["key"]))
        card_keys = json.loads(row["card_keys_json"])
        if card_key not in card_keys:
            card_keys.append(card_key)
            conn.execute("UPDATE goals SET card_keys_json = ?, updated_at = ? WHERE key = ?",
                         (json.dumps(card_keys, ensure_ascii=False), ts, key))

    def add_step(self, key: str, payload: Any, schedule_at: str | None = None) -> dict[str, Any]:
        return self._write_step(key, parse_step(payload), schedule_at,
                                lambda conn, fields: insert_step(conn, key, fields))

    def update_step(self, key: str, step_id: int, payload: Any, schedule_at: str | None = None) -> dict[str, Any]:
        return self._write_step(key, parse_step(payload), schedule_at,
                                lambda conn, fields: change_step(conn, key, step_id, fields))

    def remove_step(self, key: str, step_id: int) -> dict[str, Any]:
        return self._write_step(key, {}, None, lambda conn, _fields: delete_step(conn, key, step_id))

    def _write_step(self, key: str, fields: dict[str, Any], schedule_at: str | None,
                    write: Callable[[sqlite3.Connection, dict[str, Any]], None]) -> dict[str, Any]:
        if "schedule_id" in fields:
            fields["schedule_at"] = schedule_at
        with self._lock, self._connect() as conn:
            status = self._row(conn, key)["status"]
            if status != "active":
                raise ConflictError(f"ゴール {key} は {status} のため、工程を変えられません")
            if fields.get("card_key"):
                self._link_card(conn, key, fields["card_key"], move=False)
            write(conn, fields)
            return self._to_dict(self._row(conn, key))

    def steps_of(self, keys: Sequence[str]) -> dict[str, list[dict[str, Any]]]:
        with self._lock, self._connect() as conn:
            return steps_by_goal(conn, list(keys))

    def remember_schedule_times(self, times: dict[str, str]) -> None:
        """T3 は無事に終わった1回だけの予約を消すので、最後に見た日時を工程に残す。"""
        with self._lock, self._connect() as conn:
            conn.executemany("UPDATE goal_steps SET schedule_at = ? WHERE schedule_id = ? AND status != 'done'",
                             [(at, schedule_id) for schedule_id, at in times.items()])

    def complete(self, key: str, reason: Any) -> dict[str, Any]:
        """completed にする。理由（利用者の明言か、確認した結果）を進捗の最後に残す。"""
        return self._close(key, "completed", "完了", reason)

    def cancel(self, key: str, reason: Any) -> dict[str, Any]:
        """cancelled（取りやめ）にする。目的を達成せずに閉じたことを completed と分けて残す。"""
        return self._close(key, "cancelled", "取りやめ", reason)

    def _close(self, key: str, status: str, word: str, reason: Any) -> dict[str, Any]:
        errors: list[str] = []
        line = _one_line("reason", reason, errors, required=True)
        if errors:
            raise ValidationError(errors)
        ts = now_iso()
        with self._lock, self._connect() as conn:
            row = self._row(conn, key)
            if row["status"] != "active":
                raise ConflictError(f"ゴール {key} は既に {row['status']} です")
            pending = pending_steps(conn, key) if status == "completed" else []
            if pending:
                names = "、".join(f"{step['id']}「{step['title']}」" for step in pending)
                raise ConflictError(f"終わっていない工程があるため完了にできません: {names}。"
                                    "結果を書いて完了にするか、要らない工程を消してください")
            progress = self._append_progress(row, f"{word}: {line}", ts)
            # 送っていない閉じる依頼は、閉じた後に届いても意味が無いので取り消す
            conn.execute(
                "UPDATE goals SET status = ?, progress_json = ?, completed_at = ?, updated_at = ?, "
                "close_state = CASE WHEN close_state = 'delivered' THEN close_state END, "
                "close_option = CASE WHEN close_state = 'delivered' THEN close_option END "
                "WHERE key = ?",
                (status, progress, ts, ts, key),
            )
            return self._to_dict(self._row(conn, key))

    # ---------- 閉じる依頼（判断ボード → orchestrator） ----------

    def request_close(self, key: str, option: Any, grace_seconds: float) -> dict[str, Any]:
        """利用者が押した「完了にする」「やめる」を、猶予の後に送る依頼として残す。ゴールの状態は変えない。"""
        if option not in CLOSE_OPTIONS:
            raise ValidationError([f"option は {', '.join(CLOSE_OPTIONS)} のどれかで指定してください"])
        with self._lock, self._connect() as conn:
            row = self._row(conn, key)
            if row["status"] != "active":
                raise ConflictError(f"ゴール {key} は既に {row['status']} です")
            if not row["reply_to_json"]:
                raise ConflictError(f"ゴール {key} には返送先（reply_to）がありません。orchestrator が goal put し直すと送れます")
            if row["close_state"] == "decided":
                raise ConflictError(f"ゴール {key} の閉じる依頼は送信待ちです")
            now = local_now()
            grace_until = (now + dt.timedelta(seconds=grace_seconds)).isoformat(timespec="milliseconds")
            conn.execute(
                "UPDATE goals SET close_option = ?, close_state = 'decided', close_delivering = 0, "
                "close_requested_at = ?, close_grace_until = ?, close_error = NULL WHERE key = ?",
                (option, now.isoformat(timespec="milliseconds"), grace_until, key),
            )
            return self._to_dict(self._row(conn, key))

    def undo_close(self, key: str) -> dict[str, Any]:
        with self._lock, self._connect() as conn:
            row = self._row(conn, key)
            if row["close_state"] != "decided" or row["close_delivering"]:
                raise ConflictError("取り消せるのは送信待ちの閉じる依頼だけです")
            conn.execute(
                "UPDATE goals SET close_option = NULL, close_state = NULL, close_requested_at = NULL, "
                "close_grace_until = NULL, close_error = NULL WHERE key = ?",
                (key,),
            )
            return self._to_dict(self._row(conn, key))

    def retry_close(self, key: str) -> dict[str, Any]:
        with self._lock, self._connect() as conn:
            row = self._row(conn, key)
            if row["close_state"] != "failed" or row["status"] != "active":
                raise ConflictError("再送できるのは、送れなかった閉じる依頼だけです")
            conn.execute("UPDATE goals SET close_state = 'decided', close_grace_until = ?, close_error = NULL "
                         "WHERE key = ?", (now_iso(), key))
            return self._to_dict(self._row(conn, key))

    def pending_closes(self) -> list[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            rows = conn.execute("SELECT * FROM goals WHERE close_state = 'decided'").fetchall()
        return [self._to_dict(r) for r in rows]

    def claim_close(self, key: str) -> dict[str, Any] | None:
        """送信待ちの依頼を送信中にする。2重に送らないため、取れたときだけゴールを返す。"""
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM goals WHERE key = ?", (key,)).fetchone()
            if row is None or row["close_state"] != "decided" or row["close_delivering"] or row["status"] != "active":
                return None
            conn.execute("UPDATE goals SET close_delivering = 1 WHERE key = ?", (key,))
            return self._to_dict(self._row(conn, key))

    def mark_close_delivered(self, key: str) -> dict[str, Any]:
        with self._lock, self._connect() as conn:
            conn.execute("UPDATE goals SET close_state = 'delivered', close_delivering = 0, close_error = NULL "
                         "WHERE key = ?", (key,))
            return self._to_dict(self._row(conn, key))

    def mark_close_failed(self, key: str, error: str) -> dict[str, Any]:
        with self._lock, self._connect() as conn:
            conn.execute("UPDATE goals SET close_state = 'failed', close_delivering = 0, close_error = ? "
                         "WHERE key = ?", (error, key))
            return self._to_dict(self._row(conn, key))
