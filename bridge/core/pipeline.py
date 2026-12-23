"""图片/文件入库流水线：OCR → 命名 → 调社工工作台 API → 回执。

``uploader`` 是 :class:`bridge.sw_client.SocialWorkClient`，真实签名见该文件：
``upload_photos(project, activity, files, shot_date, ...)`` 收
``(filename, bytes, content_type)`` 三元组；``upload_activity_file`` /
``upload_project_file`` 收本地文件路径，所以文件流要落一个临时文件。
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import mimetypes
import tempfile
from pathlib import Path
from typing import Any

from ..naming import make_photo_name
from .decision import classify_document_rule, classify_photo_rule
from .models import Reply

logger = logging.getLogger(__name__)

# 服务端对「24 小时内同活动、同日期、同场景」的第二次上传会返 409 DUPLICATE_BATCH。
# 桥接这边连续发图很常见（一次发三张），每张单发就会撞上；内容本身不同，
# 所以撞上就带 allow_duplicate 重试一次——服务端仍会做同名/sha256 两层检查。
DUPLICATE_CODE = "DUPLICATE_BATCH"


# 项目名里这些后缀对文件名没信息量，去掉后更像「哪儿 + 哪场」。
_PROJECT_NOISE = ("保障资金项目", "激励资金项目", "资金项目", "社区", "居委会", "项目")


def _short_project(project: str) -> str:
    """``花都社区保障资金项目`` → ``花都``；去完为空就退回原名。"""
    out = project or ""
    for noise in _PROJECT_NOISE:
        out = out.replace(noise, "")
    out = " ".join(out.split()) or (project or "")
    return out


def _fallback_name(project: str, activity: str) -> str:
    """OCR 没认到字时的兜底名：「花都 16-微创投公益行动-第一期」。"""
    parts = [p for p in (_short_project(project), (activity or "").strip()) if p]
    return " ".join(parts)


def _content_type(filename: str) -> str:
    return mimetypes.guess_type(filename)[0] or "application/octet-stream"


async def _maybe_thread(func: Any, *args: Any) -> Any:
    """同步实现丢线程池，别让 OCR（首次加载模型要 1~2 秒）卡住事件循环。"""
    if inspect.iscoroutinefunction(func):
        return await func(*args)
    return await asyncio.to_thread(func, *args)


async def _upload_photos(
    uploader: Any,
    project: str,
    activity: str,
    files: list[tuple[str, bytes, str]],
    shot_date: str,
) -> Any:
    """传图；撞 DUPLICATE_BATCH 时带 ``allow_duplicate`` 重试一次。"""
    try:
        return await _call(
            uploader.upload_photos(project, activity, files, shot_date)
        )
    except Exception as exc:  # noqa: BLE001 - 只有去重码才重试，其余原样抛
        if DUPLICATE_CODE not in str(exc):
            raise
        logger.info("撞上同批次去重，带 allow_duplicate 重试：%s", exc)
        return await _call(
            uploader.upload_photos(
                project, activity, files, shot_date, allow_duplicate=True
            )
        )


async def _call(value: Any) -> Any:
    """兼容同步/异步实现（测试里的假 ocr / 假 uploader 可能是同步的）。"""
    if inspect.isawaitable(value):
        return await value
    return value


async def _remote_classify(
    uploader: Any,
    *,
    kind: str,
    filename: str = "",
    ocr_text: str = "",
    caption: str = "",
) -> dict[str, Any]:
    """优先调服务端统一分类；未实现或失败时返回空字典，由调用方降级本地规则。"""
    fn = getattr(uploader, "classify", None)
    if not callable(fn):
        return {}
    try:
        result = await _call(
            fn(
                kind=kind,
                filename=filename,
                ocr_text=ocr_text,
                caption=caption,
            )
        )
    except Exception as exc:  # noqa: BLE001 - 服务端分类失败一律降级本地规则
        logger.warning("服务端分类失败，降级本地规则：%s", exc)
        return {}
    return result if isinstance(result, dict) else {}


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
        filename: str = "",
    ) -> Reply:
        text = await _maybe_thread(self.ocr.recognize_text, media_bytes)
        text = (text or "").strip()
        name = make_photo_name(
            text, shot_date, fallback=_fallback_name(project, activity)
        )
        preview = text[:80] if text else "（无）"
        remote = await _remote_classify(
            self.uploader,
            kind="photo",
            filename=filename or name,
            ocr_text=text,
        )
        category = str(remote.get("category") or "").strip()
        if category not in {"activity", "material", "invoice"}:
            category = classify_photo_rule(text, filename or name)
        subdir = str(remote.get("subdir") or "").strip()

        if self.dry_run:
            return Reply(
                f"[演练] 将入库：{name}（分类：{category}）\n"
                f"识别文字：{preview}\n"
                f"项目：{project}\n"
                f"活动：{activity}",
                data={"ok": True, "kind": "image", "category": category, "renamed": name},
            )

        if category == "invoice" and hasattr(self.uploader, "upload_activity_bytes"):
            result = await _call(
                self.uploader.upload_activity_bytes(
                    project, activity, name, media_bytes, subdir or "12-发票"
                )
            )
        elif category == "material" and hasattr(self.uploader, "upload_activity_bytes"):
            result = await _call(
                self.uploader.upload_activity_bytes(
                    project, activity, name, media_bytes, subdir or "10-物资照片资料"
                )
            )
        else:
            result = await _upload_photos(
                self.uploader,
                project,
                activity,
                [(name, media_bytes, _content_type(name))],
                shot_date,
            )
        return Reply(
            f"已入库：{name}\n"
            f"识别文字：{preview}\n"
            f"项目：{project}\n"
            f"活动：{activity}",
            data={
                "ok": True,
                "kind": "image",
                "category": category,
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

    # 活动目录里"其他佐证"的标准子目录名；编号材料目录各有归属，
    # 机器人不知道文件名该对哪一项，所以文档统一放这里，不猜编号。
    MISC_SUBDIR = "13-其他佐证"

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

        subdir = ""
        if activity:
            remote = await _remote_classify(
                self.uploader, kind="document", filename=name
            )
            subdir = str(remote.get("subdir") or "").strip()
            if not subdir:
                subdir = classify_document_rule(name)
        target = f"活动目录/{subdir}" if activity else "项目根/报告或其他"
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
                result = await _upload_activity(
                    self.uploader, project, activity, str(path), subdir
                )
            else:
                result = await _call(
                    self.uploader.upload_project_file(project, str(path))
                )

        result = result if isinstance(result, dict) else {}
        path_text = str(result.get("path") or "")
        where = f"活动：{activity}" if activity else "位置：项目根（自动归 报告/其他）"
        if path_text:
            where += f"（{path_text}）"
        return Reply(
            f"文档已入库：{name}\n项目：{project}\n{where}",
            data={
                "ok": True,
                "kind": "file",
                "file_name": name,
                "project": project,
                "activity": activity,
                "path": path_text,
                "result": result,
            },
        )


async def _upload_activity(
    uploader: Any, project: str, activity: str, path: str, sub: str
) -> Any:
    """活动级上传：先试标准子目录，服务端说没有（400）就退回活动根。"""
    try:
        return await _call(uploader.upload_activity_file(project, activity, path, sub))
    except Exception as exc:  # noqa: BLE001 - 只有"目录不存在"才降级
        if not _is_missing_subdir(exc):
            raise
        return await _call(uploader.upload_activity_file(project, activity, path))


def _is_missing_subdir(exc: Exception) -> bool:
    text = str(exc)
    return "400" in text and ("子目录" in text or "目录" in text)


# ── 链接入库流水线 ──────────────────────────────────────────────
import re as _re  # noqa: E402 - 局部引入，避免顶层 import 顺序争议

#: 从自由文本里抓公众号链接。mp.weixin.qq.com 的 /s/、/s? 路径。
#: 只匹配 URL 字符（不含中文标点/空格），所以"链接后跟中文"的边界天然停住。
_WX_URL_RE = _re.compile(
    r"https?://mp\.weixin\.qq\.com/[A-Za-z0-9_\-./?%&=+~@#]+", _re.IGNORECASE
)


def extract_wx_urls(text: str) -> list[str]:
    """从一段文本里抽全部公众号链接；无则空列表。

    去重（同一条链接出现多次只入一次）。
    """
    urls: list[str] = []
    for match in _WX_URL_RE.finditer(text or ""):
        url = match.group(0)
        if url and url not in urls:
            urls.append(url)
    return urls


class LinkFlow:
    """文本链接 → 公共知识库入库（共享参考资料）。

    与 :class:`ImageFlow` / :class:`FileFlow` 并列，但**不依赖会话里的项目/活动**：
    链接入的是公共知识库（跨项目），归属由服务端 API Key 的权限决定，
    与"发到哪个项目/活动"无关——所以会话没选项目也能入。

    重复链接（409 DUPLICATE）不算失败，回执里如实说"已存在"；
    409 BUSY（另一入库任务在跑）也不算失败——锁在，稍后重试即可，
    回执标"忙（稍后重发）"，避免用户以为丢了。
    """

    def __init__(self, *, kb_client: Any, dry_run: bool = False) -> None:
        self.kb_client = kb_client
        self.dry_run = dry_run

    async def run(self, urls: list[str], *, category: str = "时事资讯") -> Reply:
        lines: list[str] = []
        all_ok = True
        for url in urls:
            if self.dry_run or self.kb_client is None:
                lines.append(f"[演练] 将入库：{url}")
                continue
            try:
                result = await _call(self.kb_client.ingest_url(url, category=category))
            except Exception as exc:  # noqa: BLE001 - 单条失败不阻断其它
                all_ok = False
                lines.append(f"入库失败：{url}\n原因：{exc}")
                continue
            if result.get("duplicate"):
                lines.append(f"已存在（跳过）：{url}")
                continue
            if result.get("busy"):
                # 另一入库任务占着锁，不是真失败；让用户稍后重发即可
                lines.append(f"忙（稍后重发）：{url}")
                continue
            if result.get("ok"):
                title = result.get("title") or url
                lines.append(f"已入库：{title}\n链接：{url}")
            else:
                all_ok = False
                lines.append(f"入库失败：{url}\n原因：{result}")
        text = "\n".join(lines) or "（无链接）"
        return Reply(
            text,
            data={
                "ok": all_ok,
                "kind": "link",
                "urls": urls,
                "category": category,
            },
        )
