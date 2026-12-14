"""sw-bridge 决策路由与自动分类引擎（3 层兜底：决策模型 → 主 LLM JSON → 本地规则）。

覆盖 3 个高价值分类场景：
1. route_intent：自由消息意图路由（低置信或未命中统一返回 unknown → 推极简 3 行使用说明卡）；
2. classify_photo：基于 OCR 文本与文件名将图片三分流（activity / material / invoice）；
3. classify_document：基于文件名将文档分流到 15 项清单子目录（不再全塞 13-其他佐证）。
"""

from __future__ import annotations

import json
import logging
import re
from typing import Any, Literal

log = logging.getLogger("sw.bridge.decision")

IntentKind = Literal[
    "field_note",
    "check_missing",
    "query_kb",
    "gen_brief",
    "submit_review",
    "switch_activity",
    "unknown",
]

PhotoCategory = Literal["activity", "material", "invoice"]

_INVOICE_WORDS = (
    "增值税", "普通发票", "专用发票", "电子发票", "发票代码", "发票号码",
    "价税合计", "税额", "收据", "开票日期", "纳税人识别号", "票据",
)
_MATERIAL_WORDS = (
    "物资", "实物照", "劳保", "手套", "矿泉水", "签字笔", "物料",
    "KT板", "奖品", "慰问品", "采购清单", "物资领取",
)
_CROSS_ACTIVITY_RE = re.compile(
    r"(?:项目|哪个活动|哪几[个场]|所有活动|全部活动|缺得最多|缺最多|最缺|几场|多少场|汇总|统计)"
)
_CHECK_MISSING_RE = re.compile(
    r"(?:还?缺什么|缺哪[些几]|差什么|差哪[些几]|缺件|核对|齐了没|齐备|清单)"
)
_SUBMIT_REVIEW_RE = re.compile(
    r"(?:提交(?:督导)?审阅|送审|发给督导|请督导看|提交验收)"
)
_QUESTION_RE = re.compile(
    r"[?？]|(?:哪个|哪几|哪些|什么|多少|几个(?:活动|项目|人|社区|材料|文件|次|场)|几场|几次|有没有|是否|查一下|帮我查|请问|缺得最多|缺最多|统计|汇总|进展)"
)
_CHITCHAT_RE = re.compile(
    r"^(?:你好|您好|hi|hello|在吗|谢谢|感谢|好的|收到|ok|嗯|哈哈|测试|111|666)[!！。.~～\s]*$",
    re.I,
)
_FIELD_FACT_RE = re.compile(
    r"(?:\d+\s*(?:人|位|名|份|辆|户|张|元|个|箱)|居民|老人|阿姨|大爷|师傅|商户|志愿者|签到|现场|反馈|参加|参与|发放|清理|满意|活动)"
)


def classify_photo_rule(ocr_text: str, filename: str = "") -> PhotoCategory:
    """纯规则图片三分流：发票 > 物资照 > 活动照。"""
    blob = f"{filename or ''}\n{ocr_text or ''}"
    if any(w in blob for w in _INVOICE_WORDS):
        return "invoice"
    if any(w in blob for w in _MATERIAL_WORDS):
        return "material"
    return "activity"


def classify_document_rule(filename: str) -> str:
    """纯规则文档子目录分流（返回活动内目标子目录）。"""
    name = (filename or "").strip()
    if any(w in name for w in ("发票", "报销", "收据", "税")):
        return "12-发票"
    if any(w in name for w in ("签到",)):
        return "03-签到表"
    if any(w in name for w in ("满意度", "问卷", "测评")):
        return "04-满意度调查表资料"
    if any(w in name for w in ("物资", "物料", "物品")):
        return "10-物资照片资料"
    return "13-其他佐证"


def route_intent_rule(
    text: str, *, has_active_session: bool = False
) -> tuple[IntentKind, float, str]:
    """零模型依赖的本地意图路由规则（低置信或闲聊返回 unknown → 推极简说明卡）。"""
    clean = (text or "").strip()
    if not clean or _CHITCHAT_RE.match(clean):
        return "unknown", 0.9, "寒暄或空消息"
    if _SUBMIT_REVIEW_RE.search(clean):
        return "submit_review", 0.92, "命中提交督导审阅关键词"
    if _CROSS_ACTIVITY_RE.search(clean):
        return "query_kb", 0.92, "跨活动/项目统计问答"
    if _CHECK_MISSING_RE.search(clean):
        if has_active_session and len(clean) <= 18 and not any(w in clean for w in ("项目", "哪个", "所有", "全部")):
            return "check_missing", 0.9, "查询当前活动缺件"
        return "query_kb", 0.88, "跨活动/项目进度统计问答"
    if _QUESTION_RE.search(clean):
        return "query_kb", 0.86, "问句走库内问答"
    if has_active_session and len(clean) >= 6 and _FIELD_FACT_RE.search(clean):
        return "field_note", 0.85, "有效活动会话内的现场事实描述"
    return "unknown", 0.4, "未命中明确意图"


class DecisionRouter:
    """可选接入 LLM/决策模型的轻量路由器，失效自动降级本地规则。"""

    def __init__(self, llm_client: Any = None, *, min_confidence: float = 0.75) -> None:
        self.llm = llm_client
        self.min_confidence = float(min_confidence)

    async def route_intent(
        self,
        text: str,
        *,
        has_active_session: bool = False,
        project: str | None = None,
        activity: str | None = None,
    ) -> tuple[IntentKind, float, str]:
        # 1. 高确定性规则优先命中，零延迟
        rule_intent, rule_conf, rule_reason = route_intent_rule(
            text, has_active_session=has_active_session
        )
        if rule_intent != "unknown" and rule_conf >= 0.85:
            return rule_intent, rule_conf, rule_reason
        if self.llm is None or _CHITCHAT_RE.match((text or "").strip()):
            return rule_intent, rule_conf, rule_reason

        # 2. 模糊句调用轻量 LLM JSON 分类（3 秒内失败即回退规则）
        system = (
            "你是社工工作台飞书助理的意图分类器。只输出严格 JSON："
            '{"intent":"field_note|check_missing|query_kb|gen_brief|submit_review|switch_activity|unknown",'
            '"confidence":0.0,"reason":"简短原因"}。'
            "规则：check_missing 仅用于查询当前单个活动还缺什么材料；凡涉及比较多个活动、查整个项目进度/统计/哪个活动缺得最多，一律选 query_kb；"
            "只有明确在记录活动现场情况（人数/居民反馈/过程细节）且当前在活动会话内才选 field_note；"
            "拿不准、闲聊或乱码一律选 unknown。"
        )
        user_msg = (
            f"当前是否有有效活动会话：{has_active_session}（{project or '无'}/{activity or '无'}）\n"
            f"用户消息：{text}"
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
            m = re.search(r"\{.*\}", str(raw or ""), re.S)
            parsed = json.loads(m.group(0)) if m else {}
            intent = str(parsed.get("intent") or "unknown")
            conf = float(parsed.get("confidence") or 0.0)
            reason = str(parsed.get("reason") or "")
            valid = {
                "field_note", "check_missing", "query_kb",
                "gen_brief", "submit_review", "switch_activity", "unknown",
            }
            if intent in valid and conf >= self.min_confidence:
                if intent == "field_note" and not has_active_session:
                    return "unknown", conf, "无活动会话不自动记速记"
                return intent, conf, reason  # type: ignore[return-value]
        except Exception as exc:
            log.warning("决策意图路由降级本地规则：%s", exc)
        return rule_intent, rule_conf, rule_reason

    def classify_photo(self, ocr_text: str, filename: str = "") -> PhotoCategory:
        return classify_photo_rule(ocr_text, filename)

    def classify_document(self, filename: str) -> str:
        return classify_document_rule(filename)
