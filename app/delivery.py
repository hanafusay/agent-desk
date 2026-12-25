from __future__ import annotations

import json
import os
import subprocess
import threading
from pathlib import Path
from typing import Any, Callable

from app.goals import GoalStore
from app.outbound import rewritten
from app.store import CardStore, local_now, parse_iso

DEFAULT_T3_BIN = "t3"
DEFAULT_ISSUE_LABEL = "Issue"


def format_reply_message(card: dict[str, Any]) -> str:
    lines = [
        f"[decision-inbox] key={card['key']}",
        f"判断: {card['decision_label']}（option={card['decision_option']}）",
    ]
    if card.get("decision_note"):
        lines.append(f"補足: {card['decision_note']}")
    lines.extend(f"添付画像: {a['path']}" for a in card["decision_attachments"])
    if card.get("outbound_hash"):
        lines.append(f"承認文案ハッシュ: {card['outbound_hash']}")
    lines.extend(_rewritten_outbound_lines(card))
    return "\n".join(lines) + "\n"


def _rewritten_outbound_lines(card: dict[str, Any]) -> list[str]:
    edits = rewritten(card["outbound_edits"])
    if not edits:
        return []
    total = len(card["outbound"])
    lines = [
        f"外部送信案の編集: 判断した人が、{total}件中{len(edits)}件の本文を書き直した。"
        "登録したときの本文は使わない。送るときは、次の全文を1文字も変えずに使う。"
    ]
    for edit in edits:
        name = f"{edit['index'] + 1}件目"
        lines += [
            f"--- {name}の編集後の全文（{edit['channel']} / 宛先: {edit['to']}）ここから ---",
            edit["body"],
            f"--- {name}の編集後の全文 ここまで ---",
        ]
    return lines


def format_goal_close_message(goal: dict[str, Any]) -> str:
    req = goal["close_request"]
    return (f"[decision-inbox] goal={goal['key']}\n"
            f"ゴールを閉じる依頼: {req['label']}（option={req['option']}）\n")


def _goal_timer_key(key: str) -> str:
    # タイマーはカードと同じ辞書で持つので、カードのキーと重ならないよう接頭辞を付ける
    return f"goal::{key}"


def _skip(*_args: Any) -> None:
    return None


class DeliveryService:
    def __init__(
        self,
        store: CardStore,
        *,
        grace_seconds: float | None = None,
        delivery_mode: str | None = None,
        t3_bin: str | None = None,
        issue_hook: str | None = None,
        issue_label: str | None = None,
        t3_sender: Callable[[str, str], None] | None = None,
        issue_updater: Callable[[str], None] | None = None,
        goals: GoalStore | None = None,
    ) -> None:
        self.store = store
        self.goals = goals or GoalStore(store.db_path)
        self.grace_seconds = (
            grace_seconds
            if grace_seconds is not None
            else float(os.environ.get("DECISION_INBOX_GRACE_SECONDS", "5.0"))
        )
        self.delivery_mode = (
            delivery_mode or os.environ.get("DECISION_INBOX_DELIVERY_MODE", "live")
        ).strip().lower()
        self.t3_bin = t3_bin or os.environ.get("T3_BIN", DEFAULT_T3_BIN)
        self.issue_hook = issue_hook or os.environ.get("DECISION_INBOX_ISSUE_HOOK") or None
        self.issue_label = issue_label or os.environ.get("DECISION_INBOX_ISSUE_LABEL") or DEFAULT_ISSUE_LABEL
        self.dry_run = self.delivery_mode in ("dry-run", "mock")
        self._t3_sender = t3_sender or (_skip if self.dry_run else self._run_t3)
        hook_updater = (_skip if self.dry_run else self._run_issue_hook) if self.issue_hook else None
        self._issue_updater = issue_updater or hook_updater
        self._timers: dict[str, threading.Timer] = {}
        self._lock = threading.Lock()

    def schedule_delivery(self, key: str, delay_seconds: float | None = None) -> None:
        self._schedule(key, self.deliver_now, delay_seconds)

    def schedule_goal_close(self, key: str, delay_seconds: float | None = None) -> None:
        self._schedule(_goal_timer_key(key), lambda _k: self.deliver_goal_close_now(key), delay_seconds)

    def cancel_goal_close(self, key: str) -> None:
        self.cancel_scheduled(_goal_timer_key(key))

    def _schedule(self, timer_key: str, deliver: Callable[[str], Any], delay_seconds: float | None) -> None:
        delay = self.grace_seconds if delay_seconds is None else max(0.0, delay_seconds)
        with self._lock:
            old = self._timers.pop(timer_key, None)
            if old is not None:
                old.cancel()
            timer = threading.Timer(delay, self._run_delivery_timer, args=(timer_key, deliver))
            timer.daemon = True
            self._timers[timer_key] = timer
            timer.start()

    def cancel_scheduled(self, key: str) -> None:
        with self._lock:
            old = self._timers.pop(key, None)
            if old is not None:
                old.cancel()

    def shutdown(self) -> None:
        with self._lock:
            for timer in self._timers.values():
                timer.cancel()
            self._timers.clear()

    def recover_pending(self) -> int:
        pending = self.store.list_cards(states=["decided"])
        now = local_now()
        count = 0
        for card in pending:
            if card["delivering"]:
                self.store.mark_failed(card["key"], "サーバー再起動により返送が中断されました。再送してください")
                continue
            delay = 0.0
            if card.get("grace_until"):
                remaining = (parse_iso(card["grace_until"]) - now).total_seconds()
                delay = max(0.0, remaining)
            self.schedule_delivery(card["key"], delay_seconds=delay)
            count += 1
        for goal in self.goals.pending_closes():
            req = goal["close_request"]
            if req["delivering"]:
                self.goals.mark_close_failed(goal["key"], "サーバー再起動により送信が中断されました。再送してください")
                continue
            remaining = (parse_iso(req["grace_until"]) - now).total_seconds() if req["grace_until"] else 0.0
            self.schedule_goal_close(goal["key"], delay_seconds=max(0.0, remaining))
            count += 1
        return count

    def _run_delivery_timer(self, timer_key: str, deliver: Callable[[str], Any]) -> None:
        with self._lock:
            self._timers.pop(timer_key, None)
        deliver(timer_key)

    def deliver_goal_close_now(self, key: str) -> dict[str, Any] | None:
        goal = self.goals.claim_close(key)
        if goal is None:
            return None
        message = format_goal_close_message(goal)
        req = goal["close_request"]
        try:
            self._send(goal["reply_to"], message,
                       {"goal": key, "option": req["option"], "label": req["label"], "message": message})
        except Exception as exc:
            return self.goals.mark_close_failed(key, f"送信失敗: {exc}")
        return self.goals.mark_close_delivered(key)

    def deliver_now(self, key: str) -> dict[str, Any] | None:
        card = self.store.claim_for_delivery(key)
        if card is None:
            return None

        message = format_reply_message(card)

        if not card.get("reply_delivered"):
            try:
                self._send_reply(card, message)
                self.store.mark_reply_delivered(key)
            except Exception as exc:
                return self.store.mark_failed(key, f"返送失敗: {exc}")

        issue_id = card.get("issue_id")
        if not issue_id or self._issue_updater is None:
            return self.store.mark_delivered(key, issue_sync_status="skipped")
        try:
            self._issue_updater(issue_id)
            return self.store.mark_delivered(key, issue_sync_status="ok")
        except Exception as exc:
            return self.store.mark_failed(
                key,
                f"返送済み・{self.issue_label}の更新に失敗（再送すると更新だけを再実行します）: {exc}",
                issue_sync_status="failed",
            )

    def _send_reply(self, card: dict[str, Any], message: str) -> None:
        self._send(card["reply_to"], message, {
            "key": card["key"],
            "option": card["decision_option"],
            "label": card["decision_label"],
            "note": card.get("decision_note", ""),
            "attachments": [a["path"] for a in card["decision_attachments"]],
            "outbound_hash": card.get("outbound_hash"),
            "outbound": card["outbound"],
            "outbound_edited": bool(rewritten(card["outbound_edits"])),
            "message": message,
        })

    def _send(self, reply_to: dict[str, Any], message: str, file_payload: dict[str, Any]) -> None:
        kind = reply_to["kind"]

        if kind == "t3":
            self._t3_sender(reply_to["thread_id"], message)
            return

        if kind == "file":
            out_path = Path(reply_to["path"]).expanduser()
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(json.dumps(file_payload, ensure_ascii=False, indent=2), encoding="utf-8")
            return

        if kind == "tmux":
            if self.dry_run:
                return
            raise RuntimeError("tmux への返送は未実装です（reply_to.kind='t3' または 'file' を使用してください）")

        raise RuntimeError(f"未知の reply_to.kind: {kind}")

    def _run_t3(self, thread_id: str, message: str) -> None:
        proc = subprocess.run(
            [self.t3_bin, "thread", "send", thread_id, "-"],
            input=message,
            text=True,
            capture_output=True,
            timeout=30,
            check=False,
        )
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or f"exit={proc.returncode}").strip()
            raise RuntimeError(f"t3 thread send failed: {detail}")

    def _run_issue_hook(self, issue_id: str) -> None:
        proc = subprocess.run(
            [self.issue_hook, issue_id],
            text=True,
            capture_output=True,
            timeout=30,
            check=False,
        )
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or f"exit={proc.returncode}").strip()
            raise RuntimeError(f"issue hook failed: {detail}")
