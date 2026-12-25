"""卡片交互（纯 v7）：点选项目/服务单元、入箱、三脉冲打包、体检、提交审核。"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

from bridge.sw_client import FEISHU_OPEN_ID, SwApiError, use_feishu_open_id

from . import cards
from .models import ActionEvent, Reply
from .sessions import SessionStore

log = logging.getLogger("sw.bridge.actions")

DEFAULT_TTL = 60.0

_ACT_ALIASES = {
    "pick_project": "project",
    "pick_activity": "activity",
    "open_menu": "menu",
    "gen_brief": "generate_brief",
    "refresh_catalog": "refresh",
    "stash_public_kb": "ingest_public_kb",
}


def _unit_label(u: dict[str, Any]) -> str:
    title = str(u.get("title") or "").strip()
    seq = u.get("seq_no")
    if isinstance(seq, int) and seq > 0 and title and not title.startswith(f"{seq:02d}-"):
        return f"{seq:02d}-{title}"
    return title or str(u.get("id") or "")


class Catalog:
    """v7 项目 / 服务单元清单缓存。"""

    def __init__(self, client: Any, *, ttl: float = DEFAULT_TTL) -> None:
        self.client = client
        self.ttl = float(ttl)
        self._projects: dict[str, list[str]] = {}
        self._projects_at: dict[str, float] = {}
        self._project_ids: dict[tuple[str, str], str] = {}
        self._activities: dict[tuple[str, str], list[str]] = {}
        self._activities_at: dict[tuple[str, str], float] = {}
        self._unit_ids: dict[tuple[str, str, str], str] = {}

    def _stale(self, built_at: float) -> bool:
        return time.monotonic() - built_at >= self.ttl

    def project_id_of(self, project: str | None) -> str | None:
        return self._project_ids.get((FEISHU_OPEN_ID.get() or "", project)) if project else None

    def unit_id_of(self, project: str | None, activity: str | None) -> str | None:
        if not project or not activity:
            return None
        return self._unit_ids.get((FEISHU_OPEN_ID.get() or "", project, activity))

    async def projects(self, *, refresh: bool = False) -> list[str]:
        oid = FEISHU_OPEN_ID.get() or ""
        cached = self._projects.get(oid)
        if not refresh and cached is not None and not self._stale(self._projects_at.get(oid, 0.0)):
            return cached
        try:
            rows: list[str] = []
            for item in await self.client.v7_list_projects() or []:
                name = str(item.get("name") or "").strip()
                pid = str(item.get("id") or "").strip()
                if name and pid and name != "共享参考资料":
                    rows.append(name)
                    self._project_ids[(oid, name)] = pid
            self._projects[oid] = rows
            log.info("刷新项目清单：%d 个", len(rows))
        except SwApiError as exc:
            if exc.status_code == 403:
                raise
            log.exception("拉 v7 项目清单失败")
            self._projects.setdefault(oid, [])
        except Exception:  # noqa: BLE001
            log.exception("拉 v7 项目清单失败")
            self._projects.setdefault(oid, [])
        self._projects_at[oid] = time.monotonic()
        return self._projects[oid]

    async def activities(self, project: str | None, *, refresh: bool = False) -> list[str]:
        if not project or project == "共享参考资料":
            return []
        oid = FEISHU_OPEN_ID.get() or ""
        key = (oid, project)
        cached = self._activities.get(key)
        if not refresh and cached is not None and not self._stale(self._activities_at.get(key, 0.0)):
            return cached
        try:
            pid = self._project_ids.get(key)
            if not pid:
                await self.projects(refresh=False)
                pid = self._project_ids.get(key)
            rows: list[str] = []
            if pid:
                for u in await self.client.v7_list_units(pid) or []:
                    uid = str(u.get("id") or "").strip()
                    label = _unit_label(u)
                    if uid and label:
                        rows.append(label)
                        self._unit_ids[(oid, project, label)] = uid
                        raw_title = str(u.get("title") or "").strip()
                        if raw_title:
                            self._unit_ids[(oid, project, raw_title)] = uid
            self._activities[key] = rows
            log.info("刷新服务单元清单：%s → %d 个", project, len(rows))
        except Exception:  # noqa: BLE001
            log.exception("拉 v7 服务单元清单失败：%s", project)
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
    projects: list[str],
    activities: list[str],
    *,
    note: str | None = None,
) -> Reply:
    project, activity = _current(sessions, event)
    summary = f"现在：{project or '未选项目'} / {activity or '未选活动'}"
    return Reply(
        (note + "\n" if note else "") + summary,
        card=cards.selection_card(
            projects=projects, activities=activities, project=project, activity=activity, hint=note
        ),
        data={"kind": "selection", "project": project, "activity": activity},
    )


def build_action_handler(
    *,
    sessions: SessionStore,
    catalog: Catalog,
    uploader: Any = None,
    inbox: Any = None,
    flush_inbox: Any = None,
    pass_user_identity: bool = False,
    **_: Any,
):
    """返回 ``ActionHandler``：处理卡片回调并直连 v7 API。"""

    async def _issue_login_token(oid: str | None) -> str:
        if not oid:
            return ""
        client = uploader if hasattr(uploader, "create_feishu_login_token") else getattr(catalog, "client", None)
        if client is None or not hasattr(client, "create_feishu_login_token"):
            return ""
        try:
            return str(await client.create_feishu_login_token(oid) or "").strip()
        except Exception:  # noqa: BLE001
            return ""

    def _require_unit(event: ActionEvent, label: str) -> tuple[str, str, str] | Reply:
        project, activity = _current(sessions, event)
        session = sessions.get(event.adapter, event.chat_id)
        uid = getattr(session, "unit_id", None) or catalog.unit_id_of(project, activity) or ""
        if not project or not activity or not uid:
            return Reply(
                f"先选好项目和活动再{label}",
                card=cards.problem_card(
                    title=f"还不能{label}",
                    message="请先在卡片上选定项目和活动。",
                    hint="点项目按钮并在下拉框选择活动。",
                ),
            )
        if uploader is None:
            return Reply("未配置社工 API 客户端", card=cards.error_card(message="uploader not configured"))
        return project, activity, uid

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
                        except Exception:  # noqa: BLE001
                            log.warning("签发飞书绑定 token 失败", exc_info=True)
                    return Reply("请先绑定社工工作台账号", card=cards.bind_prompt_card(bind_token=bind_tok))
                log.exception("处理卡片交互失败")
                return Reply(f"处理失败：{exc}", card=cards.error_card(message=str(exc)))
            except Exception as exc:  # noqa: BLE001
                log.exception("处理卡片交互失败")
                message = f"{type(exc).__name__}: {exc}"
                return Reply(f"处理失败：{message}", card=cards.error_card(message=message))

    async def _handle_inner(event: ActionEvent) -> Reply | None:
        act = _ACT_ALIASES.get((event.act or "").strip(), (event.act or "").strip())
        projects = await catalog.projects()

        if act == "project":
            name = event.value
            if name not in projects:
                return Reply(
                    f"没有这个项目：{name}",
                    card=cards.problem_card(title="项目不存在", message=f"清单里没有「{name}」。", hint="点卡片上的按钮重新选。"),
                )
            sessions.set_project(event.adapter, event.chat_id, name, project_id=catalog.project_id_of(name))
            sessions.set_activity(event.adapter, event.chat_id, "", unit_id=None)
            return _reply_with(sessions, event, projects, await catalog.activities(name), note=f"项目已设为：{name}")

        if act == "activity":
            project, _ = _current(sessions, event)
            if not project:
                return Reply(
                    "先选项目",
                    card=cards.problem_card(title="先选项目", message="活动属于项目，得先定项目。", hint="点上面的项目按钮。"),
                )
            name = event.value
            activities = await catalog.activities(project)
            if name not in activities:
                return Reply(
                    f"没有这个活动：{name}",
                    card=cards.problem_card(title="活动不存在", message=f"「{project}」下没有「{name}」。", hint="用下拉重新选。"),
                )
            sessions.set_activity(event.adapter, event.chat_id, name, unit_id=catalog.unit_id_of(project, name))
            stashed = inbox.pop_all(event.adapter, event.chat_id) if inbox is not None else []
            if stashed and flush_inbox is not None:
                asyncio.create_task(flush_inbox(event.adapter, event.chat_id, project, name, stashed))
                return _reply_with(
                    sessions, event, projects, activities,
                    note=f"活动已设为：{name}，正在自动归档暂存的 {len(stashed)} 项素材…",
                )
            return _reply_with(sessions, event, projects, activities, note=f"活动已设为：{name}")

        if act == "refresh":
            project, _ = _current(sessions, event)
            return _reply_with(
                sessions, event,
                await catalog.projects(refresh=True),
                await catalog.activities(project, refresh=True),
                note="已刷新",
            )

        if act == "menu":
            project, _ = _current(sessions, event)
            return _reply_with(sessions, event, projects, await catalog.activities(project))

        if act == "continue_last":
            project, activity = _current(sessions, event)
            activities = await catalog.activities(project)
            if not project or not activity:
                return Reply(
                    "没有可续接的上次活动，请重新选择。",
                    card=cards.selection_card(
                        projects=projects, activities=activities, project=project, activity=activity, hint="请先选定项目和活动"
                    ),
                )
            sessions.touch(event.adapter, event.chat_id)
            stashed = inbox.pop_all(event.adapter, event.chat_id) if inbox is not None else []
            if stashed and flush_inbox is not None:
                asyncio.create_task(flush_inbox(event.adapter, event.chat_id, project, activity, stashed))
                return _reply_with(
                    sessions, event, projects, activities,
                    note=f"已继续使用上次活动：{activity}，正在自动归档暂存的 {len(stashed)} 项素材…",
                )
            return _reply_with(sessions, event, projects, activities, note=f"已继续使用上次活动：{activity}")

        if act == "people_due":
            if uploader is None or not hasattr(uploader, "people_due"):
                return Reply("通讯录接口未配置", card=cards.error_card(message="people_due not configured"))
            try:
                res = await uploader.people_due(limit=8)
            except SwApiError as exc:
                if exc.status_code == 403 and "尚未绑定" in str(exc):
                    raise
                return Reply(f"暂时查不了待跟进：{exc.message}", card=cards.problem_card(title="无法查看", message=exc.message))
            items = list((res or {}).get("items") or [])
            total = int((res or {}).get("total", len(items)))
            return Reply(
                f"待跟进 {total} 人",
                card=cards.people_list_card(title="待跟进", items=items, total=total, hint="发「回访 #编号 内容」可记跟进"),
                data={"kind": "people_due", "total": total, "items": items},
            )

        if act == "people_link_act":
            project, activity = _current(sessions, event)
            if not project or not activity:
                return Reply(
                    "请先选定活动再关联人员",
                    card=cards.problem_card(title="先选活动", message="关联人员需要先选定项目和活动。", show_menu=True),
                )
            if uploader is None or not hasattr(uploader, "people_link_activity"):
                return Reply("通讯录接口未配置", card=cards.error_card(message="people_link_activity not configured"))
            try:
                pid = int(str(event.value or "").strip())
            except ValueError:
                return Reply("人员编号无效", card=cards.error_card(message="invalid person id"))
            try:
                await uploader.people_link_activity(pid, project, activity)
            except SwApiError as exc:
                if exc.status_code == 403 and "尚未绑定" in str(exc):
                    raise
                return Reply(f"关联失败：{exc.message}", card=cards.problem_card(title="无法关联", message=exc.message))
            return Reply(
                f"已将 #{pid} 关联到「{activity}」",
                card=cards.answer_card(title="已关联活动", text=f"已将 **#{pid}** 加入 **{project} · {activity}**。"),
                data={"kind": "people_linked", "person_id": pid, "project": project, "activity": activity},
            )

        if act == "ingest_public_kb":
            stashed = inbox.pop_all(event.adapter, event.chat_id) if inbox is not None else []
            if not stashed:
                return Reply(
                    "当前没有待入库的暂存文件",
                    card=cards.problem_card(title="没有待入库文件", message="暂存箱里没有文件，直接发送文档即可。"),
                )
            if uploader is None or not hasattr(uploader, "upload_public_kb_bytes"):
                return Reply("公共知识库上传未配置", card=cards.error_card(message="upload_public_kb_bytes not configured"))
            saved_names: list[str] = []
            failed_msgs: list[str] = []
            for idx, it in enumerate(stashed, 1):
                fname = it.name or (f"语音速记_{idx}.md" if it.kind == "text" else f"document_{idx}.bin")
                try:
                    await uploader.upload_public_kb_bytes(fname, it.data)
                    saved_names.append(fname)
                except Exception as exc:  # noqa: BLE001
                    failed_msgs.append(f"{fname}: {exc}")
            summary = f"已存入公共知识库（共享参考资料）：{len(saved_names)} 个文件"
            if failed_msgs:
                summary += f"，失败 {len(failed_msgs)} 个"
            return Reply(
                summary,
                card=cards.answer_card(
                    title="公共知识库入库结果",
                    text="\n".join([f"✅ 已入库：{n}" for n in saved_names] + [f"❌ 失败：{m}" for m in failed_msgs]) or summary,
                ),
                data={"kind": "public_kb_upload", "saved": saved_names, "failed": failed_msgs},
            )

        if act == "generate_brief":
            ctx = _require_unit(event, "生成简报")
            if isinstance(ctx, Reply):
                return ctx
            project, activity, uid = ctx
            pack_resp = await uploader.v7_run_pack(uid, "post_pack")
            res = (pack_resp or {}).get("result") if isinstance(pack_resp, dict) else {}
            login_tok = await _issue_login_token(FEISHU_OPEN_ID.get() or None)
            return Reply(
                f"已为 {project}/{activity} 生成简报与总结包",
                card=cards.brief_card(
                    project=project,
                    activity=activity,
                    result=res if isinstance(res, dict) else {},
                    unit_id=uid,
                    login_token=login_tok,
                ),
                data={"kind": "brief_done", "unit_id": uid, "project": project, "activity": activity, "result": res},
            )

        if act == "check_missing":
            ctx = _require_unit(event, "查缺件")
            if isinstance(ctx, Reply):
                return ctx
            project, activity, uid = ctx
            ws = await uploader.v7_get_unit(uid)
            aud = (ws or {}).get("audit") if isinstance(ws, dict) else {}
            login_tok = await _issue_login_token(FEISHU_OPEN_ID.get() or None)
            return Reply(
                f"已完成 {project}/{activity} 体检核对",
                card=cards.missing_card(
                    project=project,
                    activity=activity,
                    check_result=aud if isinstance(aud, dict) else {},
                    unit_id=uid,
                    login_token=login_tok,
                ),
                data={"kind": "missing", "unit_id": uid, "project": project, "activity": activity, "check": aud},
            )

        if act == "submit_review":
            ctx = _require_unit(event, "提交督导审阅")
            if isinstance(ctx, Reply):
                return ctx
            project, activity, uid = ctx
            try:
                res = await uploader.v7_submit_workflow(uid, action="submit")
            except SwApiError as exc:
                if exc.status_code in (409, 422) or exc.code == "AUDIT_RED_LIGHTS":
                    return Reply(
                        f"提交被红灯拦截：{exc.message}",
                        card=cards.problem_card(
                            title="存在未解除红灯，暂不能提交",
                            message=exc.message,
                            hint="请先补齐红灯材料或前往工作台处理。",
                        ),
                    )
                raise
            unit_res = (res or {}).get("unit") if isinstance(res, dict) else {}
            login_tok = await _issue_login_token(FEISHU_OPEN_ID.get() or None)
            return Reply(
                f"已提交 {project}/{activity} 督导审阅",
                card=cards.workflow_card(
                    project=project,
                    activity=activity,
                    workflow=unit_res if isinstance(unit_res, dict) else {"status": "submitted"},
                    unit_id=uid,
                    login_token=login_tok,
                ),
                data={"kind": "workflow", "unit_id": uid, "project": project, "activity": activity, "result": res},
            )

        return Reply(f"不认识的卡片操作：{act}", card=cards.error_card(message=f"unknown action: {act}"))

    return handle
