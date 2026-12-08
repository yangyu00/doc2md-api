"""docx → Markdown：结构本地解析，插图交给视觉模型写说明。

标题层级、列表、表格、正文样式全部本地还原，不依赖大模型；
文档内嵌图片抽取到产物目录后，会调用多模态模型为每张图生成一句中文说明，
以「图片引用 + 说明」的形式写进 Markdown（可用配置关闭）。
"""

from __future__ import annotations

import re
from typing import Any, Iterator

from app.core.exceptions import DependencyMissing, ParseFailed
from app.parsers.base import AssetRef, BaseParser, ParseContext, ParseResult, SourceFile
from app.parsers.embedded_images import SlotRegistry, render_slots

try:  # pragma: no cover - 依赖缺失时才走到 except
    from docx import Document
    from docx.document import Document as DocumentObject
    from docx.oxml.ns import qn
    from docx.table import Table
    from docx.text.paragraph import Paragraph
    from docx.text.run import Run

    _DOCX_AVAILABLE = True
except ImportError:  # pragma: no cover
    _DOCX_AVAILABLE = False
    DocumentObject = object  # type: ignore[assignment,misc]
    Table = object  # type: ignore[assignment,misc]
    Paragraph = object  # type: ignore[assignment,misc]
    Run = object  # type: ignore[assignment,misc]

    def qn(tag: str) -> str:  # type: ignore[misc]
        return tag


# 图片 content-type → 落盘后缀
_IMAGE_SUFFIX = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/gif": ".gif",
    "image/bmp": ".bmp",
    "image/tiff": ".tiff",
    "image/webp": ".webp",
    "image/x-emf": ".emf",
    "image/emf": ".emf",
    "image/x-wmf": ".wmf",
    "image/wmf": ".wmf",
    "image/svg+xml": ".svg",
}

# OOXML 中会用到、但 python-docx 的 nsmap 未登记的前缀，这里写全 URI 避免 KeyError
_A_NS = "http://schemas.openxmlformats.org/drawingml/2006/main"
_R_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_V_NS = "urn:schemas-microsoft-com:vml"

_HEADING_STYLE_PATTERNS = (
    re.compile(r"^heading([1-9])$"),
    re.compile(r"^标题([1-9])$"),
    re.compile(r"^title$"),
)


def _open_document(path) -> Any:
    if not _DOCX_AVAILABLE:
        raise DependencyMissing("未安装 python-docx，无法解析 docx 文件")
    try:
        return Document(str(path))
    except Exception as exc:  # noqa: BLE001
        raise ParseFailed(f"无法打开 docx 文件：{exc}") from exc


def iter_block_items(parent: Any) -> Iterator[Any]:
    """按文档流顺序产出 Paragraph 与 Table，保证段落和表格的先后关系不被打乱。"""
    if isinstance(parent, DocumentObject):
        parent_element = parent.element.body
    else:
        parent_element = parent._tc

    for child in parent_element.iterchildren():
        if child.tag == qn("w:p"):
            yield Paragraph(child, parent)
        elif child.tag == qn("w:tbl"):
            yield Table(child, parent)


def _compact_style_name(paragraph: Any) -> str:
    style = getattr(paragraph, "style", None)
    name = (getattr(style, "name", "") or "").strip()
    return re.sub(r"\s+", "", name.lower())


def heading_level(paragraph: Any) -> int:
    """返回标题级别，非标题返回 0。"""
    compact = _compact_style_name(paragraph)
    for pattern in _HEADING_STYLE_PATTERNS:
        match = pattern.match(compact)
        if match:
            groups = match.groups()
            return int(groups[0]) if groups and groups[0] else 1

    # 兜底：直接读段落 XML 里的 outlineLvl（Word 大纲级别，0 起）
    element = getattr(paragraph, "_p", None)
    properties = getattr(element, "pPr", None) if element is not None else None
    if properties is not None:
        outline = properties.find(qn("w:outlineLvl"))
        if outline is not None:
            raw = outline.get(qn("w:val"))
            if raw is not None and raw.strip().isdigit():
                return max(1, min(int(raw) + 1, 9))
    return 0


def list_marker(paragraph: Any) -> str:
    """判断段落是否属于列表：返回 '-'(无序) / '1.'(有序) / ''(非列表)。

    列表特征可能来自三个地方，需要依次检查：
    1. 段落自身 XML 里的 w:numPr；
    2. 段落所用样式定义里的 w:numPr（Word 内置的 List Bullet / List Number 走这里）；
    3. 样式名里的关键字（中文模板会写成「列表段落」「项目符号」等）。
    """
    compact = _compact_style_name(paragraph)
    numbered = ("number" in compact) or ("编号" in compact) or ("ordered" in compact)
    bulleted = ("bullet" in compact) or ("列表" in compact) or ("项目符号" in compact)

    element = getattr(paragraph, "_p", None)
    properties = getattr(element, "pPr", None) if element is not None else None
    has_numbering = properties is not None and properties.find(qn("w:numPr")) is not None

    if not has_numbering and not numbered and not bulleted:
        style = getattr(paragraph, "style", None)
        style_element = getattr(style, "_element", None) if style is not None else None
        if style_element is not None:
            style_properties = style_element.find(qn("w:pPr"))
            has_numbering = (
                style_properties is not None
                and style_properties.find(qn("w:numPr")) is not None
            )

    if not (has_numbering or numbered or bulleted):
        return ""
    return "1." if numbered else "-"


def _run_markdown(run: Any) -> str:
    text = run.text or ""
    if not text.strip():
        return text
    bold = bool(run.bold)
    italic = bool(run.italic)
    if bold and italic:
        return f"***{text}***"
    if bold:
        return f"**{text}**"
    if italic:
        return f"*{text}*"
    return text


def paragraph_markdown(paragraph: Any) -> str:
    """把段落转成行内 Markdown，包含加粗、斜体与超链接文字。"""
    pieces: list[str] = []
    element = getattr(paragraph, "_p", None)
    if element is None:
        return (paragraph.text or "").strip()

    for child in element.iterchildren():
        if child.tag == qn("w:r"):
            pieces.append(_run_markdown(Run(child, paragraph)))
        elif child.tag == qn("w:hyperlink"):
            link_text = "".join(node.text or "" for node in child.iter(qn("w:t")))
            if link_text:
                pieces.append(link_text)

    text = "".join(pieces)
    if not text.strip():
        text = paragraph.text or ""
    return text.strip()


def clean_cell(text: str) -> str:
    flat = " ".join((text or "").split())
    return flat.replace("|", "\\|")


def rows_to_markdown(rows: list[list[str]]) -> str:
    """把二维单元格数据渲染成标准 Markdown 表格。"""
    if not rows:
        return ""
    width = max((len(row) for row in rows), default=0)
    if width == 0:
        return ""
    padded = [list(row) + [""] * (width - len(row)) for row in rows]
    if not any(any(cell.strip() for cell in row) for row in padded):
        return ""

    lines = [
        "| " + " | ".join(padded[0]) + " |",
        "| " + " | ".join(["---"] * width) + " |",
    ]
    for row in padded[1:]:
        lines.append("| " + " | ".join(row) + " |")
    return "\n".join(lines)


def table_to_markdown(table: Any) -> str:
    rows = [[clean_cell(cell.text) for cell in row.cells] for row in table.rows]
    return rows_to_markdown(rows)


def iter_image_refs(paragraph: Any) -> Iterator[tuple[str, bytes, str]]:
    """产出段落里的内嵌图片： (rId, 二进制, content-type)。"""
    seen: set[str] = set()
    part = getattr(paragraph, "part", None)
    if part is None:
        return

    candidates: list[str] = []
    element = getattr(paragraph, "_p", None)
    if element is None:
        return

    # DrawingML：<a:blip r:embed="rIdX">
    for blip in element.iter(f"{{{_A_NS}}}blip"):
        rid = blip.get(f"{{{_R_NS}}}embed") or blip.get(f"{{{_R_NS}}}link")
        if rid:
            candidates.append(rid)
    # VML 老式图片：<v:imagedata r:id="rIdX">
    for imagedata in element.iter(f"{{{_V_NS}}}imagedata"):
        rid = imagedata.get(f"{{{_R_NS}}}id")
        if rid:
            candidates.append(rid)

    for rid in candidates:
        if rid in seen:
            continue
        seen.add(rid)
        related = getattr(part, "related_parts", {}) or {}
        target = related.get(rid)
        if target is None:
            continue
        blob = getattr(target, "blob", None)
        if not blob:
            continue
        content_type = getattr(target, "content_type", "") or "image/png"
        yield rid, blob, content_type


class DocxParser(BaseParser):
    name = "docx"
    extensions = {".docx", ".docm"}
    description = "Word 文档本地解析：标题层级、列表、表格、插图、正文样式"

    async def parse(self, ctx: ParseContext, source: SourceFile) -> ParseResult:
        document = _open_document(source.path)

        lines: list[str] = []
        registry = SlotRegistry()
        warnings: list[str] = []
        meta: dict[str, Any] = {"paragraphs": 0, "tables": 0, "images": 0}

        for block in iter_block_items(document):
            if isinstance(block, Paragraph):
                markdown = self._paragraph_to_markdown(ctx, block, registry)
                meta["paragraphs"] += 1
            elif isinstance(block, Table):
                markdown = table_to_markdown(block)
                meta["tables"] += 1
            else:  # pragma: no cover - 理论上不会出现
                continue

            if markdown.strip():
                lines.append(markdown.strip())

        if not lines:
            warnings.append("文档中没有可提取的文本内容")

        raw = "\n\n".join(lines).strip()
        markdown, described = await render_slots(ctx, raw, registry, warnings)

        assets: list[AssetRef] = [slot.asset for slot in registry.slots]
        meta["images"] = len(assets)
        meta["described_images"] = described
        if assets and not ctx.options.describe_images:
            warnings.append("已关闭插图说明（describe_images=false），Markdown 中仅保留图片引用")

        return ParseResult(
            markdown=markdown.strip() + "\n",
            parser=self.name,
            assets=assets,
            warnings=warnings,
            meta=meta,
        )

    def _paragraph_to_markdown(
        self, ctx: ParseContext, paragraph: Any, registry: SlotRegistry
    ) -> str:
        """段落转 Markdown；遇到内嵌图片只登记占位符，说明留到解析结束后统一生成。"""
        text = paragraph_markdown(paragraph)
        image_tokens: list[str] = []

        if ctx.settings.docx_extract_images:
            for _rid, blob, content_type in iter_image_refs(paragraph):
                suffix = _IMAGE_SUFFIX.get(content_type.lower(), ".png")
                mime = content_type if content_type else "image/png"
                asset = ctx.store.save_asset(blob, suffix, mime, stem="docx-image")
                image_tokens.append(registry.register(asset, blob, mime))

        if not text and not image_tokens:
            return ""

        level = heading_level(paragraph)
        if level and text:
            # 标题段一般不挂图；若确实有，放在标题下方，避免破坏层级结构
            head = f"{'#' * level} {text}"
            return "\n\n".join([head] + image_tokens) if image_tokens else head

        marker = list_marker(paragraph)
        if marker and text:
            rest = "\n\n".join(image_tokens)
            return f"{marker} {text}" + (f"\n\n{rest}" if rest else "")

        return "\n\n".join(([text] if text else []) + image_tokens)
