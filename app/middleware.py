"""纯 ASGI 中间件：请求体早拒与客户端断连降噪。

放在独立模块里，``main.py`` 只负责「把组件装起来」，不再夹带 HTTP 底层细节。
"""

from __future__ import annotations

import asyncio

from fastapi.responses import JSONResponse

from app.core.logging import get_logger
from app.utils.files import human_size

logger = get_logger(__name__)


class UploadSizeLimitMiddleware:
    """在 multipart 解析之前按 Content-Length 粗筛请求体。

    Starlette 进入路由前已经把请求体解析进 SpooledTemporaryFile，等到
    ``await file.read()`` 再判大小就晚了。这里在 ASGI 层直接返回 413，
    请求体根本不会进入 multipart 解析器。limit 里留了边界开销余量，
    精确的单文件校验由接口层的 ``check_upload_size`` / ``convert`` 兜底。
    """

    def __init__(self, app, *, single_limit: int, batch_limit: int) -> None:
        self.app = app
        self._limits = {
            "/api/v1/convert": single_limit,
            "/api/v1/convert/batch": batch_limit,
        }

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] == "http":
            limit = self._limits.get(scope.get("path", ""))
            if limit is not None:
                for key, value in scope.get("headers", []):
                    if key != b"content-length":
                        continue
                    try:
                        length = int(value)
                    except (TypeError, ValueError):
                        break
                    if length > limit:
                        response = JSONResponse(
                            status_code=413,
                            content={
                                "error": "file_too_large",
                                "message": (
                                    f"请求体 {human_size(length)} 超过上限 "
                                    f"{human_size(limit)}，请压缩或拆分后重试"
                                ),
                            },
                        )
                        await response(scope, receive, send)
                        return
                    break
        await self.app(scope, receive, send)


class ClientDisconnectMiddleware:
    """客户端断连是正常现象，不记成 500 未预期错误、不刷堆栈。"""

    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send) -> None:
        try:
            await self.app(scope, receive, send)
        except asyncio.CancelledError:
            logger.debug("请求被取消（客户端断开或服务关闭）")
            raise
