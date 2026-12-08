"""文件名、目录、体积等通用文件工具。"""

from __future__ import annotations

import re
import unicodedata
import uuid
from datetime import datetime
from pathlib import Path

_UNSAFE_PATTERN = re.compile(r"[\x00-\x1f\x7f<>:\"/\\|?*]+")


def new_request_id() -> str:
    """生成一次转换的短标识，带时间前缀，便于人工排查。"""
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    return f"{stamp}-{uuid.uuid4().hex[:8]}"


def safe_filename(name: str | None, fallback: str = "upload") -> str:
    """把用户提供的文件名压成安全的 basename，防止路径穿越。"""
    raw = Path(name or "").name
    raw = unicodedata.normalize("NFKC", raw)
    raw = _UNSAFE_PATTERN.sub("_", raw).strip(" .")
    if not raw:
        return fallback
    stem, dot, suffix = raw.rpartition(".")
    if not dot:
        stem, suffix = raw, ""
    stem = stem[:80] or fallback
    return f"{stem}.{suffix}" if suffix else stem


def safe_stem(name: str, fallback: str = "asset") -> str:
    """取不含扩展名的安全文件名主干，用于给抽出的资源命名。"""
    stem = Path(safe_filename(name, fallback)).stem
    return stem or fallback


def ensure_dir(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    return path


def human_size(size: int) -> str:
    value = float(size)
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024.0 or unit == "GB":
            return f"{int(value)} B" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024.0
    return f"{value:.1f} GB"


def write_text(path: Path, text: str) -> None:
    ensure_dir(path.parent)
    path.write_text(text, encoding="utf-8")
