"""聊天指令解析与回执渲染。

支持（不区分大小写，冒号可省，半角/全角冒号都行）::

    项目 X / 項目 X / project X / 项目：X
    活动 Y / activity Y
    状态 / status
    帮助 / help / ? / ？
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal

from .sessions import Session

CommandKind = Literal["set_project", "set_activity", "status", "help", "menu"]

_ALIASES: dict[str, CommandKind] = {
    "项目": "set_project",
    "項目": "set_project",
    "project": "set_project",
    "活动": "set_activity",
    "activity": "set_activity",
    "状态": "status",
    "status": "status",
    "选择": "menu",
    "選择": "menu",
    "menu": "menu",
    "帮助": "help",
    "help": "help",
    "?": "help",
    "？": "help",
}

# 关键字后面必须跟冒号或空白，避免把「项目管理」当成指令
_HEAD = re.compile(
    r"^(?P<kw>[^\s:：]+)(?:\s*(?P<colon>[:：])\s*|\s+)(?P<rest>.*)$"
)
_BARE = re.compile(r"^(?P<kw>\S+)$")


@dataclass
class Command:
    kind: CommandKind
    value: str | None = None


def parse(text: str) -> Command | None:
    """解析一条指令；认不出返回 ``None``。"""
    content = (text or "").strip()
    if not content:
        return None

    match = _HEAD.match(content)
    if match:
        kind = _ALIASES.get(match.group("kw").lower())
        if kind is None:
            return None
        rest = match.group("rest").strip()
    else:
        match = _BARE.match(content)
        if match is None:
            return None
        kind = _ALIASES.get(match.group("kw").lower())
        if kind is None:
            return None
        rest = ""

    if kind in ("set_project", "set_activity"):
        return Command(kind, rest) if rest else None
    return Command(kind)


def render_help() -> str:
    return (
        "可用指令：\n"
        "  项目 <名称>   切换当前项目\n"
        "  活动 <名称>   切换当前活动\n"
        "  状态          查看当前项目/活动\n"
        "  帮助          显示本说明\n"
        "也可以直接发图片（OCR 识别后改名入库）或文档（按扩展名入库）。"
    )


def render_status(session: Session) -> str:
    project = session.project or "未选择"
    activity = session.activity or "未选择"
    return f"项目：{project}\n活动：{activity}"
