"""HTTP 接口层：只负责参数解析与响应组装，转换编排见 ``app.api.conversion``。

- GET  /api/v1/health             健康检查与当前模型信息
- GET  /api/v1/supported          支持的扩展名与解析器清单
- POST /api/v1/convert            单文件转换（json 或 markdown 输出）
- POST /api/v1/convert/batch      多文件并发转换
"""

from __future__ import annotations

import asyncio
import time
from pathlib import Path
from typing import Any, Literal

from fastapi import APIRouter, File, Query, Request, UploadFile
from fastapi.responses import Response

from app import __version__
from app.api.conversion import check_upload_size
from app.api.conversion import process_upload as _process_upload
from app.core.exceptions import (
    Doc2MdError,
    EmptyUpload,
    UnsupportedFileType,
)
from app.core.limits import MAX_BATCH_FILES
from app.core.logging import get_logger
from app.core.offload import run_cpu
from app.runtime import get_app_context
from app.schemas import (
    BatchConvertResponse,
    BatchItem,
    DeleteArtifactResponse,
    ErrorResponse,
    HealthResponse,
    ParserInfo,
    SupportedResponse,
)
from app.services.cleanup import remove_request_dir
from app.utils.files import new_request_id, safe_filename

router = APIRouter(prefix="/api/v1", tags=["document-to-markdown"])
logger = get_logger(__name__)

_ERROR_RESPONSES: dict[int | str, dict[str, Any]] = {
    400: {"model": ErrorResponse, "description": "请求不合法（空文件等）"},
    413: {"model": ErrorResponse, "description": "文件 / 请求体超过体积上限"},
    415: {"model": ErrorResponse, "description": "不支持的文件类型"},
    422: {"model": ErrorResponse, "description": "解析失败"},
    429: {"model": ErrorResponse, "description": "在途转换数已达上限，排队超时"},
    500: {"model": ErrorResponse, "description": "缺少运行依赖或服务内部错误"},
    502: {"model": ErrorResponse, "description": "多模态模型调用失败"},
    504: {"model": ErrorResponse, "description": "转换超时"},
}


# ------------------------------------------------------------------ 基础信息


@router.get("/health", response_model=HealthResponse, summary="健康检查")
async def health(request: Request) -> HealthResponse:
    ctx = get_app_context(request)
    return HealthResponse(
        status="ok",
        app=ctx.settings.app_name,
        version=__version__,
        vision_provider=ctx.vision.name,
        vision_model=ctx.vision.model,
        llm_base_url=ctx.settings.llm_base_url,
        describe_embedded_images=ctx.settings.describe_embedded_images,
        uptime_seconds=round(time.time() - ctx.started_at, 3),
        supported_extensions=ctx.registry.supported_extensions(),
        inflight_active=ctx.inflight.active,
        inflight_limit=ctx.inflight.limit,
        inflight_wait_seconds=ctx.settings.inflight_wait_seconds,
    )


@router.get("/supported", response_model=SupportedResponse, summary="支持的格式清单")
async def supported(request: Request) -> SupportedResponse:
    ctx = get_app_context(request)
    extensions = ctx.registry.supported_extensions()
    return SupportedResponse(
        total=len(extensions),
        extensions=extensions,
        parsers=[ParserInfo(**item) for item in ctx.registry.describe()],
    )


# ------------------------------------------------------------------ 单文件转换


@router.post(
    "/convert",
    response_model=None,
    responses={
        200: {"description": "format=json 返回 ConvertResponse；format=markdown 返回 text/markdown 正文"},
        **_ERROR_RESPONSES,
    },
    summary="上传文件并解析为 Markdown",
)
async def convert(
    request: Request,
    file: UploadFile = File(..., description="待解析文件：图片 / doc / docx / pdf 及常见纯文本"),
    output: Literal["json", "markdown"] = Query(
        "json", alias="format", description="返回格式：json 结构化结果 / markdown 纯正文"
    ),
    describe_images: bool | None = Query(
        None,
        description="是否让视觉模型为文档内嵌图片生成文字说明；不传则用服务端 DESCRIBE_EMBEDDED_IMAGES 配置",
    ),
    max_tokens: int | None = Query(None, ge=256, le=32768, description="单次模型调用的最大输出长度"),
    timeout: float | None = Query(None, gt=0, le=3600, description="本次转换的超时秒数"),
) -> Any:
    ctx = get_app_context(request)
    check_upload_size(file, ctx.settings)
    raw = await file.read()
    result = await _process_upload(
        ctx,
        raw=raw,
        filename_hint=file.filename,
        content_type=file.content_type,
        describe_images=describe_images,
        max_tokens=max_tokens,
        timeout=timeout,
        # format=markdown 只要正文，不必写一份 output.md 到产物目录
        write_output=(output == "json"),
    )

    if output == "markdown":
        headers = {
            "X-Request-Id": result.request_id,
            "X-Parser": result.parser,
            "X-Elapsed-Ms": str(result.elapsed_ms),
            "X-Total-Ms": str(result.total_ms),
            "Content-Disposition": f"inline; filename=\"{Path(result.filename).stem}.md\"",
        }
        return Response(
            content=result.markdown,
            media_type="text/markdown; charset=utf-8",
            headers=headers,
        )

    return result


# ------------------------------------------------------------------ 产物管理


@router.delete(
    "/artifacts/{request_id}",
    response_model=DeleteArtifactResponse,
    responses={
        200: {"model": DeleteArtifactResponse, "description": "删除成功或目录本来就不存在"},
        400: {"model": ErrorResponse, "description": "request_id 格式非法"},
    },
    summary="按请求 ID 主动删除本次转换的全部产物（原始文件、md、图片）",
)
async def delete_artifact(request: Request, request_id: str) -> DeleteArtifactResponse:
    ctx = get_app_context(request)
    deleted = await run_cpu(remove_request_dir, ctx.settings.artifact_dir, request_id)
    return DeleteArtifactResponse(request_id=request_id, deleted=deleted)


# ------------------------------------------------------------------ 批量转换


@router.post(
    "/convert/batch",
    response_model=BatchConvertResponse,
    responses=_ERROR_RESPONSES,
    summary="一次上传多个文件并并发解析（同步等待）",
)
async def convert_batch(
    request: Request,
    files: list[UploadFile] = File(..., description="待解析文件列表"),
    describe_images: bool | None = Query(None),
    max_tokens: int | None = Query(None, ge=256, le=32768),
    timeout: float | None = Query(None, gt=0, le=3600),
) -> BatchConvertResponse:
    if not files:
        raise EmptyUpload("没有收到任何文件")
    if len(files) > MAX_BATCH_FILES:
        raise UnsupportedFileType(f"单次最多处理 {MAX_BATCH_FILES} 个文件，当前 {len(files)} 个")

    batch_id = new_request_id()
    ctx = get_app_context(request)

    async def one(index: int, upload: UploadFile) -> BatchItem:
        filename = safe_filename(upload.filename or f"upload-{index}")
        try:
            check_upload_size(upload, ctx.settings)
            raw = await upload.read()
            result = await _process_upload(
                ctx,
                raw=raw,
                filename_hint=filename,
                content_type=upload.content_type,
                describe_images=describe_images,
                max_tokens=max_tokens,
                timeout=timeout,
                request_id=f"{batch_id}-{index:02d}",
            )
            return BatchItem(filename=filename, ok=True, result=result)
        except asyncio.CancelledError:
            raise  # 整个请求被客户端取消，交给上层处理
        except Doc2MdError as exc:
            return BatchItem(filename=filename, ok=False, error=exc.code, message=exc.message)
        except Exception as exc:
            logger.exception("批量转换第 %s 项未预期失败：%s", index, exc)
            return BatchItem(
                filename=filename,
                ok=False,
                error="internal_error",
                message="该文件解析时发生未预期错误，请查看服务端日志",
            )

    # gather 保证 items 与上传顺序一致；实际同时在跑的转换单元由 ctx.inflight
    # 统一限流，不会因批量而放大进程压力。
    items = list(await asyncio.gather(*(one(i, f) for i, f in enumerate(files, start=1))))
    return BatchConvertResponse(
        batch_id=batch_id,
        total=len(files),
        success=sum(1 for item in items if item.ok),
        failed=sum(1 for item in items if not item.ok),
        items=items,
    )
