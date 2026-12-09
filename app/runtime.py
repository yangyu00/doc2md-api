"""应用级运行时依赖：一个带类型的容器，取代散落在 ``app.state`` 上的动态属性。

FastAPI 的 ``app.state`` 本身是无类型的属性袋；这里把 lifespan 里装配好的
依赖收进一个 dataclass，路由与转换编排都按 ``AppContext`` 取用，静态检查能
直接发现拼错的字段。
"""

from __future__ import annotations

from dataclasses import dataclass

from fastapi import Request

from app.config import Settings
from app.core.offload import InflightLimiter
from app.parsers.registry import ParserRegistry
from app.services.cleanup import ArtifactCleaner
from app.services.vision import VisionClient


@dataclass
class AppContext:
    """应用运行时依赖；字段可替换（例如测试里换成假视觉客户端）。"""

    settings: Settings
    vision: VisionClient
    registry: ParserRegistry
    inflight: InflightLimiter
    started_at: float
    cleaner: ArtifactCleaner | None = None


def get_app_context(request: Request) -> AppContext:
    """从请求里取出应用上下文（lifespan 挂在 ``app.state.ctx``）。"""
    return request.app.state.ctx
