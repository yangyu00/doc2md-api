"""文档内嵌图片的说明生成。

把「图片字节 → 一句中文说明」这步从各解析器里抽出来，统一负责三件事：

- 请求内按内容指纹缓存，同一张图（含一篇文档里重复出现的插图）只调用一次模型；
- 多张图并发调用，并发上限由视觉客户端自身的信号量（LLM_CONCURRENCY）控制；
- 单张失败只降级为「无说明」，记一条 warning，不打断整篇解析。
"""

from __future__ import annotations

import asyncio
import hashlib
import re
from collections.abc import Callable, Sequence

from app.core.offload import check_cancelled, run_cpu
from app.services.prompts import DOCUMENT_IMAGE_CAPTION_PROMPT
from app.services.vision import ImagePayload, VisionClient

# 模型偶尔会自作主张补前缀，这里统一清掉
_PREFIX_PATTERN = re.compile(
    r"^\s*(?:图片说明|插图说明|图注|说明|caption)\s*[:：]?\s*", re.IGNORECASE
)
# 说明过长时截断，避免个别模型输出整段分析
_MAX_CAPTION_CHARS = 120


def _digest(data: bytes) -> str:
    return hashlib.sha1(data).hexdigest()


def _digest_items(items: Sequence[tuple[bytes, str, str]]) -> list[str]:
    """一次性算完所有图片的 sha1，避免大图字节在事件循环里做哈希。"""
    check_cancelled()
    return [_digest(data) for data, _mime, _label in items]


def clean_caption(text: str) -> str:
    """压平换行、去前缀与方括号，超长截断。"""
    flat = " ".join((text or "").split())
    flat = _PREFIX_PATTERN.sub("", flat).strip()
    flat = flat.replace("[", "").replace("]", "").strip()
    if len(flat) > _MAX_CAPTION_CHARS:
        flat = flat[:_MAX_CAPTION_CHARS].rstrip() + "…"
    return flat


class ImageCaptioner:
    """一次解析过程中的插图说明生成器。"""

    def __init__(
        self,
        vision: VisionClient,
        *,
        enabled: bool = True,
        max_tokens: int = 200,
        prompt: str = DOCUMENT_IMAGE_CAPTION_PROMPT,
        warn: Callable[[str], None] | None = None,
    ) -> None:
        self._vision = vision
        self._enabled = enabled
        self._max_tokens = max_tokens
        self._prompt = prompt
        self._warn = warn or (lambda _message: None)
        self._cache: dict[str, str] = {}

    async def describe_many(
        self, items: Sequence[tuple[bytes, str, str]]
    ) -> list[str]:
        """按输入顺序返回每张图的说明；未启用时统一返回空串。

        items 每项为 (图片字节, mime, 标签)。相同内容的图片只调用一次模型。
        """
        if not self._enabled or not items:
            return ["" for _ in items]

        digests = await run_cpu(_digest_items, items)
        pending: dict[str, tuple[bytes, str, str]] = {}
        for key, (data, mime, label) in zip(digests, items, strict=True):
            if key in self._cache or key in pending:
                continue
            pending[key] = (data, mime, label)

        if pending:
            keys = list(pending)
            results = await asyncio.gather(
                *(self._describe_one(pending[key]) for key in keys),
                return_exceptions=True,
            )
            for key, result in zip(keys, results, strict=True):
                if isinstance(result, BaseException):
                    self._warn(f"插图说明生成失败：{result}")
                    self._cache[key] = ""
                else:
                    self._cache[key] = result

        return [self._cache.get(key, "") for key in digests]

    async def _describe_one(self, item: tuple[bytes, str, str]) -> str:
        data, mime, label = item
        payload = ImagePayload(data=data, mime=mime or "image/png", label=label)
        text = await self._vision.image_to_markdown(
            payload, self._prompt, max_tokens=self._max_tokens
        )
        return clean_caption(text)
