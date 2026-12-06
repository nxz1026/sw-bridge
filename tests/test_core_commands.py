"""指令解析测试。"""

from __future__ import annotations

import pytest

from bridge.core.commands import (
    Command,
    parse,
    render_help,
    render_status,
    render_usage,
)
from bridge.core.sessions import Session


@pytest.mark.parametrize(
    ("text", "kind", "value"),
    [
        ("项目 惠民社区保障资金项目", "set_project", "惠民社区保障资金项目"),
        ("项目：惠民社区保障资金项目", "set_project", "惠民社区保障资金项目"),
        ("项目:惠民社区保障资金项目", "set_project", "惠民社区保障资金项目"),
        ("項目 惠民社区保障资金项目", "set_project", "惠民社区保障资金项目"),
        ("project 惠民社区保障资金项目", "set_project", "惠民社区保障资金项目"),
        ("PROJECT: 惠民社区保障资金项目", "set_project", "惠民社区保障资金项目"),
        ("  项目   惠民  ", "set_project", "惠民"),
        ("活动 01-走访调研-第一期", "set_activity", "01-走访调研-第一期"),
        ("活动：01-走访调研-第一期", "set_activity", "01-走访调研-第一期"),
        ("activity 01-走访调研-第一期", "set_activity", "01-走访调研-第一期"),
        ("Activity: 01-走访调研-第一期", "set_activity", "01-走访调研-第一期"),
        ("状态", "status", None),
        ("status", "status", None),
        ("STATUS", "status", None),
        ("帮助", "help", None),
        ("help", "help", None),
        ("Help", "help", None),
        ("?", "help", None),
        ("？", "help", None),
    ],
)
def test_parse_recognized_forms(text: str, kind: str, value: str | None) -> None:
    command = parse(text)

    assert command == Command(kind=kind, value=value)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "text",
    ["", "   ", "随便聊聊", "项目管理", "项目", "项目：", "活动", "unknown"],
)
def test_parse_unknown_or_empty_value_returns_none(text: str) -> None:
    assert parse(text) is None


def test_render_status_full() -> None:
    text = render_status(
        Session(project="惠民社区保障资金项目", activity="01-走访调研-第一期")
    )

    assert text == "项目：惠民社区保障资金项目\n活动：01-走访调研-第一期"


def test_render_status_missing_values() -> None:
    assert render_status(Session()) == "项目：未选择\n活动：未选择"
    assert render_status(Session(project="P")) == "项目：P\n活动：未选择"


def test_usage_aliases() -> None:
    for word in ("使用", "usage", "说明", "怎么用"):
        assert parse(word) == Command("usage")

    assert parse("随便说说") is None


def test_render_usage_is_three_steps() -> None:
    text = render_usage()

    assert "怎么用（三步）" in text
    assert "选择" in text and "OCR" in text
    assert len(text.splitlines()) <= 20


def test_render_help_lists_commands() -> None:
    text = render_help()

    for word in ("项目", "活动", "状态", "帮助"):
        assert word in text
