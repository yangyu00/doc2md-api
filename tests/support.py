"""测试共享辅助：构造独立应用、按需生成样例文件。"""

from __future__ import annotations

from pathlib import Path

from fastapi import FastAPI

from app.config import Settings, get_settings, reset_settings_cache
from app.main import create_app

PROJECT_ROOT = Path(__file__).resolve().parent.parent
SAMPLES_DIR = PROJECT_ROOT / "samples"

DEFAULT_SAMPLES = (
    "sample_image.png",
    "sample_long_image.png",
    "sample_document.docx",
    "sample_text.pdf",
    "sample_scanned.pdf",
)


def ensure_samples(*names: str) -> None:
    """样例文件缺失时现场生成，保证测试自包含。"""
    required = names or DEFAULT_SAMPLES
    if all((SAMPLES_DIR / name).exists() for name in required):
        return
    import make_samples  # type: ignore[import-not-found]

    make_samples.main()


def make_app(tmp_path: Path, **overrides) -> tuple[FastAPI, Settings]:
    """构造一个使用临时产物目录、mock 视觉模型、关闭后台清理的应用。"""
    reset_settings_cache()
    settings = get_settings().model_copy(
        update={
            "work_dir": tmp_path,
            "llm_provider": "mock",
            "cleanup_interval_seconds": 0,
            **overrides,
        }
    )
    return create_app(settings), settings
