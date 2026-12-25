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


@dataclass(frozen=True)
class Projects:
    names: tuple[str, ...] = ()
    by_thread: dict[str, str] = field(default_factory=dict)
    goal_owners: dict[str, str] = field(default_factory=dict)

    def of_goal(self, goal: dict[str, Any]) -> str:
        thread = (goal["reply_to"] or {}).get("thread_id")
        return self.goal_owners.get(goal["key"]) or self.by_thread.get(thread, OTHER)

    def of_card(self, thread: str | None, goal_project: str | None) -> str:
        """振り分け役が出したカードも、ゴールに担当のプロジェクトがあれば、そのプロジェクトのものにする。"""
        candidates = (self.by_thread.get(thread, OTHER), goal_project or OTHER)
        for name in candidates:
            if name not in (ORCHESTRATOR, OTHER):
                return name
        return ORCHESTRATOR if ORCHESTRATOR in candidates else OTHER


def read_projects(desk_db: Path | None) -> Projects:
    """desk を使っていなければ空を返す。読めないときも、判断ボードを止めずに空を返す。"""
    if desk_db is None or not desk_db.is_file():
        return Projects()
    try:
        with contextlib.closing(sqlite3.connect(f"{desk_db.absolute().as_uri()}?mode=ro", uri=True, timeout=2)) as conn:
            registered = conn.execute("SELECT name, thread_id FROM projects ORDER BY name").fetchall()
            owners = dict(conn.execute("SELECT goal_key, project FROM goal_owners"))
            current = [t for (t,) in conn.execute("SELECT orchestrator_thread FROM desks") if t]
            handovers = conn.execute("SELECT body FROM events WHERE kind = 'progress' "
                                     "AND summary LIKE 'orchestrator を % へ引き継いだ'").fetchall()
    except sqlite3.Error as exc:
        print(f"[decision-inbox] desk の記録を読めないため、プロジェクトで絞れない: {exc}", file=sys.stderr)
        return Projects()
    past = [t for (body,) in handovers for t in _OLD_ORCHESTRATOR.findall(body or "")]
    return Projects(
        names=(*(name for name, _ in registered), ORCHESTRATOR, OTHER),
        by_thread={**{t: ORCHESTRATOR for t in (*past, *current)}, **{t: name for name, t in registered}},
        goal_owners=owners,
    )
