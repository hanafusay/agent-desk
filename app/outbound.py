from __future__ import annotations

from typing import Callable, TypedDict


class Item(TypedDict):
    channel: str
    to: str
    body: str


class Edit(Item):
    index: int | None
    status: str
    base_body: str
    draft_body: str
    edited_at: str


STATUS_APPLIED = "applied"
STATUS_SUPERSEDED = "superseded"
STATUS_REMOVED = "removed"


def apply_edit(outbound: list[Item], edits: list[Edit], index: int, body: str, at: str) -> tuple[list[Item], list[Edit]]:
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


def _same_destination(a: Item, b: Item) -> bool:
    return (a["channel"], a["to"]) == (b["channel"], b["to"])


def _untouched_indexes(drafts: list[Item], edits: list[Edit], previous_outbound: list[Item]) -> set[int]:
    edited = {e["index"] for e in edits}
    found: set[int] = set()
    for p, item in enumerate(previous_outbound):
        same = [i for i, draft in enumerate(drafts) if draft == item and i not in found]
        if p not in edited and same:
            found.add(p if p in same else same[0])
    return found


def _draft_indexes_by_edit(drafts: list[Item], edits: list[Edit], previous_outbound: list[Item]) -> dict[int, int]:
    rules: tuple[Callable[[int, Edit], bool], ...] = (
        lambda i, e: i == e["index"] and drafts[i]["body"] in (e["base_body"], e["draft_body"], e["body"]),
        lambda i, e: drafts[i]["body"] == e["base_body"],
        lambda i, e: drafts[i]["body"] == e["body"],
        lambda i, e: i == e["index"],
        lambda i, e: True,
    )
    free = set(range(len(drafts))) - _untouched_indexes(drafts, edits, previous_outbound)
    draft_index_by_edit: dict[int, int] = {}
    for rule in rules:
        for n, edit in enumerate(edits):
            if n in draft_index_by_edit:
                continue
            index = next((i for i in sorted(free) if _same_destination(drafts[i], edit) and rule(i, edit)), None)
            if index is not None:
                draft_index_by_edit[n] = index
                free.remove(index)
    return draft_index_by_edit


def carry_edits(drafts: list[Item], edits: list[Edit], previous_outbound: list[Item]) -> tuple[list[Item], list[Edit]]:
    draft_index_by_edit = _draft_indexes_by_edit(drafts, edits, previous_outbound)
    outbound = [dict(item) for item in drafts]
    carried = []
    for n, edit in enumerate(edits):
        if n not in draft_index_by_edit:
            carried.append({**edit, "index": None, "status": STATUS_REMOVED})
            continue
        index = draft_index_by_edit[n]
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
    return sorted(
        (e for e in edits if e["status"] == STATUS_APPLIED and e["body"] != e["draft_body"]), key=lambda e: e["index"]
    )
