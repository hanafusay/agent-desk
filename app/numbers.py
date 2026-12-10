"""カードとゴールで共有する固定の通し番号（#1, #2, ...）を採番・管理する。"""

from __future__ import annotations

import re
import sqlite3

SEQ_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS item_number_seq (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    next_number INTEGER NOT NULL
);
"""

_ITEM_URL_RE = re.compile(r"^https?://[^/\s]+/items/([1-9]\d*)/?(?:[?#].*)?$")
_HASH_NUM_RE = re.compile(r"^#([1-9]\d*)$")
_PLAIN_NUM_RE = re.compile(r"^([1-9]\d*)$")


def parse_item_ref(raw: str, *, allow_plain_int: bool = False) -> int | None:
    """#42 や /items/42 の URL（任意で素の整数も）から正の番号を取り出す。"""
    text = raw.strip()
    if not text:
        return None
    for pat in (_HASH_NUM_RE, _ITEM_URL_RE):
        m = pat.match(text)
        if m:
            return int(m.group(1))
    if allow_plain_int:
        m = _PLAIN_NUM_RE.match(text)
        if m:
            return int(m.group(1))
    return None


def _existing_item_tables(conn: sqlite3.Connection) -> list[str]:
    rows = conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name IN ('cards', 'goals')"
    ).fetchall()
    names = {row[0] for row in rows}
    return [t for t in ("goals", "cards") if t in names]


def init_item_numbers(conn: sqlite3.Connection) -> None:
    """cards / goals に固定番号列と一意制約を足し、未採番の既存行を作成順に採番する。

    既存行の内容・状態・updated_at・last_activity_at には一切触れない。
    """
    conn.executescript(SEQ_SCHEMA_SQL)
    tables = _existing_item_tables(conn)

    for table in tables:
        cols = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
        if "number" not in cols:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN number INTEGER")
        conn.execute(f"CREATE UNIQUE INDEX IF NOT EXISTS idx_{table}_number ON {table}(number)")

    seq_row = conn.execute("SELECT next_number FROM item_number_seq WHERE id = 1").fetchone()
    max_num = (int(seq_row[0]) - 1) if seq_row else 0
    for table in tables:
        table_max = conn.execute(f"SELECT COALESCE(MAX(number), 0) FROM {table}").fetchone()[0]
        if table_max > max_num:
            max_num = int(table_max)

    unnumbered: list[tuple[str, int, str, str]] = []
    for table_order, table in enumerate(tables):
        rows = conn.execute(f"SELECT key, created_at FROM {table} WHERE number IS NULL").fetchall()
        for row in rows:
            unnumbered.append((row[1] or "", table_order, row[0], table))

    unnumbered.sort(key=lambda item: (item[0], item[1], item[2]))

    next_num = max_num + 1
    for _created_at, _order, key, table in unnumbered:
        conn.execute(f"UPDATE {table} SET number = ? WHERE key = ?", (next_num, key))
        next_num += 1

    conn.execute(
        """
        INSERT INTO item_number_seq (id, next_number) VALUES (1, ?)
        ON CONFLICT(id) DO UPDATE SET next_number = MAX(item_number_seq.next_number, excluded.next_number)
        """,
        (next_num,),
    )


def allocate_item_number(conn: sqlite3.Connection) -> int:
    """単調増加の通し番号を1つ払い出す。削除しても再利用しない。"""
    cur = conn.execute("UPDATE item_number_seq SET next_number = next_number + 1 WHERE id = 1")
    if cur.rowcount == 0:
        init_item_numbers(conn)
        conn.execute("UPDATE item_number_seq SET next_number = next_number + 1 WHERE id = 1")
    row = conn.execute("SELECT next_number - 1 FROM item_number_seq WHERE id = 1").fetchone()
    return int(row[0])
