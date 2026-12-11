"""统计快照与问答链路的离线测试（不碰网络）。"""

from __future__ import annotations

import json

from bridge.core.library import ActivityStat, Library, ProjectStat, Snapshot, totals
from bridge.core.rag import Answerer, Retriever

import asyncio


def _run(coro):
    return asyncio.run(coro)


class FakeSw:
    def __init__(self, *, projects, activities, details, files=None):
        self._projects = projects
        self._activities = activities
        self._details = details
        self._files = files or {}

    async def projects(self):
        return list(self._projects)

    async def activities(self, project):
        return list(self._activities.get(project, []))

    async def activity_detail(self, project, activity):
        return self._details[(project, activity)]

    async def download(self, project, activity, path):
        return self._files[(project, activity, path)].encode("utf-8")


def _detail(*, status="imported", files=None, items=None):
    return {
        "status": status,
        "files": [{"name": n} for n in (files or [])],
        "check": {"items": items or []},
    }


def make_sw():
    items = [
        {"no": 1, "name": "活动计划", "status": "ok"},
        {"no": 2, "name": "签到表", "status": "missing"},
        {"no": 3, "name": "满意度测评汇总表", "status": "partial"},
    ]
    return FakeSw(
        projects=["惠民项目"],
        activities={"惠民项目": ["01-走访", "02-议事会"]},
        details={
            ("惠民项目", "01-走访"): _detail(files=["01-计划书.md"], items=items),
            ("惠民项目", "02-议事会"): _detail(
                files=["01-计划书.md"], items=[]
            ),
        },
        files={
            ("惠民项目", "01-走访", "01-计划书.md"): "# 走访计划\n\n本次走访覆盖 30 户，重点了解独居老人需求。",
        },
    )


def test_snapshot_counts_each_activity():
    lib = Library(make_sw(), cache_path=None)

    snapshot = _run(lib.snapshot())

    assert snapshot.projects[0].project == "惠民项目"
    first = snapshot.projects[0].activities[0]
    assert (first.ok, first.partial, first.missing) == (1, 1, 1)
    assert first.missing_names == ["签到表", "满意度测评汇总表"]
    assert first.files == 1
    assert first.complete is False
    assert snapshot.projects[0].activities[1].total_items == 0


def test_totals_are_derived_not_guessed():
    snapshot = Snapshot(
        generated_at="2026-12-06T00:00:00+08:00",
        projects=[
            ProjectStat("A", [ActivityStat("A", "a1", ok=2, missing=1)]),
            ProjectStat("B", [ActivityStat("B", "b1", ok=4, partial=1)]),
        ],
    )

    summary = totals(snapshot)
    assert summary["活动数"] == 2
    assert summary["材料项总数"] == 8
    assert summary["齐备项"] == 6
    assert summary["齐备率"] == 0.75

    only_a = totals(snapshot, "A")
    assert only_a["项目数"] == 1 and only_a["材料项总数"] == 3


def test_library_disk_cache_is_reused(tmp_path):
    lib = Library(make_sw(), cache_path=str(tmp_path / "lib.json"))
    _run(lib.snapshot())
    assert (tmp_path / "lib.json").is_file()

    other = Library(FakeSw(projects=[], activities={}, details={}),
                    cache_path=str(tmp_path / "lib.json"))
    snapshot = _run(other.snapshot())
    assert snapshot.projects[0].project == "惠民项目"


def test_library_disk_cache_expires(tmp_path):
    path = tmp_path / "lib.json"
    path.write_text(
        json.dumps(
            {
                "generated_at": "2020-01-01T00:00:00+08:00",
                "projects": [{"project": "旧项目", "activities": []}],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    lib = Library(
        FakeSw(projects=["新项目"], activities={}, details={}),
        ttl=60,
        cache_path=str(path),
    )

    snapshot = _run(lib.snapshot())

    assert [p.project for p in snapshot.projects] == ["新项目"]


def test_retriever_snippets_come_from_markdown():
    sw = make_sw()
    retriever = Retriever(sw, Library(sw, cache_path=None))

    evidence = _run(retriever.evidence("走访都做了什么？"))

    assert evidence.summary["活动数"] == 2
    assert evidence.snippets, "应该取到 .md 正文片段"
    assert "走访计划" in evidence.snippets[0]["text"]


def test_retriever_survives_download_failure():
    class Broken(FakeSw):
        async def download(self, project, activity, path):
            raise RuntimeError("boom")

    sw = Broken(
        projects=["P"], activities={"P": ["a"]},
        details={("P", "a"): _detail(files=["x.md"], items=[])},
    )
    evidence = _run(
        Retriever(sw, Library(sw, cache_path=None)).evidence("齐备情况如何")
    )
    assert evidence.snippets == []
    assert evidence.table


class FakeLlm:
    def __init__(self, *, text="回答", error=None, ready=True):
        self.ready = ready
        self.text = text
        self.error = error
        self.seen = []

    async def chat(self, messages):
        self.seen.append(messages)
        if self.error:
            raise self.error
        return self.text


def _answerer(llm):
    sw = make_sw()
    return Answerer(llm, Retriever(sw, Library(sw, cache_path=None)))


def test_answer_uses_llm_and_sends_evidence():
    llm = FakeLlm(text="一共 2 个活动。")
    text, evidence = _run(
        _answerer(llm).answer("一共几个活动？")
    )

    assert text == "一共 2 个活动。"
    prompt = llm.seen[0][-1]["content"]
    assert "【证据】" in prompt and "活动数" in prompt
    assert evidence.summary["活动数"] == 2


def test_answer_falls_back_to_statistics_without_llm():
    text, _ = _run(
        _answerer(FakeLlm(ready=False)).answer("一共几个活动？")
    )
    assert "未配置大模型" in text
    assert "活动数=2" in text


def test_answer_falls_back_when_llm_errors():
    text, _ = _run(
        _answerer(FakeLlm(error=RuntimeError("429"))).answer("一共几个活动？")
    )
    assert "大模型暂时不可用" in text
    assert "活动数=2" in text


def make_two_projects_sw():
    """两个项目各一个活动，用来验证「问题点名项目」时不被会话归属卡住。"""
    items = [{"no": 1, "name": "活动计划", "status": "ok"}]
    return FakeSw(
        projects=["惠民社区保障资金项目", "花都社区激励资金项目"],
        activities={
            "惠民社区保障资金项目": ["01-走访"],
            "花都社区激励资金项目": ["02-招募"],
        },
        details={
            ("惠民社区保障资金项目", "01-走访"): _detail(files=["01-计划书.md"], items=items),
            ("花都社区激励资金项目", "02-招募"): _detail(files=["01-计划书.md"], items=items),
        },
        files={},
    )


def test_question_naming_other_project_overrides_session_scope():
    sw = make_two_projects_sw()

    async def go():
        lib = Library(sw, ttl=0)
        retriever = Retriever(sw, lib)
        return await retriever.evidence(
            "惠民社区保障资金项目有几个活动？", project="花都社区激励资金项目"
        )

    ev = _run(go())
    assert ev.summary["项目数"] == 1
    assert ev.summary["活动数"] == 1
    assert "惠民社区保障资金项目" in ev.table
    assert "花都社区激励资金项目" not in ev.table


def test_mentioning_two_projects_falls_back_to_all():
    sw = make_two_projects_sw()

    async def go():
        lib = Library(sw, ttl=0)
        return await Retriever(sw, lib).evidence("惠民和花都各有多少活动？")

    ev = _run(go())
    assert ev.summary["项目数"] == 2


def test_scope_keeps_session_project_when_question_silent():
    sw = make_two_projects_sw()

    async def go():
        lib = Library(sw, ttl=0)
        return await Retriever(sw, lib).evidence("还有哪些材料没交？", project="惠民社区保障资金项目")

    ev = _run(go())
    assert ev.summary["项目数"] == 1
    assert "惠民社区保障资金项目" in ev.table
