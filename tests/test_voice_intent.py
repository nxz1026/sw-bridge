"""语音多意图 LLM 分析器与语音主流程单元测试。"""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, field
from typing import Any

from bridge.core.inbox import PendingInbox
from bridge.core.models import InboundMessage, Media
from bridge.core.runner import build_handler
from bridge.core.sessions import SessionStore
from bridge.core.voice_intent import VoiceIntentAnalyzer, match_catalog_name


class _FakeLlm:
    def __init__(self, reply: str | Exception) -> None:
        self._reply = reply

    async def chat(self, messages: list[dict[str, Any]]) -> str:
        if isinstance(self._reply, Exception):
            raise self._reply
        return self._reply


class _FakeOcr:
    def recognize_text(self, image_bytes: bytes) -> str:
        return "居民活动现场"


class _FakeCatalog:
    def __init__(self, projects: list[str], acts_by_proj: dict[str, list[str]]) -> None:
        self._projects = projects
        self._acts = acts_by_proj

    async def projects(self, refresh: bool = False) -> list[str]:
        return list(self._projects)

    async def activities(self, project: str | None, refresh: bool = False) -> list[str]:
        return list(self._acts.get(project or "", []))


@dataclass
class _FakeUploader:
    notes: list[tuple[str, str, str, str]] = field(default_factory=list)
    brief_calls: list[tuple[str, str, bool]] = field(default_factory=list)
    workflows: list[tuple[str, str]] = field(default_factory=list)
    photos: list[tuple[str, str, str]] = field(default_factory=list)

    async def add_field_note(
        self, project: str, activity: str, text: str, *, source: str = "feishu_text"
    ) -> dict[str, Any]:
        self.notes.append((project, activity, text, source))
        return {"ok": True}

    async def run_brief_async(
        self, project: str, activity: str, *, with_images: bool = True
    ) -> dict[str, Any]:
        self.brief_calls.append((project, activity, with_images))
        return {"task_id": "t_1"}

    async def get_task(self, task_id: str) -> dict[str, Any]:
        return {"status": "done", "result": {"path": "简报.md"}}

    async def submit_workflow(
        self, project: str, activity: str, *, ai_precheck: bool = True
    ) -> dict[str, Any]:
        self.workflows.append((project, activity))
        return {"ok": True}

    async def upload_photos(
        self,
        project: str,
        activity: str,
        files: list[tuple[str, bytes]],
        shot_date: str = "",
    ) -> dict[str, Any]:
        for item in files:
            fname = item[0]
            self.photos.append((project, activity, fname))
        return {"ok": True, "saved": len(files), "skipped": 0, "renamed": files[0][0] if files else ""}


def test_match_catalog_name_exact_and_unique_fuzzy() -> None:
    choices = ["惠民社区保障资金项目", "花都社区激励资金项目"]
    assert match_catalog_name("惠民社区保障资金项目", choices) == "惠民社区保障资金项目"
    assert match_catalog_name("惠民", choices) == "惠民社区保障资金项目"
    assert match_catalog_name("社区", choices) is None  # 歧义，不猜
    assert match_catalog_name("不存在的项目", choices) is None


def test_voice_analyzer_constrains_hallucination_and_high_risk() -> None:
    raw = json.dumps(
        {
            "target_project": "惠民",
            "target_activity": "捏造出来的活动",
            "field_note": "今天组织 25 位长者做手工灯笼，大家反馈很开心。",
            "actions": [
                {"kind": "gen_brief", "timing": "after_photos", "payload": ""},
                {"kind": "submit_review", "timing": "immediate", "payload": ""},
                {"kind": "delete_all", "timing": "immediate", "payload": ""},
            ],
            "is_chitchat": False,
            "confidence": 0.92,
            "reason": "多意图",
        },
        ensure_ascii=False,
    )
    analyzer = VoiceIntentAnalyzer(llm_client=_FakeLlm(raw))
    plan = asyncio.run(
        analyzer.analyze(
            "我在惠民项目这边，今天25位长者做手工灯笼，等我发完照片再写简报，顺便提交督导审阅",
            known_projects=["惠民社区保障资金项目", "花都社区激励资金项目"],
            known_activities=["中秋手工灯笼活动", "防诈骗宣讲"],
        )
    )
    assert plan.target_project == "惠民社区保障资金项目"
    assert plan.target_activity is None
    assert plan.unmatched_activity == "捏造出来的活动"
    assert plan.field_note == "今天组织 25 位长者做手工灯笼，大家反馈很开心。"
    kinds = {a.kind: a for a in plan.actions}
    assert set(kinds.keys()) == {"gen_brief", "submit_review"}
    assert kinds["gen_brief"].timing == "after_photos"
    assert kinds["submit_review"].requires_confirmation is True


def test_voice_analyzer_fallback_on_llm_error() -> None:
    analyzer = VoiceIntentAnalyzer(llm_client=_FakeLlm(RuntimeError("timeout")))
    plan = asyncio.run(
        analyzer.analyze(
            "这个活动还缺什么材料",
            current_project="P1",
            current_activity="A1",
        )
    )
    assert len(plan.actions) == 1
    assert plan.actions[0].kind == "check_missing"


def test_runner_voice_first_unselected_chitchat_not_stashed(tmp_path) -> None:
    sessions = SessionStore(str(tmp_path / "sessions.json"))
    inbox = PendingInbox()
    uploader = _FakeUploader()
    chitchat_json = json.dumps(
        {
            "target_project": None,
            "target_activity": None,
            "field_note": "",
            "actions": [],
            "is_chitchat": True,
            "confidence": 0.9,
            "reason": "纯闲聊",
        }
    )
    handler = build_handler(
        sessions=sessions,
        ocr=_FakeOcr(),
        uploader=uploader,
        inbox=inbox,
        download=lambda _a, _m: b"opus-bytes",
        transcribe=lambda _a, _b: "喂喂喂测试一下麦克风",
        catalog=_FakeCatalog(["惠民项目"], {"惠民项目": ["灯笼活动"]}),
        voice_analyzer=VoiceIntentAnalyzer(llm_client=_FakeLlm(chitchat_json)),
    )
    msg = InboundMessage(
        adapter="feishu",
        chat_id="c1",
        chat_type="p2p",
        sender_id="u1",
        message_id="m1",
        media=[Media(kind="audio", key="file_1")],
    )
    reply = asyncio.run(handler(msg))
    assert reply is not None
    assert reply.data["kind"] == "voice_chitchat"
    assert inbox.pop_all("feishu", "c1") == []
    assert uploader.notes == []


def test_runner_voice_multi_intent_and_deferred_brief_after_photos(tmp_path) -> None:
    async def scenario() -> None:
        sessions = SessionStore(str(tmp_path / "sessions.json"))
        inbox = PendingInbox()
        uploader = _FakeUploader()
        notified: list[Any] = []

        async def notify(_a: str, _c: str, rep: Any) -> None:
            notified.append(rep)

        plan_json = json.dumps(
            {
                "target_project": "惠民",
                "target_activity": "灯笼",
                "field_note": "今天 20 位居民参与手工灯笼活动，气氛热烈。",
                "actions": [
                    {"kind": "gen_brief", "timing": "after_photos", "payload": ""},
                    {"kind": "submit_review", "timing": "immediate", "payload": ""},
                ],
                "is_chitchat": False,
                "confidence": 0.95,
                "reason": "切换活动+速记+发图后简报+审阅确认",
            },
            ensure_ascii=False,
        )
        handler = build_handler(
            sessions=sessions,
            ocr=_FakeOcr(),
            uploader=uploader,
            inbox=inbox,
            photo_debounce_seconds=0.02,
            notify=notify,
            download=lambda _a, _m: b"media-bytes",
            transcribe=lambda _a, _b: "我要记惠民的灯笼活动，今天20位居民参与，等我发完照片写简报，顺便提交审阅",
            catalog=_FakeCatalog(["惠民社区保障资金项目"], {"惠民社区保障资金项目": ["中秋灯笼活动"]}),
            voice_analyzer=VoiceIntentAnalyzer(llm_client=_FakeLlm(plan_json)),
        )

        # 1. 发送语音（未提前选项目/活动）
        voice_msg = InboundMessage(
            adapter="feishu",
            chat_id="c1",
            chat_type="p2p",
            sender_id="u1",
            message_id="m1",
            media=[Media(kind="audio", key="file_v1")],
        )
        reply = await handler(voice_msg)
        assert reply is not None
        assert reply.data["kind"] == "voice_plan"
        assert reply.data["project"] == "惠民社区保障资金项目"
        assert reply.data["activity"] == "中秋灯笼活动"
        assert reply.data["confirm_submit_review"] is True
        # 高风险动作绝不自动提交
        assert uploader.workflows == []
        # 速记已自动写入，简报尚未立即触发
        assert len(uploader.notes) == 1
        assert uploader.brief_calls == []

        # 2. 紧接着上传照片，防抖结束后自动触发简报
        photo_msg = InboundMessage(
            adapter="feishu",
            chat_id="c1",
            chat_type="p2p",
            sender_id="u1",
            message_id="m2",
            media=[Media(kind="image", key="img_1", name="a.jpg")],
        )
        await handler(photo_msg)
        await asyncio.sleep(0.15)
        assert len(uploader.photos) == 1
        assert uploader.brief_calls == [("惠民社区保障资金项目", "中秋灯笼活动", True)]
        assert any("简报" in n.text for n in notified)

    asyncio.run(scenario())


def test_runner_voice_asr_error_returns_friendly_card(tmp_path) -> None:
    sessions = SessionStore(str(tmp_path / "sessions.json"))

    def failing_asr(_a: str, _b: bytes) -> str:
        raise RuntimeError("rate limit")

    handler = build_handler(
        sessions=sessions,
        ocr=_FakeOcr(),
        uploader=_FakeUploader(),
        download=lambda _a, _m: b"opus-bytes",
        transcribe=failing_asr,
    )
    msg = InboundMessage(
        adapter="feishu",
        chat_id="c1",
        chat_type="p2p",
        sender_id="u1",
        message_id="m1",
        media=[Media(kind="audio", key="file_1")],
    )
    reply = asyncio.run(handler(msg))
    assert reply is not None
    assert reply.data["kind"] == "voice_asr_error"
    assert "语音识别暂时不可用" in reply.text
