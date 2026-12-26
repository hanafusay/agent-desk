from __future__ import annotations

import unittest
import urllib.parse
from pathlib import Path

from tests.desk_case import GOAL_PARTS, DeskCase


class BoardProjectsTest(DeskCase):
    def setUp(self) -> None:
        super().setUp()
        self.start_board()
        self.board.desk_db = Path(self.env["AGENT_DESK_DB"])
        self.open_desk()
        self.run_cli("t-1", "project", "add", "app-a", "proj", "--path", str(self.git_repo("app-a")))

    def put_card_to(self, key: str, thread: str, goal: str | None = None, **card) -> None:
        self.put_card(key, reply_to={"kind": "t3", "thread_id": thread}, **card)
        if goal:
            self.run_cli("t-1", "goal", "link", goal, key)

    def search(self, project: str, query: str = "") -> tuple[int, dict]:
        params = urllib.parse.urlencode({"q": query, "project": project})
        return self.board_get(f"/api/search?{params}")

    def found(self, project: str, query: str = "") -> tuple[set[str], set[str]]:
        status, res = self.search(project, query)
        self.assertEqual(status, 200, res)
        return {c["key"] for c in res["cards"]}, set(res["matched_goal_keys"])

    def test_items_belong_to_the_reply_thread_or_the_goal_owner(self) -> None:
        self.run_cli("proj", "goal", "put", "own", "架空の一覧を直す", *GOAL_PARTS)
        self.seed_goal_without_parts("shared", "架空の資料を出す")
        self.run_cli("t-1", "goal", "put", "shared", "架空の資料を出す")
        self.put_card_to("by-thread", "proj")
        self.put_card_to("by-goal", "t-1", goal="own")
        self.put_card_to("dispatched", "t-1", goal="shared")
        self.put_card_to("unknown", "t-999", project="app-a")

        self.assertEqual(self.found("app-a"), ({"by-thread", "by-goal"}, {"own"}))
        self.assertEqual(self.found("振り分け役"), ({"dispatched"}, {"shared"}))
        self.assertEqual(self.found("その他"), ({"unknown"}, set()))

    def test_cards_of_the_previous_orchestrator_stay_with_the_orchestrator(self) -> None:
        self.put_card_to("before-handover", "t-1")
        self.run_cli("t-1", "handover", "o-2", "--role", "orchestrator")

        self.assertEqual(self.found("振り分け役")[0], {"before-handover"})

    def test_project_and_words_narrow_together_across_open_and_closed(self) -> None:
        self.put_card_to("open", "proj", context="架空の宿を選ぶ。")
        self.put_card_to("closed", "proj", context="架空の宿をやめる。")
        self.put_card_to("other-words", "proj")
        self.put_card_to("other-project", "t-1", context="架空の宿を探す。")
        self.board.store.withdraw_card("closed")

        self.assertEqual(self.found("app-a", "架空の宿")[0], {"open", "closed"})
        self.assertEqual(self.found("app-a")[0], {"open", "closed", "other-words"})

    def test_unknown_project_is_rejected(self) -> None:
        self.assertEqual(self.search("無い名前")[0], 400)

    def test_board_lists_projects_and_works_without_a_desk(self) -> None:
        self.assertEqual(self.board_get("/api/board?tab=active")[1]["projects"], ["app-a", "振り分け役", "その他"])

        for desk_db in (None, self.tmp / "missing.sqlite3", self.board.store.db_path):
            self.board.desk_db = desk_db
            status, res = self.board_get("/api/board?tab=active")
            self.assertEqual((status, res["projects"]), (200, []))


if __name__ == "__main__":
    unittest.main()
