from __future__ import annotations

import contextlib
import datetime as dt
import hashlib
import json
import os
import sqlite3
import re
import threading
import time
import unicodedata
from pathlib import Path
from typing import Any, Iterable, Iterator, Sequence

from app.blobs import attachment_size_errors, sniff_media, write_blob
from app.numbers import allocate_item_number, init_item_numbers
from app.outbound import STATUS_REMOVED, Edit, Item, apply_edit, carry_edits, has_unresolved

VALID_STATES = ("open", "decided", "delivered", "failed", "snoozed", "withdrawn")
ACTIVE_STATES = ("open", "decided", "failed")
# 返答済みタブ（返送済み・取り下げ）の並び。回答した時刻だけを見る
ANSWERED_STATES = frozenset({"delivered", "withdrawn"})
VALID_PRIORITIES = ("high", "normal")
VALID_REPLY_KINDS = ("t3", "tmux", "file")
VALID_OWNERS = ("human", "agent", "external")
DECISION_OWNER = "human"

DEFAULT_DB_PATH = Path.home() / ".local" / "state" / "decision-inbox" / "decision_inbox.sqlite3"

MAX_MEDIA_PER_CARD = 10
MAX_MEDIA_BYTES = 200 * 1024 * 1024
MEDIA_ID = re.compile(r"^[0-9a-f]{64}$")
ATTACHMENT_RETENTION_SECONDS = 7 * 24 * 3600

MAX_LINE_WIDTH = 80
_URL_ONLY_LINE = re.compile(r"^(?:[-*・]\s*)?<?https?://\S+>?$")

# ボードから押して開けるリンクは http(s) だけ。ローカルのパスは判断する人の端末から開けない
_OPENABLE_URL = re.compile(r"^https?://", re.IGNORECASE)
_LOCAL_PATH = re.compile(r"(?i:file://)|(?<![A-Za-z0-9_.%:/-])/(?:Users|private|tmp)/")
UNOPENABLE_HINT = (
    "判断する人がボードから開けません。"
    "画面は media（画像）に、確かめ方はコマンドを本文に書き、"
    "資料は社内限定の共有ページなど https の URL にしてください"
)

OTHER_OPTION_ID = "__other__"
OTHER_OPTION = {
    "id": OTHER_OPTION_ID,
    "label": "その他（補足に書く）",
    "effect": "選択肢にない判断を補足に書いて返す",
}


class ValidationError(Exception):
    def __init__(self, details: list[str]) -> None:
        super().__init__("; ".join(details))
        self.details = details


class NotFoundError(Exception):
    pass


class ConflictError(Exception):
    pass


def local_now() -> dt.datetime:
    return dt.datetime.now().astimezone()


def now_iso() -> str:
    return local_now().isoformat(timespec="milliseconds")


def answered_at(card: dict[str, Any]) -> str:
    """返答済みタブの並び時刻。回答があればその時刻、取り下げは閉じた時刻。"""
    return card.get("decided_at") or card.get("updated_at") or ""


def parse_iso(value: str) -> dt.datetime:
    return dt.datetime.fromisoformat(value)


def compute_outbound_hash(outbound: list[dict[str, Any]]) -> str | None:
    if not outbound:
        return None
    canonical = json.dumps(outbound, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _non_empty_str(value: Any) -> str | None:
    if isinstance(value, str):
        trimmed = value.strip()
        if trimmed:
            return trimmed
    return None


def line_width(text: str) -> float:
    """全角を1字、半角英数字・半角記号・半角スペースを0.5字として数える。"""
    return sum(0.5 if unicodedata.east_asian_width(ch) in ("Na", "H") else 1.0 for ch in text)


def long_line_errors(field: str, text: Any) -> list[str]:
    if not isinstance(text, str):
        return []
    errors: list[str] = []
    for lineno, line in enumerate(text.splitlines(), start=1):
        stripped = line.strip()
        if _URL_ONLY_LINE.match(stripped):
            continue
        width = line_width(stripped)
        if width > MAX_LINE_WIDTH:
            head = stripped[:20]
            errors.append(
                f"{field} の{lineno}行目が長すぎます（{width:g}字、上限{MAX_LINE_WIDTH}字）。"
                f"1文ごとに改行し、日付や項目が並ぶときは1件1行にしてください: 「{head}…」"
            )
    return errors


def _parse_media_payload(raw: Any, errors: list[str]) -> list[dict[str, str]]:
    """media[] を {path} か {id} と caption の組にする。ファイルの中身は CardStore が取り込むときに確かめる。"""
    if raw is None or raw == []:
        return []
    if not isinstance(raw, list):
        errors.append("media は配列で指定してください")
        return []
    if len(raw) > MAX_MEDIA_PER_CARD:
        errors.append(f"media は{MAX_MEDIA_PER_CARD}件までにしてください")
        return []
    items: list[dict[str, str]] = []
    for idx, item in enumerate(raw):
        if isinstance(item, str):
            item = {"path": item}
        if not isinstance(item, dict):
            errors.append(f"media[{idx}] はファイルのパスか {{path, caption?}} で指定してください")
            continue
        path = _non_empty_str(item.get("path"))
        media_id = _non_empty_str(item.get("id"))
        caption = item.get("caption") or ""
        if not isinstance(caption, str):
            errors.append(f"media[{idx}].caption は文字列で指定してください")
            continue
        errors.extend(long_line_errors(f"media[{idx}].caption", caption))
        if path:
            if not os.path.isabs(path):
                errors.append(f"media[{idx}].path は絶対パスで指定してください: {path}")
                continue
            items.append({"path": path, "caption": caption.strip()})
        elif media_id and MEDIA_ID.match(media_id):
            items.append({"id": media_id, "caption": caption.strip()})
        else:
            errors.append(f"media[{idx}] は path（ローカルのファイル）か、登録済みの id で指定してください")
    return items


def _local_path_errors(field: str, value: Any) -> list[str]:
    if isinstance(value, str):
        found = _LOCAL_PATH.search(value)
        if found:
            return [f"{field} にローカルのパス（{found.group(0)}…）があります。{UNOPENABLE_HINT}"]
        return []
    if isinstance(value, list):
        return [e for idx, item in enumerate(value) for e in _local_path_errors(f"{field}[{idx}]", item)]
    if isinstance(value, dict):
        return [e for k, item in value.items() for e in _local_path_errors(f"{field}.{k}", item)]
    return []


def _derive_title(context: str) -> str:
    first_line = context.strip().splitlines()[0]
    for sep in ("。", ".", "\n"):
        if sep in first_line:
            candidate = first_line.split(sep, 1)[0].strip()
            if candidate:
                first_line = candidate
                break
    return first_line[:60]


def parse_reply_to(raw_reply: Any, errors: list[str]) -> dict[str, str]:
    """判断の返送先を検証する。カードとゴールで同じ形を使う。"""
    reply_to: dict[str, str] = {}
    if not isinstance(raw_reply, dict):
        errors.append("reply_to（返送先）はオブジェクトで指定してください")
    else:
        kind = _non_empty_str(raw_reply.get("kind"))
        if kind not in VALID_REPLY_KINDS:
            errors.append(f"reply_to.kind は {', '.join(VALID_REPLY_KINDS)} のいずれかで指定してください")
        elif kind == "t3":
            thread_id = _non_empty_str(raw_reply.get("thread_id"))
            if not thread_id:
                errors.append("reply_to.thread_id は必須です（kind='t3'）")
            else:
                reply_to = {"kind": "t3", "thread_id": thread_id}
        elif kind == "tmux":
            target = _non_empty_str(raw_reply.get("target"))
            if not target:
                errors.append("reply_to.target は必須です（kind='tmux'）")
            else:
                reply_to = {"kind": "tmux", "target": target}
        elif kind == "file":
            path = _non_empty_str(raw_reply.get("path"))
            if not path:
                errors.append("reply_to.path は必須です（kind='file'）")
            else:
                reply_to = {"kind": "file", "path": path}
    return reply_to


def validate_card_payload(key: str, payload: Any) -> dict[str, Any]:
    errors: list[str] = []

    norm_key = _non_empty_str(key)
    if not norm_key:
        errors.append("key は空にできません")
    elif len(norm_key) > 200:
        errors.append("key は200文字以内で指定してください")

    if not isinstance(payload, dict):
        raise ValidationError(["リクエスト本文は JSON オブジェクトで指定してください"])

    project = _non_empty_str(payload.get("project"))
    if not project:
        errors.append("project（プロダクト・案件名）は必須です")

    context = _non_empty_str(payload.get("context"))
    if not context:
        errors.append("context（何の話か）は必須です")

    recommendation = _non_empty_str(payload.get("recommendation"))
    if not recommendation:
        errors.append("recommendation（結論・推奨）は必須です")

    errors.extend(long_line_errors("context", context))
    errors.extend(long_line_errors("recommendation", recommendation))
    for field in ("context", "recommendation", "issues", "options"):
        errors.extend(_local_path_errors(field, payload.get(field)))

    created_by = _non_empty_str(payload.get("created_by"))
    if not created_by:
        errors.append("created_by（登録元エージェント名）は必須です")

    owner = payload.get("owner") or DECISION_OWNER
    if owner not in VALID_OWNERS:
        errors.append(f"owner は {', '.join(VALID_OWNERS)} のいずれかで指定してください")
    is_decision = owner == DECISION_OWNER

    waiting_on = _non_empty_str(payload.get("waiting_on")) if owner == "external" else None
    if owner == "external" and not waiting_on:
        errors.append("waiting_on（誰の返事待ちか）は owner='external' のとき必須です")

    next_action = _non_empty_str(payload.get("next_action"))
    if not is_decision and not next_action:
        errors.append("next_action（次の一手）は owner が human 以外のとき必須です")

    raw_issues = payload.get("issues")
    issues: list[dict[str, Any]] = []
    if not is_decision and not raw_issues:
        pass
    elif not isinstance(raw_issues, list) or len(raw_issues) == 0:
        errors.append("issues（論点）は1件以上の配列で指定してください")
    else:
        for idx, item in enumerate(raw_issues):
            if not isinstance(item, dict):
                errors.append(f"issues[{idx}] はオブジェクトで指定してください")
                continue
            question = _non_empty_str(item.get("question"))
            if not question:
                errors.append(f"issues[{idx}].question は必須です")
                continue
            issue_rec = item.get("recommendation")
            if issue_rec is not None and not isinstance(issue_rec, str):
                errors.append(f"issues[{idx}].recommendation は文字列で指定してください")
                continue
            sub_issues = item.get("sub_issues", [])
            if not isinstance(sub_issues, list):
                errors.append(f"issues[{idx}].sub_issues は配列で指定してください")
                continue
            errors.extend(long_line_errors(f"issues[{idx}].recommendation", issue_rec))
            for sub_idx, sub in enumerate(sub_issues):
                if isinstance(sub, dict):
                    errors.extend(long_line_errors(f"issues[{idx}].sub_issues[{sub_idx}].detail", sub.get("detail")))
            issue_opts = item.get("options", [])
            if not isinstance(issue_opts, list):
                errors.append(f"issues[{idx}].options は配列で指定してください")
                continue
            issues.append(
                {
                    "question": question,
                    "recommendation": issue_rec.strip() if isinstance(issue_rec, str) else "",
                    "sub_issues": sub_issues,
                    "options": issue_opts,
                }
            )

    raw_options = payload.get("options")
    options: list[dict[str, str]] = []
    seen_opt_ids: set[str] = set()
    if not is_decision and not raw_options:
        pass
    elif not isinstance(raw_options, list) or len(raw_options) == 0:
        errors.append("options（選択肢）は1件以上の配列で指定してください")
    else:
        for idx, opt in enumerate(raw_options):
            if not isinstance(opt, dict):
                errors.append(f"options[{idx}] はオブジェクトで指定してください")
                continue
            opt_id = _non_empty_str(opt.get("id"))
            if opt_id == OTHER_OPTION_ID:
                continue
            opt_label = _non_empty_str(opt.get("label"))
            opt_effect = _non_empty_str(opt.get("effect"))
            if not opt_id:
                errors.append(f"options[{idx}].id は必須です")
            elif opt_id in seen_opt_ids:
                errors.append(f"options[{idx}].id '{opt_id}' が重複しています")
            if not opt_label:
                errors.append(f"options[{idx}].label は必須です")
            if not opt_effect:
                errors.append(f"options[{idx}].effect（押した後の動作）は必須です")
            if opt_id and opt_label and opt_effect and opt_id not in seen_opt_ids:
                seen_opt_ids.add(opt_id)
                options.append({"id": opt_id, "label": opt_label, "effect": opt_effect})

    reply_to = parse_reply_to(payload.get("reply_to"), errors)

    title = _non_empty_str(payload.get("title"))
    if not title and context:
        title = _derive_title(context)

    priority = payload.get("priority", "normal")
    if priority is None or priority == "":
        priority = "normal"
    if priority not in VALID_PRIORITIES:
        errors.append(f"priority は {', '.join(VALID_PRIORITIES)} で指定してください")

    deadline = payload.get("deadline")
    if deadline is not None and deadline != "":
        if not isinstance(deadline, str):
            errors.append("deadline は YYYY-MM-DD 形式の文字列で指定してください")
        else:
            try:
                dt.date.fromisoformat(deadline)
            except ValueError:
                errors.append(f"deadline は YYYY-MM-DD 形式で指定してください: {deadline}")
    else:
        deadline = None

    issue_id = _non_empty_str(payload.get("issue_id"))
    issue_url = _non_empty_str(payload.get("issue_url"))

    raw_sources = payload.get("sources") or []
    sources: list[dict[str, str]] = []
    if not isinstance(raw_sources, list):
        errors.append("sources は配列で指定してください")
    else:
        for idx, src in enumerate(raw_sources):
            if isinstance(src, str) and src.strip():
                url, label = src.strip(), src.strip()
            elif isinstance(src, dict) and _non_empty_str(src.get("url")):
                url = src["url"].strip()
                label = _non_empty_str(src.get("label")) or url
            else:
                errors.append(f"sources[{idx}] は URL 文字列または {{url, label?}} で指定してください")
                continue
            if not _OPENABLE_URL.match(url):
                errors.append(f"sources[{idx}].url は https:// か http:// で始めてください（{url[:40]}）。{UNOPENABLE_HINT}")
                continue
            sources.append({"label": label, "url": url})

    raw_outbound = payload.get("outbound") or []
    outbound: list[dict[str, str]] = []
    if not isinstance(raw_outbound, list):
        errors.append("outbound は配列で指定してください")
    else:
        for idx, item in enumerate(raw_outbound):
            if not isinstance(item, dict):
                errors.append(f"outbound[{idx}] はオブジェクトで指定してください")
                continue
            ch = _non_empty_str(item.get("channel"))
            to = _non_empty_str(item.get("to"))
            body = _non_empty_str(item.get("body"))
            if not ch or not to or not body:
                errors.append(f"outbound[{idx}] は channel, to, body がすべて必須です")
                continue
            outbound.append({"channel": ch, "to": to, "body": body})

    media = _parse_media_payload(payload.get("media"), errors)

    if errors:
        raise ValidationError(errors)

    return {
        "key": norm_key,
        "project": project,
        "title": title or project,
        "context": context,
        "recommendation": recommendation,
        "issues": issues,
        "options": options,
        "deadline": deadline,
        "priority": priority,
        "sources": sources,
        "reply_to": reply_to,
        "outbound": outbound,
        "created_by": created_by,
        "issue_id": issue_id,
        "issue_url": issue_url,
        "owner": owner,
        "waiting_on": waiting_on,
        "next_action": next_action,
        "media": media,
    }


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS cards (
    key TEXT PRIMARY KEY,
    project TEXT NOT NULL,
    title TEXT NOT NULL,
    context TEXT NOT NULL,
    recommendation TEXT NOT NULL,
    issues_json TEXT NOT NULL,
    options_json TEXT NOT NULL,
    deadline TEXT,
    priority TEXT NOT NULL DEFAULT 'normal',
    sources_json TEXT NOT NULL DEFAULT '[]',
    reply_to_json TEXT NOT NULL,
    outbound_json TEXT NOT NULL DEFAULT '[]',
    outbound_hash TEXT,
    created_by TEXT NOT NULL,
    issue_id TEXT,
    issue_url TEXT,
    state TEXT NOT NULL DEFAULT 'open',
    decision_option TEXT,
    decision_label TEXT,
    decision_note TEXT,
    decided_at TEXT,
    grace_until TEXT,
    delivering INTEGER NOT NULL DEFAULT 0,
    t3_delivered INTEGER NOT NULL DEFAULT 0,
    delivered_at TEXT,
    notion_sync_status TEXT,
    last_error TEXT,
    retry_count INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    owner TEXT NOT NULL DEFAULT 'human',
    waiting_on TEXT,
    next_action TEXT,
    last_activity_at TEXT,
    media_json TEXT NOT NULL DEFAULT '[]',
    number INTEGER,
    decision_attachments_json TEXT NOT NULL DEFAULT '[]',
    outbound_edits_json TEXT NOT NULL DEFAULT '[]',
    withdraw_reason TEXT
);

CREATE INDEX IF NOT EXISTS idx_cards_state ON cards(state);
"""

ADDED_COLUMNS = (
    ("owner", "TEXT NOT NULL DEFAULT 'human'"),
    ("waiting_on", "TEXT"),
    ("next_action", "TEXT"),
    ("last_activity_at", "TEXT"),
    ("media_json", "TEXT NOT NULL DEFAULT '[]'"),
    ("number", "INTEGER"),
    ("decision_attachments_json", "TEXT NOT NULL DEFAULT '[]'"),
    ("outbound_edits_json", "TEXT NOT NULL DEFAULT '[]'"),
    ("withdraw_reason", "TEXT"),
)


class CardStore:
    def __init__(self, db_path: Path | str | None = None) -> None:
        resolved = Path(db_path) if db_path is not None else Path(os.environ.get("DECISION_INBOX_DB", str(DEFAULT_DB_PATH)))
        self.db_path = resolved
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.media_dir = self.db_path.parent / "media"
        self.attachments_dir = (self.db_path.parent / "attachments").resolve()
        self._lock = threading.RLock()
        self._init_db()
        # 最後の接続が閉じると SQLite は -wal と -shm を消し、次の接続で作り直す。
        # 読み取りだけのポーリングでも書き込みが続くため、1本を開いたままにして2つのファイルを残す。
        self._wal_keeper = sqlite3.connect(str(self.db_path), timeout=10.0, check_same_thread=False)
        self._wal_keeper.execute("SELECT count(*) FROM cards").fetchone()
        self._remove_stale_attachments()

    def close(self) -> None:
        self._wal_keeper.close()

    @contextlib.contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(str(self.db_path), timeout=10.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA busy_timeout=5000;")
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def _init_db(self) -> None:
        with self._lock, self._connect() as conn:
            conn.executescript(SCHEMA_SQL)
            existing = {row["name"] for row in conn.execute("PRAGMA table_info(cards)")}
            for name, decl in ADDED_COLUMNS:
                if name not in existing:
                    conn.execute(f"ALTER TABLE cards ADD COLUMN {name} {decl}")
            conn.execute("UPDATE cards SET last_activity_at = updated_at WHERE last_activity_at IS NULL")
            init_item_numbers(conn)

    def _row_to_dict(self, row: sqlite3.Row) -> dict[str, Any]:
        return {
            "key": row["key"],
            "number": row["number"],
            "project": row["project"],
            "title": row["title"],
            "context": row["context"],
            "recommendation": row["recommendation"],
            "issues": json.loads(row["issues_json"]),
            "options": [*json.loads(row["options_json"]), dict(OTHER_OPTION)] if row["owner"] == DECISION_OWNER else [],
            "deadline": row["deadline"],
            "priority": row["priority"],
            "sources": json.loads(row["sources_json"]),
            "reply_to": json.loads(row["reply_to_json"]),
            "outbound": json.loads(row["outbound_json"]),
            "outbound_hash": row["outbound_hash"],
            "outbound_edits": json.loads(row["outbound_edits_json"]),
            "created_by": row["created_by"],
            "issue_id": row["issue_id"],
            "issue_url": row["issue_url"],
            "state": row["state"],
            "decision_option": row["decision_option"],
            "decision_label": row["decision_label"],
            "decision_note": row["decision_note"],
            "decision_attachments": [
                {"id": name, "path": str(self.attachments_dir / name)}
                for name in json.loads(row["decision_attachments_json"] or "[]")
            ],
            "decided_at": row["decided_at"],
            "grace_until": row["grace_until"],
            "delivering": bool(row["delivering"]),
            "reply_delivered": bool(row["t3_delivered"]),
            "delivered_at": row["delivered_at"],
            "issue_sync_status": row["notion_sync_status"],
            "last_error": row["last_error"],
            "retry_count": row["retry_count"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "owner": row["owner"],
            "waiting_on": row["waiting_on"],
            "next_action": row["next_action"],
            "last_activity_at": row["last_activity_at"],
            "withdraw_reason": row["withdraw_reason"],
            "media": [self._media_view(m) for m in json.loads(row["media_json"] or "[]")],
        }

    def _media_view(self, m: dict[str, Any]) -> dict[str, Any]:
        name = f"{m['id']}{m['ext']}"
        return {**m, "url": f"/media/{name}", "path": str(self.media_dir / name)}

    def save_attachment(self, data: bytes) -> dict[str, Any]:
        errors = attachment_size_errors(len(data))
        kind = sniff_media(data[:16])
        if not data:
            errors.append("画像のデータが空です")
        elif kind is None or kind[2] != "image":
            errors.append("PNG・JPEG・GIF・WebP の画像だけ添付できます（HEIC は未対応です。スクリーンショットか JPEG にしてください）")
        if errors:
            raise ValidationError(errors)
        ext, mime, _ = kind
        digest, dest = write_blob(self.attachments_dir, data, ext)
        return {"id": f"{digest}{ext}", "mime": mime, "size": len(data), "path": str(dest.resolve())}

    def _remove_stale_attachments(self) -> None:
        if not self.attachments_dir.is_dir():
            return
        with self._connect() as conn:
            used = {n for (raw,) in conn.execute("SELECT decision_attachments_json FROM cards") for n in json.loads(raw or "[]")}
        cutoff = time.time() - ATTACHMENT_RETENTION_SECONDS
        for f in self.attachments_dir.iterdir():
            if f.is_file() and f.name not in used and f.stat().st_mtime < cutoff:
                f.unlink(missing_ok=True)

    def media_file(self, name: str) -> tuple[Path, str] | None:
        """配信するファイルとその MIME。名前は「ハッシュ＋拡張子」だけを受け、パスとしては組み立てない。"""
        stem, dot, ext = name.partition(".")
        if not dot or not MEDIA_ID.match(stem):
            return None
        with self._lock, self._connect() as conn:
            for (raw,) in conn.execute("SELECT media_json FROM cards WHERE media_json LIKE ?", (f"%{stem}%",)):
                for m in json.loads(raw):
                    if m["id"] == stem and m["ext"] == f".{ext}":
                        path = self.media_dir / f"{stem}.{ext}"
                        return (path, m["mime"]) if path.is_file() else None
        return None

    def _ingest_media(self, conn: sqlite3.Connection, items: list[dict[str, str]]) -> list[dict[str, Any]]:
        """ファイルを media_dir へ内容のハッシュの名前で複製する。元のファイルが後で消えてもカードに残すため。"""
        known: dict[str, dict[str, Any]] = {}
        for (raw,) in conn.execute("SELECT media_json FROM cards"):
            for m in json.loads(raw or "[]"):
                known[m["id"]] = m
        result: list[dict[str, Any]] = []
        errors: list[str] = []
        for idx, item in enumerate(items):
            if "id" in item:
                stored = known.get(item["id"])
                if stored is None:
                    errors.append(f"media[{idx}].id は登録済みのファイルではありません: {item['id']}")
                    continue
                result.append({**stored, "caption": item["caption"]})
                continue
            src = Path(item["path"])
            if not src.is_file():
                errors.append(f"media[{idx}].path のファイルがありません: {src}")
                continue
            size = src.stat().st_size
            if size > MAX_MEDIA_BYTES:
                errors.append(f"media[{idx}] が大きすぎます（{size // (1024 * 1024)}MB、上限{MAX_MEDIA_BYTES // (1024 * 1024)}MB）")
                continue
            data = src.read_bytes()
            kind = sniff_media(data[:16])
            if kind is None:
                errors.append(f"media[{idx}] は PNG・JPEG・GIF・WebP の画像か、MP4・MOV・WebM の動画にしてください: {src.name}")
                continue
            ext, mime, media_kind = kind
            digest, _ = write_blob(self.media_dir, data, ext)
            result.append({
                "id": digest, "ext": ext, "mime": mime, "kind": media_kind,
                "name": src.name, "size": size, "caption": item["caption"],
            })
        if errors:
            raise ValidationError(errors)
        return result

    def _remove_unused_media(self, conn: sqlite3.Connection) -> None:
        if not self.media_dir.is_dir():
            return
        used = {f"{m['id']}{m['ext']}" for (raw,) in conn.execute("SELECT media_json FROM cards")
                for m in json.loads(raw or "[]")}
        for f in self.media_dir.iterdir():
            if f.is_file() and f.name not in used:
                f.unlink(missing_ok=True)

    def upsert_card(
        self, key: str, payload: dict[str, Any], *, allow_local_paths: bool = True
    ) -> tuple[dict[str, Any], bool]:
        data = validate_card_payload(key, payload)
        if not allow_local_paths and any("path" in m for m in data["media"]):
            # tailnet から届いた登録に Mac のファイルを読ませない。path は同じマシンのエージェントだけが使う
            raise ValidationError(["media[].path は 127.0.0.1 などループバックのアドレスからの登録でだけ使えます"])
        ts = now_iso()
        with self._lock, self._connect() as conn:
            existing = conn.execute(
                "SELECT state, created_at, owner, waiting_on, next_action, last_activity_at, number, outbound_json, outbound_edits_json FROM cards WHERE key = ?",
                (data["key"],),
            ).fetchone()
            if existing and existing["state"] == "decided":
                raise ConflictError("返送処理中（decided）のカードは上書きできません")
            created = existing is None
            created_at = existing["created_at"] if existing else ts
            number = existing["number"] if (existing is not None and existing["number"] is not None) else allocate_item_number(conn)
            unchanged = (
                existing is not None
                and existing["state"] == "open"
                and existing["owner"] == data["owner"]
                and existing["next_action"] == data["next_action"]
                and existing["waiting_on"] == data["waiting_on"]
            )
            last_activity_at = existing["last_activity_at"] if unchanged else ts
            media = self._ingest_media(conn, data["media"])
            outbound, outbound_edits = data["outbound"], []
            if existing:
                outbound, outbound_edits = carry_edits(
                    outbound, json.loads(existing["outbound_edits_json"]), json.loads(existing["outbound_json"])
                )
            conn.execute(
                """
                INSERT INTO cards (
                    key, project, title, context, recommendation,
                    issues_json, options_json, deadline, priority, sources_json,
                    reply_to_json, outbound_json, outbound_hash, created_by,
                    issue_id, issue_url, state,
                    decision_option, decision_label, decision_note,
                    decided_at, grace_until, delivering, t3_delivered,
                    delivered_at, notion_sync_status, last_error, retry_count,
                    created_at, updated_at,
                    owner, waiting_on, next_action, last_activity_at, media_json, number,
                    outbound_edits_json
                ) VALUES (
                    ?, ?, ?, ?, ?,
                    ?, ?, ?, ?, ?,
                    ?, ?, ?, ?,
                    ?, ?, 'open',
                    NULL, NULL, NULL,
                    NULL, NULL, 0, 0,
                    NULL, NULL, NULL, 0,
                    ?, ?,
                    ?, ?, ?, ?, ?, ?,
                    ?
                )
                ON CONFLICT(key) DO UPDATE SET
                    project = excluded.project,
                    title = excluded.title,
                    context = excluded.context,
                    recommendation = excluded.recommendation,
                    issues_json = excluded.issues_json,
                    options_json = excluded.options_json,
                    deadline = excluded.deadline,
                    priority = excluded.priority,
                    sources_json = excluded.sources_json,
                    reply_to_json = excluded.reply_to_json,
                    outbound_json = excluded.outbound_json,
                    outbound_hash = excluded.outbound_hash,
                    outbound_edits_json = excluded.outbound_edits_json,
                    created_by = excluded.created_by,
                    issue_id = excluded.issue_id,
                    issue_url = excluded.issue_url,
                    state = 'open',
                    decision_option = NULL,
                    decision_label = NULL,
                    decision_note = NULL,
                    decision_attachments_json = '[]',
                    withdraw_reason = NULL,
                    decided_at = NULL,
                    grace_until = NULL,
                    delivering = 0,
                    t3_delivered = 0,
                    delivered_at = NULL,
                    notion_sync_status = NULL,
                    last_error = NULL,
                    retry_count = 0,
                    updated_at = excluded.updated_at,
                    owner = excluded.owner,
                    waiting_on = excluded.waiting_on,
                    next_action = excluded.next_action,
                    last_activity_at = excluded.last_activity_at,
                    media_json = excluded.media_json,
                    number = COALESCE(cards.number, excluded.number)
                """,
                (
                    data["key"],
                    data["project"],
                    data["title"],
                    data["context"],
                    data["recommendation"],
                    json.dumps(data["issues"], ensure_ascii=False),
                    json.dumps(data["options"], ensure_ascii=False),
                    data["deadline"],
                    data["priority"],
                    json.dumps(data["sources"], ensure_ascii=False),
                    json.dumps(data["reply_to"], ensure_ascii=False),
                    json.dumps(outbound, ensure_ascii=False),
                    compute_outbound_hash(outbound),
                    data["created_by"],
                    data["issue_id"],
                    data["issue_url"],
                    created_at,
                    ts,
                    data["owner"],
                    data["waiting_on"],
                    data["next_action"],
                    last_activity_at,
                    json.dumps(media, ensure_ascii=False),
                    number,
                    json.dumps(outbound_edits, ensure_ascii=False),
                ),
            )
            self._remove_unused_media(conn)
            row = conn.execute("SELECT * FROM cards WHERE key = ?", (data["key"],)).fetchone()
            return self._row_to_dict(row), created

    def get_card(self, key: str) -> dict[str, Any]:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM cards WHERE key = ?", (key,)).fetchone()
            if row is None:
                raise NotFoundError(f"card not found: {key}")
            return self._row_to_dict(row)

    def get_cards(self, keys: Iterable[str]) -> dict[str, dict[str, Any]]:
        with self._lock, self._connect() as conn:
            rows = conn.execute("SELECT * FROM cards WHERE key IN (SELECT value FROM json_each(?))",
                                (json.dumps(list(keys)),)).fetchall()
        return {row["key"]: self._row_to_dict(row) for row in rows}

    def get_card_by_number(self, number: int) -> dict[str, Any]:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM cards WHERE number = ?", (number,)).fetchone()
            if row is None:
                raise NotFoundError(f"card not found: #{number}")
            return self._row_to_dict(row)

    def list_cards(self, states: list[str] | None = None) -> list[dict[str, Any]]:
        answered_only = False
        with self._lock, self._connect() as conn:
            if states:
                filtered = [s for s in states if s in VALID_STATES]
                if not filtered:
                    return []
                answered_only = set(filtered) <= ANSWERED_STATES
                placeholders = ",".join("?" for _ in filtered)
                rows = conn.execute(f"SELECT * FROM cards WHERE state IN ({placeholders})", filtered).fetchall()
            else:
                rows = conn.execute("SELECT * FROM cards").fetchall()
        cards = [self._row_to_dict(r) for r in rows]

        if answered_only:
            # 同時刻だけ key で固定する。担当・状態・優先度・期限は見ない
            cards.sort(key=lambda c: c["key"])
            cards.sort(key=answered_at, reverse=True)
            return cards

        def sort_key(c: dict[str, Any]) -> tuple[int, int, int, str, str]:
            owner_rank = 0 if c["owner"] == DECISION_OWNER else 1
            state_rank = {"failed": 0, "decided": 1, "open": 2, "snoozed": 3, "delivered": 4, "withdrawn": 5}.get(c["state"], 9)
            prio_rank = 0 if c["priority"] == "high" else 1
            deadline_rank = c["deadline"] or "9999-12-31"
            return (owner_rank, state_rank, prio_rank, deadline_rank, c["created_at"])

        cards.sort(key=sort_key)
        return cards

    def list_closed_summaries(self) -> list[dict[str, Any]]:
        states = sorted(ANSWERED_STATES)
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT key, number, project, title, substr(recommendation, 1, 200) AS recommendation, state, owner, next_action, "
                f"updated_at, last_activity_at FROM cards WHERE state IN ({','.join('?' * len(states))}) "
                "ORDER BY COALESCE(decided_at, updated_at) DESC, key", states).fetchall()
        return [{**dict(row), "partial": True} for row in rows]

    def reply_threads(self) -> dict[str, str | None]:
        with self._lock, self._connect() as conn:
            return {row["key"]: row["thread_id"] for row in conn.execute(
                "SELECT key, json_extract(reply_to_json, '$.thread_id') AS thread_id FROM cards")}

    def decide_card(
        self,
        key: str,
        option_id: str,
        note: str = "",
        grace_seconds: float = 5.0,
        confirmed_outbound_hash: str | None = None,
        attachments: Sequence[str] = (),
    ) -> dict[str, Any]:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM cards WHERE key = ?", (key,)).fetchone()
            if row is None:
                raise NotFoundError(f"card not found: {key}")
            card = self._row_to_dict(row)
            if card["owner"] != DECISION_OWNER:
                raise ConflictError(f"owner が '{card['owner']}' のカードは作業の記録なので判断できません")
            if card["state"] != "open":
                raise ConflictError(f"状態が '{card['state']}' のカードは判断できません（open のみ可能）")

            matched = next((opt for opt in card["options"] if opt["id"] == option_id), None)
            if matched is None:
                raise ValidationError([f"option '{option_id}' はこのカードの選択肢に存在しません"])

            clean_note = note.strip() if isinstance(note, str) else ""
            if option_id == OTHER_OPTION_ID and not clean_note:
                raise ValidationError(["「その他」を選んだときは補足を書いてください"])

            if has_unresolved(card["outbound_edits"]):
                raise ValidationError([
                    "外部送信案を判断する人が書き直した後に、担当が登録し直しています。判断ボードの外部送信案で、食い違いを片付けてから確定してください"
                ])

            if card["outbound_hash"] and confirmed_outbound_hash != card["outbound_hash"]:
                raise ValidationError(["外部送信案（outbound）の確認ハッシュが一致しません。全文を確認してから確定してください"])

            absent = [i for i, name in enumerate(attachments) if not (self.attachments_dir / name).is_file()]
            if absent:
                raise ValidationError([f"attachments[{i}] はアップロード済みの画像ではありません" for i in absent])

            now = local_now()
            decided_at = now.isoformat(timespec="milliseconds")
            grace_until = (now + dt.timedelta(seconds=grace_seconds)).isoformat(timespec="milliseconds")

            conn.execute(
                """
                UPDATE cards
                SET state = 'decided',
                    decision_option = ?,
                    decision_label = ?,
                    decision_note = ?,
                    decision_attachments_json = ?,
                    decided_at = ?,
                    grace_until = ?,
                    delivering = 0,
                    last_error = NULL,
                    updated_at = ?,
                    last_activity_at = ?
                WHERE key = ?
                """,
                (option_id, matched["label"], clean_note, json.dumps(list(attachments)), decided_at, grace_until, decided_at, decided_at, key),
            )
            updated = conn.execute("SELECT * FROM cards WHERE key = ?", (key,)).fetchone()
            return self._row_to_dict(updated)

    def edit_outbound(self, key: str, index: Any, expected_item: Any, body: Any) -> dict[str, Any]:
        new_body = _non_empty_str(body)
        errors = []
        if new_body is None:
            errors.append("body は空にできません")
        if type(index) is not int:
            errors.append("index は整数で指定してください")
        if not isinstance(expected_item, dict):
            errors.append("expected はオブジェクトで指定してください")
        if errors:
            raise ValidationError(errors)
        with self._lock, self._connect() as conn:
            card = self._card_for_outbound_edit(conn, key)
            same = [i for i, item in enumerate(card["outbound"]) if item == expected_item]
            if not same:
                raise ConflictError("編集している間に、担当が外部送信案を登録し直しました")
            target = index if index in same else same[0]
            outbound, edits = apply_edit(card["outbound"], card["outbound_edits"], target, new_body, now_iso())
            return self._save_outbound(conn, key, outbound, edits)

    def discard_removed_edit(self, key: str, edit: Any) -> dict[str, Any]:
        with self._lock, self._connect() as conn:
            card = self._card_for_outbound_edit(conn, key)
            edits = card["outbound_edits"]
            if edit not in edits or edit["status"] != STATUS_REMOVED:
                raise ConflictError("破棄しようとした編集は、もう残っていません")
            return self._save_outbound(conn, key, card["outbound"], [e for e in edits if e != edit])

    def _card_for_outbound_edit(self, conn: sqlite3.Connection, key: str) -> dict[str, Any]:
        row = conn.execute("SELECT * FROM cards WHERE key = ?", (key,)).fetchone()
        if row is None:
            raise NotFoundError(f"card not found: {key}")
        card = self._row_to_dict(row)
        if card["owner"] != DECISION_OWNER or card["state"] != "open":
            raise ConflictError("外部送信案を書き直せるのは、判断待ちのカードだけです")
        return card

    def _save_outbound(
        self, conn: sqlite3.Connection, key: str, outbound: list[Item], edits: list[Edit]
    ) -> dict[str, Any]:
        conn.execute(
            "UPDATE cards SET outbound_json = ?, outbound_hash = ?, outbound_edits_json = ?, updated_at = ? WHERE key = ?",
            (
                json.dumps(outbound, ensure_ascii=False),
                compute_outbound_hash(outbound),
                json.dumps(edits, ensure_ascii=False),
                now_iso(),
                key,
            ),
        )
        return self._row_to_dict(conn.execute("SELECT * FROM cards WHERE key = ?", (key,)).fetchone())

    def undo_card(self, key: str) -> dict[str, Any]:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM cards WHERE key = ?", (key,)).fetchone()
            if row is None:
                raise NotFoundError(f"card not found: {key}")
            if row["state"] != "decided":
                raise ConflictError(f"取り消しは猶予中（decided）のカードのみ可能です（現在: {row['state']}）")
            if row["delivering"]:
                raise ConflictError("返送処理が既に開始されたため取り消せません")

            ts = now_iso()
            conn.execute(
                """
                UPDATE cards
                SET state = 'open',
                    decision_option = NULL,
                    decision_label = NULL,
                    decision_note = NULL,
                    decision_attachments_json = '[]',
                    decided_at = NULL,
                    grace_until = NULL,
                    delivering = 0,
                    updated_at = ?,
                    last_activity_at = ?
                WHERE key = ?
                """,
                (ts, ts, key),
            )
            updated = conn.execute("SELECT * FROM cards WHERE key = ?", (key,)).fetchone()
            return self._row_to_dict(updated)

    def claim_for_delivery(self, key: str) -> dict[str, Any] | None:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM cards WHERE key = ?", (key,)).fetchone()
            if row is None or row["state"] != "decided" or row["delivering"]:
                return None
            ts = now_iso()
            conn.execute("UPDATE cards SET delivering = 1, updated_at = ? WHERE key = ?", (ts, key))
            claimed = conn.execute("SELECT * FROM cards WHERE key = ?", (key,)).fetchone()
            return self._row_to_dict(claimed)

    def mark_reply_delivered(self, key: str) -> None:
        with self._lock, self._connect() as conn:
            conn.execute("UPDATE cards SET t3_delivered = 1, updated_at = ? WHERE key = ?", (now_iso(), key))

    def mark_delivered(self, key: str, issue_sync_status: str = "skipped") -> dict[str, Any]:
        ts = now_iso()
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                UPDATE cards
                SET state = 'delivered',
                    delivering = 0,
                    t3_delivered = 1,
                    delivered_at = ?,
                    notion_sync_status = ?,
                    last_error = NULL,
                    updated_at = ?,
                    last_activity_at = ?
                WHERE key = ?
                """,
                (ts, issue_sync_status, ts, ts, key),
            )
            row = conn.execute("SELECT * FROM cards WHERE key = ?", (key,)).fetchone()
            return self._row_to_dict(row)

    def mark_failed(self, key: str, error_message: str, issue_sync_status: str | None = None) -> dict[str, Any]:
        ts = now_iso()
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                UPDATE cards
                SET state = 'failed',
                    delivering = 0,
                    notion_sync_status = COALESCE(?, notion_sync_status),
                    last_error = ?,
                    retry_count = retry_count + 1,
                    updated_at = ?,
                    last_activity_at = ?
                WHERE key = ?
                """,
                (issue_sync_status, error_message[:1000], ts, ts, key),
            )
            row = conn.execute("SELECT * FROM cards WHERE key = ?", (key,)).fetchone()
            return self._row_to_dict(row)

    def prepare_retry(self, key: str) -> dict[str, Any]:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM cards WHERE key = ?", (key,)).fetchone()
            if row is None:
                raise NotFoundError(f"card not found: {key}")
            if row["state"] != "failed":
                raise ConflictError(f"再送は failed 状態のカードのみ可能です（現在: {row['state']}）")
            ts = now_iso()
            conn.execute(
                """
                UPDATE cards
                SET state = 'decided',
                    delivering = 0,
                    grace_until = ?,
                    last_error = NULL,
                    updated_at = ?,
                    last_activity_at = ?
                WHERE key = ?
                """,
                (ts, ts, ts, key),
            )
            updated = conn.execute("SELECT * FROM cards WHERE key = ?", (key,)).fetchone()
            return self._row_to_dict(updated)

    def withdraw_card(self, key: str, reason: str | None = None,
                      expected_updated_at: str | None = None) -> dict[str, Any]:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM cards WHERE key = ?", (key,)).fetchone()
            if row is None:
                raise NotFoundError(f"card not found: {key}")
            if row["state"] not in ("open", "failed", "snoozed"):
                raise ConflictError(f"状態が '{row['state']}' のカードは取り下げできません")
            if expected_updated_at is not None and row["updated_at"] != expected_updated_at:
                raise ConflictError("カードが更新されています。読み直してください")
            ts = now_iso()
            conn.execute(
                "UPDATE cards SET state = 'withdrawn', withdraw_reason = ?, updated_at = ?, last_activity_at = ? WHERE key = ?",
                (reason, ts, ts, key),
            )
            updated = conn.execute("SELECT * FROM cards WHERE key = ?", (key,)).fetchone()
            return self._row_to_dict(updated)

    def delete_card(self, key: str) -> None:
        with self._lock, self._connect() as conn:
            cur = conn.execute("DELETE FROM cards WHERE key = ?", (key,))
            if cur.rowcount == 0:
                raise NotFoundError(f"card not found: {key}")
            self._remove_unused_media(conn)
