"""图片/文件入库流水线：OCR → 命名 → 调社工工作台 API → 回执。

``uploader`` 是 :class:`bridge.sw_client.SocialWorkClient`，真实签名见该文件：
``upload_photos(project, activity, files, shot_date, ...)`` 收
``(filename, bytes, content_type)`` 三元组；``upload_activity_file`` /
``upload_project_file`` 收本地文件路径，所以文件流要落一个临时文件。
"""

from __future__ import annotations

import asyncio
import inspect
import mimetypes
import tempfile
from pathlib import Path
from typing import Any

from ..naming import make_photo_name
from .models import Reply


def _content_type(filename: str) -> str:
    return mimetypes.guess_type(filename)[0] or "application/octet-stream"


async def _maybe_thread(func: Any, *args: Any) -> Any:
    """同步实现丢线程池，别让 OCR（首次加载模型要 1~2 秒）卡住事件循环。"""
    if inspect.iscoroutinefunction(func):
        return await func(*args)
    return await asyncio.to_thread(func, *args)


async def _call(value: Any) -> Any:
    """兼容同步/异步实现（测试里的假 ocr / 假 uploader 可能是同步的）。"""
    if inspect.isawaitable(value):
        return await value
    return value


class ImageFlow:
    def __init__(self, *, ocr: Any, uploader: Any, dry_run: bool = False) -> None:
        self.ocr = ocr
        self.uploader = uploader
        self.dry_run = dry_run

    async def run(
        self,
        media_bytes: bytes,
        *,
        project: str,
        activity: str,
        shot_date: str,
    ) -> Reply:
        text = await _maybe_thread(self.ocr.recognize_text, media_bytes)
        text = (text or "").strip()
        name = make_photo_name(text, shot_date)
        preview = text[:80] if text else "（无）"

        if self.dry_run:
            return Reply(
                f"[演练] 将入库：{name}\n"
                f"识别文字：{preview}\n"
                f"项目：{project}\n"
                f"活动：{activity}"
            )

        result = await _call(
            self.uploader.upload_photos(
                project,
                activity,
                [(name, media_bytes, _content_type(name))],
                shot_date,
            )
        )
        return Reply(
            f"已入库：{name}\n"
            f"识别文字：{preview}\n"
            f"项目：{project}\n"
            f"活动：{activity}",
            data={
                "ok": True,
                "kind": "image",
                "renamed": name,
                "preview": preview,
                "project": project,
                "activity": activity,
                "result": result if isinstance(result, dict) else {},
            },
        )


class FileFlow:
    ALLOWED_EXTS = {
        ".pdf",
        ".doc",
        ".docx",
        ".xls",
        ".xlsx",
        ".ppt",
        ".pptx",
        ".txt",
        ".csv",
        ".zip",
    }

    def __init__(self, *, uploader: Any, dry_run: bool = False) -> None:
        self.uploader = uploader
        self.dry_run = dry_run

    async def run(
        self,
        filename: str,
        data: bytes,
        *,
        project: str,
        activity: str | None,
    ) -> Reply:
        name = Path(filename or "").name or "文件"
        ext = Path(name).suffix.lower()
        if ext not in self.ALLOWED_EXTS:
            return Reply(f"不支持的文件类型：{ext or '（无扩展名）'}")

        target = "活动目录" if activity else "项目根"
        if self.dry_run:
            return Reply(
                f"[演练] 将入库：{name} → {target}\n"
                f"项目：{project}\n"
                f"活动：{activity or '（项目根）'}"
            )

        with tempfile.TemporaryDirectory(prefix="sw-bridge-") as tmp:
            path = Path(tmp) / name
            path.write_bytes(data)
            if activity:
                result = await _call(
                    self.uploader.upload_activity_file(
                        project, activity, str(path)
                    )
                )
            else:
                result = await _call(
                    self.uploader.upload_project_file(project, str(path))
                )

        return Reply(
            f"文档已入库：{name}\n"
            f"项目：{project}\n"
            f"活动：{activity or '（项目根）'}",
            data={
                "ok": True,
                "kind": "file",
                "file_name": name,
                "project": project,
                "activity": activity,
                "result": result if isinstance(result, dict) else {},
            },
        )
