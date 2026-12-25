"""v7 图片/文件入库流水线：统一投喂 ``POST /api/v7/units/{unit_id}/inbox``。"""

from __future__ import annotations

import inspect
import mimetypes
from pathlib import Path
from typing import Any

from .models import Reply


def _content_type(filename: str) -> str:
    return mimetypes.guess_type(filename)[0] or "application/octet-stream"


async def _call(value: Any) -> Any:
    if inspect.isawaitable(value):
        return await value
    return value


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


def _summarize_inbox_item(resp: Any, default_kind: str) -> tuple[str, str, float, str]:
    data = resp if isinstance(resp, dict) else {}
    items = data.get("items") or []
    first = items[0] if (isinstance(items, list) and items and isinstance(items[0], dict)) else {}
    detected = str(first.get("detected_kind") or "")
    category = _map_detected_kind(detected, default_kind)
    invoice_amount = _extract_invoice_amount(first)
    detail = f"识别类型：`{detected or category}`"
    if invoice_amount > 0:
        detail += f"（金额 ¥{invoice_amount:.2f}）"
    return detected, category, invoice_amount, detail


class ImageFlow:
    def __init__(self, *, uploader: Any, ocr: Any = None, dry_run: bool = False) -> None:
        self.uploader = uploader
        self.ocr = ocr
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
        upload_name = Path(filename or "").name or f"{shot_date}_现场图片.jpg"
        if self.dry_run:
            return Reply(
                f"[演练] 将入库至收件箱：{upload_name}\n项目：{project}\n活动：{activity}",
                data={"ok": True, "kind": "image", "category": "activity", "renamed": upload_name},
            )
        if not unit_id:
            return Reply(
                "尚未选定服务单元，请先在卡片中选择活动。",
                data={"ok": False, "kind": "image", "error": "missing unit_id"},
            )
        resp = await _call(
            self.uploader.v7_ingest_inbox(
                unit_id,
                files=[(upload_name, media_bytes, _content_type(upload_name))],
                auto_apply=True,
            )
        )
        detected, category, invoice_amount, detail = _summarize_inbox_item(resp, "activity")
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
                "result": resp if isinstance(resp, dict) else {},
            },
        )


class FileFlow:
    ALLOWED_EXTS = {
        ".pdf", ".doc", ".docx", ".xls", ".xlsx",
        ".ppt", ".pptx", ".txt", ".csv", ".zip",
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
        unit_id: str | None = None,
    ) -> Reply:
        name = Path(filename or "").name or "文件"
        ext = Path(name).suffix.lower()
        if ext not in self.ALLOWED_EXTS:
            return Reply(f"不支持的文件类型：{ext or '（无扩展名）'}")
        if self.dry_run:
            return Reply(
                f"[演练] 将入库至收件箱：{name}\n项目：{project}\n活动：{activity or '（未选）'}",
                data={"ok": True, "kind": "file", "file_name": name},
            )
        if not unit_id:
            return Reply(
                "尚未选定服务单元，请先在卡片中选择活动后再上传文档。",
                data={"ok": False, "kind": "file", "error": "missing unit_id"},
            )
        resp = await _call(
            self.uploader.v7_ingest_inbox(
                unit_id,
                files=[(name, data, _content_type(name))],
                auto_apply=True,
            )
        )
        detected, _cat, invoice_amount, detail = _summarize_inbox_item(resp, "document")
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
                "result": resp if isinstance(resp, dict) else {},
            },
        )
