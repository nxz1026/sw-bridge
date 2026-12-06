"""卡片交互：点按钮选项目、点下拉选活动。

只做状态变更与卡片重画，不碰上传。核心约定：

- 交互入口是卡片回调（``ActionEvent``），不是文字消息
- 点完原卡片**原地更新**（用 ``token``）；token 失效就发一张新卡
- 任何异常都转成带提示的卡片，绝不让用户点了没反应
"""

from __future__ import annotations

import logging
from typing import Any

from . import cards
from .models import ActionEvent, Reply
from .sessions import SessionStore

log = logging.getLogger("sw.bridge.actions")


class Catalog:
    """项目 / 活动清单的取数口（测试里可以换成假实现）。"""

    def __init__(self, client: Any) -> None:
        self.client = client
        self._projects: list[str] | None = None
        self._activities: dict[str, list[str]] = {}

    async def projects(self) -> list[str]:
        if self._projects is None:
            try:
                self._projects = await self.client.projects()
            except Exception:  # noqa: BLE001 - 取不到清单不该让交互挂掉
                log.exception("拉项目清单失败")
                self._projects = []
        return self._projects

    async def activities(self, project: str | None) -> list[str]:
        if not project:
            return []
        if project not in self._activities:
            try:
                self._activities[project] = await self.client.activities(project)
            except Exception:  # noqa: BLE001
                log.exception("拉活动清单失败：%s", project)
                self._activities[project] = []
        return self._activities[project]


def _current(sessions: SessionStore, event: ActionEvent) -> tuple[str | None, str | None]:
    session = sessions.get(event.adapter, event.chat_id)
    return session.project, session.activity


def _reply_with(
    sessions: SessionStore,
    event: ActionEvent,
    catalog: Catalog,
    projects: list[str],
    activities: list[str],
    *,
    note: str | None = None,
) -> Reply:
    project, activity = _current(sessions, event)
    summary = (
        f"现在：{project or '未选项目'} / {activity or '未选活动'}"
    )
    return Reply(
        (note + "\n" if note else "") + summary,
        card=cards.selection_card(
            projects=projects,
            activities=activities,
            project=project,
            activity=activity,
            hint=note,
        ),
        data={
            "kind": "selection",
            "project": project,
            "activity": activity,
        },
    )


def build_action_handler(*, sessions: SessionStore, catalog: Catalog):
    """返回 ``ActionHandler``：吃 ``ActionEvent``，吐要回填的卡片。"""

    async def handle(event: ActionEvent) -> Reply | None:
        try:
            act = (event.act or "").strip()
            projects = await catalog.projects()

            if act == "project":
                name = event.value
                if name not in projects:
                    return Reply(
                        f"没有这个项目：{name}",
                        card=cards.problem_card(
                            title="项目不存在",
                            message=f"清单里没有「{name}」。",
                            hint="点卡片上的按钮重新选。",
                        ),
                    )
                sessions.set_project(event.adapter, event.chat_id, name)
                # 换项目必须清活动，否则会带着旧活动的归属上传
                sessions.set_activity(event.adapter, event.chat_id, "")
                activities = await catalog.activities(name)
                return _reply_with(
                    sessions, event, catalog, projects, activities,
                    note=f"项目已设为：{name}",
                )

            if act == "activity":
                project, _ = _current(sessions, event)
                if not project:
                    return Reply(
                        "先选项目",
                        card=cards.problem_card(
                            title="先选项目",
                            message="活动属于项目，得先定项目。",
                            hint="点上面的项目按钮。",
                        ),
                    )
                name = event.value
                activities = await catalog.activities(project)
                if name not in activities:
                    return Reply(
                        f"没有这个活动：{name}",
                        card=cards.problem_card(
                            title="活动不存在",
                            message=f"「{project}」下没有「{name}」。",
                            hint="用下拉重新选。",
                        ),
                    )
                sessions.set_activity(event.adapter, event.chat_id, name)
                return _reply_with(
                    sessions, event, catalog, projects, activities,
                    note=f"活动已设为：{name}",
                )

            if act == "refresh":
                project, _ = _current(sessions, event)
                activities = await catalog.activities(project)
                return _reply_with(
                    sessions, event, catalog, projects, activities, note="已刷新"
                )

            if act == "menu":
                project, _ = _current(sessions, event)
                activities = await catalog.activities(project)
                return _reply_with(
                    sessions, event, catalog, projects, activities
                )

            return Reply(
                f"不认识的卡片操作：{act}",
                card=cards.error_card(message=f"unknown action: {act}"),
            )
        except Exception as exc:  # noqa: BLE001 - 交互也不能抛
            log.exception("处理卡片交互失败")
            message = f"{type(exc).__name__}: {exc}"
            return Reply(
                f"处理失败：{message}",
                card=cards.error_card(message=message),
            )

    return handle
