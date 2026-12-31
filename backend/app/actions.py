"""DSL parser, overlay op builder, and Windows GUI executor for Reskydive Brain.

Threading: parsing and :func:`build_overlay_ops` are pure functions. The executor runs
blocking Win32 calls in a worker thread so the asyncio loop stays responsive.
"""

from __future__ import annotations

import asyncio
import ctypes
import inspect
import logging
import math
import os
import re
import shutil
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable

from .screen import Frame, ensure_dpi_awareness, frame_to_screen

log = logging.getLogger("reskydive.actions")

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

COLORS = ("coral", "rose", "amber", "gold", "sky", "mint", "violet", "white", "ink")
DEFAULT_COLORS = {
    "pen": "coral",
    "marker": "amber",
    "circle": "sky",
    "ellipse": "sky",
    "label": "ink",
}
DEFAULT_WIDTHS = {"pen": 6, "marker": 18, "circle": 5, "ellipse": 5}
DEFAULT_OVERLAY_TTL = 60000
DEFAULT_CAPTION_TTL = 6000

OVERLAY_VERBS = {"pen", "marker", "label", "caption", "clear"}
SHAPE_VERBS = {"circle", "ellipse"}
TEXT_VERBS = {
    "say",
    "done",
    "escalate",
    "ask",
    "type",
    "open_app",
    "open_url",
    "run_bash",
    "recall_history",
    "remember",
    "recall",
}
NOARG_VERBS = {"noop", "clear"}
UI_ACTION_VERBS = {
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
    "stroke",
}
PLANNER_TOOL_VERBS = {"run_bash", "recall_history", "remember", "recall"}
ALL_VERBS = (
    UI_ACTION_VERBS
    | OVERLAY_VERBS
    | SHAPE_VERBS
    | TEXT_VERBS
    | NOARG_VERBS
    | {"click", "double_click", "right_click", "move", "scroll", "press", "hotkey", "wait", "drag"}
)

MAX_BASH_OUTPUT = 4000
BASH_TIMEOUT_S = 30.0


# ---------------------------------------------------------------------------
# Parsed action model
# ---------------------------------------------------------------------------


@dataclass
class ParsedAction:
    verb: str
    args: dict[str, Any] = field(default_factory=dict)
    raw: str = ""
    line_no: int = 0


@dataclass
class ParsedScript:
    actions: list[ParsedAction] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)


def is_overlay_action(action: ParsedAction) -> bool:
    if action.verb in OVERLAY_VERBS:
        return True
    if action.verb in SHAPE_VERBS and "color" in action.args:
        return True
    return False


def is_ui_action(action: ParsedAction) -> bool:
    if action.verb in UI_ACTION_VERBS:
        return True
    if action.verb in SHAPE_VERBS and "color" not in action.args:
        return True
    return False


# ---------------------------------------------------------------------------
# Low level parsing helpers
# ---------------------------------------------------------------------------


def _normalize_quotes(text: str) -> str:
    return (
        text.replace("\u201c", '"')
        .replace("\u201d", '"')
        .replace("\u201e", '"')
        .replace("\u2018", "'")
        .replace("\u2019", "'")
    )


def _strip_inline_comment(line: str) -> str:
    """Remove a trailing ``# comment`` that starts outside quotes at a token boundary."""
    quote: str | None = None
    escaped = False
    for i, ch in enumerate(line):
        if quote:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == quote:
                quote = None
        else:
            if ch in ('"', "'"):
                quote = ch
            elif ch == "#" and (i == 0 or line[i - 1].isspace()):
                return line[:i].rstrip()
    return line.rstrip()


def _clean_line(raw: str) -> str:
    line = _normalize_quotes(raw).strip()
    if not line:
        return ""
    if line.startswith("#"):
        return ""
    line = _strip_inline_comment(line)
    if not line:
        return ""
    # tolerate inline code wrappers like `click 640 360`
    if len(line) >= 2 and line[0] == "`" and line[-1] == "`" and line.count("`") == 2:
        line = line[1:-1].strip()
    return line


def _parse_quoted(text: str, start: int = 0) -> tuple[str, int]:
    """Parse a quoted string starting at ``start``.

    Returns ``(text, end_index)``. Only ``\\"``, ``\\'`` and ``\\\\`` are unescaped so
    Windows paths such as ``"C:\\new\\file"`` stay intact. Unterminated quotes consume
    the rest of the line (tolerant).
    """
    quote = text[start]
    out: list[str] = []
    i = start + 1
    n = len(text)
    while i < n:
        ch = text[i]
        if ch == "\\" and i + 1 < n and text[i + 1] in ('"', "'", "\\"):
            out.append(text[i + 1])
            i += 2
            continue
        if ch == quote:
            return "".join(out), i + 1
        out.append(ch)
        i += 1
    return "".join(out), n


def _parse_text_arg(rest: str) -> str | None:
    rest = rest.strip()
    if not rest:
        return None
    if rest[0] in ('"', "'"):
        text, _ = _parse_quoted(rest, 0)
        return text
    return rest


def _tokens(rest: str) -> list[str]:
    """Whitespace/comma separated tokens; strips parentheses/brackets."""
    s = re.sub(r"(?<=\d),(?=\s*-?\d)", " ", rest)
    for ch in "()[]":
        s = s.replace(ch, " ")
    return s.split()


def _num(token: str) -> float | None:
    try:
        value = float(token)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(value):
        return None
    return value


def _split_opts(tokens: list[str]) -> tuple[list[str], dict[str, str]]:
    nums: list[str] = []
    opts: dict[str, str] = {}
    for token in tokens:
        if "=" in token and not token.startswith("="):
            key, _, value = token.partition("=")
            key = key.strip().lower()
            if key:
                opts[key] = value.strip()
        else:
            nums.append(token)
    return nums, opts


def normalize_color(value: str | None, default: str = "coral") -> str:
    if not value:
        return default
    v = value.strip().lower()
    if v.startswith("#"):
        return default
    return v if v in COLORS else default


def _parse_width(value: str | None, default: int) -> int:
    if value is None:
        return default
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(number) or number <= 0:
        return default
    return int(max(1, min(80, round(number))))


def _parse_ttl(value: str | None, default: int) -> tuple[int, bool]:
    if value is None:
        return default, False
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default, False
    if not math.isfinite(number):
        return default, False
    return int(max(100, min(600000, round(number)))), True


def _parse_bool(value: str | None, default: bool) -> bool:
    if value is None:
        return default
    v = value.strip().lower()
    if v in ("on", "true", "1", "yes"):
        return True
    if v in ("off", "false", "0", "no"):
        return False
    return default


def _parse_ints(tokens: list[str], min_count: int) -> list[float] | None:
    values: list[float] = []
    for token in tokens:
        value = _num(token)
        if value is None:
            return None
        values.append(value)
    if len(values) < min_count:
        return None
    return values


def _parse_string_with_opts(rest: str, allowed_opts: tuple[str, ...]) -> tuple[str, dict[str, str]] | None:
    """Parse ``"text" [k=v ...]`` or ``text words [k=v ...]``."""
    rest = rest.strip()
    if not rest:
        return None
    if rest[0] in ('"', "'"):
        text, end = _parse_quoted(rest, 0)
        tail = rest[end:].strip()
        _, opts = _split_opts(tail.split())
        return text, opts
    parts = rest.split()
    text_parts: list[str] = []
    opts: dict[str, str] = {}
    for token in parts:
        if "=" in token and token.partition("=")[0].strip().lower() in allowed_opts:
            key, _, value = token.partition("=")
            opts[key.strip().lower()] = value.strip()
        elif opts:
            # text continues after an option -> unusual, ignore
            continue
        else:
            text_parts.append(token)
    return " ".join(text_parts), opts


# ---------------------------------------------------------------------------
# Line parser
# ---------------------------------------------------------------------------


def _parse_pen_like(verb: str, rest: str, line_no: int, raw: str) -> ParsedAction | None:
    tokens = _tokens(rest)
    if not tokens:
        return None
    num_tokens, opts = _split_opts(tokens)
    values: list[float] = []
    for token in num_tokens:
        value = _num(token)
        if value is None:
            return None
        values.append(value)
    if len(values) % 2 == 1:
        values = values[:-1]
    if len(values) < 4:
        return None
    points = [[values[i], values[i + 1]] for i in range(0, len(values), 2)]
    default_color = DEFAULT_COLORS[verb]
    color = normalize_color(opts.get("color"), default_color)
    width = _parse_width(opts.get("width"), DEFAULT_WIDTHS[verb])
    ttl, explicit = _parse_ttl(opts.get("ttl"), DEFAULT_OVERLAY_TTL)
    return ParsedAction(
        verb=verb,
        args={"points": points, "color": color, "width": width, "ttl": ttl, "ttl_explicit": explicit},
        raw=raw,
        line_no=line_no,
    )


def _parse_circle(rest: str, line_no: int, raw: str) -> ParsedAction | None:
    tokens = _tokens(rest)
    num_tokens, opts = _split_opts(tokens)
    values = _parse_ints(num_tokens, 3)
    if values is None:
        return None
    cx, cy, r = values[0], values[1], values[2]
    if r <= 0:
        return None
    if "color" in opts:
        color = normalize_color(opts.get("color"), DEFAULT_COLORS["circle"])
        width = _parse_width(opts.get("width"), DEFAULT_WIDTHS["circle"])
        ttl, explicit = _parse_ttl(opts.get("ttl"), DEFAULT_OVERLAY_TTL)
        return ParsedAction(
            verb="circle",
            args={"cx": cx, "cy": cy, "r": r, "color": color, "width": width, "ttl": ttl, "ttl_explicit": explicit},
            raw=raw,
            line_no=line_no,
        )
    segments = 36
    if len(values) > 3 and values[3] > 0:
        segments = int(max(8, min(180, round(values[3]))))
    return ParsedAction(
        verb="circle", args={"cx": cx, "cy": cy, "r": r, "segments": segments}, raw=raw, line_no=line_no
    )


def _parse_ellipse(rest: str, line_no: int, raw: str) -> ParsedAction | None:
    tokens = _tokens(rest)
    num_tokens, opts = _split_opts(tokens)
    values = _parse_ints(num_tokens, 4)
    if values is None:
        return None
    cx, cy, rx, ry = values[0], values[1], values[2], values[3]
    if rx <= 0 or ry <= 0:
        return None
    angle = values[4] if len(values) > 4 else 0.0
    if "angle" in opts:
        opt_angle = _num(opts.get("angle"))
        if opt_angle is not None:
            angle = opt_angle
    if "color" in opts:
        color = normalize_color(opts.get("color"), DEFAULT_COLORS["ellipse"])
        width = _parse_width(opts.get("width"), DEFAULT_WIDTHS["ellipse"])
        ttl, explicit = _parse_ttl(opts.get("ttl"), DEFAULT_OVERLAY_TTL)
        return ParsedAction(
            verb="ellipse",
            args={
                "cx": cx,
                "cy": cy,
                "rx": rx,
                "ry": ry,
                "angle": angle,
                "color": color,
                "width": width,
                "ttl": ttl,
                "ttl_explicit": explicit,
            },
            raw=raw,
            line_no=line_no,
        )
    segments = 36
    if len(values) > 5 and values[5] > 0:
        segments = int(max(8, min(180, round(values[5]))))
    return ParsedAction(
        verb="ellipse",
        args={"cx": cx, "cy": cy, "rx": rx, "ry": ry, "angle": angle, "segments": segments},
        raw=raw,
        line_no=line_no,
    )


def _parse_label(rest: str, line_no: int, raw: str) -> ParsedAction | None:
    parts = rest.split(None, 2)
    if len(parts) < 3:
        return None
    x = _num(parts[0])
    y = _num(parts[1])
    if x is None or y is None:
        return None
    parsed = _parse_string_with_opts(parts[2], ("color", "bg", "ttl", "width"))
    if parsed is None:
        return None
    text, opts = parsed
    color = normalize_color(opts.get("color"), DEFAULT_COLORS["label"])
    bg = _parse_bool(opts.get("bg"), True)
    ttl, explicit = _parse_ttl(opts.get("ttl"), DEFAULT_OVERLAY_TTL)
    return ParsedAction(
        verb="label",
        args={"x": x, "y": y, "text": text, "color": color, "bg": bg, "ttl": ttl, "ttl_explicit": explicit},
        raw=raw,
        line_no=line_no,
    )


def _parse_caption(rest: str, line_no: int, raw: str) -> ParsedAction | None:
    rest = rest.strip()
    if not rest:
        return None
    if rest[0] in ('"', "'"):
        text, end = _parse_quoted(rest, 0)
        tail = rest[end:].strip()
        nums, opts = _split_opts(tail.split())
        if nums and _num(nums[0]) is not None:
            opts.setdefault("ttl", nums[0])
    else:
        parsed = _parse_string_with_opts(rest, ("ttl",))
        if parsed is None:
            return None
        text, opts = parsed
        tokens = rest.split()
        if tokens and "ttl" not in opts and _num(tokens[-1]) is not None and len(tokens) >= 2:
            opts["ttl"] = tokens[-1]
            text = " ".join(tokens[:-1])
    if not text:
        return None
    ttl, explicit = _parse_ttl(opts.get("ttl"), DEFAULT_CAPTION_TTL)
    return ParsedAction(
        verb="caption", args={"text": text, "ttl": ttl, "ttl_explicit": explicit}, raw=raw, line_no=line_no
    )


def _parse_verb(verb: str, rest: str, line_no: int, raw: str) -> ParsedAction | None:
    if verb in ("pen", "marker"):
        return _parse_pen_like(verb, rest, line_no, raw)
    if verb == "circle":
        return _parse_circle(rest, line_no, raw)
    if verb == "ellipse":
        return _parse_ellipse(rest, line_no, raw)
    if verb == "label":
        return _parse_label(rest, line_no, raw)
    if verb == "caption":
        return _parse_caption(rest, line_no, raw)
    if verb in ("clear", "noop"):
        return ParsedAction(verb=verb, args={}, raw=raw, line_no=line_no)
    if verb in (
        "say",
        "done",
        "escalate",
        "ask",
        "type",
        "open_app",
        "open_url",
        "run_bash",
        "recall_history",
        "remember",
        "recall",
    ):
        text = _parse_text_arg(rest)
        if text is None:
            return None
        return ParsedAction(verb=verb, args={"text": text}, raw=raw, line_no=line_no)
    if verb in ("move",):
        tokens = _tokens(rest)
        values = _parse_ints(tokens, 2)
        if values is None:
            return None
        return ParsedAction(verb="move", args={"x": values[0], "y": values[1]}, raw=raw, line_no=line_no)
    if verb in ("click", "double_click", "right_click"):
        tokens = _tokens(rest)
        if not tokens:
            return None
        button = "left"
        if len(tokens) > 2:
            maybe = tokens[2].strip().lower()
            if maybe in ("left", "right", "middle", "l", "r", "m"):
                button = {"l": "left", "r": "right", "m": "middle"}.get(maybe, maybe)
        values = _parse_ints(tokens[:2], 2)
        if values is None:
            return None
        args: dict[str, Any] = {"x": values[0], "y": values[1]}
        if verb == "click":
            args["button"] = button
        return ParsedAction(verb=verb, args=args, raw=raw, line_no=line_no)
    if verb == "drag":
        tokens = _tokens(rest)
        num_tokens, _opts = _split_opts(tokens)
        values = _parse_ints(num_tokens[:4], 4)
        if values is None:
            return None
        return ParsedAction(
            verb="drag",
            args={"x1": values[0], "y1": values[1], "x2": values[2], "y2": values[3]},
            raw=raw,
            line_no=line_no,
        )
    if verb == "stroke":
        tokens = _tokens(rest)
        num_tokens, _opts = _split_opts(tokens)
        values: list[float] = []
        for token in num_tokens:
            value = _num(token)
            if value is None:
                return None
            values.append(value)
        if len(values) % 2 == 1:
            values = values[:-1]
        if len(values) < 4:
            return None
        points = [[values[i], values[i + 1]] for i in range(0, len(values), 2)]
        return ParsedAction(verb="stroke", args={"points": points}, raw=raw, line_no=line_no)
    if verb == "scroll":
        tokens = _tokens(rest)
        values = _parse_ints(tokens[:4], 4)
        if values is None:
            return None
        return ParsedAction(
            verb="scroll",
            args={"x": values[0], "y": values[1], "dx": values[2], "dy": values[3]},
            raw=raw,
            line_no=line_no,
        )
    if verb == "press":
        tokens = _tokens(rest)
        if not tokens:
            return None
        key = tokens[0].strip("\"'").lower()
        if not key:
            return None
        return ParsedAction(verb="press", args={"key": key}, raw=raw, line_no=line_no)
    if verb == "hotkey":
        raw_keys = rest.replace(" ", "").strip("\"'")
        if not raw_keys:
            return None
        keys = [k.strip().lower() for k in raw_keys.split("+") if k.strip()]
        if not keys:
            return None
        return ParsedAction(verb="hotkey", args={"keys": keys}, raw=raw, line_no=line_no)
    if verb == "wait":
        tokens = _tokens(rest)
        if not tokens:
            return None
        ms = _num(tokens[0])
        if ms is None:
            return None
        ms_int = int(max(0, min(60000, round(ms))))
        return ParsedAction(verb="wait", args={"ms": ms_int}, raw=raw, line_no=line_no)
    return None


def parse_line(raw: str, line_no: int = 1) -> ParsedAction | None:
    """Parse one command line; returns ``None`` for blank/comment/unknown lines."""
    cleaned = _clean_line(raw)
    if not cleaned:
        return None
    parts = cleaned.split(None, 1)
    verb = parts[0].strip().lower()
    rest = parts[1].strip() if len(parts) > 1 else ""
    return _parse_verb(verb, rest, line_no, cleaned)


def parse_script(text: str) -> ParsedScript:
    """Tolerantly parse model output; unknown lines are recorded in ``skipped``."""
    script = ParsedScript()
    if not text:
        return script
    for line_no, raw_line in enumerate(str(text).splitlines(), 1):
        stripped = raw_line.strip()
        if not stripped:
            continue
        if stripped.startswith("```"):
            # Markdown code fences are ignored; commands inside fences are still parsed.
            continue
        cleaned = _clean_line(raw_line)
        if not cleaned:
            continue
        try:
            action = parse_line(raw_line, line_no)
        except Exception:  # pragma: no cover - parser must never crash the turn
            log.debug("dropping unparseable line %d", line_no)
            action = None
        if action is None:
            script.skipped.append(stripped)
            log.debug("skipped non-command line %d: %s", line_no, stripped[:120])
        else:
            script.actions.append(action)
    return script


# ---------------------------------------------------------------------------
# Overlay ops (frame px -> physical screen px)
# ---------------------------------------------------------------------------


def _scale_radius(value: float, frame: Frame, axis: str = "x") -> int:
    size = frame.screen_width if axis == "x" else frame.screen_height
    fsize = frame.width if axis == "x" else frame.height
    s = (fsize / float(size)) if size else 1.0
    if s <= 0:
        s = 1.0
    return int(max(1, round(float(value) / s)))


def build_overlay_ops(
    action: ParsedAction, frame: Frame, ttl_default: int = DEFAULT_OVERLAY_TTL
) -> list[dict[str, Any]]:
    """Convert an overlay action to protocol overlay ops with physical pixel coordinates."""
    verb = action.verb
    args = action.args
    if verb == "clear":
        return [{"op": "clear"}]
    if verb in ("pen", "marker"):
        converted: list[list[int]] = []
        for point in args.get("points", []):
            px, py = frame_to_screen(point[0], point[1], frame)
            converted.append([px, py])
        if not converted:
            return []
        ttl = args.get("ttl") if args.get("ttl_explicit") else ttl_default
        return [
            {
                "op": verb,
                "points": converted,
                "color": args.get("color", DEFAULT_COLORS[verb]),
                "width": int(args.get("width", DEFAULT_WIDTHS[verb])),
                "ttl": int(ttl),
            }
        ]
    if verb == "circle":
        cx, cy = frame_to_screen(args["cx"], args["cy"], frame)
        r = _scale_radius(args["r"], frame, "x")
        ttl = args.get("ttl") if args.get("ttl_explicit") else ttl_default
        return [
            {
                "op": "circle",
                "cx": cx,
                "cy": cy,
                "r": r,
                "color": args.get("color", DEFAULT_COLORS["circle"]),
                "width": int(args.get("width", DEFAULT_WIDTHS["circle"])),
                "ttl": int(ttl),
            }
        ]
    if verb == "ellipse":
        cx, cy = frame_to_screen(args["cx"], args["cy"], frame)
        rx = _scale_radius(args["rx"], frame, "x")
        ry = _scale_radius(args["ry"], frame, "y")
        ttl = args.get("ttl") if args.get("ttl_explicit") else ttl_default
        return [
            {
                "op": "ellipse",
                "cx": cx,
                "cy": cy,
                "rx": rx,
                "ry": ry,
                "angle": float(args.get("angle", 0.0)),
                "color": args.get("color", DEFAULT_COLORS["ellipse"]),
                "width": int(args.get("width", DEFAULT_WIDTHS["ellipse"])),
                "ttl": int(ttl),
            }
        ]
    if verb == "label":
        px, py = frame_to_screen(args["x"], args["y"], frame)
        ttl = args.get("ttl") if args.get("ttl_explicit") else ttl_default
        return [
            {
                "op": "label",
                "x": px,
                "y": py,
                "text": str(args.get("text", "")),
                "color": args.get("color", DEFAULT_COLORS["label"]),
                "bg": bool(args.get("bg", True)),
                "ttl": int(ttl),
            }
        ]
    if verb == "caption":
        ttl = args.get("ttl") if args.get("ttl_explicit") else DEFAULT_CAPTION_TTL
        return [{"op": "caption", "text": str(args.get("text", "")), "ttl": int(ttl)}]
    return []


# ---------------------------------------------------------------------------
# Key names / app resolution helpers
# ---------------------------------------------------------------------------

KEY_ALIASES: dict[str, str] = {
    "return": "enter",
    "escape": "esc",
    "del": "delete",
    "ins": "insert",
    "pgup": "pageup",
    "pgdn": "pagedown",
    "control": "ctrl",
    "ctrl": "ctrl",
    "shift": "shift",
    "alt": "alt",
    "option": "alt",
    "win": "win",
    "windows": "win",
    "super": "win",
    "meta": "win",
    "spacebar": "space",
    "dot": "period",
    "equals": "equal",
    "grave": "backtick",
    "minus": "minus",
    "print": "printscreen",
    "prtsc": "printscreen",
    "caps": "capslock",
}

KEY_VK: dict[str, int] = {
    "enter": 0x0D,
    "esc": 0x1B,
    "tab": 0x09,
    "space": 0x20,
    "backspace": 0x08,
    "delete": 0x2E,
    "insert": 0x2D,
    "up": 0x26,
    "down": 0x28,
    "left": 0x25,
    "right": 0x27,
    "home": 0x24,
    "end": 0x23,
    "pageup": 0x21,
    "pagedown": 0x22,
    "ctrl": 0x11,
    "shift": 0x10,
    "alt": 0x12,
    "win": 0x5B,
    "capslock": 0x14,
    "printscreen": 0x2C,
    "pause": 0x13,
    "numlock": 0x90,
    "scrolllock": 0x91,
    "minus": 0xBD,
    "equal": 0xBB,
    "comma": 0xBC,
    "period": 0xBE,
    "slash": 0xBF,
    "backslash": 0xDC,
    "semicolon": 0xBA,
    "quote": 0xDE,
    "bracketleft": 0xDB,
    "bracketright": 0xDD,
    "backtick": 0xC0,
    "apps": 0x5D,
    "multiply": 0x6A,
    "add": 0x6B,
    "subtract": 0x6D,
    "decimal": 0x6E,
    "divide": 0x6F,
}
for _i in range(1, 25):
    KEY_VK[f"f{_i}"] = 0x6F + _i  # f1 = 0x70

EXTENDED_VKS = {0x21, 0x22, 0x23, 0x24, 0x25, 0x26, 0x27, 0x28, 0x2D, 0x2E, 0x5B, 0x5C, 0x5D, 0x6F, 0x90}


def normalize_key_name(key: str) -> str:
    k = str(key or "").strip().strip("\"'").lower()
    k = KEY_ALIASES.get(k, k)
    return k


def resolve_key_vk(key: str, *, in_combo: bool = False) -> int | None:
    """Resolve a DSL key name to a Windows virtual-key code, or ``None`` if unsupported."""
    k = normalize_key_name(key)
    if not k:
        return None
    if k in ("cmd", "command"):
        return 0x11 if in_combo else 0x5B
    if k in KEY_VK:
        return KEY_VK[k]
    if len(k) == 1:
        ch = k.upper()
        if "A" <= ch <= "Z" or "0" <= ch <= "9":
            return ord(ch)
        single = {
            "-": 0xBD,
            "=": 0xBB,
            ",": 0xBC,
            ".": 0xBE,
            "/": 0xBF,
            "\\": 0xDC,
            ";": 0xBA,
            "'": 0xDE,
            "[": 0xDB,
            "]": 0xDD,
            "`": 0xC0,
        }
        return single.get(k)
    return None


# --- app aliases -----------------------------------------------------------

ALIAS_TABLE: dict[str, list[tuple[str, str]]] = {}


def _alias(names: list[str], candidates: list[tuple[str, str]]) -> None:
    for name in names:
        ALIAS_TABLE[name.strip().lower()] = candidates


_alias(["notepad", "记事本", "记事簿"], [("search", "notepad"), ("command", "notepad.exe")])
_alias(
    ["calc", "calculator", "计算器"],
    [("search", "计算器"), ("search", "calc"), ("command", "calc.exe"), ("uri", "calculator:")],
)
_alias(
    ["explorer", "资源管理器", "文件资源管理器", "file explorer"],
    [("search", "文件资源管理器"), ("command", "explorer.exe")],
)
_alias(["mspaint", "paint", "画图"], [("search", "画图"), ("search", "paint"), ("command", "mspaint.exe")])
_alias(["cmd", "命令提示符", "command prompt"], [("search", "命令提示符"), ("command", "cmd.exe")])
_alias(["powershell", "pwsh"], [("search", "Windows PowerShell"), ("command", "powershell.exe")])
_alias(
    ["wt", "terminal", "终端", "windows terminal"],
    [("search", "Windows Terminal"), ("search", "终端"), ("command", "wt.exe")],
)
_alias(
    ["msedge", "edge", "microsoft edge"],
    [("search", "Microsoft Edge"), ("command", "msedge.exe"), ("uri", "microsoft-edge:")],
)
_alias(
    ["chrome", "google chrome", "谷歌浏览器"],
    [("search", "Google Chrome"), ("search", "Chrome"), ("command", "chrome.exe")],
)
_alias(["firefox", "火狐"], [("search", "Firefox"), ("command", "firefox.exe")])
_alias(["wechat", "微信", "weixin"], [("search", "微信"), ("search", "WeChat"), ("command", "WeChat.exe")])
_alias(["qq"], [("search", "QQ"), ("command", "QQ.exe")])
_alias(["settings", "设置", "windows settings"], [("uri", "ms-settings:")])
_alias(["taskmgr", "任务管理器", "task manager"], [("command", "taskmgr.exe")])
_alias(["control", "控制面板", "control panel"], [("command", "control.exe")])
_alias(
    ["snippingtool", "截图工具", "snipping tool"],
    [("search", "截图工具"), ("command", "snippingtool.exe"), ("uri", "ms-screenclip:")],
)
_alias(["word", "winword"], [("search", "Word"), ("command", "winword.exe")])
_alias(["excel"], [("search", "Excel"), ("command", "excel.exe")])
_alias(["powerpoint", "ppt"], [("search", "PowerPoint"), ("command", "powerpnt.exe")])
_alias(["outlook"], [("search", "Outlook"), ("command", "outlook.exe")])
_alias(["wordpad", "写字板"], [("search", "写字板"), ("search", "WordPad"), ("command", "write.exe")])


@dataclass
class AppTarget:
    kind: str  # "path" | "uri" | "command"
    value: str


_START_MENU_CACHE: list[tuple[str, str]] | None = None
_START_MENU_LOCK = __import__("threading").Lock()


def _start_menu_entries() -> list[tuple[str, str]]:
    global _START_MENU_CACHE
    if _START_MENU_CACHE is not None:
        return _START_MENU_CACHE
    with _START_MENU_LOCK:
        if _START_MENU_CACHE is not None:
            return _START_MENU_CACHE
        entries: list[tuple[str, str]] = []
        roots: list[Path] = []
        appdata = os.environ.get("APPDATA", "")
        programdata = os.environ.get("PROGRAMDATA", "")
        if appdata:
            roots.append(Path(appdata) / "Microsoft" / "Windows" / "Start Menu" / "Programs")
        if programdata:
            roots.append(Path(programdata) / "Microsoft" / "Windows" / "Start Menu" / "Programs")
        if not roots and os.name == "nt":
            roots.append(
                Path(os.environ.get("USERPROFILE", "C:/Users/Default"))
                / "AppData/Roaming/Microsoft/Windows/Start Menu/Programs"
            )
        for root in roots:
            try:
                if not root.is_dir():
                    continue
                for lnk in root.rglob("*.lnk"):
                    entries.append((lnk.stem.lower(), str(lnk)))
            except OSError:
                continue
        _START_MENU_CACHE = entries
        return entries


def _search_start_menu(query: str) -> str | None:
    q = query.strip().lower()
    if not q:
        return None
    entries = _start_menu_entries()
    for name, path in entries:
        if name == q:
            return path
    for name, path in entries:
        if name.startswith(q) or name.endswith(q):
            return path
    for name, path in entries:
        if q in name:
            return path
    return None


def _looks_like_uri(name: str) -> bool:
    return bool(re.match(r"^[a-zA-Z][a-zA-Z0-9+.\-]*:(?![\\/])", name)) and not re.match(r"^[a-zA-Z]:[\\/]", name)


def resolve_app_target(name: str) -> AppTarget | None:
    """Resolve an app alias / path / URI to a launch target without launching it."""
    raw = str(name or "").strip().strip("\"'").strip()
    if not raw:
        return None
    if _looks_like_uri(raw):
        return AppTarget("uri", raw)
    key = raw.lower()
    if key in ALIAS_TABLE:
        for kind, value in ALIAS_TABLE[key]:
            if kind == "search":
                found = _search_start_menu(value)
                if found:
                    return AppTarget("path", found)
            elif kind == "command":
                return AppTarget("command", value)
            elif kind == "uri":
                return AppTarget("uri", value)
    # explicit paths / lnk / exe
    candidate = Path(os.path.expandvars(raw)).expanduser()
    if candidate.is_file():
        return AppTarget("path", str(candidate))
    if raw.lower().endswith(".lnk"):
        found = _search_start_menu(Path(raw).stem)
        if found:
            return AppTarget("path", found)
    found = _search_start_menu(raw)
    if found:
        return AppTarget("path", found)
    if re.match(r"^[A-Za-z]:[\\/]", raw) and not candidate.exists():
        return None
    if raw.lower().endswith(".exe"):
        if shutil.which(raw) or candidate.is_file():
            return AppTarget("command", raw)
        # Let ShellExecute/App Paths try with the bare executable name as a last resort
        return AppTarget("command", raw) if " " not in raw else None
    if shutil.which(raw):
        return AppTarget("command", raw)
    return None


# ---------------------------------------------------------------------------
# Result model / input backends
# ---------------------------------------------------------------------------


@dataclass
class ActionResult:
    ok: bool
    detail: str = ""
    status: str | None = None

    def __post_init__(self) -> None:
        if self.status is None:
            self.status = "done" if self.ok else "failed"


@dataclass
class BashResult:
    exit_code: int
    stdout: str = ""
    stderr: str = ""
    timed_out: bool = False

    def formatted(self) -> str:
        parts = [f"exit_code={self.exit_code}"]
        if self.timed_out:
            parts.append("timed_out=true")
        parts.append(f"stdout:\n{self.stdout}" if self.stdout else "stdout: (empty)")
        if self.stderr:
            parts.append(f"stderr:\n{self.stderr}")
        return "\n".join(parts)


def _ok(detail: str) -> ActionResult:
    return ActionResult(True, detail, "done")


def _fail(detail: str) -> ActionResult:
    return ActionResult(False, detail, "failed")


def _decode_console(data: bytes) -> str:
    if not data:
        return ""
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        pass
    for encoding in ("mbcs", "gbk", "cp936"):
        try:
            return data.decode(encoding, errors="replace")
        except LookupError:
            continue
    return data.decode("utf-8", errors="replace")


def scroll_notches(amount: float) -> int:
    """Convert a pixel scroll delta into signed wheel notches (1 notch = 120 units)."""
    try:
        d = float(amount)
    except (TypeError, ValueError):
        return 0
    if not math.isfinite(d) or d == 0:
        return 0
    a = abs(d)
    if a <= 20:
        # Small values are treated as an explicit notch count.
        n = int(a)
    else:
        # Windows wheel notch = 120 units; convert pixel deltas at 120/notch.
        n = int(round(a / 120.0))
    n = max(1, min(20, n))
    return n if d > 0 else -n


class BaseInput:
    """Input backend interface; tests can inject fakes."""

    def mouse_move(self, x: int, y: int) -> None:  # pragma: no cover - interface
        raise NotImplementedError

    def click(self, x: int, y: int, button: str = "left") -> None:  # pragma: no cover
        raise NotImplementedError

    def double_click(self, x: int, y: int) -> None:  # pragma: no cover
        raise NotImplementedError

    def drag(self, x1: int, y1: int, x2: int, y2: int, steps: int = 12) -> None:  # pragma: no cover
        raise NotImplementedError

    def stroke(self, points: list[tuple[int, int]], steps_per_segment: int = 4) -> None:  # pragma: no cover
        raise NotImplementedError

    def scroll(self, x: int, y: int, dx: float, dy: float) -> None:  # pragma: no cover
        raise NotImplementedError

    def paste_text(self, text: str) -> tuple[bool, str]:  # pragma: no cover
        raise NotImplementedError

    def press_key(self, key: str) -> tuple[bool, str]:  # pragma: no cover
        raise NotImplementedError

    def hotkey(self, keys: list[str]) -> tuple[bool, str]:  # pragma: no cover
        raise NotImplementedError

    def open_app(self, name: str) -> tuple[bool, str]:  # pragma: no cover
        raise NotImplementedError

    def open_url(self, url: str) -> tuple[bool, str]:  # pragma: no cover
        raise NotImplementedError


class DryRunInput(BaseInput):
    """Records calls and never touches the real mouse / keyboard / clipboard / shell."""

    def __init__(self) -> None:
        self.calls: list[tuple[Any, ...]] = []

    def mouse_move(self, x: int, y: int) -> None:
        self.calls.append(("move", x, y))

    def click(self, x: int, y: int, button: str = "left") -> None:
        self.calls.append(("click", x, y, button))

    def double_click(self, x: int, y: int) -> None:
        self.calls.append(("double_click", x, y))

    def drag(self, x1: int, y1: int, x2: int, y2: int, steps: int = 12) -> None:
        self.calls.append(("drag", x1, y1, x2, y2, steps))

    def stroke(self, points: list[tuple[int, int]], steps_per_segment: int = 4) -> None:
        self.calls.append(("stroke", [(int(p[0]), int(p[1])) for p in points]))

    def scroll(self, x: int, y: int, dx: float, dy: float) -> None:
        self.calls.append(("scroll", x, y, dx, dy))

    def paste_text(self, text: str) -> tuple[bool, str]:
        self.calls.append(("type", text))
        return True, f"已输入 {len(text)} 个字符"

    def press_key(self, key: str) -> tuple[bool, str]:
        vk = resolve_key_vk(key, in_combo=False)
        if vk is None:
            return False, f"未知按键：{key}"
        self.calls.append(("press", normalize_key_name(key), vk))
        return True, f"已按下 {normalize_key_name(key)}"

    def hotkey(self, keys: list[str]) -> tuple[bool, str]:
        for key in keys:
            if resolve_key_vk(key, in_combo=True) is None:
                return False, f"未知按键：{key}"
        self.calls.append(("hotkey", [normalize_key_name(k) for k in keys]))
        return True, f"已按下 {'+'.join(normalize_key_name(k) for k in keys)}"

    def open_app(self, name: str) -> tuple[bool, str]:
        target = resolve_app_target(name)
        if target is None:
            return False, f"未找到应用：{name}"
        self.calls.append(("open_app", name, target.kind, target.value))
        return True, f"已打开应用：{name}"

    def open_url(self, url: str) -> tuple[bool, str]:
        if not re.match(r"^https?://", url, re.IGNORECASE):
            return False, f"仅支持 http/https 链接：{url}"
        self.calls.append(("open_url", url))
        return True, f"已打开链接：{url}"


# --- Win32 structures (only needed on Windows) ------------------------------

if os.name == "nt":
    import ctypes.wintypes as _wt

    ULONG_PTR = ctypes.c_size_t

    class _MOUSEINPUT(ctypes.Structure):
        _fields_ = [
            ("dx", _wt.LONG),
            ("dy", _wt.LONG),
            ("mouseData", _wt.DWORD),
            ("dwFlags", _wt.DWORD),
            ("time", _wt.DWORD),
            ("dwExtraInfo", ULONG_PTR),
        ]

    class _KEYBDINPUT(ctypes.Structure):
        _fields_ = [
            ("wVk", _wt.WORD),
            ("wScan", _wt.WORD),
            ("dwFlags", _wt.DWORD),
            ("time", _wt.DWORD),
            ("dwExtraInfo", ULONG_PTR),
        ]

    class _INPUTUNION(ctypes.Union):
        _fields_ = [("mi", _MOUSEINPUT), ("ki", _KEYBDINPUT)]

    class _INPUT(ctypes.Structure):
        _fields_ = [("type", _wt.DWORD), ("u", _INPUTUNION)]

    INPUT_MOUSE = 0
    INPUT_KEYBOARD = 1
    KEYEVENTF_KEYUP = 0x0002
    KEYEVENTF_EXTENDEDKEY = 0x0001
    KEYEVENTF_UNICODE = 0x0004
    MOUSEEVENTF_LEFTDOWN = 0x0002
    MOUSEEVENTF_LEFTUP = 0x0004
    MOUSEEVENTF_RIGHTDOWN = 0x0008
    MOUSEEVENTF_RIGHTUP = 0x0010
    MOUSEEVENTF_MIDDLEDOWN = 0x0020
    MOUSEEVENTF_MIDDLEUP = 0x0040
    MOUSEEVENTF_WHEEL = 0x0800
    MOUSEEVENTF_HWHEEL = 0x1000
    WHEEL_DELTA = 120
    CF_UNICODETEXT = 13
    GMEM_MOVEABLE = 0x0002
    CREATE_NO_WINDOW = 0x08000000


def _clipboard_get_text() -> str | None:
    if os.name != "nt":
        return None
    try:
        import ctypes.wintypes as wt

        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
        user32.IsClipboardFormatAvailable.argtypes = [wt.UINT]
        user32.IsClipboardFormatAvailable.restype = wt.BOOL
        user32.OpenClipboard.argtypes = [ctypes.c_void_p]
        user32.OpenClipboard.restype = wt.BOOL
        user32.CloseClipboard.restype = wt.BOOL
        user32.GetClipboardData.argtypes = [wt.UINT]
        user32.GetClipboardData.restype = ctypes.c_void_p
        kernel32.GlobalLock.argtypes = [ctypes.c_void_p]
        kernel32.GlobalLock.restype = ctypes.c_void_p
        kernel32.GlobalUnlock.argtypes = [ctypes.c_void_p]
        kernel32.GlobalUnlock.restype = wt.BOOL
        if not user32.IsClipboardFormatAvailable(CF_UNICODETEXT):
            return None
        for _ in range(10):
            if user32.OpenClipboard(None):
                break
            time.sleep(0.02)
        else:
            return None
        try:
            handle = user32.GetClipboardData(CF_UNICODETEXT)
            if not handle:
                return None
            ptr = kernel32.GlobalLock(handle)
            if not ptr:
                return None
            try:
                return ctypes.wstring_at(ptr)
            finally:
                kernel32.GlobalUnlock(handle)
        finally:
            user32.CloseClipboard()
    except Exception:
        return None


def _clipboard_set_text(text: str) -> None:
    if os.name != "nt":
        raise OSError("clipboard unsupported")
    import ctypes.wintypes as wt

    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32
    kernel32.GlobalAlloc.argtypes = [wt.UINT, ctypes.c_size_t]
    kernel32.GlobalAlloc.restype = ctypes.c_void_p
    kernel32.GlobalLock.argtypes = [ctypes.c_void_p]
    kernel32.GlobalLock.restype = ctypes.c_void_p
    kernel32.GlobalUnlock.argtypes = [ctypes.c_void_p]
    kernel32.GlobalUnlock.restype = wt.BOOL
    kernel32.GlobalFree.argtypes = [ctypes.c_void_p]
    kernel32.GlobalFree.restype = ctypes.c_void_p
    user32.OpenClipboard.argtypes = [ctypes.c_void_p]
    user32.OpenClipboard.restype = wt.BOOL
    user32.EmptyClipboard.restype = wt.BOOL
    user32.SetClipboardData.argtypes = [wt.UINT, ctypes.c_void_p]
    user32.SetClipboardData.restype = ctypes.c_void_p
    user32.CloseClipboard.restype = wt.BOOL

    data = text.encode("utf-16-le") + b"\x00\x00"
    handle = kernel32.GlobalAlloc(GMEM_MOVEABLE, len(data))
    if not handle:
        raise OSError("GlobalAlloc 失败")
    ptr = kernel32.GlobalLock(handle)
    if not ptr:
        kernel32.GlobalFree(handle)
        raise OSError("GlobalLock 失败")
    try:
        ctypes.memmove(ptr, data, len(data))
    finally:
        kernel32.GlobalUnlock(handle)
    opened = False
    for _ in range(10):
        if user32.OpenClipboard(None):
            opened = True
            break
        time.sleep(0.02)
    if not opened:
        kernel32.GlobalFree(handle)
        raise OSError("打开剪贴板失败")
    try:
        user32.EmptyClipboard()
        if not user32.SetClipboardData(CF_UNICODETEXT, handle):
            kernel32.GlobalFree(handle)
            raise OSError("写入剪贴板失败")
    finally:
        user32.CloseClipboard()


class WindowsInput(BaseInput):
    """Real Win32 input injection via SetCursorPos + SendInput + clipboard paste."""

    def __init__(self) -> None:
        if os.name != "nt":
            raise RuntimeError("WindowsInput 仅支持 Windows")
        ensure_dpi_awareness()
        self._user32 = ctypes.windll.user32
        self._user32.SetCursorPos.argtypes = [ctypes.c_int, ctypes.c_int]
        self._user32.SetCursorPos.restype = ctypes.c_int
        self._user32.SendInput.argtypes = [_wt.UINT, ctypes.POINTER(_INPUT), ctypes.c_int]
        self._user32.SendInput.restype = _wt.UINT
        self._user32.GetCursorPos.argtypes = [ctypes.POINTER(_wt.POINT)]
        self._user32.GetCursorPos.restype = _wt.BOOL

    # -- primitives --------------------------------------------------------

    def _send(self, inputs: list[Any]) -> None:
        if not inputs:
            return
        arr = (_INPUT * len(inputs))(*inputs)
        sent = self._user32.SendInput(len(inputs), arr, ctypes.sizeof(_INPUT))
        if sent != len(inputs):
            log.debug("SendInput sent %s/%s", sent, len(inputs))

    @staticmethod
    def _mouse(flags: int, dx: int = 0, dy: int = 0, data: int = 0) -> Any:
        inp = _INPUT()
        inp.type = INPUT_MOUSE
        inp.u.mi = _MOUSEINPUT(dx, dy, data & 0xFFFFFFFF, flags, 0, 0)
        return inp

    @staticmethod
    def _key(vk: int = 0, scan: int = 0, flags: int = 0) -> Any:
        inp = _INPUT()
        inp.type = INPUT_KEYBOARD
        inp.u.ki = _KEYBDINPUT(vk, scan, flags, 0, 0)
        return inp

    @staticmethod
    def _key_flags(vk: int, up: bool = False) -> int:
        flags = 0
        if up:
            flags |= KEYEVENTF_KEYUP
        if vk in EXTENDED_VKS:
            flags |= KEYEVENTF_EXTENDEDKEY
        return flags

    def mouse_move(self, x: int, y: int) -> None:
        ensure_dpi_awareness()
        self._user32.SetCursorPos(int(x), int(y))

    def click(self, x: int, y: int, button: str = "left") -> None:
        down, up = {
            "left": (MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP),
            "right": (MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP),
            "middle": (MOUSEEVENTF_MIDDLEDOWN, MOUSEEVENTF_MIDDLEUP),
        }.get(button, (MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP))
        self.mouse_move(x, y)
        time.sleep(0.02)
        self._send([self._mouse(down)])
        time.sleep(0.015)
        self._send([self._mouse(up)])

    def double_click(self, x: int, y: int) -> None:
        self.mouse_move(x, y)
        time.sleep(0.02)
        for _ in range(2):
            self._send([self._mouse(MOUSEEVENTF_LEFTDOWN)])
            time.sleep(0.02)
            self._send([self._mouse(MOUSEEVENTF_LEFTUP)])
            time.sleep(0.05)

    def drag(self, x1: int, y1: int, x2: int, y2: int, steps: int = 12) -> None:
        steps = max(1, int(steps))
        self.mouse_move(x1, y1)
        time.sleep(0.03)
        self._send([self._mouse(MOUSEEVENTF_LEFTDOWN)])
        time.sleep(0.03)
        for i in range(1, steps + 1):
            t = i / steps
            self.mouse_move(int(round(x1 + (x2 - x1) * t)), int(round(y1 + (y2 - y1) * t)))
            time.sleep(0.012)
        time.sleep(0.02)
        self._send([self._mouse(MOUSEEVENTF_LEFTUP)])

    def stroke(self, points: list[tuple[int, int]], steps_per_segment: int = 4) -> None:
        if not points:
            return
        self.mouse_move(points[0][0], points[0][1])
        time.sleep(0.03)
        self._send([self._mouse(MOUSEEVENTF_LEFTDOWN)])
        time.sleep(0.02)
        for a, b in zip(points, points[1:]):
            steps = max(1, int(steps_per_segment))
            for i in range(1, steps + 1):
                t = i / steps
                self.mouse_move(int(round(a[0] + (b[0] - a[0]) * t)), int(round(a[1] + (b[1] - a[1]) * t)))
                time.sleep(0.006)
        time.sleep(0.015)
        self._send([self._mouse(MOUSEEVENTF_LEFTUP)])

    def scroll(self, x: int, y: int, dx: float, dy: float) -> None:
        self.mouse_move(x, y)
        time.sleep(0.02)
        v = scroll_notches(dy)  # positive = down
        h = scroll_notches(dx)  # positive = right
        if v:
            self._send([self._mouse(MOUSEEVENTF_WHEEL, data=-v * WHEEL_DELTA)])
            time.sleep(0.02)
        if h:
            self._send([self._mouse(MOUSEEVENTF_HWHEEL, data=h * WHEEL_DELTA)])
            time.sleep(0.02)

    # -- keyboard / text ---------------------------------------------------

    def _type_unicode(self, text: str) -> None:
        units = text.encode("utf-16-le")
        for i in range(0, len(units), 2):
            code = int.from_bytes(units[i : i + 2], "little")
            if code == 0x0A:  # newline -> Enter
                self._tap_vk(0x0D)
                continue
            self._send([self._key(0, code, KEYEVENTF_UNICODE)])
            self._send([self._key(0, code, KEYEVENTF_UNICODE | KEYEVENTF_KEYUP)])
            time.sleep(0.004)

    def _tap_vk(self, vk: int) -> None:
        self._send([self._key(vk, 0, self._key_flags(vk))])
        time.sleep(0.012)
        self._send([self._key(vk, 0, self._key_flags(vk, up=True))])

    def paste_text(self, text: str) -> tuple[bool, str]:
        text = str(text)
        if text == "":
            return True, "已输入 0 个字符"
        old = _clipboard_get_text()
        try:
            _clipboard_set_text(text)
        except Exception as exc:
            log.debug("clipboard failed (%s); falling back to unicode typing", exc)
            self._type_unicode(text)
            return True, f"已输入 {len(text)} 个字符"
        time.sleep(0.04)
        self._send([self._key(0x11), self._key(0x56)])
        time.sleep(0.03)
        self._send([self._key(0x56, 0, KEYEVENTF_KEYUP), self._key(0x11, 0, KEYEVENTF_KEYUP)])
        time.sleep(0.18)
        if old is not None and old != text:
            try:
                _clipboard_set_text(old)
            except Exception:
                pass
        return True, f"已输入 {len(text)} 个字符"

    def press_key(self, key: str) -> tuple[bool, str]:
        vk = resolve_key_vk(key, in_combo=False)
        if vk is None:
            return False, f"未知按键：{key}"
        self._tap_vk(vk)
        return True, f"已按下 {normalize_key_name(key)}"

    def hotkey(self, keys: list[str]) -> tuple[bool, str]:
        vks: list[int] = []
        for key in keys:
            vk = resolve_key_vk(key, in_combo=True)
            if vk is None:
                return False, f"未知按键：{key}"
            vks.append(vk)
        if not vks:
            return False, "热键为空"
        for vk in vks[:-1]:
            self._send([self._key(vk, 0, self._key_flags(vk))])
            time.sleep(0.015)
        self._tap_vk(vks[-1])
        for vk in reversed(vks[:-1]):
            time.sleep(0.015)
            self._send([self._key(vk, 0, self._key_flags(vk, up=True))])
        return True, f"已按下 {'+'.join(normalize_key_name(k) for k in keys)}"

    # -- launching ---------------------------------------------------------

    def _launch(self, target: AppTarget) -> tuple[bool, str]:
        value = target.value
        try:
            if target.kind == "path":
                os.startfile(value)  # type: ignore[attr-defined]
            elif target.kind == "uri":
                os.startfile(value)  # type: ignore[attr-defined]
            else:
                try:
                    os.startfile(value)  # type: ignore[attr-defined]
                except OSError:
                    subprocess.Popen(
                        ["cmd.exe", "/c", "start", "", value],
                        creationflags=CREATE_NO_WINDOW,
                    )
            return True, value
        except Exception as exc:
            return False, str(exc)

    def open_app(self, name: str) -> tuple[bool, str]:
        target = resolve_app_target(name)
        if target is None:
            return False, f"未找到应用：{name}"
        ok, info = self._launch(target)
        if ok:
            return True, f"已打开应用：{name}"
        return False, f"无法打开应用：{name}（{info}）"

    def open_url(self, url: str) -> tuple[bool, str]:
        url = str(url).strip()
        if not re.match(r"^https?://", url, re.IGNORECASE):
            return False, f"仅支持 http/https 链接：{url}"
        try:
            os.startfile(url)  # type: ignore[attr-defined]
            return True, f"已打开链接：{url}"
        except Exception as exc:
            return False, f"打开链接失败：{exc}"


# ---------------------------------------------------------------------------
# Executor
# ---------------------------------------------------------------------------


async def _emit_op(emit: Callable[[dict[str, Any]], Any] | None, op: dict[str, Any]) -> None:
    """Emit an overlay op; accepts both sync and async emitters."""
    if emit is None:
        return
    result = emit({"type": "overlay", "op": op})
    if inspect.isawaitable(result):
        await result


def _circle_points(args: dict[str, Any]) -> list[tuple[float, float]]:
    cx, cy, r = float(args["cx"]), float(args["cy"]), float(args["r"])
    segments = int(args.get("segments", 36))
    return [
        (cx + r * math.cos(2 * math.pi * i / segments), cy + r * math.sin(2 * math.pi * i / segments))
        for i in range(segments + 1)
    ]


def _ellipse_points(args: dict[str, Any]) -> list[tuple[float, float]]:
    cx, cy = float(args["cx"]), float(args["cy"])
    rx, ry = float(args["rx"]), float(args["ry"])
    angle = math.radians(float(args.get("angle", 0.0)))
    segments = int(args.get("segments", 36))
    ca, sa = math.cos(angle), math.sin(angle)
    pts: list[tuple[float, float]] = []
    for i in range(segments + 1):
        t = 2 * math.pi * i / segments
        ex, ey = rx * math.cos(t), ry * math.sin(t)
        pts.append((cx + ex * ca - ey * sa, cy + ex * sa + ey * ca))
    return pts


class Executor:
    """Executes desktop UI actions; supports a dry-run / fake input backend."""

    def __init__(self, config: Any = None, input_backend: BaseInput | None = None, dry_run: bool = False) -> None:
        self.config = config
        self.dry_run = bool(dry_run) or (input_backend is not None)
        if input_backend is not None:
            self.input: BaseInput = input_backend
        elif dry_run:
            self.input = DryRunInput()
        else:
            self.input = WindowsInput()

    # -- shell -------------------------------------------------------------

    async def run_bash(self, cmd: str, cwd: str | Path | None = None, timeout: float = BASH_TIMEOUT_S) -> BashResult:
        cmd = str(cmd or "").strip()
        if not cmd:
            return BashResult(-1, "", "empty command")
        cwd_path: Path | None = None
        if cwd:
            cwd_path = Path(cwd)
            try:
                cwd_path.mkdir(parents=True, exist_ok=True)
            except OSError:
                pass
        creationflags = CREATE_NO_WINDOW if os.name == "nt" else 0
        try:
            proc = await asyncio.create_subprocess_shell(
                cmd,
                cwd=str(cwd_path) if cwd_path else None,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                creationflags=creationflags,
            )
        except Exception as exc:
            return BashResult(-1, "", f"无法启动命令：{exc}")
        try:
            out, err = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        except asyncio.TimeoutError:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
            try:
                out, err = await asyncio.wait_for(proc.communicate(), timeout=3)
            except Exception:
                out, err = b"", b""
            return BashResult(
                -1,
                _decode_console(out)[:MAX_BASH_OUTPUT],
                (f"命令超时（{int(timeout)} 秒）\n" + _decode_console(err))[:MAX_BASH_OUTPUT],
                True,
            )
        except asyncio.CancelledError:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
            raise
        return BashResult(
            exit_code=int(proc.returncode) if proc.returncode is not None else -1,
            stdout=_decode_console(out)[:MAX_BASH_OUTPUT],
            stderr=_decode_console(err)[:MAX_BASH_OUTPUT],
        )

    # -- actions -----------------------------------------------------------

    async def execute(
        self,
        action: ParsedAction,
        *,
        frame: Frame | None,
        emit: Callable[[dict[str, Any]], Awaitable[None]] | None = None,
        cwd: str | Path | None = None,
    ) -> ActionResult:
        verb = action.verb
        args = action.args

        if is_overlay_action(action):
            return _fail(f"overlay 动作不由执行器处理：{verb}")
        if frame is None and verb not in ("open_app", "open_url", "press", "hotkey", "type", "wait", "run_bash"):
            return _fail("缺少当前截图，无法换算坐标")

        class _OutOfBounds(Exception):
            pass

        def pt(x: float, y: float, strict: bool = True) -> tuple[int, int]:
            assert frame is not None
            try:
                fx, fy = float(x), float(y)
            except (TypeError, ValueError):
                raise _OutOfBounds("坐标无效")
            if not (math.isfinite(fx) and math.isfinite(fy)):
                raise _OutOfBounds("坐标无效")
            if strict and (fx < -2 or fy < -2 or fx > frame.width + 2 or fy > frame.height + 2):
                raise _OutOfBounds(f"坐标超出屏幕范围：({fx:g}, {fy:g})，截图尺寸 {frame.width}x{frame.height}")
            return frame_to_screen(fx, fy, frame)

        async def cursor(x: int, y: int, kind: str, down: bool = False) -> None:
            await _emit_op(emit, {"op": "cursor", "x": int(x), "y": int(y), "kind": kind, "down": bool(down)})

        async def run(func: Callable[..., Any], *fargs: Any) -> Any:
            return await asyncio.to_thread(func, *fargs)

        try:
            if verb == "move":
                px, py = pt(args["x"], args["y"])
                await cursor(px, py, "move")
                await run(self.input.mouse_move, px, py)
                return _ok(f"已移动鼠标到 ({px}, {py})")
            if verb in ("click", "double_click", "right_click"):
                px, py = pt(args["x"], args["y"])
                if verb == "click":
                    button = args.get("button", "left")
                    kind = {"left": "click", "right": "right", "middle": "click"}.get(button, "click")
                    await cursor(px, py, kind)
                    await run(self.input.click, px, py, button)
                    label = {"left": "左键", "right": "右键", "middle": "中键"}.get(button, f"{button} 键")
                    return _ok(f"已{label}点击 ({px}, {py})")
                if verb == "double_click":
                    await cursor(px, py, "double")
                    await run(self.input.double_click, px, py)
                    return _ok(f"已双击 ({px}, {py})")
                await cursor(px, py, "right")
                await run(self.input.click, px, py, "right")
                return _ok(f"已右键点击 ({px}, {py})")
            if verb == "drag":
                sx1, sy1 = pt(args["x1"], args["y1"])
                sx2, sy2 = pt(args["x2"], args["y2"])
                await cursor(sx1, sy1, "drag", True)
                await run(self.input.drag, sx1, sy1, sx2, sy2)
                await cursor(sx2, sy2, "drag", False)
                return _ok(f"已拖动 ({sx1}, {sy1}) → ({sx2}, {sy2})")
            if verb == "stroke":
                assert frame is not None
                pts = [pt(p[0], p[1]) for p in args.get("points", [])]
                if len(pts) < 2:
                    return _fail("stroke 至少需要两个坐标点")
                await cursor(pts[0][0], pts[0][1], "drag", True)
                await run(self.input.stroke, pts)
                await cursor(pts[-1][0], pts[-1][1], "drag", False)
                return _ok(f"已绘制折线（{len(pts)} 个点）")
            if verb in ("circle", "ellipse") and "color" not in args:
                assert frame is not None
                raw_pts = _circle_points(args) if verb == "circle" else _ellipse_points(args)
                pts = [pt(x, y, False) for x, y in raw_pts]
                if len(pts) < 2:
                    return _fail("图形坐标无效")
                await cursor(pts[0][0], pts[0][1], "drag", True)
                await run(self.input.stroke, pts)
                await cursor(pts[-1][0], pts[-1][1], "drag", False)
                name = "圆形" if verb == "circle" else "椭圆"
                return _ok(f"已拖拽绘制{name}")
            if verb == "scroll":
                px, py = pt(args["x"], args["y"])
                dx = float(args.get("dx", 0))
                dy = float(args.get("dy", 0))
                await cursor(px, py, "move")
                await run(self.input.scroll, px, py, dx, dy)
                return _ok(f"已滚动 ({int(dx)}, {int(dy)})")
            if verb == "type":
                text = str(args.get("text", ""))
                if text == "":
                    return _fail("没有可输入的文字")
                ok, detail = await run(self.input.paste_text, text)
                return _ok(detail) if ok else _fail(detail)
            if verb == "press":
                key = str(args.get("key", ""))
                if resolve_key_vk(key, in_combo=False) is None:
                    return _fail(f"未知按键：{key}")
                ok, detail = await run(self.input.press_key, key)
                return _ok(detail) if ok else _fail(detail)
            if verb == "hotkey":
                keys = list(args.get("keys", []))
                for key in keys:
                    if resolve_key_vk(key, in_combo=True) is None:
                        return _fail(f"未知按键：{key}")
                ok, detail = await run(self.input.hotkey, keys)
                return _ok(detail) if ok else _fail(detail)
            if verb == "wait":
                ms = int(args.get("ms", 0))
                if ms > 0:
                    await asyncio.sleep(ms / 1000.0)
                return _ok(f"已等待 {ms} ms")
            if verb == "open_app":
                name = str(args.get("text", "")).strip()
                if not name:
                    return _fail("应用名称为空")
                ok, detail = await run(self.input.open_app, name)
                return _ok(detail) if ok else _fail(detail)
            if verb == "open_url":
                url = str(args.get("text", "")).strip()
                if not url:
                    return _fail("链接为空")
                if re.match(r"^[a-zA-Z][a-zA-Z0-9+.\-]*://", url):
                    if not re.match(r"^https?://", url, re.IGNORECASE):
                        return _fail(f"仅支持 http/https 链接：{url}")
                elif re.match(r"^[a-zA-Z][a-zA-Z0-9+.\-]*:(?!\d)", url):
                    # Explicit non-http scheme (javascript:, file:, mailto:...).
                    return _fail(f"仅支持 http/https 链接：{url}")
                else:
                    url = "https://" + url
                ok, detail = await run(self.input.open_url, url)
                return _ok(detail) if ok else _fail(detail)
            return _fail(f"不支持的动作：{verb}")
        except asyncio.CancelledError:
            raise
        except _OutOfBounds as exc:
            return _fail(str(exc))
        except Exception as exc:  # never let an executor bug crash the agent loop
            log.exception("action %s failed unexpectedly", verb)
            return _fail(f"执行 {verb} 失败：{exc}")
