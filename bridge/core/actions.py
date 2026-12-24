"""卡片交互：点按钮选项目、点下拉选活动。

只做状态变更与卡片重画，不碰上传。核心约定：

- 交互入口是卡片回调（``ActionEvent``），不是文字消息
- 点完原卡片**原地更新**（用 ``token``）；token 失效就发一张新卡
- 任何异常都转成带提示的卡片，绝不让用户点了没反应
"""

from __future__ import annotations

import logging
import time
from typing import Any

from bridge.sw_client import FEISHU_OPEN_ID, SwApiError, use_feishu_open_id

from . import cards
from .models import ActionEvent, Reply
from .sessions import SessionStore

log = logging.getLogger("sw.bridge.actions")

# 清单短缓存：卡片反复点开不该每次都打 API，但必须有上限。
DEFAULT_TTL = 60.0


class Catalog:
    """项目 / 活动清单的取数口（测试里可以换成假实现）。

    缓存 60 秒后自动过期；``refresh=True`` 立即重取。之前这里是无上限的
    进程内缓存，2026-12-11 现场：桥接连续跑了 1 天 16 小时，工作台里新建/
    改名/删除的活动一直不反映到飞书下拉框。
    """

    def __init__(self, client: Any, *, ttl: float = DEFAULT_TTL) -> None:
        self.client = client
        self.ttl = float(ttl)
        self._projects: dict[str, list[str]] = {}
        self._projects_at: dict[str, float] = {}
        self._activities: dict[tuple[str, str], list[str]] = {}
        self._activities_at: dict[tuple[str, str], float] = {}

    def _stale(self, built_at: float) -> bool:
        return time.monotonic() - built_at >= self.ttl

    async def projects(self, *, refresh: bool = False) -> list[str]:
        oid = FEISHU_OPEN_ID.get() or ""
        cached = self._projects.get(oid)
        if (
            not refresh
            and cached is not None
            and not self._stale(self._projects_at.get(oid, 0.0))
        ):
            return cached
        try:
            rows = [
                p for p in await self.client.projects()
                if p and p != "共享参考资料"
            ]
            self._projects[oid] = rows
            log.info("刷新项目清单：%d 个", len(rows))
        except SwApiError as exc:
            if exc.status_code == 403:
                raise
            log.exception("拉项目清单失败")
            self._projects.setdefault(oid, [])
        except Exception:  # noqa: BLE001 - 取不到清单不该让交互挂掉
            log.exception("拉项目清单失败")
            self._projects.setdefault(oid, [])
        self._projects_at[oid] = time.monotonic()
        return self._projects[oid]

    async def activities(
        self, project: str | None, *, refresh: bool = False
    ) -> list[str]:
        if not project or project == "共享参考资料":
            return []
        oid = FEISHU_OPEN_ID.get() or ""
        key = (oid, project)
        cached = self._activities.get(key)
        if (
            not refresh
            and cached is not None
            and not self._stale(self._activities_at.get(key, 0.0))
        ):
            return cached
        try:
            rows = list(await self.client.activities(project))
            self._activities[key] = rows
            log.info("刷新活动清单：%s → %d 个", project, len(rows))
        except Exception:  # noqa: BLE001 - 失败时保留上一次的好清单
            log.exception("拉活动清单失败：%s", project)
            self._activities.setdefault(key, [])
        self._activities_at[key] = time.monotonic()
        return self._activities[key]


def _current(sessions: SessionStore, event: ActionEvent) -> tuple[str | None, str | None]:
    session = sessions.get(event.adapter, event.chat_id)
    if session.project == "共享参考资料":
        return None, None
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


def build_action_handler(
    *,
    sessions: SessionStore,
    catalog: Catalog,
    uploader: Any = None,
    notify: Any = None,
    update_card: Any = None,
    inbox: Any = None,
    flush_inbox: Any = None,
    pass_user_identity: bool = False,
):
    """返回 ``ActionHandler``：吃 ``ActionEvent``，吐要回填的卡片。"""

    async def _issue_login_token(oid: str | None) -> str:
        if not oid:
            return ""
        client = uploader if hasattr(uploader, "create_feishu_login_token") else getattr(catalog, "client", None)
        if client is None or not hasattr(client, "create_feishu_login_token"):
            return ""
        try:
            return str(await client.create_feishu_login_token(oid) or "").strip()
        except Exception:  # noqa: BLE001 - 拿不到票据静默降级为普通 URL
            log.debug("签发飞书免登票据失败，降级普通链接", exc_info=True)
            return ""

    async def _deliver_brief_reply(
        adapter_name: str,
        chat_id: str,
        message_id: str | None,
        reply: Reply,
    ) -> None:
        if update_card is not None and message_id:
            await update_card(adapter_name, chat_id, message_id, reply)
        elif notify is not None:
            await notify(adapter_name, chat_id, reply)

    async def _poll_and_push_brief(
        adapter_name: str,
        chat_id: str,
        project: str,
        activity: str,
        task_id: str,
        *,
        message_id: str | None = None,
        open_id: str | None = None,
    ) -> None:
        import asyncio

        deadline = asyncio.get_running_loop().time() + 240.0
        try:
            while asyncio.get_running_loop().time() < deadline:
                st = await uploader.get_task(task_id)
                status = str((st or {}).get("status") or "")
                if status == "done":
                    res = st.get("result") if isinstance(st, dict) else {}
                    login_tok = await _issue_login_token(open_id)
                    reply = Reply(
                        f"简报草稿已就绪：{(res or {}).get('path') or activity}",
                        card=cards.brief_card(
                            project=project, activity=activity, result=res, login_token=login_tok
                        ),
                    )
                    await _deliver_brief_reply(adapter_name, chat_id, message_id, reply)
                    return
                if status == "failed":
                    err = str((st or {}).get("error") or "未知错误")
                    login_tok = await _issue_login_token(open_id)
                    reply = Reply(
                        f"简报生成失败：{err}",
                        card=cards.brief_card(
                            project=project, activity=activity, error=err, login_token=login_tok
                        ),
                    )
                    await _deliver_brief_reply(adapter_name, chat_id, message_id, reply)
                    return
                await asyncio.sleep(2.5)
        except Exception:  # noqa: BLE001 - 后台轮询不能炸主循环
            log.exception("轮询简报异步任务失败 task_id=%s", task_id)

    async def handle(event: ActionEvent) -> Reply | None:
        oid = event.operator_id if (pass_user_identity and event.adapter == "feishu") else None
        with use_feishu_open_id(oid):
            try:
                return await _handle_inner(event)
            except SwApiError as exc:
                if exc.status_code == 403 and "尚未绑定" in str(exc):
                    bind_tok = ""
                    if oid and hasattr(catalog.client, "create_feishu_bind_token"):
                        try:
                            bind_tok = await catalog.client.create_feishu_bind_token(oid)
                        except Exception:  # noqa: BLE001 - 取 token 失败仍退回普通绑定引导
                            log.warning("签发飞书绑定 token 失败", exc_info=True)
                    return Reply(
                        "请先绑定社工工作台账号",
                        card=cards.bind_prompt_card(bind_token=bind_tok),
                    )
                log.exception("处理卡片交互失败")
                message = f"{type(exc).__name__}: {exc}"
                return Reply(
                    f"处理失败：{message}",
                    card=cards.error_card(message=message),
                )
            except Exception as exc:  # noqa: BLE001 - 交互也不能抛
                log.exception("处理卡片交互失败")
                message = f"{type(exc).__name__}: {exc}"
                return Reply(
                    f"处理失败：{message}",
                    card=cards.error_card(message=message),
                )

    async def _handle_inner(event: ActionEvent) -> Reply | None:
        if True:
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
                stashed_items = inbox.pop_all(event.adapter, event.chat_id) if inbox is not None else []
                if stashed_items and flush_inbox is not None:
                    import asyncio

                    asyncio.create_task(
                        flush_inbox(event.adapter, event.chat_id, project, name, stashed_items)
                    )
                    return _reply_with(
                        sessions, event, catalog, projects, activities,
                        note=f"活动已设为：{name}，正在自动归档暂存的 {len(stashed_items)} 项素材…",
                    )
                return _reply_with(
                    sessions, event, catalog, projects, activities,
                    note=f"活动已设为：{name}（之后发的内容会归入这里，之前已收录的仍留在原活动）",
                )

            if act == "refresh":
                project, _ = _current(sessions, event)
                projects = await catalog.projects(refresh=True)
                activities = await catalog.activities(project, refresh=True)
                return _reply_with(
                    sessions, event, catalog, projects, activities, note="已刷新"
                )

            if act == "menu":
                project, _ = _current(sessions, event)
                activities = await catalog.activities(project)
                return _reply_with(
                    sessions, event, catalog, projects, activities
                )

            if act == "continue_last":
                project, activity = _current(sessions, event)
                if not project or not activity:
                    return Reply(
                        "没有可续接的上次活动，请重新选择。",
                        card=cards.selection_card(
                            projects=projects,
                            activities=await catalog.activities(project),
                            project=project,
                            activity=activity,
                            hint="请先选定项目和活动",
                        ),
                    )
                sessions.touch(event.adapter, event.chat_id)
                activities = await catalog.activities(project)
                stashed_items = inbox.pop_all(event.adapter, event.chat_id) if inbox is not None else []
                if stashed_items and flush_inbox is not None:
                    import asyncio

                    asyncio.create_task(
                        flush_inbox(event.adapter, event.chat_id, project, activity, stashed_items)
                    )
                    return _reply_with(
                        sessions, event, catalog, projects, activities,
                        note=f"已继续使用上次活动：{activity}，正在自动归档暂存的 {len(stashed_items)} 项素材…",
                    )
                return _reply_with(
                    sessions, event, catalog, projects, activities,
                    note=f"已继续使用上次活动：{activity}",
                )

            if act == "people_due":
                if uploader is None or not hasattr(uploader, "people_due"):
                    return Reply(
                        "通讯录接口未配置",
                        card=cards.error_card(message="people_due not configured"),
                    )
                try:
                    res = await uploader.people_due(limit=8)
                except SwApiError as exc:
                    if exc.status_code == 403 and "尚未绑定" in str(exc):
                        raise
                    return Reply(
                        f"暂时查不了待跟进：{exc.message}",
                        card=cards.problem_card(title="无法查看", message=exc.message),
                    )
                items = list((res or {}).get("items") or [])
                total = int((res or {}).get("total", len(items)))
                return Reply(
                    f"待跟进 {total} 人",
                    card=cards.people_list_card(
                        title="待跟进",
                        items=items,
                        total=total,
                        hint="发「回访 #编号 内容」可记跟进",
                    ),
                    data={"kind": "people_due", "total": total, "items": items},
                )

            if act == "people_link_act":
                project, activity = _current(sessions, event)
                if not project or not activity:
                    return Reply(
                        "请先选定活动再关联人员",
                        card=cards.problem_card(
                            title="先选活动",
                            message="关联人员需要先选定项目和活动。",
                            show_menu=True,
                        ),
                    )
                if uploader is None or not hasattr(uploader, "people_link_activity"):
                    return Reply(
                        "通讯录接口未配置",
                        card=cards.error_card(message="people_link_activity not configured"),
                    )
                try:
                    pid = int(str(event.value or "").strip())
                except ValueError:
                    return Reply("人员编号无效", card=cards.error_card(message="invalid person id"))
                try:
                    await uploader.people_link_activity(pid, project, activity)
                except SwApiError as exc:
                    if exc.status_code == 403 and "尚未绑定" in str(exc):
                        raise
                    return Reply(
                        f"关联失败：{exc.message}",
                        card=cards.problem_card(title="无法关联", message=exc.message),
                    )
                return Reply(
                    f"已将 #{pid} 关联到「{activity}」",
                    card=cards.answer_card(
                        title="已关联活动",
                        text=f"已将 **#{pid}** 加入 **{project} · {activity}**。",
                    ),
                    data={"kind": "people_linked", "person_id": pid, "project": project, "activity": activity},
                )

            if act == "ingest_public_kb":
                stashed_items = inbox.pop_all(event.adapter, event.chat_id) if inbox is not None else []
                if not stashed_items:
                    return Reply(
                        "当前没有待入库的暂存文件",
                        card=cards.problem_card(
                            title="没有待入库文件",
                            message="暂存箱里没有文件，直接发送文档或公众号链接即可。",
                        ),
                    )
                if uploader is None or not hasattr(uploader, "upload_public_kb_bytes"):
                    return Reply(
                        "公共知识库上传未配置",
                        card=cards.error_card(message="upload_public_kb_bytes not configured"),
                    )
                saved_names: list[str] = []
                failed_msgs: list[str] = []
                for idx, it in enumerate(stashed_items, 1):
                    if it.kind == "text":
                        fname = it.name or f"语音速记_{idx}.md"
                    else:
                        fname = it.name or f"document_{idx}.bin"
                    try:
                        await uploader.upload_public_kb_bytes(fname, it.data)
                        saved_names.append(fname)
                    except Exception as exc:  # noqa: BLE001 - 单条失败不影响其它
                        failed_msgs.append(f"{fname}: {exc}")
                summary = f"已存入公共知识库（共享参考资料）：{len(saved_names)} 个文件"
                if failed_msgs:
                    summary += f"，失败 {len(failed_msgs)} 个"
                return Reply(
                    summary,
                    card=cards.answer_card(
                        title="公共知识库入库结果",
                        text="\n".join(
                            ([f"✅ 已入库：{n}" for n in saved_names]
                             + [f"❌ 失败：{m}" for m in failed_msgs])
                        ) or summary,
                    ),
                    data={"kind": "public_kb_upload", "saved": saved_names, "failed": failed_msgs},
                )

            if act == "generate_brief":
                import asyncio

                project, activity = _current(sessions, event)
                if not project or not activity:
                    return Reply(
                        "先选好项目和活动再生成简报",
                        card=cards.problem_card(
                            title="还不能生成简报",
                            message="请先在卡片上选定项目和活动。",
                            hint="点项目按钮并在下拉框选择活动。",
                        ),
                    )
                if uploader is None:
                    return Reply(
                        "未配置社工 API 客户端",
                        card=cards.error_card(message="uploader not configured"),
                    )
                submitted = await uploader.run_brief_async(project, activity, with_images=True)
                task_id = str((submitted or {}).get("task_id") or "")
                if task_id and (notify is not None or update_card is not None):
                    asyncio.create_task(
                        _poll_and_push_brief(
                            event.adapter,
                            event.chat_id,
                            project,
                            activity,
                            task_id,
                            message_id=event.message_id or None,
                            open_id=FEISHU_OPEN_ID.get() or None,
                        )
                    )
                return Reply(
                    f"已提交带图简报生成（task_id={task_id}），完成后将自动推送至此聊天。",
                    card=cards.brief_card(project=project, activity=activity, pending_task_id=task_id or "pending"),
                    data={"kind": "brief_pending", "task_id": task_id, "project": project, "activity": activity},
                )

            if act == "check_missing":
                project, activity = _current(sessions, event)
                if not project or not activity:
                    return Reply(
                        "先选好项目和活动再查缺件",
                        card=cards.problem_card(
                            title="还不能查缺件",
                            message="请先选定项目和活动。",
                            hint="点下方项目按钮并从下拉框选活动。",
                        ),
                    )
                if uploader is None:
                    return Reply(
                        "未配置社工 API 客户端",
                        card=cards.error_card(message="uploader not configured"),
                    )
                chk = await uploader.check_activity(project, activity)
                return Reply(
                    f"已完成 {project}/{activity} 缺件核对",
                    card=cards.missing_card(project=project, activity=activity, check_result=chk),
                    data={"kind": "missing", "project": project, "activity": activity, "check": chk},
                )

            if act == "submit_review":
                project, activity = _current(sessions, event)
                if not project or not activity:
                    return Reply(
                        "先选好项目和活动再提交督导审阅",
                        card=cards.problem_card(
                            title="还不能提交审阅",
                            message="请先选定项目和活动。",
                            hint="点项目按钮并在下拉框选择活动。",
                        ),
                    )
                if uploader is None:
                    return Reply(
                        "未配置社工 API 客户端",
                        card=cards.error_card(message="uploader not configured"),
                    )
                res = await uploader.submit_workflow(project, activity, ai_precheck=True)
                wf = res.get("workflow") if isinstance(res, dict) and isinstance(res.get("workflow"), dict) else (res or {})
                pre = res.get("precheck") if isinstance(res, dict) else None
                login_tok = await _issue_login_token(FEISHU_OPEN_ID.get() or None)
                return Reply(
                    f"已提交 {project}/{activity} 督导审阅",
                    card=cards.workflow_card(
                        project=project, activity=activity, workflow=wf, precheck=pre, login_token=login_tok
                    ),
                    data={"kind": "workflow", "project": project, "activity": activity, "result": res},
                )

            return Reply(
                f"不认识的卡片操作：{act}",
                card=cards.error_card(message=f"unknown action: {act}"),
            )

    return handle
