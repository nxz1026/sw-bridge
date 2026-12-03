"""bridge.dingtalk_bot 的行为测试：不联网，API 与社工客户端全部替身。"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from dingtalk_stream import ChatbotMessage

from bridge import dingtalk_bot as bot


def make_callback(**over) -> dict:
    data = {
        "msgtype": "text",
        "text": {"content": "hi"},
        "senderStaffId": "staff-1",
        "senderNick": "张三",
        "conversationType": "1",
        "sessionWebhook": "http://127.0.0.1/fake-webhook",
        "msgId": "m1",
    }
    data.update(over)
    return data


class FakeApi:
    def __init__(self, payload: bytes = b"\x89PNG fake"):
        self.payload = payload
        self.downloads: list[str] = []
        self.group_calls: list[tuple[str, str, str]] = []

    async def download(self, code: str) -> bytes:
        self.downloads.append(code)
        return self.payload

    async def send_group_markdown(self, cid: str, title: str, text: str) -> dict:
        self.group_calls.append((cid, title, text))
        return {"processQueryKey": "q"}


class FakeSw:
    def __init__(self):
        self.photo_calls: list[dict] = []
        self.project_file_calls: list[dict] = []
        self.activity_file_calls: list[dict] = []

    async def upload_photos(self, **kw):
        self.photo_calls.append(kw)
        return {"ok": True, "saved": 1, "skipped": 0}

    async def upload_project_file(self, project, file_path):
        self.project_file_calls.append({"project": project, "path": file_path})
        return {"ok": True}

    async def upload_activity_file(self, project, activity, file_path, sub=""):
        self.activity_file_calls.append(
            {"project": project, "activity": activity, "path": file_path, "sub": sub}
        )
        return {"ok": True}


@pytest.fixture()
def env():
    api, sw = FakeApi(), FakeSw()
    handler = bot.SwBotHandler(api, sw)  # type: ignore[arg-type]
    replies: list[str] = []

    async def fake_reply(text, msg):
        replies.append(text)

    handler.reply = fake_reply  # type: ignore[method-assign]
    return handler, api, sw, replies


def run(handler, data) -> None:
    cb = type("CB", (), {"data": data})()
    asyncio.run(handler.process(cb))


def test_help_lists_commands(env):
    handler, _, _, replies = env
    run(handler, make_callback(text={"content": "帮助"}))
    assert "项目 惠民社区保障资金项目" in replies[0]
    assert "发图片" in replies[0]


def test_set_project_then_activity(env):
    handler, _, _, replies = env
    run(handler, make_callback(text={"content": "项目：惠民社区保障资金项目"}))
    assert "已切换项目" in replies[0]
    run(handler, make_callback(text={"content": "活动:01-走访调研-第一期"}))
    assert "已切换活动" in replies[1]
    run(handler, make_callback(text={"content": "状态"}))
    assert "01-走访调研-第一期" in replies[2]


def test_picture_without_context_is_rejected(env):
    handler, api, sw, replies = env
    run(handler, make_callback(msgtype="picture", content={"downloadCode": "c1"}))
    assert "还没选好归属" in replies[0]
    assert api.downloads == [] and sw.photo_calls == []


def test_picture_uploads_with_ocr_name(env, monkeypatch):
    handler, api, sw, replies = env
    run(handler, make_callback(text={"content": "项目 惠民社区保障资金项目"}))
    run(handler, make_callback(text={"content": "活动 01-走访调研-第一期"}))
    monkeypatch.setattr(handler.ocr, "recognize_text", lambda data: "家访记录")

    run(handler, make_callback(msgtype="picture", content={"downloadCode": "c1"}))
    assert api.downloads == ["c1"]
    assert len(sw.photo_calls) == 1
    call = sw.photo_calls[0]
    assert call["project"] == "惠民社区保障资金项目"
    assert call["activity"] == "01-走访调研-第一期"
    assert str(call["files"][0]).endswith("_家访记录.jpg")
    assert "已入库" in replies[-1]


def test_file_needs_project_only(env):
    handler, api, sw, replies = env
    run(handler, make_callback(text={"content": "项目 惠民社区保障资金项目"}))
    run(handler, make_callback(msgtype="file", content={"downloadCode": "d1", "fileName": "签到表.xlsx"}))
    assert len(sw.project_file_calls) == 1
    assert sw.project_file_calls[0]["project"] == "惠民社区保障资金项目"
    assert sw.activity_file_calls == []
    assert "文档已入库" in replies[-1]


def test_file_goes_to_activity_when_set(env):
    handler, api, sw, replies = env
    run(handler, make_callback(text={"content": "项目 P"}))
    run(handler, make_callback(text={"content": "活动 A"}))
    run(handler, make_callback(msgtype="file", content={"downloadCode": "d2", "fileName": "报告.pdf"}))
    assert len(sw.activity_file_calls) == 1
    assert sw.activity_file_calls[0]["activity"] == "A"
    assert sw.project_file_calls == []


def test_unsupported_file_extension(env):
    handler, api, sw, replies = env
    run(handler, make_callback(text={"content": "项目 P"}))
    run(handler, make_callback(msgtype="file", content={"downloadCode": "d3", "fileName": "x.exe"}))
    assert sw.project_file_calls == []
    assert "暂不处理" in replies[-1]


def test_unsupported_msgtype(env):
    handler, _, _, replies = env
    run(handler, make_callback(msgtype="voice", content={}))
    assert "暂不支持" in replies[0]


def test_error_is_reported_not_raised(env, monkeypatch):
    handler, api, sw, replies = env
    run(handler, make_callback(text={"content": "项目 P"}))
    run(handler, make_callback(text={"content": "活动 A"}))

    async def boom(code):
        raise bot.DingTalkError("下载炸了")

    monkeypatch.setattr(api, "download", boom)
    monkeypatch.setattr(handler.ocr, "recognize_text", lambda data: "")
    run(handler, make_callback(msgtype="picture", content={"downloadCode": "bad"}))
    assert "钉钉接口出错" in replies[-1]
