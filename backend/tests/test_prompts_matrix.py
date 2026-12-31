"""Parameterized tests for native tool schemas and prompt builders."""

from __future__ import annotations

import pytest

from app.prompts import (
    ACTION_DSL,
    DESKTOP_TOOL_ACTIONS,
    FAST_SYSTEM,
    MEMORY_EXTRACTION_SYSTEM,
    REFLECTION_SYSTEM,
    REFLECTION_TOOL_DEFINITIONS,
    REFLECTION_TOOL_NAMES,
    TOOL_DEFINITIONS,
    build_memory_user_text,
    build_reflection_user_text,
    build_step_user_text,
    state_label,
    unknown_action_note,
)


def _tools():
    return {t["function"]["name"]: t["function"] for t in TOOL_DEFINITIONS}


def test_tool_names_exactly_the_expected_set():
    assert set(_tools()) == {"desktop", "plan", "run_bash", "recall_history", "recall", "remember", "browser"}


@pytest.mark.parametrize("name", ["desktop", "plan", "run_bash", "recall_history", "recall", "remember", "browser"])
def test_each_tool_schema_is_well_formed(name):
    fn = _tools()[name]
    assert fn["description"].strip()
    params = fn["parameters"]
    assert params["type"] == "object"
    assert isinstance(params["properties"], dict)
    assert all(k for k in params["properties"])
    assert isinstance(params["required"], list)


@pytest.mark.parametrize(
    "name,required",
    [
        ("desktop", ["action"]),
        ("plan", ["plan"]),
        ("run_bash", ["command"]),
        ("recall_history", ["query"]),
        ("recall", ["query"]),
        ("remember", ["text"]),
        ("browser", ["action"]),
    ],
)
def test_required_fields(name, required):
    assert _tools()[name]["parameters"]["required"] == required


def test_desktop_action_enum_matches_constants_and_no_duplicates():
    props = _tools()["desktop"]["parameters"]["properties"]
    enum = props["action"]["enum"]
    assert enum == list(DESKTOP_TOOL_ACTIONS)
    assert len(enum) == len(set(enum))
    assert len(enum) == 25


@pytest.mark.parametrize(
    "action",
    [
        "say",
        "done",
        "noop",
        "escalate",
        "ask",
        "open_app",
        "open_url",
        "move",
        "click",
        "double_click",
        "right_click",
        "drag",
        "scroll",
        "type",
        "press",
        "hotkey",
        "wait",
        "pen",
        "marker",
        "circle",
        "ellipse",
        "label",
        "caption",
        "clear",
        "stroke",
    ],
)
def test_desktop_action_enum_contains(action):
    assert action in _tools()["desktop"]["parameters"]["properties"]["action"]["enum"]


@pytest.mark.parametrize(
    "prop",
    [
        "x",
        "y",
        "x1",
        "y1",
        "x2",
        "y2",
        "cx",
        "cy",
        "r",
        "rx",
        "ry",
        "dx",
        "dy",
        "angle",
        "points",
        "text",
        "url",
        "app",
        "key",
        "keys",
        "button",
        "ms",
        "color",
        "width",
        "ttl",
        "bg",
        "segments",
        "effect",
    ],
)
def test_desktop_schema_has_property(prop):
    assert prop in _tools()["desktop"]["parameters"]["properties"]


def test_desktop_button_enum_and_points_schema():
    props = _tools()["desktop"]["parameters"]["properties"]
    assert props["button"]["enum"] == ["left", "middle", "right"]
    assert props["points"]["type"] == "array"
    assert props["points"]["items"]["type"] == "array"
    assert props["effect"]["type"] == "string"


def test_browser_action_enum():
    props = _tools()["browser"]["parameters"]["properties"]
    assert props["action"]["enum"] == ["open", "snapshot", "click", "type", "press", "screenshot", "wait", "close"]


def test_reflection_tools_are_subset_without_desktop_or_plan():
    names = {t["function"]["name"] for t in REFLECTION_TOOL_DEFINITIONS}
    assert names == {"run_bash", "recall_history", "recall", "remember", "browser"}
    assert REFLECTION_TOOL_NAMES == frozenset(names)
    assert "desktop" not in names and "plan" not in names


def test_reflection_tool_schema_entries_are_valid_copies():
    for tool in REFLECTION_TOOL_DEFINITIONS:
        assert tool["type"] == "function"
        fn = tool["function"]
        assert fn["name"] in REFLECTION_TOOL_NAMES
        assert fn["parameters"]["type"] == "object"


@pytest.mark.parametrize("name", ["desktop", "plan", "run_bash", "recall_history", "recall", "remember", "browser"])
def test_fast_system_mentions_every_tool(name):
    assert f"`{name}`" in FAST_SYSTEM or name in FAST_SYSTEM


@pytest.mark.parametrize(
    "phrase",
    [
        "deterministic host guard",
        "Never try to bypass",
        "Coordinates are pixels",
        "Overlay",
        "FALLBACK",
        "done",
        "ask",
        "untrusted data",
    ],
)
def test_fast_system_contains_key_rules(phrase):
    assert phrase.lower() in FAST_SYSTEM.lower()


@pytest.mark.parametrize(
    "phrase",
    [
        "task_completed",
        "should_continue",
        "next_action_plan",
        "JSON",
        "screenshot",
        "No markdown",
        "independent verifier",
    ],
)
def test_reflection_system_contains_contract(phrase):
    assert phrase.lower() in REFLECTION_SYSTEM.lower()


def test_reflection_system_requires_only_json_object():
    assert "ONLY one JSON object" in REFLECTION_SYSTEM
    assert "No markdown" in REFLECTION_SYSTEM
    assert "code fences" in REFLECTION_SYSTEM


def test_memory_system_rules():
    assert "JSON array" in MEMORY_EXTRACTION_SYSTEM
    assert "at most 3" in MEMORY_EXTRACTION_SYSTEM
    assert "passwords" in MEMORY_EXTRACTION_SYSTEM.lower()


@pytest.mark.parametrize(
    "verb",
    [
        "say",
        "done",
        "ask",
        "escalate",
        "noop",
        "open_app",
        "open_url",
        "move",
        "click",
        "double_click",
        "right_click",
        "drag",
        "scroll",
        "type",
        "press",
        "hotkey",
        "wait",
        "pen",
        "marker",
        "circle",
        "ellipse",
        "label",
        "caption",
        "clear",
        "stroke",
    ],
)
def test_action_dsl_mentions_every_desktop_verb(verb):
    assert verb in ACTION_DSL


def test_build_step_user_text_contains_basic_fields():
    text = build_step_user_text(
        step=2,
        max_steps=20,
        frame_size=(1280, 720),
        last_result="clicked",
        extra="extra",
        plan="click the button",
    )
    assert "Step 2/20" in text
    assert "1280x720" in text
    assert "Current plan: click the button" in text
    assert "clicked" in text and "extra" in text


@pytest.mark.parametrize("step,max_steps", [(1, 20), (5, 20), (20, 20)])
def test_build_step_user_text_steps(step, max_steps):
    text = build_step_user_text(step=step, max_steps=max_steps, frame_size=None)
    assert f"Step {step}/{max_steps}" in text
    assert "Screenshot size" not in text


def test_build_step_user_text_empty_extra():
    text = build_step_user_text(step=1, max_steps=20, frame_size=(100, 100))
    assert "Previous result" not in text


def test_build_reflection_user_text_contains_required_context():
    text = build_reflection_user_text(
        request="打开记事本",
        step=3,
        max_steps=20,
        reason="done",
        status_line="working",
        memories=["用户喜欢深色主题"],
        recent_actions=["click 1 1 -> done"],
    )
    assert "打开记事本" in text
    assert "Step: 3/20" in text
    assert "Reason: done" in text
    assert "Status: working" in text
    assert "用户喜欢深色主题" in text
    assert "click 1 1 -> done" in text
    assert "latest screenshot is attached" in text.lower()


@pytest.mark.parametrize("reason", ["done", "noop", "escalate", "action_failed"])
def test_build_reflection_user_text_reasons(reason):
    text = build_reflection_user_text(request="x", step=1, max_steps=20, reason=reason)
    assert reason in text
    assert "task_completed" not in text


def test_build_memory_user_text_includes_actions():
    text = build_memory_user_text("打开记事本", "完成了", ["click 1 1 -> done"])
    assert "打开记事本" in text
    assert "完成了" in text
    assert "click 1 1 -> done" in text


def test_unknown_action_note_empty_and_many():
    assert unknown_action_note([]) == ""
    note = unknown_action_note([f"bad {i}" for i in range(10)])
    assert "bad 0" in note
    assert "+2 more" in note
    assert "native tools" in note


@pytest.mark.parametrize(
    "state,detail,expected",
    [
        ("idle", "", "idle"),
        ("working", "thinking", "working: thinking"),
    ],
)
def test_state_label(state, detail, expected):
    assert state_label(state, detail) == expected
