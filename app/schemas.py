"""接口出入参模型（Pydantic v2）。"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field


class AssetModel(BaseModel):
    """一个落盘的资源（图片等）。"""

    name: str
    path: str = Field(description="相对产物目录的路径，可直接写进 markdown")
    url: str = Field(description="对外可访问地址")
    mime: str
    size: int


class ConvertResponse(BaseModel):
    """单文件转换结果。"""

    request_id: str
    filename: str
    extension: str
    mime_type: str
    parser: str
    vision_provider: str
    vision_model: str
    markdown: str
    assets: list[AssetModel] = Field(default_factory=list)
    meta: dict[str, Any] = Field(default_factory=dict)
    warnings: list[str] = Field(default_factory=list)
    elapsed_ms: int
    markdown_url: str | None = Field(default=None, description="落盘 md 的访问地址")
    source_url: str | None = Field(default=None, description="原始文件的访问地址")


class BatchItem(BaseModel):
    """批量转换中的单个条目。"""

    filename: str
    ok: bool
    result: ConvertResponse | None = None
    error: str | None = None
    message: str | None = None


class BatchConvertResponse(BaseModel):
    batch_id: str
    total: int
    success: int
    failed: int
    items: list[BatchItem] = Field(default_factory=list)


class HealthResponse(BaseModel):
    status: str
    app: str
    version: str
    vision_provider: str
    vision_model: str
    llm_base_url: str
    describe_embedded_images: bool = Field(
        default=True, description="是否为文档内嵌图片调用视觉模型生成说明"
    )
    uptime_seconds: float
    supported_extensions: list[str]


class ParserInfo(BaseModel):
    parser: str
    description: str
    extensions: list[str]


class SupportedResponse(BaseModel):
    total: int
    extensions: list[str]
    parsers: list[ParserInfo]


class ErrorResponse(BaseModel):
    error: str
    message: str
    detail: Any | None = None


class DeleteArtifactResponse(BaseModel):
    request_id: str
    deleted: bool
