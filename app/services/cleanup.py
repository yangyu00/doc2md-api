"""产物目录的生命周期管理。

两类清理：
- 定时清理：后台协程按固定间隔扫描 artifacts 根目录，删除「修改时间早于 TTL」的
  请求目录。上传原始文件、抽出的图片、output.md 都在各自的请求目录下，整目录删除即可；
- 即时清理：KEEP_ARTIFACTS=false 时，转换结果已在响应体里返回，请求结束立刻删除该目录；
  也可通过 DELETE /api/v1/artifacts/{request_id} 主动删除。

只处理 artifacts 根目录的直接子目录，且目录名必须符合请求 ID 格式，避免误删。
"""

from __future__ import annotations

import asyncio
import re
import shutil
import time
from pathlib import Path

from app.core.logging import get_logger

logger = get_logger(__name__)

# 请求 ID 形如 20261208-112030-a1b2c3d4（批量子任务末尾再带 -01）
_REQUEST_ID_PATTERN = re.compile(r"^\d{8}-\d{6}-[0-9a-f]{8}(?:-\d{2})?$")


def is_request_dir(path: Path) -> bool:
    """判断一个路径是否为转换请求的产物目录（按命名格式白名单）。"""
    return path.is_dir() and bool(_REQUEST_ID_PATTERN.match(path.name))


def remove_request_dir(artifact_root: Path, request_id: str) -> bool:
    """删除单个请求的产物目录，返回是否真的删了。

    request_id 必须严格匹配命名格式，防止路径穿越。
    """
    if not _REQUEST_ID_PATTERN.match(request_id):
        return False
    target = (artifact_root / request_id).resolve()
    root = artifact_root.resolve()
    if root not in target.parents or target == root:
        return False
    if not target.is_dir():
        return False
    shutil.rmtree(target, ignore_errors=False)
    logger.info("已删除请求产物：%s", target)
    return True


def cleanup_expired(artifact_root: Path, ttl_seconds: float, *, now: float | None = None) -> list[str]:
    """同步删除所有超过 TTL 的请求目录，返回被删除的目录名列表。"""
    if not artifact_root.is_dir():
        return []
    cutoff = (now if now is not None else time.time()) - ttl_seconds
    removed: list[str] = []
    for child in artifact_root.iterdir():
        if not is_request_dir(child):
            continue
        try:
            age_anchor = child.stat().st_mtime
        except OSError:
            continue
        if age_anchor <= cutoff:
            try:
                shutil.rmtree(child)
            except OSError as exc:  # 并发删除或权限问题不应中断整轮清理
                logger.warning("删除过期产物失败 %s：%s", child, exc)
                continue
            removed.append(child.name)
    if removed:
        logger.info("过期产物清理：删除 %s 个目录（TTL=%ss）", len(removed), int(ttl_seconds))
    return removed


class ArtifactCleaner:
    """后台定时清理协程的生命周期包装。"""

    def __init__(self, artifact_root: Path, ttl_seconds: float, interval_seconds: float) -> None:
        self._root = artifact_root
        self._ttl = max(0.0, ttl_seconds)
        self._interval = max(1.0, interval_seconds)
        self._task: asyncio.Task[None] | None = None
        self._stop = asyncio.Event()

    def start(self) -> None:
        if self._task is None:
            self._stop.clear()
            self._task = asyncio.create_task(self._run(), name="artifact-cleaner")

    async def stop(self) -> None:
        if self._task is None:
            return
        self._stop.set()
        self._task.cancel()
        try:
            await self._task
        except (asyncio.CancelledError, Exception):  # noqa: BLE001
            pass
        self._task = None

    async def _run(self) -> None:
        # 启动先扫一遍，清理上次进程遗留的过期产物；之后按间隔循环
        while not self._stop.is_set():
            try:
                await asyncio.to_thread(cleanup_expired, self._root, self._ttl)
            except Exception as exc:  # noqa: BLE001 - 清理任务不能因异常退出
                logger.warning("产物清理轮询异常：%s", exc)
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=self._interval)
            except asyncio.TimeoutError:
                continue
