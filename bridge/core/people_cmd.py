"""通讯录指令：在聊天里查人、记互动、速录新人。

指令词刻意避开已有指令（"记录""速记""项目""活动"…），不会劫持普通对话：

    通讯录 张阿姨 / 查人 张阿姨 / 找人 3栋502 / 谁是 5678      查人
    回访 王建国 今天上门，血压药快吃完了                          记一条互动（同名多人用 #编号）
    回访 #12 电话问候                                           同上，按编号
    新增人员 王建国 3栋502 独居老人 13812345678                  速录（先出确认，回「确认」才入库）
    确认 / 取消 / 强制新增                                        只在有待确认事项时才响应

权限、数据范围、电话脱敏全部由服务端按"绑定飞书账号对应的工作台用户"裁剪；
这里不做任何权限判断，也永远拿不到完整电话。
"""

from __future__ import annotations

import logging
import re
import time
from dataclasses import dataclass, field
from typing import Any

from ..sw_client import SwApiError
from . import cards
from .models import InboundMessage, Reply

logger = logging.getLogger(__name__)

PENDING_TTL_SECONDS = 300
MAX_LIST = 6

_SEARCH = re.compile(r"^(?:通讯录|查人|找人|联系人|谁是)\s*[:：\s]\s*(?P<q>.+)$")
_NOTE = re.compile(r"^(?:回访|互动|人员记录|联系记录)\s*[:：\s]\s*(?P<ref>#\d+|\S+)\s+(?P<text>.+)$", re.S)
_ADD = re.compile(r"^(?:新增人员|录入人员|加人)\s*[:：\s]\s*(?P<body>.+)$")
_CONFIRM = {"确认", "确定", "保存", "ok", "OK", "好"}
_CANCEL = {"取消", "放弃", "算了"}
_FORCE = {"强制新增"}

_CATEGORY_WORDS = {
    "居民": "resident", "工作人员": "staff", "志愿者": "volunteer", "合作单位": "partner",
}
_PHONE = re.compile(r"^\+?\d[\d\-]{4,18}\d$")
_BUILDING = re.compile(r"^(?:\d+|[一二三四五六七八九十]+)(?:栋|幢|号楼|楼|单元|室|号)|^\d+[-－]\d+$")


@dataclass
class Pending:
    body: dict[str, Any]
    expires: float
    duplicate: bool = False        # 已经被服务端提示过疑似重复
    project: str = ""


@dataclass
class PeopleCommands:
    client: Any
    ttl: int = PENDING_TTL_SECONDS
    _pending: dict[tuple[str, str, str], Pending] = field(default_factory=dict)

    # ---------------------------------------------------------------- 入口
    async def try_handle(self, msg: InboundMessage, session: Any) -> Reply | None:
        text = (msg.text or "").strip()
        if not text or msg.media:
            return None
        key = (msg.adapter, msg.chat_id, msg.sender_id)
        self._gc()

        if text in _CONFIRM | _CANCEL | _FORCE:
            pending = self._pending.get(key)
            if pending is None:
                return None                      # 没有待确认事项：交给别的处理器
            if text in _CANCEL:
                self._pending.pop(key, None)
                return Reply("已取消，没有保存。")
            if text in _FORCE and not pending.duplicate:
                return Reply("没有提示重复，直接回「确认」即可。")
            return await self._commit(key, pending, force=text in _FORCE)

        m = _SEARCH.match(text)
        if m:
            can_link = bool(getattr(session, "project", None) and getattr(session, "activity", None))
            return await self._search(m.group("q").strip(), can_link=can_link)
        m = _NOTE.match(text)
        if m:
            return await self._note(m.group("ref"), m.group("text").strip())
        m = _ADD.match(text)
        if m:
            return self._prepare_add(key, m.group("body"), getattr(session, "project", None))
        return None

    def _gc(self) -> None:
        now = time.time()
        for k in [k for k, v in self._pending.items() if v.expires < now]:
            self._pending.pop(k, None)

    # ---------------------------------------------------------------- 查人
    async def _search(self, q: str, *, can_link: bool = False) -> Reply:
        try:
            r = await self.client.people_search(q, limit=MAX_LIST + 1)
        except SwApiError as exc:
            return _api_error_reply(exc)
        items = r.get("items") or []
        if not items:
            return Reply(f"通讯录里没有找到「{q}」。可以发「新增人员 姓名 楼栋 电话」录入。")
        if len(items) == 1:
            text, detail = await self._detail_bundle(items[0])
            return Reply(text, card=cards.person_card(detail, can_link=can_link))
        total = int(r.get("total", len(items)))
        lines = [f"找到 {total} 人（只显示前 {MAX_LIST} 个）："]
        lines += [format_line(p) for p in items[:MAX_LIST]]
        lines.append("发「通讯录 姓名 楼栋」缩小范围，或用 #编号 回访。")
        return Reply(
            "\n".join(lines),
            card=cards.people_list_card(
                title="搜索结果",
                items=items[:MAX_LIST],
                total=total,
                hint="发「通讯录 姓名 楼栋」缩小范围，或用 #编号 回访",
            ),
        )

    async def _detail_bundle(self, brief: dict[str, Any]) -> tuple[str, dict[str, Any]]:
        text = format_line(brief)
        try:
            d = await self.client.people_detail(brief["id"])
        except SwApiError:
            return text, brief
        extra = []
        if d.get("traits"):
            extra.append(f"特征：{d['traits']}")
        if d.get("next_follow_at"):
            extra.append(f"下次跟进：{str(d['next_follow_at'])[:10]}")
        notes = (d.get("notes") or [])[:3]
        if notes:
            extra.append("最近互动：")
            extra += [f"  {str(n['noted_at'])[:10]} {n.get('author_name') or ''}：{_clip(n['content'], 60)}"
                      for n in notes]
        acts = (d.get("activities") or [])[:3]
        if acts:
            extra.append("参加过：" + "、".join(a["activity_dir"] for a in acts))
        return "\n".join([text] + extra), d

    # ---------------------------------------------------------------- 记互动
    async def _resolve(self, ref: str) -> tuple[dict[str, Any] | None, Reply | None]:
        try:
            if ref.startswith("#"):
                num = ref[1:].strip()
                if not num.isdigit():
                    return None, Reply(f"人员编号「{ref}」无效，请使用纯数字编号，例如「回访 #12 已联系」。")
                return await self.client.people_detail(int(num)), None
            r = await self.client.people_search(ref, limit=MAX_LIST + 1)
        except SwApiError as exc:
            return None, _api_error_reply(exc)
        items = r.get("items") or []
        exact = [p for p in items if p.get("name") == ref]
        pool = exact or items
        if not pool:
            return None, Reply(f"通讯录里没有「{ref}」，先发「新增人员 {ref} 楼栋 电话」录入。")
        if len(pool) > 1:
            lines = [f"「{ref}」有 {len(pool)} 个，请用 #编号 指定："]
            lines += [format_line(p) for p in pool[:MAX_LIST]]
            return None, Reply("\n".join(lines))
        return pool[0], None

    async def _note(self, ref: str, content: str) -> Reply:
        person, reply = await self._resolve(ref)
        if reply is not None:
            return reply
        assert person is not None
        try:
            await self.client.people_add_note(person["id"], content, source="feishu")
        except SwApiError as exc:
            return _api_error_reply(exc)
        return Reply(f"已记到「{person['name']}」#{person['id']} 名下：{_clip(content, 80)}")

    # ---------------------------------------------------------------- 速录新人
    def _prepare_add(self, key: tuple[str, str, str], body: str, project: str | None) -> Reply:
        if not project:
            return Reply("新增人员要先确定归属项目（决定谁能看到这个人）。\n先发「项目 项目名」选好再来。")
        parsed = parse_add(body)
        if parsed is None:
            return Reply("没认出姓名。格式：新增人员 王建国 3栋502 独居老人 13812345678")
        parsed["projects"] = [project]
        self._pending[key] = Pending(parsed, time.time() + self.ttl, project=project)
        lines = ["将新增："]
        lines.append(f"  姓名：{parsed['name']}（{_CAT_LABEL[parsed['category']]}）")
        if parsed.get("address_building"):
            lines.append(f"  楼栋：{parsed['address_building']}")
        if parsed.get("phone"):
            lines.append(f"  电话：{_mask(parsed['phone'])}")
        if parsed.get("tags"):
            lines.append(f"  标签：{'、'.join(parsed['tags'])}")
        lines.append(f"  归属项目：{project}")
        lines.append("回复「确认」保存，「取消」放弃（5 分钟内有效）。")
        return Reply(
            "\n".join(lines),
            card=cards.person_confirm_card(parsed, project=project),
        )

    async def _commit(self, key: tuple[str, str, str], pending: Pending, *, force: bool) -> Reply:
        try:
            p = await self.client.people_create(pending.body, force=force)
        except SwApiError as exc:
            payload = exc.payload if isinstance(exc.payload, dict) else {}
            if exc.status_code == 409 and payload.get("code") == "DUPLICATE":
                pending.duplicate = True
                pending.expires = time.time() + self.ttl
                dups = list(payload.get("duplicates") or [])[:3]
                lines = ["通讯录里可能已经有这个人了："]
                lines += [format_line(d) for d in dups]
                lines.append("如果是同一个人，回「取消」，用「回访 #编号 …」记互动；"
                             "确实是另一个人，回「强制新增」。")
                return Reply(
                    "\n".join(lines),
                    card=cards.person_confirm_card(
                        pending.body,
                        project=pending.project,
                        duplicate=True,
                        duplicates=dups,
                    ),
                )
            self._pending.pop(key, None)
            return _api_error_reply(exc)
        self._pending.pop(key, None)
        return Reply(f"已新增「{p['name']}」#{p['id']}。电话等细节可在工作台「人员通讯录」里补充。")


# -------------------------------------------------------------------- 纯函数（便于测试）
_CAT_LABEL = {"resident": "居民", "staff": "工作人员", "volunteer": "志愿者", "partner": "合作单位"}


def parse_add(body: str) -> dict[str, Any] | None:
    tokens = [t for t in re.split(r"[\s,，、;；]+", body.strip()) if t]
    if not tokens:
        return None
    name = tokens[0]
    if not 1 < len(name) <= 10 or re.search(r"\d", name):
        return None
    out: dict[str, Any] = {"name": name, "category": "resident", "tags": []}
    for t in tokens[1:]:
        if t in _CATEGORY_WORDS:
            out["category"] = _CATEGORY_WORDS[t]
        elif _PHONE.match(t) and "phone" not in out:
            out["phone"] = re.sub(r"\D", "", t)
        elif _BUILDING.search(t) and "address_building" not in out:
            out["address_building"] = t
        elif len(t) <= 20:
            out["tags"].append(t)
    return out


def format_line(p: dict[str, Any]) -> str:
    where = p.get("address_building") or p.get("org") or ""
    if p.get("org") and p.get("position"):
        where = f"{p['org']}·{p['position']}"
    bits = [f"#{p['id']} {p['name']}", f"[{p.get('category_label', '')}]"]
    if p.get("status") and p["status"] != "active":
        bits.append(f"({p.get('status_label', p['status'])})")
    if where:
        bits.append(where)
    if p.get("phone_masked"):
        bits.append(p["phone_masked"])
    if p.get("tags"):
        bits.append("/".join(p["tags"][:3]))
    last = p.get("last_contact_at")
    bits.append(f"最后联系 {str(last)[:10]}" if last else "从未联系")
    return " ".join(bits)


def _mask(phone: str) -> str:
    return f"{phone[:3]}****{phone[-4:]}" if len(phone) >= 8 else "****"


def _clip(text: str, n: int) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= n else text[: n - 1] + "…"


def _api_error_reply(exc: SwApiError) -> Reply:
    if exc.status_code == 403 and "尚未绑定" in str(exc):
        raise exc                                  # 交给 runner 统一走"请先绑定"引导
    if exc.status_code in (403, 404):
        return Reply(f"做不了：{exc.message}")
    logger.warning("通讯录指令失败：%s", exc)
    return Reply(f"通讯录暂时不可用：{exc.message}")
