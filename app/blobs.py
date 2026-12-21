from __future__ import annotations

import hashlib
import os
import re
import uuid
from pathlib import Path
from typing import Any

MAX_ATTACHMENTS_PER_DECISION = 10
MAX_ATTACHMENT_BYTES = 20 * 1024 * 1024

MEDIA_TYPES: dict[str, tuple[str, str]] = {
    ".png": ("image/png", "image"),
    ".jpg": ("image/jpeg", "image"),
    ".gif": ("image/gif", "image"),
    ".webp": ("image/webp", "image"),
    ".mov": ("video/quicktime", "video"),
    ".mp4": ("video/mp4", "video"),
    ".webm": ("video/webm", "video"),
}
IMAGE_EXTENSIONS = tuple(ext for ext, (_, kind) in MEDIA_TYPES.items() if kind == "image")
_IMAGE_BLOB_NAME = re.compile(r"^[0-9a-f]{64}(?:%s)$" % "|".join(re.escape(e) for e in IMAGE_EXTENSIONS))


def _sniff_ext(head: bytes) -> str | None:
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    if head.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    if head[:6] in (b"GIF87a", b"GIF89a"):
        return ".gif"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return ".webp"
    if head[4:8] == b"ftyp":
        brand = head[8:12]
        if brand == b"qt  ":
            return ".mov"
        if brand[:3] in (b"avi", b"hei", b"mif", b"hev"):
            return None
        return ".mp4"
    if head.startswith(b"\x1a\x45\xdf\xa3"):
        return ".webm"
    return None


def sniff_media(head: bytes) -> tuple[str, str, str] | None:
    ext = _sniff_ext(head)
    return None if ext is None else (ext, *MEDIA_TYPES[ext])


def attachment_size_errors(size: int) -> list[str]:
    if size > MAX_ATTACHMENT_BYTES:
        return [f"画像が大きすぎます（上限{MAX_ATTACHMENT_BYTES // (1024 * 1024)}MB）"]
    return []


def is_image_blob_name(name: Any) -> bool:
    return isinstance(name, str) and _IMAGE_BLOB_NAME.match(name) is not None


def parse_attachment_ids(raw: Any, errors: list[str]) -> list[str]:
    if raw is None:
        return []
    if not isinstance(raw, list):
        errors.append("attachments は id の配列で指定してください")
        return []
    if len(raw) > MAX_ATTACHMENTS_PER_DECISION:
        errors.append(f"添付画像は{MAX_ATTACHMENTS_PER_DECISION}枚までです")
    clean: list[str] = []
    for idx, name in enumerate(raw[:MAX_ATTACHMENTS_PER_DECISION]):
        if not is_image_blob_name(name):
            errors.append(f"attachments[{idx}] の形式が不正です")
        elif name not in clean:
            clean.append(name)
    return clean


def write_blob(directory: Path, data: bytes, ext: str) -> tuple[str, Path]:
    digest = hashlib.sha256(data).hexdigest()
    directory.mkdir(parents=True, exist_ok=True)
    dest = directory / f"{digest}{ext}"
    if dest.is_file():
        os.utime(dest)
        return digest, dest
    tmp = dest.with_name(f"{dest.name}.{uuid.uuid4().hex}.tmp")
    try:
        tmp.write_bytes(data)
        tmp.replace(dest)
    finally:
        tmp.unlink(missing_ok=True)
    return digest, dest
