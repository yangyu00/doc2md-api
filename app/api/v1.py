"""HTTP 接口层。

对外只暴露四组接口：
- GET  /api/v1/health      健康检查与当前模型信息
- GET  /api/v1/supported   支持的扩展名与解析器清单
- POST /api/v1/convert     单文件转换（同步等待，json 或 markdown 输出）
- POST /api/v1/convert/batch  多文件转换（同步等待）
"""

from __future__ import annotations

import asyncio
import time
from pathlib import Path
from typing import Any, Literal

from fastapi import APIRouter, File, Query, Request, UploadFile
from fastapi.responses import Response

from app import __version__
from app.core.exceptions import (
    ConversionTimeout,
    Doc2MdError,
    EmptyUpload,
    FileTooLarge,
    UnsupportedFileType,
)
from app.core.filetypes import mime_for_extension, normalize_extension, sniff_extension
from app.parsers.base import ArtifactStore, ParseContext, ParseOptions, SourceFile
from app.schemas import (
    AssetModel,
    BatchConvertResponse,
    BatchItem,
    ConvertResponse,
    DeleteArtifactResponse,
    ErrorResponse,
    HealthResponse,
    ParserInfo,
    SupportedResponse,
)
from app.services.cleanup import remove_request_dir
from app.utils.files import human_size, new_request_id, safe_filename

router = APIRouter(prefix="/api/v1", tags=["document-to-markdown"])

MAX_BATCH_FILES = 10

_ERROR_RESPONSES: dict[int | str, dict[str, Any]] = {
    400: {"model": ErrorResponse, "description": "请求不合法（空文件等）"},
    413: {"model": ErrorResponse, "description": "文件超过体积上限"},
    415: {"model": ErrorResponse, "description": "不支持的文件类型"},
    422: {"model": ErrorResponse, "description": "解析失败"},
    500: {"model": ErrorResponse, "description": "缺少运行依赖或服务内部错误"},
    502: {"model": ErrorResponse, "description": "多模态模型调用失败"},
    504: {"model": ErrorResponse, "description": "解析超时"},
}


# ------------------------------------------------------------------ 基础信息


@router.get("/health", response_model=HealthResponse, summary="健康检查")
async def health(request: Request) -> HealthResponse:
    state = request.app.state
    return HealthResponse(
        status="ok",
        app=state.settings.app_name,
        version=__version__,
        vision_provider=state.vision.name,
        vision_model=state.vision.model,
        llm_base_url=state.settings.llm_base_url,
        describe_embedded_images=state.settings.describe_embedded_images,
        uptime_seconds=round(time.time() - state.started_at, 3),
        supported_extensions=state.registry.supported_extensions(),
    )


@router.get("/supported", response_model=SupportedResponse, summary="支持的格式清单")
async def supported(request: Request) -> SupportedResponse:
    state = request.app.state
    extensions = state.registry.supported_extensions()
    return SupportedResponse(
        total=len(extensions),
        extensions=extensions,
        parsers=[ParserInfo(**item) for item in state.registry.describe()],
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
    timeout: float | None = Query(None, gt=0, le=3600, description="本次解析的超时秒数"),
) -> Any:
    raw = await file.read()
    result = await _process_upload(
        request.app.state,
        raw=raw,
        filename_hint=file.filename,
        content_type=file.content_type,
        describe_images=describe_images,
        max_tokens=max_tokens,
        timeout=timeout,
    )

    if output == "markdown":
        headers = {
            "X-Request-Id": result.request_id,
            "X-Parser": result.parser,
            "X-Elapsed-Ms": str(result.elapsed_ms),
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
    state = request.app.state
    deleted = remove_request_dir(state.settings.artifact_dir, request_id)
    return DeleteArtifactResponse(request_id=request_id, deleted=deleted)


# ------------------------------------------------------------------ 批量转换


@router.post(
    "/convert/batch",
    response_model=BatchConvertResponse,
    responses=_ERROR_RESPONSES,
    summary="一次上传多个文件并逐个解析（同步等待）",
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
    items: list[BatchItem] = []
    success = 0

    for index, upload in enumerate(files, start=1):
        filename = safe_filename(upload.filename or f"upload-{index}")
        try:
            raw = await upload.read()
            result = await _process_upload(
                request.app.state,
                raw=raw,
                filename_hint=filename,
                content_type=upload.content_type,
                describe_images=describe_images,
                max_tokens=max_tokens,
                timeout=timeout,
                request_id=f"{batch_id}-{index:02d}",
            )
            items.append(BatchItem(filename=filename, ok=True, result=result))
            success += 1
        except Doc2MdError as exc:
            items.append(
                BatchItem(
                    filename=filename,
                    ok=False,
                    error=exc.code,
                    message=exc.message,
                )
            )

    return BatchConvertResponse(
        batch_id=batch_id,
        total=len(files),
        success=success,
        failed=len(files) - success,
        items=items,
    )


# ------------------------------------------------------------------ 内部实现


async def _process_upload(
    state: Any,
    *,
    raw: bytes,
    filename_hint: str | None,
    content_type: str | None,
    describe_images: bool | None,
    max_tokens: int | None,
    timeout: float | None,
    request_id: str | None = None,
) -> ConvertResponse:
    """一次完整转换：校验 → 落盘 → 分派解析器 → 写 md → 组装响应。"""
    settings = state.settings

    if not raw:
        raise EmptyUpload("上传的文件内容为空")
    if len(raw) > settings.max_upload_bytes:
        raise FileTooLarge(
            f"文件大小 {human_size(len(raw))} 超过上限 {settings.max_upload_mb:g} MB"
        )

    resolved_id = request_id or new_request_id()
    filename = safe_filename(filename_hint or "upload")

    # 原始文件落盘：解析器需要真实路径，图片引用也依赖产物目录
    store = ArtifactStore(
        settings.artifact_dir / resolved_id,
        url_prefix=f"/artifacts/{resolved_id}",
    )
    source_relative = f"source/{filename}"
    source_path = store.root / "source" / filename
    source_path.parent.mkdir(parents=True, exist_ok=True)
    source_path.write_bytes(raw)

    extension = _resolve_extension(source_path, filename, content_type, settings)
    source = SourceFile(
        path=source_path,
        filename=filename,
        extension=extension,
        mime=mime_for_extension(extension),
        size=len(raw),
    )

    parser = state.registry.resolve(extension)
    if parser is None:
        raise UnsupportedFileType(
            f"暂不支持 {extension or '未知类型'} 文件，支持："
            + ", ".join(state.registry.supported_extensions())
        )

    # 未显式传 describe_images 时，采用服务端配置（默认开启插图说明）
    resolved_describe = (
        settings.describe_embedded_images if describe_images is None else describe_images
    )
    ctx = ParseContext(
        settings=settings,
        vision=state.vision,
        options=ParseOptions(describe_images=resolved_describe, max_tokens=max_tokens),
        store=store,
        request_id=resolved_id,
    )

    total_timeout = float(timeout or settings.request_timeout)
    started = time.perf_counter()
    try:
        parsed = await asyncio.wait_for(parser.parse(ctx, source), timeout=total_timeout)
    except asyncio.TimeoutError as exc:
        raise ConversionTimeout(
            f"解析超时（>{total_timeout:g}s）；可调大 REQUEST_TIMEOUT，或把文件拆小后重试"
        ) from exc
    elapsed_ms = int((time.perf_counter() - started) * 1000)

    store.save_text("output.md", parsed.markdown)

    # KEEP_ARTIFACTS=false：结果已在响应体中，立即删盘，URL 字段置空
    if not settings.keep_artifacts:
        remove_request_dir(settings.artifact_dir, resolved_id)
        markdown_url = None
        source_url = None
        if parsed.assets:
            parsed.warnings.append(
                "KEEP_ARTIFACTS=false：产物已删除，assets 中的 URL 不再可访问，仅保留 markdown 正文"
            )
    else:
        markdown_url = f"/artifacts/{resolved_id}/output.md"
        source_url = f"/artifacts/{resolved_id}/{source_relative}"

    return ConvertResponse(
        request_id=resolved_id,
        filename=filename,
        extension=extension,
        mime_type=source.mime,
        parser=parsed.parser,
        vision_provider=state.vision.name,
        vision_model=state.vision.model,
        markdown=parsed.markdown,
        assets=[AssetModel(**asset.to_dict()) for asset in parsed.assets],
        meta=parsed.meta,
        warnings=parsed.warnings,
        elapsed_ms=elapsed_ms,
        markdown_url=markdown_url,
        source_url=source_url,
    )


def _resolve_extension(
    source_path: Path,
    filename: str,
    content_type: str | None,
    settings: Any,
) -> str:
    """确定最终使用的扩展名：优先文件头嗅探，其次后缀 / Content-Type。"""
    declared = normalize_extension(filename, content_type)
    sniffed = sniff_extension(source_path)
    extension = declared

    if sniffed and sniffed != declared:
        # 文件头比文件名更可信（常见于改名或缺少后缀的上传）
        extension = sniffed

    allowed = settings.allowed_extension_set
    if allowed is not None and extension not in allowed:
        raise UnsupportedFileType(
            f"当前服务仅允许处理：{', '.join(sorted(allowed))}（收到 {extension or '未知'}）"
        )

    return extension
