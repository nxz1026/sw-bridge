"""飞书卡片 2.0 移动端优先设计原语。"""

import os
from typing import Any, Iterable
from urllib.parse import quote

Card = dict[str, Any]

_FEISHU_APP_ID: str = ""


def set_feishu_app_id(app_id: str) -> None:
    """设置全局飞书自建应用 App ID，用于卡片链接走内部网页应用 AppLink。"""
    global _FEISHU_APP_ID
    _FEISHU_APP_ID = str(app_id or "").strip()

# 语义化配色（飞书模板色）
GREEN = "green"    # 成功 / 就绪
GREY = "grey"      # 跳过 / 无变化
RED = "red"        # 失败
BLUE = "blue"      # 引导 / 进行中
ORANGE = "orange"  # 待处理 / 待确认


# ---------------------------------------------------------------------------
# 基础组件（设计原语）
# ---------------------------------------------------------------------------


def _md(content: str) -> Card:
    return {"tag": "markdown", "content": content}


def _hr() -> Card:
    return {"tag": "hr"}


def _note(lines: Iterable[str]) -> Card:
    """脚注：2.0 没有 ``note``/``plain_text``，用灰色 markdown 代替。"""
    text = "\n".join(f"<font color='grey'>{line}</font>" for line in lines if line)
    return _md(text)


def _ctx(project: str | None, activity: str | None = None) -> Card:
    """卡片顶部的轻量归属行（灰色单行，不抢正文焦点）。"""
    parts = [p for p in (project, activity) if p]
    label = " · ".join(parts) if parts else "未选定活动"
    return _md(f"<font color='grey'>{label}</font>")


def _kv(pairs: Iterable[tuple[str, str]]) -> Card:
    """纵向键值对：任何屏宽下都清晰可读，绝不横排挤压。"""
    lines = [
        f"<font color='grey'>{k}</font>　{v}"
        for k, v in pairs
        if v not in (None, "")
    ]
    return _md("\n".join(lines))


def _fields(pairs: Iterable[tuple[str, str]]) -> Card:
    """兼容旧名，统一走纵向 ``_kv``。"""
    return _kv(pairs)


def _text_tag(text: str, color: str = BLUE) -> Card:
    return {
        "tag": "text_tag",
        "text": {"tag": "plain_text", "content": text},
        "color": color,
    }


def _collapsible(
    title: str,
    elements: list[Card],
    *,
    expanded: bool = False,
) -> Card:
    """折叠面板：收纳明细/原文/低频按钮，保证主视图一屏清爽。"""
    return {
        "tag": "collapsible_panel",
        "expanded": bool(expanded),
        "background_color": "grey",
        "header": {
            "title": {"tag": "markdown", "content": title},
            "icon": {"tag": "standard_icon", "token": "down-bold_outlined"},
        },
        "elements": elements,
    }


def feishu_in_app_url(url: str, *, app_id: str | None = None) -> str:
    """包一层飞书 AppLink。

    配置了 ``app_id`` 时走 ``web_app/open`` 直接拉起内部「网页应用」容器（避免外链拦截页）；
    未配置时回退 ``web_url/open`` 在飞书内置浏览器打开。
    """
    aid = (
        app_id
        if app_id is not None
        else (_FEISHU_APP_ID or os.environ.get("FEISHU_APP_ID", ""))
    ).strip()
    if aid:
        return (
            "https://applink.feishu.cn/client/web_app/open"
            f"?appId={quote(aid, safe='')}&mode=appCenter&lk_target_url={quote(url, safe='')}"
        )
    return (
        "https://applink.feishu.cn/client/web_url/open"
        f"?mode=appCenter&url={quote(url, safe='')}"
    )


def _button(
    text: str,
    *,
    value: dict[str, Any],
    kind: str = "default",
) -> Card:
    return {
        "tag": "button",
        "text": {"tag": "plain_text", "content": text},
        "type": kind,
        "behaviors": [{"type": "callback", "value": value}],
    }


def _url_button(text: str, url: str, *, kind: str = "primary") -> Card:
    return {
        "tag": "button",
        "text": {"tag": "plain_text", "content": text},
        "type": kind,
        "behaviors": [{"type": "open_url", "default_url": url}],
    }


def _row(btns: list[Card]) -> Card:
    """单行按钮容器：1 个直接全宽，2 个等分并排。"""
    if len(btns) == 1:
        return btns[0]
    return {
        "tag": "column_set",
        "flex_mode": "bisect",
        "columns": [
            {"tag": "column", "width": "weighted", "weight": 1, "elements": [b]}
            for b in btns
        ],
    }


def _button_rows(
    items: Iterable[tuple[str, dict[str, Any], bool]],
    per_row: int = 2,
) -> list[Card]:
    """把按钮排成移动端友好的行（上限 2 列；1 个时直接全宽）。"""
    cols = max(1, min(2, int(per_row)))
    built = [
        _button(label, value=value, kind="primary" if active else "default")
        for label, value, active in items
    ]
    rows: list[Card] = []
    for i in range(0, len(built), cols):
        rows.append(_row(built[i : i + cols]))
    return rows


def _action_stack(
    primary: Card | None = None,
    secondary: list[Card] | None = None,
) -> list[Card]:
    """移动端标准动作区：主操作全宽置顶 + 最多 2 个次操作等分在下方。"""
    out: list[Card] = []
    if primary is not None:
        out.append(primary)
    sec = list(secondary or [])
    for i in range(0, len(sec), 2):
        out.append(_row(sec[i : i + 2]))
    return out


def _act_url(
    public_url: str,
    project: str,
    activity: str,
    *,
    login_token: str = "",
) -> str:
    base = public_url.rstrip("/")
    query = f"?feishu_login={quote(login_token, safe='')}" if login_token else ""
    return (
        f"{base}/app/{query}#/project/{quote(project, safe='')}"
        f"/activity/{quote(activity, safe='')}"
    )


def _mobile_unit_url(
    public_url: str,
    unit_id: str,
    *,
    login_token: str = "",
) -> str:
    base = public_url.rstrip("/")
    query = f"?feishu_login={quote(login_token, safe='')}" if login_token else ""
    return f"{base}/app/{query}#/m/units/{quote(str(unit_id), safe='')}"


def card(
    *,
    title: str,
    body: list[Card],
    template: str = BLUE,
    subtitle: str | None = None,
    footer: Iterable[str] = (),
    tags: Iterable[tuple[str, str]] = (),
) -> Card:
    """统一卡片壳（``schema: "2.0"``，``width_mode: "fill"``）。"""
    header: Card = {
        "title": {"tag": "plain_text", "content": title},
        "template": template,
    }
    if subtitle:
        header["subtitle"] = {"tag": "plain_text", "content": subtitle}
    tag_list = [_text_tag(t, c) for t, c in list(tags)[:2] if t]
    if tag_list:
        header["text_tag_list"] = tag_list

    elements = list(body)
    footer_lines = [line for line in footer if line]
    if footer_lines:
        elements += [_hr(), _note(footer_lines)]

    return {
        "schema": "2.0",
        "config": {"update_multi": True, "width_mode": "fill"},
        "header": header,
        "body": {"elements": elements},
    }
