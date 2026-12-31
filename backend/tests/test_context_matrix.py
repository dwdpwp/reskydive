"""Parameterized tests for context accounting and compaction invariants."""

from __future__ import annotations

import pytest

from app.context import (
    IMAGE_TOKENS,
    ContextWindow,
    estimate_content_tokens,
    estimate_message_tokens,
    estimate_text_tokens,
)


@pytest.mark.parametrize(
    "text,minimum,maximum",
    [
        ("", 0, 0),
        ("a", 1, 2),
        ("hello world", 2, 5),
        ("你好", 2, 3),
        ("你好世界", 4, 5),
        ("hello 你好", 3, 8),
        ("\n\t ", 1, 2),
        ("x" * 100, 20, 40),
        ("中" * 50, 45, 60),
    ],
)
def test_estimate_text_bounds(text, minimum, maximum):
    value = estimate_text_tokens(text)
    assert minimum <= value <= maximum


@pytest.mark.parametrize("count", [0, 1, 2, 5])
def test_estimate_images(count):
    content = [{"type": "text", "text": "screen"}] + [
        {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,AA"}} for _ in range(count)
    ]
    assert estimate_content_tokens(content) == estimate_text_tokens("screen") + count * IMAGE_TOKENS


@pytest.mark.parametrize(
    "content",
    [
        "text",
        [{"type": "text", "text": "x"}, "y"],
        {"type": "text", "text": "z"},
        None,
        0,
    ],
)
def test_estimate_content_variants(content):
    assert estimate_content_tokens(content) >= 0


@pytest.mark.parametrize("role", ["user", "assistant", "tool", "system"])
def test_estimate_message_roles(role):
    msg = {"role": role, "content": "abc"}
    assert estimate_message_tokens(msg) > estimate_text_tokens("abc")


@pytest.mark.parametrize("calls", [0, 1, 2, 5])
def test_estimate_tool_calls(calls):
    msg = {
        "role": "assistant",
        "content": "",
        "tool_calls": [
            {"id": f"c{i}", "type": "function", "function": {"name": "desktop", "arguments": '{"action":"click"}'}}
            for i in range(calls)
        ],
    }
    base = estimate_message_tokens({"role": "assistant", "content": ""})
    assert estimate_message_tokens(msg) >= base + calls * 8


@pytest.mark.parametrize(
    "limit,high,low",
    [
        (512, 0.5, 0.1),
        (4096, 0.8, 0.4),
        (131072, 0.9, 0.5),
        (100, 0.99, 0.9),
    ],
)
def test_water_marks_are_bounded(limit, high, low):
    ctx = ContextWindow(limit, high_water=high, low_water=low)
    assert 0 < ctx.target_tokens < ctx.high_water_tokens <= ctx.budget_tokens
    assert ctx.limit_tokens >= 256


@pytest.mark.parametrize("count", [1, 2, 3, 5, 10, 20])
def test_snapshot_has_system_first(count):
    ctx = ContextWindow(4096)
    ctx.set_system("SYS")
    for i in range(count):
        ctx.add_user(f"u{i}")
        ctx.add_assistant(f"a{i}")
    snap = ctx.snapshot()
    assert snap[0] == {"role": "system", "content": "SYS"}
    assert len(snap) == count * 2 + 1
    assert [m["role"] for m in snap[1:3]] == ["user", "assistant"]


@pytest.mark.parametrize("with_system", [True, False])
def test_tokens_include_or_exclude_system(with_system):
    ctx = ContextWindow(4096)
    if with_system:
        ctx.set_system("system text")
    ctx.add_user("hello")
    base = estimate_message_tokens({"role": "user", "content": "hello"})
    expected = base + (estimate_text_tokens("system text") if with_system else 0)
    assert ctx.tokens() == expected


@pytest.mark.parametrize("limit", [300, 500, 800, 1200, 2000])
def test_compaction_always_terminates_and_reduces(limit):
    ctx = ContextWindow(limit, reserve_tokens=50, high_water=0.75, low_water=0.4)
    ctx.set_system("SYS")
    for i in range(60):
        ctx.add_user(f"用户消息 {i} " + "内容" * 8)
        ctx.add_assistant(f"助手回复 {i} " + "说明" * 8)
    before = ctx.tokens()
    assert ctx.compact()
    after = ctx.tokens()
    assert after < before
    assert ctx.messages()[0]["role"] == "user"
    assert ctx.messages()[-1]["role"] == "assistant"


@pytest.mark.parametrize("tool_runs", [1, 2, 4, 8])
def test_compaction_keeps_tool_pairs_intact(tool_runs):
    ctx = ContextWindow(1200, reserve_tokens=100, high_water=0.7, low_water=0.4)
    ctx.set_system("SYS")
    for i in range(tool_runs):
        ctx.add_user(f"turn {i} " + "x" * 80)
        cid = f"call_{i}"
        ctx.add_assistant(
            "thinking " + "y" * 60,
            [{"id": cid, "type": "function", "function": {"name": "desktop", "arguments": "{}"}}],
        )
        ctx.add_tool(cid, "desktop", "result " + "z" * 80)
        ctx.add_assistant("done " + "w" * 60)
    if ctx.compact_if_needed():
        msgs = ctx.messages()
        assert msgs[0]["role"] == "user"
        assert msgs[0]["content"].startswith("[较早对话的压缩摘要")
        tool_ids = {m["tool_call_id"] for m in msgs if m.get("role") == "tool"}
        call_ids = {c["id"] for m in msgs for c in (m.get("tool_calls") or [])}
        assert tool_ids <= call_ids


@pytest.mark.parametrize("images", [0, 1, 3])
def test_image_tokens_accounted_in_compaction(images):
    ctx = ContextWindow(2000, reserve_tokens=100, high_water=0.7, low_water=0.4)
    ctx.set_system("SYS")
    jpegs = [b"fakejpeg"] * images
    for i in range(20):
        ctx.add_user(f"turn {i} " + "内容" * 50, images=jpegs if i < 3 else None)
        ctx.add_assistant("回复 " + "说明" * 50)
    before = ctx.tokens()
    if before > ctx.high_water_tokens:
        assert ctx.compact_if_needed()
        assert ctx.tokens() < before


@pytest.mark.parametrize("text_chars", [0, 10, 100, 500, 2000])
def test_summary_is_bounded(text_chars):
    ctx = ContextWindow(700, reserve_tokens=50, high_water=0.6, low_water=0.3, max_summary_chars=500)
    ctx.set_system("SYS")
    for i in range(30):
        ctx.add_user("u" * text_chars + f" {i}")
        ctx.add_assistant("a" * max(1, text_chars // 2) + f" {i}")
    if ctx.compact_if_needed():
        summary = ctx.messages()[0]["content"]
        assert len(summary) <= 500 + 250


@pytest.mark.parametrize("bad_water", [(0.99, 0.1), (0.6, 0.59), (2, -1)])
def test_water_mark_coercion(bad_water):
    ctx = ContextWindow(1024, high_water=bad_water[0], low_water=bad_water[1])
    assert ctx.low_water < ctx.high_water
    assert ctx.target_tokens < ctx.high_water_tokens


def test_compaction_noop_below_high_water():
    ctx = ContextWindow(8000)
    ctx.add_user("hello")
    assert ctx.compact_if_needed() is False
    assert ctx.compactions == 0


def test_compaction_single_message_cannot_reduce():
    ctx = ContextWindow(300, reserve_tokens=0, high_water=0.5, low_water=0.2)
    ctx.add_user("x" * 5000)
    assert ctx.compact() is False


def test_compaction_respects_user_boundaries():
    ctx = ContextWindow(500, reserve_tokens=0, high_water=0.5, low_water=0.3)
    for i in range(20):
        ctx.add_user(f"user {i} " + "x" * 20)
        ctx.add_assistant(f"assistant {i} " + "y" * 20)
    assert ctx.compact()
    msgs = ctx.messages()
    assert len(msgs) > 1
    assert msgs[1]["role"] == "user"
    assert all(m["role"] != "tool" for m in msgs[:2])


def test_reset_clears_messages_and_stats():
    ctx = ContextWindow(2000)
    ctx.set_system("SYS")
    ctx.add_user("x" * 1000)
    ctx.reset()
    assert ctx.messages() == []
    assert ctx.stats()["messages"] == 0
    assert ctx.stats()["compactions"] == 0
    assert "messages" in ctx.describe()


def test_remove_last_returns_message():
    ctx = ContextWindow(1000)
    ctx.add_user("one")
    ctx.add_assistant("two")
    assert ctx.remove_last()["role"] == "assistant"
    assert ctx.remove_last()["content"] == "one"
    assert ctx.remove_last() is None


def test_context_empty_snapshot():
    ctx = ContextWindow(1000)
    assert ctx.snapshot() == []
    ctx.set_system("S")
    assert ctx.snapshot() == [{"role": "system", "content": "S"}]
