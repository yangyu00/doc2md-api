"""文档内嵌图片「插图内容说明」的测试。

覆盖：
- docx / pdf 的内嵌图片被抽取后调用视觉模型，说明写进 Markdown；
- 请求参数 describe_images=false 时只留图片引用，不调模型；
- 同一张图重复出现只在请求内调用一次模型（去重）；
- 单张说明生成失败时降级为仅保留图片引用，整体仍成功。
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))
sys.path.insert(0, str(PROJECT_ROOT / "scripts"))

os.environ["LLM_PROVIDER"] = "mock"

from app.config import get_settings, reset_settings_cache  # noqa: E402
from app.main import create_app  # noqa: E402
from app.services.vision import ImagePayload, VisionClient  # noqa: E402

SAMPLES_DIR = PROJECT_ROOT / "samples"


class CountingVision(VisionClient):
    """记录调用次数的假视觉客户端，用于验证去重与失败降级。"""

    name = "counting"
    model = "counting-vision"

    def __init__(self, *, fail: bool = False, caption: str = "模型生成的插图说明。") -> None:
        self.calls: list[str] = []
        self._fail = fail
        self._caption = caption

    async def image_to_markdown(
        self, image: ImagePayload, prompt: str, *, max_tokens: int | None = None
    ) -> str:
        self.calls.append(image.label)
        if self._fail:
            raise RuntimeError("模拟模型不可用")
        return self._caption


def _make_docx_with_images(path: Path, image_path: Path, times: int = 1) -> None:
    from docx import Document
    from docx.shared import Inches

    document = Document()
    document.add_heading("插图说明测试报告", level=1)
    document.add_paragraph("本文档用于验证内嵌图片的说明生成。")
    for _ in range(times):
        document.add_picture(str(image_path), width=Inches(2.5))
    document.save(str(path))


def _make_pdf_with_image(path: Path, image_path: Path) -> None:
    import fitz

    document = fitz.open()
    page = document.new_page()
    page.insert_text((72, 80), "PDF 内嵌图片测试报告", fontsize=20, fontname="china-s")
    body = [
        "本页为文本型页面，用于验证本地文本抽取与插图说明同时生效。",
        "编号：PDF-IMG-2026-1208",
        "日期：2026-12-08",
        "说明：本页下方插入了一张位图，应被抽取并调用视觉模型生成说明。",
    ]
    for index, text in enumerate(body):
        page.insert_text((72, 130 + index * 26), text, fontsize=12, fontname="china-s")
    page.insert_image(fitz.Rect(72, 260, 420, 500), filename=str(image_path))
    document.save(str(path))
    document.close()


@pytest.fixture(scope="module")
def samples(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Path]:
    if not (SAMPLES_DIR / "sample_image.png").exists():
        import make_samples  # type: ignore[import-not-found]

        make_samples.main()

    base = tmp_path_factory.mktemp("caption-samples")
    image = SAMPLES_DIR / "sample_image.png"
    docx_one = base / "one_image.docx"
    docx_two = base / "two_same_image.docx"
    pdf = base / "with_image.pdf"
    _make_docx_with_images(docx_one, image, times=1)
    _make_docx_with_images(docx_two, image, times=2)
    _make_pdf_with_image(pdf, image)
    return {"image": image, "docx_one": docx_one, "docx_two": docx_two, "pdf": pdf}


def _make_app(tmp_path: Path, **overrides):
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


def _post(client: TestClient, path: Path, **params):
    with path.open("rb") as handle:
        return client.post(
            "/api/v1/convert", files={"file": (path.name, handle)}, params=params or None
        )


def test_embedded_images_described_by_default() -> None:
    """默认配置下应开启插图说明。"""
    reset_settings_cache()
    assert get_settings().describe_embedded_images is True


def test_docx_image_gets_caption(tmp_path: Path, samples: dict[str, Path]) -> None:
    app, _ = _make_app(tmp_path / "docx")
    with TestClient(app, raise_server_exceptions=False) as client:
        response = _post(client, samples["docx_one"])

    assert response.status_code == 200
    body = response.json()
    markdown = body["markdown"]
    assert body["meta"]["images"] == 1
    assert body["meta"]["described_images"] == 1
    assert "![图 1](assets/" in markdown
    assert "*图 1：" in markdown


def test_pdf_embedded_image_gets_caption(tmp_path: Path, samples: dict[str, Path]) -> None:
    app, _ = _make_app(tmp_path / "pdf")
    with TestClient(app, raise_server_exceptions=False) as client:
        response = _post(client, samples["pdf"])

    assert response.status_code == 200
    body = response.json()
    assert body["meta"]["scanned_pages"] == 0  # 文本页，不应整页走 OCR
    assert body["meta"]["images"] == 1
    assert body["meta"]["described_images"] == 1
    assert "![图 1](assets/pdf-p1-image-001.png)" in body["markdown"]
    assert "*图 1：" in body["markdown"]


def test_caption_disabled_by_request(tmp_path: Path, samples: dict[str, Path]) -> None:
    app, _ = _make_app(tmp_path / "off")
    with TestClient(app, raise_server_exceptions=False) as client:
        response = _post(client, samples["docx_one"], describe_images="false")

    body = response.json()
    assert body["meta"]["images"] == 1
    assert body["meta"]["described_images"] == 0
    assert "*图 " not in body["markdown"]
    assert any("关闭插图说明" in item for item in body["warnings"])


def test_duplicate_image_calls_model_once(tmp_path: Path, samples: dict[str, Path]) -> None:
    vision = CountingVision()
    app, _ = _make_app(tmp_path / "dedup")
    with TestClient(app, raise_server_exceptions=False) as client:
        app.state.vision = vision
        response = _post(client, samples["docx_two"])

    body = response.json()
    assert body["meta"]["images"] == 2  # 两张都落盘
    assert body["meta"]["described_images"] == 2  # 两张都拿到了说明
    assert len(vision.calls) == 1  # 但模型只被调用一次（内容相同）


def test_caption_failure_degrades_gracefully(tmp_path: Path, samples: dict[str, Path]) -> None:
    vision = CountingVision(fail=True)
    app, _ = _make_app(tmp_path / "fail")
    with TestClient(app, raise_server_exceptions=False) as client:
        app.state.vision = vision
        response = _post(client, samples["docx_one"])

    assert response.status_code == 200
    body = response.json()
    assert body["meta"]["images"] == 1
    assert body["meta"]["described_images"] == 0
    assert "![图 1](assets/" in body["markdown"]  # 图片引用仍在
    assert "*图 " not in body["markdown"]  # 只是没有说明
    assert any("插图说明生成失败" in item for item in body["warnings"])


def test_caption_disabled_by_settings(tmp_path: Path, samples: dict[str, Path]) -> None:
    vision = CountingVision()
    app, _ = _make_app(tmp_path / "cfg-off", describe_embedded_images=False)
    with TestClient(app, raise_server_exceptions=False) as client:
        app.state.vision = vision
        response = _post(client, samples["docx_one"])

    body = response.json()
    assert body["meta"]["described_images"] == 0
    assert vision.calls == []  # 服务端关掉后完全不调模型
