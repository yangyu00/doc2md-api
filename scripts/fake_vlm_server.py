"""最小 OpenAI 兼容假模型服务，仅用于本机验证视觉客户端的请求格式。

它不做任何推理，只把收到的请求结构（模型名、参数、提示词长度、图片 MIME 与字节数）
回显成 Markdown，用于确认 data URI 编码、消息结构、参数传递都符合 OpenAI 协议。

启动：python -m uvicorn --app-dir scripts fake_vlm_server:app --port 9100
"""

from __future__ import annotations

import base64
from typing import Any

from fastapi import FastAPI
from pydantic import BaseModel

app = FastAPI(title="fake-vlm", description="OpenAI 兼容假模型，用于链路验证")


class ChatRequest(BaseModel):
    model: str
    messages: list[dict[str, Any]]
    temperature: float | None = None
    max_tokens: int | None = None


@app.get("/v1/models")
async def list_models() -> dict[str, Any]:
    return {
        "object": "list",
        "data": [{"id": "fake-vision", "object": "model", "owned_by": "local"}],
    }


@app.post("/v1/chat/completions")
async def chat_completions(payload: ChatRequest) -> dict[str, Any]:
    text_prompt = ""
    image_url = ""

    for message in payload.messages:
        content = message.get("content")
        if isinstance(content, str):
            text_prompt += content
            continue
        if not isinstance(content, list):
            continue
        for part in content:
            if part.get("type") == "text":
                text_prompt += str(part.get("text", ""))
            elif part.get("type") == "image_url":
                image_url = str(part.get("image_url", {}).get("url", ""))

    mime = "unknown"
    image_bytes = 0
    if image_url.startswith("data:"):
        header, _, encoded = image_url.partition(",")
        mime = header[5:].split(";")[0]
        try:
            image_bytes = len(base64.b64decode(encoded))
        except Exception:  # noqa: BLE001
            image_bytes = -1

    markdown = (
        "### 假模型回显\n\n"
        f"- model：{payload.model}\n"
        f"- temperature：{payload.temperature}\n"
        f"- max_tokens：{payload.max_tokens}\n"
        f"- 提示词长度：{len(text_prompt)}\n"
        f"- 图片 MIME：{mime}\n"
        f"- 图片字节数：{image_bytes}\n"
    )

    return {
        "id": "chatcmpl-fake",
        "object": "chat.completion",
        "created": 0,
        "model": payload.model,
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": markdown},
                "finish_reason": "stop",
            }
        ],
        "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
    }
