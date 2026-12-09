"""接口层自动化测试。

默认使用 mock 视觉模型（见 tests/conftest.py），不依赖外部模型即可跑通。
运行：cd doc2md-api && pytest -q
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from tests.support import SAMPLES_DIR, ensure_samples, make_app


@pytest.fixture(scope="module")
def client(tmp_path_factory: pytest.TempPathFactory) -> TestClient:
    ensure_samples()
    app, _settings = make_app(tmp_path_factory.mktemp("doc2md-artifacts"))
    with TestClient(app, raise_server_exceptions=False) as test_client:
        yield test_client


def _post_file(client: TestClient, name: str, **params):
    with (SAMPLES_DIR / name).open("rb") as handle:
        return client.post(
            "/api/v1/convert", files={"file": (name, handle)}, params=params or None
        )


def test_health(client: TestClient) -> None:
    response = client.get("/api/v1/health")
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ok"
    assert body["vision_provider"] == "mock"
    assert ".pdf" in body["supported_extensions"]
    assert ".docx" in body["supported_extensions"]


def test_supported(client: TestClient) -> None:
    response = client.get("/api/v1/supported")
    assert response.status_code == 200
    body = response.json()
    assert body["total"] >= 8
    names = {item["parser"] for item in body["parsers"]}
    assert {"image", "pdf", "docx", "legacy-doc", "text"} <= names


def test_convert_image(client: TestClient) -> None:
    response = _post_file(client, "sample_image.png")
    assert response.status_code == 200
    body = response.json()
    assert body["parser"] == "image"
    assert body["meta"]["slices"] == 1
    assert body["markdown"].strip()
    assert body["markdown_url"].endswith("output.md")


def test_convert_long_image_is_sliced(client: TestClient) -> None:
    response = _post_file(client, "sample_long_image.png")
    assert response.status_code == 200
    body = response.json()
    assert body["parser"] == "image"
    assert body["meta"]["slices"] >= 2


def test_convert_docx(client: TestClient) -> None:
    response = _post_file(client, "sample_document.docx")
    assert response.status_code == 200
    body = response.json()
    markdown = body["markdown"]

    assert body["parser"] == "docx"
    assert "# 文档解析测试报告" in markdown
    assert "## 一、概述" in markdown
    assert "**加粗强调内容**" in markdown
    assert "- 列表项一：校验标题层级" in markdown
    assert "| 项目 | 数量 | 金额 |" in markdown
    assert len(body["assets"]) == 1
    assert body["assets"][0]["path"].startswith("assets/")


def test_convert_text_pdf(client: TestClient) -> None:
    response = _post_file(client, "sample_text.pdf")
    assert response.status_code == 200
    body = response.json()
    assert body["parser"] == "pdf"
    assert body["meta"]["pages"] == 1
    assert body["meta"]["scanned_pages"] == 0
    assert "PDF 解析测试报告" in body["markdown"]


def test_convert_scanned_pdf_uses_vision(client: TestClient) -> None:
    response = _post_file(client, "sample_scanned.pdf")
    assert response.status_code == 200
    body = response.json()
    assert body["parser"] == "pdf"
    assert body["meta"]["scanned_pages"] == 1
    # mock 客户端会回显图片来源，说明扫描页确实走了视觉通路
    assert "pdf-page-1" in body["markdown"]


def test_markdown_output_format(client: TestClient) -> None:
    response = _post_file(client, "sample_text.pdf", format="markdown")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/markdown")
    assert response.headers["X-Parser"] == "pdf"
    assert "PDF 解析测试报告" in response.text


def test_artifact_is_served(client: TestClient) -> None:
    response = _post_file(client, "sample_document.docx")
    asset_url = response.json()["assets"][0]["url"]
    artifact = client.get(asset_url)
    assert artifact.status_code == 200
    assert artifact.headers["content-type"].startswith("image/")


def test_unsupported_type(client: TestClient) -> None:
    response = client.post("/api/v1/convert", files={"file": ("bad.xyz", b"whatever")})
    assert response.status_code == 415
    assert response.json()["error"] == "unsupported_file_type"


def test_empty_file(client: TestClient) -> None:
    response = client.post("/api/v1/convert", files={"file": ("empty.png", b"")})
    assert response.status_code == 400
    assert response.json()["error"] == "empty_upload"


def test_batch_convert(client: TestClient) -> None:
    with (SAMPLES_DIR / "sample_image.png").open("rb") as image, (
        SAMPLES_DIR / "sample_text.pdf"
    ).open("rb") as pdf:
        response = client.post(
            "/api/v1/convert/batch",
            files=[
                ("files", ("sample_image.png", image, "image/png")),
                ("files", ("sample_text.pdf", pdf, "application/pdf")),
            ],
        )
    assert response.status_code == 200
    body = response.json()
    assert body["total"] == 2
    assert body["success"] == 2
    assert [item["result"]["parser"] for item in body["items"]] == ["image", "pdf"]
