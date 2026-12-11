"""社工库统计快照。

统计类问题不能靠模型"读一堆文档再数"，所以先把库里的事实摊平成计数：
项目 → 活动 → 材料齐备项 / 文件数 / 审核状态。数字只从社工 API 来，
取不到的字段留 ``None``，绝不猜。

快照有 TTL（默认 10 分钟），同一进程内复用；``refresh=True`` 强制重建。
"""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any

log = logging.getLogger("sw.bridge.library")

CONCURRENCY = 4
DEFAULT_TTL = 600.0


@dataclass
class ActivityStat:
    project: str
    activity: str
    status: str = ""
    files: int = 0
    ok: int = 0
    partial: int = 0
    missing: int = 0
    missing_names: list[str] = field(default_factory=list)

    @property
    def total_items(self) -> int:
        return self.ok + self.partial + self.missing

    @property
    def complete(self) -> bool:
        return self.total_items > 0 and self.missing == 0 and self.partial == 0


@dataclass
class ProjectStat:
    project: str
    activities: list[ActivityStat] = field(default_factory=list)


@dataclass
class Snapshot:
    generated_at: str
    projects: list[ProjectStat] = field(default_factory=list)


def _now() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def _age_seconds(stamp: str) -> float:
    """缓存时间戳距今多少秒；解析不了按「无限旧」处理，宁可重建。"""
    try:
        generated = datetime.fromisoformat(str(stamp))
    except (TypeError, ValueError):
        return float("inf")
    if generated.tzinfo is None:
        generated = generated.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - generated).total_seconds()


class Library:
    """把 ``SocialWorkClient`` 的只读数据聚合成统计快照。"""

    def __init__(
        self,
        sw: Any,
        *,
        ttl: float = DEFAULT_TTL,
        cache_path: str | None = None,
    ) -> None:
        self.sw = sw
        self.ttl = ttl
        self.cache_path = cache_path
        self._snapshot: Snapshot | None = None
        self._built_at: float = 0.0
        self._lock = asyncio.Lock()

    async def snapshot(self, *, refresh: bool = False) -> Snapshot:
        async with self._lock:
            loop = asyncio.get_running_loop()
            fresh = self._snapshot is not None and (
                loop.time() - self._built_at < self.ttl
            )
            if fresh and not refresh:
                return self._snapshot  # type: ignore[return-value]

            if not refresh:
                cached = self._load_disk(max_age=self.ttl)
                if cached is not None:
                    self._snapshot = cached
                    self._built_at = loop.time()
                    return cached

            snapshot = await self._build()
            self._snapshot = snapshot
            self._built_at = loop.time()
            self._save_disk(snapshot)
            return snapshot

    async def _build(self) -> Snapshot:
        names = list(await self.sw.projects())
        sem = asyncio.Semaphore(CONCURRENCY)

        async def one_project(name: str) -> ProjectStat:
            try:
                dirs = list(await self.sw.activities(name))
            except Exception as exc:  # noqa: BLE001 - 单个项目失败不影响整体
                log.warning("读取项目 %s 的活动失败：%s", name, exc)
                return ProjectStat(project=name)
            rows = await asyncio.gather(
                *(self._one_activity(name, d, sem) for d in dirs)
            )
            return ProjectStat(project=name, activities=[r for r in rows if r])

        projects = await asyncio.gather(*(one_project(n) for n in names))
        return Snapshot(generated_at=_now(), projects=list(projects))

    async def _one_activity(
        self, project: str, activity: str, sem: asyncio.Semaphore
    ) -> ActivityStat | None:
        async with sem:
            try:
                detail = await self.sw.activity_detail(project, activity)
            except Exception as exc:  # noqa: BLE001 - 单个活动失败只丢这一行
                log.warning("读取活动 %s/%s 失败：%s", project, activity, exc)
                return None

        stat = ActivityStat(
            project=project,
            activity=activity,
            status=str(detail.get("status") or ""),
            files=len(detail.get("files") or []),
        )
        for item in (detail.get("check") or {}).get("items") or []:
            state = str(item.get("status") or "")
            if state == "ok":
                stat.ok += 1
            elif state == "partial":
                stat.partial += 1
                stat.missing_names.append(str(item.get("name") or ""))
            elif state == "missing":
                stat.missing += 1
                stat.missing_names.append(str(item.get("name") or ""))
        return stat

    # ── 磁盘缓存 ──────────────────────────────────────────

    def _load_disk(self, *, max_age: float | None = None) -> Snapshot | None:
        if not self.cache_path:
            return None
        try:
            from pathlib import Path

            path = Path(self.cache_path).expanduser()
            if not path.is_file():
                return None
            raw = json.loads(path.read_text(encoding="utf-8"))
            projects = []
            for row in raw.get("projects") or []:
                activities = [ActivityStat(**a) for a in row.get("activities") or []]
                projects.append(ProjectStat(row["project"], activities))
            snapshot = Snapshot(raw.get("generated_at") or _now(), projects)
            # 磁盘缓存也要看年龄：以前只要文件在就一直用，导致进程重启后
            # 仍在回答几天前的统计（2026-12-11 现场：缓存停在 12-06）。
            if max_age is not None and _age_seconds(snapshot.generated_at) > max_age:
                log.info(
                    "统计缓存已过期（生成于 %s），重建", snapshot.generated_at
                )
                return None
            return snapshot
        except Exception as exc:  # noqa: BLE001 - 缓存坏了就重建
            log.warning("读取统计缓存失败：%s", exc)
            return None

    def _save_disk(self, snapshot: Snapshot) -> None:
        if not self.cache_path:
            return
        try:
            from pathlib import Path

            path = Path(self.cache_path).expanduser()
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(
                json.dumps(asdict(snapshot), ensure_ascii=False), encoding="utf-8"
            )
        except Exception as exc:  # noqa: BLE001
            log.warning("写统计缓存失败：%s", exc)


def totals(snapshot: Snapshot, project: str | None = None) -> dict[str, Any]:
    """整体或单个项目的汇总数字。"""
    projects = [
        p for p in snapshot.projects if project is None or p.project == project
    ]
    activities = [a for p in projects for a in p.activities]
    ok = sum(a.ok for a in activities)
    partial = sum(a.partial for a in activities)
    missing = sum(a.missing for a in activities)
    total_items = ok + partial + missing
    return {
        "项目数": len(projects),
        "活动数": len(activities),
        "材料项总数": total_items,
        "齐备项": ok,
        "待补项": partial,
        "缺失项": missing,
        "齐备率": round(ok / total_items, 3) if total_items else None,
        "活动完成数": sum(1 for a in activities if a.complete),
        "快照时间": snapshot.generated_at,
    }


def as_text(snapshot: Snapshot, *, project: str | None = None,
            activity_limit: int = 40) -> str:
    """给模型看的紧凑文本（只保留计数与缺项名，控制上下文体积）。"""
    lines: list[str] = []
    summary = totals(snapshot, project)
    lines.append("【汇总】" + "，".join(f"{k}={v}" for k, v in summary.items()))
    for p in snapshot.projects:
        if project is not None and p.project != project:
            continue
        lines.append(f"\n【项目】{p.project}（活动 {len(p.activities)} 个）")
        for a in p.activities[:activity_limit]:
            miss = "、".join(a.missing_names[:6])
            lines.append(
                f"- {a.activity}：状态={a.status or '未知'}，文件 {a.files} 个，"
                f"齐备 {a.ok}/{a.total_items}"
                + (f"，缺：{miss}" if miss else "")
            )
        if len(p.activities) > activity_limit:
            lines.append(f"  …其余 {len(p.activities) - activity_limit} 个活动略")
    return "\n".join(lines)
