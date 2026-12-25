"""多图防抖缓冲逻辑：收集连发图片，延迟后合并成一张汇总卡片。"""

from __future__ import annotations

import asyncio
from typing import Any, Awaitable, Callable

from . import cards
from .models import InboundMessage, Reply


class PhotoBatchBuffer:
    """每个 (adapter, chat_id) 维护一个 batch，debounce_seconds 后合并推送汇总卡片。"""

    def __init__(
        self,
        *,
        debounce_seconds: float,
        notify: Callable[[str, str, Reply], Awaitable[Any]] | None,
    ) -> None:
        self.debounce_seconds = debounce_seconds
        self.notify = notify
        self.photo_batches: dict[tuple[str, str], dict[str, Any]] = {}

    async def flush_photo_batch(self, key: tuple[str, str]) -> None:
        await asyncio.sleep(self.debounce_seconds)
        batch = self.photo_batches.pop(key, None)
        if not batch or self.notify is None:
            return
        adapter_name, chat_id = key
        card = cards.batch_photo_card(
            project=batch["project"],
            activity=batch["activity"],
            saved=batch["saved"],
            skipped=batch["skipped"],
            failed=batch["failed"],
            activity_photos=batch["activity_photos"],
            material_photos=batch["material_photos"],
            invoices=batch["invoices"],
            invoice_amount=batch.get("invoice_amount", 0.0),
            unit_id=batch.get("unit_id", ""),
            files_detail=batch["files_detail"],
        )
        txt = (
            f"现场素材已收录（{batch['project']} / {batch['activity']}）："
            f"新收录 {batch['saved']} 张，跳过重复 {batch['skipped']} 张"
        )
        await self.notify(adapter_name, chat_id, Reply(txt, card=card))

    def record_debounced_photo(
        self, msg: InboundMessage, project: str, activity: str, reply: Reply
    ) -> None:
        key = (msg.adapter, msg.chat_id)
        data = reply.data or {}
        res = data.get("result") or {}
        skipped = bool(res.get("skipped")) and not res.get("saved")
        ok = bool(data.get("ok"))
        cat = str(data.get("category") or "activity")
        renamed = str(data.get("renamed") or "")
        b = self.photo_batches.get(key)
        if b is None or b["project"] != project or b["activity"] != activity:
            b = {
                "project": project,
                "activity": activity,
                "unit_id": str(data.get("unit_id") or ""),
                "saved": 0,
                "skipped": 0,
                "failed": 0,
                "activity_photos": 0,
                "material_photos": 0,
                "invoices": 0,
                "invoice_amount": 0.0,
                "files_detail": [],
                "task": None,
            }
            self.photo_batches[key] = b
        elif data.get("unit_id") and not b.get("unit_id"):
            b["unit_id"] = str(data.get("unit_id") or "")
        if skipped:
            b["skipped"] += 1
        elif ok:
            b["saved"] += 1
            if cat == "invoice":
                b["invoices"] += 1
                try:
                    b["invoice_amount"] += float(data.get("invoice_amount") or 0.0)
                except (TypeError, ValueError):
                    pass
                if renamed:
                    b["files_detail"].append(f"[发票] {renamed}")
            elif cat == "material":
                b["material_photos"] += 1
                if renamed:
                    b["files_detail"].append(f"[物资照] {renamed}")
            else:
                b["activity_photos"] += 1
                if renamed:
                    b["files_detail"].append(f"[活动照] {renamed}")
        else:
            b["failed"] += 1
        prev = b.get("task")
        if prev is not None and not prev.done():
            prev.cancel()
        b["task"] = asyncio.create_task(self.flush_photo_batch(key))
