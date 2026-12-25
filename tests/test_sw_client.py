"""SocialWorkClient 上传方法测试（全部走 httpx.MockTransport，无真实网络）。"""

from __future__ import annotations

import asyncio
from email import policy
from email.parser import BytesParser
from pathlib import Path
from typing import Callable

import httpx
import pytest

from bridge.config import BridgeConfig
from bridge.sw_client import SocialWorkClient, SwApiError

BASE_URL = "http://127.0.0.1:8001"


def _parse_multipart(request: httpx.Request) -> dict[str, list[bytes]]:
    """把 multipart 请求体拆成 {字段名: [字段值, ...]}。"""
    prefix = b"Content-Type: " + request.headers["content-type"].encode() + b"\r\n\r\n"
    message = BytesParser(policy=policy.default).parsebytes(prefix + request.content)
    fields: dict[str, list[bytes]] = {}
    for part in message.iter_parts():
        name = part.get_param("name", header="content-disposition")
        if name is None:
            continue
        fields.setdefault(name, []).append(part.get_payload(decode=True) or b"")
    return fields


def _run_with_transport(
    handler: Callable[[httpx.Request], httpx.Response],
    action: Callable[[SocialWorkClient], object],
) -> tuple[object, httpx.Request]:
    """在 MockTransport 上执行一次客户端调用，返回 (结果, 捕获的请求)。"""
    captured: list[httpx.Request] = []

    def recording_handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return handler(request)

    async def main() -> object:
        client = SocialWorkClient(
            BridgeConfig(),
            base_url=BASE_URL,
            token="test-token",
            transport=httpx.MockTransport(recording_handler),
        )
        async with client:
            return await action(client)

    result = asyncio.run(main())
    assert len(captured) == 1, f"应只发出一次请求，实际 {len(captured)} 次"
    return result, captured[0]


def test_upload_project_file_url_and_fields(tmp_path: Path) -> None:
    source = tmp_path / "结项报告-2026.docx"
    source.write_bytes(b"project-report")

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"path": "报告/结项报告-2026.docx", "size": 14, "item": "01"},
        )

    result, request = _run_with_transport(
        handler, lambda client: client.upload_project_file("A社区项目", str(source))
    )

    assert result["path"] == "报告/结项报告-2026.docx"
    assert request.method == "POST"
    assert request.url.path == "/api/sw/project-files/upload"
    assert request.headers["content-type"].startswith("multipart/form-data")

    fields = _parse_multipart(request)
    assert list(fields) == ["project", "file"]
    assert fields["project"] == ["A社区项目".encode()]
    assert fields["file"] == [b"project-report"]

    disposition = request.content.decode("utf-8", "replace")
    assert 'filename="结项报告-2026.docx"' in disposition


def test_upload_activity_file_encodes_chinese_name(tmp_path: Path) -> None:
    source = tmp_path / "签到表.xlsx"
    source.write_bytes(b"sign-in")

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"path": "签到表.xlsx", "size": 7})

    _, request = _run_with_transport(
        handler,
        lambda client: client.upload_activity_file("A社区", "端午活动", str(source)),
    )

    assert request.method == "POST"
    assert (
        request.url.raw_path.decode()
        == "/api/projects/A%E7%A4%BE%E5%8C%BA/activities/%E7%AB%AF%E5%8D%88%E6%B4%BB%E5%8A%A8/upload"
    )
    assert "A%E7%A4%BE%E5%8C%BA" in str(request.url)
    assert request.url.path == "/api/projects/A社区/activities/端午活动/upload"


def test_upload_activity_file_passes_sub(tmp_path: Path) -> None:
    source = tmp_path / "现场照片.jpg"
    source.write_bytes(b"jpeg-bytes")

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"path": "照片/现场照片.jpg", "size": 10})

    _, request = _run_with_transport(
        handler,
        lambda client: client.upload_activity_file(
            "A社区", "端午活动", str(source), sub="照片"
        ),
    )

    fields = _parse_multipart(request)
    assert list(fields) == ["sub", "file"]
    assert fields["sub"] == ["照片".encode()]
    assert fields["file"] == [b"jpeg-bytes"]


def test_upload_activity_file_default_sub_is_empty(tmp_path: Path) -> None:
    source = tmp_path / "签到表.xlsx"
    source.write_bytes(b"sign-in")

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"path": "签到表.xlsx", "size": 7})

    _, request = _run_with_transport(
        handler,
        lambda client: client.upload_activity_file("A社区", "端午活动", str(source)),
    )

    assert _parse_multipart(request)["sub"] == [b""]


def test_upload_project_file_409_raises_sw_api_error(tmp_path: Path) -> None:
    source = tmp_path / "结项报告-2026.docx"
    source.write_bytes(b"project-report")

    def handler(request: httpx.Request) -> httpx.Response:
        # 服务端 /api/sw/* 的 ApiError(409, "DUPLICATE_NAME", ...) 形状
        return httpx.Response(
            409,
            json={
                "error": {
                    "code": "DUPLICATE_NAME",
                    "message": "同名文件已存在：结项报告-2026.docx",
                    "hint": "",
                }
            },
        )

    with pytest.raises(SwApiError) as excinfo:
        _run_with_transport(
            handler, lambda client: client.upload_project_file("A社区项目", str(source))
        )

    error = excinfo.value
    assert error.code == "DUPLICATE_NAME"
    assert error.status_code == 409
    assert "同名文件已存在" in error.message


def test_upload_activity_file_409_raises_sw_api_error(tmp_path: Path) -> None:
    source = tmp_path / "签到表.xlsx"
    source.write_bytes(b"sign-in")

    def handler(request: httpx.Request) -> httpx.Response:
        # 活动端点抛 HTTPException(409, "...")，非 /api/sw/* → {"detail": ...}
        return httpx.Response(409, json={"detail": "同名文件已存在：签到表.xlsx"})

    with pytest.raises(SwApiError) as excinfo:
        _run_with_transport(
            handler,
            lambda client: client.upload_activity_file("A社区", "端午活动", str(source)),
        )

    error = excinfo.value
    assert error.code == "HTTP_409"
    assert error.status_code == 409


def test_upload_project_file_missing_file(tmp_path: Path) -> None:
    missing = tmp_path / "不存在.pdf"

    def handler(request: httpx.Request) -> httpx.Response:  # pragma: no cover
        raise AssertionError("文件不存在时不应发出请求")

    with pytest.raises(FileNotFoundError):
        _run_with_transport(
            handler, lambda client: client.upload_project_file("A社区项目", str(missing))
        )


def test_upload_activity_file_missing_file(tmp_path: Path) -> None:
    missing = tmp_path / "不存在.pdf"

    def handler(request: httpx.Request) -> httpx.Response:  # pragma: no cover
        raise AssertionError("文件不存在时不应发出请求")

    with pytest.raises(FileNotFoundError):
        _run_with_transport(
            handler,
            lambda client: client.upload_activity_file(
                "A社区", "端午活动", str(missing)
            ),
        )
