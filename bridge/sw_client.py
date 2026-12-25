"""社工工作台（social-worker）HTTP 客户端。

只通过 HTTP 调用 ``/api/sw/*``，不 import 社工代码、不连接其数据库。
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

from .config import (
    BridgeConfig,
    ConfigError,
    load_config,
)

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
    """规范化 base_url。

    - 去掉末尾斜杠；
    - 已以 ``/sw-api`` 结尾时保持原样；
    - 本机直连（127.0.0.1 / localhost / ::1）时不补前缀，因为本地服务
      直接把 ``/api/sw`` 挂在根路径；
    - 其余地址按部署约定自动补 ``/sw-api``。
    """
    if not isinstance(base_url, str) or not base_url.strip():
        raise ConfigError("base_url 必须是非空字符串")

    base = base_url.strip().rstrip("/")
    parsed = urlsplit(base)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ConfigError(f"base_url 非法：{base_url!r}")

    if base.endswith("/sw-api"):
        return base
    if parsed.hostname in _LOOPBACK_HOSTS:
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
            # 非 /api/sw/* 端点（如通讯录）的错误体是 {"detail": "...", "code": "..."}
            message = payload["detail"]
            if isinstance(payload.get("code"), str) and payload["code"]:
                code = payload["code"]

    return SwApiError(
        code,
        message,
        hint,
        status_code=response.status_code,
        payload=payload,
    )


def _coerce_photo_file(item: Any) -> PhotoFile:
    """接受 ``(filename, bytes, content_type)`` 或本地文件路径。"""
    if isinstance(item, (str, os.PathLike)):
        path = Path(item)
        content_type = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        return path.name, path.read_bytes(), content_type

    if isinstance(item, Sequence) and not isinstance(item, (bytes, bytearray)):
        if len(item) != 3:
            raise ValueError(
                "files 每项必须是 (filename, bytes, content_type) 三元组或文件路径"
            )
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
    """社工工作台 API 异步客户端。"""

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
                # 显式给了 base_url 与 token 时，配置文件只是可选覆盖（机器人场景常见）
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
            raise SwApiError(
                "HTTP_ERROR",
                f"请求社工 API 失败：{exc}",
                hint=url,
            ) from exc

        if response.status_code >= 400:
            raise _error_from_response(response)

        try:
            data = response.json()
        except ValueError as exc:
            raise SwApiError(
                "INVALID_RESPONSE",
                "社工 API 返回了非 JSON 响应",
                hint=url,
                status_code=response.status_code,
            ) from exc

        if not isinstance(data, dict):
            raise SwApiError(
                "INVALID_RESPONSE",
                "社工 API 响应不是 JSON 对象",
                hint=url,
                status_code=response.status_code,
                payload=data,
            )
        return data

    async def classify(
        self,
        *,
        kind: str = "photo",
        filename: str = "",
        ocr_text: str = "",
        caption: str = "",
        use_decision: bool = False,
    ) -> dict[str, Any]:
        """调用统一智能分类接口（图片三分流 / 文档子目录分流）。"""
        body = {
            "kind": kind,
            "filename": filename,
            "ocr_text": ocr_text,
            "caption": caption,
            "use_decision": bool(use_decision),
        }
        return await self._request("POST", "/api/sw/classify", json=body)

    async def ask(
        self,
        question: str,
        *,
        project: str = "",
        max_chars: int = 220,
        top_k: int = 5,
    ) -> dict[str, Any]:
        """调用统一智能问答接口。"""
        body = {
            "question": question,
            "project": project,
            "max_chars": int(max_chars),
            "top_k": int(top_k),
        }
        return await self._request("POST", "/api/sw/ask", json=body)

    async def me(self, *, feishu_open_id: str | None = None) -> dict[str, Any]:
        """当前 token 对应的账号信息。"""
        return await self._request("GET", "/api/sw/me", feishu_open_id=feishu_open_id)

    async def create_feishu_bind_token(self, open_id: str) -> str:
        """为未绑定的飞书 open_id 申请一次性工作台绑定 token。"""
        data = await self._request(
            "POST",
            "/api/sw/feishu/bind-token",
            feishu_open_id="",
            json={"open_id": open_id},
        )
        return str(data.get("token") or "").strip()

    async def create_feishu_login_token(self, open_id: str) -> str:
        """为已绑定的飞书 open_id 申请 60s 一次性 Web 免登票据。"""
        data = await self._request(
            "POST",
            "/api/sw/feishu/login-token",
            feishu_open_id="",
            json={"open_id": open_id},
        )
        return str(data.get("token") or "").strip()

    async def projects(self, *, feishu_open_id: str | None = None) -> list[str]:
        """有读/写权限的现场项目名清单（排除公共知识库「共享参考资料」）。"""
        me = await self.me(feishu_open_id=feishu_open_id)
        return [
            name for name in (me.get("projects") or {})
            if name and name != "共享参考资料"
        ]

    async def activities(
        self, project: str, *, feishu_open_id: str | None = None
    ) -> list[str]:
        """项目下已有活动目录名；只给用户挑，不做业务判断。"""
        seg = quote(project, safe="")
        data = await self._request(
            "GET",
            f"/api/sw/projects/{seg}/activities",
            feishu_open_id=feishu_open_id,
        )
        rows = data.get("existing") or []
        names: list[str] = []
        for row in rows:
            if isinstance(row, str):
                names.append(row)
            elif isinstance(row, dict):
                name = row.get("dirname") or row.get("name")
                if name:
                    names.append(str(name))
        return names

    async def activity_detail(self, project: str, activity: str) -> dict[str, Any]:
        """活动详情：``files`` / ``dirs`` / ``status`` / ``check``（材料齐备核对）。"""
        seg_p, seg_a = quote(project, safe=""), quote(activity, safe="")
        return await self._request(
            "GET", f"/api/projects/{seg_p}/activities/{seg_a}"
        )

    async def photos(self, project: str, activity: str) -> list[dict[str, Any]]:
        """活动照片清单（含缩略图 data URI，注意体积）。"""
        seg_p, seg_a = quote(project, safe=""), quote(activity, safe="")
        data = await self._request(
            "GET", f"/api/projects/{seg_p}/activities/{seg_a}/photos"
        )
        return data if isinstance(data, list) else []

    async def download(
        self, project: str, activity: str, path: str
    ) -> bytes:
        """下载活动内的单个文件（``path`` 相对活动目录）。"""
        seg_p, seg_a = quote(project, safe=""), quote(activity, safe="")
        url = f"{self.base_url}/api/projects/{seg_p}/activities/{seg_a}/download"
        try:
            response = await self._client.request("GET", url, params={"path": path})
        except httpx.HTTPError as exc:
            raise SwApiError("HTTP_ERROR", f"下载失败：{exc}", hint=url) from exc
        if response.status_code >= 400:
            raise _error_from_response(response)
        return response.content

    async def precheck(
        self,
        project: str,
        activity: str,
        hashes: Iterable[str],
        shot_date: str | None = None,
        scene: str | None = None,
    ) -> dict[str, Any]:
        """上传前按 sha256 去重预检，只比对不落盘。"""
        body = {
            "project": project,
            "activity": activity,
            "hashes": [str(item) for item in hashes],
            "shot_date": shot_date,
            "scene": scene,
        }
        return await self._request("POST", "/api/sw/photos/precheck", json=body)

    async def upload_photos(
        self,
        project: str,
        activity: str,
        files: Iterable[PhotoFile | str | os.PathLike[str]],
        shot_date: str,
        scene: str = "",
        note: str = "",
        allow_duplicate: bool = False,
        compress: bool = True,
    ) -> dict[str, Any]:
        """多文件批量上传；``files`` 以同名 ``files`` 字段重复 N 次。"""
        form_files: list[tuple[str, PhotoFile]] = []
        for item in files:
            filename, content, content_type = _coerce_photo_file(item)
            form_files.append(("files", (filename, content, content_type)))

        if not form_files:
            raise ValueError("files 不能为空")

        data = {
            "project": project,
            "activity": activity,
            "shot_date": shot_date or "",
            "scene": scene or "",
            "note": note or "",
            "allow_duplicate": "true" if allow_duplicate else "false",
            "compress": "true" if compress else "false",
        }
        return await self._request(
            "POST",
            "/api/sw/photos/upload",
            data=data,
            files=form_files,
        )

    async def upload_archive(
        self,
        project: str,
        archive_path: str | os.PathLike[str],
        shot_date: str = "",
        allow_duplicate: bool = False,
    ) -> dict[str, Any]:
        """上传 zip 压缩包；压缩包一级目录名即活动归属。"""
        path = Path(archive_path)
        if not path.is_file():
            raise FileNotFoundError(f"压缩包不存在：{path}")

        data = {
            "project": project,
            "shot_date": shot_date or "",
            "allow_duplicate": "true" if allow_duplicate else "false",
        }
        with path.open("rb") as archive:
            return await self._request(
                "POST",
                "/api/sw/photos/upload-archive",
                data=data,
                files={"archive": (path.name, archive, "application/zip")},
            )

    async def upload_project_file(self, project: str, file_path: str) -> dict:
        """上传项目级文件；服务端按文件名关键词落到 ``报告/`` 或 ``其他/``。"""
        path = Path(file_path)
        if not path.is_file():
            raise FileNotFoundError(f"文件不存在：{path}")

        filename = path.name
        content_type = mimetypes.guess_type(filename)[0] or "application/octet-stream"
        with path.open("rb") as source:
            return await self._request(
                "POST",
                "/api/sw/project-files/upload",
                data={"project": project},
                files={"file": (filename, source, content_type)},
            )

    async def upload_activity_file(
        self,
        project: str,
        activity: str,
        file_path: str,
        sub: str = "",
    ) -> dict:
        """上传活动级文件；``sub`` 为空表示活动根目录。"""
        path = Path(file_path)
        if not path.is_file():
            raise FileNotFoundError(f"文件不存在：{path}")

        filename = path.name
        content_type = mimetypes.guess_type(filename)[0] or "application/octet-stream"
        project_seg = quote(project, safe="")
        activity_seg = quote(activity, safe="")
        with path.open("rb") as source:
            return await self._request(
                "POST",
                f"/api/projects/{project_seg}/activities/{activity_seg}/upload",
                data={"sub": sub or ""},
                files={"file": (filename, source, content_type)},
            )

    async def add_field_note(
        self,
        project: str,
        activity: str,
        text: str,
        *,
        source: str = "feishu_text",
        tag: str = "",
    ) -> dict[str, Any]:
        """追加一条活动现场速记（文字或语音转文字），供写简报时作为一手事实注入。"""
        project_seg = quote(project, safe="")
        activity_seg = quote(activity, safe="")
        return await self._request(
            "POST",
            f"/api/projects/{project_seg}/activities/{activity_seg}/field-notes",
            json={"text": text, "source": source, "tag": tag},
        )

    async def list_field_notes(self, project: str, activity: str) -> dict[str, Any]:
        """读取活动的全部现场速记。"""
        project_seg = quote(project, safe="")
        activity_seg = quote(activity, safe="")
        return await self._request(
            "GET",
            f"/api/projects/{project_seg}/activities/{activity_seg}/field-notes",
        )

    # ------------------------------------------------------------------
    # 人员通讯录（/api/people）。身份由 X-Feishu-Open-Id 决定，权限与脱敏全在服务端。
    # ------------------------------------------------------------------
    async def people_search(self, q: str, *, limit: int = 20) -> dict[str, Any]:
        return await self._request(
            "GET", "/api/people", params={"q": q, "limit": limit, "status": "active"}
        )

    async def people_detail(self, person_id: int) -> dict[str, Any]:
        return await self._request("GET", f"/api/people/{int(person_id)}")

    async def people_create(self, body: dict[str, Any], *, force: bool = False) -> dict[str, Any]:
        return await self._request(
            "POST", "/api/people", json={**body, "force": bool(force)}
        )

    async def people_add_note(
        self, person_id: int, content: str, *, source: str = "feishu"
    ) -> dict[str, Any]:
        return await self._request(
            "POST",
            f"/api/people/{int(person_id)}/notes",
            json={"content": content, "source": source},
        )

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

    async def run_brief_async(
        self,
        project: str,
        activity: str,
        *,
        with_images: bool = True,
        style: str = "",
    ) -> dict[str, Any]:
        """异步触发带图活动简报生成，立即返回 {task_id, status}。"""
        body: dict[str, Any] = {
            "project": project,
            "activity": activity,
            "task": "brief",
            "with_images": bool(with_images),
            "async": True,
        }
        if style:
            body["style"] = style
        return await self._request("POST", "/api/sw/run", json=body)

    async def get_task(self, task_id: str) -> dict[str, Any]:
        """查询异步任务状态（status / stage / percent / result / error）。"""
        tid = quote(str(task_id), safe="")
        return await self._request("GET", f"/api/sw/tasks/{tid}")

    async def check_activity(
        self,
        project: str,
        activity: str,
        *,
        ai_decide: bool = False,
        feishu_open_id: str | None = None,
    ) -> dict[str, Any]:
        """核对活动 15 项归档材料完备度（可选开启决策模型校验）。"""
        seg_p, seg_a = quote(project, safe=""), quote(activity, safe="")
        params = {"ai_decide": "true"} if ai_decide else None
        return await self._request(
            "GET",
            f"/api/projects/{seg_p}/activities/{seg_a}/check",
            params=params,
            feishu_open_id=feishu_open_id,
        )

    async def submit_workflow(
        self,
        project: str,
        activity: str,
        *,
        ai_precheck: bool = True,
        feishu_open_id: str | None = None,
    ) -> dict[str, Any]:
        """提交活动给督导审阅（默认开启 AI 质检预审）。"""
        seg_p, seg_a = quote(project, safe=""), quote(activity, safe="")
        return await self._request(
            "POST",
            f"/api/projects/{seg_p}/activities/{seg_a}/workflow",
            json={"action": "submit", "ai_precheck": bool(ai_precheck)},
            feishu_open_id=feishu_open_id,
        )

    async def upload_activity_bytes(
        self,
        project: str,
        activity: str,
        filename: str,
        data: bytes,
        sub: str = "",
        *,
        feishu_open_id: str | None = None,
    ) -> dict[str, Any]:
        """直接将内存字节上传到活动指定子目录（如 10-物资照片资料 / 12-发票 / 03-签到表）。"""
        content_type = mimetypes.guess_type(filename)[0] or "application/octet-stream"
        seg_p, seg_a = quote(project, safe=""), quote(activity, safe="")
        return await self._request(
            "POST",
            f"/api/projects/{seg_p}/activities/{seg_a}/upload",
            data={"sub": sub or ""},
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
        """统一转发自由文本/语音转写文字到主服务端 Copilot（非流式 JSON）。"""
        body: dict[str, Any] = {"message": str(message or "").strip(), "stream": False}
        if session_id:
            body["session_id"] = session_id
        if active_project is not None:
            body["active_project"] = active_project
        if active_activity is not None:
            body["active_activity"] = active_activity
        if active_unit_id is not None:
            body["active_unit_id"] = active_unit_id
        return await self._request(
            "POST",
            "/api/copilot/chat",
            json=body,
            feishu_open_id=feishu_open_id,
        )

    # ------------------------------------------------------------------
    # v7 领域模型 API（/api/v7/*）：不可变 project_id / unit_id 与统一收件箱
    # ------------------------------------------------------------------
    async def v7_list_projects(
        self, *, feishu_open_id: str | None = None
    ) -> list[dict[str, Any]]:
        """列出当前用户有权限的 v7 项目（排除公共知识库「共享参考资料」）。"""
        data = await self._request(
            "GET", "/api/v7/projects", feishu_open_id=feishu_open_id
        )
        items = data.get("items") or []
        return [
            p for p in items
            if isinstance(p, dict)
            and p.get("id")
            and p.get("name") != "共享参考资料"
        ]

    async def v7_list_units(
        self, project_id: str, *, feishu_open_id: str | None = None
    ) -> list[dict[str, Any]]:
        """列出项目下的 v7 服务单元（活动 / 小组 / 小节 / 个案）。"""
        seg = quote(str(project_id), safe="")
        data = await self._request(
            "GET",
            f"/api/v7/projects/{seg}/units",
            feishu_open_id=feishu_open_id,
        )
        items = data.get("items") or []
        return [u for u in items if isinstance(u, dict) and u.get("id")]

    async def v7_get_unit(
        self, unit_id: str, *, feishu_open_id: str | None = None
    ) -> dict[str, Any]:
        """获取单个 v7 服务单元工作台聚合详情（事实卡 / 交付物 / 红黄灯体检）。"""
        seg = quote(str(unit_id), safe="")
        return await self._request(
            "GET",
            f"/api/v7/units/{seg}",
            feishu_open_id=feishu_open_id,
        )

    async def v7_ingest_inbox(
        self,
        unit_id: str,
        *,
        files: Iterable[PhotoFile | str | os.PathLike[str]] | None = None,
        raw_text: str = "",
        auto_apply: bool = True,
        feishu_open_id: str | None = None,
    ) -> dict[str, Any]:
        """统一投喂 v7 服务单元收件箱（支持多文件 multipart 或纯文本 JSON）。"""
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
            return await self._request(
                "POST",
                path,
                data=data,
                files=form_files,
                feishu_open_id=feishu_open_id,
            )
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
        """触发 v7 三脉冲材料包生成（pre_pack / post_pack / finance_pack / case_pack）。"""
        seg_u = quote(str(unit_id), safe="")
        seg_p = quote(str(pack_kind), safe="")
        return await self._request(
            "POST",
            f"/api/v7/units/{seg_u}/packs/{seg_p}",
            json={"de_ai": bool(de_ai)},
            feishu_open_id=feishu_open_id,
        )

    async def v7_submit_workflow(
        self,
        unit_id: str,
        *,
        action: str = "submit",
        note: str = "",
        feishu_open_id: str | None = None,
    ) -> dict[str, Any]:
        """推动 v7 服务单元督导审阅状态流转。"""
        seg = quote(str(unit_id), safe="")
        return await self._request(
            "POST",
            f"/api/v7/units/{seg}/workflow",
            json={"action": action, "comment": note},
            feishu_open_id=feishu_open_id,
        )

    async def v7_tag_asset(
        self,
        asset_id: str,
        matched_items: list[str],
        *,
        feishu_open_id: str | None = None,
    ) -> dict[str, Any]:
        """为 v7 图片资产打上报销物资标签。"""
        seg = quote(str(asset_id), safe="")
        return await self._request(
            "PATCH",
            f"/api/v7/assets/{seg}/tags",
            json={"matched_items": [str(x) for x in matched_items if str(x).strip()]},
            feishu_open_id=feishu_open_id,
        )

    async def upload_public_kb_bytes(
        self,
        filename: str,
        data: bytes,
        *,
        category: str = "其他",
        feishu_open_id: str | None = None,
    ) -> dict[str, Any]:
        """直接将文档字节上传归档到公共知识库（共享参考资料）。"""
        content_type = mimetypes.guess_type(filename)[0] or "application/octet-stream"
        return await self._request(
            "POST",
            "/api/kb/public/upload",
            data={"category": category or "其他"},
            files={"file": (filename, data, content_type)},
            feishu_open_id=feishu_open_id,
        )
