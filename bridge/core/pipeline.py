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
from .models import Reply

_INVOICE_WORDS = ("发票", "报销", "收据", "税务", "价税合计", "发票号码", "开票日期")
_MATERIAL_WORDS = ("物资", "物料", "采购", "发放", "清单", "装箱", "纸箱", "礼品")


def classify_photo_rule(ocr_text: str, filename: str = "") -> str:
    """纯规则图片三分流：发票 > 物资照 > 活动照（内联，已移除 decision.py）。"""
    blob = f"{filename or ''}\n{ocr_text or ''}"
    if any(w in blob for w in _INVOICE_WORDS):
        return "invoice"
    if any(w in blob for w in _MATERIAL_WORDS):
        return "material"
    return "activity"


def classify_document_rule(filename: str) -> str:
    """纯规则文档子目录分流。"""
    name = (filename or "").strip()
    if any(w in name for w in ("发票", "报销", "收据", "税")):
        return "12-发票"
    if "签到" in name:
        return "03-签到表"
    if any(w in name for w in ("满意度", "问卷", "测评")):
        return "04-满意度调查表资料"
    if any(w in name for w in ("物资", "物料", "物品")):
        return "10-物资照片资料"
    return "13-其他佐证"

logger = logging.getLogger(__name__)

# 服务端对「24 小时内同活动、同日期、同场景」的第二次上传会返 409 DUPLICATE_BATCH。
# 桥接这边连续发图很常见（一次发三张），每张单发就会撞上；内容本身不同，
# 所以撞上就带 allow_duplicate 重试一次——服务端仍会做同名/sha256 两层检查。
DUPLICATE_CODE = "DUPLICATE_BATCH"


# 项目名里这些后缀对文件名没信息量，去掉后更像「哪儿 + 哪场」。
_PROJECT_NOISE = ("保障资金项目", "激励资金项目", "资金项目", "社区", "居委会", "项目")


def _short_project(project: str) -> str:
    """``B社区保障资金项目`` → ``B社区``；去完为空就退回原名。"""
    out = project or ""
    for noise in _PROJECT_NOISE:
        out = out.replace(noise, "")
    out = " ".join(out.split()) or (project or "")
    return out


def _fallback_name(project: str, activity: str) -> str:
    """OCR 没认到字时的兜底名：「B社区 16-微创投公益行动-第一期」。"""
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


def _extract_invoice_amount(item: dict[str, Any]) -> float:
    sources: list[dict[str, Any]] = []
    pa = item.get("proposed_action")
    if isinstance(pa, dict):
        er = pa.get("expense_row")
        if isinstance(er, dict):
            sources.append(er)
        sources.append(pa)
    em = item.get("extracted_meta")
    if isinstance(em, dict):
        sources.append(em)
    sources.append(item)
    for src in sources:
        for key in ("amount", "total_amount", "invoice_amount"):
            val = src.get(key)
            if val in (None, ""):
                continue
            try:
                return float(val)
            except (TypeError, ValueError):
                continue
    return 0.0


def _map_detected_kind(detected: str, fallback: str) -> str:
    d = (detected or "").strip().lower()
    if "invoice" in d or "receipt" in d or "发票" in d or "收据" in d:
        return "invoice"
    if "material" in d or "物资" in d or "物料" in d:
        return "material"
    if "photo" in d or "activity" in d or "活动" in d:
        return "activity"
    return fallback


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
        unit_id: str | None = None,
    ) -> Reply:
        if unit_id and hasattr(self.uploader, "v7_ingest_inbox") and not self.dry_run:
            upload_name = Path(filename or "").name or f"{shot_date}_现场图片.jpg"
            resp = await _call(
                self.uploader.v7_ingest_inbox(
                    unit_id,
                    files=[(upload_name, media_bytes, _content_type(upload_name))],
                    auto_apply=True,
                )
            )
            resp = resp if isinstance(resp, dict) else {}
            items = resp.get("items") or []
            first = items[0] if (isinstance(items, list) and items and isinstance(items[0], dict)) else {}
            detected = str(first.get("detected_kind") or "")
            category = _map_detected_kind(detected, "activity")
            invoice_amount = _extract_invoice_amount(first)
            detail = f"识别类型：`{detected or category}`"
            if invoice_amount > 0:
                detail += f"（金额 ¥{invoice_amount:.2f}）"
            return Reply(
                f"已入库至收件箱：{upload_name}\n项目：{project}\n活动：{activity}\n{detail}",
                data={
                    "ok": True,
                    "kind": "image",
                    "category": category,
                    "detected_kind": detected,
                    "invoice_amount": invoice_amount,
                    "renamed": upload_name,
                    "project": project,
                    "activity": activity,
                    "unit_id": unit_id,
                    "detail": detail,
                    "result": resp,
                },
            )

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
        unit_id: str | None = None,
    ) -> Reply:
        name = Path(filename or "").name or "文件"
        ext = Path(name).suffix.lower()
        if ext not in self.ALLOWED_EXTS:
            return Reply(f"不支持的文件类型：{ext or '（无扩展名）'}")

        if unit_id and hasattr(self.uploader, "v7_ingest_inbox") and not self.dry_run:
            resp = await _call(
                self.uploader.v7_ingest_inbox(
                    unit_id,
                    files=[(name, data, _content_type(name))],
                    auto_apply=True,
                )
            )
            resp = resp if isinstance(resp, dict) else {}
            items = resp.get("items") or []
            first = items[0] if (isinstance(items, list) and items and isinstance(items[0], dict)) else {}
            detected = str(first.get("detected_kind") or "")
            invoice_amount = _extract_invoice_amount(first)
            detail = f"识别类型：`{detected or 'document'}`"
            if invoice_amount > 0:
                detail += f"（金额 ¥{invoice_amount:.2f}）"
            return Reply(
                f"文档已入库至收件箱：{name}\n项目：{project}\n活动：{activity}\n{detail}",
                data={
                    "ok": True,
                    "kind": "file",
                    "file_name": name,
                    "detected_kind": detected,
                    "invoice_amount": invoice_amount,
                    "project": project,
                    "activity": activity,
                    "unit_id": unit_id,
                    "detail": detail,
                    "result": resp,
                },
            )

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
