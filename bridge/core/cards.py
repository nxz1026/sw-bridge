"""飞书卡片 2.0 精简构造器（合并原 cards_guide / cards_workflow / cards_people）。"""

from __future__ import annotations

from typing import Any

from .card_ui import (
    BLUE,
    Card,
    GREEN,
    GREY,
    ORANGE,
    RED,
    _mobile_unit_url,
    card,
    feishu_in_app_url,
)

__all__ = [
    "BLUE",
    "Card",
    "GREEN",
    "GREY",
    "ORANGE",
    "RED",
    "answer_card",
    "batch_photo_card",
    "bind_prompt_card",
    "brief_card",
    "card",
    "error_card",
    "feishu_in_app_url",
    "field_note_card",
    "missing_card",
    "people_list_card",
    "problem_card",
    "selection_card",
    "status_card",
    "upload_card",
    "workflow_card",
]


def _md(content: str) -> dict[str, Any]:
    return {"tag": "markdown", "content": content}


def _btn(
    text: str,
    value: dict[str, Any],
    *,
    btype: str = "default",
) -> dict[str, Any]:
    return {
        "tag": "button",
        "text": {"tag": "plain_text", "content": text},
        "type": btype,
        "behaviors": [{"type": "callback", "value": value}],
    }


def _url_btn(text: str, url: str, *, btype: str = "default") -> dict[str, Any]:
    return {
        "tag": "button",
        "text": {"tag": "plain_text", "content": text},
        "type": btype,
        "behaviors": [{"type": "open_url", "default_url": url}],
    }


def _hr() -> dict[str, Any]:
    return {"tag": "hr"}


def _row(buttons: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "tag": "column_set",
        "flex_mode": "flow",
        "horizontal_spacing": "small",
        "columns": [
            {"tag": "column", "width": "auto", "elements": [b]} for b in buttons
        ],
    }


def _select(
    placeholder: str,
    options: list[str],
    *,
    selected: str | None,
    act: str,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    opts = []
    for item in options[:100]:
        opts.append({"text": {"tag": "plain_text", "content": item[:60]}, "value": str(item)})
    el: dict[str, Any] = {
        "tag": "select_static",
        "placeholder": {"tag": "plain_text", "content": placeholder},
        "options": opts,
        "value": {"act": act, **(extra or {})},
    }
    if selected and selected in options:
        el["initial_option"] = selected
    return el


def status_card(
    *,
    project: str | None,
    activity: str | None,
    unit_id: str = "",
    login_token: str = "",
    **_: Any,
) -> Card:
    p = project or "未选"
    a = activity or "未选"
    btns: list[dict[str, Any]] = [
        _btn("切换活动", {"act": "menu"}, btype="primary"),
        _btn("查缺件", {"act": "check_missing"}),
        _btn("待跟进居民", {"act": "people_due"}),
    ]
    if unit_id:
        url = feishu_in_app_url(_mobile_unit_url("https://shegong.me", unit_id, login_token=login_token))
        btns.append(_url_btn("打开移动工作台", url))
    return card(title="当前工作上下文", body=[
            _md(f"**项目**：{p}\n**活动**：{a}"),
            _md("直接发文字或语音即可对话（由服务端 AI 副驾统一处理）；发照片/文件自动归档。"),
            _row(btns),
        ],
        template=BLUE,
    )


def selection_card(
    *,
    projects: list[str],
    activities: list[str],
    project: str | None = None,
    activity: str | None = None,
    hint: str | None = None,
    show_public_kb: bool = False,
    show_continue_last: bool = False,
    **_: Any,
) -> Card:
    els: list[dict[str, Any]] = []
    if hint:
        els.append(_md(hint))
    els.append(_md(f"当前：**{project or '未选项目'}** / **{activity or '未选活动'}**"))
    if projects:
        els.append(_select("选项目", projects, selected=project, act="project"))
    if project and activities:
        els.append(
            _select(
                "选活动",
                activities,
                selected=activity,
                act="activity",
                extra={"project": project},
            )
        )
    elif not project:
        els.append(_md("选好项目后即可选择活动。"))
    btns: list[dict[str, Any]] = []
    if show_continue_last and project and activity:
        btns.append(_btn("继续上次活动", {"act": "continue_last"}, btype="primary"))
    if show_public_kb:
        btns.append(_btn("存入公共知识库", {"act": "ingest_public_kb"}))
    if project and activity:
        btns.append(_btn("查缺件", {"act": "check_missing"}))
        btns.append(_btn("生成简报", {"act": "generate_brief"}))
    btns.append(_btn("刷新清单", {"act": "refresh"}))
    if btns:
        els.append(_hr())
        els.append(_row(btns))
    return card(title="选项目 / 选活动", body=els, template=BLUE)


def answer_card(*, title: str = "AI 助手回复", text: str) -> Card:
    body = (text or "").strip() or "（无回复内容）"
    return card(title=title, body=[_md(body[:4000])], template=BLUE)


def bind_prompt_card(*, bind_token: str = "") -> Card:
    els: list[dict[str, Any]] = [
        _md("当前飞书账号尚未绑定社工工作台账号，绑定后即可使用照片归档、语音速记与 AI 副驾。"),
    ]
    if bind_token:
        url = feishu_in_app_url(f"https://shegong.me/app/?feishu_bind={bind_token}#/settings/credentials")
        els.append(_url_btn("一键绑定工作台账号", url, btype="primary"))
    else:
        els.append(_md("请在社工工作台「个人中心」完成飞书绑定。"))
    return card(title="请先绑定账号", body=els, template=ORANGE)


def problem_card(
    *,
    title: str = "需要补充",
    message: str,
    hint: str = "",
    show_menu: bool = False,
    **_: Any,
) -> Card:
    els: list[dict[str, Any]] = [_md(message)]
    if hint:
        els.append(_md(f"💡 {hint}"))
    if show_menu:
        els.append(_row([_btn("选择活动", {"act": "menu"}, btype="primary")]))
    return card(title=title, body=els, template=ORANGE)


def error_card(*, title: str = "处理失败", message: str) -> Card:
    return card(title=title, body=[_md(f"❌ {message[:1000]}")], template=RED)


def upload_card(
    *,
    ok: bool = True,
    media_kind: str = "image",
    file_name: str = "",
    project: str = "",
    activity: str = "",
    renamed: str = "",
    subdir: str = "",
    lines: list[str] | None = None,
    error: str = "",
    detail: str = "",
    unit_id: str = "",
    login_token: str = "",
    **_: Any,
) -> Card:
    label = "图片" if media_kind == "image" else "文件"
    if not ok:
        return card(title=f"{label}入库失败", body=[_md(error or file_name)], template=RED)
    parts = [f"**归属**：{project} / {activity or '项目根'}"]
    if subdir:
        parts.append(f"**目录**：`{subdir}`")
    if renamed or file_name:
        parts.append(f"**文件名**：{renamed or file_name}")
    if detail:
        parts.append(detail)
    if lines:
        parts.append("\n".join(lines[:10]))
    els: list[dict[str, Any]] = [_md("\n".join(parts))]
    if unit_id:
        url = feishu_in_app_url(_mobile_unit_url("https://shegong.me", unit_id, login_token=login_token))
        els.append(_row([
            _btn("一键生成简报", {"act": "generate_brief"}, btype="primary"),
            _url_btn("打开移动工作台", url),
        ]))
    return card(title=f"✅ {label}已入库", body=els, template=GREEN)


def batch_photo_card(
    *,
    project: str,
    activity: str,
    count: int = 0,
    saved: int | None = None,
    skipped: int = 0,
    failed: int = 0,
    notes: int = 0,
    activity_photos: int = 0,
    material_photos: int = 0,
    invoices: int = 0,
    invoice_amount: float = 0.0,
    unit_id: str = "",
    login_token: str = "",
    files: list[str] | None = None,
    files_detail: list[str] | None = None,
    **_: Any,
) -> Card:
    n_saved = saved if saved is not None else count
    summary = f"已归档 **{n_saved}** 项至 **{project} / {activity}**"
    extras = []
    if skipped:
        extras.append(f"跳过 {skipped}")
    if notes:
        extras.append(f"速记 {notes}")
    if failed:
        extras.append(f"失败 {failed}")
    if extras:
        summary += f"（{'，'.join(extras)}）"
    lines = [summary]
    breakdown: list[str] = []
    if activity_photos:
        breakdown.append(f"现场照 {activity_photos} 张")
    if material_photos:
        breakdown.append(f"物资照 {material_photos} 张")
    if invoices:
        inv_txt = f"发票 {invoices} 张"
        if invoice_amount > 0:
            inv_txt += f"（¥{invoice_amount:.2f}）"
        breakdown.append(inv_txt)
    if breakdown:
        lines.append("**识别摘要**：" + " · ".join(breakdown))
    detail_list = files_detail or files or []
    if detail_list:
        lines.append("\n".join(f"• {f}" for f in detail_list[:10]))
    btns: list[dict[str, Any]] = [
        _btn("一键生成简报", {"act": "generate_brief"}, btype="primary"),
        _btn("查缺件", {"act": "check_missing"}),
    ]
    if unit_id:
        url = feishu_in_app_url(_mobile_unit_url("https://shegong.me", unit_id, login_token=login_token))
        btns.append(_url_btn("打开移动工作台", url))
    return card(title="📸 素材已批量入库", body=[
            _md("\n".join(lines)),
            _row(btns),
        ],
        template=ORANGE if failed else GREEN,
    )


def field_note_card(
    *,
    project: str,
    activity: str,
    text: str,
    source: str = "feishu_text",
) -> Card:
    tag = "语音" if "voice" in source else "文字"
    return card(title=f"📝 已记录现场速记（{tag}）", body=[
            _md(f"**活动**：{project} / {activity}\n**内容**：{text[:1500]}"),
            _row([_btn("生成简报", {"act": "generate_brief"})]),
        ],
        template=GREEN,
    )


def brief_card(
    *,
    project: str,
    activity: str,
    pending_task_id: str = "",
    result: dict[str, Any] | None = None,
    error: str = "",
    login_token: str = "",
    unit_id: str = "",
    **_: Any,
) -> Card:
    if error:
        return card(title="简报生成失败", body=[_md(f"**{project} / {activity}**\n{error[:600]}")], template=RED)
    if pending_task_id and not result:
        return card(title="⏳ 简报生成中", body=[_md(f"正在为 **{project} / {activity}** 生成带图简报草稿，完成后自动更新本卡片…")],
            template=BLUE,
        )
    res = result or {}
    path = res.get("path") or ""
    if not path and isinstance(res.get("generated"), list) and res["generated"]:
        keys = [str(g.get("deliverable_key") or g) if isinstance(g, dict) else str(g) for g in res["generated"]]
        path = "、".join(keys)
    path = path or activity
    els = [_md(f"**{project} / {activity}** 简报草稿已就绪：\n`{path}`")]
    if unit_id:
        url = feishu_in_app_url(_mobile_unit_url("https://shegong.me", unit_id, login_token=login_token))
        els.append(_url_btn("打开移动工作台", url, btype="primary"))
    elif login_token:
        url = feishu_in_app_url(f"https://shegong.me/app/?feishu_login={login_token}#/project/{project}/activity/{activity}")
        els.append(_url_btn("打开工作台查看", url, btype="primary"))
    return card(title="✅ 简报已生成", body=els, template=GREEN)


def missing_card(
    *,
    project: str,
    activity: str,
    check_result: dict[str, Any],
    unit_id: str = "",
    login_token: str = "",
    **_: Any,
) -> Card:
    if "red_lights" in check_result or "amber_lights" in check_result:
        reds = list(check_result.get("red_lights") or [])
        ambers = list(check_result.get("amber_lights") or [])
        if not reds and not ambers:
            body = f"**{project} / {activity}** 体检全绿，未发现红灯或黄灯问题。"
            tmpl = GREEN
        else:
            lines = [f"**{project} / {activity}** 体检：红灯 **{len(reds)}** 项，黄灯 **{len(ambers)}** 项"]
            for r in reds[:6]:
                lines.append(f"• 🔴 {r.get('title') or r.get('code')}")
            for a in ambers[:6]:
                lines.append(f"• 🟡 {a.get('title') or a.get('code')}")
            body = "\n".join(lines)
            tmpl = RED if reds else ORANGE
    else:
        items = check_result.get("items") or []
        missing = [i for i in items if not i.get("present") and not i.get("optional")]
        present = len(items) - len(missing)
        if not missing:
            body = f"**{project} / {activity}** 必备材料已齐（{present}/{len(items)}）。"
            tmpl = GREEN
        else:
            names = "\n".join(f"• {i.get('name') or i.get('label')}" for i in missing[:12])
            body = f"**{project} / {activity}** 尚缺 **{len(missing)}** 项：\n{names}"
            tmpl = ORANGE
    btns: list[dict[str, Any]] = [
        _btn("提交督导审阅", {"act": "submit_review"}, btype="primary"),
        _btn("一键生成简报", {"act": "generate_brief"}),
    ]
    if unit_id:
        url = feishu_in_app_url(_mobile_unit_url("https://shegong.me", unit_id, login_token=login_token))
        btns.append(_url_btn("打开移动工作台", url))
    return card(title="📋 材料完备度核对", body=[
            _md(body),
            _row(btns),
        ],
        template=tmpl,
    )


def workflow_card(
    *,
    project: str,
    activity: str,
    workflow: dict[str, Any] | None = None,
    precheck: dict[str, Any] | None = None,
    login_token: str = "",
    unit_id: str = "",
    **_: Any,
) -> Card:
    st = (workflow or {}).get("status") or (workflow or {}).get("workflow_stage") or "submitted"
    lines = [f"**{project} / {activity}** 当前状态：`{st}`"]
    if precheck and precheck.get("summary"):
        lines.append(f"**AI 预审**：{str(precheck['summary'])[:500]}")
    els = [_md("\n".join(lines))]
    if unit_id:
        url = feishu_in_app_url(_mobile_unit_url("https://shegong.me", unit_id, login_token=login_token))
    elif login_token:
        url = feishu_in_app_url(f"https://shegong.me/app/?feishu_login={login_token}#/project/{project}/activity/{activity}")
    else:
        url = feishu_in_app_url(f"https://shegong.me/app/#/project/{project}/activity/{activity}")
    els.append(_url_btn("前往工作台审阅", url, btype="primary"))
    return card(title="📨 已提交督导审阅", body=els, template=GREEN)


def people_list_card(
    *,
    title: str = "待跟进居民",
    items: list[dict[str, Any]] | None = None,
    **_: Any,
) -> Card:
    rows = items or []
    if not rows:
        return card(title=title, body=[_md("暂无待跟进记录。")], template=GREEN)
    lines = []
    for p in rows[:15]:
        name = p.get("name") or "未命名"
        comm = p.get("community") or ""
        due = p.get("next_follow_at") or ""
        lines.append(f"• **{name}**" + (f" · {comm}" if comm else "") + (f"（{str(due)[:10]}）" if due else ""))
    return card(title=title, body=[_md("\n".join(lines))], template=BLUE)
