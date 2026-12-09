"""并发收口验证。

覆盖：
- 在途转换总闸：占满时按配置排队或返回 429，且并发峰值不超过上限；
- 排队超时不会丢失信号量槽位；
- 批量接口并发执行、保序、单项未预期异常不拖垮整批；
- PDF 扫描页按波渲染，单波 PNG 数受控；
- LibreOffice 子进程数受信号量限制；
- /health 暴露在途指标。
"""

from __future__ import annotations

import asyncio
import contextlib
import threading
import time
from pathlib import Path

import httpx
from fastapi.testclient import TestClient

import app.api.v1 as v1_module
import app.parsers.doc as doc_module
import app.parsers.pdf as pdf_module
import app.parsers.text as text_module
from app.config import get_settings, reset_settings_cache
from app.core.offload import InflightLimiter
from app.parsers.base import ArtifactStore, ParseContext, ParseOptions, ParseResult, SourceFile
from app.services.vision import MockVisionClient
from tests.support import make_app as _make_app


def _slow_text_parser(monkeypatch, delay: float) -> dict[str, int]:
    """让纯文本转换变慢，并记录线程内并发峰值。"""
    stats = {"current": 0, "peak": 0}
    lock = threading.Lock()
    original = text_module._convert_text_file

    def slow(path: Path, extension: str):
        with lock:
            stats["current"] += 1
            stats["peak"] = max(stats["peak"], stats["current"])
        try:
            time.sleep(delay)
            return original(path, extension)
        finally:
            with lock:
                stats["current"] -= 1

    monkeypatch.setattr(text_module, "_convert_text_file", slow)
    return stats


async def _post_many(app, count: int) -> list[httpx.Response]:
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://test"
        ) as client:
            return list(
                await asyncio.gather(
                    *(
                        client.post(
                            "/api/v1/convert",
                            files={"file": (f"note-{i}.txt", b"hello concurrency")},
                        )
                        for i in range(count)
                    )
                )
            )


# ------------------------------------------------------------------ 在途总闸


def test_inflight_rejects_when_full(tmp_path: Path, monkeypatch) -> None:
    stats = _slow_text_parser(monkeypatch, 0.2)
    app, _ = _make_app(
        tmp_path, max_inflight=2, inflight_wait_seconds=0.0, cpu_workers=4
    )

    responses = asyncio.run(_post_many(app, 6))
    codes = [response.status_code for response in responses]

    assert codes.count(200) == 2
    assert codes.count(429) == 4
    assert all(
        response.json()["error"] == "too_many_requests"
        for response in responses
        if response.status_code == 429
    )
    assert stats["peak"] <= 2


def test_inflight_queues_instead_of_rejecting(tmp_path: Path, monkeypatch) -> None:
    stats = _slow_text_parser(monkeypatch, 0.15)
    app, _ = _make_app(
        tmp_path, max_inflight=2, inflight_wait_seconds=3.0, cpu_workers=4
    )

    responses = asyncio.run(_post_many(app, 4))

    assert [response.status_code for response in responses] == [200] * 4
    assert stats["peak"] <= 2


def test_inflight_wait_timeout_does_not_leak_slot() -> None:
    async def scenario() -> tuple[int, int]:
        limiter = InflightLimiter(1, 0.05)
        await limiter.acquire()
        # 排队超时被取消，信号量槽位不能丢
        with contextlib.suppress(asyncio.TimeoutError):
            await limiter.acquire()
        limiter.release()
        await limiter.acquire()  # 若槽位泄漏，这里会超时
        limiter.release()
        return limiter.active, limiter.available

    assert asyncio.run(scenario()) == (0, 1)


def test_inflight_zero_wait_rejects_immediately() -> None:
    async def scenario() -> bool:
        limiter = InflightLimiter(1, 0.0)
        await limiter.acquire()
        try:
            await limiter.acquire()
        except asyncio.TimeoutError:
            return True
        finally:
            limiter.release()
        return False

    assert asyncio.run(scenario()) is True


def test_health_reports_inflight_state(tmp_path: Path) -> None:
    app, _ = _make_app(tmp_path, max_inflight=5, inflight_wait_seconds=1.5)
    with TestClient(app, raise_server_exceptions=False) as client:
        body = client.get("/api/v1/health").json()

    assert body["inflight_limit"] == 5
    assert body["inflight_active"] == 0
    assert body["inflight_wait_seconds"] == 1.5


# ------------------------------------------------------------------ 批量并发


def test_batch_runs_concurrently_and_keeps_order(
    tmp_path: Path, monkeypatch
) -> None:
    _slow_text_parser(monkeypatch, 0.2)
    app, _ = _make_app(tmp_path, max_inflight=10, inflight_wait_seconds=5.0)

    with TestClient(app, raise_server_exceptions=False) as client:
        started = time.perf_counter()
        response = client.post(
            "/api/v1/convert/batch",
            files=[
                ("files", (f"f{i}.txt", f"body {i}".encode()))
                for i in range(4)
            ],
        )
        elapsed = time.perf_counter() - started

    assert response.status_code == 200
    body = response.json()
    assert body["success"] == 4
    assert [item["filename"] for item in body["items"]] == [
        f"f{i}.txt" for i in range(4)
    ]
    # 串行约 0.8s；并发应显著更短
    assert elapsed < 0.6


def test_batch_isolates_unexpected_error(tmp_path: Path, monkeypatch) -> None:
    real = v1_module._process_upload

    async def flaky(state, **kwargs):
        if kwargs.get("filename_hint") == "bad.txt":
            raise RuntimeError("模拟未预期异常")
        return await real(state, **kwargs)

    monkeypatch.setattr(v1_module, "_process_upload", flaky)
    app, _ = _make_app(tmp_path, max_inflight=10)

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
    assert body["failed"] == 1
    assert [item["filename"] for item in body["items"]] == [
        "a.txt",
        "bad.txt",
        "c.txt",
    ]
    assert body["items"][1]["error"] == "internal_error"


# ------------------------------------------------------------------ PDF 分波


def _make_blank_pdf(path: Path, pages: int = 5) -> None:
    try:
        import pymupdf as fitz
    except ImportError:  # pragma: no cover
        import fitz

    document = fitz.open()
    for _ in range(pages):
        document.new_page()  # 无文本层 → 判定为扫描页
    document.save(str(path))
    document.close()


def test_pdf_ocr_renders_in_waves(tmp_path: Path, monkeypatch) -> None:
    batches: list[list[int]] = []
    original = pdf_module._render_page_batch

    def recording(source_path, indices, dpi, page_total):
        batches.append(list(indices))
        return original(source_path, indices, dpi, page_total)

    monkeypatch.setattr(pdf_module, "_render_page_batch", recording)

    pdf_path = tmp_path / "blank.pdf"
    _make_blank_pdf(pdf_path, pages=5)
    app, _ = _make_app(
        tmp_path,
        llm_concurrency=2,
        pdf_ocr_wave_size=2,
        pdf_render_dpi=50,
    )

    with (
        TestClient(app, raise_server_exceptions=False) as client,
        pdf_path.open("rb") as handle,
    ):
        response = client.post(
            "/api/v1/convert", files={"file": ("blank.pdf", handle)}
        )

    assert response.status_code == 200
    assert response.json()["meta"]["scanned_pages"] == 5
    assert len(batches) == 3  # 5 页 / 每波 2 页
    assert all(len(batch) <= 2 for batch in batches)
    assert sorted(index for batch in batches for index in batch) == list(range(5))


# ------------------------------------------------------------------ LibreOffice


def test_lo_subprocesses_are_bounded(tmp_path: Path, monkeypatch) -> None:
    reset_settings_cache()
    settings = get_settings().model_copy(
        update={
            "work_dir": tmp_path,
            "llm_provider": "mock",
            "lo_concurrency": 2,
        }
    )
    parser = doc_module.LegacyDocParser(settings)
    parser._binary = "fake-soffice"  # 跳过真实依赖检测

    stats = {"current": 0, "peak": 0}
    lock = threading.Lock()

    async def fake_convert(self, path: Path, out_dir: Path) -> Path:
        with lock:
            stats["current"] += 1
            stats["peak"] = max(stats["peak"], stats["current"])
        try:
            await asyncio.sleep(0.08)
            produced = out_dir / "converted.docx"
            produced.write_bytes(b"fake docx")
            return produced
        finally:
            with lock:
                stats["current"] -= 1

    async def fake_docx_parse(ctx, source) -> ParseResult:
        return ParseResult(markdown="ok\n", parser="docx")

    monkeypatch.setattr(doc_module.LegacyDocParser, "_convert", fake_convert)
    monkeypatch.setattr(parser._docx_parser, "parse", fake_docx_parse)

    source_path = tmp_path / "legacy.doc"
    source_path.write_bytes(b"fake ole2 content")
    ctx = ParseContext(
        settings=settings,
        vision=MockVisionClient(),
        options=ParseOptions(),
        store=ArtifactStore(tmp_path / "artifacts", url_prefix="/artifacts/test"),
        request_id="20261208-000000-aaaaaaaa",
    )
    source = SourceFile(
        path=source_path,
        filename="legacy.doc",
        extension=".doc",
        mime="application/msword",
        size=source_path.stat().st_size,
    )

    async def scenario() -> int:
        await asyncio.gather(*(parser.parse(ctx, source) for _ in range(6)))
        return stats["peak"]

    assert asyncio.run(scenario()) <= 2
