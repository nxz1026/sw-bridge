"""FastAPI 桥接服务。

调用链：小程序 → 微信云函数 → 本服务（127.0.0.1:8002）→ 社工 API（127.0.0.1:8001）。

除 ``/health`` 外，所有端点强制 HMAC 鉴权：云函数对
``timestamp + "\\n" + body`` 做 HMAC-SHA256，请求头携带 ``X-Timestamp``
与 ``X-Signature``（hex 小写）。
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import os
import re
import tempfile
import time
from collections.abc import AsyncIterator
from datetime import date
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI, File, Form, Request, UploadFile
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

from .naming import make_photo_name
from .ocr import OcrEngine
from .sw_client import SocialWorkClient, SwApiError

logger = logging.getLogger("bridge.server")

VERSION = "0.1.0"

SECRET_ENV = "BRIDGE_SHARED_SECRET"
DEV_ENV = "BRIDGE_DEV"
MAX_SKEW_SECONDS = 300

_DEFAULT_EXT = ".jpg"
_SAFE_EXT = re.compile(r"^\.[A-Za-z0-9]{1,8}$")


# --------------------------------------------------------------------------- #
# 密钥加载
# --------------------------------------------------------------------------- #


def _resolve_secret() -> str:
    """启动时解析共享密钥；缺失且非开发模式时直接失败。"""
    secret = os.environ.get(SECRET_ENV, "").strip()
    if secret:
        return secret

    if os.environ.get(DEV_ENV) == "1":
        logger.warning(
            "!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!\n"
            "  BRIDGE_SHARED_SECRET 未设置，%s=1 开发模式：HMAC 签名校验已关闭。\n"
            "  该模式仅限本机调试，切勿在公网部署中启用！\n"
            "!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!",
            DEV_ENV,
        )
        return ""

    raise RuntimeError(
        f"环境变量 {SECRET_ENV} 未设置，拒绝在无共享密钥的情况下启动"
        f"（本地调试请设置 {DEV_ENV}=1）"
    )


_SECRET = _resolve_secret()


def _current_secret() -> str | None:
    """返回本次请求用于校验的密钥；``None`` 表示开发模式下跳过签名比对。"""
    secret = os.environ.get(SECRET_ENV, "").strip()
    if secret:
        return secret
    if _SECRET:
        return _SECRET
    return None


# --------------------------------------------------------------------------- #
# 错误模型
# --------------------------------------------------------------------------- #


class BridgeError(Exception):
    """带错误码与 HTTP 状态的桥接错误。"""

    def __init__(self, status_code: int, code: str, message: str = "") -> None:
        self.status_code = status_code
        self.code = code
        self.message = message
        super().__init__(f"[{code}] {message}" if message else f"[{code}]")


def _error_response(status_code: int, code: str, message: str = "") -> JSONResponse:
    return JSONResponse(
        status_code=status_code,
        content={"error": {"code": code, "message": message}},
    )


# --------------------------------------------------------------------------- #
# 应用与中间件
# --------------------------------------------------------------------------- #

app = FastAPI(
    title="social-worker bridge",
    version=VERSION,
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
)


@app.middleware("http")
async def cache_raw_body(request: Request, call_next):
    """在任何表单解析之前缓存原始请求体，供 HMAC 校验使用。"""
    request.state.raw_body = await request.body()
    return await call_next(request)


@app.exception_handler(BridgeError)
async def _handle_bridge_error(request: Request, exc: BridgeError) -> JSONResponse:
    return _error_response(exc.status_code, exc.code, exc.message)


@app.exception_handler(SwApiError)
async def _handle_sw_api_error(request: Request, exc: SwApiError) -> JSONResponse:
    return _error_response(502, exc.code, exc.message)


@app.exception_handler(Exception)
async def _handle_unexpected(request: Request, exc: Exception) -> JSONResponse:
    logger.exception("桥接服务内部错误：%s %s", request.method, request.url.path)
    return _error_response(500, "INTERNAL", "桥接服务内部错误")


# --------------------------------------------------------------------------- #
# 鉴权依赖
# --------------------------------------------------------------------------- #


async def require_signature(request: Request) -> None:
    """校验 X-Timestamp / X-Signature。"""
    timestamp = request.headers.get("X-Timestamp")
    signature = request.headers.get("X-Signature")

    if not timestamp or not signature:
        raise BridgeError(401, "UNAUTHORIZED", "缺少 X-Timestamp 或 X-Signature")

    try:
        sent_at = int(timestamp)
    except ValueError:
        raise BridgeError(401, "UNAUTHORIZED", "X-Timestamp 必须是 Unix 秒")

    if abs(time.time() - sent_at) > MAX_SKEW_SECONDS:
        raise BridgeError(401, "EXPIRED", "请求时间戳已过期")

    secret = _current_secret()
    if secret is None:
        # 开发模式（未配置密钥）：签名无法校验，仅保留时间戳检查。
        return

    raw_body = getattr(request.state, "raw_body", b"") or b""
    message = timestamp.encode("utf-8") + b"\n" + raw_body
    expected = hmac.new(secret.encode("utf-8"), message, hashlib.sha256).hexdigest()

    if not hmac.compare_digest(expected, signature.strip().lower()):
        raise BridgeError(401, "BAD_SIGNATURE", "签名不匹配")


Auth = [Depends(require_signature)]


# --------------------------------------------------------------------------- #
# 工具函数
# --------------------------------------------------------------------------- #


def _today() -> str:
    return date.today().isoformat()


def _suffix_of(filename: str | None) -> str:
    suffix = Path(filename or "").suffix
    if suffix and _SAFE_EXT.match(suffix):
        return suffix.lower()
    return _DEFAULT_EXT


def _safe_filename(filename: str | None, fallback: str) -> str:
    name = Path(filename or "").name.strip()
    return name or fallback


async def _recognize(image: bytes) -> str:
    """端侧 OCR；任何异常都退化为空文本，不向上抛。"""
    if not image:
        return ""
    try:
        return await run_in_threadpool(OcrEngine().recognize_text, image)
    except Exception:  # OCR 引擎缺模型、图片损坏等
        logger.warning("OCR 识别失败，退化为空文本", exc_info=True)
        return ""


async def _close_client(client: Any) -> None:
    closer = getattr(client, "aclose", None)
    if closer is None:
        return
    try:
        await closer()
    except Exception:  # 关闭失败不影响已经拿到的结果
        logger.warning("关闭社工客户端失败", exc_info=True)


async def get_client() -> AsyncIterator[Any]:
    """每个请求一个客户端；响应结束后（含异常）自动关闭。"""
    client = SocialWorkClient()
    try:
        yield client
    finally:
        await _close_client(client)


# --------------------------------------------------------------------------- #
# 端点
# --------------------------------------------------------------------------- #


@app.get("/health")
async def health() -> dict[str, Any]:
    return {"ok": True, "version": VERSION}


@app.post("/v1/ocr", dependencies=Auth)
async def ocr_image(
    file: UploadFile = File(...),
) -> dict[str, Any]:
    data = await file.read()
    text = await _recognize(data)
    suggested = make_photo_name(text, _today(), _suffix_of(file.filename))
    return {"ok": True, "text": text, "suggested_name": suggested, "chars": len(text)}


@app.post("/v1/photos", dependencies=Auth)
async def upload_photos(
    project: str = Form(...),
    activity: str = Form(...),
    shot_date: str = Form(""),
    scene: str = Form(""),
    files: list[UploadFile] = File(...),
    client: Any = Depends(get_client),
) -> dict[str, Any]:
    if not project.strip():
        raise BridgeError(400, "BAD_REQUEST", "project 不能为空")
    if not activity.strip():
        raise BridgeError(400, "BAD_REQUEST", "activity 不能为空")
    if not files:
        raise BridgeError(400, "BAD_REQUEST", "files 不能为空")

    shot_date = (shot_date or "").strip() or _today()
    scene = (scene or "").strip()
    renamed: list[dict[str, str]] = []

    with tempfile.TemporaryDirectory(prefix="bridge-photos-") as tmp_dir:
        paths: list[str] = []
        for index, upload in enumerate(files):
            original = _safe_filename(upload.filename, f"photo-{index}")
            data = await upload.read()
            text = await _recognize(data)

            new_name = make_photo_name(text, shot_date, _suffix_of(original))
            target = Path(tmp_dir) / new_name
            if target.exists():
                stem, ext = target.stem, target.suffix
                target = Path(tmp_dir) / f"{stem}-{index}{ext}"

            target.write_bytes(data)
            paths.append(str(target))
            renamed.append({"original": original, "renamed": target.name})

        result = await client.upload_photos(project, activity, paths, shot_date, scene)

    return {
        "ok": True,
        "saved": len(renamed),
        "renamed": renamed,
        "result": result,
    }


@app.post("/v1/project-files", dependencies=Auth)
async def upload_project_file(
    project: str = Form(...),
    file: UploadFile = File(...),
    client: Any = Depends(get_client),
) -> dict[str, Any]:
    if not project.strip():
        raise BridgeError(400, "BAD_REQUEST", "project 不能为空")

    with tempfile.TemporaryDirectory(prefix="bridge-project-") as tmp_dir:
        target = Path(tmp_dir) / _safe_filename(file.filename, "project-file")
        target.write_bytes(await file.read())
        result = await client.upload_project_file(project, str(target))

    return {"ok": True, "result": result}


@app.post("/v1/activity-files", dependencies=Auth)
async def upload_activity_file(
    project: str = Form(...),
    activity: str = Form(...),
    sub: str = Form(""),
    file: UploadFile = File(...),
    client: Any = Depends(get_client),
) -> dict[str, Any]:
    if not project.strip():
        raise BridgeError(400, "BAD_REQUEST", "project 不能为空")
    if not activity.strip():
        raise BridgeError(400, "BAD_REQUEST", "activity 不能为空")

    with tempfile.TemporaryDirectory(prefix="bridge-activity-") as tmp_dir:
        target = Path(tmp_dir) / _safe_filename(file.filename, "activity-file")
        target.write_bytes(await file.read())
        result = await client.upload_activity_file(
            project, activity, str(target), (sub or "").strip()
        )

    return {"ok": True, "result": result}


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="127.0.0.1", port=8002)
