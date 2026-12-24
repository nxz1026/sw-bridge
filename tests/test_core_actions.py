"""卡片交互测试：点选项目 / 活动，离线跑。"""

from __future__ import annotations

import asyncio
import functools
import json
from pathlib import Path

from bridge.core import cards
from bridge.core.actions import Catalog, build_action_handler
from bridge.core.models import ActionEvent
from bridge.core.sessions import SessionStore

PROJECTS = ["惠民社区保障资金项目", "花都社区激励资金项目"]
ACTIVITIES = {
    "惠民社区保障资金项目": ["01-走访调研-第一期", "02-联盟成立大会-第一期"],
}


def run_async(fn):
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        return asyncio.run(fn(*args, **kwargs))

    return wrapper


class FakeSw:
    def __init__(self) -> None:
        self.activity_calls: list[str] = []

    async def projects(self) -> list[str]:
        return list(PROJECTS)

    async def activities(self, project: str) -> list[str]:
        self.activity_calls.append(project)
        return list(ACTIVITIES.get(project, []))


class MutableSw(FakeSw):
    """活动清单可变的假客户端，用来验证缓存过期/强制刷新。"""

    def __init__(self) -> None:
        super().__init__()
        self.acts = list(ACTIVITIES["惠民社区保障资金项目"])

    async def activities(self, project: str) -> list[str]:
        self.activity_calls.append(project)
        return list(self.acts)


def _handler(tmp_path: Path):
    store = SessionStore(str(tmp_path / "state.json"))
    return store, build_action_handler(sessions=store, catalog=Catalog(FakeSw()))


def _event(act: str, value: str = "", chat_id: str = "oc_1") -> ActionEvent:
    return ActionEvent(
        adapter="feishu",
        chat_id=chat_id,
        operator_id="ou_1",
        message_id="om_1",
        act=act,
        value=value,
        token="tok",
    )


@run_async
async def test_click_project_sets_it_and_clears_activity(tmp_path: Path) -> None:
    store, handler = _handler(tmp_path)
    store.set_project("feishu", "oc_1", "旧项目")
    store.set_activity("feishu", "oc_1", "旧活动")

    reply = await handler(_event("project", "惠民社区保障资金项目"))

    session = store.get("feishu", "oc_1")
    assert session.project == "惠民社区保障资金项目"
    assert not session.activity  # 换项目必须清活动
    assert reply is not None and reply.card is not None
    assert "项目已设为" in reply.text
    assert reply.card["schema"] == "2.0"


@run_async
async def test_click_activity_needs_project_first(tmp_path: Path) -> None:
    store, handler = _handler(tmp_path)

    reply = await handler(_event("activity", "01-走访调研-第一期"))

    assert reply is not None and reply.card is not None
    assert "先选项目" in json.dumps(reply.card, ensure_ascii=False)


@run_async
async def test_click_activity_sets_it(tmp_path: Path) -> None:
    store, handler = _handler(tmp_path)
    store.set_project("feishu", "oc_1", "惠民社区保障资金项目")

    reply = await handler(_event("activity", "02-联盟成立大会-第一期"))

    assert store.get("feishu", "oc_1").activity == "02-联盟成立大会-第一期"
    assert reply is not None and "活动已设为" in reply.text


@run_async
async def test_unknown_choices_are_rejected(tmp_path: Path) -> None:
    store, handler = _handler(tmp_path)

    bad_project = await handler(_event("project", "不存在的项目"))
    assert bad_project is not None
    assert "没有这个项目" in bad_project.text

    store.set_project("feishu", "oc_1", "惠民社区保障资金项目")
    bad_activity = await handler(_event("activity", "不存在的活动"))
    assert bad_activity is not None
    assert "没有这个活动" in bad_activity.text
    assert not store.get("feishu", "oc_1").activity


@run_async
async def test_unknown_action_returns_error_card(tmp_path: Path) -> None:
    _, handler = _handler(tmp_path)

    reply = await handler(_event("nonsense"))

    assert reply is not None and reply.card is not None
    assert "不认识的卡片操作" in reply.text


@run_async
async def test_menu_action_returns_selection_card(tmp_path: Path) -> None:
    _, handler = _handler(tmp_path)

    reply = await handler(_event("menu"))

    assert reply is not None and reply.card is not None
    body = json.dumps(reply.card, ensure_ascii=False)
    assert "选项目" in body and "选活动" in body


@run_async
async def test_handler_never_raises_when_listing_fails(tmp_path: Path) -> None:
    class Broken:
        async def projects(self) -> list[str]:
            raise RuntimeError("boom")

        async def activities(self, project: str) -> list[str]:
            raise RuntimeError("boom")

    store = SessionStore(str(tmp_path / "state.json"))
    handler = build_action_handler(sessions=store, catalog=Catalog(Broken()))

    reply = await handler(_event("menu"))

    assert reply is not None  # 取不到清单也要有回应


@run_async
async def test_catalog_reuses_list_within_ttl() -> None:
    sw = MutableSw()
    catalog = Catalog(sw, ttl=60)

    await catalog.activities("惠民社区保障资金项目")
    sw.acts.append("03-新活动")

    assert "03-新活动" not in await catalog.activities("惠民社区保障资金项目")
    assert len(sw.activity_calls) == 1


@run_async
async def test_catalog_list_expires_after_ttl() -> None:
    sw = MutableSw()
    catalog = Catalog(sw, ttl=0.0)

    await catalog.activities("惠民社区保障资金项目")
    sw.acts.append("03-新活动")

    assert "03-新活动" in await catalog.activities("惠民社区保障资金项目")


@run_async
async def test_refresh_action_forces_refetch(tmp_path: Path) -> None:
    sw = MutableSw()
    store = SessionStore(str(tmp_path / "state.json"))
    handler = build_action_handler(sessions=store, catalog=Catalog(sw))
    store.set_project("feishu", "oc_1", "惠民社区保障资金项目")

    await handler(_event("menu"))  # 先让清单进缓存
    sw.acts.append("03-新活动")
    reply = await handler(_event("refresh"))

    assert reply is not None and reply.card is not None
    assert "已刷新" in reply.text
    assert "03-新活动" in json.dumps(reply.card, ensure_ascii=False)


def test_selection_card_only_uses_supported_tags() -> None:
    card = cards.selection_card(
        projects=PROJECTS,
        activities=ACTIVITIES["惠民社区保障资金项目"],
        project=PROJECTS[0],
    )

    assert card["schema"] == "2.0"
    body = json.dumps(card, ensure_ascii=False)
    assert "callback" in body
    assert '"tag": "action"' not in body  # 2.0 不支持 action 容器
    assert '"tag": "select_static"' in body
    assert PROJECTS[1] in body


@run_async
async def test_shared_kb_excluded_from_catalog_and_session(tmp_path: Path) -> None:
    class _ClientWithShared:
        def __init__(self) -> None:
            self.activity_calls: list[str] = []

        async def projects(self) -> list[str]:
            return ["惠民社区保障资金项目", "共享参考资料"]

        async def activities(self, project: str) -> list[str]:
            self.activity_calls.append(project)
            return ["01-义诊"]

    cli = _ClientWithShared()
    catalog = Catalog(cli)
    assert await catalog.projects() == ["惠民社区保障资金项目"]
    assert await catalog.activities("共享参考资料") == []
    assert cli.activity_calls == []

    store = SessionStore(str(tmp_path / "sessions.json"))
    store.set_project("feishu", "oc_1", "共享参考资料")
    on_action = build_action_handler(sessions=store, catalog=catalog)
    reply = await on_action(_event("menu"))
    assert reply is not None
    assert reply.data["project"] is None
    assert cli.activity_calls == []


@run_async
async def test_continue_last_and_people_actions(tmp_path: Path) -> None:
    from bridge.core.inbox import PendingInbox, StashedItem

    class _PeopleUploader:
        def __init__(self) -> None:
            self.linked: list[tuple[int, str, str]] = []

        async def people_due(self, *, limit: int = 8) -> dict:
            return {
                "total": 1,
                "items": [{"id": 12, "name": "王建国", "category_label": "居民",
                           "address_building": "3栋502", "phone_masked": "138****5678"}],
            }

        async def people_link_activity(self, pid: int, project: str, activity_dir: str) -> dict:
            self.linked.append((pid, project, activity_dir))
            return {"ok": True}

    store = SessionStore(str(tmp_path / "sessions.json"))
    store.set_project("feishu", "oc_1", PROJECTS[0])
    store.set_activity("feishu", "oc_1", ACTIVITIES[PROJECTS[0]][0])
    inbox = PendingInbox()
    inbox.stash("feishu", "oc_1", StashedItem(kind="image", data=b"img", name="a.jpg"))
    flushed: list[tuple[str, str, int]] = []

    async def _flush(_ad, _cid, p, a, items):
        flushed.append((p, a, len(items)))

    up = _PeopleUploader()
    on_action = build_action_handler(
        sessions=store,
        catalog=Catalog(FakeSw()),
        uploader=up,
        inbox=inbox,
        flush_inbox=_flush,
    )

    r_cont = await on_action(_event("continue_last"))
    assert r_cont is not None and "已继续使用上次活动" in r_cont.text
    await asyncio.sleep(0.02)
    assert flushed == [(PROJECTS[0], ACTIVITIES[PROJECTS[0]][0], 1)]

    r_due = await on_action(_event("people_due"))
    assert r_due is not None and r_due.data["total"] == 1
    assert r_due.card is not None and "王建国" in json.dumps(r_due.card, ensure_ascii=False)

    r_link = await on_action(ActionEvent(
        adapter="feishu", chat_id="oc_1", operator_id="u1",
        message_id="m1", act="people_link_act", value="12",
    ))
    assert r_link is not None and r_link.data["kind"] == "people_linked"
    assert up.linked == [(12, PROJECTS[0], ACTIVITIES[PROJECTS[0]][0])]
