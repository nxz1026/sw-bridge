"""社工工作台（social-worker）HTTP 客户端（纯 v7）。

只通过 HTTP 调用 ``/api/v7/*``、``/api/copilot/chat``、``/api/sw/feishu/*``、
``/api/sw/me``、``/api/people`` 与 ``/api/kb/public/upload``。
"""

from __future__ import annotations

import contextlib
import contextvars
import mimetypes
import os
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence
from urllib.parse import quote, urlsplit

import httpx

from .config import BridgeConfig, ConfigError, load_config

PhotoFile = tuple[str, bytes | bytearray, str]

_LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}

FEISHU_OPEN_ID: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "sw_feishu_open_id", default=None
)


@contextlib.contextmanager
def use_feishu_open_id(open_id: str | None):
    """在当前异步上下文中绑定 X-Feishu-Open-Id。"""
    tok = FEISHU_OPEN_ID.set((open_id or "").strip() or None)
    try:
        yield
    finally:
        FEISHU_OPEN_ID.reset(tok)


class SwApiError(Exception):
    """社工 API 返回的业务错误（或网络/解析错误）。"""

    def __init__(
        self,
        code: str,
        message: str,
        hint: str = "",
        *,
        status_code: int | None = None,
        payload: Any = None,
    ) -> None:
        self.code = code
        self.message = message
        self.hint = hint
        self.status_code = status_code
        self.payload = payload
        super().__init__(self._format())

    def _format(self) -> str:
        parts = [f"[{self.code}] {self.message}"]
        if self.status_code is not None:
            parts.append(f"(HTTP {self.status_code})")
        if self.hint:
            parts.append(f"提示：{self.hint}")
        return " ".join(parts)

    def __repr__(self) -> str:
        return (
            f"SwApiError(code={self.code!r}, message={self.message!r}, "
            f"hint={self.hint!r}, status_code={self.status_code!r})"
        )


def normalize_base_url(base_url: str) -> str:
    """规范化 base_url（回环地址不补 ``/sw-api``，其余按部署约定自动补全）。"""
    if not isinstance(base_url, str) or not base_url.strip():
        raise ConfigError("base_url 必须是非空字符串")
    base = base_url.strip().rstrip("/")
    parsed = urlsplit(base)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ConfigError(f"base_url 非法：{base_url!r}")
    if base.endswith("/sw-api") or parsed.hostname in _LOOPBACK_HOSTS:
        return base
    return f"{base}/sw-api"


def _error_from_response(response: httpx.Response) -> SwApiError:
    code = f"HTTP_{response.status_code}"
    message = response.reason_phrase or "社工 API 请求失败"
    hint = ""
    payload: Any = None
    try:
        payload = response.json()
    except ValueError:
        payload = None

    if isinstance(payload, Mapping):
        error = payload.get("error")
        if isinstance(error, Mapping):
            code = str(error.get("code") or code)
            message = str(error.get("message") or message)
            hint = str(error.get("hint") or "")
        elif isinstance(error, str) and error:
            message = error
        elif isinstance(payload.get("detail"), Mapping):
            detail = payload["detail"]
            message = str(detail.get("message") or message)
            if detail.get("code"):
                code = str(detail["code"])
        elif isinstance(payload.get("detail"), str) and payload["detail"]:
            message = payload["detail"]
            if isinstance(payload.get("code"), str) and payload["code"]:
                code = payload["code"]

    return SwApiError(code, message, hint, status_code=response.status_code, payload=payload)


def _coerce_photo_file(item: Any) -> PhotoFile:
    """接受 ``(filename, bytes, content_type)`` 或本地文件路径。"""
    if isinstance(item, (str, os.PathLike)):
        path = Path(item)
        content_type = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        return path.name, path.read_bytes(), content_type
    if isinstance(item, Sequence) and not isinstance(item, (bytes, bytearray)):
        if len(item) != 3:
            raise ValueError("files 每项必须是 (filename, bytes, content_type) 三元组或文件路径")
        filename, content, content_type = item
        if not isinstance(filename, str) or not filename:
            raise ValueError("files 文件名必须是非空字符串")
        if not isinstance(content, (bytes, bytearray, memoryview)):
            raise ValueError("files 内容必须是 bytes")
        if not isinstance(content_type, str) or not content_type:
            raise ValueError("files content_type 必须是非空字符串")
        return filename, bytes(content), content_type
    raise ValueError("files 每项必须是 (filename, bytes, content_type) 三元组或文件路径")


class SocialWorkClient:
    """社工工作台 v7 API 异步客户端。"""

    def __init__(
        self,
        config: BridgeConfig | None = None,
        *,
        base_url: str | None = None,
        token: str | None = None,
        timeout: float | None = None,
        upload_defaults: Mapping[str, Any] | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        config_path: str | os.PathLike[str] | None = None,
    ) -> None:
        if config is not None:
            self.config = config
        else:
            try:
                self.config = load_config(config_path)
            except ConfigError:
                if base_url is None or token is None:
                    raise
                self.config = BridgeConfig()

        self.base_url = normalize_base_url(base_url or self.config.base_url)
        if token is None:
            token = self.config.resolve_token()
        token = token.strip()
        if not token:
            raise ConfigError("token 不能为空")
        self.token = token
        self.timeout = float(timeout if timeout is not None else self.config.timeout)
        defaults = dict(self.config.upload_defaults)
        if upload_defaults:
            defaults.update(upload_defaults)
        self.upload_defaults = defaults
        self._client = httpx.AsyncClient(
            verify=True,
            timeout=self.timeout,
            transport=transport,
            headers={"Authorization": f"Bearer {self.token}"},
        )

    async def __aenter__(self) -> "SocialWorkClient":
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        await self._client.aclose()

    async def _request(
        self,
        method: str,
        path: str,
        *,
        feishu_open_id: str | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        url = f"{self.base_url}{path}"
        oid = feishu_open_id if feishu_open_id is not None else FEISHU_OPEN_ID.get()
        if oid:
            extra_headers = dict(kwargs.pop("headers", None) or {})
            extra_headers["X-Feishu-Open-Id"] = oid
            kwargs["headers"] = extra_headers
        try:
            response = await self._client.request(method, url, **kwargs)
        except httpx.HTTPError as exc:
            raise SwApiError("HTTP_ERROR", f"请求社工 API 失败：{exc}", hint=url) from exc

        if response.status_code >= 400:
            raise _error_from_response(response)
        try:
            data = response.json()
        except ValueError as exc:
            raise SwApiError(
                "INVALID_RESPONSE", "社工 API 返回了非 JSON 响应", hint=url, status_code=response.status_code
            ) from exc
        if not isinstance(data, dict):
            raise SwApiError(
                "INVALID_RESPONSE", "社工 API 响应不是 JSON 对象", hint=url, status_code=response.status_code, payload=data
            )
        return data

    # --- 身份与飞书绑定 ---
    async def me(self, *, feishu_open_id: str | None = None) -> dict[str, Any]:
        return await self._request("GET", "/api/sw/me", feishu_open_id=feishu_open_id)

    async def create_feishu_bind_token(self, open_id: str) -> str:
        data = await self._request(
            "POST", "/api/sw/feishu/bind-token", feishu_open_id="", json={"open_id": open_id}
        )
        return str(data.get("token") or "").strip()

    async def create_feishu_login_token(self, open_id: str) -> str:
        data = await self._request(
            "POST", "/api/sw/feishu/login-token", feishu_open_id="", json={"open_id": open_id}
        )
        return str(data.get("token") or "").strip()

    # --- 人员通讯录 / 公共知识库 / Copilot ---
    async def people_due(self, *, limit: int = 10) -> dict[str, Any]:
        return await self._request(
            "GET",
            "/api/people",
            params={"follow_due": "true", "status": "active", "sort": "follow", "limit": limit},
        )

    async def people_link_activity(
        self, person_id: int, project: str, activity_dir: str, *, role: str = "participant"
    ) -> dict[str, Any]:
        return await self._request(
            "POST",
            f"/api/people/{int(person_id)}/activities",
            json={"project": project, "activity_dir": activity_dir, "role": role},
        )

    async def upload_public_kb_bytes(
        self,
        filename: str,
        data: bytes,
        *,
        category: str = "其他",
        feishu_open_id: str | None = None,
    ) -> dict[str, Any]:
        content_type = mimetypes.guess_type(filename)[0] or "application/octet-stream"
        return await self._request(
            "POST",
            "/api/kb/public/upload",
            data={"category": category or "其他"},
            files={"file": (filename, data, content_type)},
            feishu_open_id=feishu_open_id,
        )

    async def copilot_chat(
        self,
        message: str,
        *,
        session_id: str | None = None,
        active_project: str | None = None,
        active_activity: str | None = None,
        active_unit_id: str | None = None,
        feishu_open_id: str | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {"message": str(message or "").strip(), "stream": False}
        if session_id:
            body["session_id"] = session_id
        if active_project is not None:
            body["active_project"] = active_project
        if active_activity is not None:
            body["active_activity"] = active_activity
        if active_unit_id is not None:
            body["active_unit_id"] = active_unit_id
        return await self._request("POST", "/api/copilot/chat", json=body, feishu_open_id=feishu_open_id)

    # --- v7 领域模型 API（/api/v7/*）---
    async def v7_list_projects(self, *, feishu_open_id: str | None = None) -> list[dict[str, Any]]:
        data = await self._request("GET", "/api/v7/projects", feishu_open_id=feishu_open_id)
        return [
            p for p in (data.get("items") or [])
            if isinstance(p, dict) and p.get("id") and p.get("name") != "共享参考资料"
        ]

    async def v7_list_units(
        self, project_id: str, *, feishu_open_id: str | None = None
    ) -> list[dict[str, Any]]:
        seg = quote(str(project_id), safe="")
        data = await self._request("GET", f"/api/v7/projects/{seg}/units", feishu_open_id=feishu_open_id)
        return [u for u in (data.get("items") or []) if isinstance(u, dict) and u.get("id")]

    async def v7_get_unit(self, unit_id: str, *, feishu_open_id: str | None = None) -> dict[str, Any]:
        seg = quote(str(unit_id), safe="")
        return await self._request("GET", f"/api/v7/units/{seg}", feishu_open_id=feishu_open_id)

    async def v7_ingest_inbox(
        self,
        unit_id: str,
        *,
        files: Iterable[PhotoFile | str | os.PathLike[str]] | None = None,
        raw_text: str = "",
        auto_apply: bool = True,
        feishu_open_id: str | None = None,
    ) -> dict[str, Any]:
        seg = quote(str(unit_id), safe="")
        path = f"/api/v7/units/{seg}/inbox"
        form_files: list[tuple[str, PhotoFile]] = []
        if files:
            for item in files:
                filename, content, content_type = _coerce_photo_file(item)
                form_files.append(("files", (filename, content, content_type)))
        if form_files:
            data: dict[str, str] = {"auto_apply": "true" if auto_apply else "false"}
            if raw_text and raw_text.strip():
                data["raw_text"] = raw_text.strip()
            return await self._request("POST", path, data=data, files=form_files, feishu_open_id=feishu_open_id)
        return await self._request(
            "POST",
            path,
            json={"raw_text": (raw_text or "").strip(), "auto_apply": bool(auto_apply)},
            feishu_open_id=feishu_open_id,
        )

    async def v7_run_pack(
        self,
        unit_id: str,
        pack_kind: str = "post_pack",
        *,
        de_ai: bool = True,
        feishu_open_id: str | None = None,
    ) -> dict[str, Any]:
        seg_u, seg_p = quote(str(unit_id), safe=""), quote(str(pack_kind), safe="")
        return await self._request(
            "POST", f"/api/v7/units/{seg_u}/packs/{seg_p}", json={"de_ai": bool(de_ai)}, feishu_open_id=feishu_open_id
        )

    async def v7_submit_workflow(
        self,
        unit_id: str,
        *,
        action: str = "submit",
        note: str = "",
        feishu_open_id: str | None = None,
    ) -> dict[str, Any]:
        seg = quote(str(unit_id), safe="")
        return await self._request(
            "POST",
            f"/api/v7/units/{seg}/workflow",
            json={"action": action, "comment": note},
            feishu_open_id=feishu_open_id,
        )

    async def v7_tag_asset(
        self, asset_id: str, matched_items: list[str], *, feishu_open_id: str | None = None
    ) -> dict[str, Any]:
        seg = quote(str(asset_id), safe="")
        return await self._request(
            "PATCH",
            f"/api/v7/assets/{seg}/tags",
            json={"matched_items": [str(x) for x in matched_items if str(x).strip()]},
            feishu_open_id=feishu_open_id,
        )
