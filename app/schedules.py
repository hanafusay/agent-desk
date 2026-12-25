"""T3 Code の1回だけの予約を読む。読み取り専用で開き、作成・変更・削除はしない。"""

from __future__ import annotations

import contextlib
import datetime as dt
import json
import sqlite3
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

from app.store import ValidationError

DEFAULT_T3_STATE_DB = "~/.t3/userdata/statev2.sqlite"
# 全セッションの hook が、毎ターンこの読み取りを含む一覧を2秒の制限で読む
READ_TIMEOUT_SECONDS = 0.3


@dataclass(frozen=True)
class Schedule:
    state: str  # timeline.py の SCHEDULE_VIEWS のどれか
    run_at: str
    error: str | None = None


def _parse_time(iso: str) -> dt.datetime:
    # Python 3.10 の fromisoformat は末尾の Z を読めない
    return dt.datetime.fromisoformat(iso.replace("Z", "+00:00"))


def local_minute(iso: str) -> str:
    """時差つきの時刻を、工程の日時と同じ「この Mac の時刻・分まで」の文字にする。"""
    return _parse_time(iso).astimezone().strftime("%Y-%m-%dT%H:%M")


def _parse(row: sqlite3.Row) -> Schedule | None:
    schedule = json.loads(row["schedule_json"])
    if schedule.get("type") != "once":
        return None
    planned = _parse_time(schedule["runAt"])
    # 予約の時刻より前に手で動かした回は、予約した回ではない
    ran = row["last_run_at"] is not None and _parse_time(row["last_run_at"]) >= planned
    run_at = local_minute(row["next_run_at"] or schedule["runAt"])
    if row["last_run_status"] == "running":
        return Schedule("running", run_at)
    if row["enabled"] and row["next_run_at"]:
        return Schedule("waiting", run_at)
    if ran:
        failed = row["last_run_status"] == "failed"
        return Schedule("failed" if failed else "ran", run_at, row["last_run_error"] if failed else None)
    return Schedule("missed" if row["enabled"] else "off", run_at)


def read_schedules(state_db: Path, ids: Iterable[str]) -> dict[str, Schedule | None] | None:
    """予約の ID ごとの状態。繰り返しの予約は None。

    T3 は1回だけの予約を、無事に終わると消す。消えた予約は戻り値に入れない。
    T3 の記録を読めないときは全体を None にし、「予約が消えた」と区別する。
    """
    ids = list(ids)
    if not ids:
        return {}
    try:
        uri = f"{state_db.absolute().as_uri()}?mode=ro"
        with contextlib.closing(sqlite3.connect(uri, uri=True, timeout=READ_TIMEOUT_SECONDS)) as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                "SELECT task_id, enabled, schedule_json, next_run_at, last_run_at, last_run_status, last_run_error "
                "FROM scheduled_tasks WHERE task_id IN (SELECT value FROM json_each(?))", (json.dumps(ids),)).fetchall()
        return {row["task_id"]: _parse(row) for row in rows}
    except (sqlite3.Error, ValueError, KeyError, TypeError, AttributeError, OverflowError) as exc:
        print(f"[decision-inbox] T3 の予約を読めない: {exc}", file=sys.stderr)
        return None


def require_schedule(state_db: Path, schedule_id: str) -> str:
    """工程に付ける予約が実在することを確かめ、動く日時を返す。"""
    found = read_schedules(state_db, [schedule_id])
    if found is None:
        raise ValidationError(["T3 の予約を読めないため、予約を付けられません"])
    if schedule_id not in found:
        raise ValidationError([f"予約 {schedule_id} が T3 にありません。schedule_task が返した scheduledTaskId を指定してください"])
    schedule = found[schedule_id]
    if schedule is None:
        raise ValidationError([f"予約 {schedule_id} は繰り返しの予約です。工程には1回だけの予約を付けてください"])
    return schedule.run_at
