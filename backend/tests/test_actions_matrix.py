"""Parameterized tests for the action DSL parser, overlays and structured tool args."""

from __future__ import annotations

import pytest

from app.actions import (
    DEFAULT_COLORS,
    build_overlay_ops,
    frame_to_screen,
    is_overlay_action,
    is_ui_action,
    normalize_color,
    normalize_key_name,
    parse_script,
    resolve_key_vk,
)
from app.agent import action_from_tool_args
from app.screen import Frame


def _frame(w=1280, h=720, sw=1920, sh=1080, origin=(0, 0)):
    return Frame(
        width=w, height=h, scale=w / sw, origin=origin, screen_width=sw, screen_height=sh, image=None, jpeg=b""
    )


VALID_LINES = [
    ('say "你好"', "say", {"text": "你好"}),
    ('say "hello world"', "say", {"text": "hello world"}),
    ('done "完成"', "done", {"text": "完成"}),
    ('escalate "卡住了"', "escalate", {"text": "卡住了"}),
    ('ask "允许吗？"', "ask", {"text": "允许吗？"}),
    ('type "abc 123"', "type", {"text": "abc 123"}),
    ('open_app "记事本"', "open_app", {"text": "记事本"}),
    ('open_url "https://example.com"', "open_url", {"text": "https://example.com"}),
    ('run_bash "echo hi"', "run_bash", {"text": "echo hi"}),
    ('recall_history "arxiv"', "recall_history", {"text": "arxiv"}),
    ('remember "我喜欢深色"', "remember", {"text": "我喜欢深色"}),
    ('recall "偏好"', "recall", {"text": "偏好"}),
    ("move 10 20", "move", {"x": 10.0, "y": 20.0}),
    ("click 640 360", "click", {"x": 640.0, "y": 360.0, "button": "left"}),
    ("click 640 360 right", "click", {"x": 640.0, "y": 360.0, "button": "right"}),
    ("click 640 360 middle", "click", {"x": 640.0, "y": 360.0, "button": "middle"}),
    ("double_click 1 2", "double_click", {"x": 1.0, "y": 2.0}),
    ("right_click 3 4", "right_click", {"x": 3.0, "y": 4.0}),
    ("drag 1 2 30 40", "drag", {"x1": 1.0, "y1": 2.0, "x2": 30.0, "y2": 40.0}),
    ("scroll 10 20 0 120", "scroll", {"x": 10.0, "y": 20.0, "dx": 0.0, "dy": 120.0}),
    ("press enter", "press", {"key": "enter"}),
    ("hotkey ctrl+shift+s", "hotkey", {"keys": ["ctrl", "shift", "s"]}),
    ("wait 500", "wait", {"ms": 500}),
    ("wait 999999", "wait", {"ms": 60000}),
    ("stroke 1 2 3 4 5 6", "stroke", {"points": [[1.0, 2.0], [3.0, 4.0], [5.0, 6.0]]}),
    ("pen 10 20 30 40 color=sky width=6 ttl=1000", "pen", {"color": "sky", "width": 6, "ttl": 1000}),
    ("marker 10 20 30 40 color=amber width=18", "marker", {"color": "amber", "width": 18}),
    (
        "circle 100 200 50 color=sky width=5 ttl=1000",
        "circle",
        {"cx": 100.0, "cy": 200.0, "r": 50.0, "color": "sky", "width": 5, "ttl": 1000},
    ),
    ("circle 100 200 50", "circle", {"cx": 100.0, "cy": 200.0, "r": 50.0, "segments": 36}),
    ("ellipse 100 200 50 30", "ellipse", {"cx": 100.0, "cy": 200.0, "rx": 50.0, "ry": 30.0, "angle": 0.0}),
    ("ellipse 100 200 50 30 15 color=gold width=4", "ellipse", {"angle": 15.0, "color": "gold", "width": 4}),
    (
        'label 10 20 "注意" color=ink bg=off ttl=2000',
        "label",
        {"x": 10.0, "y": 20.0, "text": "注意", "color": "ink", "ttl": 2000},
    ),
    ('caption "字幕" 1200', "caption", {"text": "字幕", "ttl": 1200}),
    ("clear", "clear", {}),
    ("noop", "noop", {}),
]
VALID_LINES += [(f"  {line}  ", verb, args) for line, verb, args in VALID_LINES[:8]]
VALID_LINES += [(f"```\n{line}\n```", verb, args) for line, verb, args in VALID_LINES[8:16]]


@pytest.mark.parametrize("line,verb,expect_args", VALID_LINES)
def test_parse_valid_lines(line, verb, expect_args):
    script = parse_script(line)
    assert script.skipped == []
    assert len(script.actions) == 1
    action = script.actions[0]
    assert action.verb == verb
    for key, value in expect_args.items():
        assert action.args[key] == value, f"{key}: {action.args[key]!r} != {value!r}"


@pytest.mark.parametrize(
    "line,verb",
    [
        ('say "hi" # comment', "say"),
        ("click 10 20  # trailing comment", "click"),
        ('caption "hi" 500 # ttl', "caption"),
    ],
)
def test_inline_comments_are_stripped(line, verb):
    action = parse_script(line).actions[0]
    assert action.verb == verb
    assert "#" not in action.raw


INVALID_LINES = [
    "click",
    "click 1",
    "click x y",
    "move 1",
    "drag 1 2 3",
    "scroll 1 2 3",
    "press",
    "hotkey",
    "type",
    "say",
    "open_url",
    "wait",
    "wait abc",
    "circle 1 2",
    "circle 1 2 -5",
    "ellipse 1 2 3",
    "stroke 1 2 3",
    "pen 1 2",
    "marker 1 2",
    "label 1 2",
    'caption ""',
    "unknown 1 2",
]


@pytest.mark.parametrize("line", INVALID_LINES)
def test_invalid_lines_are_skipped(line):
    script = parse_script(line)
    assert script.actions == []
    assert len(script.skipped) == 1


def test_multiple_commands_and_skipped_mixed():
    script = parse_script('say "hi"\nnot-a-command\nclick 5 6\ndone "ok"')
    assert [a.verb for a in script.actions] == ["say", "click", "done"]
    assert script.skipped == ["not-a-command"]
    assert [a.line_no for a in script.actions] == [1, 3, 4]


def test_comment_only_and_blank_script():
    script = parse_script("\n# comment\n   \n```\n```\n")
    assert script.actions == []
    assert script.skipped == []


def test_quotes_are_normalized():
    action = parse_script("say \u201chi\u201d").actions[0]
    assert action.args["text"] == "hi"


def test_say_with_escaped_quote():
    action = parse_script('say "a \\"quoted\\" b"').actions[0]
    assert action.args["text"] == 'a "quoted" b'


@pytest.mark.parametrize(
    "verb,line,is_ui,is_overlay",
    [
        ("click", "click 1 2", True, False),
        ("move", "move 1 2", True, False),
        ("wait", "wait 1", True, False),
        ("open_app", 'open_app "x"', True, False),
        ("circle", "circle 1 2 3", True, False),
        ("circle", "circle 1 2 3 color=sky", False, True),
        ("ellipse", "ellipse 1 2 3 4", True, False),
        ("ellipse", "ellipse 1 2 3 4 color=sky", False, True),
        ("pen", "pen 1 2 3 4", False, True),
        ("marker", "marker 1 2 3 4", False, True),
        ("label", 'label 1 2 "x"', False, True),
        ("caption", 'caption "x"', False, True),
        ("clear", "clear", False, True),
        ("say", 'say "x"', False, False),
        ("done", 'done "x"', False, False),
        ("run_bash", 'run_bash "x"', False, False),
        ("stroke", "stroke 1 2 3 4", True, False),
    ],
)
def test_action_classification(verb, line, is_ui, is_overlay):
    action = parse_script(line).actions[0]
    assert action.verb == verb
    assert is_ui_action(action) is is_ui
    assert is_overlay_action(action) is is_overlay


@pytest.mark.parametrize(
    "value,default,expected",
    [
        ("coral", "sky", "coral"),
        ("SKY", "coral", "sky"),
        ("  mint ", "sky", "mint"),
        ("white", "coral", "white"),
        ("ink", "coral", "ink"),
        ("#ffffff", "coral", "coral"),
        ("bogus", "sky", "sky"),
        ("", "coral", "coral"),
        (None, "rose", "rose"),
    ],
)
def test_normalize_color(value, default, expected):
    assert normalize_color(value, default) == expected


@pytest.mark.parametrize(
    "value,expected",
    [
        ("Return", "enter"),
        ("escape", "esc"),
        ("del", "delete"),
        ("control", "ctrl"),
        ("CTRL", "ctrl"),
        ("shift", "shift"),
        ("option", "alt"),
        ("win", "win"),
        ("PGUP", "pageup"),
        ("spacebar", "space"),
        ("dot", "period"),
        ("A", "a"),
        ("  Enter  ", "enter"),
        ("", ""),
    ],
)
def test_normalize_key_name(value, expected):
    assert normalize_key_name(value) == expected


@pytest.mark.parametrize(
    "key,in_combo,expected_not_none",
    [
        ("enter", False, True),
        ("esc", False, True),
        ("f1", False, True),
        ("f24", True, True),
        ("ctrl", True, True),
        ("a", False, True),
        ("1", False, True),
        ("cmd", False, True),
        ("cmd", True, True),
        ("unknown-key", False, False),
        ("", False, False),
        ("+", False, False),
    ],
)
def test_resolve_key_vk(key, in_combo, expected_not_none):
    vk = resolve_key_vk(key, in_combo=in_combo)
    assert (vk is not None) is expected_not_none


@pytest.mark.parametrize(
    "x,y,expected",
    [
        (0, 0, (0, 0)),
        (1280, 720, (1919, 1079)),
        (640, 360, (960, 540)),
        (6400, -20, (1919, 0)),
        (1.5, 2.5, (2, 4)),
    ],
)
def test_frame_to_screen_mapping_and_clamping(x, y, expected):
    assert frame_to_screen(x, y, _frame()) == expected


def test_frame_to_screen_offset_origin():
    frame = _frame(w=800, h=450, sw=1600, sh=900, origin=(100, 50))
    assert frame_to_screen(0, 0, frame) == (100, 50)
    assert frame_to_screen(800, 450, frame) == (1699, 949)


def test_frame_to_screen_handles_zero_screen_dimensions():
    frame = Frame(width=100, height=100, scale=1, origin=(0, 0), screen_width=0, screen_height=0, image=None, jpeg=b"")
    assert frame_to_screen(5, 6, frame) == (0, 0)


@pytest.mark.parametrize(
    "line,op,keys",
    [
        ("pen 10 20 30 40 color=sky", "pen", {"points": [[15, 30], [45, 60]], "color": "sky", "width": 6}),
        ("marker 10 20 30 40 color=amber", "marker", {"points": [[15, 30], [45, 60]], "color": "amber", "width": 18}),
        ("circle 100 200 50 color=sky", "circle", {"cx": 150, "cy": 300, "r": 75, "color": "sky", "width": 5}),
        (
            "ellipse 100 200 50 30 color=gold",
            "ellipse",
            {"cx": 150, "cy": 300, "rx": 75, "ry": 45, "angle": 0.0, "color": "gold"},
        ),
        ('label 100 200 "hi"', "label", {"x": 150, "y": 300, "text": "hi", "color": "ink", "bg": True}),
        ('caption "hi"', "caption", {"text": "hi", "ttl": 6000}),
        ("clear", "clear", {}),
    ],
)
def test_build_overlay_ops(line, op, keys):
    frame = _frame()
    action = parse_script(line).actions[0]
    ops = build_overlay_ops(action, frame)
    assert len(ops) == 1
    assert ops[0]["op"] == op
    for k, v in keys.items():
        assert ops[0][k] == v


def test_overlay_ttl_defaults_and_explicit_values():
    frame = _frame()
    pen = parse_script("pen 1 2 3 4").actions[0]
    assert build_overlay_ops(pen, frame)[0]["ttl"] == 60000
    pen2 = parse_script("pen 1 2 3 4 ttl=1000").actions[0]
    assert build_overlay_ops(pen2, frame)[0]["ttl"] == 1000
    cap = parse_script('caption "x"').actions[0]
    assert build_overlay_ops(cap, frame)[0]["ttl"] == 6000
    cap2 = parse_script('caption "x" ttl=1200').actions[0]
    assert build_overlay_ops(cap2, frame)[0]["ttl"] == 1200


def test_default_colors_match_overlay_spec():
    assert DEFAULT_COLORS["pen"] == "coral"
    assert DEFAULT_COLORS["marker"] == "amber"
    assert DEFAULT_COLORS["circle"] == "sky"
    assert DEFAULT_COLORS["ellipse"] == "sky"
    assert DEFAULT_COLORS["label"] == "ink"


TOOL_VALID = [
    ({"action": "say", "text": "hi"}, "say", {"text": "hi"}),
    ({"action": "done", "text": "ok"}, "done", {"text": "ok"}),
    ({"action": "ask", "text": "?"}, "ask", {"text": "?"}),
    ({"action": "escalate", "text": "stuck"}, "escalate", {"text": "stuck"}),
    ({"action": "type", "text": "abc"}, "type", {"text": "abc"}),
    ({"action": "open_app", "app": "Notepad"}, "open_app", {"text": "Notepad"}),
    ({"action": "open_app", "text": "Notepad"}, "open_app", {"text": "Notepad"}),
    ({"action": "open_url", "url": "https://x.test"}, "open_url", {"text": "https://x.test"}),
    ({"action": "move", "x": 1, "y": 2}, "move", {"x": 1.0, "y": 2.0}),
    ({"action": "click", "x": 3, "y": 4}, "click", {"x": 3.0, "y": 4.0, "button": "left"}),
    ({"action": "click", "x": 3, "y": 4, "button": "right"}, "click", {"button": "right"}),
    ({"action": "click", "x": 3, "y": 4, "button": "bogus"}, "click", {"button": "left"}),
    ({"action": "double_click", "x": 3, "y": 4}, "double_click", {"x": 3.0, "y": 4.0}),
    ({"action": "right_click", "x": 3, "y": 4}, "right_click", {"x": 3.0, "y": 4.0}),
    ({"action": "drag", "x1": 1, "y1": 2, "x2": 3, "y2": 4}, "drag", {"x1": 1.0, "y2": 4.0}),
    ({"action": "scroll", "x": 1, "y": 2, "dx": 0, "dy": -3}, "scroll", {"dy": -3.0}),
    ({"action": "press", "key": "Enter"}, "press", {"key": "enter"}),
    ({"action": "hotkey", "keys": ["Ctrl", "Shift", "S"]}, "hotkey", {"keys": ["ctrl", "shift", "s"]}),
    ({"action": "hotkey", "key": "ctrl+c"}, "hotkey", {"keys": ["ctrl", "c"]}),
    ({"action": "wait", "ms": 250}, "wait", {"ms": 250}),
    ({"action": "wait", "ms": 999999}, "wait", {"ms": 60000}),
    ({"action": "wait", "ms": -5}, "wait", {"ms": 0}),
    ({"action": "stroke", "points": [[1, 2], [3, 4]]}, "stroke", {"points": [[1.0, 2.0], [3.0, 4.0]]}),
    ({"action": "pen", "points": [[1, 2], [3, 4]], "color": "mint", "width": 6}, "pen", {"color": "mint", "width": 6}),
    ({"action": "marker", "points": [[1, 2], [3, 4]]}, "marker", {"color": "amber", "width": 18}),
    ({"action": "circle", "cx": 10, "cy": 20, "r": 5}, "circle", {"cx": 10.0, "cy": 20.0, "r": 5.0}),
    ({"action": "circle", "cx": 10, "cy": 20, "r": 5, "color": "sky"}, "circle", {"color": "sky", "width": 5}),
    ({"action": "ellipse", "cx": 10, "cy": 20, "rx": 5, "ry": 4}, "ellipse", {"angle": 0.0}),
    (
        {"action": "ellipse", "cx": 10, "cy": 20, "rx": 5, "ry": 4, "angle": 30, "color": "gold"},
        "ellipse",
        {"angle": 30.0, "color": "gold"},
    ),
    ({"action": "label", "x": 1, "y": 2, "text": "x"}, "label", {"text": "x", "bg": True}),
    ({"action": "caption", "text": "x"}, "caption", {"text": "x"}),
    ({"action": "clear"}, "clear", {}),
    ({"action": "noop"}, "noop", {}),
]


@pytest.mark.parametrize("args,verb,expected", TOOL_VALID)
def test_action_from_tool_args_valid(args, verb, expected):
    action = action_from_tool_args(args)
    assert action is not None
    assert action.verb == verb
    for key, value in expected.items():
        assert action.args[key] == value, f"{verb}.{key}: {action.args.get(key)!r} != {value!r}"
    assert action.raw


TOOL_INVALID = [
    None,
    "x",
    {},
    {"action": "bogus"},
    {"action": "click", "x": 1},
    {"action": "click", "x": "a", "y": 2},
    {"action": "move", "y": 2},
    {"action": "drag", "x1": 1, "y1": 2, "x2": 3},
    {"action": "scroll", "x": 1, "y": 2, "dx": 3},
    {"action": "press"},
    {"action": "hotkey", "keys": []},
    {"action": "wait"},
    {"action": "stroke", "points": [[1, 2]]},
    {"action": "pen", "points": []},
    {"action": "circle", "cx": 1, "cy": 2, "r": 0},
    {"action": "circle", "cx": 1, "cy": 2},
    {"action": "ellipse", "cx": 1, "cy": 2, "rx": 3},
    {"action": "label", "x": 1, "y": 2},
    {"action": "caption"},
    {"action": "open_url"},
    {"action": "open_app"},
    {"action": "click", "x": float("nan"), "y": 2},
]


@pytest.mark.parametrize("args", TOOL_INVALID)
def test_action_from_tool_args_invalid(args):
    assert action_from_tool_args(args) is None  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "action",
    [
        action_from_tool_args({"action": "say", "text": "a b"}),
        action_from_tool_args({"action": "done", "text": "x"}),
        action_from_tool_args({"action": "click", "x": 1, "y": 2}),
        action_from_tool_args({"action": "click", "x": 1, "y": 2, "button": "right"}),
        action_from_tool_args({"action": "drag", "x1": 1, "y1": 2, "x2": 3, "y2": 4}),
        action_from_tool_args({"action": "hotkey", "keys": ["ctrl", "c"]}),
        action_from_tool_args({"action": "pen", "points": [[1, 2], [3, 4]]}),
        action_from_tool_args({"action": "circle", "cx": 1, "cy": 2, "r": 3}),
        action_from_tool_args({"action": "label", "x": 1, "y": 2, "text": "hi"}),
    ],
)
def test_fmt_action_raw_roundtrips_through_parser(action):
    assert action is not None
    script = parse_script(action.raw)
    assert script.actions, action.raw
    assert script.actions[0].verb == action.verb


def test_structured_ellipse_overlay_vs_ui():
    ui = action_from_tool_args({"action": "ellipse", "cx": 1, "cy": 2, "rx": 3, "ry": 4})
    ov = action_from_tool_args({"action": "ellipse", "cx": 1, "cy": 2, "rx": 3, "ry": 4, "color": "sky"})
    assert ui is not None and ov is not None
    assert is_ui_action(ui) and not is_overlay_action(ui)
    assert is_overlay_action(ov) and not is_ui_action(ov)


def test_structured_pen_default_ttl_not_explicit():
    action = action_from_tool_args({"action": "pen", "points": [[1, 2], [3, 4]]})
    assert action is not None
    assert action.args["ttl_explicit"] is False
    action2 = action_from_tool_args({"action": "pen", "points": [[1, 2], [3, 4]], "ttl": 500})
    assert action2 is not None
    assert action2.args["ttl"] == 500
    assert action2.args["ttl_explicit"] is True
