"""多图防抖缓冲逻辑：收集连发图片，延迟后合并成一张汇总卡片。"""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Awaitable, Callable

from . import cards
from .models import InboundMessage, Reply

logger = logging.getLogger(__name__)


class PhotoBatchBuffer:
    """收集连发图片，延迟后合并成一张汇总卡片。

    - 每个 (adapter, chat_id) 维护一个 batch，累计 saved/skipped/failed/分类计数
    - 每收一张图重置 debounce timer（photo_debounce_seconds 后 flush）
    - flush 时发送 batch_photo_card；若有 pending_brief_after_photos 则触发自动简报
    """

    def __init__(
        self,
        *,
        debounce_seconds: float,
        notify: Callable[[str, str, Reply], Awaitable[None]] | None,
        trigger_brief: Callable[[str, str, str, str], Awaitable[None]] | None,
        pending_brief_after_photos: dict[tuple[str, str], tuple[str, str]] | None = None,
    ) -> None:
        self.debounce_seconds = debounce_seconds
        self.notify = notify
        self.trigger_brief = trigger_brief
        # 注意：不能用 `pending_brief_after_photos or {}`——
        # 构造时该 dict 尚未被 voice_flow 写入（为空），当前解释器对假值容器的
        # `or` 判断异常（空 dict 也判 False），or 会把它替换成新 dict 导致引用断裂。
        if pending_brief_after_photos is None:
            pending_brief_after_photos = {}
        self.pending_brief_after_photos = pending_brief_after_photos
        self.photo_batches: dict[tuple[str, str], dict[str, Any]] = {}

    async def flush_photo_batch(self, key: tuple[str, str]) -> None:
        """延迟 debounce_seconds 后，pop 该 key 的 batch 并推送汇总卡片。"""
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
        pending_target = self.pending_brief_after_photos.get(key)
        if (
            pending_target == (batch["project"], batch["activity"])
            and batch["saved"] > 0
        ):
            self.pending_brief_after_photos.pop(key, None)
            sent_mid = await self.notify(
                adapter_name,
                chat_id,
                Reply(
                    f"照片已收齐，正在按你的语音预约为「{batch['activity']}」自动生成带图简报…",
                    card=cards.brief_card(
                        project=batch["project"],
                        activity=batch["activity"],
                        pending_task_id="pending",
                    ),
                ),
            )
            if self.trigger_brief is not None:
                import inspect

                kwargs: dict[str, Any] = {}
                if isinstance(sent_mid, str) and sent_mid.strip():
                    try:
                        sig = inspect.signature(self.trigger_brief)
                        if "pending_message_id" in sig.parameters:
                            kwargs["pending_message_id"] = sent_mid.strip()
                    except (TypeError, ValueError):
                        pass
                asyncio.create_task(
                    self.trigger_brief(
                        adapter_name, chat_id, batch["project"], batch["activity"], **kwargs
                    )
                )

    def record_debounced_photo(
        self, msg: InboundMessage, project: str, activity: str, reply: Reply
    ) -> None:
        """累加一张图片到当前 batch，并重置 debounce timer。"""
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