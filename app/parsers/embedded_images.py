"""文档内嵌图片的占位登记与说明渲染（docx / pdf 共用）。

解析器在生成文本时不必等待模型：先给每张内嵌图片登记一个占位符写进文本，
等整篇结构解析完，再并发生成说明，最后一次性把占位符替换成
「图片引用 + 说明文字」。这样既保持段落与图片的先后顺序，又避免逐张串行调用模型。
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from app.core.offload import check_cancelled, run_cpu
from app.parsers.base import AssetRef, ParseContext
from app.services.captions import ImageCaptioner

# 占位符用 NUL 包裹，正常文档文本不会出现该字符
TOKEN_TEMPLATE = "\x00img:{index}\x00"
TOKEN_PATTERN = re.compile(r"\x00img:(\d+)\x00")


@dataclass
class ImageSlot:
    """一张已落盘、待写说明的内嵌图片。"""

    token: str
    asset: AssetRef
    data: bytes
    mime: str


class SlotRegistry:
    """按登记顺序分配占位符。"""

    def __init__(self) -> None:
        self.slots: list[ImageSlot] = []

    def register(self, asset: AssetRef, data: bytes, mime: str) -> str:
        token = TOKEN_TEMPLATE.format(index=len(self.slots))
        self.slots.append(
            ImageSlot(token=token, asset=asset, data=data, mime=mime or "image/png")
        )
        return token


def _replace_tokens(raw: str, replacements: dict[str, str]) -> str:
    """大文本上的正则替换也放到工作线程，避免长文档占住事件循环。"""
    check_cancelled()
    return TOKEN_PATTERN.sub(lambda match: replacements.get(match.group(0), ""), raw)


async def render_slots(
    ctx: ParseContext, raw: str, registry: SlotRegistry, warnings: list[str]
) -> tuple[str, int]:
    """把文本中的占位符替换为图片引用；开启说明时再附上模型生成的一句话。

    返回 (替换后的文本, 成功生成说明的图片数)。
    说明生成失败不影响整篇解析：该图只保留图片引用，warning 里记录原因。
    """
    slots = registry.slots
    if not slots:
        return raw, 0

    captioner = ImageCaptioner(
        ctx.vision,
        enabled=ctx.options.describe_images,
        max_tokens=ctx.settings.image_caption_max_tokens,
        warn=warnings.append,
    )
    captions = await captioner.describe_many(
        [(slot.data, slot.mime, slot.asset.name) for slot in slots]
    )

    replacements: dict[str, str] = {}
    described = 0
    for number, (slot, caption) in enumerate(zip(slots, captions, strict=True), start=1):
        label = f"图 {number}"
        picture = f"![{label}]({slot.asset.path})"
        if caption:
            described += 1
            replacements[slot.token] = f"{picture}\n\n*{label}：{caption}*"
        else:
            replacements[slot.token] = picture

    markdown = await run_cpu(_replace_tokens, raw, replacements)
    return markdown, described
