"""测试 sw-bridge 新增的现场速记（文字/语音）与卡片一键生成简报能力。"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

from bridge.adapters.feishu.helpers import event_to_message
from bridge.core import commands
from bridge.core.actions import Catalog, build_action_handler
from bridge.core.models import ActionEvent, InboundMessage, Media
from bridge.core.runner import build_handler
from bridge.core.sessions import SessionStore


class _FakeUploader:
    def __init__(self) -> None:
        self.notes: list[tuple[str, str, str, str]] = []
        self.brief_calls: list[tuple[str, str, bool]] = []
        self._polls = 0

    async def projects(self):
        return ["惠民社区保障资金项目"]

    async def activities(self, project: str):
        return ["11-共治行动-第一期"]

    async def add_field_note(self, project: str, activity: str, text: str, *, source: str = "feishu_text", tag: str = ""):
        self.notes.append((project, activity, text, source))
        return {"ok": True, "note": {"id": "n1", "text": text, "source": source}}

    async def run_brief_async(self, project: str, activity: str, *, with_images: bool = True, style: str = ""):
        self.brief_calls.append((project, activity, with_images))
        return {"task_id": "t_brief_01", "status": "pending"}

    async def get_task(self, task_id: str):
        self._polls += 1
        return {
            "task_id": task_id,
            "status": "done",
            "result": {
                "path": "活动/11-共治行动-第一期/简报.docx",
                "images": 11,
                "self_check": {"score": 98},
                "preview": "活动顺利开展，现场居民积极参与",
            },
        }


def test_parse_note_and_brief_commands():
    c1 = commands.parse("速记 今天来了 35 位居民")
    assert c1 is not None and c1.kind == "note" and c1.value == "今天来了 35 位居民"
    c2 = commands.parse("现场：王师傅反馈通道畅通多了")
    assert c2 is not None and c2.kind == "note" and "王师傅" in (c2.value or "")
    c3 = commands.parse("生成简报")
    assert c3 is not None and c3.kind == "gen_brief"


def test_feishu_audio_event_to_message():
    ev = {
        "event": {
            "sender": {"sender_type": "user", "sender_id": {"open_id": "ou_1"}},
            "message": {
                "chat_id": "oc_1",
                "chat_type": "p2p",
                "message_id": "om_audio_1",
                "message_type": "audio",
                "content": json.dumps({"file_key": "file_v3_audio_abc"}),
            },
        }
    }
    msg = event_to_message(ev)
    assert msg is not None
    assert len(msg.media) == 1
    assert msg.media[0].kind == "audio"
    assert msg.media[0].key == "file_v3_audio_abc"


def test_text_note_voice_note_and_brief_command(tmp_path: Path):
    sessions = SessionStore(str(tmp_path / "state.json"))
    sessions.set_project("feishu", "oc_1", "惠民社区保障资金项目")
    sessions.set_activity("feishu", "oc_1", "11-共治行动-第一期")
    up = _FakeUploader()

    async def _download(_ad, _m):
        return b"opus-audio-bytes"

    async def _transcribe(_ad, _b):
        return "语音识别出：现场实到三十六人"

    handler = build_handler(
        sessions=sessions,
        ocr=None,
        uploader=up,
        download=_download,
        transcribe=_transcribe,
    )

    async def _run():
        # 1. 文字速记
        r1 = await handler(InboundMessage("feishu", "oc_1", "p2p", "ou_1", "m1", text="速记 清理占道电瓶车 18 辆"))
        assert r1 is not None and r1.card is not None
        assert r1.card["header"]["title"]["content"] == "已记入一线现场速记"
        assert up.notes[0] == ("惠民社区保障资金项目", "11-共治行动-第一期", "清理占道电瓶车 18 辆", "feishu_text")

        # 2. 语音速记
        r2 = await handler(
            InboundMessage("feishu", "oc_1", "p2p", "ou_1", "m2", media=[Media(kind="audio", key="file_v3_1")])
        )
        assert r2 is not None and r2.card is not None
        assert up.notes[1] == ("惠民社区保障资金项目", "11-共治行动-第一期", "语音识别出：现场实到三十六人", "feishu_voice")

        # 3. 指令生成简报
        r3 = await handler(InboundMessage("feishu", "oc_1", "p2p", "ou_1", "m3", text="生成简报"))
        assert r3 is not None and r3.card is not None
        assert r3.card["header"]["title"]["content"] == "带图简报草稿已就绪"
        assert up.brief_calls == [("惠民社区保障资金项目", "11-共治行动-第一期", True)]

    asyncio.run(_run())


def test_action_generate_brief_pushes_done_card(tmp_path: Path):
    sessions = SessionStore(str(tmp_path / "state.json"))
    sessions.set_project("feishu", "oc_1", "惠民社区保障资金项目")
    sessions.set_activity("feishu", "oc_1", "11-共治行动-第一期")
    up = _FakeUploader()
    pushed = []

    async def _notify(adapter, chat_id, reply):
        pushed.append((adapter, chat_id, reply))

    on_action = build_action_handler(
        sessions=sessions,
        catalog=Catalog(up),
        uploader=up,
        notify=_notify,
    )

    async def _run():
        ev = ActionEvent("feishu", "oc_1", "ou_1", "om_card", act="generate_brief")
        reply = await on_action(ev)
        assert reply is not None and reply.data["task_id"] == "t_brief_01"
        assert reply.card["header"]["title"]["content"] == "正在生成简报草稿…"
        await asyncio.sleep(0.05)
        assert len(pushed) == 1
        assert pushed[0][2].card["header"]["title"]["content"] == "带图简报草稿已就绪"

    asyncio.run(_run())
