"""reviewMode and effect-category policy tests for the guard."""

from __future__ import annotations

import pytest

from app.guard import (
    ALLOW,
    APPROVAL,
    DENY,
    UNKNOWN,
    GuardItem,
    classify,
    default_effect,
    evaluate,
    resolve_effect,
)


def ui(verb: str, effect=None, **args) -> GuardItem:
    return GuardItem("ui", verb, args, effect=effect)


def tool(name: str, effect=None, **args) -> GuardItem:
    return GuardItem("tool", name, args, effect=effect)


@pytest.mark.parametrize(
    ("verb", "effect"),
    [
        ("say", "none"),
        ("done", "none"),
        ("noop", "none"),
        ("escalate", "none"),
        ("ask", "none"),
        ("wait", "none"),
        ("move", "move"),
        ("click", "move"),
        ("double_click", "move"),
        ("right_click", "move"),
        ("mouse_down", "move"),
        ("mouse_up", "move"),
        ("drag", "move"),
        ("scroll", "move"),
        ("stroke", "move"),
        ("open_app", "move"),
        ("open_url", "move"),
        ("circle", "move"),
        ("ellipse", "move"),
        ("type", "send"),
        ("press", "send"),
        ("hotkey", "send"),
        ("remember", "send"),
        ("run_bash", "run"),
        ("browser", "move"),
        ("explode", "unknown"),
    ],
)
def test_default_effect_desktop_verbs(verb, effect):
    assert default_effect(ui(verb)) == effect


@pytest.mark.parametrize(
    ("name", "effect"),
    [
        ("plan", "none"),
        ("update_plan", "none"),
        ("recall", "none"),
        ("recall_history", "none"),
        ("remember", "send"),
        ("run_bash", "run"),
        ("mystery", "unknown"),
    ],
)
def test_default_effect_tools(name, effect):
    assert default_effect(tool(name)) == effect


@pytest.mark.parametrize(
    ("action", "effect"),
    [
        ("snapshot", "none"),
        ("screenshot", "none"),
        ("wait", "none"),
        ("close", "none"),
        ("open", "move"),
        ("click", "move"),
        ("type", "send"),
        ("press", "send"),
        ("eval", "unknown"),
    ],
)
def test_default_effect_browser_actions(action, effect):
    assert default_effect(tool("browser", action=action)) == effect


def test_default_effect_text_overlay_question_and_unknown():
    assert default_effect(GuardItem("text", "say", {}, "say hi")) == "none"
    assert default_effect(GuardItem("question", "ask", {}, "ask?")) == "none"
    assert default_effect(GuardItem("overlay", "pen", {}, "pen 1 1")) == "none"
    assert default_effect(GuardItem("weird", "click", {}, "x")) == "unknown"


@pytest.mark.parametrize("effect", [None, "", "  "])
def test_absent_or_blank_effect_uses_default(effect):
    assert resolve_effect(ui("click", effect=effect)) == ("move", False)
    assert resolve_effect(ui("run_bash", effect=effect)) == ("run", False)


@pytest.mark.parametrize("effect", ["move", "move", "send", "pay", "delete", "run", "agree"])
def test_declared_effect_can_raise_risk(effect):
    item = ui("wait", effect=effect)
    decision = classify(item)
    assert decision.outcome == APPROVAL
    assert decision.effect == effect
    assert decision.category == "side_effect"


def test_declared_effect_cannot_lower_default_risk():
    assert resolve_effect(ui("click", effect="none")) == ("move", False)
    assert classify(ui("click", effect="none")).outcome == APPROVAL
    assert classify(ui("run_bash", effect="none")).outcome == APPROVAL
    assert classify(ui("run_bash", effect="none")).effect == "run"
    assert classify(tool("browser", action="type", effect="none")).outcome == APPROVAL
    assert classify(tool("browser", action="type", effect="none")).effect == "send"


def test_declared_effect_raises_browser_snapshot_and_safe_text():
    decision = classify(tool("browser", action="snapshot", effect="delete"))
    assert decision.outcome == APPROVAL
    assert decision.effect == "delete"
    text_decision = classify(GuardItem("text", "say", {}, "hi", effect="run"))
    assert text_decision.outcome == APPROVAL
    assert text_decision.effect == "run"


def test_declared_effect_higher_than_default_is_kept():
    decision = classify(ui("click", effect="delete"))
    assert decision.outcome == APPROVAL
    assert decision.effect == "delete"
    decision = classify(ui("type", effect="agree"))
    assert decision.effect == "agree"


@pytest.mark.parametrize(
    "bad",
    ["bogus", "read", "write", "nonee", 123, True, ["run"], {"effect": "run"}],
)
@pytest.mark.parametrize("mode", ["matters", "all", "never"])
def test_illegal_effect_is_denied_in_every_mode(bad, mode):
    for item in (ui("wait", effect=bad), ui("click", effect=bad), tool("run_bash", effect=bad)):
        decision = classify(item, review_mode=mode)
        assert decision.outcome == DENY
        assert decision.category == UNKNOWN
        assert decision.effect == "unknown"
        assert "非法 effect" in decision.reason


def test_effect_name_is_case_insensitive_and_trimmed():
    assert resolve_effect(ui("click", effect="  DELETE  ")) == ("delete", False)
    assert classify(ui("click", effect=" Delete ")).effect == "delete"


def test_review_mode_matters_is_default():
    assert classify(ui("click")).outcome == APPROVAL
    assert classify(ui("wait")).outcome == ALLOW
    assert classify(tool("plan")).outcome == ALLOW
    assert classify(tool("browser", action="snapshot")).outcome == ALLOW
    assert classify(GuardItem("text", "say", {}, "hi")).outcome == ALLOW


@pytest.mark.parametrize(
    "item",
    [
        ui("wait"),
        ui("click"),
        ui("run_bash"),
        tool("plan"),
        tool("recall"),
        tool("browser", action="snapshot"),
        tool("remember"),
        tool("run_bash"),
        GuardItem("overlay", "pen", {}, "pen 1 1"),
        GuardItem("overlay", "caption", {}, "caption hi"),
    ],
)
def test_review_mode_all_requires_approval_for_executables(item):
    decision = classify(item, review_mode="all")
    assert decision.outcome == APPROVAL
    assert not decision.denied


@pytest.mark.parametrize(
    "item",
    [
        GuardItem("text", "say", {}, "hi"),
        GuardItem("text", "done", {}, "done"),
        GuardItem("text", "noop", {}, "noop"),
        GuardItem("text", "escalate", {}, "why"),
        GuardItem("text", "ask", {}, "q"),
        GuardItem("question", "ask", {}, "q"),
    ],
)
def test_review_mode_all_does_not_gate_pure_text(item):
    assert classify(item, review_mode="all").outcome == ALLOW


def test_review_mode_all_pure_text_with_risky_effect_needs_approval():
    decision = classify(GuardItem("text", "say", {}, "hi", effect="delete"), review_mode="all")
    assert decision.outcome == APPROVAL
    assert decision.effect == "delete"


@pytest.mark.parametrize("mode", ["matters", "all", "never"])
@pytest.mark.parametrize(
    "item",
    [
        GuardItem("ui", "explode", {}, "explode"),
        tool("mystery"),
        tool("browser", action="eval"),
        GuardItem("overlay", "unknown_overlay", {}, "?"),
        GuardItem("text", "click", {}, "?"),
        GuardItem("weird", "say", {}, "?"),
    ],
)
def test_unknown_items_are_always_denied(item, mode):
    decision = classify(item, review_mode=mode)
    assert decision.outcome == DENY
    assert decision.category == UNKNOWN


def test_review_mode_never_allows_known_actions_without_approval():
    assert classify(ui("click"), review_mode="never").outcome == ALLOW
    assert classify(ui("run_bash"), review_mode="never").outcome == ALLOW
    assert classify(tool("remember"), review_mode="never").outcome == ALLOW
    assert classify(tool("browser", action="type"), review_mode="never").outcome == ALLOW
    assert classify(tool("plan"), review_mode="never").outcome == ALLOW


def test_invalid_review_mode_falls_back_to_matters():
    assert classify(ui("wait"), review_mode="bogus").outcome == ALLOW
    assert classify(ui("click"), review_mode="bogus").outcome == APPROVAL
    assert classify(ui("wait"), review_mode="sometimes").outcome == ALLOW
    assert classify(ui("wait"), review_mode="ALL").outcome == APPROVAL
    assert classify(ui("wait"), review_mode=" all ").outcome == APPROVAL
    assert classify(ui("click"), review_mode=None).outcome == APPROVAL


def test_evaluate_forwards_review_mode():
    batch = evaluate([ui("wait"), tool("plan"), GuardItem("text", "say", {}, "hi")], review_mode="all")
    assert [d.outcome for d in batch.decisions] == [APPROVAL, APPROVAL, ALLOW]
    batch = evaluate([ui("click"), tool("browser", action="open")], review_mode="never")
    assert [d.outcome for d in batch.decisions] == [ALLOW, ALLOW]
    assert batch.needs_approval is False


def test_approval_detail_shows_effect_and_full_long_command():
    long_command = "echo " + "a" * 600
    batch = evaluate(
        [
            GuardItem("tool", "run_bash", {"command": long_command}, f'run_bash "{long_command}"'),
            GuardItem("ui", "type", {"text": "hello"}, 'type "hello"'),
        ]
    )
    detail = batch.approval_detail()
    lines = detail.splitlines()
    assert lines[0] == f'1. [run] run_bash "{long_command}"'
    assert lines[1] == '2. [send] type "hello"'
    assert long_command in detail
    assert "…" not in detail
