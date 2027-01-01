"""Parameterized tests for SQLite history, memory and screenshot cleanup."""

from __future__ import annotations

import os
import time
from pathlib import Path

import pytest
from PIL import Image

from app.history import HistoryStore


@pytest.fixture()
def store(tmp_path):
    h = HistoryStore(tmp_path)
    yield h
    h.close()


def test_create_session_defaults_and_custom_id(store):
    sid = store.create_session("打开记事本并整理桌面的文件")
    assert sid
    other = store.create_session("x", session_id="custom-1")
    assert other == "custom-1"
    detail = store.get_detail(sid)
    assert detail["session"]["status"] == "running"
    assert detail["session"]["userText"].startswith("打开记事本")
    assert detail["messages"] == []
    assert (Path(store.data_dir) / "sessions" / sid).is_dir()


@pytest.mark.parametrize(
    "text,title",
    [
        ("", "未命名会话"),
        ("   ", "未命名会话"),
        (None, "未命名会话"),
        ("hello", "hello"),
        ("  hello\n world  ", "hello world"),
        ("a" * 80, "a" * 60),
    ],
)
def test_session_title(store, text, title):
    sid = store.create_session(text)
    assert store.get_detail(sid)["session"]["title"] == title


@pytest.mark.parametrize(
    "status,stored",
    [
        ("done", "done"),
        ("stopped", "stopped"),
        ("failed", "failed"),
        ("running", "running"),
        ("bogus", "done"),
        ("", "done"),
    ],
)
def test_finish_session_status(store, status, stored):
    sid = store.create_session("t")
    store.finish_session(sid, status)
    assert store.get_detail(sid)["session"]["status"] == stored


def test_finish_session_only_changes_running(store):
    sid = store.create_session("t")
    store.finish_session(sid, "stopped")
    store.finish_session(sid, "done")
    assert store.get_detail(sid)["session"]["status"] == "stopped"


def test_list_history_excludes_running_and_orders_by_updated(store):
    a = store.create_session("first")
    b = store.create_session("second")
    store.finish_session(a, "done")
    store.finish_session(b, "failed")
    items = store.list_history()
    assert {i["id"] for i in items} == {a, b}
    assert len(items) == 2
    c = store.create_session("third-running")
    assert c not in [i["id"] for i in store.list_history()]


@pytest.mark.parametrize("limit,expected_count", [(0, 5), (-1, 1), (1, 1), (2, 2), (200, 5), (999, 5)])
def test_list_history_limit_clamped(store, limit, expected_count):
    for i in range(5):
        sid = store.create_session(f"task {i}")
        store.finish_session(sid, "done")
    assert len(store.list_history(limit)) <= expected_count


def test_add_messages_updates_session_fields(store):
    sid = store.create_session("task")
    store.add_message(sid, "user", "first")
    store.add_message(sid, "assistant", "reply")
    store.add_message(sid, "user", "second")
    detail = store.get_detail(sid)
    assert [m["role"] for m in detail["messages"]] == ["user", "assistant", "user"]
    assert [m["text"] for m in detail["messages"]] == ["first", "reply", "second"]
    assert detail["session"]["userText"] == "second"
    assert detail["session"]["assistantText"] == "reply"


def test_add_action_increments_steps_and_detail(store):
    sid = store.create_session("task")
    for i in range(3):
        store.add_action(sid, f"click {i} 1", "done", f"detail {i}")
    detail = store.get_detail(sid)
    assert detail["session"]["steps"] == 3
    assert [a["command"] for a in detail["actions"]] == ["click 0 1", "click 1 1", "click 2 1"]
    assert [a["detail"] for a in detail["actions"]] == ["detail 0", "detail 1", "detail 2"]


def test_add_screenshot_resizes_and_records(store):
    sid = store.create_session("task")
    image = Image.new("RGB", (1920, 1080), (10, 20, 30))
    rel = store.add_screenshot(sid, 1, image)
    assert rel
    path = Path(store.data_dir) / rel
    assert path.is_file()
    with Image.open(path) as saved:
        assert saved.width == 960
        assert saved.height == 540
        assert saved.format == "JPEG"


def test_get_detail_nonexistent_returns_none(store):
    assert store.get_detail("nope") is None


def test_clear_history_removes_sessions_and_files(store):
    sid = store.create_session("task")
    store.finish_session(sid, "done")
    store.add_message(sid, "user", "x")
    store.add_action(sid, "click 1 2", "done")
    store.add_screenshot(sid, 1, Image.new("RGB", (100, 100)))
    store.clear_history()
    assert store.list_history() == []
    assert store.get_detail(sid) is None
    assert not (Path(store.data_dir) / "sessions").exists()
    assert not (Path(store.data_dir) / "screenshots").exists()


@pytest.mark.parametrize(
    "text,expected",
    [
        ("", None),
        ("   ", None),
        (None, None),
        ("a", "a"),
        ("  a   b  ", "a b"),
        ("x" * 600, "x" * 500),
    ],
)
def test_add_memory_normalization_and_limits(store, text, expected):
    mid = store.add_memory(text)
    if expected is None:
        assert mid is None
        assert store.list_memory() == []
    else:
        assert mid is not None
        assert store.list_memory()[0]["text"] == expected


def test_add_memory_dedup_exact(store):
    assert store.add_memory("hello world") is not None
    assert store.add_memory("hello world") is None
    assert store.add_memory("Hello world") is not None


@pytest.mark.parametrize(
    "kind,source,stored_kind",
    [
        ("fact", "auto", "fact"),
        ("preference", "tool", "preference"),
        ("x" * 50, "s" * 50, "x" * 24),
    ],
)
def test_memory_kind_and_source_truncation(store, kind, source, stored_kind):
    store.add_memory("text", kind=kind, source=source)
    with store._db:
        row = store._db.execute("SELECT kind,source FROM memory").fetchone()
    assert row["kind"] == stored_kind
    assert len(row["source"]) <= 32


def test_list_memory_order_and_limit(store):
    for i in range(6):
        store.add_memory(f"memory {i}")
    assert [m["text"] for m in store.list_memory(3)] == ["memory 5", "memory 4", "memory 3"]
    assert len(store.list_memory(999)) == 6


def test_recent_memory_limit_and_order(store):
    for i in range(15):
        store.add_memory(f"m{i}")
    recent = store.recent_memory(5)
    assert len(recent) == 5
    assert recent[0] == "m14"


def test_delete_memory(store):
    mid = store.add_memory("one")
    assert store.delete_memory(mid) is True
    assert store.delete_memory(mid) is False
    assert store.delete_memory("bad") is False
    assert store.delete_memory(None) is False  # type: ignore[arg-type]


def test_clear_memory(store):
    store.add_memory("one")
    store.add_memory("two")
    store.clear_memory()
    assert store.list_memory() == []


@pytest.mark.parametrize(
    "keyword,expected_count",
    [
        ("apple", 2),
        ("APPLE", 2),
        ("banana", 1),
        ("", 4),
        ("none", 0),
        ("%", 0),
        ("_", 0),
        ("app", 2),
    ],
)
def test_search_memory_keyword(store, keyword, expected_count):
    for text in ["apple pie", "green apple", "banana", "cherry"]:
        store.add_memory(text)
    assert len(store.search_memory(keyword, 50)) == expected_count


def test_search_memory_escapes_like_wildcards(store):
    store.add_memory("100% done")
    store.add_memory("1000 done")
    assert [r["text"] for r in store.search_memory("100%")] == ["100% done"]


def test_recall_history_empty_and_keyword(store):
    assert "暂无历史会话" in store.recall_history()
    assert "没有找到" in store.recall_history("zzzz")
    a = store.create_session("整理桌面上的会议纪要")
    store.finish_session(a, "done")
    store.add_message(a, "assistant", "已整理三条要点")
    store.add_action(a, "click 100 100", "done")
    b = store.create_session("画一颗爱心")
    store.finish_session(b, "done")
    text = store.recall_history("会议纪要")
    assert "整理桌面上的会议纪要" in text
    assert "已整理三条要点" in text
    assert "click 100 100" in text
    assert "画一颗爱心" not in text
    text2 = store.recall_history("")
    assert "整理桌面上的会议纪要" in text2 and "画一颗爱心" in text2


def test_recall_history_limits(store):
    for i in range(25):
        sid = store.create_session(f"task number {i}")
        store.finish_session(sid, "done")
    text = store.recall_history("task", 3)
    assert text.count("## ") == 3


@pytest.mark.parametrize(
    "args,expected_deleted",
    [
        ((0, 1024), 2),  # all older than 0 days
        ((7, 1024), 1),
    ],
)
def test_cleanup_screenshots_age(store, args, expected_deleted):
    root = Path(store.data_dir) / "screenshots"
    root.mkdir()
    now = time.time()
    for i in range(2):
        path = root / f"old{i}.jpg"
        path.write_bytes(b"x" * 100)
        # Keep both mtimes away from the age cutoff itself: the recent file is
        # an hour old, not created "right now".  With max_age_days=0 the cutoff
        # is taken inside cleanup_screenshots() a few microseconds after
        # ``now``; a file stamped at ``now`` can compare equal to that cutoff
        # on coarse filesystems/clocks and survive (Windows timestamp
        # granularity), which made the expected deletion count flaky.
        stamp = now - (10 * 86400 if i == 0 else 3600)
        os.utime(path, (stamp, stamp))
    result = store.cleanup_screenshots(max_age_days=args[0], max_total_bytes=args[1])
    assert result["deleted"] == expected_deleted


def test_cleanup_screenshots_total_size(store):
    root = Path(store.data_dir) / "screenshots"
    root.mkdir()
    now = time.time()
    for i, size in enumerate([600, 600, 600]):
        path = root / f"f{i}.jpg"
        path.write_bytes(b"x" * size)
        stamp = now - (100 - i * 10)
        os.utime(path, (stamp, stamp))
    result = store.cleanup_screenshots(max_age_days=7, max_total_bytes=1000)
    assert result["deleted"] >= 1
    assert sum(p.stat().st_size for p in root.rglob("*.jpg")) <= 1000


def test_cleanup_screenshots_no_dir(store):
    assert store.cleanup_screenshots() == {"deleted": 0, "freedBytes": 0}


def test_running_session_recovers_as_stopped_on_reopen(tmp_path):
    h = HistoryStore(tmp_path)
    sid = h.create_session("interrupted")
    h.close()
    h2 = HistoryStore(tmp_path)
    try:
        assert h2.get_detail(sid)["session"]["status"] == "stopped"
        assert sid in [i["id"] for i in h2.list_history()]
    finally:
        h2.close()
