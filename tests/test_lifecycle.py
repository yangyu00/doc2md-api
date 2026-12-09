"""请求生命周期收口验证。

覆盖：
- 超时覆盖整条编排（含落盘 / 写产物），失败 / 超时 / 断连都清掉孤儿目录；
- 协作式取消让超时后的工作线程尽快停手，不再写已清理的目录；
- 上传前置校验：Content-Length 早拒 + UploadFile.size 精确前置拒；
- 不支持的类型校验通过前不产生任何磁盘写入；
- format=markdown 跳过 output.md；
- KEEP_ARTIFACTS=false 时 assets[].url 置空；
- logger 固定名（不再按 request_id 累积）；
- 端到端耗时 total_ms。
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from pathlib import Path

from fastapi.testclient import TestClient

import app.api.conversion as conversion_module
import app.parsers.text as text_module
from app.config import get_settings
from app.core.exceptions import ParseFailed
from app.core.offload import Cancellation, cancellation_scope, check_cancelled, run_cpu
from app.parsers.base import ArtifactStore, ParseContext, ParseOptions
from app.services.vision import MockVisionClient
from tests.support import SAMPLES_DIR, ensure_samples
from tests.support import make_app as _make_app


def _request_dirs(artifact_dir: Path) -> list[Path]:
    if not artifact_dir.is_dir():
        return []
    return sorted(p for p in artifact_dir.iterdir() if p.is_dir())


def _ensure_docx_sample() -> Path:
    ensure_samples("sample_document.docx")
    return SAMPLES_DIR / "sample_document.docx"


# ------------------------------------------------------------------ 超时与孤儿目录


def test_timeout_covers_disk_io_and_clears_artifacts(
    tmp_path: Path, monkeypatch
) -> None:
    """落盘阶段变慢时，整条编排仍受 timeout 约束，且不留孤儿目录。"""

    def slow_save(target: Path, raw: bytes) -> None:
        time.sleep(0.3)
        check_cancelled()  # 模拟同步长步骤里的协作式检查点
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(raw)

    monkeypatch.setattr(conversion_module, "save_source", slow_save)
    app, settings = _make_app(tmp_path, request_timeout=10.0)

    with TestClient(app, raise_server_exceptions=False) as client:
        response = client.post(
            "/api/v1/convert?timeout=0.05",
            files={"file": ("slow.txt", b"payload")},
        )

    assert response.status_code == 504
    assert response.json()["error"] == "conversion_timeout"
    time.sleep(0.4)  # 等被取消的工作线程跑完，确认它不会重建目录
    assert _request_dirs(settings.artifact_dir) == []


def test_parse_failure_clears_orphan_dir(tmp_path: Path, monkeypatch) -> None:
    def boom(path: Path, extension: str):
        raise ParseFailed("模拟解析失败")

    monkeypatch.setattr(text_module, "_convert_text_file", boom)
    app, settings = _make_app(tmp_path)

    with TestClient(app, raise_server_exceptions=False) as client:
        response = client.post(
            "/api/v1/convert", files={"file": ("note.txt", b"payload")}
        )

    assert response.status_code == 422
    assert response.json()["error"] == "parse_failed"
    assert _request_dirs(settings.artifact_dir) == []


def test_batch_partial_failure_clears_orphan_dir(
    tmp_path: Path, monkeypatch
) -> None:
    original = text_module._convert_text_file

    def flaky(path: Path, extension: str):
        if "bad" in str(path):
            raise ParseFailed("模拟单项失败")
        return original(path, extension)

    monkeypatch.setattr(text_module, "_convert_text_file", flaky)
    app, settings = _make_app(tmp_path)

    with TestClient(app, raise_server_exceptions=False) as client:
        response = client.post(
            "/api/v1/convert/batch",
            files=[
                ("files", ("a.txt", b"A")),
                ("files", ("bad.txt", b"B")),
                ("files", ("c.txt", b"C")),
            ],
        )

    assert response.status_code == 200
    body = response.json()
    assert body["success"] == 2
    # 只保留两个成功请求的产物，失败项不留半截目录
    assert len(_request_dirs(settings.artifact_dir)) == 2


def test_client_disconnect_cleans_artifacts(tmp_path: Path, monkeypatch) -> None:
    def slow(path: Path, extension: str):
        time.sleep(0.5)
        check_cancelled()
        return "done", 4

    monkeypatch.setattr(text_module, "_convert_text_file", slow)
    app, settings = _make_app(tmp_path)

    async def scenario() -> list[Path]:
        async with app.router.lifespan_context(app):
            task = asyncio.create_task(
                conversion_module.process_upload(
                    app.state.ctx,
                    raw=b"payload",
                    filename_hint="slow.txt",
                    content_type=None,
                    describe_images=None,
                    max_tokens=None,
                    timeout=None,
                )
            )
            await asyncio.sleep(0.03)
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
            await asyncio.sleep(0.15)  # 后台清理任务
            return _request_dirs(settings.artifact_dir)

    assert asyncio.run(scenario()) == []


# ------------------------------------------------------------------ 协作式取消


def test_cancellation_stops_queued_cpu_work() -> None:
    async def scenario() -> tuple[list[int], int]:
        called: list[int] = []
        cancel = Cancellation()
        with cancellation_scope(cancel):
            assert await run_cpu(lambda: 42) == 42  # 未取消时正常执行
            cancel.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await run_cpu(lambda: called.append(1))
        return called, await run_cpu(lambda: 7)

    called, value = asyncio.run(scenario())
    assert called == []  # 入口检查生效，函数根本没被调用
    assert value == 7  # scope 退出后取消信号不再随 context 传播


# ------------------------------------------------------------------ 上传前置校验


def test_content_length_early_reject(tmp_path: Path) -> None:
    app, _ = _make_app(tmp_path, max_upload_mb=0.5)

    with TestClient(app, raise_server_exceptions=False) as client:
        response = client.post(
            "/api/v1/convert",
            files={"file": ("big.bin", b"x" * (2 * 1024 * 1024))},
        )

    assert response.status_code == 413
    assert response.json()["error"] == "file_too_large"
    assert "请求体" in response.json()["message"]


def test_upload_size_precheck_before_read(tmp_path: Path, monkeypatch) -> None:
    """size 校验必须发生在 file.read() 之前，避免超限文件先占一份完整内存。"""
    from starlette.datastructures import UploadFile

    def forbidden_read(self, *args, **kwargs):
        raise AssertionError("read() 不应该在 size 前置校验之前被调用")

    monkeypatch.setattr(UploadFile, "read", forbidden_read)
    app, _ = _make_app(tmp_path, max_upload_mb=0.001)

    with TestClient(app, raise_server_exceptions=False) as client:
        response = client.post(
            "/api/v1/convert", files={"file": ("note.txt", b"x" * 2048)}
        )

    assert response.status_code == 413
    assert response.json()["error"] == "file_too_large"
    assert "文件大小" in response.json()["message"]


def test_unsupported_type_does_not_touch_disk(tmp_path: Path) -> None:
    app, settings = _make_app(tmp_path)

    with TestClient(app, raise_server_exceptions=False) as client:
        response = client.post(
            "/api/v1/convert", files={"file": ("bad.xyz", b"whatever")}
        )

    assert response.status_code == 415
    assert _request_dirs(settings.artifact_dir) == []


def test_sniff_from_bytes_matches_path_sniff(tmp_path: Path) -> None:
    """落盘前用字节嗅探，结论应与原来的按路径嗅探一致。"""
    from app.core.filetypes import sniff_extension, sniff_extension_bytes

    png = b"\x89PNG\r\n\x1a\n" + b"0" * 32
    path = tmp_path / "sample.png"
    path.write_bytes(png)
    assert sniff_extension(path) == sniff_extension_bytes(png) == ".png"
    assert sniff_extension_bytes(b"%PDF-1.7 rest") == ".pdf"


# ------------------------------------------------------------------ 一致性小修


def test_markdown_output_skips_output_md(tmp_path: Path) -> None:
    app, settings = _make_app(tmp_path)

    with TestClient(app, raise_server_exceptions=False) as client:
        response = client.post(
            "/api/v1/convert?format=markdown",
            files={"file": ("note.txt", b"hello md")},
        )

    assert response.status_code == 200
    assert response.headers["X-Total-Ms"].isdigit()
    dirs = _request_dirs(settings.artifact_dir)
    assert len(dirs) == 1
    assert not (dirs[0] / "output.md").exists()
    assert (dirs[0] / "source" / "note.txt").exists()


def test_keep_artifacts_false_nulls_asset_urls(tmp_path: Path) -> None:
    sample = _ensure_docx_sample()
    app, settings = _make_app(tmp_path, keep_artifacts=False)

    with sample.open("rb") as handle, TestClient(app, raise_server_exceptions=False) as client:
        response = client.post(
            "/api/v1/convert", files={"file": (sample.name, handle)}
        )

    assert response.status_code == 200
    body = response.json()
    assert len(body["assets"]) == 1
    assert body["assets"][0]["url"] is None
    assert body["markdown_url"] is None
    assert body["source_url"] is None
    assert _request_dirs(settings.artifact_dir) == []


def test_parser_logger_name_is_stable(tmp_path: Path) -> None:
    settings = get_settings()
    before = len(logging.Logger.manager.loggerDict)
    for index in range(500):
        ctx = ParseContext(
            settings=settings,
            vision=MockVisionClient(),
            options=ParseOptions(),
            store=ArtifactStore(tmp_path / str(index), url_prefix="/artifacts/x"),
            request_id=f"20261208-000000-{index:08x}",
        )
        assert ctx.logger.logger.name == "app.parsers"
    assert len(logging.Logger.manager.loggerDict) == before


def test_total_ms_covers_end_to_end(tmp_path: Path) -> None:
    app, _ = _make_app(tmp_path)

    with TestClient(app, raise_server_exceptions=False) as client:
        body = client.post(
            "/api/v1/convert", files={"file": ("note.txt", b"hello")}
        ).json()

    assert "total_ms" in body
    assert body["total_ms"] >= body["elapsed_ms"] >= 0
