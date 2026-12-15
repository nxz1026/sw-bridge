"""语音转写文本的多意图 LLM 分析器（带代码级约束与降级兜底）。

职责：
1. 将飞书语音转写后的长段口述文本，结合当前项目/活动目录送入 LLM 做结构化解析；
2. 用确定性代码约束 LLM 输出：
   - 意图白名单（``field_note`` / ``gen_brief`` / ``check_missing`` / ``query_kb`` / ``submit_review``）；
   - 项目与活动名称必须在已知目录中精确或唯一模糊匹配，禁止 LLM 凭空造词；
   - 高风险操作（如 ``submit_review``）强制标记 ``requires_confirmation=True``，绝不自动执行；
   - ``after_photos`` 延迟时机仅允许用于 ``gen_brief``；
   - 闲聊/噪音（``is_chitchat=True`` 或低于置信度阈值且无明确动作）拦截，避免污染台账；
3. 当未配置 LLM 或调用失败/返回非法 JSON 时，自动降级为本地规则路由。
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from typing import Any, Iterable, Literal

from .decision import route_intent_rule

logger = logging.getLogger(__name__)

ActionKind = Literal[
    "field_note",
    "gen_brief",
    "check_missing",
    "query_kb",
    "submit_review",
]
TimingKind = Literal["immediate", "after_photos"]

ALLOWED_ACTIONS: frozenset[str] = frozenset({
    "field_note",
    "gen_brief",
    "check_missing",
    "query_kb",
    "submit_review",
})
HIGH_RISK_ACTIONS: frozenset[str] = frozenset({"submit_review"})
_AFTER_PHOTOS_HINT_RE = re.compile(r"(?:发完|传完|上传完|发了|补完).*(?:照|图)|(?:照|图).*(?:再|后).*(?:简报|写|生成)")


@dataclass(frozen=True)
class VoiceAction:
    kind: ActionKind
    timing: TimingKind = "immediate"
    requires_confirmation: bool = False
    payload: str = ""


@dataclass
class VoicePlan:
    transcript: str
    target_project: str | None = None
    target_activity: str | None = None
    field_note: str = ""
    actions: list[VoiceAction] = field(default_factory=list)
    is_chitchat: bool = False
    confidence: float = 0.0
    reason: str = ""
    unmatched_project: str | None = None
    unmatched_activity: str | None = None

    @property
    def has_executable(self) -> bool:
        return bool(
            self.field_note
            or self.actions
            or self.target_project
            or self.target_activity
        )


def match_catalog_name(candidate: str | None, choices: Iterable[str]) -> str | None:
    """将 LLM 提取的名称约束到已知目录项：先精确匹配，再唯一子串匹配。"""
    raw = (candidate or "").strip()
    if not raw:
        return None
    items = [str(c).strip() for c in choices if str(c).strip()]
    if not items:
        return None
    for item in items:
        if item == raw:
            return item
    lowered = raw.lower()
    for item in items:
        if item.lower() == lowered:
            return item
    # 双向唯一子串匹配（至少 2 个字符避免单字误命中）
    if len(raw) >= 2:
        hits = [
            item for item in items
            if lowered in item.lower() or (len(item) >= 2 and item.lower() in lowered)
        ]
        if len(hits) == 1:
            return hits[0]
    return None


def _extract_json_object(raw: str) -> dict[str, Any] | None:
    text = str(raw or "").strip()
    if not text:
        return None
    # 优先剥离 ```json ... ``` 代码块
    fenced = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.S)
    if fenced:
        text = fenced.group(1)
    else:
        match = re.search(r"\{.*\}", text, re.S)
        if not match:
            return None
        text = match.group(0)
    try:
        obj = json.loads(text)
    except ValueError:
        return None
    return obj if isinstance(obj, dict) else None


class VoiceIntentAnalyzer:
    """语音转写文本的多意图分析器。"""

    def __init__(self, llm_client: Any = None, *, min_confidence: float = 0.65) -> None:
        self.llm = llm_client
        self.min_confidence = float(min_confidence)

    async def analyze(
        self,
        transcript: str,
        *,
        current_project: str | None = None,
        current_activity: str | None = None,
        known_projects: Iterable[str] = (),
        known_activities: Iterable[str] = (),
    ) -> VoicePlan:
        text = (transcript or "").strip()
        if not text:
            return VoicePlan(transcript="", is_chitchat=True, confidence=0.0, reason="空转写")

        projects = [str(p).strip() for p in known_projects if str(p).strip()]
        activities = [str(a).strip() for a in known_activities if str(a).strip()]

        if self.llm is not None:
            parsed = await self._call_llm(
                text,
                current_project=current_project,
                current_activity=current_activity,
                known_projects=projects,
                known_activities=activities,
            )
            if parsed is not None:
                return self._constrain_plan(
                    text,
                    parsed,
                    known_projects=projects,
                    known_activities=activities,
                )

        return self._fallback_rule_plan(
            text,
            has_active_session=bool(current_project and current_activity),
        )

    async def _call_llm(
        self,
        text: str,
        *,
        current_project: str | None,
        current_activity: str | None,
        known_projects: list[str],
        known_activities: list[str],
    ) -> dict[str, Any] | None:
        system = (
            "你是社工工作台飞书助理的「语音多意图分析器」。用户常发送一口气说完的长语音，"
            "里面可能夹杂口头禅、闲聊，或同时包含切换项目/活动、活动内容速记、生成简报、查缺件、"
            "问知识库、提交审阅等多种需求。\n"
            "请严格只输出一个 JSON 对象，不要附加任何解释或 markdown：\n"
            "{\n"
            '  "target_project": "从已知项目列表中选出的项目名，未提及或不确定填 null",\n'
            '  "target_activity": "从已知活动列表中选出的活动名，未提及或不确定填 null",\n'
            '  "field_note": "剥离口头禅和指令词后，提炼出的活动过程/人数/居民反馈等现场速记正文；若无实质活动内容填空串",\n'
            '  "actions": [\n'
            '    {"kind": "gen_brief|check_missing|query_kb|submit_review", "timing": "immediate|after_photos", "payload": "仅 query_kb 填写提炼后的问题，其余留空"}\n'
            "  ],\n"
            '  "is_chitchat": false,\n'
            '  "confidence": 0.0,\n'
            '  "reason": "简短中文理由"\n'
            "}\n"
            "约束规则：\n"
            "1. 如果用户说「等我发完照片再写简报/上传照片后帮我出简报」，gen_brief 的 timing 设为 after_photos；否则设为 immediate。\n"
            "2. 只有明确要求「提交督导/提交审阅」才加 submit_review；写简报/生成简报只用 gen_brief。\n"
            "3. 如果整段都在胡说八道、测试麦克风或纯闲聊且没有任何工作需求，设 is_chitchat=true，field_note=\"\"，actions=[]。\n"
            "4. field_note 应忠实于用户原意做精炼整理，严禁编造用户没说的人数、时间或细节。"
        )
        proj_hint = "、".join(known_projects[:20]) if known_projects else "（暂无）"
        act_hint = "、".join(known_activities[:40]) if known_activities else "（暂无）"
        user_msg = (
            f"当前会话：{current_project or '未选项目'} / {current_activity or '未选活动'}\n"
            f"已知项目：{proj_hint}\n"
            f"当前项目已知活动：{act_hint}\n"
            f"语音转写内容：{text}"
        )
        try:
            if hasattr(self.llm, "chat"):
                raw = await self.llm.chat(
                    [
                        {"role": "system", "content": system},
                        {"role": "user", "content": user_msg},
                    ]
                )
            else:
                raw = await self.llm.complete(system, user_msg)
            return _extract_json_object(str(raw or ""))
        except Exception as exc:
            logger.warning("语音 LLM 多意图分析失败，降级本地规则：%s", exc)
            return None

    def _constrain_plan(
        self,
        transcript: str,
        raw: dict[str, Any],
        *,
        known_projects: list[str],
        known_activities: list[str],
    ) -> VoicePlan:
        try:
            conf = max(0.0, min(1.0, float(raw.get("confidence") or 0.0)))
        except (TypeError, ValueError):
            conf = 0.0
        reason = str(raw.get("reason") or "").strip()

        raw_proj = str(raw.get("target_project") or "").strip()
        raw_act = str(raw.get("target_activity") or "").strip()
        matched_proj = match_catalog_name(raw_proj, known_projects) if raw_proj and raw_proj.lower() != "null" else None
        matched_act = match_catalog_name(raw_act, known_activities) if raw_act and raw_act.lower() != "null" else None

        unmatched_proj = raw_proj if (raw_proj and raw_proj.lower() != "null" and not matched_proj) else None
        unmatched_act = raw_act if (raw_act and raw_act.lower() != "null" and not matched_act) else None

        field_note = str(raw.get("field_note") or "").strip()
        is_chitchat = bool(raw.get("is_chitchat"))

        actions: list[VoiceAction] = []
        seen_kinds: set[str] = set()
        raw_actions = raw.get("actions")
        if isinstance(raw_actions, list):
            for item in raw_actions:
                if not isinstance(item, dict):
                    continue
                kind = str(item.get("kind") or "").strip()
                if kind not in ALLOWED_ACTIONS or kind == "field_note":
                    continue
                if kind in seen_kinds:
                    continue
                seen_kinds.add(kind)

                timing: TimingKind = "immediate"
                if kind == "gen_brief":
                    req_timing = str(item.get("timing") or "immediate").strip()
                    if req_timing == "after_photos" or _AFTER_PHOTOS_HINT_RE.search(transcript):
                        timing = "after_photos"

                payload = str(item.get("payload") or "").strip()
                if kind == "query_kb" and not payload:
                    payload = transcript

                actions.append(
                    VoiceAction(
                        kind=kind,  # type: ignore[arg-type]
                        timing=timing,
                        requires_confirmation=(kind in HIGH_RISK_ACTIONS),
                        payload=payload,
                    )
                )

        if is_chitchat or (conf < self.min_confidence and not field_note and not actions and not matched_proj and not matched_act):
            return VoicePlan(
                transcript=transcript,
                target_project=matched_proj,
                target_activity=matched_act,
                field_note="",
                actions=[],
                is_chitchat=True,
                confidence=conf,
                reason=reason or "闲聊或未识别到明确工作指令",
                unmatched_project=unmatched_proj,
                unmatched_activity=unmatched_act,
            )

        return VoicePlan(
            transcript=transcript,
            target_project=matched_proj,
            target_activity=matched_act,
            field_note=field_note,
            actions=actions,
            is_chitchat=False,
            confidence=conf,
            reason=reason,
            unmatched_project=unmatched_proj,
            unmatched_activity=unmatched_act,
        )

    def _fallback_rule_plan(self, transcript: str, *, has_active_session: bool) -> VoicePlan:
        intent, conf, reason = route_intent_rule(
            transcript, has_active_session=has_active_session
        )
        if intent == "unknown":
            return VoicePlan(
                transcript=transcript,
                is_chitchat=not has_active_session,
                field_note=transcript if has_active_session else "",
                confidence=conf,
                reason=reason,
            )
        if intent == "field_note":
            return VoicePlan(
                transcript=transcript,
                field_note=transcript,
                confidence=conf,
                reason=reason,
            )
        if intent == "switch_activity":
            return VoicePlan(transcript=transcript, confidence=conf, reason=reason)
        timing: TimingKind = (
            "after_photos"
            if intent == "gen_brief" and _AFTER_PHOTOS_HINT_RE.search(transcript)
            else "immediate"
        )
        return VoicePlan(
            transcript=transcript,
            actions=[
                VoiceAction(
                    kind=intent,  # type: ignore[arg-type]
                    timing=timing,
                    requires_confirmation=(intent in HIGH_RISK_ACTIONS),
                    payload=transcript if intent == "query_kb" else "",
                )
            ],
            confidence=conf,
            reason=reason,
        )
