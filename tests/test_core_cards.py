"""精简卡片 2.0 构造器与 Copilot 统一转发测试。"""
from __future__ import annotations

import asyncio
from urllib.parse import unquote

from bridge.core import cards
from bridge.core.models import InboundMessage, Media
from bridge.core.runner import build_handler
from bridge.core.sessions import SessionStore


def _check_card(c: dict) -> None:
    assert c["schema"] == "2.0"
    assert c["config"]["width_mode"] == "fill"
    assert c["header"]["title"]["content"]
    assert isinstance(c["body"]["elements"], list)


def test_core_cards_schema():
    _check_card(cards.status_card(project=None, activity=None))
    _check_card(cards.status_card(project="A社区", activity="重阳"))
    _check_card(cards.selection_card(projects=["A社区"], activities=["重阳"], project="A社区", activity="重阳"))
    _check_card(cards.upload_card(ok=True, media_kind="image", file_name="a.jpg", project="A社区", activity="重阳"))
    _check_card(cards.upload_card(ok=False, media_kind="file", file_name="b.pdf", error="失败"))
    _check_card(cards.batch_photo_card(project="A社区", activity="重阳", saved=3, skipped=1, failed=0, notes=1))
    _check_card(cards.brief_card(project="A社区", activity="重阳", result={"generated": [{"deliverable_key": "brief"}]}, unit_id="unt_1"))
    _check_card(cards.answer_card(title="AI 回复", text="你好"))
    _check_card(cards.problem_card(title="先选活动", message="请先选择", show_menu=True))
    _check_card(cards.error_card(message="boom"))
    _check_card(cards.missing_card(project="A社区", activity="重阳", check_result={"items": [{"name": "签到表", "present": False}]}))
    _check_card(cards.people_list_card(items=[{"name": "张三", "community": "A社区", "next_follow_at": "2026-12-30"}]))
    bp = cards.bind_prompt_card(bind_token="tok_abc")
    _check_card(bp)
    assert "feishu_bind=tok_abc" in unquote(str(bp))


def test_text_and_voice_forward_to_copilot(tmp_path):
    calls = []

    class FakeUploader:
        async def copilot_chat(self, message, *, session_id=None, active_project=None, active_activity=None):
            calls.append((message, session_id, active_project, active_activity))
            return {
                "session_id": "sess-1",
                "reply": f"已收到：{message}",
                "active_project": "A社区",
                "active_activity": "11-重阳",
            }

    sessions = SessionStore(str(tmp_path / "s.json"))
    handler = build_handler(
        sessions=sessions,
        ocr=lambda _b: "",
        uploader=FakeUploader(),
        download=lambda _a, _m: b"ogg",
        transcribe=lambda _a, _b: "帮我生成重阳活动计划书",
    )

    r1 = asyncio.run(handler(InboundMessage(adapter="feishu", chat_id="c1", chat_type="p2p", sender_id="u1", message_id="m1", text="查一下A社区缺哪些材料")))
    assert r1 is not None and "已收到：查一下A社区缺哪些材料" in r1.text
    assert calls[0] == ("查一下A社区缺哪些材料", None, None, None)

    r2 = asyncio.run(
        handler(
            InboundMessage(
                adapter="feishu",
                chat_id="c1",
                chat_type="p2p",
                sender_id="u1",
                message_id="m2",
                media=[Media(kind="audio", key="a1", name="v.ogg")],
            )
        )
    )
    assert r2 is not None and "帮我生成重阳活动计划书" in r2.text
    assert calls[1] == ("帮我生成重阳活动计划书", "sess-1", "A社区", "11-重阳")


def test_feishu_in_app_url_uses_web_app_open_when_app_id_configured(monkeypatch):
    from bridge.config import load
    from bridge.core import card_ui

    target = "https://shegong.me/app/?feishu_login=t1#/m/units/unt_123"
    monkeypatch.delenv("FEISHU_APP_ID", raising=False)
    card_ui.set_feishu_app_id("")
    try:
        # 未配置时回退 web_url/open
        fb = card_ui.feishu_in_app_url(target)
        assert fb.startswith("https://applink.feishu.cn/client/web_url/open?mode=appCenter&url=")
        assert unquote(fb.split("url=", 1)[1]) == target

        # 显式传入 app_id 走 web_app/open
        direct = card_ui.feishu_in_app_url(target, app_id="cli_test123")
        assert direct.startswith("https://applink.feishu.cn/client/web_app/open?appId=cli_test123&mode=appCenter&lk_target_url=")
        assert unquote(direct.split("lk_target_url=", 1)[1]) == target

        # 全局 set_feishu_app_id 生效
        card_ui.set_feishu_app_id("cli_global999")
        glob = card_ui.feishu_in_app_url(target)
        assert "web_app/open?appId=cli_global999&" in glob
        assert unquote(glob.split("lk_target_url=", 1)[1]) == target

        # FEISHU_APP_ID 环境变量覆盖 config
        monkeypatch.setenv("FEISHU_APP_ID", "cli_env888")
        cfg = load(path="/nonexistent-bridge.toml")
        assert cfg.feishu.app_id == "cli_env888"
    finally:
        card_ui.set_feishu_app_id("")
