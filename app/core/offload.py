"""把 CPU 密集 / 阻塞式文件 IO 从事件循环里挪走，并在超时后让工作线程尽快停手。

三件事配合起来缓解并发高峰：

1. ``run_cpu`` 用 :func:`asyncio.to_thread` 执行同步代码。事件循环只负责调度、
   等待模型响应，不会被一次图片解码或 PDF 整页渲染独占；
2. 应用启动时把当前事件循环的默认 executor 换成**有界**线程池
   （``CPU_WORKERS``）。``asyncio.to_thread`` 默认就用这个 executor，
   因此并发请求再多，同时跑的 CPU 重活也有上限，不会把线程数和内存顶满；
3. ``Cancellation`` + ``check_cancelled``：Python 无法抢占工作线程，但可以在
   同步长循环里插入协作式检查点。超时/断连时置位信号，工作线程在下一个检查点
   提前返回，不再继续烧 CPU、不再往已清理的产物目录里写文件。

模型请求本身的并发仍由 ``LLM_CONCURRENCY`` 控制，两者互不影响。
"""

from __future__ import annotations

import asyncio
import contextvars
import os
import threading
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from typing import Any, TypeVar

T = TypeVar("T")

_DEFAULT_MAX_WORKERS = 4


# ------------------------------------------------------------------ 协作式取消


class Cancellation:
    """一次转换的协作式取消信号（跨 asyncio / 工作线程）。"""

    def __init__(self) -> None:
        self._event = threading.Event()

    def cancel(self) -> None:
        self._event.set()


# contextvars 会被 asyncio.to_thread 复制到工作线程，因此同步代码无需显式传参
_cancel_var: contextvars.ContextVar[threading.Event | None] = contextvars.ContextVar(
    "doc2md_cancel_event", default=None
)


class _CancelledInThread(Exception):
    """工作线程在检查点发现取消信号时抛出，由 run_cpu 转成 CancelledError。"""


_CANCELLED = object()


@contextmanager
def cancellation_scope(cancel: Cancellation) -> Iterator[Cancellation]:
    """在异步侧绑定取消信号；子协程与 to_thread 工作线程都会继承。"""
    token = _cancel_var.set(cancel._event)
    try:
        yield cancel
    finally:
        _cancel_var.reset(token)


def check_cancelled() -> None:
    """同步 CPU 步骤的检查点：取消已置位就立刻停手。

    放在长循环（逐页 / 逐块 / 逐片）与写盘之前。注意这是协作式的，
    无法打断正在执行的 C 扩展调用（如一次 get_pixmap），但能阻止后续步骤。
    """
    event = _cancel_var.get()
    if event is not None and event.is_set():
        raise _CancelledInThread()


# ------------------------------------------------------------------ 卸载入口


def default_cpu_workers() -> int:
    """CPU 线程池默认大小：不超过 4，也不超过机器核数。"""
    return min(_DEFAULT_MAX_WORKERS, max(1, os.cpu_count() or 1))


async def run_cpu(func: Callable[..., T], /, *args: Any, **kwargs: Any) -> T:
    """在工作线程里跑一段同步的 CPU 重活，返回其结果，不阻塞事件循环。

    - 入口先做取消检查：超时后才排到线程池的任务直接跳过，不白占槽位；
    - 同步函数内部检查点抛出的 ``_CancelledInThread`` 在这里转成
      ``asyncio.CancelledError``，避免「异常无人消费」告警，也避免把哨兵值
      当成正常结果返回给调用方；
    - 其余异常原样传播，业务错误码语义不变。
    """
    def wrapper() -> Any:
        try:
            check_cancelled()
            return func(*args, **kwargs)
        except _CancelledInThread:
            return _CANCELLED

    result = await asyncio.to_thread(wrapper)
    if result is _CANCELLED:
        raise asyncio.CancelledError()
    return result


def install_bounded_executor(max_workers: int) -> ThreadPoolExecutor:
    """给当前事件循环装一个有界的默认线程池，返回它以便停机时收尾。"""
    loop = asyncio.get_running_loop()
    executor = ThreadPoolExecutor(
        max_workers=max(1, int(max_workers)),
        thread_name_prefix="doc2md-cpu",
    )
    loop.set_default_executor(executor)
    return executor


class InflightLimiter:
    """进程级「在途转换单元」总闸：有界排队 + 排队超时，避免请求无限堆积。

    - ``wait_seconds > 0``：槽位占满时最多排队这么久，超时抛 ``asyncio.TimeoutError``；
    - ``wait_seconds == 0``：不排队，占满立即抛 ``asyncio.TimeoutError``。

    单文件请求占 1 个槽，batch 里每个文件各占 1 个槽，因此批量请求也受同一上限约束。
    """

    def __init__(self, limit: int, wait_seconds: float) -> None:
        self.limit = max(1, int(limit))
        self.wait_seconds = max(0.0, float(wait_seconds))
        self.active = 0
        # 在 lifespan（running loop）里构造，绑定到当前事件循环
        self._semaphore = asyncio.Semaphore(self.limit)

    @property
    def available(self) -> int:
        return self.limit - self.active

    async def acquire(self) -> None:
        if self.wait_seconds <= 0:
            # locked() 与 acquire() 之间没有 await 点，因此不存在竞态；
            # 未占满时 acquire 不会挂起，可安全地直接放行。
            if self._semaphore.locked():
                raise asyncio.TimeoutError
            await self._semaphore.acquire()
        else:
            await asyncio.wait_for(
                self._semaphore.acquire(), timeout=self.wait_seconds
            )
        self.active += 1

    def release(self) -> None:
        self.active -= 1
        self._semaphore.release()
