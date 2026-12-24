"""飞书引导、状态、选择与提示类卡片。"""

from __future__ import annotations

from typing import Any, Iterable
from urllib.parse import quote

from .card_ui import (
    BLUE,
    Card,
    GREEN,
    ORANGE,
    RED,
    _action_stack,
    _button,
    _button_rows,
    _collapsible,
    _ctx,
    _hr,
    _kv,
    _md,
    _note,
    _row,
    _url_button,
    card,
)

def quick_help_card(
    *,
    project: str | None = None,
    activity: str | None = None,
) -> Card:
    """未命中意图时的极简上手卡（一屏看懂，两个短按钮绝不截断）。"""
    body: list[Card] = []
    if project and activity:
        body.append(_ctx(project, activity))
    body.append(
        _md(
            "· **发素材**：照片、语音、文档直接发\n"
            "· **查进度**：直接问「还缺什么」\n"
            "· **查人员**：发「查人 张三」"
        )
    )
    body += _action_stack(
        primary=_button("选活动", value={"act": "menu", "name": ""}, kind="primary"),
        secondary=[
            _button("查缺件", value={"act": "check_missing", "name": ""}),
            _button("待跟进", value={"act": "people_due", "name": ""}),
        ],
    )
    return card(
        title="社工助理",
        body=body,
        template=BLUE,
        tags=[("3 秒上手", BLUE)],
    )


def usage_card(text: str) -> Card:
    """上手说明卡。"""
    return card(
        title="怎么用",
        body=[
            _md(text),
            _button("选活动", value={"act": "menu", "name": ""}, kind="primary"),
        ],
        template=GREEN,
    )


def help_card() -> Card:
    """指令速查卡（短句分组，手机端易扫读）。"""
    body: list[Card] = [
        _md(
            "**活动**　`选择` · `状态` · `速记 内容` · `简报`\n"
            "**人员**　`查人 词` · `回访 人 内容` · `新增人员 信息`"
        ),
        _note(["直接发照片/语音/文档会自动归档"]),
        _button("选活动", value={"act": "menu", "name": ""}, kind="primary"),
    ]
    return card(title="指令速查", body=body, template=BLUE)


def status_card(
    *,
    project: str | None,
    activity: str | None,
    pending: str | None = None,
    footer: Iterable[str] = (),
) -> Card:
    """当前归属状态卡。"""
    ready = bool(project and activity)
    body: list[Card] = [
        _kv([("项目", project or "未选择"), ("活动", activity or "未选择")]),
    ]
    if ready:
        body.append(_md("<font color='grey'>直接发照片、语音或文档即可入库</font>"))
    else:
        body.append(_md("**还没选全**，先点下方按钮选活动。"))
    if pending:
        body.append(_md(pending))

    if ready:
        body += _action_stack(
            primary=_button("生成简报", value={"act": "generate_brief", "name": ""}, kind="primary"),
            secondary=[
                _button("查缺件", value={"act": "check_missing", "name": ""}),
                _button("换活动", value={"act": "menu", "name": ""}),
            ],
        )
    else:
        body.append(_button("选活动", value={"act": "menu", "name": ""}, kind="primary"))

    return card(
        title="当前归属",
        body=body,
        template=GREEN if ready else ORANGE,
        tags=[("采集中", GREEN)] if ready else [("待选活动", ORANGE)],
        footer=footer,
    )


def selection_card(
    *,
    projects: Iterable[str] = (),
    activities: Iterable[str] = (),
    project: str | None = None,
    activity: str | None = None,
    hint: str | None = None,
    show_public_kb: bool = False,
    show_continue_last: bool = False,
) -> Card:
    """选项目与活动卡。

    项目名称通常 8–12 字，**单列全宽**避免手机端截断；活动走原生下拉。
    """
    project_list = [p for p in projects if p]
    activity_list = [a for a in activities if a]
    ready = bool(project and activity)

    elements: list[Card] = []
    if hint:
        elements.append(_md(hint))
    if show_continue_last and project and activity:
        elements.append(_note([f"上次：{project} · {activity}"]))
        elements.append(_button("继续上次", value={"act": "continue_last", "name": ""}, kind="primary"))
        elements.append(_hr())
    if project or activity:
        elements.append(_ctx(project, activity))

    elements.append(_md("**① 选项目**"))
    if project_list:
        buttons = [
            (name, {"act": "project", "name": name}, name == project)
            for name in project_list
        ]
        # 项目名较长：单列全宽，手机端绝不截断
        elements += _button_rows(buttons, per_row=1)
    else:
        elements.append(_note(["没有可用项目"]))

    elements.append(_md("**② 选活动**"))
    if not project:
        elements.append(_note(["先在上方点选项目"]))
    elif activity_list:
        elements.append(
            {
                "tag": "select_static",
                "placeholder": {"tag": "plain_text", "content": activity or "点此选择活动"},
                "options": [
                    {"text": {"tag": "plain_text", "content": name}, "value": name}
                    for name in activity_list
                ],
                "behaviors": [{"type": "callback", "value": {"act": "activity"}}],
            }
        )
    else:
        elements.append(_note(["该项目下暂无活动目录"]))

    if ready:
        elements.append(_hr())
        elements += _action_stack(
            primary=_button("生成简报", value={"act": "generate_brief", "name": ""}, kind="primary"),
            secondary=[
                _button("查缺件", value={"act": "check_missing", "name": ""}),
                _button("提交审阅", value={"act": "submit_review", "name": ""}),
            ],
        )

    if show_public_kb:
        elements.append(
            _button("存知识库", value={"act": "ingest_public_kb", "name": ""}, kind="default")
        )

    elements.append(
        _collapsible(
            "更多操作",
            [
                _row([
                    _button("刷新清单", value={"act": "refresh", "name": ""}),
                    _url_button(
                        "绑定账号",
                        "https://shegong.me/app/#/settings/credentials",
                        kind="default",
                    ),
                ]),
            ],
            expanded=False,
        )
    )

    return card(
        title="选项目与活动",
        body=elements,
        template=GREEN if ready else BLUE,
        tags=[("采集中", GREEN)] if ready else [("待选活动", ORANGE)],
    )


def answer_card(
    *,
    title: str,
    text: str,
    footer: Iterable[str] = ("可直接追问进度、缺项或活动详情",),
    template: str = BLUE,
) -> Card:
    """问答卡片。"""
    return card(
        title=title,
        body=[
            _md(text.strip() or "（空回答）"),
            _button("换活动", value={"act": "menu", "name": ""}, kind="default"),
        ],
        template=template,
        footer=footer,
    )


def bind_prompt_card(
    *,
    public_url: str = "https://shegong.me",
    bind_token: str = "",
) -> Card:
    """未绑定飞书账号引导卡。"""
    base = f"{public_url.rstrip('/')}/app/"
    if bind_token:
        url = f"{base}?feishu_bind={quote(bind_token, safe='')}#/settings/credentials"
    else:
        url = f"{base}#/settings/credentials"
    return card(
        title="请先绑定账号",
        body=[
            _md("绑定后按个人权限操作。"),
            _url_button("去绑定", url, kind="primary"),
        ],
        template=ORANGE,
        tags=[("待绑定", ORANGE)],
        footer=["登录后自动完成绑定"],
    )


def problem_card(
    *,
    title: str,
    message: str,
    hint: str | None = None,
    show_menu: bool = False,
) -> Card:
    """需要用户动作的提示卡；``show_menu=True`` 时直接附「选活动」按钮，不留死胡同。"""
    body: list[Card] = [_md(message)]
    if hint:
        body.append(_note([hint]))
    if show_menu:
        body.append(_button("选活动", value={"act": "menu", "name": ""}, kind="primary"))
    return card(title=title, body=body, template=ORANGE)


def error_card(*, title: str = "处理失败", message: str) -> Card:
    return card(
        title=title,
        body=[
            _md(f"```\n{message}\n```"),
            _note(["把这条发给维护者排查"]),
        ],
        template=RED,
    )
