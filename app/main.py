"""FastAPI 应用装配与全局异常处理。"""

from __future__ import annotations

import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles

from app import __version__
from app.api.v1 import router as api_router
from app.config import Settings, get_settings
from app.core.exceptions import Doc2MdError
from app.core.limits import MAX_BATCH_FILES, MULTIPART_OVERHEAD_BYTES
from app.core.logging import get_logger, setup_logging
from app.core.offload import InflightLimiter, install_bounded_executor
from app.middleware import ClientDisconnectMiddleware, UploadSizeLimitMiddleware
from app.parsers.registry import build_registry
from app.runtime import AppContext
from app.services.cleanup import ArtifactCleaner
from app.services.vision import build_vision_client
from app.utils.files import ensure_dir

logger = get_logger(__name__)

DESCRIPTION = """\
把上传的图片与 Word / PDF 文档统一解析为 Markdown 的 HTTP 服务。

- 图片（png / jpg / webp / bmp / gif / tiff）：交给多模态大模型理解，长图自动切片后拼接；
- docx / docm：本地解析标题层级、列表、表格，文档内嵌图片由视觉模型生成说明；
- doc / rtf / odt：先经 LibreOffice 转为 docx 再解析；
- pdf：有文本层的页本地抽取并按字号还原标题，页内插图由视觉模型生成说明，扫描页整页走视觉模型 OCR；
- 抽出的图片统一落到产物目录，markdown 中以相对路径引用，并可通过 /artifacts 访问。
"""


def create_app(settings: Settings | None = None) -> FastAPI:
    resolved = settings or get_settings()
    setup_logging(resolved.log_level)
    ensure_dir(resolved.artifact_dir)  # StaticFiles 要求目录先存在

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        # asyncio.to_thread 走这个有界线程池：CPU 重活不占事件循环，也不会无限扩线程
        cpu_executor = install_bounded_executor(resolved.cpu_workers)

        cleaner: ArtifactCleaner | None = None
        if resolved.cleanup_interval_seconds > 0 and resolved.keep_artifacts:
            cleaner = ArtifactCleaner(
                resolved.artifact_dir,
                ttl_seconds=resolved.artifact_ttl_hours * 3600,
                interval_seconds=resolved.cleanup_interval_seconds,
            )
            cleaner.start()

        app.state.ctx = AppContext(
            settings=resolved,
            vision=build_vision_client(resolved),
            registry=build_registry(resolved),
            inflight=InflightLimiter(
                resolved.max_inflight, resolved.inflight_wait_seconds
            ),
            started_at=time.time(),
            cleaner=cleaner,
        )
        ctx: AppContext = app.state.ctx

        logger.info(
            "%s v%s 启动完成 | 解析器 %s 个 | 支持扩展名 %s 个 | 模型 provider=%s model=%s "
            "| CPU 线程池 %s | 在途上限 %s | 排队 %gs | 产物目录 %s",
            resolved.app_name,
            __version__,
            len(ctx.registry.parsers),
            len(ctx.registry.supported_extensions()),
            ctx.vision.name,
            ctx.vision.model,
            resolved.cpu_workers,
            resolved.max_inflight,
            resolved.inflight_wait_seconds,
            resolved.artifact_dir,
        )
        try:
            yield
        finally:
            if cleaner is not None:
                await cleaner.stop()
            try:
                await ctx.vision.aclose()
            except Exception as exc:  # noqa: BLE001 - 关闭失败不应影响停机
                logger.warning("关闭视觉客户端失败：%s", exc)
            cpu_executor.shutdown(wait=False, cancel_futures=False)
            logger.info("服务已停止")

    app = FastAPI(
        title=resolved.app_name,
        description=DESCRIPTION,
        version=__version__,
        lifespan=lifespan,
    )

    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_credentials=False,
        allow_methods=["*"],
        allow_headers=["*"],
        expose_headers=["X-Request-Id", "X-Parser", "X-Elapsed-Ms", "X-Total-Ms"],
    )
    app.add_middleware(ClientDisconnectMiddleware)
    app.add_middleware(
        UploadSizeLimitMiddleware,
        single_limit=resolved.max_upload_bytes + MULTIPART_OVERHEAD_BYTES,
        batch_limit=resolved.max_upload_bytes * MAX_BATCH_FILES + MULTIPART_OVERHEAD_BYTES,
    )

    # 产物目录对外只读暴露，markdown 里的图片引用指向这里
    app.mount(
        "/artifacts",
        StaticFiles(directory=str(resolved.artifact_dir)),
        name="artifacts",
    )
    app.include_router(api_router)

    @app.exception_handler(Doc2MdError)
    async def _handle_business_error(_request: Request, exc: Doc2MdError) -> JSONResponse:
        logger.warning("业务异常 [%s] %s", exc.code, exc.message)
        return JSONResponse(status_code=exc.status_code, content=exc.to_payload())

    @app.exception_handler(RequestValidationError)
    async def _handle_validation_error(
        _request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        return JSONResponse(
            status_code=422,
            content={
                "error": "validation_error",
                "message": "请求参数不合法",
                "detail": jsonable_encoder(exc.errors()),
            },
        )

    @app.exception_handler(Exception)
    async def _handle_unexpected_error(_request: Request, exc: Exception) -> JSONResponse:
        logger.exception("未预期错误：%s", exc)
        return JSONResponse(
            status_code=500,
            content={"error": "internal_error", "message": "服务内部错误，请查看服务端日志"},
        )

    return app


app = create_app()
