"""文件类型识别：扩展名 → 归一路径 → 内容嗅探兜底。

识别优先级：
1. 文件名后缀（大小写无关）
2. 上传时的 Content-Type
3. 文件头魔数嗅探（处理后缀缺失或伪造的情况）
"""

from __future__ import annotations

import io
import zipfile
from pathlib import Path

# ---------------------------------------------------------------- 扩展名集合
# 这里是唯一真相源：各解析器的 ClassVar.extensions 直接引用这些 frozenset，
# 支持清单再由 ParserRegistry 从解析器实例派生，避免两处各维护一份。

IMAGE_EXTENSIONS = frozenset({
    ".png", ".jpg", ".jpeg", ".webp", ".bmp", ".gif", ".tif", ".tiff", ".ico", ".avif",
})
DOCX_EXTENSIONS = frozenset({".docx", ".docm"})
DOC_EXTENSIONS = frozenset({".doc", ".rtf", ".odt", ".wps"})
PDF_EXTENSIONS = frozenset({".pdf"})
TEXT_EXTENSIONS = frozenset({
    ".txt", ".md", ".markdown", ".csv", ".tsv", ".json", ".log", ".yaml", ".yml",
    ".html", ".htm", ".xml",
})

# ---------------------------------------------------------------- MIME 映射

EXTENSION_MIME = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".bmp": "image/bmp",
    ".gif": "image/gif",
    ".tif": "image/tiff",
    ".tiff": "image/tiff",
    ".ico": "image/x-icon",
    ".avif": "image/avif",
    ".pdf": "application/pdf",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".docm": "application/vnd.ms-word.document.macroEnabled.12",
    ".doc": "application/msword",
    ".rtf": "application/rtf",
    ".odt": "application/vnd.oasis.opendocument.text",
    ".wps": "application/vnd.ms-works",
    ".txt": "text/plain",
    ".md": "text/markdown",
    ".markdown": "text/markdown",
    ".csv": "text/csv",
    ".tsv": "text/tab-separated-values",
    ".json": "application/json",
    ".log": "text/plain",
    ".yaml": "application/yaml",
    ".yml": "application/yaml",
    ".html": "text/html",
    ".htm": "text/html",
    ".xml": "application/xml",
}

_MIME_TO_EXTENSION = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/webp": ".webp",
    "image/bmp": ".bmp",
    "image/gif": ".gif",
    "image/tiff": ".tiff",
    "image/avif": ".avif",
    "application/pdf": ".pdf",
    "application/msword": ".doc",
    "application/rtf": ".rtf",
    "application/vnd.oasis.opendocument.text": ".odt",
    "text/plain": ".txt",
    "text/markdown": ".md",
    "text/csv": ".csv",
    "text/html": ".html",
    "application/json": ".json",
    "application/xml": ".xml",
}

# OOXML 文档内部标记，用于确认 zip 容器到底是哪种 Office 文档
_OOXML_MARKERS = {
    "word/": ".docx",
    "xl/": ".xlsx",
    "ppt/": ".pptx",
}


def normalize_extension(filename: str | None, content_type: str | None = None) -> str:
    """按 后缀 > Content-Type 的顺序推断扩展名，统一返回小写带点形式。"""
    if filename:
        suffix = Path(filename).suffix.lower()
        if suffix:
            return suffix

    if content_type:
        mime = content_type.split(";")[0].strip().lower()
        if mime in _MIME_TO_EXTENSION:
            return _MIME_TO_EXTENSION[mime]
        # 形如 image/heic 之类未登记的图片类型，退化为 .png 交给图片解析器
        if mime.startswith("image/"):
            return ".png"

    return ""


_ZIP_MARKER = "__zip_container__"


def _sniff_magic(head: bytes) -> str | None:
    """只按前 512 字节判魔数；ZIP 容器返回标记，交给调用方继续看目录。"""
    if not head:
        return None

    if head.startswith(b"%PDF"):
        return ".pdf"
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    if head.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    if head[:6] in (b"GIF87a", b"GIF89a"):
        return ".gif"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return ".webp"
    if head.startswith(b"BM"):
        return ".bmp"
    if head.startswith((b"II*\x00", b"MM\x00*")):
        return ".tiff"
    if head.startswith(b"{\\rtf"):
        return ".rtf"
    # OLE2 复合文档：老式 .doc / .xls / .ppt 都在这个容器里
    if head.startswith(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"):
        return ".doc"
    if head.startswith(b"PK\x03\x04"):
        return _ZIP_MARKER
    return None


def _match_ooxml(names: list[str]) -> str | None:
    for marker, extension in _OOXML_MARKERS.items():
        if any(name.startswith(marker) for name in names):
            return extension
    return None


def _sniff_ooxml(path: Path) -> str | None:
    try:
        with zipfile.ZipFile(path) as archive:
            names = archive.namelist()
    except (zipfile.BadZipFile, OSError):
        return None
    return _match_ooxml(names)


def _sniff_ooxml_bytes(data: bytes) -> str | None:
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            names = archive.namelist()
    except (zipfile.BadZipFile, OSError, ValueError):
        return None
    return _match_ooxml(names)


def sniff_extension(path: Path) -> str | None:
    """按文件头魔数识别真实类型；无法识别时返回 None。"""
    try:
        with path.open("rb") as handle:
            head = handle.read(512)
    except OSError:
        return None

    result = _sniff_magic(head)
    return _sniff_ooxml(path) if result == _ZIP_MARKER else result


def sniff_extension_bytes(data: bytes) -> str | None:
    """直接从上传字节嗅探类型，让「先判类型、再落盘」成为可能。"""
    result = _sniff_magic(data[:512])
    return _sniff_ooxml_bytes(data) if result == _ZIP_MARKER else result


def mime_for_extension(extension: str) -> str:
    return EXTENSION_MIME.get(extension.lower(), "application/octet-stream")
