"""カードとゴールがどのプロジェクトのものかを、desk の記録から決める。

文字の似かたでは推測しない。使うのは、プロジェクト別オーケストレーターの登録、ゴールの担当、
orchestrator の引き継ぎの記録だけで、どれからも決まらないものは OTHER にする。
"""

from __future__ import annotations

import contextlib
import re
import sqlite3
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

ORCHESTRATOR = "振り分け役"
OTHER = "その他"
# bin/agent-desk の _commit_handover が event の本文に書く行
_OLD_ORCHESTRATOR = re.compile(r"^旧 orchestrator: (\S+)$", re.MULTILINE)


def _reply_thread(goal: dict[str, Any] | None) -> str | None:
    return ((goal or {}).get("reply_to") or {}).get("thread_id")


@dataclass(frozen=True)
class Projects:
    by_thread: dict[str, str] = field(default_factory=dict)
    goal_owners: dict[str, str] = field(default_factory=dict)
    orchestrator_threads: frozenset[str] = frozenset()

    def _registered_of_goal(self, goal: dict[str, Any] | None) -> str | None:
        return goal and (self.goal_owners.get(goal["key"]) or self.by_thread.get(_reply_thread(goal)))

    def _unregistered(self, *threads: str | None) -> str:
        return ORCHESTRATOR if self.orchestrator_threads.intersection(threads) else OTHER

    def of_goal(self, goal: dict[str, Any]) -> str:
        return self._registered_of_goal(goal) or self._unregistered(_reply_thread(goal))

    def of_card(self, thread: str | None, goal: dict[str, Any] | None) -> str:
        """goal はカードを紐付けたゴール。"""
        return (self.by_thread.get(thread) or self._registered_of_goal(goal)
                or self._unregistered(thread, _reply_thread(goal)))


def _connect(desk_db: Path) -> contextlib.closing[sqlite3.Connection]:
    return contextlib.closing(sqlite3.connect(f"{desk_db.absolute().as_uri()}?mode=ro", uri=True, timeout=2))


def read_project_names(desk_db: Path | None) -> list[str]:
    """選べるプロジェクトの名前。desk を使っていないときと読めないときは空にし、一覧の表示は止めない。"""
    if desk_db is None or not desk_db.is_file():
        return []
    try:
        with _connect(desk_db) as conn:
            return [*(name for (name,) in conn.execute("SELECT name FROM projects ORDER BY name")), ORCHESTRATOR, OTHER]
    except sqlite3.Error as exc:
        print(f"[decision-inbox] desk の記録を読めないため、プロジェクトの選択を出せない: {exc}", file=sys.stderr)
        return []


def read_projects(desk_db: Path) -> Projects:
    with _connect(desk_db) as conn:
        handovers = conn.execute("SELECT body FROM events WHERE kind = 'progress' "
                                 "AND summary LIKE 'orchestrator を % へ引き継いだ'").fetchall()
        current = conn.execute("SELECT orchestrator_thread FROM desks WHERE orchestrator_thread IS NOT NULL").fetchall()
        return Projects(
            by_thread=dict(conn.execute("SELECT thread_id, name FROM projects")),
            goal_owners=dict(conn.execute("SELECT goal_key, project FROM goal_owners")),
            orchestrator_threads=frozenset([thread for (thread,) in current]
                                           + [t for (body,) in handovers for t in _OLD_ORCHESTRATOR.findall(body or "")]),
        )
