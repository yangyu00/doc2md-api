"""PDF → Markdown。

逐页判定：
- 能提出足够文本的页 → 本地按字号/加粗推断标题层级，表格用 PyMuPDF 的表格识别还原；
  页内内嵌位图抽取后调用视觉模型生成说明；
- 几乎提不出文本的页（扫描件、图片型 PDF）→ 整页渲染成 PNG 交给多模态模型 OCR。

打开文档、逐页取文本、表格识别、位图抽取都是 CPU 重活，统一在工作线程里完成；
扫描页整页渲染按「波」进行，每波最多 min(LLM_CONCURRENCY, PDF_OCR_WAVE_SIZE) 页，
渲染 → 送模型 → 释放 PNG 后再进入下一波，内存峰值与总页数无关。
模型调用与图注生成仍留在事件循环里并发执行。
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from statistics import median
from typing import Any

from app.core.exceptions import DependencyMissing, ParseFailed
from app.core.filetypes import PDF_EXTENSIONS, mime_for_extension
from app.core.offload import check_cancelled, run_cpu
from app.parsers.base import BaseParser, ParseContext, ParseResult, SourceFile
from app.parsers.embedded_images import SlotRegistry, render_slots
from app.services.prompts import PDF_PAGE_OCR_PROMPT_TEMPLATE
from app.services.vision import ImagePayload
from app.utils.markdown import clean_cell, rows_to_markdown

# 小于该字节数的位图多半是图标、分隔线或装饰，不作为插图处理
_MIN_IMAGE_BYTES = 2048

try:  # pragma: no cover - 新版 PyMuPDF 的正式包名，避免 fitz shim 的弃用告警
    import pymupdf as fitz  # type: ignore[no-redef]
except ImportError:  # pragma: no cover - 老版本回退
    try:
        import fitz  # type: ignore[no-redef]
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


@dataclass
class _PreparedPdf:
    """同步准备阶段的产物：已还原的文本页 + 待分波 OCR 的页号。

    注意这里刻意不存放扫描页 PNG：整页渲染结果按「波」生成、送模型、随即释放，
    长 PDF 的内存峰值就与总页数无关，只与每波页数有关。
    """

    page_total: int
    scanned_pages: list[int]
    sections: list[str]  # 按页号索引；扫描页先放文本层兜底，OCR 成功后覆盖
    registry: SlotRegistry


def _render_page_batch(
    source_path: Any,
    indices: list[int],
    dpi: int,
    page_total: int,
) -> list[tuple[int, ImagePayload, str]]:
    """同步渲染「一 波」扫描页；PyMuPDF Document 只在本工作线程内打开与关闭。"""
    jobs: list[tuple[int, ImagePayload, str]] = []
    document = fitz.open(str(source_path))
    try:
        for index in indices:
            check_cancelled()
            pixmap = document[index].get_pixmap(dpi=dpi, alpha=False)
            jobs.append(
                (
                    index,
                    ImagePayload(
                        data=pixmap.tobytes("png"),
                        mime="image/png",
                        label=f"pdf-page-{index + 1}",
                    ),
                    PDF_PAGE_OCR_PROMPT_TEMPLATE.format(
                        page_no=index + 1, page_total=page_total
                    ),
                )
            )
    finally:
        document.close()
    return jobs


class PdfParser(BaseParser):
    name = "pdf"
    extensions = PDF_EXTENSIONS
    description = "PDF 逐页解析：文本层本地抽取 + 表格识别，扫描页渲染后走视觉模型"

    async def parse(self, ctx: ParseContext, source: SourceFile) -> ParseResult:
        if fitz is None:
            raise DependencyMissing("未安装 PyMuPDF，无法解析 PDF 文件")

        settings = ctx.settings
        prepared = await run_cpu(self._prepare_pdf, ctx, source.path, settings)
        warnings: list[str] = []

        if prepared.scanned_pages:
            # 每波最多 wave_size 页：同时驻留的整页 PNG 数与 coroutine 数都受控，
            # 且波大小与视觉客户端的 LLM_CONCURRENCY 对齐，不会白排队。
            wave_size = max(
                1, min(settings.llm_concurrency, settings.pdf_ocr_wave_size)
            )
            ctx.logger.info(
                "PDF 共 %s 页，其中 %s 页无文本层，改走视觉模型（每波最多 %s 页）",
                prepared.page_total,
                len(prepared.scanned_pages),
                wave_size,
            )
            for start in range(0, len(prepared.scanned_pages), wave_size):
                batch_indices = prepared.scanned_pages[start : start + wave_size]
                try:
                    jobs = await run_cpu(
                        _render_page_batch,
                        source.path,
                        batch_indices,
                        settings.pdf_render_dpi,
                        prepared.page_total,
                    )
                except Exception as exc:  # noqa: BLE001 - 单波渲染失败不影响其它页
                    for index in batch_indices:
                        warnings.append(f"第 {index + 1} 页渲染失败：{exc}")
                    continue

                results = await asyncio.gather(
                    *(
                        ctx.vision.image_to_markdown(
                            payload, prompt, max_tokens=ctx.options.max_tokens
                        )
                        for _index, payload, prompt in jobs
                    ),
                    return_exceptions=True,
                )
                for (index, _payload, _prompt), result in zip(jobs, results, strict=True):
                    if isinstance(result, Exception):
                        warnings.append(f"第 {index + 1} 页 OCR 失败：{result}")
                    elif result.strip():
                        prepared.sections[index] = result
                # 释放本波 PNG；下一波开始前内存已回落
                del jobs, results

        sections = [body.strip() for body in prepared.sections if body and body.strip()]
        markdown, described = await render_slots(
            ctx, "\n\n".join(sections), prepared.registry, warnings
        )
        if markdown.strip():
            markdown = markdown.strip() + "\n"
        else:
            warnings.append("PDF 中没有提取到任何内容")

        assets = [slot.asset for slot in prepared.registry.slots]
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
                "pages": prepared.page_total,
                "scanned_pages": len(prepared.scanned_pages),
                "text_pages": prepared.page_total - len(prepared.scanned_pages),
                "render_dpi": settings.pdf_render_dpi,
                "images": len(assets),
                "described_images": described,
            },
        )

    # ------------------------------------------------- 同步 CPU 密集准备（工作线程）

    def _prepare_pdf(
        self, ctx: ParseContext, source_path: Any, settings: Any
    ) -> _PreparedPdf:
        """打开 PDF 并完成所有本地解析；Document 只在本线程内使用，出线程前关闭。"""
        check_cancelled()
        try:
            document = fitz.open(str(source_path))
        except Exception as exc:
            raise ParseFailed(f"无法打开 PDF 文件：{exc}") from exc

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
            scanned_set = set(scanned_pages)

            sections: list[str] = [""] * page_total
            for index in range(page_total):
                check_cancelled()
                if index in scanned_set:
                    # 只留文本层兜底：整页 PNG 留到分波阶段按需渲染（见 _render_page_batch）
                    sections[index] = self._render_text_page(document[index]).strip()
                    continue

                parts: list[str] = []
                body = self._render_text_page(document[index])
                if body.strip():
                    parts.append(body.strip())
                # 扫描页已整页交给视觉模型还原，不再重复抽取其内嵌位图
                if settings.pdf_extract_images:
                    parts.extend(
                        self._register_page_images(ctx, document, index, registry)
                    )
                sections[index] = "\n\n".join(parts) if parts else ""

            return _PreparedPdf(
                page_total=page_total,
                scanned_pages=scanned_pages,
                sections=sections,
                registry=registry,
            )
        finally:
            document.close()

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
