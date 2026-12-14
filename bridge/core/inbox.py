"""先收后问暂存收件箱：未选活动或会话超时（>4h）时先暂存素材，点选活动后一键全部归档。"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any


@dataclass
class StashedItem:
    kind: str  # "image" | "audio" | "file"
    data: bytes
    name: str = ""
    ts: float = field(default_factory=time.time)


class PendingInbox:
    """按 (adapter, chat_id) 内存暂存待归属素材（默认 30 分钟过期，单会话上限 30 条）。"""

    def __init__(self, *, ttl_seconds: float = 1800.0, max_per_chat: int = 30) -> None:
        self.ttl_seconds = float(ttl_seconds)
        self.max_per_chat = int(max_per_chat)
        self._items: dict[tuple[str, str], list[StashedItem]] = {}

    def _prune(self, key: tuple[str, str]) -> list[StashedItem]:
        now = time.time()
        items = [it for it in self._items.get(key, []) if (now - it.ts) <= self.ttl_seconds]
        if items:
            self._items[key] = items
        else:
            self._items.pop(key, None)
        return items

    def stash(self, adapter: str, chat_id: str, item: StashedItem) -> int:
        key = (adapter, chat_id)
        items = self._prune(key)
        items.append(item)
        if len(items) > self.max_per_chat:
            items = items[-self.max_per_chat :]
        self._items[key] = items
        return len(items)

    def count(self, adapter: str, chat_id: str) -> int:
        return len(self._prune((adapter, chat_id)))

    def pop_all(self, adapter: str, chat_id: str) -> list[StashedItem]:
        key = (adapter, chat_id)
        items = self._prune(key)
        self._items.pop(key, None)
        return items
