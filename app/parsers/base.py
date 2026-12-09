"""解析器基础设施：统一的输入、输出与产物存储。

设计要点：
- 所有解析器都实现同一个 async 接口，便于按扩展名分派；
- 抽出来的图片统一交给 ArtifactStore 落盘，并把「相对路径 + 可访问 URL」一起返回，
  这样 markdown 里的图片引用既能被接口调用方下载，也能直接在产物目录里对上文件。
"""

from __future__ import annotations

import logging
import threading
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from functools import cached_property
from pathlib import Path
from typing import Any, ClassVar

from app.config import Settings
from app.core.logging import get_logger
from app.core.offload import check_cancelled
from app.services.vision import VisionClient
from app.utils.files import ensure_dir


@dataclass
class SourceFile:
    """一次解析的输入文件。"""

    path: Path
    filename: str
    extension: str
    mime: str
    size: int


@dataclass
class ParseOptions:
    """请求级别的可调参数。"""

    describe_images: bool = False
    language: str = "zh"
    max_tokens: int | None = None


@dataclass
class AssetRef:
    """一个被抽出来落盘的资源（主要是图片）。"""

    name: str
    path: str  # 相对产物目录，可直接写进 markdown
    url: str  # 对外可访问地址
    mime: str
    size: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "path": self.path,
            "url": self.url,
            "mime": self.mime,
            "size": self.size,
        }


@dataclass
class ParseResult:
    """解析产出的统一结构。"""

    markdown: str
    parser: str
    assets: list[AssetRef] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    meta: dict[str, Any] = field(default_factory=dict)


class ArtifactStore:
    """把产物写到本次请求的目录下，并生成对外 URL。"""

    def __init__(self, root: Path, url_prefix: str) -> None:
        self.root = ensure_dir(root)
        self.url_prefix = url_prefix.rstrip("/")
        self._counter = 0
        # 解析器可能在工作线程里落盘，文件名序号要保证线程安全
        self._counter_lock = threading.Lock()

    @property
    def assets_dir(self) -> Path:
        return ensure_dir(self.root / "assets")

    def save_asset(self, data: bytes, suffix: str, mime: str, *, stem: str = "asset") -> AssetRef:
        check_cancelled()  # 超时后不再往已清理的产物目录里写文件
        suffix = suffix if suffix.startswith(".") else f".{suffix}"
        with self._counter_lock:
            self._counter += 1
            name = f"{stem}-{self._counter:03d}{suffix}"
        target = self.assets_dir / name
        target.write_bytes(data)
        return AssetRef(
            name=name,
            path=f"assets/{name}",
            url=f"{self.url_prefix}/assets/{name}",
            mime=mime,
            size=len(data),
        )

    def save_text(self, relative_path: str, text: str) -> Path:
        check_cancelled()
        target = self.root / relative_path
        ensure_dir(target.parent)
        target.write_text(text, encoding="utf-8")
        return target


class _RequestLogger(logging.LoggerAdapter):
    """固定 logger 名，用 adapter 把 request_id 加进每条日志。

    之前按 request_id 取 logger，高并发下 logging 注册表只增不减；现在底层
    logger 恒为 ``app.parsers``，request_id 只出现在消息前缀里。
    """

    def process(self, msg: Any, kwargs: Any) -> tuple[Any, Any]:
        return f"[rid={self.extra['request_id']}] {msg}", kwargs


_PARSER_LOGGER = get_logger("app.parsers")


@dataclass
class ParseContext:
    """解析上下文：配置、模型客户端、产物存储一次注入。"""

    settings: Settings
    vision: VisionClient
    options: ParseOptions
    store: ArtifactStore
    request_id: str

    @cached_property
    def logger(self) -> logging.LoggerAdapter:
        return _RequestLogger(_PARSER_LOGGER, {"request_id": self.request_id})


class BaseParser(ABC):
    """解析器抽象基类。"""

    name: str = "base"
    extensions: ClassVar[frozenset[str]] = frozenset()
    description: str = ""

    @abstractmethod
    async def parse(self, ctx: ParseContext, source: SourceFile) -> ParseResult:
        """把文件解析成 Markdown。"""
