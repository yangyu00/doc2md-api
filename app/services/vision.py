"""多模态大模型客户端。

对外只暴露一个能力：给定「一张图 + 一段提示词」，返回 Markdown 文本。

- 默认走 OpenAI 兼容协议（POST /chat/completions，图片以 data URI 放在 image_url 里），
  可以对接 vLLM、LM Studio、Ollama、以及各云厂商的兼容网关；
- LLM_PROVIDER=mock 时使用本地占位实现，便于在没有模型的环境里跑通全链路。
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Any

from app.config import Settings
from app.core.exceptions import DependencyMissing, Doc2MdError, UpstreamModelError
from app.core.logging import get_logger
from app.core.offload import check_cancelled, run_cpu

logger = get_logger(__name__)


@dataclass(frozen=True)
class ImagePayload:
    """一次要送进模型的图片。"""

    data: bytes
    mime: str = "image/png"
    label: str = ""

    @property
    def data_uri(self) -> str:
        encoded = base64.b64encode(self.data).decode("ascii")
        return f"data:{self.mime};base64,{encoded}"

    @property
    def digest(self) -> str:
        return hashlib.sha1(self.data).hexdigest()[:12]

    @property
    def size(self) -> int:
        return len(self.data)


def _build_messages(image: ImagePayload, prompt: str) -> list[dict[str, Any]]:
    """构造请求体；图片转 data URI 的 base64 编码放到工作线程，避免阻塞事件循环。"""
    check_cancelled()
    return [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": prompt},
                {"type": "image_url", "image_url": {"url": image.data_uri}},
            ],
        }
    ]


class VisionClient(ABC):
    """视觉模型客户端接口。"""

    name: str = "base"
    model: str = ""

    @abstractmethod
    async def image_to_markdown(
        self,
        image: ImagePayload,
        prompt: str,
        *,
        max_tokens: int | None = None,
    ) -> str:
        """把一张图按提示词转成 Markdown 文本。"""

    async def aclose(self) -> None:  # noqa: B027 - 刻意提供空的默认实现，子类按需覆盖
        """释放底层资源；默认无操作，便于测试里的假客户端直接继承。"""


class OpenAIVisionClient(VisionClient):
    """OpenAI 兼容协议的视觉客户端。"""

    name = "openai-compatible"

    def __init__(self, settings: Settings) -> None:
        try:
            from openai import AsyncOpenAI
        except ImportError as exc:  # pragma: no cover - 依赖缺失时才触发
            raise DependencyMissing("未安装 openai 包，无法调用多模态模型") from exc

        self._settings = settings
        self.model = settings.llm_model
        self._client = AsyncOpenAI(
            base_url=settings.llm_base_url or None,
            api_key=settings.llm_api_key or "EMPTY",
            timeout=settings.llm_timeout,
            max_retries=0,  # 重试统一由本层控制，便于记录日志
        )
        self._semaphore = asyncio.Semaphore(max(1, settings.llm_concurrency))

    async def aclose(self) -> None:
        await self._client.close()

    async def image_to_markdown(
        self,
        image: ImagePayload,
        prompt: str,
        *,
        max_tokens: int | None = None,
    ) -> str:
        messages = await run_cpu(_build_messages, image, prompt)
        attempts = max(1, self._settings.llm_max_retries + 1)
        last_error: BaseException | None = None

        for attempt in range(1, attempts + 1):
            try:
                async with self._semaphore:
                    response = await self._client.chat.completions.create(
                        model=self.model,
                        messages=messages,
                        temperature=self._settings.llm_temperature,
                        max_tokens=max_tokens or self._settings.llm_max_tokens,
                    )
                text = _extract_message_text(response)
                if text.strip():
                    return text.strip()
                last_error = UpstreamModelError("多模态模型返回了空内容")
                logger.warning("模型返回空内容（第 %s/%s 次）", attempt, attempts)
            except asyncio.CancelledError:
                raise
            except Doc2MdError:
                raise
            except Exception as exc:  # noqa: BLE001 - 需要把任意 SDK 异常统一包装
                last_error = exc
                logger.warning("模型调用失败（第 %s/%s 次）：%s", attempt, attempts, exc)

            if attempt < attempts:
                await asyncio.sleep(min(2 ** (attempt - 1), 8))

        if isinstance(last_error, Doc2MdError):
            raise last_error
        raise UpstreamModelError(f"多模态模型调用失败：{last_error}") from last_error


class MockVisionClient(VisionClient):
    """无模型环境下的占位实现，仅用于自测链路连通性。"""

    name = "mock"
    model = "mock-vision"

    async def image_to_markdown(
        self,
        image: ImagePayload,
        prompt: str,
        *,
        max_tokens: int | None = None,
    ) -> str:
        await asyncio.sleep(0)
        return (
            "### mock 解析结果\n\n"
            f"- 输入图片：{image.label or '未命名'}\n"
            f"- MIME：{image.mime}\n"
            f"- 字节数：{image.size}\n"
            f"- 内容指纹：{image.digest}\n"
            f"- 提示词长度：{len(prompt)}\n"
        )


def _extract_message_text(response: Any) -> str:
    """兼容 str / 多段 list 两种 content 返回形式。"""
    choices = getattr(response, "choices", None) or []
    if not choices:
        return ""
    message = getattr(choices[0], "message", None)
    if message is None:
        return ""
    content = getattr(message, "content", None)
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, dict):
                parts.append(str(item.get("text", "")))
            else:
                parts.append(str(getattr(item, "text", "")))
        return "".join(parts)
    if content is None:
        return ""
    return str(content)


def build_vision_client(settings: Settings) -> VisionClient:
    """按配置构造视觉客户端。"""
    provider = (settings.llm_provider or "openai").lower()
    if provider in {"mock", "dummy", "null", "off"}:
        logger.warning("LLM_PROVIDER=%s，使用 mock 视觉模型（仅用于链路自测）", provider)
        return MockVisionClient()
    logger.info(
        "视觉模型已就绪：base_url=%s model=%s concurrency=%s",
        settings.llm_base_url,
        settings.llm_model,
        settings.llm_concurrency,
    )
    return OpenAIVisionClient(settings)
