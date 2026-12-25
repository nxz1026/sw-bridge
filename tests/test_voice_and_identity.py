"""语音限流重试、stderr JSON 解析与飞书按用户隔离权限测试。"""
from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from bridge.adapters.base import AdapterError
from bridge.adapters.feishu.adapter import FeishuAdapter
from bridge.adapters.feishu.client import FeishuClient
from bridge.core.actions import Catalog, build_action_handler
from bridge.core.models import ActionEvent, InboundMessage
from bridge.core.runner import build_handler
from bridge.core.sessions import SessionStore
from bridge.sw_client import SocialWorkClient, SwApiError, use_feishu_open_id


def test_feishu_client_parses_stderr_json(monkeypatch):
    class _Proc:
        returncode = 1

        async def communicate(self):
            err = json.dumps({
                "ok": False,
                "identity": "bot",
                "error": {
                    "type": "api",
                    "subtype": "rate_limit",
                    "code": 99991400,
                    "message": "request trigger frequency limit",
                },
            }).encode("utf-8")
            return b"", err

    async def _fake_exec(*cmd, **kwargs):
        return _Proc()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", _fake_exec)
    client = FeishuClient("lark-cli")
    with pytest.raises(AdapterError) as ei:
        asyncio.run(client.run("api", "POST", "/open-apis/speech_to_text/v1/speech/file_recognize"))
    assert "request trigger frequency limit" in str(ei.value)
    assert "rate_limit" in str(ei.value)


def test_transcribe_retries_on_rate_limit(monkeypatch):
    adapter = FeishuAdapter(cli_path="lark-cli")
    calls = 0

    async def _fake_run(*args):
        nonlocal calls
        calls += 1
        if calls < 3:
            raise AdapterError("request trigger frequency limit（api/rate_limit）")
        return {"recognition_text": "你好世界"}

    async def _no_sleep(_):
        return None

    monkeypatch.setattr(adapter, "run", _fake_run)
    monkeypatch.setattr(asyncio, "sleep", _no_sleep)

    text = asyncio.run(adapter.transcribe(b"abc"))
    assert text == "你好世界"
    assert calls == 3


def test_transcribe_gives_friendly_error_after_retries(monkeypatch):
    adapter = FeishuAdapter(cli_path="lark-cli")

    async def _always_limit(*args):
        raise AdapterError("request trigger frequency limit（api/rate_limit）")

    async def _no_sleep(_):
        return None

    monkeypatch.setattr(adapter, "run", _always_limit)
    monkeypatch.setattr(asyncio, "sleep", _no_sleep)

    with pytest.raises(AdapterError) as ei:
        asyncio.run(adapter.transcribe(b"abc"))
    assert "99991400" in str(ei.value)


def test_sw_client_projects_excludes_shared_kb_and_forwards_open_id():
    seen_headers: list[str | None] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        seen_headers.append(request.headers.get("x-feishu-open-id"))
        oid = request.headers.get("x-feishu-open-id")
        if oid == "ou_user_a":
            return httpx.Response(200, json={
                "items": [
                    {"id": "prj_a", "name": "项目A"},
                    {"id": "prj_kb", "name": "共享参考资料"},
                ],
            })
        return httpx.Response(200, json={
            "items": [
                {"id": "prj_a", "name": "项目A"},
                {"id": "prj_b", "name": "项目B"},
                {"id": "prj_kb", "name": "共享参考资料"},
            ],
        })

    async def _run():
        transport = httpx.MockTransport(_handler)
        client = SocialWorkClient(base_url="http://127.0.0.1:8001", token="sk-sw-test", transport=transport)
        try:
            with use_feishu_open_id("ou_user_a"):
                projs_a = [p["name"] for p in await client.v7_list_projects()]
            projs_default = [p["name"] for p in await client.v7_list_projects()]
            return projs_a, projs_default
        finally:
            await client.aclose()

    projs_a, projs_default = asyncio.run(_run())
    assert projs_a == ["项目A"]
    assert projs_default == ["项目A", "项目B"]
    assert seen_headers == ["ou_user_a", None]


def test_catalog_and_handlers_isolate_by_user_and_prompt_bind(tmp_path):
    class _FakeClient:
        async def v7_list_projects(self):
            from bridge.sw_client import FEISHU_OPEN_ID

            oid = FEISHU_OPEN_ID.get()
            if oid == "ou_unbound":
                raise SwApiError("FORBIDDEN", "该飞书账号尚未绑定工作台用户", status_code=403)
            if oid == "ou_alice":
                return [{"id": "p_a", "name": "A社区项目"}]
            return [{"id": "p_a", "name": "A社区项目"}, {"id": "p_b", "name": "B社区项目"}]

        async def v7_list_units(self, project_id: str):
            return [{"id": f"u_{project_id}", "seq_no": 1, "title": f"{project_id}-活动1"}]

        async def create_feishu_bind_token(self, open_id: str) -> str:
            return f"tok_{open_id}"

    sessions = SessionStore(tmp_path / "sessions.json")
    catalog = Catalog(_FakeClient())
    on_action = build_action_handler(
        sessions=sessions, catalog=catalog, pass_user_identity=True
    )
    on_msg = build_handler(
        sessions=sessions, ocr=None, uploader=None, catalog=catalog, pass_user_identity=True
    )

    # Alice only sees A社区项目
    reply_alice = asyncio.run(on_msg(InboundMessage(
        adapter="feishu", chat_id="c1", chat_type="p2p",
        sender_id="ou_alice", message_id="m1", text="选择",
    )))
    assert reply_alice is not None
    assert "A社区项目" in json.dumps(reply_alice.card, ensure_ascii=False)
    assert "B社区项目" not in json.dumps(reply_alice.card, ensure_ascii=False)

    # Bob sees both
    reply_bob = asyncio.run(on_msg(InboundMessage(
        adapter="feishu", chat_id="c2", chat_type="p2p",
        sender_id="ou_bob", message_id="m2", text="选择",
    )))
    assert reply_bob is not None
    assert "B社区项目" in json.dumps(reply_bob.card, ensure_ascii=False)

    # Unbound user gets bind prompt card on action
    reply_unbound = asyncio.run(on_action(ActionEvent(
        adapter="feishu", chat_id="c3", operator_id="ou_unbound",
        message_id="m3", act="menu",
    )))
    assert reply_unbound is not None
    card_json = json.dumps(reply_unbound.card, ensure_ascii=False)
    assert "请先绑定账号" in card_json
    from urllib.parse import unquote; assert "https://shegong.me/app/?feishu_bind=tok_ou_unbound#/settings" in unquote(card_json)
