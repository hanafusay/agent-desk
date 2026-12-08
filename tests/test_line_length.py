from __future__ import annotations

import unittest

from app.store import ValidationError, line_width, validate_card_payload

REPLY_TO = {"kind": "file", "path": "/tmp/decision-inbox-test-reply.json"}


def decision_card(**overrides):
    base = {
        "project": "架空プロダクトA",
        "context": "架空プロダクトAの再開日を決める。",
        "recommendation": "12/10に再開する。",
        "issues": [{"question": "再開日をいつにするか"}],
        "options": [{"id": "approve", "label": "推奨どおり", "effect": "12/10に再開する"}],
        "reply_to": REPLY_TO,
        "created_by": "orchestrator-mock",
    }
    base.update(overrides)
    return base


class LineWidthTest(unittest.TestCase):
    def errors_of(self, payload) -> list[str]:
        with self.assertRaises(ValidationError) as ctx:
            validate_card_payload("line-test", payload)
        return ctx.exception.details

    def test_full_width_is_one_and_half_width_is_half(self) -> None:
        self.assertEqual(line_width("あ"), 1)
        self.assertEqual(line_width("a"), 0.5)
        self.assertEqual(line_width(" "), 0.5)
        self.assertEqual(line_width("PR #39843 を直す"), 8)

    def test_line_of_exactly_80_is_accepted(self) -> None:
        validate_card_payload("line-test", decision_card(context="あ" * 79 + "ab"))

    def test_line_over_80_in_context_is_rejected_with_line_number(self) -> None:
        context = "一行目は短い。\n" + "あ" * 80 + "a"
        details = self.errors_of(decision_card(context=context))
        self.assertEqual(len(details), 1)
        self.assertIn("context の2行目", details[0])
        self.assertIn("80.5字", details[0])

    def test_half_width_text_counts_half(self) -> None:
        validate_card_payload("line-test", decision_card(context="a" * 160))
        details = self.errors_of(decision_card(context="a" * 161))
        self.assertIn("context の1行目", details[0])

    def test_url_only_line_is_not_counted(self) -> None:
        url = "https://example.com/" + "x" * 300
        validate_card_payload("line-test", decision_card(context=f"資料は次のとおり。\n{url}\n- {url}"))

    def test_url_inside_long_sentence_is_counted(self) -> None:
        url = "https://example.com/" + "x" * 300
        details = self.errors_of(decision_card(context=f"資料は {url} にある。"))
        self.assertIn("context の1行目", details[0])

    def test_recommendation_is_checked(self) -> None:
        details = self.errors_of(decision_card(recommendation="い" * 81))
        self.assertIn("recommendation の1行目", details[0])

    def test_issue_recommendation_and_sub_issue_detail_are_checked(self) -> None:
        issues = [
            {
                "question": "再開日をいつにするか",
                "recommendation": "う" * 81,
                "sub_issues": [
                    "文字列のサブ論点は対象外",
                    {"title": "検証", "detail": "短い"},
                    {"title": "周知", "detail": "え" * 81},
                ],
            }
        ]
        details = self.errors_of(decision_card(issues=issues))
        self.assertEqual(len(details), 2)
        self.assertIn("issues[0].recommendation の1行目", details[0])
        self.assertIn("issues[0].sub_issues[2].detail の1行目", details[1])


if __name__ == "__main__":
    unittest.main()
