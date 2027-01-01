from __future__ import annotations

import pytest

from app.guard import (
    ALLOW,
    APPROVAL,
    DENY,
    GuardItem,
    approval_message,
    classify,
    describe_denials,
    evaluate,
    policy_fingerprint,
)


def ui(verb, **args):
    return GuardItem(kind="ui", verb=verb, args=args)


def tool(name, **args):
    return GuardItem(kind="tool", verb=name, args=args)


def test_policy_fingerprint_is_stable():
    assert policy_fingerprint() == "reskydive-guard/2026-12-31.1/fail-closed"


@pytest.mark.parametrize(
    "verb,kind",
    [
        ("say", "text"),
        ("done", "text"),
        ("noop", "text"),
        ("escalate", "text"),
        ("ask", "text"),
        ("ask", "question"),
        ("pen", "overlay"),
        ("marker", "overlay"),
        ("label", "overlay"),
        ("caption", "overlay"),
        ("clear", "overlay"),
    ],
)
def test_presentation_verbs_are_allowed(verb, kind):
    decision = classify(GuardItem(kind=kind, verb=verb))
    assert decision.outcome == ALLOW
    assert decision.category == "read_only"


@pytest.mark.parametrize(
    "verb",
    [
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
    ],
)
def test_gui_verbs_always_need_approval(verb):
    decision = classify(ui(verb))
    assert decision.outcome == APPROVAL
    assert decision.requires_approval
    assert decision.category == "side_effect"
    assert "确认" in decision.reason or "状态" in decision.reason


@pytest.mark.parametrize("verb", ["circle", "ellipse"])
def test_bare_shapes_fail_closed_without_overlay_metadata(verb):
    decision = classify(ui(verb))
    assert decision.outcome == APPROVAL


@pytest.mark.parametrize("verb", ["unknown", "explode", "screenshot", "plan"])
def test_unknown_ui_verbs_are_denied(verb):
    decision = classify(ui(verb))
    assert decision.outcome == DENY
    assert decision.category == "unknown"


@pytest.mark.parametrize(
    "name,args",
    [
        ("plan", {"plan": "x"}),
        ("update_plan", {"plan": "x"}),
        ("recall", {"query": "x"}),
        ("recall_history", {"query": "x"}),
    ],
)
def test_read_only_tools_are_allowed(name, args):
    decision = classify(tool(name, **args))
    assert decision.outcome == ALLOW
    assert decision.category == "read_only"


@pytest.mark.parametrize("cmd", ["echo hi", "del x", "powershell -c dir", ""])
def test_run_bash_always_requires_approval(cmd):
    decision = classify(tool("run_bash", command=cmd))
    assert decision.outcome == APPROVAL
    assert decision.category == "side_effect"


@pytest.mark.parametrize("text", ["user likes tea", "", "x" * 5000])
def test_remember_requires_approval(text):
    decision = classify(tool("remember", text=text))
    assert decision.outcome == APPROVAL


@pytest.mark.parametrize(
    "action",
    ["snapshot", "screenshot", "wait", "close", "SNAPSHOT", " snapshot "],
)
def test_safe_browser_actions_are_allowed(action):
    decision = classify(tool("browser", action=action))
    assert decision.outcome == ALLOW
    assert decision.category == "read_only"


@pytest.mark.parametrize(
    "action",
    ["open", "click", "type", "press", "OPEN", " click "],
)
def test_risky_browser_actions_require_approval(action):
    decision = classify(tool("browser", action=action))
    assert decision.outcome == APPROVAL
    assert decision.category == "side_effect"


@pytest.mark.parametrize("action", ["", "download", "eval", "javascript", "navigate", None])
def test_unknown_browser_actions_are_denied(action):
    decision = classify(tool("browser", action=action))
    assert decision.outcome == DENY


@pytest.mark.parametrize("name", ["mystery", "shell", "python", "read_file", "write_file"])
def test_unknown_tools_are_denied(name):
    decision = classify(tool(name, x=1))
    assert decision.outcome == DENY
    assert decision.category == "unknown"


@pytest.mark.parametrize("kind", ["weird", "", "Approve", "tool_call"])
def test_unknown_item_kinds_are_denied(kind):
    decision = classify(GuardItem(kind=kind, verb="click"))
    assert decision.outcome == DENY


def test_wait_is_safe_and_move_is_not():
    assert classify(ui("wait", ms=1)).outcome == ALLOW
    assert classify(ui("move", x=1, y=2)).outcome == APPROVAL


def test_evaluate_empty_batch():
    batch = evaluate([])
    assert not batch.needs_approval
    assert batch.decisions == ()
    assert approval_message(batch) == "Reskydive 想执行下面的操作，请确认是否允许。"


def test_evaluate_mixed_batch_keeps_order_and_partitions():
    items = [
        tool("plan", plan="do it"),
        ui("click", x=10, y=20),
        tool("run_bash", command="echo hi"),
        tool("recall", query="x"),
        ui("move", x=1, y=2),
    ]
    batch = evaluate(items)
    assert [d.outcome for d in batch.decisions] == [ALLOW, APPROVAL, APPROVAL, ALLOW, APPROVAL]
    assert len(batch.approvals) == 3
    assert len(batch.allowed) == 2
    assert not batch.denied
    assert batch.needs_approval


def test_evaluate_unique_denied_items():
    batch = evaluate([tool("mystery"), ui("click"), tool("browser", action="eval")])
    assert [d.outcome for d in batch.denied] == [DENY, DENY]
    assert "mystery" in describe_denials(batch)


def test_approval_detail_shows_full_labels():
    long_label = "run_bash " + "x" * 600
    items = [GuardItem(kind="tool", verb="run_bash", args={"command": f"echo {i}"}, raw=long_label) for i in range(45)]
    batch = evaluate(items)
    detail = batch.approval_detail()
    assert detail.startswith("1. [run] run_bash ")
    assert long_label in detail
    assert detail.count("run_bash ") == 45
    assert len(detail) > len(long_label) * 2
    capped = batch.approval_detail(max_lines=10, max_chars=2000)
    assert capped.startswith("1. [run] run_bash ")
    assert "… 另有 35 项" in capped
    assert len(capped) <= 2000


def test_approval_detail_keeps_long_label_untruncated_by_default():
    item = GuardItem(kind="ui", verb="type", args={"text": "x" * 700}, raw="type " + "y" * 700)
    batch = evaluate([item])
    detail = batch.approval_detail()
    assert detail == "1. [send] type " + "y" * 700
    assert detail.endswith("y" * 700)


def test_approval_message_uses_ask_text_when_present():
    item = ui("click", x=1, y=2)
    batch = evaluate([item])
    assert approval_message(batch, ask_text="  确认删除吗？ ") == "确认删除吗？"
    assert approval_message(batch, ask_text=" ") == "Reskydive 想执行下面的操作，请确认是否允许。"


def test_approval_message_count_plural():
    batch = evaluate([ui("click"), tool("run_bash", command="x")])
    assert "2 项" in approval_message(batch)


def test_duplicate_actions_are_not_deduplicated_by_guard():
    batch = evaluate([ui("click", x=1, y=1), ui("click", x=1, y=1)])
    assert len(batch.approvals) == 2


def test_labels_use_raw_otherwise_repr():
    assert GuardItem(kind="ui", verb="click", raw="click 1 2").label() == "click 1 2"
    assert "click" in GuardItem(kind="ui", verb="click", args={"x": 1}).label()


@pytest.mark.parametrize("bad", [None, "click", {"kind": "ui", "verb": "click"}])
def test_classify_rejects_non_items(bad):
    with pytest.raises(TypeError):
        classify(bad)


def test_all_desktop_safe_verbs_are_covered():
    for verb in ("say", "done", "noop", "escalate", "wait"):
        assert classify(ui(verb)).outcome == ALLOW


def test_every_risky_browser_action_and_safe_action():
    for action in ("open", "click", "type", "press"):
        assert classify(tool("browser", action=action)).outcome == APPROVAL
    for action in ("snapshot", "screenshot", "wait", "close"):
        assert classify(tool("browser", action=action)).outcome == ALLOW


@pytest.mark.parametrize("ask", ["", "please", "确认", "x" * 1000])
def test_ask_text_never_changes_outcome(ask):
    batch = evaluate([GuardItem(kind="text", verb="ask", raw=ask)])
    assert batch.needs_approval is False
    assert batch.decisions[0].outcome == ALLOW


def test_guard_batch_is_immutable_tuple():
    batch = evaluate([ui("click")])
    assert isinstance(batch.decisions, tuple)
    assert isinstance(batch.approvals, tuple)
    assert isinstance(batch.allowed, tuple)


def test_many_actions_parametrized_matrix():
    verbs = ["click", "type", "run_bash", "remember", "browser", "plan", "recall", "say", "pen"]
    outcomes = {
        "click": APPROVAL,
        "type": APPROVAL,
        "run_bash": APPROVAL,
        "remember": APPROVAL,
        "browser": DENY,
        "plan": ALLOW,
        "recall": ALLOW,
        "say": ALLOW,
        "pen": ALLOW,
    }
    for verb in verbs:
        item = tool(verb) if verb in {"run_bash", "remember", "browser", "plan", "recall"} else ui(verb)
        decision = classify(item)
        if verb == "browser":
            assert decision.outcome == DENY
        elif verb == "pen":
            assert decision.outcome == ALLOW
        else:
            assert decision.outcome == outcomes[verb]
