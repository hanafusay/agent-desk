"""外部送信案（outbound）の本文を、判断する人が書き直した記録。

カードの outbound には、常に「今の本文」を入れる。書き直した記録は1件ずつ別に持つ。

- base_body: 書き直す前に担当が登録していた本文
- draft_body: 担当が今登録している本文
- body: 判断する人が書いた本文
- index: 今の outbound の何件目か。担当がその宛先の送信案を外したら None
- status: STATUS_* のどれか。STATUS_APPLIED 以外が残る間は、カードを判断できない
"""

from __future__ import annotations

from typing import Any, Callable

Item = dict[str, str]
Edit = dict[str, Any]

STATUS_APPLIED = "applied"
STATUS_SUPERSEDED = "superseded"
STATUS_REMOVED = "removed"


def apply_edit(outbound: list[Item], edits: list[Edit], index: int, body: str, at: str) -> tuple[list[Item], list[Edit]]:
    """index 件目の本文を body にする。担当が登録した本文と同じなら、書き直しの記録を消す。"""
    item = outbound[index]
    current = next((e for e in edits if e["index"] == index), None)
    draft = current["draft_body"] if current else item["body"]
    kept = [e for e in edits if e is not current]
    if body != draft:
        kept.append({
            "channel": item["channel"], "to": item["to"], "index": index, "status": STATUS_APPLIED,
            "base_body": draft, "draft_body": draft, "body": body, "edited_at": at,
        })
    return [{**it, "body": body} if i == index else it for i, it in enumerate(outbound)], kept


def _same_destination(a: dict[str, Any], b: dict[str, Any]) -> bool:
    return (a["channel"], a["to"]) == (b["channel"], b["to"])


def _untouched_indexes(drafts: list[Item], edits: list[Edit], previous: list[Item]) -> set[int]:
    """書き直していない送信案が、同じ本文のまま drafts に残っている場所。"""
    edited = {e["index"] for e in edits}
    found: set[int] = set()
    for p, item in enumerate(previous):
        same = [i for i, draft in enumerate(drafts) if draft == item and i not in found]
        if p not in edited and same:
            found.add(p if p in same else same[0])
    return found


def _match_indexes(drafts: list[Item], edits: list[Edit], previous: list[Item]) -> dict[int, int]:
    """edits の何件目が drafts の何件目に当たるか。宛先が違うものは対応させない。"""
    rules: tuple[Callable[[int, Edit], bool], ...] = (
        lambda i, e: i == e["index"] and drafts[i]["body"] in (e["base_body"], e["draft_body"], e["body"]),
        lambda i, e: drafts[i]["body"] == e["base_body"],
        lambda i, e: drafts[i]["body"] == e["body"],
        lambda i, e: i == e["index"],
        lambda i, e: True,
    )
    free = set(range(len(drafts))) - _untouched_indexes(drafts, edits, previous)
    matched: dict[int, int] = {}
    for rule in rules:
        for n, edit in enumerate(edits):
            if n in matched:
                continue
            index = next((i for i in sorted(free) if _same_destination(drafts[i], edit) and rule(i, edit)), None)
            if index is not None:
                matched[n] = index
                free.remove(index)
    return matched


def carry_edits(drafts: list[Item], edits: list[Edit], previous: list[Item]) -> tuple[list[Item], list[Edit]]:
    """担当が登録し直した送信案へ、書き直しを引き継ぐ。previous は、登録し直す前の outbound。

    担当の本文が書き直す前と同じか、書き直した本文と同じなら、書き直した本文を使い続ける。
    違う本文なら担当の本文を入れ、どちらを使うかを判断する人に選んでもらう。
    """
    matched = _match_indexes(drafts, edits, previous)
    outbound = [dict(item) for item in drafts]
    carried = []
    for n, edit in enumerate(edits):
        if n not in matched:
            carried.append({**edit, "index": None, "status": STATUS_REMOVED})
            continue
        index = matched[n]
        draft = drafts[index]["body"]
        status = STATUS_SUPERSEDED
        if draft in (edit["base_body"], edit["body"]):
            outbound[index]["body"] = edit["body"]
            status = STATUS_APPLIED
        carried.append({**edit, "index": index, "draft_body": draft, "status": status})
    return outbound, carried


def has_unresolved(edits: list[Edit]) -> bool:
    return any(e["status"] != STATUS_APPLIED for e in edits)


def rewritten(edits: list[Edit]) -> list[Edit]:
    """担当が登録した本文と違う本文を使うもの。"""
    return sorted(
        (e for e in edits if e["status"] == STATUS_APPLIED and e["body"] != e["draft_body"]), key=lambda e: e["index"]
    )
