"""图片 → Markdown：交给多模态视觉大模型。

长图按最长边切片后并发调用，最后按片序拼接，避免模型「只看开头」。
"""

from __future__ import annotations

import asyncio

from app.config import Settings
from app.parsers.base import BaseParser, ParseContext, ParseResult, SourceFile
from app.services.prompts import IMAGE_SLICE_PROMPT_TEMPLATE, IMAGE_TO_MARKDOWN_PROMPT
from app.services.vision import ImagePayload
from app.utils.imaging import load_image, plan_slices, render_slice


class ImageParser(BaseParser):
    name = "image"
    extensions = {
        ".png", ".jpg", ".jpeg", ".webp", ".bmp", ".gif", ".tif", ".tiff", ".ico", ".avif",
    }
    description = "图片经多模态大模型解析为 Markdown，长图自动切片"

    async def parse(self, ctx: ParseContext, source: SourceFile) -> ParseResult:
        settings: Settings = ctx.settings
        data = source.path.read_bytes()
        image, image_meta = load_image(data)

        boxes = plan_slices(
            image.width,
            image.height,
            settings.image_max_edge,
            settings.image_slice_overlap,
        )
        warnings: list[str] = []
        if int(image_meta.get("frames", 1) or 1) > 1:
            warnings.append(
                f"输入为多帧图片，仅解析了第一帧（共 {image_meta['frames']} 帧）"
            )

        if len(boxes) == 1:
            payload = ImagePayload(
                data=render_slice(image, boxes[0]),
                mime="image/png",
                label=source.filename,
            )
            markdown = await ctx.vision.image_to_markdown(
                payload, IMAGE_TO_MARKDOWN_PROMPT, max_tokens=ctx.options.max_tokens
            )
        else:
            ctx.logger.info(
                "长图切片：%sx%s → %s 片", image.width, image.height, len(boxes)
            )
            tasks = []
            for index, box in enumerate(boxes, start=1):
                payload = ImagePayload(
                    data=render_slice(image, box),
                    mime="image/png",
                    label=f"{source.filename}#slice{index}",
                )
                prompt = IMAGE_SLICE_PROMPT_TEMPLATE.format(index=index, total=len(boxes))
                tasks.append(
                    ctx.vision.image_to_markdown(
                        payload, prompt, max_tokens=ctx.options.max_tokens
                    )
                )

            results = await asyncio.gather(*tasks, return_exceptions=True)
            pieces: list[str] = []
            for index, result in enumerate(results, start=1):
                if isinstance(result, Exception):
                    warnings.append(f"第 {index}/{len(boxes)} 片解析失败：{result}")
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
                "width": image.width,
                "height": image.height,
                "slices": len(boxes),
                "max_edge": settings.image_max_edge,
                "source_format": image_meta.get("format", ""),
                "source_mode": image_meta.get("source_mode", ""),
                "frames": image_meta.get("frames", 1),
            },
        )
