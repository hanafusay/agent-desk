from __future__ import annotations

import datetime as dt
import hashlib
import json
import re
from pathlib import Path
from typing import Any, NamedTuple
from urllib.parse import urlsplit

from app.goals import GoalStore
from app.schedules import Schedule, ScheduleState, local_minute, read_schedules
from app.store import CardStore

OVERDUE_GRACE = dt.timedelta(hours=1)
STATE_LABELS = {"done": "完了", "doing": "進行中", "scheduled": "予約済み", "stopped": "止まり", "planned": "予定"}
CARD_NOTES = {"open": "判断待ち", "decided": "判断済み。結果の報告待ち", "delivered": "判断済み。結果の報告待ち",
              "failed": "判断の返送に失敗"}

LOOPBACK_HOSTS = ("127.0.0.1", "localhost", "::1")
ISSUE_KEY = re.compile(r"^[A-Z][A-Z0-9_]*-\d+$")
GITHUB_PAGES = {"pull": "PR", "issues": "Issue"}
GOOGLE_FILES = {"spreadsheets": "スプレッドシート", "presentation": "スライド", "document": "ドキュメント"}
SITE_LABELS = (("slack.com", "Slack"), ("notion.so", "Notion"), ("notion.site", "Notion"), ("drive.google.com", "Google ドライブ"),
               ("figma.com", "Figma"), ("pages.dev", "共有ページ"))


class ScheduleView(NamedTuple):
    state: str
    note: str | None = None
    problem: str | None = None


SCHEDULE_VIEWS: dict[ScheduleState, ScheduleView] = {
    "waiting": ScheduleView("scheduled"),
    "unreadable": ScheduleView("scheduled", note="予約の今の状態を読めない"),
    "running": ScheduleView("doing", note="予約した作業が動いている"),
    "ran": ScheduleView("doing", note="予約は動いた。結果の報告待ち"),
    "failed": ScheduleView("stopped", problem="予約の実行に失敗した"),
    "off": ScheduleView("stopped", problem="予約が止められている"),
    "missed": ScheduleView("stopped", problem="予約が動かなかった"),
    "missing": ScheduleView("stopped", problem="予約が消えている"),
}


def _is_past(at: str, now: dt.datetime) -> bool:
    if len(at) == 10:
        return at < now.date().isoformat()
    return dt.datetime.fromisoformat(at) <= now - OVERDUE_GRACE


def _link_label(url: str) -> str:
    """リンク先の中身の名前。ホスト名では何が開くか分からないため。"""
    parts = urlsplit(url)
    host, path = parts.hostname or "", parts.path.strip("/").split("/")
    if host == "github.com" and len(path) >= 4 and path[2] in GITHUB_PAGES:
        return f"{GITHUB_PAGES[path[2]]} #{path[3]}"
    if host in LOOPBACK_HOSTS or host.endswith(".ts.net"):
        return f"判断ボード #{path[1]}" if path[0] == "items" and len(path) == 2 else "手元の画面" if path[0] else "判断ボード"
    if host.endswith(".atlassian.net"):
        return "Confluence" if path[0] == "wiki" else path[-1] if ISSUE_KEY.match(path[-1]) else "Jira"
    if host == "docs.google.com":
        return GOOGLE_FILES.get(path[0], "Google ドライブ")
    return next((label for suffix, label in SITE_LABELS if host == suffix or host.endswith(f".{suffix}")), host)


def _link(url: str) -> dict[str, str]:
    return {"label": _link_label(url), "url": url}


def _schedule_of(step: dict[str, Any], schedules: dict[str, Schedule | None] | None, now: dt.datetime) -> Schedule | None:
    if not step["schedule_id"]:
        return None
    if schedules is None:
        return Schedule("unreadable", step["schedule_at"])
    found = schedules.get(step["schedule_id"])
    if found:
        return found
    is_before_run = step["schedule_at"] > now.strftime("%Y-%m-%dT%H:%M")
    return Schedule("missing" if is_before_run else "ran", step["schedule_at"])


def _finding(kind: str, text: str, *, notify: bool = True, is_alert: bool = True) -> dict[str, Any]:
    return {"kind": kind, "text": text, "notify": notify, "is_alert": is_alert}


def _problem(step: dict[str, Any], at: str | None, schedule: Schedule | None, has_card: bool,
             now: dt.datetime) -> dict[str, Any] | None:
    today = now.date().isoformat()
    is_check_set = step["next_check"] is not None
    waits_for_check = is_check_set and step["next_check"] > today
    if schedule and (text := SCHEDULE_VIEWS[schedule.state].problem):
        text += f"（{schedule.error}）" if schedule.error else ""
        return _finding(f"schedule_{schedule.state}", text)
    if at and _is_past(at, now):
        has_run = schedule and schedule.state == "ran"
        return _finding("overdue", "予約は動いたが、結果の報告が無い" if has_run else "日時を過ぎたが、完了の報告が無い",
                        notify=not waits_for_check)
    if is_check_set and not waits_for_check:
        if step["next_check"] == today:
            return _finding("check_due", "今日確かめる", is_alert=False)
        return _finding("check_overdue", "確かめる日を過ぎた")
    if at and not (schedule or has_card or is_check_set):
        return _finding("uncovered", "予約もカードも付いていない")
    return None


def _state(step: dict[str, Any], schedule: Schedule | None, has_card: bool, problem: dict[str, Any] | None) -> str:
    if step["status"] == "stopped" or problem and problem["kind"] == "overdue":
        return "stopped"
    if schedule:
        return SCHEDULE_VIEWS[schedule.state].state
    return "doing" if has_card else step["status"]


def _notes(step: dict[str, Any], schedule: Schedule | None, card: dict[str, Any] | None, is_overdue: bool) -> list[str]:
    notes: list[str | None] = [step["note"]]
    if step["waiting_on"]:
        notes.append(f"{step['waiting_on']}の作業を待っている")
    if schedule and not is_overdue:
        notes.append(SCHEDULE_VIEWS[schedule.state].note)
    if card:
        notes.append(CARD_NOTES.get(card["state"], "カードは閉じた"))
    return [note for note in notes if note]


def _row(**fields: Any) -> dict[str, Any]:
    return {"step_id": None, "at": None, "next_check": None, "schedule_at": None, "notes": [], "problem": None,
            "links": [], "card": None, "needs_user": False, **fields, "state_label": STATE_LABELS[fields["state"]]}


def _card_ref(card: dict[str, Any]) -> dict[str, Any]:
    return {"key": card["key"], "number": card["number"]}


def _is_open_decision(card: dict[str, Any]) -> bool:
    return card["owner"] == "human" and card["state"] == "open"


def _step_row(step: dict[str, Any], card: dict[str, Any] | None, schedules: dict[str, Schedule | None] | None,
              now: dt.datetime) -> dict[str, Any]:
    common = {"step_id": step["id"], "title": step["title"], "links": [_link(url) for url in step["links"]],
              "card": _card_ref(card) if card else None}
    if step["status"] == "done":
        return _row(**common, state="done", at=step["done_at"], notes=[step["result"]])
    schedule = _schedule_of(step, schedules, now)
    at = step["at"] or (schedule.run_at if schedule else None)
    has_card = card is not None and card["state"] != "withdrawn"
    problem = _problem(step, at, schedule, has_card, now)
    return _row(**common, state=_state(step, schedule, has_card, problem), at=at, next_check=step["next_check"],
                schedule_at=schedule.run_at if schedule else None, problem=problem,
                needs_user=_is_open_decision(card) if card else bool(step["needs_user"]),
                notes=_notes(step, schedule, card, bool(problem) and problem["kind"] == "overdue"))


def _card_row(card: dict[str, Any]) -> dict[str, Any] | None:
    common = {"title": card["title"], "card": _card_ref(card)}
    is_decision = card["owner"] == "human"
    if card["state"] == "open":
        note = "判断待ち" if is_decision else f"{card['waiting_on']}の返事待ち" if card["waiting_on"] else card["next_action"]
        return _row(**common, state="doing", at=card["deadline"], notes=[note], needs_user=is_decision)
    if card["state"] == "failed":
        return _row(**common, state="stopped", at=card["deadline"], notes=[CARD_NOTES["failed"]])
    if card["state"] == "withdrawn":
        return None if is_decision else _row(**common, state="done", at=local_minute(card["updated_at"]))
    return _row(**common, state="done", at=local_minute(card["decided_at"]), notes=[f"判断: {card['decision_label']}"])


def _due(row: dict[str, Any]) -> str | None:
    return row["at"] or row["next_check"]


def _next_step(upcoming: list[dict[str, Any]], today: dt.date) -> dict[str, Any] | None:
    row = next((row for row in upcoming if row["step_id"] and _due(row)), None)
    if row is None:
        return None
    due, is_check = _due(row), row["at"] is None
    late_kind = "check_overdue" if is_check else "overdue"
    return {"at": due, "title": row["title"], "is_check": is_check,
            "is_late": bool(row["problem"] and row["problem"]["kind"] == late_kind),
            "days_left": (dt.date.fromisoformat(due[:10]) - today).days}


def _is_user_turn(row: dict[str, Any], today: str) -> bool:
    """利用者が今やる番か。先の日付の予定は、その日になるまで含めない。"""
    due = _due(row)
    return row["needs_user"] and (row["card"] is not None or row["state"] in ("doing", "stopped") or bool(due and due[:10] <= today))


def build_timeline(steps: list[dict[str, Any]], cards: list[dict[str, Any]],
                   schedules: dict[str, Schedule | None] | None, now: dt.datetime) -> dict[str, Any]:
    by_key = {card["key"]: card for card in cards}
    in_steps = {step["card_key"] for step in steps
                if step["status"] != "done" or by_key.get(step["card_key"], {}).get("state") not in ("open", "failed")}
    rows = [_step_row(step, by_key.get(step["card_key"]), schedules, now) for step in steps]
    rows += [row for card in cards if card["key"] not in in_steps and (row := _card_row(card))]
    today = now.date()
    rows = [{**row, "is_user_turn": _is_user_turn(row, today.isoformat())} for row in rows]
    upcoming = sorted((row for row in rows if row["state"] != "done"), key=lambda row: _due(row) or "9999")
    past = sorted((row for row in rows if row["state"] == "done"), key=lambda row: row["at"], reverse=True)
    pending = [row for row in upcoming if row["step_id"]]
    return {"upcoming": upcoming, "past": past, "next": _next_step(upcoming, today),
            "is_every_step_dated": bool(pending) and all(_due(row) for row in pending)}


def _blocked_label(row: dict[str, Any], today: str) -> str | None:
    """一覧で先に見せる理由。予約もカードも無いだけの工程は、担当が直すものなので含めない。"""
    kind = row["problem"]["kind"] if row["problem"] and row["problem"]["is_alert"] else None
    if kind in ("overdue", "check_overdue"):
        return "遅れ"
    if kind and kind != "uncovered":
        return "止まり"
    is_waiting = row["next_check"] is not None and row["next_check"] > today
    return "止まり" if row["state"] == "stopped" and not is_waiting else None


def summarize(timeline: dict[str, Any], today: str) -> dict[str, Any]:
    """一覧の1行に出す分だけにする。"""
    problems = [row["problem"] for row in timeline["upcoming"] if row["problem"]]
    alert_count = sum(problem["is_alert"] for problem in problems)
    steps = [row for row in [*reversed(timeline["past"]), *timeline["upcoming"]] if row["step_id"]]
    turns = [row["title"] for row in timeline["upcoming"] if row["is_user_turn"]]
    blocked = [{"label": label, "title": row["title"]} for row in timeline["upcoming"] if (label := _blocked_label(row, today))]
    doing = [{"title": row["title"]} for row in steps if row["state"] == "doing"]
    return {"next": timeline["next"], "digest": hashlib.sha256(json.dumps(timeline, sort_keys=True).encode()).hexdigest(),
            "problem_count": alert_count, "check_today_count": len(problems) - alert_count,
            "track": [{"state": row["state"], "needs_user": row["needs_user"]} for row in steps],
            "user_turn": {"title": turns[0], "count": len(turns)} if turns else None,
            "blocked": blocked[0] if blocked else None, "doing": doing[0] if doing else None}


def _without_alerts(timeline: dict[str, Any]) -> dict[str, Any]:
    return {**timeline, "upcoming": [{**row, "problem": None} for row in timeline["upcoming"]], "next": None}


def attach_timelines(goals: list[dict[str, Any]], goal_store: GoalStore, cards: CardStore,
                     t3_state_db: Path) -> list[dict[str, Any]]:
    steps = goal_store.steps_of([goal["key"] for goal in goals])
    if not steps:
        return goals
    pending = [step for of_goal in steps.values() for step in of_goal if step["schedule_id"] and step["status"] != "done"]
    schedules = read_schedules(t3_state_db, {step["schedule_id"] for step in pending})
    moved = {step["schedule_id"]: found.run_at for step in pending
             if schedules and (found := schedules.get(step["schedule_id"])) and found.run_at != step["schedule_at"]}
    if moved:
        goal_store.remember_schedule_times(moved)
    found_cards = cards.get_cards({key for goal in goals if goal["key"] in steps for key in goal["card_keys"]})
    now = dt.datetime.now()
    result = []
    for goal in goals:
        if goal["key"] not in steps:
            result.append(goal)
            continue
        linked = [found_cards[key] for key in goal["card_keys"] if key in found_cards]
        timeline = build_timeline(steps[goal["key"]], linked, schedules, now)
        if goal["status"] != "active":
            timeline = _without_alerts(timeline)
        if goal.get("partial"):
            timeline = summarize(timeline, now.date().isoformat())
        result.append({**goal, "timeline": timeline})
    return result
