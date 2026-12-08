"""PDF → Markdown。

逐页判定：
- 能提出足够文本的页 → 本地按字号/加粗推断标题层级，表格用 PyMuPDF 的表格识别还原；
  页内内嵌位图抽取后调用视觉模型生成说明；
- 几乎提不出文本的页（扫描件、图片型 PDF）→ 整页渲染成 PNG 交给多模态模型 OCR。
"""

from __future__ import annotations

import asyncio
from statistics import median
from typing import Any

from app.core.exceptions import DependencyMissing, ParseFailed
from app.core.filetypes import mime_for_extension
from app.parsers.base import BaseParser, ParseContext, ParseResult, SourceFile
from app.parsers.docx import clean_cell, rows_to_markdown
from app.parsers.embedded_images import SlotRegistry, render_slots
from app.services.prompts import PDF_PAGE_OCR_PROMPT_TEMPLATE
from app.services.vision import ImagePayload

# 小于该字节数的位图多半是图标、分隔线或装饰，不作为插图处理
_MIN_IMAGE_BYTES = 2048

try:  # pragma: no cover
    import fitz  # PyMuPDF
except ImportError:  # pragma: no cover
    try:
        import pymupdf as fitz  # type: ignore[no-redef]
    except ImportError:
        fitz = None  # type: ignore[assignment]


def heading_level_for(ratio: float, bold_ratio: float, length: int) -> int:
    """按「字号相对正文中位数的倍率 + 加粗占比」推断标题级别，0 表示正文。"""
    if length > 60:
        return 0
    if ratio >= 1.8:
        return 1
    if ratio >= 1.5:
        return 2
    if ratio >= 1.2:
        return 3
    if ratio >= 1.08 and bold_ratio >= 0.6:
        return 3
    return 0


def _rect_center_inside(container: Any, rect: Any) -> bool:
    center = fitz.Point((rect.x0 + rect.x1) / 2.0, (rect.y0 + rect.y1) / 2.0)
    return bool(container.contains(center))


class PdfParser(BaseParser):
    name = "pdf"
    extensions = {".pdf"}
    description = "PDF 逐页解析：文本层本地抽取 + 表格识别，扫描页渲染后走视觉模型"

    async def parse(self, ctx: ParseContext, source: SourceFile) -> ParseResult:
        if fitz is None:
            raise DependencyMissing("未安装 PyMuPDF，无法解析 PDF 文件")

        settings = ctx.settings
        try:
            document = fitz.open(str(source.path))
        except Exception as exc:  # noqa: BLE001
            raise ParseFailed(f"无法打开 PDF 文件：{exc}") from exc

        warnings: list[str] = []
        registry = SlotRegistry()

        try:
            page_total = document.page_count
            if page_total == 0:
                raise ParseFailed("PDF 中没有任何页面")

            page_texts = [(page.get_text("text") or "").strip() for page in document]
            scanned_pages = [
                index
                for index, text in enumerate(page_texts)
                if len(text) < settings.pdf_text_min_chars
            ]

            ocr_pages: dict[int, str] = {}
            if scanned_pages:
                ctx.logger.info(
                    "PDF 共 %s 页，其中 %s 页无文本层，改走视觉模型",
                    page_total,
                    len(scanned_pages),
                )
                results = await asyncio.gather(
                    *(
                        self._ocr_page(ctx, document, index, page_total)
                        for index in scanned_pages
                    ),
                    return_exceptions=True,
                )
                for index, result in zip(scanned_pages, results):
                    if isinstance(result, Exception):
                        warnings.append(f"第 {index + 1} 页 OCR 失败：{result}")
                    else:
                        ocr_pages[index] = result

            scanned_set = set(scanned_pages)
            sections: list[str] = []
            for index in range(page_total):
                body = ocr_pages.get(index) or self._render_text_page(document[index])
                parts = [body.strip()] if body.strip() else []
                # 扫描页已整页交给视觉模型还原，不再重复抽取其内嵌位图
                if settings.pdf_extract_images and index not in scanned_set:
                    parts.extend(self._register_page_images(ctx, document, index, registry))
                if parts:
                    sections.append("\n\n".join(parts))

            markdown, described = await render_slots(
                ctx, "\n\n".join(sections), registry, warnings
            )
            if markdown.strip():
                markdown = markdown.strip() + "\n"
            else:
                warnings.append("PDF 中没有提取到任何内容")

            assets = [slot.asset for slot in registry.slots]
            if assets and not ctx.options.describe_images:
                warnings.append(
                    "已关闭插图说明（describe_images=false），Markdown 中仅保留图片引用"
                )

            return ParseResult(
                markdown=markdown,
                parser=self.name,
                assets=assets,
                warnings=warnings,
                meta={
                    "pages": page_total,
                    "scanned_pages": len(scanned_pages),
                    "text_pages": page_total - len(scanned_pages),
                    "render_dpi": settings.pdf_render_dpi,
                    "images": len(assets),
                    "described_images": described,
                },
            )
        finally:
            document.close()

    # ------------------------------------------------------------ 扫描页 OCR

    async def _ocr_page(
        self, ctx: ParseContext, document: Any, page_index: int, page_total: int
    ) -> str:
        page = document[page_index]
        pixmap = page.get_pixmap(dpi=ctx.settings.pdf_render_dpi, alpha=False)
        payload = ImagePayload(
            data=pixmap.tobytes("png"),
            mime="image/png",
            label=f"pdf-page-{page_index + 1}",
        )
        prompt = PDF_PAGE_OCR_PROMPT_TEMPLATE.format(
            page_no=page_index + 1, page_total=page_total
        )
        return await ctx.vision.image_to_markdown(
            payload, prompt, max_tokens=ctx.options.max_tokens
        )

    # ------------------------------------------------------------ 文本页还原

    @staticmethod
    def _render_text_page(page: Any) -> str:
        try:
            data = page.get_text("dict")
        except Exception:  # noqa: BLE001
            return (page.get_text("text") or "").strip()

        blocks = [block for block in data.get("blocks", []) if block.get("type") == 0]
        sizes = [
            float(span.get("size", 0) or 0)
            for block in blocks
            for line in block.get("lines", [])
            for span in line.get("spans", [])
            if (span.get("text") or "").strip()
        ]
        base_size = median(sizes) if sizes else 12.0

        tables = PdfParser._page_tables(page)
        table_rects = [rect for rect, _ in tables]

        items: list[tuple[float, int, str]] = []
        for block in blocks:
            bbox = block.get("bbox") or (0.0, 0.0, 0.0, 0.0)
            rect = fitz.Rect(*bbox[:4])
            if any(_rect_center_inside(table_rect, rect) for table_rect in table_rects):
                continue
            markdown = PdfParser._block_to_markdown(block, base_size)
            if markdown:
                items.append((float(rect.y0), 1, markdown))

        for rect, markdown in tables:
            items.append((float(rect.y0), 0, markdown))

        items.sort(key=lambda item: (round(item[0], 1), item[1]))
        return "\n\n".join(markdown for _, _, markdown in items).strip()

    @staticmethod
    def _block_to_markdown(block: dict[str, Any], base_size: float) -> str:
        line_texts: list[str] = []
        max_size = 0.0
        bold_chars = 0
        total_chars = 0

        for line in block.get("lines", []):
            buffer = ""
            for span in line.get("spans", []):
                span_text = span.get("text") or ""
                buffer += span_text
                stripped = span_text.strip()
                if stripped:
                    max_size = max(max_size, float(span.get("size", 0) or 0))
                    total_chars += len(stripped)
                    if int(span.get("flags", 0) or 0) & 16:
                        bold_chars += len(stripped)
            buffer = buffer.strip()
            if buffer:
                line_texts.append(buffer)

        if not line_texts:
            return ""

        text = "\n".join(line_texts).strip()
        if not text:
            return ""

        compact = " ".join(text.split())
        ratio = (max_size / base_size) if base_size else 1.0
        bold_ratio = (bold_chars / total_chars) if total_chars else 0.0
        level = heading_level_for(ratio, bold_ratio, len(compact))
        return f"{'#' * level} {compact}" if level else text

    @staticmethod
    def _page_tables(page: Any) -> list[tuple[Any, str]]:
        """用 PyMuPDF 自带的表格识别还原页面表格；不可用时静默降级。"""
        try:
            finder = page.find_tables()
        except Exception:  # noqa: BLE001
            return []

        results: list[tuple[Any, str]] = []
        for table in getattr(finder, "tables", []) or []:
            try:
                rows = table.extract()
                rect = fitz.Rect(table.bbox)
            except Exception:  # noqa: BLE001
                continue
            markdown = rows_to_markdown(
                [[clean_cell(cell or "") for cell in row] for row in rows]
            )
            if markdown:
                results.append((rect, markdown))
        return results

    # ------------------------------------------------------------ 内嵌图片

    @staticmethod
    def _register_page_images(
        ctx: ParseContext,
        document: Any,
        page_index: int,
        registry: SlotRegistry,
    ) -> list[str]:
        """抽取该页内嵌位图并登记占位符，返回按顺序排列的占位符列表。"""
        tokens: list[str] = []
        try:
            infos = document[page_index].get_images(full=True)
        except Exception:  # noqa: BLE001
            return tokens

        limit = max(1, ctx.settings.pdf_image_max_per_page)
        for info in infos[:limit]:
            xref = info[0]
            try:
                payload = document.extract_image(xref)
            except Exception:  # noqa: BLE001
                continue
            blob = payload.get("image")
            if not blob or len(blob) < _MIN_IMAGE_BYTES:
                continue
            extension = (payload.get("ext") or "png").lower()
            suffix = f".{extension}"
            mime = mime_for_extension(suffix)
            if mime == "application/octet-stream":
                mime = f"image/{extension}"
            asset = ctx.store.save_asset(
                blob, suffix, mime, stem=f"pdf-p{page_index + 1}-image"
            )
            tokens.append(registry.register(asset, blob, mime))
        return tokens
