"""产物清理逻辑测试：TTL 过期扫描、主动删除接口、即删模式。"""

from __future__ import annotations

import os
import sys
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))
sys.path.insert(0, str(PROJECT_ROOT / "scripts"))

os.environ["LLM_PROVIDER"] = "mock"

from app.config import get_settings, reset_settings_cache  # noqa: E402
from app.main import create_app  # noqa: E402
from app.services.cleanup import cleanup_expired, remove_request_dir  # noqa: E402

SAMPLES_DIR = PROJECT_ROOT / "samples"


def _ensure_samples() -> None:
    required = ["sample_image.png"]
    if all((SAMPLES_DIR / name).exists() for name in required):
        return
    import make_samples  # type: ignore[import-not-found]

    make_samples.main()


@pytest.fixture()
def client(tmp_path: Path):
    _ensure_samples()
    reset_settings_cache()
    settings = get_settings().model_copy(
        update={
            "work_dir": tmp_path,
            "llm_provider": "mock",
            "cleanup_interval_seconds": 0,  # 测试里关闭后台协程
        }
    )
    app = create_app(settings)
    with TestClient(app, raise_server_exceptions=False) as test_client:
        yield test_client, settings


def _post_image(test_client: TestClient):
    with (SAMPLES_DIR / "sample_image.png").open("rb") as handle:
        return test_client.post(
            "/api/v1/convert", files={"file": ("sample_image.png", handle)}
        )


def test_cleanup_expired_removes_only_old_dirs(tmp_path: Path) -> None:
    root = tmp_path / "artifacts"
    old_dir = root / "20200101-000000-aaaaaaaa"
    new_dir = root / "20300101-000000-bbbbbbbb"
    (old_dir / "source").mkdir(parents=True)
    (new_dir / "source").mkdir(parents=True)
    # 伪造成 2 天前修改
    old_ts = time.time() - 2 * 86400
    os.utime(old_dir, (old_ts, old_ts))

    removed = cleanup_expired(root, ttl_seconds=86400)

    assert removed == [old_dir.name]
    assert not old_dir.exists()
    assert new_dir.exists()


def test_cleanup_ignores_non_request_entries(tmp_path: Path) -> None:
    root = tmp_path / "artifacts"
    root.mkdir(parents=True)
    stray_file = root / "readme.txt"
    stray_file.write_text("keep me", encoding="utf-8")
    weird_dir = root / "etc"
    weird_dir.mkdir()

    removed = cleanup_expired(root, ttl_seconds=0)

    assert removed == []
    assert stray_file.exists()
    assert weird_dir.exists()


def test_remove_request_dir_rejects_traversal(tmp_path: Path) -> None:
    root = tmp_path / "artifacts"
    assert remove_request_dir(root, "../etc") is False
    assert remove_request_dir(root, "20261208-112030-zzzzzzzz/../../x") is False


def test_delete_artifact_endpoint(client) -> None:
    test_client, settings = client
    body = _post_image(test_client).json()
    request_id = body["request_id"]
    assert (settings.artifact_dir / request_id).exists()

    response = test_client.delete(f"/api/v1/artifacts/{request_id}")
    assert response.status_code == 200
    assert response.json() == {"request_id": request_id, "deleted": True}
    assert not (settings.artifact_dir / request_id).exists()

    # 再删一次：目录不存在，deleted=false 但不报错
    again = test_client.delete(f"/api/v1/artifacts/{request_id}")
    assert again.status_code == 200
    assert again.json()["deleted"] is False


def test_delete_artifact_rejects_bad_id(client) -> None:
    test_client, _ = client
    # 含斜杠的穿越路径匹配不到 {request_id} 单段路由，直接 404
    response = test_client.delete("/api/v1/artifacts/..%2F..%2Fetc")
    assert response.status_code == 404

    # 即使格式落在单段内但不符合 ID 规则，也不会删除任何东西
    response = test_client.delete("/api/v1/artifacts/evil-name")
    assert response.status_code == 200
    assert response.json()["deleted"] is False


def test_keep_artifacts_false_deletes_immediately(tmp_path: Path) -> None:
    _ensure_samples()
    reset_settings_cache()
    settings = get_settings().model_copy(
        update={
            "work_dir": tmp_path,
            "llm_provider": "mock",
            "keep_artifacts": False,
            "cleanup_interval_seconds": 0,
        }
    )
    app = create_app(settings)
    with TestClient(app, raise_server_exceptions=False) as test_client:
        response = _post_image(test_client)

    assert response.status_code == 200
    body = response.json()
    assert body["markdown_url"] is None
    assert body["source_url"] is None
    assert not (settings.artifact_dir / body["request_id"]).exists()
