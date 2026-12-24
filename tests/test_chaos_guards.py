"""小区保安混沌实测回归守卫：非数字 #id 与路径穿越会话污染。"""

from __future__ import annotations

import asyncio

from bridge.core.models import InboundMessage
from bridge.core.people_cmd import PeopleCommands
from bridge.core.runner import build_handler
from bridge.core.sessions import SessionStore


def _run(coro):
    return asyncio.run(coro)


def test_followup_non_numeric_hash_id_friendly_reply():
    class _FakeClient:
        async def people_detail(self, pid: int):
            raise AssertionError("should not call API for non-numeric id")

    pc = PeopleCommands(_FakeClient())
    msg = InboundMessage(
        adapter="feishu",
        chat_id="c1",
        chat_type="p2p",
        sender_id="ou_1",
        message_id="m1",
        text="回访 #abc 今天去了",
    )
    rep = _run(pc.try_handle(msg, None))
    assert rep is not None
    assert "纯数字" in rep.text


def test_set_project_and_activity_block_path_traversal(tmp_path):
    sessions = SessionStore(str(tmp_path / "sessions.json"))
    handler = build_handler(sessions=sessions, ocr=object(), uploader=object())

    for text in ("项目 ../../etc/passwd", "活动 ../../../secret", "项目 a\\b"):
        rep = _run(
            handler(
                InboundMessage(
                    adapter="feishu",
                    chat_id="c2",
                    chat_type="p2p",
                    sender_id="ou_1",
                    message_id="m2",
                    text=text,
                )
            )
        )
        assert rep is not None and "非法" in rep.text

    s = sessions.get("feishu", "c2")
    assert not s.project and not s.activity
