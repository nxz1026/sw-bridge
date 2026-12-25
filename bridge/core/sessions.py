"""会话上下文：按 ``(adapter, chat_id)`` 记住项目/活动与已读进度，落盘为 JSON。

状态文件形状::

    {"version": 1,
     "sessions": {"feishu:oc_xxx": {"project": "...", "activity": "..."}},
     "read_pos": {"feishu:oc_xxx": 35981}}

文件损坏时把原文件备份成 ``.bak`` 并以空状态继续，不抛异常。
"""

from __future__ import annotations

import json
import logging
import os
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

STATE_VERSION = 1
DEFAULT_SESSION_TTL_SECONDS = 4 * 3600


@dataclass
class Session:
    project: str | None = None
    activity: str | None = None
    project_id: str | None = None
    unit_id: str | None = None
    updated_at: float = 0.0


def _key(adapter: str, chat_id: str) -> str:
    return f"{adapter}:{chat_id}"


class SessionStore:
    """会话状态仓库。读写都在内存里，``save`` 时原子写盘。"""

    def __init__(
        self,
        path: str,
        *,
        default_project: str | None = None,
        default_activity: str | None = None,
    ) -> None:
        self.path = Path(path).expanduser()
        self.default_project = default_project or None
        self.default_activity = default_activity or None
        self._sessions: dict[str, Session] = {}
        self._read_pos: dict[str, int] = {}
        self.load()

    # -- 会话 ------------------------------------------------------------

    def get(self, adapter: str, chat_id: str) -> Session:
        """取会话；不存在时按默认值创建。"""
        key = _key(adapter, chat_id)
        session = self._sessions.get(key)
        if session is None:
            session = Session(
                project=self.default_project,
                activity=self.default_activity,
            )
            self._sessions[key] = session
        return session

    def set_project(
        self,
        adapter: str,
        chat_id: str,
        project: str,
        *,
        project_id: str | None = None,
    ) -> Session:
        session = self.get(adapter, chat_id)
        if session.project != project and project_id is None:
            session.project_id = None
        else:
            session.project_id = project_id
        session.project = project
        session.updated_at = time.time()
        self.save()
        return session

    def set_activity(
        self,
        adapter: str,
        chat_id: str,
        activity: str,
        *,
        unit_id: str | None = None,
    ) -> Session:
        session = self.get(adapter, chat_id)
        if not activity:
            session.unit_id = None
        elif unit_id is not None:
            session.unit_id = unit_id
        elif session.activity != activity:
            session.unit_id = None
        session.activity = activity
        session.updated_at = time.time()
        self.save()
        return session

    def touch(self, adapter: str, chat_id: str) -> Session:
        session = self.get(adapter, chat_id)
        session.updated_at = time.time()
        self.save()
        return session

    def is_stale(
        self,
        adapter: str,
        chat_id: str,
        *,
        ttl_seconds: float = DEFAULT_SESSION_TTL_SECONDS,
    ) -> bool:
        """超过 4 小时未互动的会话视为过期，发素材前需确认归属以防传串活动。"""
        session = self.get(adapter, chat_id)
        if not session.updated_at:
            return False
        return (time.time() - float(session.updated_at)) > float(ttl_seconds)

    # -- 已读进度 --------------------------------------------------------

    def get_pos(self, adapter: str, chat_id: str) -> int | None:
        return self._read_pos.get(_key(adapter, chat_id))

    def set_pos(self, adapter: str, chat_id: str, pos: int) -> None:
        self._read_pos[_key(adapter, chat_id)] = int(pos)
        self.save()

    # -- 落盘 ------------------------------------------------------------

    def to_dict(self) -> dict[str, Any]:
        sessions: dict[str, dict[str, str]] = {}
        session_ts: dict[str, float] = {}
        for key, session in self._sessions.items():
            item: dict[str, str] = {}
            if session.project is not None:
                item["project"] = session.project
            if session.activity is not None:
                item["activity"] = session.activity
            if session.project_id is not None:
                item["project_id"] = session.project_id
            if session.unit_id is not None:
                item["unit_id"] = session.unit_id
            sessions[key] = item
            if session.updated_at:
                session_ts[key] = session.updated_at
        out: dict[str, Any] = {
            "version": STATE_VERSION,
            "sessions": sessions,
            "read_pos": dict(self._read_pos),
        }
        if session_ts:
            out["session_ts"] = session_ts
        return out

    def save(self) -> None:
        """原子写：先写同目录临时文件，再 ``os.replace`` 覆盖。"""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(self.to_dict(), ensure_ascii=False, indent=2) + "\n"
        tmp = self.path.with_name(f"{self.path.name}.tmp.{os.getpid()}")
        try:
            tmp.write_text(payload, encoding="utf-8")
            os.replace(tmp, self.path)
        finally:
            if tmp.exists():
                try:
                    tmp.unlink()
                except OSError:  # pragma: no cover - 清理失败不影响主流程
                    pass

    def load(self) -> None:
        """读状态文件；缺失就空状态，损坏就备份成 ``.bak`` 后空状态。"""
        self._sessions = {}
        self._read_pos = {}
        if not self.path.is_file():
            return

        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                raise ValueError("状态文件顶层不是对象")
            sessions = raw.get("sessions") or {}
            read_pos = raw.get("read_pos") or {}
            session_ts = raw.get("session_ts") or {}
            if not isinstance(sessions, dict) or not isinstance(read_pos, dict):
                raise ValueError("sessions / read_pos 不是对象")
            for key, item in sessions.items():
                if not isinstance(item, dict):
                    continue
                project = item.get("project")
                activity = item.get("activity")
                project_id = item.get("project_id")
                unit_id = item.get("unit_id")
                ts_val = session_ts.get(key) if isinstance(session_ts, dict) else None
                self._sessions[str(key)] = Session(
                    project=project if isinstance(project, str) else None,
                    activity=activity if isinstance(activity, str) else None,
                    project_id=project_id if isinstance(project_id, str) else None,
                    unit_id=unit_id if isinstance(unit_id, str) else None,
                    updated_at=float(ts_val) if isinstance(ts_val, (int, float)) else 0.0,
                )
            for key, pos in read_pos.items():
                if isinstance(pos, int) and not isinstance(pos, bool):
                    self._read_pos[str(key)] = pos
        except (OSError, ValueError) as exc:
            self._backup_broken(exc)

    def _backup_broken(self, exc: Exception) -> None:
        self._sessions = {}
        self._read_pos = {}
        backup = self.path.with_name(f"{self.path.name}.bak")
        try:
            os.replace(self.path, backup)
            logger.warning(
                "状态文件损坏，已备份为 %s，以空状态继续：%s", backup, exc
            )
        except OSError as backup_exc:  # pragma: no cover - 备份失败也要继续
            logger.warning("状态文件损坏且备份失败：%s", backup_exc)
