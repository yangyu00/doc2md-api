"""纯文本类文件 → Markdown（兜底解析器）。

覆盖 txt / md / csv / json / yaml / html 等，本地直接转换，不调用模型。
"""

from __future__ import annotations

import csv
import html as html_module
import io
import json
import re
from pathlib import Path
from typing import Any

from app.core.exceptions import ParseFailed
from app.core.filetypes import TEXT_EXTENSIONS
from app.core.limits import MAX_TEXT_TABLE_ROWS
from app.core.offload import check_cancelled, run_cpu
from app.parsers.base import BaseParser, ParseContext, ParseResult, SourceFile
from app.utils.markdown import clean_cell, rows_to_markdown

try:  # pragma: no cover - 老环境未重装依赖时自动降级到内置正则实现
    from markdownify import markdownify as _markdownify

    _MARKDOWNIFY_AVAILABLE = True
except ImportError:  # pragma: no cover
    _MARKDOWNIFY_AVAILABLE = False

_ENCODINGS = ("utf-8-sig", "utf-8", "gb18030", "big5", "latin-1")


def decode_bytes(raw: bytes) -> str:
    for encoding in _ENCODINGS:
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def _code_language(element: Any) -> str:
    """从 <pre><code class="language-python"> 里取出围栏语言。"""
    code = element.find("code") if hasattr(element, "find") else None
    target = code if code is not None else element
    classes = (target.get("class") or []) if hasattr(target, "get") else []
    if isinstance(classes, str):
        classes = classes.split()
    for name in classes:
        for prefix in ("language-", "lang-"):
            if name.startswith(prefix):
                return name[len(prefix):]
    return ""


def _html_to_markdown_regex(html: str) -> str:
    """内置兜底：未安装 markdownify 时的极简正则实现（会丢失链接/图片/表格）。"""
    text = re.sub(r"(?is)<(script|style|head|noscript)[^>]*>.*?</\1>", "", html)
    text = re.sub(r"(?is)<br\s*/?>", "\n", text)
    for level in range(1, 7):
        text = re.sub(
            rf"(?is)<h{level}[^>]*>(.*?)</h{level}>",
            lambda match, lv=level: f"\n{'#' * lv} {re.sub(r'<[^>]+>', '', match.group(1)).strip()}\n",
            text,
        )
    text = re.sub(r"(?is)<li[^>]*>", "\n- ", text)
    text = re.sub(r"(?is)</(p|div|section|article|li|tr|ul|ol|table)>", "\n", text)
    text = re.sub(r"(?is)<[^>]+>", "", text)
    return html_module.unescape(text)


def html_to_markdown(html: str) -> str:
    """HTML → Markdown：用真解析器保留链接、图片、表格、代码块与列表层级。

    markdownify 是可选依赖；未安装时降级到内置正则实现（能力较弱，但服务不报错）。
    """
    cleaned = re.sub(r"(?is)<(script|style|head|noscript)[^>]*>.*?</\1>", "", html)

    if _MARKDOWNIFY_AVAILABLE:
        try:
            text = _markdownify(
                cleaned,
                heading_style="ATX",
                bullets="-",
                code_language_callback=_code_language,
            )
        except TypeError:  # pragma: no cover - 老版 markdownify 无该回调
            text = _markdownify(cleaned, heading_style="ATX", bullets="-")
    else:
        text = _html_to_markdown_regex(cleaned)

    text = text.replace("\xa0", " ")
    text = re.sub(r"[ \t]+\n", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def delimited_to_markdown(text: str, delimiter: str) -> str:
    reader = csv.reader(io.StringIO(text), delimiter=delimiter)
    rows: list[list[str]] = []
    for row in reader:
        if not any((cell or "").strip() for cell in row):
            continue
        rows.append([clean_cell(cell or "") for cell in row])
        if len(rows) >= MAX_TEXT_TABLE_ROWS:
            break
    return rows_to_markdown(rows)


def fenced(text: str, language: str) -> str:
    body = text.strip()
    return f"```{language}\n{body}\n```"


def _pretty_json(text: str) -> str:
    try:
        return json.dumps(json.loads(text), ensure_ascii=False, indent=2)
    except (json.JSONDecodeError, ValueError):
        return text


def _convert_text_file(path: Path, extension: str) -> tuple[str, int]:
    """同步 CPU 密集段：读盘、编码探测、HTML / CSV / JSON 等本地转换。"""
    check_cancelled()
    raw = path.read_bytes()
    if not raw.strip():
        raise ParseFailed("文件内容为空")

    text = decode_bytes(raw)
    if extension in (".html", ".htm"):
        markdown = html_to_markdown(text)
    elif extension in (".csv", ".tsv"):
        markdown = delimited_to_markdown(text, "\t" if extension == ".tsv" else ",")
    elif extension == ".json":
        markdown = fenced(_pretty_json(text), "json")
    elif extension in (".yaml", ".yml"):
        markdown = fenced(text, "yaml")
    elif extension == ".xml":
        markdown = fenced(text, "xml")
    else:
        markdown = text

    return markdown, len(text)


class TextParser(BaseParser):
    name = "text"
    extensions = TEXT_EXTENSIONS
    description = "纯文本类文件本地转换：txt / md / csv / json / yaml / html"

    async def parse(self, ctx: ParseContext, source: SourceFile) -> ParseResult:
        extension = source.extension.lower()
        markdown, chars = await run_cpu(_convert_text_file, source.path, extension)

        return ParseResult(
            markdown=markdown.strip() + "\n",
            parser=self.name,
            assets=[],
            warnings=[],
            meta={"chars": chars, "extension": extension},
        )
