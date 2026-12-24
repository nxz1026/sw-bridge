"""会话状态测试（离线，全部落 tmp_path）。"""

from __future__ import annotations

import json
from pathlib import Path

from bridge.core.sessions import Session, SessionStore


def test_get_creates_session_with_defaults(tmp_path: Path) -> None:
    store = SessionStore(
        str(tmp_path / "nested" / "state.json"),
        default_project="默认项目",
        default_activity="默认活动",
    )

    session = store.get("feishu", "oc_1")

    assert session == Session(project="默认项目", activity="默认活动")
    assert store.get("feishu", "oc_1") is session


def test_get_without_defaults_is_empty(tmp_path: Path) -> None:
    store = SessionStore(str(tmp_path / "state.json"))

    assert store.get("feishu", "oc_1") == Session(project=None, activity=None)


def test_set_project_persists_and_reloads(tmp_path: Path) -> None:
    path = tmp_path / "state.json"
    store = SessionStore(str(path))
    store.set_project("feishu", "oc_1", "A社区项目")
    store.set_activity("feishu", "oc_1", "走访调研")

    assert path.is_file()
    raw = json.loads(path.read_text(encoding="utf-8"))
    assert raw["version"] == 1
    assert raw["sessions"]["feishu:oc_1"] == {
        "project": "A社区项目",
        "activity": "走访调研",
    }

    reloaded = SessionStore(str(path))
    session = reloaded.get("feishu", "oc_1")
    assert session.project == "A社区项目"
    assert session.activity == "走访调研"


def test_sessions_are_keyed_by_adapter_and_chat(tmp_path: Path) -> None:
    store = SessionStore(str(tmp_path / "state.json"))
    store.set_project("feishu", "oc_1", "A")
    store.set_project("dingtalk", "oc_1", "B")

    assert store.get("feishu", "oc_1").project == "A"
    assert store.get("dingtalk", "oc_1").project == "B"


def test_read_pos_roundtrip(tmp_path: Path) -> None:
    path = tmp_path / "state.json"
    store = SessionStore(str(path))

    assert store.get_pos("feishu", "oc_1") is None
    store.set_pos("feishu", "oc_1", 35981)

    raw = json.loads(path.read_text(encoding="utf-8"))
    assert raw["read_pos"]["feishu:oc_1"] == 35981
    assert SessionStore(str(path)).get_pos("feishu", "oc_1") == 35981


def test_corrupt_file_is_backed_up_and_store_continues(tmp_path: Path) -> None:
    path = tmp_path / "state.json"
    path.write_text("{not json", encoding="utf-8")

    store = SessionStore(str(path))

    backup = tmp_path / "state.json.bak"
    assert backup.is_file()
    assert backup.read_text(encoding="utf-8") == "{not json"
    assert store.get("feishu", "oc_1") == Session()

    store.set_project("feishu", "oc_1", "新项目")
    assert json.loads(path.read_text(encoding="utf-8"))["sessions"]


def test_missing_file_is_empty_state(tmp_path: Path) -> None:
    store = SessionStore(str(tmp_path / "absent.json"))

    assert store.to_dict()["sessions"] == {}
    assert store.to_dict()["read_pos"] == {}


def test_save_creates_parent_directories(tmp_path: Path) -> None:
    path = tmp_path / "a" / "b" / "state.json"
    store = SessionStore(str(path))
    store.set_project("feishu", "oc_1", "P")

    assert path.is_file()


def test_save_leaves_no_tmp_files(tmp_path: Path) -> None:
    path = tmp_path / "state.json"
    store = SessionStore(str(path))
    store.set_pos("feishu", "oc_1", 1)

    assert [p.name for p in tmp_path.iterdir()] == ["state.json"]
