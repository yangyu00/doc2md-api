"""图片 → Markdown：交给多模态视觉大模型。

长图按最长边切片后并发调用，最后按片序拼接，避免模型「只看开头」。
读盘、解码、alpha 合成、逐片 PNG 编码都是 CPU 重活，统一在工作线程里做完，
事件循环只负责并发等待模型返回。
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from app.core.filetypes import IMAGE_EXTENSIONS
from app.core.offload import check_cancelled, run_cpu
from app.parsers.base import BaseParser, ParseContext, ParseResult, SourceFile
from app.services.prompts import IMAGE_SLICE_PROMPT_TEMPLATE, IMAGE_TO_MARKDOWN_PROMPT
from app.services.vision import ImagePayload
from app.utils.imaging import load_image, plan_slices, render_slice


@dataclass
class _PreparedImage:
    """一次同步预处理的产物：待送模型的图片与提示词。"""

    payloads: list[ImagePayload]
    prompts: list[str]
    width: int
    height: int
    slices: int
    image_meta: dict[str, Any]
    warnings: list[str] = field(default_factory=list)


def _prepare_image(
    path: Path, filename: str, max_edge: int, overlap: float
) -> _PreparedImage:
    """同步 CPU 密集段：读盘 → 解码 → 规划切片 → 逐片编码 PNG。"""
    check_cancelled()
    data = path.read_bytes()
    image, image_meta = load_image(data)
    check_cancelled()

    boxes = plan_slices(image.width, image.height, max_edge, overlap)
    warnings: list[str] = []
    if int(image_meta.get("frames", 1) or 1) > 1:
        warnings.append(
            f"输入为多帧图片，仅解析了第一帧（共 {image_meta['frames']} 帧）"
        )

    multiple = len(boxes) > 1
    payloads: list[ImagePayload] = []
    prompts: list[str] = []
    for index, box in enumerate(boxes, start=1):
        check_cancelled()
        payloads.append(
            ImagePayload(
                data=render_slice(image, box),
                mime="image/png",
                label=f"{filename}#slice{index}" if multiple else filename,
            )
        )
        prompts.append(
            IMAGE_SLICE_PROMPT_TEMPLATE.format(index=index, total=len(boxes))
            if multiple
            else IMAGE_TO_MARKDOWN_PROMPT
        )

    return _PreparedImage(
        payloads=payloads,
        prompts=prompts,
        width=image.width,
        height=image.height,
        slices=len(boxes),
        image_meta=image_meta,
        warnings=warnings,
    )


class ImageParser(BaseParser):
    name = "image"
    extensions = IMAGE_EXTENSIONS
    description = "图片经多模态大模型解析为 Markdown，长图自动切片"

    async def parse(self, ctx: ParseContext, source: SourceFile) -> ParseResult:
        settings = ctx.settings
        prepared = await run_cpu(
            _prepare_image,
            source.path,
            source.filename,
            settings.image_max_edge,
            settings.image_slice_overlap,
        )
        warnings = list(prepared.warnings)

        if prepared.slices == 1:
            # 单片失败按原语义直接向上抛（502），不做降级拼接
            markdown = await ctx.vision.image_to_markdown(
                prepared.payloads[0],
                prepared.prompts[0],
                max_tokens=ctx.options.max_tokens,
            )
        else:
            ctx.logger.info(
                "长图切片：%sx%s → %s 片", prepared.width, prepared.height, prepared.slices
            )
            tasks = [
                ctx.vision.image_to_markdown(
                    payload, prompt, max_tokens=ctx.options.max_tokens
                )
                for payload, prompt in zip(prepared.payloads, prepared.prompts, strict=True)
            ]
            results = await asyncio.gather(*tasks, return_exceptions=True)
            pieces: list[str] = []
            for index, result in enumerate(results, start=1):
                if isinstance(result, Exception):
                    warnings.append(f"第 {index}/{prepared.slices} 片解析失败：{result}")
                    continue
                if result.strip():
                    pieces.append(result.strip())
            markdown = "\n\n".join(pieces)

        if not markdown.strip():
            warnings.append("模型未返回任何内容")

        return ParseResult(
            markdown=markdown.strip() + "\n",
            parser=self.name,
            assets=[],
            warnings=warnings,
            meta={
                "width": prepared.width,
                "height": prepared.height,
                "slices": prepared.slices,
                "max_edge": settings.image_max_edge,
                "source_format": prepared.image_meta.get("format", ""),
                "source_mode": prepared.image_meta.get("source_mode", ""),
                "frames": prepared.image_meta.get("frames", 1),
            },
        )
