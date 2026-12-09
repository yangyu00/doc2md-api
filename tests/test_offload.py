"""CPU 步骤卸载验证。

覆盖：
- run_cpu 在工作线程执行、异常原样传播、不阻塞事件循环；
- 有界线程池确实限制同时跑的 CPU 任务数；
- 解析器的本地重活（以 TextParser 为例）不在事件循环线程里执行。
"""

from __future__ import annotations

import asyncio
import threading
import time
from pathlib import Path

from fastapi.testclient import TestClient

import app.parsers.text as text_module
from app.config import get_settings
from app.core.offload import default_cpu_workers, install_bounded_executor, run_cpu
from app.parsers.base import ArtifactStore, ParseContext, ParseOptions, SourceFile
from app.parsers.text import TextParser
from app.services.vision import MockVisionClient
from tests.support import make_app


def test_run_cpu_uses_worker_thread_and_propagates_exceptions() -> None:
    async def scenario() -> tuple[bool, str]:
        loop_thread = threading.current_thread()
        worker_thread = await run_cpu(threading.current_thread)

        def boom() -> None:
            raise ValueError("boom")

        try:
            await run_cpu(boom)
        except ValueError as exc:
            message = str(exc)
        else:  # pragma: no cover
            message = ""
        return worker_thread is not loop_thread, message

    different_thread, message = asyncio.run(scenario())
    assert different_thread
    assert message == "boom"


def test_run_cpu_does_not_block_event_loop() -> None:
    async def scenario() -> int:
        ticks = 0

        async def ticker() -> None:
            nonlocal ticks
            for _ in range(20):
                await asyncio.sleep(0.005)
                ticks += 1

        task = asyncio.create_task(ticker())
        await run_cpu(time.sleep, 0.1)  # 若直接在 loop 里 sleep，ticker 会被完全卡住
        await task
        return ticks

    assert asyncio.run(scenario()) >= 10


def test_bounded_executor_limits_concurrent_cpu_work() -> None:
    async def scenario() -> tuple[set[str], int]:
        executor = install_bounded_executor(2)

        def work() -> str:
            time.sleep(0.02)
            return threading.current_thread().name

        names = await asyncio.gather(*(run_cpu(work) for _ in range(6)))
        workers = getattr(executor, "_max_workers", 0)
        executor.shutdown(wait=False, cancel_futures=False)
        return set(names), workers

    names, workers = asyncio.run(scenario())
    assert workers == 2
    assert len(names) <= 2  # 6 个任务至多占 2 个线程
    assert all(name.startswith("doc2md-cpu") for name in names)
    assert 1 <= default_cpu_workers() <= 4


def test_parser_runs_local_cpu_work_off_the_event_loop(
    tmp_path: Path, monkeypatch
) -> None:
    seen: dict[str, threading.Thread] = {}
    original = text_module._convert_text_file

    def recording(path: Path, extension: str):
        seen["thread"] = threading.current_thread()
        return original(path, extension)

    monkeypatch.setattr(text_module, "_convert_text_file", recording)

    source_path = tmp_path / "note.txt"
    source_path.write_text("hello offload", encoding="utf-8")
    settings = get_settings()
    ctx = ParseContext(
        settings=settings,
        vision=MockVisionClient(),
        options=ParseOptions(),
        store=ArtifactStore(tmp_path / "artifacts", url_prefix="/artifacts/test"),
        request_id="20261208-000000-aaaaaaaa",
    )
    source = SourceFile(
        path=source_path,
        filename="note.txt",
        extension=".txt",
        mime="text/plain",
        size=source_path.stat().st_size,
    )

    async def scenario() -> tuple[str, threading.Thread]:
        result = await TextParser().parse(ctx, source)
        return result.markdown, threading.current_thread()

    markdown, loop_thread = asyncio.run(scenario())
    assert "hello offload" in markdown
    assert seen["thread"] is not loop_thread


def test_app_installs_bounded_executor(tmp_path: Path, monkeypatch) -> None:
    """走完整 HTTP 生命周期，确认解析步骤落在应用装好的有界线程池里。"""
    seen: dict[str, str] = {}
    original = text_module._convert_text_file

    def recording(path: Path, extension: str):
        seen["thread"] = threading.current_thread().name
        return original(path, extension)

    monkeypatch.setattr(text_module, "_convert_text_file", recording)

    app, _settings = make_app(tmp_path, cpu_workers=2)
    with TestClient(app, raise_server_exceptions=False) as client:
        response = client.post(
            "/api/v1/convert", files={"file": ("note.txt", b"hello bounded")}
        )

    assert response.status_code == 200
    assert "hello bounded" in response.json()["markdown"]
    assert seen["thread"].startswith("doc2md-cpu")


def test_heavy_parse_does_not_block_other_requests(tmp_path: Path, monkeypatch) -> None:
    """一个请求在线程里做 0.3s 的 CPU 活，健康检查仍应立刻返回。"""
    import httpx

    original = text_module._convert_text_file

    def slow(path: Path, extension: str):
        time.sleep(0.3)
        return original(path, extension)

    monkeypatch.setattr(text_module, "_convert_text_file", slow)

    app, _settings = make_app(tmp_path, cpu_workers=2)

    async def scenario() -> tuple[float, int, int]:
        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(
                transport=transport, base_url="http://test"
            ) as client:
                heavy = asyncio.create_task(
                    client.post(
                        "/api/v1/convert", files={"file": ("slow.txt", b"payload")}
                    )
                )
                await asyncio.sleep(0.02)  # 确保重活已经进入工作线程
                start = time.perf_counter()
                health = await client.get("/api/v1/health")
                latency = time.perf_counter() - start
                result = await heavy
                return latency, health.status_code, result.status_code

    latency, health_status, convert_status = asyncio.run(scenario())
    assert health_status == 200
    assert convert_status == 200
    assert latency < 0.2  # 若 CPU 活留在事件循环里，这里至少要等 0.3s
