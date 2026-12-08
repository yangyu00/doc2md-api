"""日志工具：统一格式，避免第三方库刷屏。"""

from __future__ import annotations

import logging
import sys

_LOG_FORMAT = "%(asctime)s | %(levelname)-7s | %(name)s | %(message)s"
_DEFAULT_DATEFMT = "%Y-%m-%d %H:%M:%S"


def setup_logging(level: str = "INFO") -> None:
    """初始化根 logger；重复调用是幂等的。"""
    root = logging.getLogger()
    resolved = getattr(logging, str(level).upper(), logging.INFO)
    root.setLevel(resolved)

    if not any(isinstance(h, logging.StreamHandler) for h in root.handlers):
        handler = logging.StreamHandler(sys.stdout)
        handler.setFormatter(logging.Formatter(_LOG_FORMAT, datefmt=_DEFAULT_DATEFMT))
        root.addHandler(handler)

    # 降低高频第三方库的噪声
    for noisy in ("httpx", "httpcore", "openai", "PIL", "pdfminer", "pymupdf"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


def get_logger(name: str) -> logging.Logger:
    return logging.getLogger(name)
