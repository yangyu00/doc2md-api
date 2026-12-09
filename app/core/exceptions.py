"""统一业务异常体系。

所有可预期的失败都抛出 Doc2MdError 的子类，由全局异常处理器统一转成 JSON 响应，
避免把内部堆栈直接暴露给调用方。
"""

from __future__ import annotations

from typing import Any


class Doc2MdError(Exception):
    """业务异常基类。"""

    status_code: int = 400
    code: str = "bad_request"

    def __init__(self, message: str, *, detail: Any = None) -> None:
        super().__init__(message)
        self.message = message
        self.detail = detail

    def to_payload(self) -> dict[str, Any]:
        payload: dict[str, Any] = {"error": self.code, "message": self.message}
        if self.detail is not None:
            payload["detail"] = self.detail
        return payload


class UnsupportedFileType(Doc2MdError):
    """扩展名不在支持范围内。"""

    status_code = 415
    code = "unsupported_file_type"


class FileTooLarge(Doc2MdError):
    """上传文件超过体积上限。"""

    status_code = 413
    code = "file_too_large"


class EmptyUpload(Doc2MdError):
    """上传了空文件。"""

    status_code = 400
    code = "empty_upload"


class ParseFailed(Doc2MdError):
    """文件已受理，但解析过程失败。"""

    status_code = 422
    code = "parse_failed"


class UpstreamModelError(Doc2MdError):
    """调用多模态大模型失败。"""

    status_code = 502
    code = "upstream_model_error"


class ConversionTimeout(Doc2MdError):
    """整体转换超时。"""

    status_code = 504
    code = "conversion_timeout"


class TooManyRequests(Doc2MdError):
    """在途转换数已达上限，排队等待超时。"""

    status_code = 429
    code = "too_many_requests"


class DependencyMissing(Doc2MdError):
    """运行环境缺少必要依赖（如 LibreOffice）。"""

    status_code = 500
    code = "dependency_missing"
