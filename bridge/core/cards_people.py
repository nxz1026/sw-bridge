"""飞书人员通讯录卡片（移动端优先：纵向字段、短按钮、折叠次要明细）。"""

from __future__ import annotations

from typing import Any, Iterable

from .card_ui import (
    BLUE,
    Card,
    GREEN,
    ORANGE,
    _button,
    _collapsible,
    _kv,
    _md,
    _note,
    card,
)

_CAT_LABEL = {
    "resident": "居民",
    "staff": "工作人员",
    "volunteer": "志愿者",
    "partner": "合作单位",
}


def _mask(phone: str) -> str:
    return f"{phone[:3]}****{phone[-4:]}" if len(phone) >= 8 else "****"


def _clip(text: str, n: int) -> str:
    clean = " ".join(str(text).split())
    return clean if len(clean) <= n else clean[: n - 1] + "…"


def _brief_line(p: dict[str, Any]) -> str:
    where = p.get("address_building") or p.get("org") or ""
    if p.get("org") and p.get("position"):
        where = f"{p['org']}·{p['position']}"
    parts = [f"**#{p['id']} {p['name']}**"]
    cat = p.get("category_label") or _CAT_LABEL.get(str(p.get("category") or ""), "")
    if cat:
        parts.append(cat)
    if where:
        parts.append(where)
    if p.get("phone_masked"):
        parts.append(str(p["phone_masked"]))
    return " · ".join(parts)


def person_card(person: dict[str, Any], *, can_link: bool = False) -> Card:
    """单人详情卡：电话恒脱敏，纵向字段，可选一键关联当前活动。"""
    cat = person.get("category_label") or _CAT_LABEL.get(str(person.get("category") or ""), "人员")
    where = person.get("address_building") or person.get("org") or ""
    if person.get("org") and person.get("position"):
        where = f"{person['org']} · {person['position']}"
    pairs: list[tuple[str, str]] = [
        ("编号", f"#{person['id']}"),
        ("电话", str(person.get("phone_masked") or "—")),
    ]
    if where:
        pairs.append(("位置", where))
    if person.get("tags"):
        pairs.append(("标签", " / ".join(str(t) for t in person["tags"][:4])))
    if person.get("traits"):
        pairs.append(("特征", str(person["traits"])))
    if person.get("next_follow_at"):
        pairs.append(("跟进", str(person["next_follow_at"])[:10]))
    last = person.get("last_contact_at")
    pairs.append(("联系", str(last)[:10] if last else "从未联系"))

    body: list[Card] = [_kv(pairs)]

    notes = (person.get("notes") or [])[:3]
    if notes:
        note_lines = [
            f"• {str(n.get('noted_at') or '')[:10]} {_clip(n.get('content') or '', 40)}"
            for n in notes
        ]
        body.append(_collapsible(f"最近互动（{len(notes)}）", [_md("\n".join(note_lines))], expanded=True))

    acts = (person.get("activities") or [])[:3]
    if acts:
        act_names = "、".join(str(a.get("activity_dir") or "") for a in acts if a.get("activity_dir"))
        if act_names:
            body.append(_note([f"参加过：{act_names}"]))

    if can_link:
        body.append(
            _button(
                "关联活动",
                value={"act": "people_link_act", "name": str(person["id"])},
                kind="primary",
            )
        )

    return card(
        title=str(person.get("name") or "人员详情")[:10],
        body=body,
        template=BLUE,
        tags=[(cat[:4], BLUE)],
        footer=[f"记互动发：回访 #{person['id']} 内容"],
    )


def people_list_card(
    *,
    title: str,
    items: Iterable[dict[str, Any]],
    total: int | None = None,
    hint: str = "",
) -> Card:
    """多人列表 / 待跟进卡片。"""
    rows = list(items)
    shown = total if total is not None else len(rows)
    if not rows:
        body: list[Card] = [_md("暂无匹配人员。")]
        if hint:
            body.append(_note([hint]))
        return card(title=title[:10], body=body, template=GREEN, tags=[("0 人", GREEN)])

    body = [_md("\n".join(_brief_line(p) for p in rows[:8]))]
    if hint:
        body.append(_note([hint]))
    return card(
        title=title[:10],
        body=body,
        template=ORANGE if "待跟进" in title else BLUE,
        tags=[(f"{shown} 人", ORANGE if "待跟进" in title else BLUE)],
    )


def person_confirm_card(
    parsed: dict[str, Any],
    *,
    project: str,
    duplicate: bool = False,
    duplicates: Iterable[dict[str, Any]] = (),
) -> Card:
    """速录新人预览 / 重复确认卡。"""
    pairs: list[tuple[str, str]] = [
        ("姓名", str(parsed.get("name") or "")),
        ("类别", _CAT_LABEL.get(str(parsed.get("category") or "resident"), "居民")),
    ]
    if parsed.get("address_building"):
        pairs.append(("楼栋", str(parsed["address_building"])))
    if parsed.get("phone"):
        pairs.append(("电话", _mask(str(parsed["phone"]))))
    if parsed.get("tags"):
        pairs.append(("标签", " / ".join(str(t) for t in parsed["tags"][:4])))
    pairs.append(("项目", project))

    body: list[Card] = [_kv(pairs)]
    if duplicate:
        dup_list = list(duplicates)[:3]
        if dup_list:
            body.append(
                _collapsible(
                    f"疑似重复（{len(dup_list)}）",
                    [_md("\n".join(_brief_line(d) for d in dup_list))],
                    expanded=True,
                )
            )
        body.append(_note(["回「取消」放弃，或回「强制新增」继续录入"]))
        return card(title="疑似重复", body=body, template=ORANGE, tags=[("待确认", ORANGE)])

    body.append(_note(["回「确认」保存，或「取消」放弃（5 分钟有效）"]))
    return card(title="确认新增", body=body, template=BLUE, tags=[("待确认", BLUE)])
