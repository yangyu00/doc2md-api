"""一次转换的完整编排：校验 → 落盘 → 分派解析器 → 写产物 → 组装响应。

路由层只负责解析 HTTP 参数，生命周期（超时、清理、取消信号、在途槽位）全部
收在这里，便于单独测试，也避免一个 500 多行的 ``v1.py`` 既管路由又管编排。
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import UploadFile

from app.config import Settings
from app.core.exceptions import (
    ConversionTimeout,
    EmptyUpload,
    FileTooLarge,
    TooManyRequests,
    UnsupportedFileType,
)
from app.core.filetypes import mime_for_extension, normalize_extension, sniff_extension_bytes
from app.core.logging import get_logger
from app.core.offload import Cancellation, cancellation_scope, check_cancelled, run_cpu
from app.parsers.base import ArtifactStore, ParseContext, ParseOptions, SourceFile
from app.runtime import AppContext
from app.schemas import AssetModel, ConvertResponse
from app.services.cleanup import remove_request_dir
from app.utils.files import human_size, new_request_id, safe_filename

logger = get_logger(__name__)

# 客户端断连时当前协程已被取消，清理只能放到后台执行；持有引用防止任务被回收。
_background_tasks: set[asyncio.Task[None]] = set()


# ------------------------------------------------------------------ 前置校验


def check_upload_size(upload: UploadFile, settings: Settings) -> None:
    """在把整个文件读成 bytes 之前，用 multipart 解析出的 size 精确拒绝超限文件。

    ``UploadFile.size`` 由 Starlette 解析 multipart 时给出；某些版本没有该
    属性时退回 ``_convert`` 里基于 raw 的兜底校验。
    """
    size = getattr(upload, "size", None)
    if size is None:
        return
    if int(size) > settings.max_upload_bytes:
        raise FileTooLarge(
            f"文件大小 {human_size(int(size))} 超过上限 {settings.max_upload_mb:g} MB"
        )


# ------------------------------------------------------------------ 在途槽位


@asynccontextmanager
async def inflight_slot(app_ctx: AppContext) -> AsyncIterator[None]:
    """占用一个在途转换槽位；排队超时转成 429，不无限堆积请求。"""
    limiter = app_ctx.inflight
    try:
        await limiter.acquire()
    except asyncio.TimeoutError as exc:
        raise TooManyRequests(
            f"服务当前并发已满（上限 {limiter.limit}），请稍后重试"
        ) from exc
    try:
        yield
    finally:
        limiter.release()


# ------------------------------------------------------------------ 生命周期


async def process_upload(
    app_ctx: AppContext,
    *,
    raw: bytes,
    filename_hint: str | None,
    content_type: str | None,
    describe_images: bool | None,
    max_tokens: int | None,
    timeout: float | None,
    request_id: str | None = None,
    write_output: bool = True,
) -> ConvertResponse:
    """先占在途槽位，再跑受超时约束的转换编排。

    单文件请求与 batch 的每个子任务都走这里，因此共享同一个进程级并发上限。
    """
    async with inflight_slot(app_ctx):
        return await run_conversion(
            app_ctx,
            raw=raw,
            filename_hint=filename_hint,
            content_type=content_type,
            describe_images=describe_images,
            max_tokens=max_tokens,
            timeout=timeout,
            request_id=request_id,
            write_output=write_output,
        )


async def _cleanup_artifacts(artifact_dir: Path, request_id: str) -> None:
    """清掉本次转换留下的半成品。

    刻意不走 ``run_cpu``：清理任务本身不受协作式取消影响，否则超时后
    ``check_cancelled`` 会把清理一起跳过，孤儿目录就留下了。
    """
    await asyncio.to_thread(_remove_artifacts_sync, artifact_dir, request_id)


def _remove_artifacts_sync(artifact_dir: Path, request_id: str) -> None:
    try:
        remove_request_dir(artifact_dir, request_id)
    except Exception as exc:  # noqa: BLE001 - 清理失败不能掩盖原始异常
        logger.warning("清理请求产物失败 %s：%s", request_id, exc)


async def run_conversion(
    app_ctx: AppContext,
    *,
    raw: bytes,
    filename_hint: str | None,
    content_type: str | None,
    describe_images: bool | None,
    max_tokens: int | None,
    timeout: float | None,
    request_id: str | None = None,
    write_output: bool = True,
) -> ConvertResponse:
    """整条转换编排的生命周期收口：统一超时 + 统一清理 + 取消信号。

    - ``wait_for`` 覆盖校验、嗅探、落盘、解析、写产物，而不只是 parser.parse；
    - 超时 / 失败 / 断连都会删除本次 request_id 目录，不留孤儿；
    - 超时或断连时置位 ``Cancellation``，工作线程在下一个检查点停手。
    """
    settings = app_ctx.settings
    resolved_id = request_id or new_request_id()
    total_timeout = float(timeout or settings.request_timeout)
    started = time.perf_counter()
    cancel = Cancellation()

    keep = False
    cancelled = False
    timeout_error: ConversionTimeout | None = None
    timeout_cause: BaseException | None = None
    result: ConvertResponse | None = None

    with cancellation_scope(cancel):
        try:
            result = await asyncio.wait_for(
                convert(
                    app_ctx,
                    raw=raw,
                    filename_hint=filename_hint,
                    content_type=content_type,
                    describe_images=describe_images,
                    max_tokens=max_tokens,
                    resolved_id=resolved_id,
                    write_output=write_output,
                ),
                timeout=total_timeout,
            )
            keep = settings.keep_artifacts
        except asyncio.TimeoutError as exc:
            cancel.cancel()
            timeout_cause = exc
            timeout_error = ConversionTimeout(
                f"转换超时（>{total_timeout:g}s）；可调大 REQUEST_TIMEOUT，或把文件拆小后重试"
            )
        except asyncio.CancelledError:
            cancel.cancel()
            cancelled = True
            raise
        except Exception:
            cancel.cancel()
            raise
        finally:
            if not keep:
                cleanup = _cleanup_artifacts(settings.artifact_dir, resolved_id)
                if cancelled:
                    # 当前协程正在被取消，改为后台任务，保证清理不被一起取消
                    task = asyncio.create_task(cleanup)
                    _background_tasks.add(task)
                    task.add_done_callback(_background_tasks.discard)
                else:
                    await cleanup

    if timeout_error is not None:
        raise timeout_error from timeout_cause
    if result is None:  # pragma: no cover - 上面所有失败分支都已 raise
        raise RuntimeError("转换流程未产出结果")

    result.total_ms = int((time.perf_counter() - started) * 1000)
    return result


# ------------------------------------------------------------------ 转换本体


async def convert(
    app_ctx: AppContext,
    *,
    raw: bytes,
    filename_hint: str | None,
    content_type: str | None,
    describe_images: bool | None,
    max_tokens: int | None,
    resolved_id: str,
    write_output: bool = True,
) -> ConvertResponse:
    """校验 → 先判类型 → 落盘 → 分派解析器 → 写 md → 组装响应。"""
    settings = app_ctx.settings

    if not raw:
        raise EmptyUpload("上传的文件内容为空")
    if len(raw) > settings.max_upload_bytes:
        raise FileTooLarge(
            f"文件大小 {human_size(len(raw))} 超过上限 {settings.max_upload_mb:g} MB"
        )

    filename = safe_filename(filename_hint or "upload")
    source_relative = f"source/{filename}"

    # 先用上传字节判类型 / 白名单 / 解析器，确认能处理再落盘。
    # 不支持的文件不会产生任何磁盘写入（连产物目录都不创建）。
    extension = await run_cpu(resolve_extension, raw, filename, content_type, settings)
    parser = app_ctx.registry.resolve(extension)
    if parser is None:
        raise UnsupportedFileType(
            f"暂不支持 {extension or '未知类型'} 文件，支持："
            + ", ".join(app_ctx.registry.supported_extensions())
        )

    store = ArtifactStore(
        settings.artifact_dir / resolved_id,
        url_prefix=f"/artifacts/{resolved_id}",
    )
    source_path = store.root / "source" / filename
    await run_cpu(save_source, source_path, raw)

    source = SourceFile(
        path=source_path,
        filename=filename,
        extension=extension,
        mime=mime_for_extension(extension),
        size=len(raw),
    )

    resolved_describe = (
        settings.describe_embedded_images if describe_images is None else describe_images
    )
    parse_ctx = ParseContext(
        settings=settings,
        vision=app_ctx.vision,
        options=ParseOptions(describe_images=resolved_describe, max_tokens=max_tokens),
        store=store,
        request_id=resolved_id,
    )

    parse_started = time.perf_counter()
    parsed = await parser.parse(parse_ctx, source)
    elapsed_ms = int((time.perf_counter() - parse_started) * 1000)

    if write_output:
        await run_cpu(store.save_text, "output.md", parsed.markdown)

    # KEEP_ARTIFACTS=false：结果已在响应体中，目录由 run_conversion 统一删除
    if not settings.keep_artifacts:
        markdown_url = None
        source_url = None
        if parsed.assets:
            parsed.warnings.append(
                "KEEP_ARTIFACTS=false：产物已删除，仅保留 markdown 正文；assets 的 url 已置空"
            )
    else:
        markdown_url = f"/artifacts/{resolved_id}/output.md" if write_output else None
        source_url = f"/artifacts/{resolved_id}/{source_relative}"

    assets: list[AssetModel] = []
    for asset in parsed.assets:
        data = asset.to_dict()
        if not settings.keep_artifacts:
            data["url"] = None
        assets.append(AssetModel(**data))

    return ConvertResponse(
        request_id=resolved_id,
        filename=filename,
        extension=extension,
        mime_type=source.mime,
        parser=parsed.parser,
        vision_provider=app_ctx.vision.name,
        vision_model=app_ctx.vision.model,
        markdown=parsed.markdown,
        assets=assets,
        meta=parsed.meta,
        warnings=parsed.warnings,
        elapsed_ms=elapsed_ms,
        markdown_url=markdown_url,
        source_url=source_url,
    )


# ------------------------------------------------------------------ 同步辅助


def save_source(target: Path, raw: bytes) -> None:
    """同步写盘（含建目录），由 run_cpu 放到工作线程执行。"""
    check_cancelled()  # 超时后不再往已清理的目录里写
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(raw)


def resolve_extension(
    raw: bytes,
    filename: str,
    content_type: str | None,
    settings: Settings,
) -> str:
    """确定最终使用的扩展名：优先文件头嗅探，其次后缀 / Content-Type。"""
    declared = normalize_extension(filename, content_type)
    sniffed = sniff_extension_bytes(raw)
    extension = sniffed or declared

    allowed = settings.allowed_extension_set
    if allowed is not None and extension not in allowed:
        raise UnsupportedFileType(
            f"当前服务仅允许处理：{', '.join(sorted(allowed))}（收到 {extension or '未知'}）"
        )
    return extension
