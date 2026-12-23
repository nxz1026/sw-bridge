"""社工库问答（RAG）。

设计取舍：库里的问题多是统计口径（"哪个活动还没齐"、"民生项目做了几次走访"），
靠"检索几段文本再让模型数"必然数错。所以顺序是：

1. ``Library`` 给出全库统计快照（计数只从 API 来）；
2. ``Retriever`` 按问题关键词挑出相关活动，再通过 ``download`` 取它们的
   ``.md`` 镜像正文，切成小段做关键词打分，取前几段；
3. ``Answerer`` 把"汇总数字 + 相关活动明细 + 正文片段"一起交给模型，
   system prompt 里把"只能引用证据、不许编数字"写死。

任一步失败都不抛：证据缺就少给，模型失败就退回纯统计文本。
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from typing import Any

from .library import Library, Snapshot, as_text, totals

log = logging.getLogger("sw.bridge.rag")

SNIPPET_CHARS = 400
MAX_ACTIVITIES = 6
MAX_SNIPPETS = 6
MAX_CHUNK_CHARS = 700

SYSTEM_PROMPT = """你是"社工工作台"的飞书移动端资料助理，只根据下面【证据】回答社工的问题。

规则：
1. 结论先行：第一句话直接给结论，最多列 3 条要点（带活动名和关键数字），不要复述整张表。
2. 零编造：数字、金额、日期只能来自【证据】；证据里没有就直说"库里没有这项数据"。
3. 说业务人话：绝不输出带下划线或后缀的内部技术文件名（如 `_07-资料索引.md`），统一称"台账统计"或"活动资料"。
4. 移动端可扫读：中文口语化，简洁清晰，单条不超过 220 字。"""


@dataclass
class Evidence:
    summary: dict[str, Any]
    table: str
    activities: list[dict[str, Any]] = field(default_factory=list)
    snippets: list[dict[str, str]] = field(default_factory=list)
    scope: str | None = None

    def as_text(self) -> str:
        parts = ["【统计汇总】", str(self.summary), "", "【活动明细】", self.table]
        if self.activities:
            parts.append("")
            parts.append("【相关活动】")
            for item in self.activities:
                parts.append(
                    f"- {item['activity']}｜状态 {item['status'] or '未知'}｜"
                    f"文件 {item['files']} 个｜齐备 {item['ok']}/{item['total']}"
                    + (f"｜缺 {item['missing']}" if item["missing"] else "")
                )
        if self.snippets:
            parts.append("")
            parts.append("【资料片段】")
            for sn in self.snippets:
                parts.append(
                    f"--- {sn['activity']} / {sn['file']} ---\n{sn['text']}"
                )
        return "\n".join(parts)


def _tokens(text: str) -> list[str]:
    """把问题切成 2 字以上的中文词块与英文词，用于宽松匹配。"""
    text = re.sub(r"[^\w\u4e00-\u9fff]+", " ", text or "")
    out: list[str] = []
    for chunk in text.split():
        if re.search(r"[\u4e00-\u9fff]", chunk):
            if len(chunk) <= 2:
                out.append(chunk)
            else:
                out.extend(chunk[i : i + 2] for i in range(len(chunk) - 1))
        elif len(chunk) > 1:
            out.append(chunk.lower())
    return [t for t in out if len(t) >= 2]


class Retriever:
    """把问题变成证据：统计优先，文本辅助。"""

    def __init__(
        self,
        sw: Any,
        library: Library,
        *,
        max_activities: int = MAX_ACTIVITIES,
        max_snippets: int = MAX_SNIPPETS,
    ) -> None:
        self.sw = sw
        self.library = library
        self.max_activities = max_activities
        self.max_snippets = max_snippets
        self._md_cache: dict[tuple[str, str, str], str] = {}

    async def evidence(
        self, question: str, *, project: str | None = None
    ) -> Evidence:
        snapshot = await self.library.snapshot()
        # 问题里点名了别的项目时以问题为准：会话归属只是默认值，
        # 否则问「惠民有几个活动」会被当前会话的「花都」卡住，答成「库里没有」。
        scope = self._scope(snapshot, question, project)
        summary = totals(snapshot, scope)
        table = as_text(snapshot, project=scope)

        picked = self._pick(snapshot, question, scope)
        activities = [
            {
                "project": a.project,
                "activity": a.activity,
                "status": a.status,
                "files": a.files,
                "ok": a.ok,
                "total": a.total_items,
                "missing": "、".join(a.missing_names[:5]),
            }
            for a in picked
        ]
        snippets = await self._snippets(picked, question)
        return Evidence(
            summary=summary,
            table=table,
            activities=activities,
            snippets=snippets,
            scope=scope,
        )

    # ── 归属 ──────────────────────────────────────────────

    @staticmethod
    def _aliases(name: str) -> set[str]:
        """项目名的几种叫法：全名、社区前缀、去掉社区/资金/项目后的简称。"""
        out = {name}
        if "社区" in name:
            out.add(name.split("社区")[0])
        short = name.replace("社区", "").replace("资金", "").replace("项目", "")
        if short:
            out.add(short)
        return {a for a in out if len(a) >= 2}

    def _mentioned(self, snapshot: Snapshot, question: str) -> list[str]:
        """问题里点名了哪些项目（可能 0、1 或多个）。"""
        hits = [
            p.project
            for p in snapshot.projects
            if any(a in question for a in self._aliases(p.project))
        ]
        if len(hits) > 1:
            for kw in ("保障", "激励", "共享"):
                if kw in question:
                    narrowed = [h for h in hits if kw in h]
                    if narrowed:
                        return narrowed
        return hits

    def _scope(
        self, snapshot: Snapshot, question: str, project: str | None
    ) -> str | None:
        """决定这次问答的统计范围。"""
        hits = self._mentioned(snapshot, question)
        if not hits:
            return project
        if project in hits:
            return project
        return hits[0] if len(hits) == 1 else None

    # ── 选活动 ────────────────────────────────────────────

    def _pick(self, snapshot: Snapshot, question: str, project: str | None) -> list:
        tokens = _tokens(question)
        rows = [
            a
            for p in snapshot.projects
            if project is None or p.project == project
            for a in p.activities
        ]
        if not rows:
            return []

        scored: list[tuple[int, Any]] = []
        for a in rows:
            haystack = f"{a.activity} {'、'.join(a.missing_names)}".lower()
            score = sum(3 for t in tokens if t in haystack)
            # 问"缺什么/齐备情况"时，按缺项数直接排序，别让名字匹配压过事实
            if any(k in question for k in ("缺", "齐备", "没交", "还没", "差", "完成")):
                score += min(a.missing + a.partial, 12)
                if a.total_items and a.missing + a.partial == 0:
                    score -= 6
            if score:
                scored.append((score, a))

        if any(k in question for k in ("缺得最多", "缺最多", "最缺", "最差", "最不齐")):
            scored.sort(key=lambda x: (-(x[1].missing + x[1].partial), -x[1].files))
            return [a for _, a in scored[: self.max_activities]]

        if not scored:
            # 没命中关键词：给缺项最多的几个活动兜底
            scored = [(1, a) for a in sorted(
                rows, key=lambda x: (x.missing + x.partial, x.files), reverse=True
            )[: self.max_activities]]
        scored.sort(key=lambda x: (-x[0], -x[1].files))
        return [a for _, a in scored[: self.max_activities]]

    # ── 取正文片段 ────────────────────────────────────────

    async def _snippets(self, picked: list, question: str) -> list[dict[str, str]]:
        tokens = _tokens(question)
        out: list[dict[str, str]] = []
        for a in picked:
            if len(out) >= self.max_snippets:
                break
            try:
                detail = await self.sw.activity_detail(a.project, a.activity)
            except Exception as exc:  # noqa: BLE001
                log.warning("取活动明细失败 %s/%s：%s", a.project, a.activity, exc)
                continue
            for item in (detail.get("files") or []):
                name = str(item.get("name") or "")
                if not name.endswith(".md") or name.startswith("_") or len(out) >= self.max_snippets:
                    continue
                text = await self._read_md(a.project, a.activity, name)
                if not text:
                    continue
                best = self._best_chunk(text, tokens)
                if best:
                    out.append(
                        {"activity": a.activity, "file": name, "text": best}
                    )
        return out

    async def _read_md(self, project: str, activity: str, name: str) -> str:
        key = (project, activity, name)
        if key in self._md_cache:
            return self._md_cache[key]
        try:
            raw = await self.sw.download(project, activity, name)
            text = raw.decode("utf-8", "replace")[:20000]
        except Exception as exc:  # noqa: BLE001 - 单个文件失败不影响整体
            log.warning("下载 %s/%s/%s 失败：%s", project, activity, name, exc)
            text = ""
        self._md_cache[key] = text
        return text

    @staticmethod
    def _best_chunk(text: str, tokens: list[str]) -> str:
        chunks = [
            text[i : i + MAX_CHUNK_CHARS]
            for i in range(0, min(len(text), 8000), MAX_CHUNK_CHARS)
        ]
        if not chunks:
            return ""
        if not tokens:
            return chunks[0][:SNIPPET_CHARS]
        scored = [
            (sum(1 for t in tokens if t in c), i)
            for i, c in enumerate(chunks)
        ]
        score, index = max(scored)
        if score == 0:
            return chunks[0][:SNIPPET_CHARS]
        return chunks[index][: SNIPPET_CHARS * 2]


def _format_remote_answer(data: Any) -> str:
    """格式化服务端 /api/sw/ask 返回；无有效答案时返回空串以便回退本地链路。"""
    if not isinstance(data, dict):
        return ""
    answer = str(data.get("answer") or "").strip()
    if not answer:
        return ""
    titles: list[str] = []
    for item in data.get("sources") or []:
        if isinstance(item, dict):
            title = str(item.get("title") or "").strip()
        else:
            title = str(item).strip()
        if title and title not in titles:
            titles.append(title)
    if titles:
        return f"{answer}\n\n参考来源：" + "；".join(titles[:3])
    return answer


class Answerer:
    """证据 + 问题 → 回答。模型不可用时退回纯统计文本。"""

    def __init__(
        self,
        llm: Any,
        retriever: Retriever,
        *,
        sw_client: Any = None,
        prefer_remote: bool = False,
    ) -> None:
        self.llm = llm
        self.retriever = retriever
        self.sw_client = sw_client if sw_client is not None else getattr(retriever, "sw", None)
        self.prefer_remote = bool(prefer_remote)

    @property
    def ready(self) -> bool:
        return bool(self.llm is not None and getattr(self.llm, "ready", False))

    async def answer(
        self, question: str, *, project: str | None = None
    ) -> tuple[str, Evidence]:
        ask = getattr(self.sw_client, "ask", None)
        if (not self.ready or self.prefer_remote) and callable(ask):
            try:
                data = await ask(question, project=project or "", max_chars=220)
            except Exception as exc:  # noqa: BLE001 - 服务端问答失败降级本地检索
                log.warning("服务端问答失败，降级本地检索：%s", exc)
            else:
                remote_text = _format_remote_answer(data)
                if remote_text:
                    return (
                        remote_text,
                        Evidence(summary={}, table="", scope=project),
                    )

        evidence = await self.retriever.evidence(question, project=project)
        if not self.ready:
            return ("（未配置大模型，先给你库里的统计）\n\n" + evidence.table, evidence)

        messages = [
            {"role": "system", "content": SYSTEM_PROMPT},
            {
                "role": "user",
                "content": f"【证据】\n{evidence.as_text()}\n\n【问题】\n{question}",
            },
        ]
        try:
            text = await self.llm.chat(messages)
        except Exception as exc:  # noqa: BLE001 - 降级而不是报错
            log.warning("LLM 回答失败：%s", exc)
            return (
                f"（大模型暂时不可用：{exc}）\n\n先给你库里的统计：\n\n"
                + evidence.table,
                evidence,
            )
        return (text or "模型没有返回内容。", evidence)
