"""bridge/server.py 的端点与鉴权测试。

用 TestClient 驱动，OCR 引擎与社工客户端全部替换为假实现，
不发任何网络请求、不加载真实模型。
"""

from __future__ import annotations

import hashlib
import hmac
import os
import time
from datetime import date
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

TEST_SECRET = "unit-test-secret"
os.environ["BRIDGE_SHARED_SECRET"] = TEST_SECRET
os.environ.pop("BRIDGE_DEV", None)

from bridge import server  # noqa: E402  (必须在设置环境变量之后导入)

client = TestClient(server.app, raise_server_exceptions=False)


# --------------------------------------------------------------------------- #
# 假实现
# --------------------------------------------------------------------------- #


class FakeOcrEngine:
    """按图片内容返回固定文本；空图片返回空串（与真实实现一致）。"""

    def recognize_text(self, image: bytes) -> str:
        if not image:
            return ""
        return "家访记录 张三"


class FakeClient:
    instances: list["FakeClient"] = []

    def __init__(self) -> None:
        self.calls: dict[str, dict] = {}
        self.snapshots: dict[str, list[tuple[str, bytes]]] = {}
        self.closed = False
        FakeClient.instances.append(self)

    async def upload_photos(self, project, activity, files, shot_date, scene=""):
        paths = list(files)
        self.calls["upload_photos"] = {
            "project": project,
            "activity": activity,
            "files": paths,
            "shot_date": shot_date,
            "scene": scene,
        }
        self.snapshots["upload_photos"] = [
            (Path(p).name, Path(p).read_bytes()) for p in paths
        ]
        return {"uploaded": len(paths)}

    async def upload_project_file(self, project, file_path):
        self.calls["upload_project_file"] = {
            "project": project,
            "file_path": file_path,
        }
        self.snapshots["upload_project_file"] = [
            (Path(file_path).name, Path(file_path).read_bytes())
        ]
        return {"uploaded": 1}

    async def upload_activity_file(self, project, activity, file_path, sub=""):
        self.calls["upload_activity_file"] = {
            "project": project,
            "activity": activity,
            "file_path": file_path,
            "sub": sub,
        }
        self.snapshots["upload_activity_file"] = [
            (Path(file_path).name, Path(file_path).read_bytes())
        ]
        return {"uploaded": 1}

    async def aclose(self) -> None:
        self.closed = True


@pytest.fixture
def fake_backend(monkeypatch):
    FakeClient.instances.clear()
    monkeypatch.setattr(server, "OcrEngine", FakeOcrEngine)
    monkeypatch.setattr(server, "SocialWorkClient", FakeClient)
    return FakeClient


# --------------------------------------------------------------------------- #
# multipart / 签名工具
# --------------------------------------------------------------------------- #

BOUNDARY = "----bridgetestboundary"


def build_multipart(
    fields: dict[str, str],
    files: list[tuple[str, str, bytes]],
) -> tuple[bytes, str]:
    """手写 multipart 请求体，便于对原始字节做 HMAC。"""
    chunks: list[bytes] = []
    for name, value in fields.items():
        chunks.append(
            f'--{BOUNDARY}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n'.encode()
            + value.encode("utf-8")
            + b"\r\n"
        )
    for name, filename, content in files:
        chunks.append(
            (
                f'--{BOUNDARY}\r\nContent-Disposition: form-data; name="{name}"; '
                f'filename="{filename}"\r\nContent-Type: application/octet-stream\r\n\r\n'
            ).encode()
            + content
            + b"\r\n"
        )
    chunks.append(f"--{BOUNDARY}--\r\n".encode())
    return b"".join(chunks), f"multipart/form-data; boundary={BOUNDARY}"


def sign_headers(
    body: bytes,
    *,
    timestamp: int | None = None,
    secret: str = TEST_SECRET,
) -> dict[str, str]:
    ts = str(int(time.time()) if timestamp is None else timestamp)
    signature = hmac.new(
        secret.encode("utf-8"), ts.encode("utf-8") + b"\n" + body, hashlib.sha256
    ).hexdigest()
    return {"X-Timestamp": ts, "X-Signature": signature}


def post_multipart(
    path: str,
    fields: dict[str, str],
    files: list[tuple[str, str, bytes]],
    *,
    timestamp: int | None = None,
    secret: str = TEST_SECRET,
    signed: bool = True,
):
    body, content_type = build_multipart(fields, files)
    headers = {"Content-Type": content_type}
    if signed:
        extra = sign_headers(body, timestamp=timestamp, secret=secret)
        headers["X-Timestamp"] = extra["X-Timestamp"]
        headers["X-Signature"] = extra["X-Signature"]
    return client.post(path, content=body, headers=headers)


# --------------------------------------------------------------------------- #
# 测试
# --------------------------------------------------------------------------- #


def test_health_is_public():
    response = client.get("/health")

    assert response.status_code == 200
    payload = response.json()
    assert payload["ok"] is True
    assert payload["version"] == server.VERSION


def test_missing_signature_is_rejected():
    body, content_type = build_multipart({}, [("file", "a.jpg", b"fake-image")])
    response = client.post(
        "/v1/ocr", content=body, headers={"Content-Type": content_type}
    )

    assert response.status_code == 401
    assert response.json() == {
        "error": {"code": "UNAUTHORIZED", "message": "缺少 X-Timestamp 或 X-Signature"}
    }


def test_valid_signature_passes(fake_backend):
    response = post_multipart(
        "/v1/ocr", {}, [("file", "note.jpg", b"fake-image")]
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["ok"] is True
    assert payload["text"] == "家访记录 张三"
    assert payload["chars"] == len("家访记录 张三")
    assert payload["suggested_name"] == f"{date.today().isoformat()}_家访记录 张三.jpg"


def test_bad_signature_is_rejected(fake_backend):
    response = post_multipart(
        "/v1/ocr", {}, [("file", "note.jpg", b"fake-image")], secret="wrong-secret"
    )

    assert response.status_code == 401
    assert response.json()["error"]["code"] == "BAD_SIGNATURE"


def test_expired_timestamp_is_rejected(fake_backend):
    response = post_multipart(
        "/v1/ocr",
        {},
        [("file", "note.jpg", b"fake-image")],
        timestamp=int(time.time()) - 400,
    )

    assert response.status_code == 401
    assert response.json()["error"]["code"] == "EXPIRED"


def test_ocr_empty_image_falls_back_without_error(fake_backend):
    response = post_multipart("/v1/ocr", {}, [("file", "blank.jpg", b"")])

    assert response.status_code == 200
    payload = response.json()
    assert payload["text"] == ""
    assert payload["chars"] == 0
    assert payload["suggested_name"] == f"{date.today().isoformat()}_图片.jpg"


def test_photos_calls_upload_photos_with_renamed_temp_paths(fake_backend):
    response = post_multipart(
        "/v1/photos",
        {
            "project": "示范项目",
            "activity": "12月家访",
            "shot_date": "2026-12-03",
            "scene": "办公室",
        },
        [
            ("files", "IMG_0001.jpg", b"fake-image-1"),
            ("files", "IMG_0002.jpg", b"fake-image-2"),
        ],
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["ok"] is True
    assert payload["saved"] == 2

    assert len(fake_backend.instances) == 1
    instance = fake_backend.instances[0]
    call = instance.calls["upload_photos"]
    assert call["project"] == "示范项目"
    assert call["activity"] == "12月家访"
    assert call["shot_date"] == "2026-12-03"
    assert call["scene"] == "办公室"
    assert len(call["files"]) == 2

    # 临时文件在调用时存在，且已按 OCR 文本改名、内容未被篡改
    expected_name = "2026-12-03_家访记录 张三.jpg"
    assert [name for name, _ in instance.snapshots["upload_photos"]] == [
        expected_name,
        "2026-12-03_家访记录 张三-1.jpg",
    ]
    assert [content for _, content in instance.snapshots["upload_photos"]] == [
        b"fake-image-1",
        b"fake-image-2",
    ]

    # 第二个同名文件自动加了序号，避免互相覆盖
    assert payload["renamed"] == [
        {"original": "IMG_0001.jpg", "renamed": expected_name},
        {"original": "IMG_0002.jpg", "renamed": "2026-12-03_家访记录 张三-1.jpg"},
    ]

    # TemporaryDirectory 已清理
    assert all(not Path(path).exists() for path in call["files"])
    assert instance.closed is True


def test_photos_defaults_shot_date_to_today(fake_backend):
    response = post_multipart(
        "/v1/photos",
        {"project": "p", "activity": "a"},
        [("files", "x.jpg", b"fake-image")],
    )

    assert response.status_code == 200
    call = fake_backend.instances[0].calls["upload_photos"]
    assert call["shot_date"] == date.today().isoformat()
    assert call["scene"] == ""


def test_project_file_endpoint(fake_backend):
    response = post_multipart(
        "/v1/project-files",
        {"project": "示范项目"},
        [("file", "立项书.docx", b"fake-docx")],
    )

    assert response.status_code == 200
    assert response.json() == {"ok": True, "result": {"uploaded": 1}}

    instance = fake_backend.instances[0]
    call = instance.calls["upload_project_file"]
    assert call["project"] == "示范项目"
    assert instance.snapshots["upload_project_file"] == [("立项书.docx", b"fake-docx")]
    assert not Path(call["file_path"]).exists()


def test_activity_file_endpoint(fake_backend):
    response = post_multipart(
        "/v1/activity-files",
        {"project": "示范项目", "activity": "12月家访", "sub": "签到表"},
        [("file", "签到.pdf", b"fake-pdf")],
    )

    assert response.status_code == 200
    assert response.json() == {"ok": True, "result": {"uploaded": 1}}

    instance = fake_backend.instances[0]
    call = instance.calls["upload_activity_file"]
    assert call["project"] == "示范项目"
    assert call["activity"] == "12月家访"
    assert call["sub"] == "签到表"
    assert instance.snapshots["upload_activity_file"] == [("签到.pdf", b"fake-pdf")]
    assert not Path(call["file_path"]).exists()


def test_missing_required_field_is_400(fake_backend):
    response = post_multipart(
        "/v1/photos",
        {"project": "p"},  # 缺 activity
        [("files", "x.jpg", b"fake-image")],
    )

    assert response.status_code == 422
