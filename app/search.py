"""判断ボードの検索。言葉・番号・プロジェクトで、対応中と閉じたものをまとめて探す。"""

from __future__ import annotations

import unicodedata
from typing import Any

from app.goals import GOAL_STATUSES, GoalStore
from app.projects import Projects
from app.store import ACTIVE_STATES, OTHER_OPTION_ID, CardStore, ValidationError

CARD_TEXT_FIELDS = ("title", "project", "context", "recommendation", "next_action", "decision_note")
SEARCHED_SUB_ISSUE_FIELDS = ("title", "label", "question", "detail", "recommendation")


def _normalize(text: str) -> str:
    # 全角と半角、大文字と小文字、語の間の空白の違いでは外さない
    return "".join(unicodedata.normalize("NFKC", text).casefold().split())


def _matches(terms: list[str], number: int | None, texts: list[str | None]) -> bool:
    haystack = "\n".join(_normalize(t) for t in texts if isinstance(t, str))
    # 「#12」は番号だけを探す。本文に含まれるかで見ると「#120」にも当たるため
    return all(term[1:] == str(number) if term[:1] == "#" and term[1:].isdigit()
               else term in haystack or term == str(number) for term in terms)


def _card_texts(card: dict[str, Any]) -> list[str | None]:
    texts = [card[name] for name in CARD_TEXT_FIELDS]
    for issue in card["issues"]:
        texts += [issue.get("question"), issue.get("recommendation")]
        for sub in issue.get("sub_issues") or []:
            texts += [sub.get(name) for name in SEARCHED_SUB_ISSUE_FIELDS] if isinstance(sub, dict) else [sub]
    # 「その他」はすべての判断カードに足すので、探す対象にすると全件が当たる
    texts += [option.get(name) for option in card["options"] if option["id"] != OTHER_OPTION_ID
              for name in ("label", "effect")]
    texts += [item.get("body") for item in card["outbound"] or []]
    return texts


def _keys_in_project(name: str, projects: Projects, all_goals: list[dict[str, Any]],
                     threads: dict[str, str | None]) -> tuple[set[str], set[str]]:
    by_goal = {g["key"]: projects.of_goal(g) for g in all_goals}
    by_linked_card = {key: by_goal[g["key"]] for g in all_goals for key in g["card_keys"]}
    return ({key for key, thread in threads.items() if projects.of_card(thread, by_linked_card.get(key)) == name},
            {key for key, project in by_goal.items() if project == name})


def search_board(store: CardStore, goals: GoalStore, projects: Projects, query: str, project: str = "") -> dict[str, Any]:
    """空白で区切った語をすべて含み、project を指定したときはそのプロジェクトに属するカードとゴールを返す。

    cards は対応中のものを全文で先に、閉じたものを一覧に出す分だけで後に並べる。
    対応中と閉じたもののそれぞれで、番号が一致したものを、本文に同じ数字があるだけのものより先に並べる。
    goals には、当たったカードが属するゴールも入れる。当たったゴールの key は matched_goal_keys。
    """
    if project and project not in projects.names:
        raise ValidationError([f"プロジェクト {project} は登録されていません"])
    terms = [t for t in map(_normalize, query.split()) if t]
    if not terms and not project:
        return {"cards": [], "goals": [], "matched_goal_keys": [], "projects": projects.names}

    all_goals = goals.list()
    goal_keys = {g["key"] for g in all_goals if _matches(terms, g["number"], [g["title"], g["description"]])}
    # 言葉が無ければ、重い閉じたカードの本文は読まない
    full_cards = store.list_cards(None if terms else list(ACTIVE_STATES))
    active = [c for c in full_cards if c["state"] in ACTIVE_STATES]
    active_keys = {c["key"] for c in active}
    # 2回の読み出しの間に閉じたカードを2重に出さない
    closed = [c for c in store.list_closed_summaries() if c["key"] not in active_keys]
    card_keys = ({c["key"] for c in full_cards if _matches(terms, c["number"], _card_texts(c))} if terms
                 else {c["key"] for c in (*active, *closed)})
    if project:
        cards_in, goals_in = _keys_in_project(project, projects, all_goals, store.reply_threads())
        card_keys &= cards_in
        goal_keys &= goals_in

    numbers = {t.removeprefix("#") for t in terms}

    def number_first(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return sorted(items, key=lambda item: str(item["number"]) not in numbers)

    cards = [c for group in (active, closed) for c in number_first([c for c in group if c["key"] in card_keys])]
    summaries = number_first([g for g in goals.list_summaries(GOAL_STATUSES, ())
                              if g["key"] in goal_keys or card_keys.intersection(g["card_keys"])])
    return {"cards": cards, "goals": summaries, "projects": projects.names,
            "matched_goal_keys": [g["key"] for g in summaries if g["key"] in goal_keys]}
