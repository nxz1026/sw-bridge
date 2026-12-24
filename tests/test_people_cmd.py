"""通讯录指令、客户端方法与 runner 路由测试。"""

from __future__ import annotations

import asyncio
import functools
import json
from typing import Any

import httpx
import pytest


def run_async(fn):
    """本仓库没装 pytest-asyncio，用同步包装跑协程测试（与现有测试一致）。"""

    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        return asyncio.run(fn(*args, **kwargs))

    return wrapper

from bridge.core.models import InboundMessage
from bridge.core.people_cmd import PeopleCommands, parse_add
from bridge.core.runner import build_handler
from bridge.core.sessions import Session, SessionStore
from bridge.sw_client import SocialWorkClient, SwApiError, _error_from_response


def _msg(
    text: str,
    *,
    sender_id: str = "ou_tester",
    chat_id: str = "oc_chat",
    adapter: str = "feishu",
    media: list[Any] | None = None,
) -> InboundMessage:
    return InboundMessage(
        adapter=adapter,
        chat_id=chat_id,
        chat_type="p2p",
        sender_id=sender_id,
        message_id="om_1",
        text=text,
        media=media or [],
    )


class _FakePeopleClient:
    def __init__(self) -> None:
        self.search_items: list[dict[str, Any]] = []
        self.detail_map: dict[int, dict[str, Any]] = {}
        self.created: list[tuple[dict[str, Any], bool]] = []
        self.notes: list[tuple[int, str, str]] = []
        self.search_error: SwApiError | None = None
        self.detail_error: SwApiError | None = None
        self.create_error: SwApiError | None = None
        self.note_error: SwApiError | None = None

    async def people_search(self, q: str, *, limit: int = 20) -> dict[str, Any]:
        if self.search_error is not None:
            raise self.search_error
        return {"total": len(self.search_items), "items": list(self.search_items[:limit])}

    async def people_detail(self, person_id: int) -> dict[str, Any]:
        if self.detail_error is not None:
            raise self.detail_error
        if person_id not in self.detail_map:
            raise SwApiError("NOT_FOUND", "没有这个人", status_code=404)
        return self.detail_map[person_id]

    async def people_create(
        self, body: dict[str, Any], *, force: bool = False
    ) -> dict[str, Any]:
        if self.create_error is not None:
            raise self.create_error
        self.created.append((body, force))
        return {"id": 99, "name": body["name"]}

    async def people_add_note(
        self, person_id: int, content: str, *, source: str = "feishu"
    ) -> dict[str, Any]:
        if self.note_error is not None:
            raise self.note_error
        self.notes.append((person_id, content, source))
        return {"id": 1, "person_id": person_id}


def _sample_person(
    pid: int = 12,
    name: str = "王建国",
    *,
    category_label: str = "居民",
    building: str = "3栋502",
    phone_masked: str = "138****5678",
    tags: list[str] | None = None,
    last_contact_at: str | None = "2026-12-20",
) -> dict[str, Any]:
    return {
        "id": pid,
        "name": name,
        "category_label": category_label,
        "address_building": building,
        "phone_masked": phone_masked,
        "tags": tags if tags is not None else ["独居老人"],
        "last_contact_at": last_contact_at,
    }


# ------------------------------------------------------------------ parse_add
def test_parse_add_full_and_aliases() -> None:
    parsed = parse_add("王建国 3栋502 独居老人 138-1234-5678")
    assert parsed == {
        "name": "王建国",
        "category": "resident",
        "address_building": "3栋502",
        "phone": "13812345678",
        "tags": ["独居老人"],
    }

    staff = parse_add("李明，工作人员，13900001111，街道干事")
    assert staff == {
        "name": "李明",
        "category": "staff",
        "phone": "13900001111",
        "tags": ["街道干事"],
    }


@pytest.mark.parametrize("raw", ["", "   ", "王", "123", "张三1", "非常非常非常长的一个名字超出十个字"])
def test_parse_add_invalid(raw: str) -> None:
    assert parse_add(raw) is None


# ------------------------------------------------------------------ search
@run_async
async def test_search_no_hit_single_hit_and_multi_hit() -> None:
    cli = _FakePeopleClient()
    cmd = PeopleCommands(cli)
    sess = Session(project="惠民社区")

    # 无结果
    r0 = await cmd.try_handle(_msg("通讯录 不存在的人"), sess)
    assert r0 is not None and "没有找到" in r0.text

    # 单条命中（含详情、最近互动、参与活动）
    p = _sample_person()
    cli.search_items = [p]
    cli.detail_map[12] = {
        **p,
        "traits": "戴眼镜",
        "next_follow_at": "2026-12-30",
        "notes": [{"noted_at": "2026-12-20", "author_name": "小李", "content": "上门问候"}],
        "activities": [{"activity_dir": "01-义诊"}],
    }
    r1 = await cmd.try_handle(_msg("查人 王建国"), sess)
    assert r1 is not None
    assert r1.card is not None and r1.card["header"]["title"]["content"] == "王建国"
    assert "王建国" in r1.text and "138****5678" in r1.text
    assert "特征：戴眼镜" in r1.text
    assert "下次跟进：2026-12-30" in r1.text
    assert "上门问候" in r1.text
    assert "参加过：01-义诊" in r1.text

    # 多条命中
    cli.search_items = [
        _sample_person(1, "张阿姨", building="1栋101"),
        _sample_person(2, "张大爷", building="2栋202"),
    ]
    r2 = await cmd.try_handle(_msg("找人 张"), sess)
    assert r2 is not None
    assert "找到 2 人" in r2.text and "#1 张阿姨" in r2.text and "#2 张大爷" in r2.text


# ------------------------------------------------------------------ note
@run_async
async def test_note_unique_by_id_ambiguous_and_errors() -> None:
    cli = _FakePeopleClient()
    cmd = PeopleCommands(cli)
    sess = Session(project="惠民社区")

    # 唯一匹配
    p = _sample_person(12, "王建国")
    cli.search_items = [p]
    r1 = await cmd.try_handle(_msg("回访 王建国 今天上门送药"), sess)
    assert r1 is not None and "已记到「王建国」#12" in r1.text
    assert cli.notes == [(12, "今天上门送药", "feishu")]

    # 按 #id
    cli.detail_map[12] = p
    r2 = await cmd.try_handle(_msg("回访 #12 电话确认血压正常"), sess)
    assert r2 is not None and "已记到「王建国」#12" in r2.text
    assert cli.notes[-1] == (12, "电话确认血压正常", "feishu")

    # 同名多人提示
    cli.search_items = [_sample_person(1, "张伟", building="1栋"), _sample_person(2, "张伟", building="2栋")]
    r3 = await cmd.try_handle(_msg("回访 张伟 问候"), sess)
    assert r3 is not None and "有 2 个，请用 #编号 指定" in r3.text
    assert "#1 张伟" in r3.text and "#2 张伟" in r3.text

    # 403/404 友好提示
    cli.search_items = [p]
    cli.note_error = SwApiError("FORBIDDEN", "当前账号只有查看权限", status_code=403)
    r4 = await cmd.try_handle(_msg("回访 王建国 测试"), sess)
    assert r4 is not None and "做不了：当前账号只有查看权限" in r4.text

    cli.note_error = None
    cli.detail_error = SwApiError("NOT_FOUND", "没有这个人", status_code=404)
    r5 = await cmd.try_handle(_msg("回访 #999 测试"), sess)
    assert r5 is not None and "做不了：没有这个人" in r5.text


# ------------------------------------------------------------------ add & pending
@run_async
async def test_add_requires_project_confirm_cancel_and_duplicate_force() -> None:
    cli = _FakePeopleClient()
    cmd = PeopleCommands(cli)

    # 无待确认事项时 确认/取消 不劫持消息
    assert await cmd.try_handle(_msg("确认"), Session(project="A")) is None
    assert await cmd.try_handle(_msg("取消"), Session(project="A")) is None

    # 未选项目拦截
    r_no_proj = await cmd.try_handle(_msg("新增人员 王建国 3栋502 13812345678"), Session())
    assert r_no_proj is not None and "先确定归属项目" in r_no_proj.text

    sess = Session(project="惠民社区")

    # 预览 + 取消
    r_prev = await cmd.try_handle(_msg("新增人员 王建国 3栋502 独居老人 13812345678"), sess)
    assert r_prev is not None and "138****5678" in r_prev.text and "惠民社区" in r_prev.text
    r_cancel = await cmd.try_handle(_msg("取消"), sess)
    assert r_cancel is not None and "已取消" in r_cancel.text
    assert cli.created == []

    # 预览 + 确认落库
    await cmd.try_handle(_msg("新增人员 赵阿姨 1栋101 13800001111"), sess)
    r_ok = await cmd.try_handle(_msg("确认"), sess)
    assert r_ok is not None and "已新增「赵阿姨」#99" in r_ok.text
    assert cli.created[-1][1] is False
    assert cli.created[-1][0]["projects"] == ["惠民社区"]

    # 409 DUPLICATE -> 强制新增
    cli.create_error = SwApiError(
        "DUPLICATE",
        "可能已有这个人",
        status_code=409,
        payload={
            "code": "DUPLICATE",
            "detail": "可能已有这个人",
            "duplicates": [_sample_person(7, "赵阿姨", building="1栋101")],
        },
    )
    await cmd.try_handle(_msg("新增人员 赵阿姨 1栋101 13800001111"), sess)
    r_dup = await cmd.try_handle(_msg("确认"), sess)
    assert r_dup is not None and "可能已经有这个人了" in r_dup.text and "强制新增" in r_dup.text

    cli.create_error = None
    r_force = await cmd.try_handle(_msg("强制新增"), sess)
    assert r_force is not None and "已新增「赵阿姨」#99" in r_force.text
    assert cli.created[-1][1] is True


@run_async
async def test_unbound_feishu_403_propagates() -> None:
    cli = _FakePeopleClient()
    cli.search_error = SwApiError("HTTP_403", "该飞书账号尚未绑定工作台用户", status_code=403)
    cmd = PeopleCommands(cli)
    with pytest.raises(SwApiError) as exc_info:
        await cmd.try_handle(_msg("查人 张阿姨"), Session(project="A"))
    assert exc_info.value.status_code == 403


# ------------------------------------------------------------------ SwClient
def test_error_from_response_parses_detail_and_code() -> None:
    resp = httpx.Response(
        409,
        json={"detail": "可能已有这个人", "code": "DUPLICATE", "duplicates": [{"id": 1}]},
    )
    err = _error_from_response(resp)
    assert err.status_code == 409
    assert err.code == "DUPLICATE"
    assert err.message == "可能已有这个人"


@run_async
async def test_sw_client_people_methods() -> None:
    calls: list[tuple[str, str, dict[str, Any]]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode()) if request.content else {}
        calls.append((request.method, str(request.url), body))
        return httpx.Response(200, json={"ok": True, "id": 12})

    transport = httpx.MockTransport(handler)
    async with SocialWorkClient(
        base_url="http://127.0.0.1:8001", token="sk-sw-test"
    ) as client:
        client._client = httpx.AsyncClient(transport=transport)
        await client.people_search("张阿姨", limit=5)
        await client.people_detail(12)
        await client.people_create({"name": "王建国"}, force=True)
        await client.people_add_note(12, "上门问候", source="feishu")

    assert calls[0][0] == "GET" and "/api/people?" in calls[0][1] and "limit=5" in calls[0][1]
    assert calls[1][0] == "GET" and calls[1][1].endswith("/api/people/12")
    assert calls[2] == ("POST", "http://127.0.0.1:8001/api/people", {"name": "王建国", "force": True})
    assert calls[3] == (
        "POST",
        "http://127.0.0.1:8001/api/people/12/notes",
        {"content": "上门问候", "source": "feishu"},
    )


# ------------------------------------------------------------------ runner E2E
@run_async
async def test_build_handler_routes_to_people_commands(tmp_path) -> None:
    cli = _FakePeopleClient()
    p = _sample_person(5, "刘大妈", building="2栋303")
    cli.search_items = [p]
    cli.detail_map[5] = p
    store = SessionStore(str(tmp_path / "sessions.json"))
    store.set_project("feishu", "oc_chat", "花都社区")

    handler = build_handler(
        sessions=store,
        ocr=object(),
        uploader=cli,
        dry_run=False,
    )
    reply = await handler(_msg("通讯录 刘大妈"))
    assert reply is not None
    assert "#5 刘大妈" in reply.text
    assert "2栋303" in reply.text
