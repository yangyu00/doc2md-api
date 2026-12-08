"""纯文本类文件 → Markdown（兜底解析器）。

覆盖 txt / md / csv / json / yaml / html 等，本地直接转换，不调用模型。
"""

from __future__ import annotations

import csv
import html as html_module
import io
import json
import re

from app.core.exceptions import ParseFailed
from app.parsers.base import BaseParser, ParseContext, ParseResult, SourceFile

_ENCODINGS = ("utf-8-sig", "utf-8", "gb18030", "big5", "latin-1")


def decode_bytes(raw: bytes) -> str:
    for encoding in _ENCODINGS:
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def html_to_markdown(html: str) -> str:
    """极简 HTML → Markdown：够用即可，复杂网页建议先转正文再调用本服务。"""
    text = re.sub(r"(?is)<(script|style|head)[^>]*>.*?</\1>", "", html)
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
    text = html_module.unescape(text)
    text = re.sub(r"[ \t]+\n", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def delimited_to_markdown(text: str, delimiter: str) -> str:
    reader = csv.reader(io.StringIO(text), delimiter=delimiter)
    rows: list[list[str]] = []
    for row in reader:
        if not any((cell or "").strip() for cell in row):
            continue
        rows.append([" ".join((cell or "").split()).replace("|", "\\|") for cell in row])
        if len(rows) >= 5000:  # 防御：超大表格只取前 5000 行
            break

    if not rows:
        return ""

    width = max(len(row) for row in rows)
    rows = [row + [""] * (width - len(row)) for row in rows]
    lines = [
        "| " + " | ".join(rows[0]) + " |",
        "| " + " | ".join(["---"] * width) + " |",
    ]
    lines.extend("| " + " | ".join(row) + " |" for row in rows[1:])
    return "\n".join(lines)


def fenced(text: str, language: str) -> str:
    body = text.strip()
    return f"```{language}\n{body}\n```"


class TextParser(BaseParser):
    name = "text"
    extensions = {
        ".txt", ".md", ".markdown", ".csv", ".tsv", ".json", ".log",
        ".yaml", ".yml", ".html", ".htm", ".xml",
    }
    description = "纯文本类文件本地转换：txt / md / csv / json / yaml / html"

    async def parse(self, ctx: ParseContext, source: SourceFile) -> ParseResult:
        raw = source.path.read_bytes()
        if not raw.strip():
            raise ParseFailed("文件内容为空")

        text = decode_bytes(raw)
        extension = source.extension.lower()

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

        return ParseResult(
            markdown=markdown.strip() + "\n",
            parser=self.name,
            assets=[],
            warnings=[],
            meta={"chars": len(text), "extension": extension},
        )


def _pretty_json(text: str) -> str:
    try:
        return json.dumps(json.loads(text), ensure_ascii=False, indent=2)
    except (json.JSONDecodeError, ValueError):
        return text
