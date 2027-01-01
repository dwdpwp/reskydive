"""Parameterized guard policy tests: deterministic, fail-closed behaviour."""

from __future__ import annotations

import unittest

import pytest

from app.guard import (
    ALLOW,
    APPROVAL,
    DENY,
    GuardBatch,
    GuardItem,
    approval_message,
    classify,
    describe_denials,
    evaluate,
    policy_fingerprint,
)

SAFE_UI_VERBS = ["say", "done", "noop", "escalate", "wait", "ask", "pen", "marker", "label", "caption", "clear"]
APPROVAL_UI_VERBS = [
    "click",
    "double_click",
    "right_click",
    "move",
    "drag",
    "stroke",
    "scroll",
    "mouse_down",
    "mouse_up",
    "type",
    "press",
    "hotkey",
    "open_app",
    "open_url",
    "remember",
    "run_bash",
    "browser",
    "circle",
    "ellipse",
]
UNKNOWN_VERBS = ["", "plan", "recall", "evil", "delete_everything", "exec", "shell"]
OVERLAY_VERBS_ALL = ["pen", "marker", "circle", "ellipse", "label", "caption", "clear"]
TEXT_VERBS_ALL = ["say", "done", "noop", "escalate", "ask"]
TOOL_SAFE = ["plan", "update_plan", "recall", "recall_history"]
BROWSER_SAFE = ["snapshot", "screenshot", "wait", "close"]
BROWSER_RISKY = ["open", "click", "type", "press"]


@pytest.mark.parametrize("verb", SAFE_UI_VERBS)
def test_ui_safe_verbs_are_allowed(verb):
    d = classify(GuardItem("ui", verb, {}, verb))
    assert d.outcome == ALLOW
    assert d.category == "read_only"
    assert d.allowed and not d.requires_approval and not d.denied


@pytest.mark.parametrize("verb", APPROVAL_UI_VERBS)
def test_ui_side_effect_verbs_require_approval(verb):
    d = classify(GuardItem("ui", verb, {}, verb))
    assert d.outcome == APPROVAL
    assert d.category == "side_effect"
    assert d.requires_approval and not d.denied and not d.allowed


@pytest.mark.parametrize("verb", UNKNOWN_VERBS)
def test_ui_unknown_verbs_are_denied(verb):
    d = classify(GuardItem("ui", verb, {}, verb or "empty"))
    assert d.outcome == DENY
    assert d.category == "unknown"


@pytest.mark.parametrize("verb", TEXT_VERBS_ALL)
def test_text_kind_allows_only_text_verbs(verb):
    d = classify(GuardItem("text", verb, {}, verb))
    assert d.outcome == ALLOW
    assert d.category == "read_only"


@pytest.mark.parametrize("verb", ["click", "run_bash", "remember", "browser", "evil", "pen"])
def test_text_kind_denies_non_text_verbs(verb):
    d = classify(GuardItem("text", verb, {}, verb))
    assert d.outcome == DENY


@pytest.mark.parametrize("verb", OVERLAY_VERBS_ALL)
def test_overlay_kind_allows_drawing_verbs(verb):
    d = classify(GuardItem("overlay", verb, {}, verb))
    assert d.outcome == ALLOW
    assert d.category == "read_only"


@pytest.mark.parametrize("verb", ["click", "type", "run_bash", "say", "evil", ""])
def test_overlay_kind_denies_non_overlay_verbs(verb):
    d = classify(GuardItem("overlay", verb, {}, verb or "empty"))
    assert d.outcome == DENY


@pytest.mark.parametrize("verb", ["anything", "click", "evil", ""])
def test_question_kind_is_allowed_but_never_an_approval(verb):
    d = classify(GuardItem("question", verb, {}, verb or "empty"))
    assert d.outcome == ALLOW
    assert d.category == "read_only"


@pytest.mark.parametrize("name", TOOL_SAFE)
def test_safe_tools_allowed(name):
    d = classify(GuardItem("tool", name, {}, name))
    assert d.outcome == ALLOW


@pytest.mark.parametrize("name", ["run_bash", "remember"])
def test_side_effect_tools_require_approval(name):
    d = classify(GuardItem("tool", name, {}, name))
    assert d.outcome == APPROVAL


@pytest.mark.parametrize("action", BROWSER_SAFE)
def test_browser_safe_actions_allowed(action):
    d = classify(GuardItem("tool", "browser", {"action": action}, f"browser {action}"))
    assert d.outcome == ALLOW


@pytest.mark.parametrize("action", BROWSER_RISKY)
def test_browser_risky_actions_require_approval(action):
    d = classify(GuardItem("tool", "browser", {"action": action}, f"browser {action}"))
    assert d.outcome == APPROVAL


@pytest.mark.parametrize("action", ["", "eval", "execute", "unknown", "download"])
def test_browser_unknown_actions_denied(action):
    d = classify(GuardItem("tool", "browser", {"action": action}, "browser"))
    assert d.outcome == DENY


@pytest.mark.parametrize("name", ["evil_tool", "shell", "exec", "write_file", "plan?", "unknown"])
def test_unknown_tools_denied(name):
    d = classify(GuardItem("tool", name, {}, name))
    assert d.outcome == DENY


@pytest.mark.parametrize("kind", ["", "system", "admin", "weird", "None", "unknown"])
def test_unknown_kinds_fail_closed(kind):
    d = classify(GuardItem(kind, "say", {}, "x"))
    assert d.outcome == DENY


def test_classify_rejects_non_guard_item():
    with pytest.raises(TypeError):
        classify({"kind": "ui", "verb": "click"})  # type: ignore[arg-type]


def test_browser_action_case_insensitive_and_aliases():
    assert classify(GuardItem("tool", "browser", {"action": "OPEN"}, "")).outcome == APPROVAL
    assert classify(GuardItem("tool", "browser", {"action": " Snapshot "}, "")).outcome == ALLOW
    # args fallback keys are checked for browser action.
    assert classify(GuardItem("tool", "browser", {"op": "click"}, "")).outcome == APPROVAL
    assert classify(GuardItem("tool", "browser", {"cmd": "close"}, "")).outcome == ALLOW


def test_guard_item_label_prefers_raw_then_tool_then_verb():
    assert GuardItem("ui", "click", {}, "click 1 2").label() == "click 1 2"
    assert GuardItem("tool", "run_bash", {"command": "dir"}).label().startswith("run_bash(")
    assert GuardItem("ui", "click").label() == "click"


def test_evaluate_preserves_order_and_partitions():
    items = [
        GuardItem("ui", "say", {}, "say hi"),
        GuardItem("ui", "click", {}, "click 1 2"),
        GuardItem("tool", "evil", {}, "evil"),
        GuardItem("question", "ask", {}, "ask?"),
    ]
    batch = evaluate(items)
    assert isinstance(batch, GuardBatch)
    assert [d.outcome for d in batch.decisions] == [ALLOW, APPROVAL, DENY, ALLOW]
    assert len(batch.approvals) == 1
    assert len(batch.allowed) == 2
    assert len(batch.denied) == 1
    assert batch.needs_approval


def test_empty_batch_has_no_approval():
    batch = evaluate([])
    assert not batch.needs_approval
    assert batch.approvals == () and batch.allowed == () and batch.denied == ()


@pytest.mark.parametrize("count", [1, 2, 3, 5, 10])
def test_approval_message_singular_plural(count):
    items = [GuardItem("ui", "click", {}, f"click {i} 1") for i in range(count)]
    batch = evaluate(items)
    msg = approval_message(batch)
    if count == 1:
        assert "想执行下面的操作" in msg
    else:
        assert f"{count} 项操作" in msg


def test_approval_message_uses_ask_text():
    batch = evaluate([GuardItem("ui", "click", {}, "click 1 1")])
    assert approval_message(batch, ask_text="允许吗？") == "允许吗？"
    assert approval_message(batch, ask_text="   ") != "允许吗？"
    long = "长" * 500
    assert len(approval_message(batch, ask_text=long)) == 240


@pytest.mark.parametrize("count", [1, 2, 3, 10, 39, 40, 41, 50])
def test_approval_detail_numbering_and_overflow(count):
    batch = evaluate([GuardItem("ui", "click", {}, f"click {i} 1") for i in range(count)])
    detail = batch.approval_detail(max_lines=40)
    lines = detail.splitlines()
    if count <= 40:
        assert len(lines) == count
        assert lines[0] == "1. [move] click 0 1"
    else:
        assert "另有" in detail
        assert len(lines) == 41


def test_approval_detail_shows_full_labels_and_optional_total_chars():
    items = [GuardItem("ui", "click", {}, "x" * 300) for _ in range(3)]
    batch = evaluate(items)
    detail = batch.approval_detail()
    lines = detail.splitlines()
    assert len(lines) == 3
    assert lines[0] == "1. [move] " + "x" * 300
    assert all(len(line) > 300 for line in lines)
    huge = batch.approval_detail(max_chars=20)
    assert len(huge) <= 20
    assert huge.endswith("…")


def test_describe_denials_lists_reasons():
    batch = evaluate(
        [
            GuardItem("tool", "evil", {}, "evil"),
            GuardItem("tool", "browser", {"action": "nope"}, "browser nope"),
        ]
    )
    text = describe_denials(batch)
    assert "evil" in text
    assert "默认拒绝" in text or "未知" in text
    assert len(text.splitlines()) <= 20


def test_policy_fingerprint_is_stable_and_versioned():
    assert policy_fingerprint() == "reskydive-guard/2026-12-31.1/fail-closed"
    assert policy_fingerprint() == policy_fingerprint()


@pytest.mark.parametrize("kind", ["ui", "tool", "overlay", "text", "question"])
def test_every_decision_is_immutable_dataclass(kind):
    d = classify(GuardItem(kind, "say", {}, "say"))
    with pytest.raises(Exception):
        d.outcome = "allow"  # type: ignore[misc]


if __name__ == "__main__":
    unittest.main()
