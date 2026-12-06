"""飞书机器人单元测试（不触网、不调 lark-cli）。"""

from __future__ import annotations

import asyncio
import functools
import json
from pathlib import Path

import pytest

from bridge.feishu_bot import (
    FeishuSwBot,
    LarkCli,
    date_of,
    parse_file,
    parse_image_key,
)


def run_async(fn):
    """本仓库没装 pytest-asyncio，用同步包装跑协程测试（与现有测试一致）。"""

    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        return asyncio.run(fn(*args, **kwargs))

    return wrapper


class FakeCli:
    """记录调用，按预设返回。"""

    def __init__(self, messages_by_chat=None, files=None):
        self.messages_by_chat = messages_by_chat or {}
        self.files = files or {}
        self.replies: list[tuple[str, str]] = []
        self.downloads: list[tuple[str, str, str]] = []
        self.list_calls: list[str] = []

    async def list_messages(self, chat_id, *, page_size=20, order="desc"):
        self.list_calls.append(chat_id)
        return list(self.messages_by_chat.get(chat_id, []))

    async def download(self, message_id, file_key, kind, dest):
        payload = self.files.get(file_key, b"")
        Path(dest).write_bytes(payload)
        self.downloads.append((message_id, file_key, kind))
        return dest

    async def reply(self, message_id, text):
        self.replies.append((message_id, text))


class FakeSw:
    def __init__(self):
        self.photo_calls: list[dict] = []
        self.activity_calls: list[tuple] = []
        self.project_calls: list[tuple] = []

    async def upload_photos(self, *, project, activity, files, shot_date, scene=None, note=None, allow_duplicate=False, compress=True):
        names = [Path(f).name for f in files]
        self.photo_calls.append({"project": project, "activity": activity, "files": names, "shot_date": shot_date})
        return {"ok": True, "saved": len(files), "skipped": 0, "paths": names}

    async def upload_activity_file(self, project, activity, path):
        self.activity_calls.append((project, activity, Path(path).name))
        return {"ok": True}

    async def upload_project_file(self, project, path):
        self.project_calls.append((project, Path(path).name))
        return {"ok": True}


class FakeOcr:
    def __init__(self, text=""):
        self.text = text

    def recognize_text(self, data):
        return self.text


def make_bot(tmp_path, cli, sw, ocr_text="", chats=("oc_1",), project="P", activity="A"):
    bot = FeishuSwBot(
        cli,
        sw,
        chats=chats,
        state_path=tmp_path / "state.json",
        default_project=project,
        default_activity=activity,
        ocr=FakeOcr(ocr_text),
    )
    return bot


def msg(pos, msg_type="image", content="", sender="user", message_id=None, create_time="2026-12-03 10:00"):
    return {
        "chat_id": "oc_1",
        "message_id": message_id or f"om_{pos}",
        "message_position": str(pos),
        "msg_type": msg_type,
        "content": content,
        "create_time": create_time,
        "deleted": False,
        "sender": {"sender_type": sender},
    }


# ── 解析 ──────────────────────────────────────────────
def test_parse_image_key():
    assert parse_image_key("[Image: img_v3_02184_e153]") == "img_v3_02184_e153"
    assert parse_image_key("[图片: img_v3_abc]") == "img_v3_abc"
    assert parse_image_key("没有图片") is None


def test_parse_file():
    assert parse_file('<file key="file_v3_001_ab" name="家访.pdf"/>') == ("file_v3_001_ab", "家访.pdf")
    assert parse_file('<file key="file_v3_001_ab" name=""/>') == ("file_v3_001_ab", "未命名文件")
    assert parse_file("x") is None


def test_date_of():
    assert date_of("2026-12-03 10:00") == "2026-12-03"
    assert len(date_of("")) == 10


# ── 轮询 ──────────────────────────────────────────────
@run_async
async def test_image_uploaded_with_ocr_name(tmp_path):
    cli = FakeCli(
        {"oc_1": [msg(10, content="[Image: img_v3_x]")]},
        files={"img_v3_x": b"fake-image"},
    )
    sw = FakeSw()
    bot = make_bot(tmp_path, cli, sw, ocr_text="家访记录 张三")

    assert await bot.poll_once() == 1
    assert cli.downloads == [("om_10", "img_v3_x", "image")]
    call = sw.photo_calls[0]
    assert call["project"] == "P" and call["activity"] == "A"
    assert call["shot_date"] == "2026-12-03"
    assert call["files"][0] == "2026-12-03_家访记录 张三.jpg"
    assert "已入库" in cli.replies[0][1]


@run_async
async def test_second_poll_is_idempotent(tmp_path):
    cli = FakeCli({"oc_1": [msg(10, content="[Image: img_v3_x]")]}, files={"img_v3_x": b"x"})
    sw = FakeSw()
    bot = make_bot(tmp_path, cli, sw)

    assert await bot.poll_once() == 1
    assert await bot.poll_once() == 0
    assert len(sw.photo_calls) == 1


@run_async
async def test_position_advances_and_persists(tmp_path):
    cli = FakeCli({"oc_1": [msg(10, content="[Image: img_v3_x]")]}, files={"img_v3_x": b"x"})
    bot = make_bot(tmp_path, cli, FakeSw())
    await bot.poll_once()

    saved = json.loads((tmp_path / "state.json").read_text("utf-8"))
    assert saved["chats"]["oc_1"] == 10

    # 新实例读回状态，不会重复处理
    cli2 = FakeCli({"oc_1": [msg(10, content="[Image: img_v3_x]")]}, files={"img_v3_x": b"x"})
    bot2 = make_bot(tmp_path, cli2, FakeSw())
    assert await bot2.poll_once() == 0


@run_async
async def test_bot_own_messages_skipped(tmp_path):
    cli = FakeCli({"oc_1": [msg(11, msg_type="text", content="机器人自己的话", sender="app")]})
    bot = make_bot(tmp_path, cli, FakeSw())
    assert await bot.poll_once() == 0
    assert cli.replies == []


@run_async
async def test_image_without_context_is_refused(tmp_path):
    cli = FakeCli({"oc_1": [msg(10, content="[Image: img_v3_x]")]}, files={"img_v3_x": b"x"})
    sw = FakeSw()
    bot = make_bot(tmp_path, cli, sw, project="", activity="")
    await bot.poll_once()
    assert sw.photo_calls == []
    assert "还没选好归属" in cli.replies[0][1]


@run_async
async def test_file_goes_to_activity_when_set(tmp_path):
    cli = FakeCli(
        {"oc_1": [msg(12, msg_type="file", content='<file key="file_v3_a" name="报告.pdf"/>')]},
        files={"file_v3_a": b"pdf"},
    )
    sw = FakeSw()
    bot = make_bot(tmp_path, cli, sw)
    await bot.poll_once()
    assert sw.activity_calls == [("P", "A", "报告.pdf")]
    assert sw.project_calls == []


@run_async
async def test_file_without_activity_goes_to_project_root(tmp_path):
    cli = FakeCli(
        {"oc_1": [msg(13, msg_type="file", content='<file key="file_v3_a" name="报告.pdf"/>')]},
        files={"file_v3_a": b"pdf"},
    )
    sw = FakeSw()
    bot = make_bot(tmp_path, cli, sw, activity="")
    await bot.poll_once()
    assert sw.project_calls == [("P", "报告.pdf")]
    assert sw.activity_calls == []


@run_async
async def test_unsupported_file_extension_refused(tmp_path):
    cli = FakeCli(
        {"oc_1": [msg(14, msg_type="file", content='<file key="file_v3_a" name="x.exe"/>')]}
    )
    sw = FakeSw()
    bot = make_bot(tmp_path, cli, sw)
    await bot.poll_once()
    assert sw.activity_calls == [] and sw.project_calls == []
    assert "暂不处理" in cli.replies[0][1]


# ── 文字指令 ──────────────────────────────────────────
@run_async
async def test_text_commands_switch_context(tmp_path):
    cli = FakeCli(
        {
            "oc_1": [
                msg(20, msg_type="text", content="项目 惠民社区保障资金项目"),
                msg(21, msg_type="text", content="活动 01-走访调研-第一期"),
                msg(22, msg_type="text", content="状态"),
            ]
        }
    )
    bot = make_bot(tmp_path, cli, FakeSw(), project="", activity="")
    await bot.poll_once()

    sess = bot.sessions["oc_1"]
    assert sess.project == "惠民社区保障资金项目"
    assert sess.activity == "01-走访调研-第一期"
    assert "01-走访调研-第一期" in cli.replies[2][1]


@run_async
async def test_help_text(tmp_path):
    cli = FakeCli({"oc_1": [msg(30, msg_type="text", content="帮助")]})
    bot = make_bot(tmp_path, cli, FakeSw())
    await bot.poll_once()
    assert "用法" in cli.replies[0][1]


# ── lark-cli 封装 ─────────────────────────────────────
@run_async
async def test_larkcli_missing_binary_raises():
    cli = LarkCli(cli="/nonexistent/lark-cli")
    with pytest.raises(Exception) as exc:
        await cli.list_messages("oc_1")
    assert "找不到 lark-cli" in str(exc.value)
