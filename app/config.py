"""集中式配置。

优先级：真实环境变量 > 项目根目录下的 .env 文件 > 代码内默认值。
所有字段都可以用同名（大小写不敏感）环境变量覆盖。
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from app.core.offload import default_cpu_workers

PROJECT_ROOT = Path(__file__).resolve().parent.parent


class Settings(BaseSettings):
    """服务全量配置。"""

    model_config = SettingsConfigDict(
        env_file=str(PROJECT_ROOT / ".env"),
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    # ---------- 服务 ----------
    app_name: str = "doc2md-api"
    host: str = "0.0.0.0"
    port: int = 23345
    work_dir: Path = PROJECT_ROOT / "data"
    max_upload_mb: float = 50.0
    request_timeout: float = 600.0
    log_level: str = "INFO"
    # CPU 密集解析步骤（图片解码/切片、docx / pdf 本地解析、文件读写）的线程池上限。
    # 默认 min(4, CPU 核数)；调小可进一步压低高并发时的 CPU / 内存峰值。
    cpu_workers: int = Field(default_factory=default_cpu_workers, ge=1, le=64)
    # 同时在处理的「转换单元」上限。单文件请求算 1 个，batch 里每个文件各算 1 个。
    # 这是进程级总闸：CPU_WORKERS 管线程、LLM_CONCURRENCY 管模型，此值管在途请求堆积。
    max_inflight: int = Field(default=8, ge=1, le=512)
    # 槽位占满时允许排队等待的秒数；0 表示不排队，立即返回 429。
    inflight_wait_seconds: float = Field(default=30.0, ge=0.0, le=600.0)
    # 同时运行的 LibreOffice 子进程数（.doc / .rtf / .odt 转换）；每个进程内存开销较大。
    lo_concurrency: int = Field(default=2, ge=1, le=16)

    # ---------- 多模态大模型 ----------
    llm_provider: str = "openai"
    llm_base_url: str = "http://134.84.255.13:23471/v1"
    llm_api_key: str = "EMPTY"
    llm_model: str = "qwen2.5-vl-7b-instruct"
    llm_timeout: float = 120.0
    llm_max_tokens: int = 4096
    llm_temperature: float = 0.0
    llm_concurrency: int = 4
    llm_max_retries: int = 2

    # ---------- 图片预处理 ----------
    image_max_edge: int = 1568
    image_slice_overlap: float = 0.12

    # ---------- PDF ----------
    pdf_render_dpi: int = 200
    pdf_text_min_chars: int = 30
    pdf_extract_images: bool = True
    # 扫描页 OCR 分波大小：每波最多同时驻留这么多张整页 PNG，避免长 PDF 一次性渲染占满内存。
    # 实际每波取 min(LLM_CONCURRENCY, PDF_OCR_WAVE_SIZE)。
    pdf_ocr_wave_size: int = Field(default=4, ge=1, le=32)

    # ---------- 文档内嵌图片 ----------
    # 是否把 docx / pdf 里的内嵌图片抽到产物目录
    docx_extract_images: bool = True
    pdf_image_max_per_page: int = 5
    # 是否为每张内嵌图片调用视觉模型生成一句中文说明，并写进 Markdown
    describe_embedded_images: bool = True
    # 单张插图说明的最大输出长度
    image_caption_max_tokens: int = 200

    # ---------- 产物与清理 ----------
    keep_artifacts: bool = True
    # 产物保留小时数：超过后由后台任务自动删除；0 表示后台每次扫描都把已有请求目录判为过期
    artifact_ttl_hours: float = 24.0
    # 后台清理扫描间隔（秒）；<=0 表示不启动定时清理
    cleanup_interval_seconds: float = 300.0
    allowed_extensions: str = ""

    # ---------- 派生属性 ----------
    @field_validator("work_dir")
    @classmethod
    def _absolutize_work_dir(cls, value: Path) -> Path:
        value = Path(value).expanduser()
        if not value.is_absolute():
            value = (PROJECT_ROOT / value).resolve()
        return value

    @field_validator("llm_provider")
    @classmethod
    def _lower_provider(cls, value: str) -> str:
        return (value or "openai").strip().lower()

    @field_validator("llm_base_url")
    @classmethod
    def _normalize_base_url(cls, value: str) -> str:
        """归一化为 OpenAI SDK 要求的基础路径。

        既接受 ``http://host:port/v1``，也接受直接复制粘贴的完整端点
        ``http://host:port/v1/chat/completions``：后者会被去掉末尾的
        ``/chat/completions``，避免 SDK 再拼接时丢失 ``/v1``。
        """
        url = (value or "").strip().rstrip("/")
        return url.removesuffix("/chat/completions")

    @field_validator("log_level")
    @classmethod
    def _upper_log_level(cls, value: str) -> str:
        return (value or "INFO").strip().upper()

    @property
    def artifact_dir(self) -> Path:
        """单次转换的产物根目录。"""
        return self.work_dir / "artifacts"

    @property
    def max_upload_bytes(self) -> int:
        return int(self.max_upload_mb * 1024 * 1024)

    @property
    def allowed_extension_set(self) -> set[str] | None:
        """返回用户显式配置的扩展名白名单；未配置时返回 None，表示使用内置集合。"""
        raw = (self.allowed_extensions or "").strip()
        if not raw:
            return None
        items = {item.strip().lower() for item in raw.split(",") if item.strip()}
        normalized: set[str] = set()
        for item in items:
            normalized.add(item if item.startswith(".") else f".{item}")
        return normalized or None


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """进程内单例配置。"""
    return Settings()


def reset_settings_cache() -> None:
    """测试用：清空配置缓存。"""
    get_settings.cache_clear()
