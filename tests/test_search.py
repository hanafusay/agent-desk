"""判断ボードの検索の API テスト。架空のプロジェクトとキーだけを使う。"""
from __future__ import annotations

import unittest
import urllib.parse

from tests import test_goals
from tests.test_goals import CARD, GOAL


class SearchApiTest(unittest.TestCase):
    setUp = test_goals.GoalApiTest.setUp
    _stop = test_goals.GoalApiTest._stop
    call = test_goals.GoalApiTest.call

    def search(self, query):
        status, res = self.call("GET", f"/api/search?q={urllib.parse.quote(query)}")
        self.assertEqual(status, 200, res)
        cards = {c["key"]: c for c in res["cards"]}
        return cards, res["matched_goal_keys"], [g["key"] for g in res["goals"]]

    def test_finds_active_and_closed_cards_by_body_words(self) -> None:
        store = self.server.store
        store.upsert_card("open", {**CARD, "context": "架空の AI 出張手配を試す。"})
        store.upsert_card("closed", {**CARD, "recommendation": "ＡＩ出張手配は見送る。"})
        store.withdraw_card("closed")

        cards, _, _ = self.search("ai出張手配")

        self.assertEqual(list(cards), ["open", "closed"])
        self.assertTrue(cards["closed"]["partial"])
        self.assertNotIn("partial", cards["open"])

    def test_every_word_must_match_and_numbers_match_exactly(self) -> None:
        number = self.server.store.get_card("c1")["number"]
        self.assertEqual(list(self.search("公開範囲 社内")[0]), ["c1"])
        self.assertEqual(list(self.search("公開範囲 出張")[0]), [])
        self.assertEqual(list(self.search(f"#{number}")[0]), ["c1"])
        self.assertEqual(list(self.search(f"#{number}0")[0]), [])
        self.assertEqual(self.search("  "), ({}, [], []))

    def test_the_item_with_the_number_comes_before_items_that_only_mention_it(self) -> None:
        store = self.server.store
        number = store.get_card("c1")["number"]
        for name in ("mentions-1", "mentions-2"):
            store.upsert_card(name, {**CARD, "context": f"架空の件{number}を見る。", "priority": "high"})
        goal = self.call("PUT", "/api/goals/numbered", GOAL)[1]["goal"]["number"]
        self.call("PUT", "/api/goals/mentions", {**GOAL, "description": f"架空の件{goal}。", "deadline": "2026-12-01"})

        self.assertEqual(list(self.search(str(number))[0]), ["c1", "mentions-1", "mentions-2"])
        self.assertEqual(self.search(str(goal))[1], ["numbered", "mentions"])
        for query in (f"#{number}", f"＃{number}"):
            self.assertEqual(list(self.search(query)[0]), ["c1"])
        self.assertEqual(self.search(f"#{goal}")[1], ["numbered"])

        store.withdraw_card("c1")
        store.withdraw_card("mentions-2")
        self.assertEqual(list(self.search(str(number))[0]), ["mentions-1", "c1", "mentions-2"])

    def test_odd_sub_issues_and_the_added_other_option_do_not_break_or_widen_results(self) -> None:
        self.server.store.upsert_card("odd", {**CARD, "issues": [
            {"question": "誰に見せるか", "sub_issues": [None, 1, ["x"], {"title": "架空の宿", "detail": None}]}]})

        self.assertEqual(list(self.search("架空の宿")[0]), ["odd"])
        self.assertEqual(list(self.search("その他")[0]), [])
        self.assertEqual(list(self.search("none")[0]), [])

    def test_finds_goals_by_description_and_returns_the_goal_of_a_found_card(self) -> None:
        self.call("PUT", "/api/goals/by-text", {**GOAL, "description": "架空の出張手配を任せられる。"})
        self.call("PUT", "/api/goals/of-card", GOAL)
        self.call("POST", "/api/goals/of-card/cards", {"card_key": "c1"})

        _, matched, goals = self.search("出張手配")
        self.assertEqual((matched, goals), (["by-text"], ["by-text"]))

        _, matched, goals = self.search("公開範囲を選ぶ")
        self.assertEqual((matched, goals), ([], ["of-card"]))


if __name__ == "__main__":
    unittest.main()
