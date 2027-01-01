"""Agent orchestration: native tool loop, deterministic guard, conversation context,
reflection, approval, steering and history bookkeeping.

The module is independent from the transport layer: the server (or tests)
pushes events into :meth:`Agent.handle_message` and receives protocol events
through ``broadcast`` / ``emitter``.

Design summary
--------------
* Every fast step sends the real conversation history (OpenAI-style messages)
  plus the current screenshot and the native function schemas to the model.
* Native tool calls (``desktop``, ``plan``, ``run_bash``, ``recall_history``,
  ``recall``, ``remember``, ``browser``) and the legacy text DSL both feed a
  single deterministic :mod:`guard` evaluation.  Side effects need explicit
  user approval, regardless of whether the model included an ``ask`` action.
* Reflection is a separate, strict JSON verifier that receives the full
  conversation and a fresh screenshot and may use verification tools.
* Steering messages are appended to the conversation/history at arrival and
  drained into the context at a safe step boundary, so they are never lost.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import math
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable

from .actions import (
    DEFAULT_COLORS,
    DEFAULT_WIDTHS,
    ActionResult,
    BaseInput,  # noqa: F401  (re-exported for tests that inject fakes)
    DryRunInput,
    Executor,
    ParsedAction,
    build_overlay_ops,
    is_overlay_action,
    is_ui_action,
    normalize_color,
    parse_script,
)
from .config import ConfigStore
from .context import ContextWindow
from .guard import APPROVAL, GuardBatch, GuardDecision, GuardItem, approval_message, evaluate
from .history import HistoryStore, now_ms
from .input_guard import InputGuard, InputGuardError, action_kind
from .llm import (
    FakeBackend,
    LLMClient,
    LLMError,
    is_fake_mode,
    parse_json_loose,
    parse_tool_calls,
    user_content,
)
from .proactive import ProactiveWatcher
from .prompts import (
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
    unknown_action_note,
)
from .screen import Frame, ScreenProvider

log = logging.getLogger("reskydive.agent")

APPROVAL_TIMEOUT_S = 120.0
MAX_CONSECUTIVE_FAILURES = 5
STEER_REQUEST_PREFIX = "\n\n[用户追加指令] "
MAX_REFLECTION_TOOL_ROUNDS = 4
MAX_ACTIONS_PER_STEP = 8
MAX_TOOL_RESULT_CHARS = 6000

ALLOWED_TRANSITIONS: dict[str, set[str]] = {
    "idle": {"working", "listening", "locked"},
    "listening": {"idle", "working", "locked"},
    "working": {"idle", "approval", "error"},
    "approval": {"working", "idle", "error"},
    "error": {"idle", "working", "listening", "locked", "error"},
    "locked": {"idle"},
}

FAST_TOOL_VERBS = {"run_bash", "recall_history", "remember", "recall"}
NON_ACTION_VERBS = {"noop", "done", "escalate", "ask"}
TEXT_VERBS = {"say", "done", "escalate", "ask", "type", "open_app", "open_url"}

_ACTION_DETAIL = {
    "click": "正在点击…",
    "double_click": "正在双击…",
    "right_click": "正在右键点击…",
    "drag": "正在拖动…",
    "stroke": "正在绘制…",
    "scroll": "正在滚动…",
    "move": "正在移动鼠标…",
    "type": "正在输入…",
    "press": "正在按键…",
    "hotkey": "正在按键…",
    "open_app": "正在打开应用…",
    "open_url": "正在打开网页…",
    "wait": "等待中…",
}


def _as_bool(value: Any, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        v = value.strip().lower()
        if v in ("1", "true", "yes", "on"):
            return True
        if v in ("0", "false", "no", "off", ""):
            return False
    return default


def _safe_int(value: Any, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _finish_num(value: Any) -> str:
    if isinstance(value, bool):
        return str(value).lower()
    if isinstance(value, (int, float)):
        if isinstance(value, float) and value.is_integer():
            return str(int(value))
        return f"{value:.4f}".rstrip("0").rstrip(".")
    return str(value)


def _as_number(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) else None


def fmt_action_raw(action: ParsedAction) -> str:
    """Readable, DSL-like label used in approval cards and action records."""
    verb = action.verb
    args = action.args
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
        text = str(args.get("text", ""))
        if verb == "open_url":
            text = str(args.get("url") or args.get("text") or "")
        elif verb == "open_app":
            text = str(args.get("app") or args.get("text") or "")
        if verb in ("say", "done", "escalate", "ask", "type"):
            return f"{verb} {json.dumps(text, ensure_ascii=False)}"
        return f"{verb} {json.dumps(text, ensure_ascii=False)}"
    if verb in ("noop", "clear"):
        return verb
    if verb in ("click", "double_click", "right_click", "move"):
        raw = f"{verb} {_finish_num(args.get('x'))} {_finish_num(args.get('y'))}"
        if verb == "click" and args.get("button") not in (None, "", "left"):
            raw += f" {args.get('button')}"
        return raw
    if verb == "drag":
        return f"drag {_finish_num(args.get('x1'))} {_finish_num(args.get('y1'))} {_finish_num(args.get('x2'))} {_finish_num(args.get('y2'))}"
    if verb == "scroll":
        return f"scroll {_finish_num(args.get('x'))} {_finish_num(args.get('y'))} {_finish_num(args.get('dx'))} {_finish_num(args.get('dy'))}"
    if verb == "press":
        return f"press {args.get('key')}"
    if verb == "hotkey":
        return "hotkey " + "+".join(str(k) for k in (args.get("keys") or []))
    if verb == "wait":
        return f"wait {_safe_int(args.get('ms'), 0)}"
    if verb == "stroke":
        pts = " ".join(f"{_finish_num(p[0])} {_finish_num(p[1])}" for p in args.get("points") or [])
        return f"stroke {pts}".strip()
    if verb in ("pen", "marker"):
        pts = " ".join(f"{_finish_num(p[0])} {_finish_num(p[1])}" for p in args.get("points") or [])
        return f"{verb} {pts}".strip()
    if verb == "circle":
        raw = f"circle {_finish_num(args.get('cx'))} {_finish_num(args.get('cy'))} {_finish_num(args.get('r'))}"
        if args.get("color"):
            raw += f" color={args.get('color')}"
        return raw
    if verb == "ellipse":
        raw = f"ellipse {_finish_num(args.get('cx'))} {_finish_num(args.get('cy'))} {_finish_num(args.get('rx'))} {_finish_num(args.get('ry'))}"
        if args.get("color"):
            raw += f" color={args.get('color')}"
        return raw
    if verb == "label":
        return f"label {_finish_num(args.get('x'))} {_finish_num(args.get('y'))} {json.dumps(str(args.get('text', '')), ensure_ascii=False)}"
    if verb == "caption":
        return f"caption {json.dumps(str(args.get('text', '')), ensure_ascii=False)}"
    return f"{verb} {json.dumps(args, ensure_ascii=False)}"


def _tool_raw(name: str, args: dict[str, Any]) -> str:
    name = name.strip().lower()
    if name in ("plan", "update_plan"):
        return "plan " + str(args.get("plan") or args.get("next_action_plan") or args.get("text") or "")[:240]
    if name == "run_bash":
        return "run_bash " + json.dumps(str(args.get("command") or args.get("cmd") or ""), ensure_ascii=False)
    if name in ("recall_history", "recall"):
        limit = _safe_int(args.get("limit"), 8)
        return f"{name} {json.dumps(str(args.get('query') or args.get('keyword') or args.get('text') or ''), ensure_ascii=False)} limit={limit}"
    if name == "remember":
        return "remember " + json.dumps(
            str(args.get("text") or args.get("content") or args.get("fact") or ""), ensure_ascii=False
        )
    if name == "browser":
        action = str(args.get("action") or "").strip().lower()
        parts = [f"browser {action}".strip()]
        if args.get("url") not in (None, ""):
            parts.append(str(args.get("url")))
        if args.get("selector") not in (None, ""):
            parts.append(str(args.get("selector")))
        if args.get("text") is not None:
            parts.append("text=" + json.dumps(str(args.get("text")), ensure_ascii=False))
        if args.get("key") not in (None, ""):
            parts.append("key=" + str(args.get("key")))
        if args.get("path") not in (None, ""):
            parts.append("path=" + str(args.get("path")))
        if args.get("ms") not in (None, ""):
            parts.append("ms=" + str(args.get("ms")))
        return " ".join(p for p in parts if p)
    return f"{name} {json.dumps(args, ensure_ascii=False)}"


def _without_effect(args: dict[str, Any]) -> dict[str, Any]:
    """Drop the guard-only ``effect`` hint before passing args to a tool."""
    if not isinstance(args, dict):
        return {}
    if "effect" not in args:
        return args
    return {k: v for k, v in args.items() if k != "effect"}


def _is_executable_entry(entry: Any) -> bool:
    """Whether an entry counts towards the per-step executable-action cap."""
    guard = getattr(entry, "guard", None)
    return not (guard is not None and guard.kind in ("text", "question"))


def _guard_kind(action: ParsedAction) -> str:
    verb = action.verb
    if verb == "ask":
        return "question"
    if verb in ("say", "done", "noop", "escalate"):
        return "text"
    if verb in FAST_TOOL_VERBS:
        return "tool"
    if is_overlay_action(action):
        return "overlay"
    return "ui"


def _valid_points(value: Any, *, minimum: int = 2) -> list[list[float]] | None:
    if not isinstance(value, list):
        return None
    points: list[list[float]] = []
    for item in value:
        if isinstance(item, (list, tuple)) and len(item) >= 2:
            x = _as_number(item[0])
            y = _as_number(item[1])
            if x is None or y is None:
                return None
            points.append([x, y])
        elif isinstance(item, dict):
            x = _as_number(item.get("x"))
            y = _as_number(item.get("y"))
            if x is None or y is None:
                return None
            points.append([x, y])
        else:
            return None
    return points if len(points) >= minimum else None


def action_from_tool_args(args: dict[str, Any]) -> ParsedAction | None:
    """Convert a native ``desktop`` tool call into a :class:`ParsedAction`."""
    if not isinstance(args, dict):
        return None
    verb = str(args.get("action") or args.get("verb") or "").strip().lower()
    if verb not in DESKTOP_TOOL_ACTIONS:
        return None
    out: dict[str, Any] = {}
    if verb in ("say", "done", "escalate", "ask", "type"):
        text = args.get("text")
        if text is None:
            text = ""
        out["text"] = str(text)
    elif verb == "open_url":
        text = args.get("url") if args.get("url") is not None else args.get("text")
        if text is None:
            return None
        out["text"] = str(text)
    elif verb == "open_app":
        text = args.get("app") if args.get("app") is not None else args.get("text")
        if text is None:
            return None
        out["text"] = str(text)
    elif verb == "move":
        x, y = _as_number(args.get("x")), _as_number(args.get("y"))
        if x is None or y is None:
            return None
        out = {"x": x, "y": y}
    elif verb in ("click", "double_click", "right_click"):
        x, y = _as_number(args.get("x")), _as_number(args.get("y"))
        if x is None or y is None:
            return None
        out = {"x": x, "y": y}
        if verb == "click":
            button = str(args.get("button") or "left").strip().lower()
            button = {"l": "left", "r": "right", "m": "middle"}.get(button, button)
            if button not in ("left", "right", "middle"):
                button = "left"
            out["button"] = button
    elif verb == "drag":
        vals = [_as_number(args.get(k)) for k in ("x1", "y1", "x2", "y2")]
        if any(v is None for v in vals):
            return None
        out = {"x1": vals[0], "y1": vals[1], "x2": vals[2], "y2": vals[3]}
    elif verb == "scroll":
        vals = [_as_number(args.get(k)) for k in ("x", "y", "dx", "dy")]
        if any(v is None for v in vals):
            return None
        out = {"x": vals[0], "y": vals[1], "dx": vals[2], "dy": vals[3]}
    elif verb == "press":
        key = str(args.get("key") or "").strip().lower()
        if not key:
            return None
        out = {"key": key}
    elif verb == "hotkey":
        raw_keys = args.get("keys") if args.get("keys") is not None else (args.get("key") or args.get("text"))
        if isinstance(raw_keys, str):
            keys = [k.strip().lower() for k in raw_keys.split("+") if k.strip()]
        elif isinstance(raw_keys, list):
            keys = [str(k).strip().lower() for k in raw_keys if str(k).strip()]
        else:
            keys = []
        if not keys:
            return None
        out = {"keys": keys}
    elif verb == "wait":
        ms = _as_number(args.get("ms"))
        if ms is None:
            ms = _as_number(args.get("durationMs"))
        if ms is None:
            return None
        out = {"ms": int(max(0, min(60000, round(ms))))}
    elif verb == "stroke":
        points = _valid_points(args.get("points"), minimum=2)
        if points is None:
            return None
        out = {"points": points}
    elif verb in ("pen", "marker"):
        points = _valid_points(args.get("points"), minimum=2)
        if points is None:
            return None
        width = _as_number(args.get("width"))
        ttl = _as_number(args.get("ttl"))
        ttl_explicit = "ttl" in args and ttl is not None
        out = {
            "points": points,
            "color": normalize_color(str(args.get("color") or DEFAULT_COLORS[verb]), DEFAULT_COLORS[verb]),
            "width": int(max(1, min(80, round(width)))) if width is not None else DEFAULT_WIDTHS[verb],
            "ttl": int(max(500, min(600000, round(ttl)))) if ttl is not None else 60000,
            "ttl_explicit": ttl_explicit,
        }
    elif verb in ("circle", "ellipse"):
        if verb == "circle":
            cx, cy, r = (_as_number(args.get(k)) for k in ("cx", "cy", "r"))
            if cx is None or cy is None or r is None or r <= 0:
                return None
            out = {"cx": cx, "cy": cy, "r": r}
        else:
            cx, cy, rx, ry = (_as_number(args.get(k)) for k in ("cx", "cy", "rx", "ry"))
            if cx is None or cy is None or rx is None or ry is None or rx <= 0 or ry <= 0:
                return None
            angle = _as_number(args.get("angle"))
            out = {"cx": cx, "cy": cy, "rx": rx, "ry": ry, "angle": angle if angle is not None else 0.0}
        has_color = bool(str(args.get("color") or "").strip())
        if has_color:
            width = _as_number(args.get("width"))
            ttl = _as_number(args.get("ttl"))
            out["color"] = normalize_color(str(args.get("color")), DEFAULT_COLORS[verb])
            out["width"] = (
                int(max(1, min(80, round(width)))) if width is not None and width > 0 else DEFAULT_WIDTHS[verb]
            )
            out["ttl"] = int(max(500, min(600000, round(ttl)))) if ttl is not None else 60000
            out["ttl_explicit"] = ttl is not None
            segments = _as_number(args.get("segments"))
            if segments is not None:
                out["segments"] = int(max(8, min(180, round(segments))))
        else:
            segments = _as_number(args.get("segments"))
            if segments is not None and verb == "circle":
                out["segments"] = int(max(8, min(180, round(segments))))
            elif segments is not None and verb == "ellipse":
                out["segments"] = int(max(8, min(180, round(segments))))
        if verb == "ellipse" and not args.get("actions"):
            segments = _as_number(args.get("segments"))
            if has_color and segments is not None:
                out["segments"] = int(max(8, min(180, round(segments))))
    elif verb == "label":
        x, y = _as_number(args.get("x")), _as_number(args.get("y"))
        if x is None or y is None:
            return None
        text = args.get("text")
        if text is None:
            return None
        ttl = _as_number(args.get("ttl"))
        out = {
            "x": x,
            "y": y,
            "text": str(text),
            "color": normalize_color(str(args.get("color") or DEFAULT_COLORS["label"]), DEFAULT_COLORS["label"]),
            "bg": _as_bool(args.get("bg"), True),
            "ttl": int(max(500, min(600000, round(ttl)))) if ttl is not None else 60000,
            "ttl_explicit": ttl is not None,
        }
    elif verb == "caption":
        text = args.get("text")
        if text is None:
            return None
        ttl = _as_number(args.get("ttl"))
        out = {
            "text": str(text),
            "ttl": int(max(500, min(600000, round(ttl)))) if ttl is not None else 6000,
            "ttl_explicit": ttl is not None,
        }
    elif verb in ("clear", "noop"):
        out = {}
    else:
        return None
    action = ParsedAction(verb=verb, args=out, raw="")
    action.raw = fmt_action_raw(action)
    return action


def _dsl_tool_args(verb: str, action: ParsedAction) -> dict[str, Any]:
    text = str(action.args.get("text") or "").strip()
    if verb == "run_bash":
        return {"command": text}
    if verb in ("recall_history", "recall"):
        return {"query": text}
    if verb == "remember":
        return {"text": text}
    return {"text": text}


def _say_partial_from(raw_text: str) -> str:
    """Extract accumulated ``say`` text from partial DSL output (fallback mode)."""
    if not raw_text:
        return ""
    lines = raw_text.splitlines()
    parts: list[str] = []
    for idx, line in enumerate(lines):
        stripped = line.strip()
        if stripped.startswith("```"):
            continue
        if not stripped.lower().startswith("say"):
            continue
        rest = stripped[3:]
        if rest and not rest[0].isspace() and rest[0] not in ('"', "'"):
            continue
        rest = rest.strip()
        if rest[:1] in ('"', "'"):
            quote = rest[0]
            buf: list[str] = []
            i = 1
            closed = False
            while i < len(rest):
                ch = rest[i]
                if ch == "\\" and i + 1 < len(rest):
                    buf.append(rest[i + 1])
                    i += 2
                    continue
                if ch == quote:
                    closed = True
                    break
                buf.append(ch)
                i += 1
            text = "".join(buf)
            if closed or idx == len(lines) - 1:
                parts.append(text)
        else:
            if idx != len(lines) - 1:
                parts.append(rest)
    return "\n".join(p for p in parts if p).strip()


@dataclass
class PlanResult:
    """Outcome of one slow/reflection call."""

    task_completed: bool = False
    should_continue: bool = False
    plan_text: str = ""
    raw: str = ""
    error: str = ""


@dataclass
class Transcript:
    id: str
    role: str
    text: str
    partial: bool
    ts: int = field(default_factory=now_ms)


@dataclass
class StepEntry:
    """One action or tool call extracted from a model response."""

    origin: str  # "native" | "dsl"
    kind: str  # "desktop" | "tool" | "error"
    name: str
    call_id: str | None = None
    args: dict[str, Any] = field(default_factory=dict)
    action: ParsedAction | None = None
    guard: GuardItem | None = None
    decision: GuardDecision | None = None
    error: str = ""
    is_ui: bool = False


class Agent:
    """Single-agent brain shared by all connected UI clients."""

    def __init__(
        self,
        config: ConfigStore,
        *,
        history: HistoryStore | None = None,
        llm: LLMClient | None = None,
        screen: Any = None,
        executor: Executor | None = None,
        fake_llm: FakeBackend | None = None,
        emitter: Callable[[dict], Any] | None = None,
        input_backend: BaseInput | None = None,
        input_guard: Any | None = None,
    ) -> None:
        self.config = config
        self.history = history if history is not None else HistoryStore(config.data_dir)
        if screen is None:
            if FakeBackend is not None and _env_fake_screen():
                from .screen import SyntheticScreen

                screen = SyntheticScreen()
            else:
                screen = ScreenProvider(config)
        self.screen = screen
        if executor is None:
            if input_backend is None and _env_dry_run():
                input_backend = DryRunInput()
            executor = Executor(config, input_backend=input_backend)
        elif input_backend is not None and getattr(executor, "input", None) is None:
            executor.input = input_backend
        self.executor = executor
        if llm is None:
            fake = fake_llm if fake_llm is not None else (FakeBackend() if is_fake_mode() else None)
            llm = LLMClient(config, fake_backend=fake)
        self.llm = llm
        self.fake_mode = bool(getattr(self.llm, "fake", False))
        self._input_guard_injected = input_guard is not None
        self.input_guard: Any = input_guard if input_guard is not None else InputGuard()
        self._input_target_error = ""

        self._emitter = emitter
        self.broadcast: Callable[[dict], Any] | None = None

        # Event plumbing ------------------------------------------------------
        self._inbox: asyncio.Queue[dict] = asyncio.Queue()
        self._out: asyncio.Queue[dict] = asyncio.Queue()
        self._worker: asyncio.Task | None = None
        self._pump: asyncio.Task | None = None
        self._cleanup_task: asyncio.Task | None = None
        self._bg_tasks: set[asyncio.Task] = set()

        # Conversation context (persistent across turns, bounded/compacted).
        brain = self._brain()
        self.context = ContextWindow(limit_tokens=_safe_int(brain.get("contextWindowTokens"), 131072))
        self.context.set_system(FAST_SYSTEM)

        # Session / turn state ------------------------------------------------
        self.session_id: str | None = None
        self._turn_id = 0
        self._current_task: asyncio.Task | None = None
        self._u_seq = 0
        self._a_seq = 0
        self._pending_steers: list[str] = []
        self._request_text = ""
        self._plan_text = ""
        self._planned = False
        self._reflections = 0
        self._tool_injections: list[str] = []
        self._reflect_history: list[str] = []
        self._turn_action_lines: list[str] = []
        self._last_result: ActionResult | None = None
        self._last_action_raw = ""
        self._step = 0
        self._consecutive_failures = 0
        self._last_frame: Frame | None = None
        self._last_user_text = ""
        self._last_assistant_text = ""
        self._approval_event: asyncio.Event | None = None
        self._approval_decision: str | None = None
        self._pending_approval: dict[str, Any] | None = None
        self._approval_seq = 0
        self._turn_reply_sent = False
        self._act_seq = 0
        self._browser_sandbox: Any | None = None
        self._tts: Any | None = None
        self._tts_task: asyncio.Task | None = None
        self._voice: Any | None = None
        self._voice_gate_depth = 0
        self._proactive: ProactiveWatcher | None = None
        self._early_partial_started = False
        self._shutting_down = False

        # Public state --------------------------------------------------------
        self.state = "idle"
        self.state_detail = ""
        self._state_since = now_ms()
        self._last_activity = time.time()

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    async def start(self) -> None:
        if self._worker is None or self._worker.done():
            self._worker = asyncio.create_task(self._inbox_loop(), name="agent-inbox")
        if self._pump is None or self._pump.done():
            self._pump = asyncio.create_task(self._out_loop(), name="agent-out")
        if self._cleanup_task is None or self._cleanup_task.done():
            self._cleanup_task = asyncio.create_task(self._cleanup_loop(), name="agent-cleanup")
        if self._proactive is None:
            self._proactive = ProactiveWatcher(
                self.screen.capture,
                self._on_proactive_change,
                can_watch=self._can_proactive_watch,
            )
        self._sync_proactive_config()
        self._proactive.start()

    async def shutdown(self) -> None:
        self._shutting_down = True
        if self._proactive is not None:
            try:
                await self._proactive.stop()
            except Exception:
                pass
            self._proactive = None
        await self.cancel_current("shutdown")
        tasks = [self._worker, self._pump, self._cleanup_task]
        for task in tasks:
            if task is not None and not task.done():
                task.cancel()
        for task in tasks:
            if task is not None:
                try:
                    await task
                except (asyncio.CancelledError, Exception):
                    pass
        for task in list(self._bg_tasks):
            if not task.done():
                task.cancel()
        self._worker = self._pump = self._cleanup_task = None
        if self._browser_sandbox is not None:
            try:
                await self._browser_sandbox.close()
            except Exception:
                pass
            self._browser_sandbox = None
        try:
            self.history.close()
        except Exception:
            pass

    # ------------------------------------------------------------------
    # Inbound messages (from WS clients or audio)
    # ------------------------------------------------------------------

    def handle_message(self, msg: dict[str, Any]) -> None:
        """Queue one protocol message for asynchronous handling."""
        if isinstance(msg, dict):
            try:
                self._inbox.put_nowait(dict(msg))
            except Exception:  # pragma: no cover - queue is unbounded
                log.exception("failed to enqueue message")

    def enqueue_user_text(self, text: str) -> None:
        self.handle_message({"type": "user_text", "text": str(text or "")})

    async def _inbox_loop(self) -> None:
        try:
            while True:
                msg = await self._inbox.get()
                try:
                    await self._dispatch_inbox(msg)
                except Exception:  # pragma: no cover - defensive
                    log.exception("inbox dispatch failed for %r", msg.get("type"))
        except asyncio.CancelledError:
            raise

    async def _dispatch_inbox(self, msg: dict[str, Any]) -> None:
        mtype = msg.get("type")
        if mtype == "user_text":
            text = str(msg.get("text") or "").strip()
            if text:
                await self._handle_user_text(text)
        elif mtype == "stop":
            await self.cancel_current("stop")
        elif mtype == "unlock":
            self._last_activity = time.time()
            if self.state == "locked":
                self.set_state("idle", "已解锁")
        elif mtype == "approval_response":
            self._handle_approval_response(msg)

    async def _handle_user_text(self, text: str) -> None:
        self._last_activity = time.time()
        self._early_partial_started = False
        await self._stop_tts()
        if self.state == "locked":
            self.set_state("idle", "已从闲置锁定恢复")
            self._emit_notice("已从闲置锁定恢复")
        task = self._current_task
        if task is not None and not task.done():
            # Never drop a displayed message. It is recorded now and appended to
            # the model context at the next safe step boundary (after any
            # assistant tool_calls/tool results pair is complete).
            self._pending_steers.append(text)
            self._publish_user(text, add_history=True)
            log.info("steering running turn: %s", text[:80])
            return
        self._start_turn(text)

    # ------------------------------------------------------------------
    # State & event emission
    # ------------------------------------------------------------------

    def set_state(self, state: str, detail: str = "", *, force: bool = False) -> bool:
        if not force and state != self.state:
            allowed = ALLOWED_TRANSITIONS.get(self.state, set())
            if state not in allowed:
                log.debug("state transition skipped: %s -> %s", self.state, state)
                return False
        if state == self.state and detail == self.state_detail:
            return False
        self.state = state
        self.state_detail = detail
        self._state_since = now_ms()
        self._emit(self.state_event())
        return True

    def state_event(self) -> dict[str, Any]:
        return {
            "type": "state",
            "state": self.state,
            "detail": self.state_detail,
            "since": self._state_since,
        }

    def _emit(self, event: dict[str, Any]) -> None:
        event = dict(event)
        event.setdefault("ts", now_ms())
        self._out.put_nowait(event)

    def _emit_notice(self, text: str, level: str = "info") -> None:
        self._emit({"type": "notice", "level": level, "message": str(text)})

    def _emit_error(self, message: str) -> None:
        self._emit({"type": "error", "message": message, "fatal": False})

    def _emit_action(self, command: str, verb: str, status: str, detail: str = "") -> None:
        self._act_seq += 1
        self._emit(
            {
                "type": "action",
                "id": f"act{self._act_seq}",
                "command": command,
                "verb": verb,
                "status": status,
                "detail": str(detail or ""),
                "ts": now_ms(),
            }
        )

    def _emit_transcript(self, tid: str, role: str, text: str, partial: bool) -> None:
        self._emit(
            {
                "type": "transcript",
                "id": tid,
                "role": role,
                "text": text,
                "partial": partial,
                "ts": now_ms(),
            }
        )

    def peek_user_transcript_id(self) -> str:
        """Transcript id the next final user line will use (for partial streaming)."""
        return f"u{self._u_seq + 1}"

    async def _out_loop(self) -> None:
        try:
            while True:
                event = await self._out.get()
                try:
                    await self._dispatch_out(event)
                except Exception:  # pragma: no cover - broadcast failures are isolated
                    log.exception("out event dispatch failed for %r", event.get("type"))
        except asyncio.CancelledError:
            raise

    async def _dispatch_out(self, event: dict[str, Any]) -> None:
        cb = self.broadcast or self._emitter
        if cb is None:
            return
        try:
            res = cb(event)
            if inspect.isawaitable(res):
                await res
        except Exception:
            log.exception("broadcast failed for %r", event.get("type"))

    def _spawn_bg(self, coro: Any) -> asyncio.Task:
        task = asyncio.ensure_future(coro)
        self._bg_tasks.add(task)

        def _done(t: asyncio.Task) -> None:
            self._bg_tasks.discard(t)
            if not t.cancelled():
                try:
                    t.exception()
                except Exception:
                    pass

        task.add_done_callback(_done)
        return task

    # ------------------------------------------------------------------
    # Public helpers for server / audio
    # ------------------------------------------------------------------

    @property
    def busy(self) -> bool:
        return self._current_task is not None and not self._current_task.done()

    def note_audio_activity(self) -> None:
        """Called by the audio service when speech is detected."""
        self._last_activity = time.time()
        if self.state == "locked":
            self.set_state("idle", "已从闲置锁定恢复")
            self._emit_notice("已从闲置锁定恢复")
            self.set_state("listening", "")

    def set_listening(self, active: bool) -> None:
        if active:
            self._last_activity = time.time()
            if self.state == "locked":
                self.set_state("idle", "已从闲置锁定恢复")
                self._emit_notice("已从闲置锁定恢复")
            if self.state in ("idle", "error"):
                self.set_state("listening", "")
        else:
            if self.state == "listening":
                self.set_state("idle", "")

    def _is_idle_state(self) -> bool:
        return self.state in ("idle", "error")

    # ------------------------------------------------------------------
    # Broadcasting helpers
    # ------------------------------------------------------------------

    def publish_audio_level(self, level: float) -> None:
        self._emit({"type": "audio", "rms": round(float(level), 4), "level": round(float(level), 4)})

    def publish_user_partial(self, text: str) -> None:
        """Publish/refresh the pending user transcript (partial).

        When ``voice.earlyPartial`` is enabled and the agent is idle, a stable
        partial (at least 8 characters) may start a speculative turn; the final
        transcript then arrives as a steering instruction (see README/METHOD).
        Guard still requires approval for every side effect.
        """
        tid = self.peek_user_transcript_id()
        self._emit_transcript(tid, "user", text, True)
        clean = str(text or "").strip()
        if not self._early_partial_enabled() or self._early_partial_started:
            return
        if len(clean) < 8 or self.busy or self.state not in ("idle", "listening"):
            return
        task = self._current_task
        if task is not None and not task.done():
            return
        if self._pending_steers:
            return
        self._early_partial_started = True
        log.info("early partial starting speculative turn: %s", clean[:80])
        self._start_turn(clean, announce=True)

    def publish_voice_state(self, **fields: Any) -> None:
        payload = {"type": "voice"}
        payload.update(fields)
        self._emit(payload)

    # ------------------------------------------------------------------
    # Optional assistant speech (TTS) — off by default
    # ------------------------------------------------------------------

    def attach_voice(self, voice: Any | None) -> None:
        """Inject the shared VoiceService so TTS can mute microphone capture."""
        self._voice = voice

    def _voice_playback_gate(self, active: bool) -> None:
        voice = self._voice
        if voice is None:
            return
        try:
            if active:
                self._voice_gate_depth += 1
                if self._voice_gate_depth == 1:
                    voice.set_external_playback(True, reason="tts")
            else:
                self._voice_gate_depth = max(0, self._voice_gate_depth - 1)
                if self._voice_gate_depth == 0:
                    voice.set_external_playback(False, reason="tts")
        except Exception:
            log.exception("failed to toggle voice playback gate")

    async def _stop_tts(self) -> None:
        task, self._tts_task = self._tts_task, None
        client = self._tts
        if client is not None:
            try:
                await client.stop()
            except Exception:
                log.exception("failed to stop TTS")
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

    def _early_partial_enabled(self) -> bool:
        try:
            voice = (self.config.get() or {}).get("voice") or {}
        except Exception:
            return False
        return bool(voice.get("earlyPartial", False))

    def _tts_mode(self) -> str:
        try:
            voice = (self.config.get() or {}).get("voice") or {}
        except Exception:
            return "off"
        mode = str(voice.get("ttsMode") or "off").strip().lower()
        return mode if mode in ("off", "local", "remote") else "off"

    def _schedule_tts(self, text: str) -> None:
        if self.fake_mode or self._tts_mode() == "off":
            return
        clean = str(text or "").strip()
        if not clean:
            return
        client = self._tts
        if client is not None:
            try:
                client.request_stop()
            except Exception:
                pass
        task = self._tts_task
        self._tts_task = None
        if task is not None and not task.done():
            task.cancel()
        self._tts_task = asyncio.create_task(self._speak_text(clean), name="agent-tts")

    async def _speak_text(self, text: str) -> None:
        self._voice_playback_gate(True)
        try:
            if self._tts is None:
                from .tts import TTSClient

                self._tts = TTSClient(self.config)
            await self._tts.speak(text)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - voice output must never break a turn
            log.info("TTS unavailable: %s", exc)
            self._emit_notice(str(exc), "warn")
        finally:
            self._voice_playback_gate(False)

    # ------------------------------------------------------------------
    # Turn lifecycle
    # ------------------------------------------------------------------

    def _reset_turn_state(self) -> None:
        self._plan_text = ""
        self._planned = False
        self._reflections = 0
        self._tool_injections = []
        self._reflect_history = []
        self._turn_action_lines = []
        self._last_result = None
        self._last_action_raw = ""
        self._step = 0
        self._consecutive_failures = 0
        self._last_frame = None
        self._last_assistant_text = ""
        self._approval_event = None
        self._approval_decision = None
        self._pending_approval = None
        self._turn_reply_sent = False

    def _publish_user(self, text: str, *, add_history: bool = True) -> str:
        self._u_seq += 1
        tid = f"u{self._u_seq}"
        self._emit_transcript(tid, "user", text, False)
        if add_history and self.session_id:
            try:
                self.history.add_message(self.session_id, "user", text)
            except Exception:
                log.exception("failed to record user message")
        return tid

    def _record_user_in_new_session(self, text: str) -> None:
        """Record a steering text that continues a just-finished turn without
        emitting a duplicate transcript (its transcript was emitted on arrival)."""
        self._u_seq += 1
        if self.session_id:
            try:
                self.history.add_message(self.session_id, "user", text)
            except Exception:
                log.exception("failed to record user message")

    def _publish_assistant_final(self, text: str) -> str:
        self._a_seq += 1
        tid = f"a{self._a_seq}"
        self._emit_transcript(tid, "assistant", text, False)
        if self.session_id:
            try:
                self.history.add_message(self.session_id, "assistant", text)
            except Exception:
                log.exception("failed to record assistant message")
        self._last_assistant_text = text
        self._turn_reply_sent = True
        self._schedule_tts(text)
        return tid

    def _start_turn(self, text: str, *, announce: bool = True) -> None:
        self._reset_turn_state()
        self._turn_id += 1
        self._request_text = text
        self._last_user_text = text
        self.session_id = self.history.create_session(
            text, session_id=f"s{int(time.time() * 1000)}-{uuid.uuid4().hex[:6]}"
        )
        if announce:
            self._publish_user(text, add_history=True)
        else:
            self._record_user_in_new_session(text)
        # Persistent conversation context: a new user task starts a new user turn.
        self.context.add_user(text)
        if not self.set_state("working", "开始处理…"):
            self.set_state("working", "开始处理…", force=True)
        task = asyncio.create_task(self._run_turn(text), name="agent-turn")
        self._current_task = task
        task.add_done_callback(self._on_turn_done)

    def _on_turn_done(self, task: asyncio.Task) -> None:
        if task is self._current_task:
            self._current_task = None
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:  # pragma: no cover - _run_turn should swallow
            log.error("turn task crashed: %s", exc, exc_info=exc)
            self._emit_error(f"内部错误：{exc}")
            self.set_state("idle", "", force=True)
            return
        # A message that arrived in the tiny window between the last turn-loop
        # check and task completion must not be lost. Continue it as a new turn
        # without re-emitting its transcript.
        if self._pending_steers and not self._shutting_down:
            pending = [p for p in self._pending_steers if p.strip()]
            self._pending_steers = []
            if pending:
                self._drain_pending_steers(pending)
                self._start_turn(STEER_REQUEST_PREFIX.strip() + " " + "\n".join(pending), announce=False)

    async def cancel_current(self, reason: str = "stop") -> None:
        """Cancel the running turn/task (if any) and return to idle."""
        self._pending_steers.clear()
        self._early_partial_started = False
        self._end_input_guard()
        await self._stop_tts()
        task = self._current_task
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            except Exception:  # pragma: no cover - defensive
                log.exception("turn task raised while stopping")
        self._current_task = None
        self._pending_approval = None
        if self._approval_event is not None:
            try:
                self._approval_event.set()
            except Exception:
                pass
        self._approval_event = None
        self._approval_decision = None
        if self.state != "idle":
            if self.state == "locked" and reason != "stop":
                if reason in ("stop", "unlock"):
                    self.set_state("idle", "", force=True)
            elif reason in ("stop", "shutdown", "unlock"):
                self.set_state("idle", "", force=True)
        log.info("agent turn cancelled reason=%s state=%s", reason, self.state)

    async def wait_idle(self, timeout: float = 10.0) -> bool:
        """Test helper: wait until no turn is running and all events are flushed."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if (
                (self._current_task is None or self._current_task.done())
                and not self._pending_steers
                and self._inbox.empty()
                and self._out.empty()
            ):
                await asyncio.sleep(0.01)
                if (
                    (self._current_task is None or self._current_task.done())
                    and not self._pending_steers
                    and self._inbox.empty()
                    and self._out.empty()
                ):
                    return True
            await asyncio.sleep(0.01)
        return False

    async def _run_turn(self, request: str) -> None:
        status: str | None = None
        try:
            while True:
                status = await self._turn_loop(request)
                # A steering message that arrived during the final step/reflection
                # continues the same task instead of being dropped.
                if self._pending_steers and status not in ("stopped", "failed"):
                    self._drain_pending_steers()
                    self.set_state("working", "正在思考…", force=True)
                    continue
                break
        except asyncio.CancelledError:
            status = "stopped"
            log.info("turn cancelled session=%s step=%d", self.session_id, self._step)
        except Exception as exc:  # noqa: BLE001 - turn failures must not kill the app
            log.exception("turn failed")
            status = "failed"
            self._emit_notice(f"处理失败：{exc}", "error")
            self._emit_error(str(exc))
        finally:
            self._finalize_turn(status or "failed")
            self._current_task = None
            if status not in ("stopped", "failed") and not self._shutting_down:
                self._spawn_bg(self._idle_context_maintenance())

    def _finalize_turn(self, status: str) -> None:
        self._pending_approval = None
        if self._approval_event is not None:
            try:
                self._approval_event.set()
            except Exception:
                pass
        self._approval_event = None
        if self.session_id:
            try:
                self.history.finish_session(self.session_id, status)
            except Exception:
                log.exception("failed to finish session")
        if status == "done" and self.session_id:
            if not self.fake_mode:
                self._spawn_bg(self._extract_memories(self._request_text, self._last_assistant_text))
            self._beep()
        if self.state != "idle":
            self.set_state("idle", "", force=True)
        self._last_activity = time.time()

    def _beep(self) -> None:
        if self.fake_mode:
            return
        try:
            import winsound  # type: ignore

            winsound.MessageBeep(winsound.MB_OK)
        except Exception:
            pass

    # ------------------------------------------------------------------
    # Context helpers
    # ------------------------------------------------------------------

    def _sync_context_config(self) -> None:
        brain = self._brain()
        limit = _safe_int(brain.get("contextWindowTokens"), 131072)
        limit = max(2048, limit)
        if limit != self.context.limit_tokens:
            self.context.limit_tokens = limit
        self.context.set_rollover_ratio(_safe_int(brain.get("contextRolloverPct"), 85) / 100.0)
        self.context.set_system(FAST_SYSTEM)

    async def _idle_context_maintenance(self) -> None:
        """Idle rollover at 85% + best-effort provider prefix prefill."""
        if self._shutting_down or self.state != "idle":
            return
        self._sync_context_config()
        if not self.context.should_rollover():
            return
        if not self.context.rollover():
            return
        brain = self._brain()
        if not _as_bool(brain.get("prefillOnRollover"), True):
            return
        if not self.fake_mode:
            await self._prefill_context()

    async def _prefill_context(self) -> None:
        if self._shutting_down or self.state != "idle" or not self.context.needs_prefill:
            return
        task = self._current_task
        if task is not None and not task.done():
            return
        if self.fake_mode:
            self.context.mark_prefilled()
            return
        try:
            await self.llm.complete(
                self.context.snapshot(FAST_SYSTEM),
                max_tokens=1,
                label="fast",
                tools=TOOL_DEFINITIONS,
                tool_choice="auto",
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - cache warming is best effort
            log.info("context prefill failed: %s", exc)
            return
        self.context.mark_prefilled()
        log.info(
            "context idle rollover/prefill done messages=%d tokens=%d epoch=%d",
            len(self.context.messages()),
            self.context.tokens(),
            self.context.prefix_epoch,
        )

    def _capture_input_target(self) -> Any | None:
        """Capture the foreground target before an approval card may steal focus."""
        if self.fake_mode and not self._input_guard_injected:
            return None
        guard = getattr(self, "input_guard", None)
        if guard is None:
            return None
        self._input_target_error = ""
        try:
            if not bool(getattr(guard, "is_supported", False)):
                self._input_target_error = "当前平台不支持输入目标防护"
                return None
            capture = getattr(guard, "capture_target_with_fallback", None) or guard.capture_target
            snapshot = capture()
            self._input_target_error = ""
            return snapshot
        except InputGuardError as exc:
            self._input_target_error = str(exc)
            log.info("input target unavailable: %s", exc)
            return None

    def _end_input_guard(self) -> None:
        guard = getattr(self, "input_guard", None)
        if guard is None:
            return
        try:
            guard.end_batch()
        except Exception:
            log.exception("failed to end input guard batch")

    def clear_conversation(self) -> None:
        """Clear the agent's in-memory conversation (for clear_history)."""
        self.context.clear()
        self.context.set_system(FAST_SYSTEM)
        self._pending_steers.clear()
        self._tool_injections.clear()
        self._reflect_history.clear()
        self._turn_action_lines.clear()
        self._plan_text = ""
        self._planned = False
        self._early_partial_started = False
        self.session_id = None

    # -- opt-in proactive screen watch ------------------------------------

    def _sync_proactive_config(self) -> None:
        watcher = self._proactive
        if watcher is None:
            return
        brain = self._brain()
        watcher.interval_s = max(1.0, min(300.0, float(_safe_int(brain.get("proactiveIntervalS"), 5))))
        watcher.min_change_ratio = max(0.01, min(1.0, _safe_int(brain.get("proactiveChangeRatioPct"), 3) / 100.0))
        watcher.cooldown_s = max(0.0, float(_safe_int(brain.get("proactiveCooldownS"), 30)))

    def _can_proactive_watch(self) -> bool:
        if self._shutting_down:
            return False
        try:
            brain = self._brain()
        except Exception:
            return False
        if not bool(brain.get("proactiveScreenWatch", False)):
            return False
        if self.state != "idle" or self.busy:
            return False
        task = self._current_task
        if task is not None and not task.done():
            return False
        if self._pending_steers or self._approval_event is not None:
            return False
        return True

    async def _on_proactive_change(self, trigger: Any) -> None:
        if not self._can_proactive_watch():
            return
        self._sync_proactive_config()
        ratio = getattr(trigger, "ratio", 0.0)
        request = (
            "[主动看屏] 检测到屏幕内容发生明显变化（变化像素比例约 "
            f"{ratio:.1%}）。请看当前截图，判断是否需要提醒用户或提供帮助；"
            "如果不需要行动，调用 noop 结束。"
        )
        self._emit_notice("检测到屏幕变化，正在主动查看…", "info")
        self._start_turn(request, announce=False)

    def _drain_pending_steers(self, steers: list[str] | None = None) -> int:
        pending = steers if steers is not None else self._pending_steers
        if steers is None:
            self._pending_steers = []
        count = 0
        for text in pending:
            clean = str(text or "").strip()
            if not clean:
                continue
            self.context.add_user("[用户追加指令] " + clean)
            self._reflect_history.append(f"User steered the task: {clean[:400]}")
            count += 1
        return count

    def _brain(self) -> dict[str, Any]:
        try:
            cfg = self.config.get()
            brain = cfg.get("brain") or {}
            return brain if isinstance(brain, dict) else {}
        except Exception:
            return {}

    def _llm_cfg(self) -> dict[str, Any]:
        try:
            cfg = self.config.get()
            llm = cfg.get("llm") or {}
            return llm if isinstance(llm, dict) else {}
        except Exception:
            return {}

    def _review_mode(self) -> str:
        try:
            cfg = self.config.get()
            guard = cfg.get("guard") if isinstance(cfg, dict) else None
            mode = str(guard.get("reviewMode") or "").strip().lower() if isinstance(guard, dict) else ""
        except Exception:
            mode = ""
        return mode if mode in ("matters", "all", "never") else "matters"

    def _memories(self) -> list[str]:
        try:
            return self.history.recent_memory(12)
        except Exception:
            return []

    def _status_line(self) -> str:
        return ""

    def _last_result_text(self) -> str:
        parts: list[str] = []
        if self._last_action_raw and self._last_result is not None:
            res = self._last_result
            parts.append(f"Action: {self._last_action_raw}\nResult: {res.status} — {res.detail}")
        return "\n".join(parts)

    # ------------------------------------------------------------------
    # Model step handling
    # ------------------------------------------------------------------

    @staticmethod
    def _extract_calls(response: Any) -> tuple[list[dict[str, Any]], list[dict[str, Any]], bool]:
        """Return ``(flat_calls, history_tool_calls, native_present)``.

        Flat calls are what we dispatch; history calls are OpenAI assistant
        ``tool_calls`` entries whose ids match the tool results we append.
        """
        flat = parse_tool_calls(response)
        native_present = bool(getattr(response, "tool_calls", None))
        history: list[dict[str, Any]] = []
        for idx, call in enumerate(flat):
            cid = str(call.get("id") or f"call_{uuid.uuid4().hex[:12]}_{idx}")
            call["id"] = cid
            history.append(
                {
                    "id": cid,
                    "type": "function",
                    "function": {
                        "name": str(call.get("name") or ""),
                        "arguments": json.dumps(call.get("arguments") or {}, ensure_ascii=False),
                    },
                }
            )
        return flat, history, native_present

    def _entries_from_calls(self, flat: list[dict[str, Any]]) -> list[StepEntry]:
        entries: list[StepEntry] = []
        for call in flat:
            cid = str(call.get("id") or "")
            name = str(call.get("name") or "").strip().lower()
            args = call.get("arguments") if isinstance(call.get("arguments"), dict) else {}
            if name == "desktop":
                action = action_from_tool_args(args)
                if action is None:
                    entries.append(
                        StepEntry(
                            origin="native",
                            kind="error",
                            name=name,
                            call_id=cid,
                            args=args,
                            error="Invalid desktop action arguments. Check the action name and its required fields.",
                        )
                    )
                    continue
                item = GuardItem(
                    _guard_kind(action),
                    action.verb,
                    action.args,
                    action.raw,
                    cid,
                    effect=args.get("effect"),
                )
                entries.append(
                    StepEntry(
                        origin="native",
                        kind="desktop",
                        name="desktop",
                        call_id=cid,
                        args=args,
                        action=action,
                        guard=item,
                        is_ui=is_ui_action(action),
                    )
                )
            else:
                declared_effect = args.get("effect")
                tool_args = _without_effect(args)
                raw = _tool_raw(name, tool_args)
                item = GuardItem("tool", name, tool_args, raw, cid, effect=declared_effect)
                entries.append(
                    StepEntry(
                        origin="native",
                        kind="tool",
                        name=name,
                        call_id=cid,
                        args=tool_args,
                        guard=item,
                    )
                )
        return entries

    def _entries_from_script(self, content: str) -> tuple[list[StepEntry], Any]:
        script = parse_script(content)
        entries: list[StepEntry] = []
        for action in script.actions:
            if action.verb in FAST_TOOL_VERBS:
                args = _dsl_tool_args(action.verb, action)
                raw = _tool_raw(action.verb, args)
                entries.append(
                    StepEntry(
                        origin="dsl",
                        kind="tool",
                        name=action.verb,
                        args=args,
                        action=action,
                        guard=GuardItem("tool", action.verb, args, raw, None),
                    )
                )
            else:
                item = GuardItem(_guard_kind(action), action.verb, action.args, action.raw, None)
                entries.append(
                    StepEntry(
                        origin="dsl",
                        kind="desktop",
                        name="desktop",
                        args=action.args,
                        action=action,
                        guard=item,
                        is_ui=is_ui_action(action),
                    )
                )
        return entries, script

    async def _turn_loop(self, request: str) -> str:
        brain = self._brain()
        max_steps = max(1, _safe_int(brain.get("maxSteps"), 20))
        reflection_enabled = _as_bool(brain.get("reflection"), True)
        while True:
            self._drain_pending_steers()
            if self._step >= max_steps:
                self._emit_notice(f"已达到最大步数限制（{max_steps}），任务已停止。", "warn")
                return "failed"

            self._step += 1
            step = self._step
            self._sync_context_config()
            self.set_state("working", "正在思考…")

            # ---- screenshot ------------------------------------------------
            try:
                frame = await self.screen.capture()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._emit_notice(f"屏幕采集失败：{exc}", "error")
                self._emit_error(f"屏幕采集失败：{exc}")
                self.set_state("error", "屏幕采集失败")
                return "failed"
            self._last_frame = frame
            if self.session_id:
                try:
                    self.history.add_screenshot(self.session_id, step, frame.image)
                except Exception:
                    log.exception("failed to store screenshot")

            # ---- per-step user message (screenshot + small state note) -----
            extra_parts: list[str] = []
            if self._tool_injections:
                extra_parts.extend(self._tool_injections)
                self._tool_injections = []
            if step == 1 and not self._planned:
                extra_parts.append(
                    "If this is a non-trivial task, call the `plan` tool with your next actions before acting."
                )
            extra = "\n\n".join(str(p) for p in extra_parts if p)
            step_text = build_step_user_text(
                step=step,
                max_steps=max_steps,
                frame_size=(frame.width, frame.height),
                last_result=self._last_result_text(),
                extra=extra,
                plan=self._plan_text,
            )
            # Drain steers that arrived between the top of the loop and here
            # *before* the screenshot message so the screenshot stays last.
            if self._pending_steers:
                self._drain_pending_steers()
            self.context.add_user(step_text, images=[frame.jpeg])
            self.context.compact_if_needed()
            messages = self.context.snapshot(FAST_SYSTEM)
            max_tokens_fast = _safe_int(self._llm_cfg().get("maxTokensFast"), 768)

            # ---- LLM call with streaming partial (fallback text DSL only) --
            say_id = f"a{self._a_seq + 1}"
            partial_state = {"raw": "", "text": ""}

            def on_delta(delta: str) -> None:
                if not delta:
                    return
                partial_state["raw"] += delta
                text = _say_partial_from(partial_state["raw"])
                if text and text != partial_state["text"]:
                    partial_state["text"] = text
                    self._emit_transcript(say_id, "assistant", text, True)

            try:
                response = await self.llm.stream(
                    messages,
                    max_tokens=max_tokens_fast,
                    label="fast",
                    on_delta=on_delta,
                    tools=TOOL_DEFINITIONS,
                    tool_choice="auto",
                )
            except asyncio.CancelledError:
                raise
            except LLMError as exc:
                self._emit_notice(f"模型请求失败：{exc}", "error")
                self._emit_error(str(exc))
                self.set_state("error", "模型请求失败")
                return "failed"
            except Exception as exc:  # noqa: BLE001
                self._emit_notice(f"模型请求失败：{exc}", "error")
                self._emit_error(str(exc))
                self.set_state("error", "模型请求失败")
                return "failed"

            if self.context.needs_prefill:
                self.context.mark_prefilled()
            content = response.content or ""
            flat_calls, hist_calls, native_present = self._extract_calls(response)

            # A steer arrived while the model was thinking: its output is stale.
            # Keep any text we already showed, but do not execute stale actions.
            if self._pending_steers:
                if partial_state["text"]:
                    self._publish_assistant_final(partial_state["text"])
                    self.context.add_assistant(partial_state["text"])
                elif content.strip() and not flat_calls:
                    self.context.add_assistant(content)
                self._reflect_history.append(f"Step {step}: steered mid-thought; stale output discarded.")
                continue

            entries: list[StepEntry] = []
            script: Any = None
            if flat_calls:
                entries = self._entries_from_calls(flat_calls)
                assistant_history_content = content if native_present else ""
            else:
                entries, script = self._entries_from_script(content)
                assistant_history_content = content

            # ---- per-step batch limit (fail closed, execute nothing) --------
            executable_count = sum(1 for entry in entries if _is_executable_entry(entry))
            if executable_count > MAX_ACTIONS_PER_STEP:
                rejection = (
                    f"Error: rejected the whole step because it contains {executable_count} executable "
                    f"actions/tool calls, which exceeds the per-step limit of {MAX_ACTIONS_PER_STEP}. "
                    f"Nothing was executed. Retry with at most {MAX_ACTIONS_PER_STEP} executable actions in one step."
                )
                self._emit_notice(
                    f"本步包含 {executable_count} 个可执行动作/工具调用，超过每步上限（{MAX_ACTIONS_PER_STEP} 项），"
                    "已拒绝整步，未执行任何动作。",
                    "warn",
                )
                self._reflect_history.append(
                    f"Step {step}: rejected {executable_count} executable actions over the per-step limit "
                    f"{MAX_ACTIONS_PER_STEP}."
                )
                if flat_calls:
                    self.context.add_assistant(assistant_history_content, hist_calls)
                    for entry in entries:
                        self.context.add_tool(entry.call_id or "", entry.name, rejection)
                else:
                    self.context.add_assistant(assistant_history_content)
                    self._tool_injections.append(rejection)
                continue

            # ---- guard evaluation + single approval card --------------------
            guard_items = [e.guard for e in entries if e.guard is not None]
            batch = evaluate(guard_items, review_mode=self._review_mode())
            for entry, decision in zip([e for e in entries if e.guard is not None], batch.decisions):
                entry.decision = decision

            ui_actions = [
                e.action
                for e in entries
                if e.is_ui and e.action is not None and action_kind(e.action) in ("keyboard", "pointer")
            ]
            input_target = self._capture_input_target() if ui_actions else None

            ask_entry: StepEntry | None = None
            for entry in entries:
                if entry.action is not None and entry.action.verb == "ask":
                    ask_entry = entry
                    break
            ask_text = ""
            if ask_entry is not None and ask_entry.action is not None:
                ask_text = str(ask_entry.action.args.get("text") or "").strip()

            approval_allowed = True
            if batch.needs_approval:
                approval_allowed = await self._request_approval(batch, ask_text=ask_text)

            # Record a model-initiated `ask` exactly like the old protocol did.
            if ask_entry is not None and ask_entry.action is not None and self.session_id:
                ask_status = "done" if (not batch.needs_approval or approval_allowed) else "failed"
                ask_decision = "allow" if approval_allowed else "deny"
                try:
                    self.history.add_action(self.session_id, ask_entry.action.raw, ask_status, ask_decision)
                except Exception:
                    pass
                self._turn_action_lines.append(f"{ask_entry.action.raw} -> {ask_status}")
                self._reflect_history.append(f"Approval `{ask_entry.action.raw}`: {ask_decision}")

            # ---- execute entries in order ----------------------------------
            executed_ui = False
            had_blocking_tools = False
            done_flag = False
            noop_flag = False
            escalate_flag = False
            done_text = ""
            say_texts: list[str] = []
            dsl_injections: list[str] = []
            native_results: list[tuple[str, str, str]] = []
            input_batch_started = False
            input_blocked = False
            input_block_message = ""

            for entry in entries:
                action = entry.action
                result_text = ""
                if entry.kind == "error":
                    result_text = entry.error
                elif entry.decision is not None and entry.decision.outcome == APPROVAL and not approval_allowed:
                    result_text = "User declined the action."
                    if action is not None and (entry.is_ui or is_overlay_action(action) or entry.kind == "tool"):
                        if entry.origin == "dsl":
                            dsl_injections.append("User declined the action.")
                        if entry.is_ui and action is not None:
                            self._emit_action(action.raw, action.verb, "skipped", "用户拒绝了操作")
                elif entry.decision is not None and entry.decision.outcome == "deny":
                    result_text = "Blocked by Reskydive guard: " + entry.decision.reason
                    if action is not None and entry.is_ui:
                        self._emit_action(action.raw, action.verb, "skipped", result_text[:200])
                        if entry.origin == "dsl":
                            dsl_injections.append(result_text)
                elif entry.kind == "tool":
                    had_blocking_tools = True
                    try:
                        result_text = await self._execute_tool(entry.name, entry.args)
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:  # noqa: BLE001
                        result_text = f"Tool {entry.name} failed: {exc}"
                    if entry.origin == "dsl":
                        dsl_injections.append(result_text)
                    self._reflect_history.append(f"Step {step}: tool {entry.name} -> {_truncate(result_text, 300)}")
                elif action is None:
                    result_text = "Invalid action."
                else:
                    verb = action.verb
                    if verb == "ask":
                        result_text = "Question shown to the user."
                        if not batch.needs_approval:
                            self._emit_notice(ask_text or "助手想确认一下。", "info")
                    elif verb == "say":
                        text = str(action.args.get("text") or "").strip()
                        if text:
                            say_texts.append(text)
                        result_text = "Said."
                    elif verb in ("done", "noop", "escalate"):
                        if verb == "done":
                            done_flag = True
                            done_text = str(action.args.get("text") or "").strip()
                        elif verb == "noop":
                            noop_flag = True
                        else:
                            escalate_flag = True
                        result_text = "Noted."
                    elif is_overlay_action(action):
                        try:
                            ops = list(build_overlay_ops(action, frame))
                            for op in ops:
                                self._emit({"type": "overlay", "op": op})
                            note = (
                                f"已在屏幕上叠加绘制 {verb}（用户可见；不出现在你的截图中，无需再用其它工具重复绘制）"
                            )
                            self._last_result = ActionResult(True, note, "done")
                            self._last_action_raw = action.raw
                            self._turn_action_lines.append(f"{action.raw} -> overlay: {note}")
                            self._reflect_history.append(f"Step {step}: drew overlay `{action.raw[:300]}` -> {note}")
                            result_text = note
                        except Exception:
                            log.exception("failed to build overlay for %r", action.raw)
                            result_text = "Failed to draw overlay."
                    elif entry.is_ui:
                        had_blocking_tools = True
                        executed_ui = True
                        result = None
                        guard_failure = ""
                        physical = action_kind(action) in ("keyboard", "pointer")
                        if not physical:
                            # open_app / open_url / wait: no target/window focus
                            # protocol; the Guard approval (if any) already applied.
                            self._emit_action(action.raw, action.verb, "running", action_detail(action))
                            result = await self._execute_action(action, frame)
                        elif input_target is None:
                            if not self.fake_mode:
                                # Fail closed: without a confirmed non-own target,
                                # physical input could go to the wrong window (or the
                                # Reskydive bar itself). Ask the user to focus the
                                # target window and retry instead of guessing.
                                guard_failure = (
                                    "未能在审批前确认目标窗口"
                                    + (f"（{self._input_target_error}）" if self._input_target_error else "")
                                    + "；请先聚焦要操作的窗口后重试。"
                                )
                            else:
                                # Fake-mode tests without an injected InputGuard
                                # keep the historical DryRun path.
                                self._emit_action(action.raw, action.verb, "running", action_detail(action))
                                result = await self._execute_action(action, frame)
                        elif input_blocked:
                            guard_failure = input_block_message
                        else:
                            try:
                                if not input_batch_started:
                                    self.input_guard.begin_batch(input_target, ui_actions)
                                    input_batch_started = True
                                self.input_guard.before_action(action, frame=frame)
                            except InputGuardError as exc:
                                guard_failure = str(exc)
                            else:
                                self._emit_action(action.raw, action.verb, "running", action_detail(action))
                                result = await self._execute_action(action, frame)
                                if input_batch_started:
                                    try:
                                        self.input_guard.after_action(action)
                                    except InputGuardError as exc:
                                        guard_failure = str(exc)
                        if guard_failure and not input_blocked:
                            input_blocked = True
                            input_block_message = guard_failure
                            self._emit_notice("输入安全防护已取消动作：" + guard_failure[:180], "warn")
                            self._reflect_history.append(
                                f"Step {step}: input guard blocked {action.raw[:120]}: {guard_failure[:200]}"
                            )
                        if input_target is not None and input_blocked and result is None:
                            result = ActionResult(
                                False,
                                "Input guard blocked the action: " + input_block_message,
                                "failed",
                            )
                        if result is not None:
                            self._record_action_result(action, result)
                            self._emit_action(
                                action.raw,
                                action.verb,
                                result.status or ("done" if result.ok else "failed"),
                                result.detail,
                            )
                            result_text = f"{result.status or ('done' if result.ok else 'failed')}: {result.detail}"
                            if guard_failure:
                                result_text += f"\nInput guard: {guard_failure}"
                            if self._consecutive_failures >= MAX_CONSECUTIVE_FAILURES:
                                self._emit_notice(f"连续 {MAX_CONSECUTIVE_FAILURES} 次操作失败，已暂停。", "warn")
                                self.set_state("error", f"连续 {MAX_CONSECUTIVE_FAILURES} 次操作失败，已暂停")
                                self._reflect_history.append(
                                    f"Step {step}: {MAX_CONSECUTIVE_FAILURES} consecutive failures; paused."
                                )
                                if input_batch_started:
                                    self._end_input_guard()
                                # Still finish the bookkeeping below, then stop.
                                return "failed"
                if entry.origin == "native" and entry.call_id:
                    native_results.append((entry.call_id, entry.name, _truncate(result_text, MAX_TOOL_RESULT_CHARS)))

            if input_batch_started:
                self._end_input_guard()

            # ---- publish spoken text & append to conversation --------------
            if say_texts:
                self._publish_assistant_final("\n".join(say_texts))
                self._reflect_history.append(f"Step {step}: assistant said: {say_texts[-1][:400]}")
            elif partial_state["text"] and not flat_calls and not script.actions:
                self._publish_assistant_final(partial_state["text"])

            if flat_calls:
                self.context.add_assistant(assistant_history_content, hist_calls)
                for cid, name, text in native_results:
                    self.context.add_tool(cid, name, text)
            else:
                self.context.add_assistant(say_texts[-1] if say_texts else (assistant_history_content or ""))
                if script is not None and script.skipped:
                    note = unknown_action_note(script.skipped)
                    if note:
                        dsl_injections.append(note)
                if dsl_injections:
                    self._tool_injections.extend(dsl_injections)

            # ---- done / noop / escalate / failure reflection ----------------
            # Completion is only considered if no UI action ran and no blocking
            # tool result is pending review by the model.
            if not executed_ui and not had_blocking_tools:
                if done_flag:
                    if not reflection_enabled:
                        self._ensure_final_reply(done_text)
                        if self._pending_steers:
                            self._drain_pending_steers()
                            continue
                        return "done"
                    plan = await self._reflect(request, "done", step, max_steps)
                    if self._pending_steers:
                        self._apply_plan(plan, context_note=False)
                        continue
                    if plan.error or plan.task_completed or not plan.should_continue or not plan.plan_text:
                        self._ensure_final_reply(done_text, "" if plan.error else plan.plan_text)
                        if self._pending_steers:
                            self._drain_pending_steers()
                            continue
                        return "done"
                    self._apply_plan(plan)
                    continue

                if noop_flag:
                    if not reflection_enabled:
                        if not entries and not say_texts:
                            self._ensure_final_reply(done_text)
                            return "done"
                        if not say_texts and not any(e.is_ui for e in entries):
                            self._ensure_final_reply(done_text)
                            return "done"
                        continue
                    plan = await self._reflect(request, "noop", step, max_steps)
                    if self._pending_steers:
                        self._apply_plan(plan, context_note=False)
                        continue
                    if plan.task_completed:
                        self._ensure_final_reply(plan.plan_text)
                        if self._pending_steers:
                            self._drain_pending_steers()
                            continue
                        return "done"
                    if plan.plan_text:
                        self._apply_plan(plan)
                        continue
                    if plan.should_continue and not plan.error:
                        continue
                    if plan.error:
                        continue
                    return "stopped"

                if escalate_flag:
                    if not reflection_enabled:
                        self._tool_injections.append("Reflection is disabled; `escalate` is ignored.")
                        continue
                    plan = await self._reflect(request, "escalate", step, max_steps)
                    if self._pending_steers:
                        self._apply_plan(plan, context_note=False)
                        continue
                    if plan.task_completed:
                        self._ensure_final_reply(plan.plan_text)
                        if self._pending_steers:
                            self._drain_pending_steers()
                            continue
                        return "done"
                    if plan.plan_text:
                        self._apply_plan(plan)
                    continue

            # ---- failed actions get an extra look from the verifier --------
            if executed_ui and self._last_result is not None and not self._last_result.ok:
                if self._consecutive_failures >= 3 and reflection_enabled:
                    plan = await self._reflect(request, "action_failed", step, max_steps)
                    if self._pending_steers:
                        self._apply_plan(plan, context_note=False)
                        continue
                    if plan.task_completed:
                        self._ensure_final_reply(plan.plan_text)
                        if self._pending_steers:
                            self._drain_pending_steers()
                            continue
                        return "done"
                    if plan.plan_text:
                        self._apply_plan(plan)

    def _apply_plan(self, plan: PlanResult, *, context_note: bool = True) -> None:
        self._reflections += 1
        if plan.plan_text:
            self._plan_text = plan.plan_text
            self._planned = True
        self._reflect_history.append(
            f"Reflection: completed={plan.task_completed} continue={plan.should_continue} plan={plan.plan_text[:300]}"
        )
        if context_note and plan.plan_text:
            self.context.add_user("[验证器] 任务尚未完成。请继续并参考以下下一步计划：\n" + plan.plan_text[:2000])

    def _ensure_final_reply(self, *candidates: str) -> None:
        """Make sure a finished turn leaves one assistant reply for the sheet."""
        if self._turn_reply_sent:
            return
        for candidate in candidates:
            text = str(candidate or "").strip()
            if text:
                self._publish_assistant_final(text)
                return
        self._publish_assistant_final("任务完成。")

    # ------------------------------------------------------------------
    # Reflection (strict JSON verifier with screenshot + optional tools)
    # ------------------------------------------------------------------

    async def _reflect(self, request: str, reason: str, step: int, max_steps: int) -> PlanResult:
        # Do not emit a fresh `working` state here: the UI closes an open reply
        # sheet on every working event, and speaking + verifying must not hide
        # the reply that was just streamed.
        if self.state != "working":
            self.set_state("working", "正在思考…")
        max_tokens_slow = _safe_int(self._llm_cfg().get("maxTokensSlow"), 4096)
        reason_text = {
            "done": "The fast model called `done`; verify whether the user's request is truly complete.",
            "noop": "The fast model called `noop` (no progress). Reflect on what to do next.",
            "escalate": "The fast model called `escalate`; decide the next plan.",
            "action_failed": "Several actions failed in a row; decide the next plan.",
        }.get(reason, reason)

        # Fresh screenshot for the verifier (fall back to the last step frame).
        frame = self._last_frame
        try:
            frame = await self.screen.capture()
        except asyncio.CancelledError:
            raise
        except Exception:
            if frame is None:
                self._emit_notice("反思阶段无法截图，已跳过截图核验。", "warn")

        user_text = build_reflection_user_text(
            request=request,
            step=step,
            max_steps=max_steps,
            reason=reason_text,
            status_line=self._status_line(),
            memories=self._memories(),
            recent_actions=self._reflect_history[-12:],
        )
        image_list = [frame.jpeg] if frame is not None else []
        msgs: list[dict[str, Any]] = [{"role": "system", "content": REFLECTION_SYSTEM}]
        msgs.extend(self.context.messages())
        msgs.append({"role": "user", "content": user_content(user_text, image_list)})

        tool_rounds = 0
        repair_attempts = 0
        while True:
            try:
                response = await self.llm.complete(
                    msgs,
                    max_tokens=max_tokens_slow,
                    label="slow",
                    tools=REFLECTION_TOOL_DEFINITIONS,
                    tool_choice="auto",
                    response_format={"type": "json_object"},
                )
            except asyncio.CancelledError:
                raise
            except LLMError as exc:
                self._emit_notice(f"反思失败：{exc}", "warn")
                return PlanResult(error=str(exc), task_completed=(reason == "done"), should_continue=(reason != "done"))
            except Exception as exc:  # noqa: BLE001
                log.exception("reflection failed")
                self._emit_notice(f"反思失败：{exc}", "warn")
                return PlanResult(error=str(exc), task_completed=(reason == "done"), should_continue=(reason != "done"))

            if self.context.needs_prefill:
                self.context.mark_prefilled()
            flat_calls, hist_calls, _native_present = self._extract_calls(response)
            content = response.content or ""
            if flat_calls:
                if tool_rounds >= MAX_REFLECTION_TOOL_ROUNDS:
                    return PlanResult(
                        task_completed=False,
                        should_continue=True,
                        plan_text=content[:800] or "Continue the task.",
                        raw=content,
                        error="反射工具调用轮次过多",
                    )
                tool_rounds += 1
                entries = self._entries_from_reflection_calls(flat_calls)
                executable_count = sum(1 for entry in entries if _is_executable_entry(entry))
                if executable_count > MAX_ACTIONS_PER_STEP:
                    rejection = (
                        f"Error: rejected the whole verification tool step because it contains {executable_count} "
                        f"executable calls, which exceeds the per-step limit of {MAX_ACTIONS_PER_STEP}. "
                        f"Nothing was executed. Retry with at most {MAX_ACTIONS_PER_STEP} calls in one step."
                    )
                    self._emit_notice(
                        f"验证阶段单步包含 {executable_count} 个工具调用，超过每步上限（{MAX_ACTIONS_PER_STEP} 项），"
                        "已拒绝整步，未执行任何动作。",
                        "warn",
                    )
                    self._reflect_history.append(
                        f"Verification: rejected {executable_count} tool calls over the per-step limit "
                        f"{MAX_ACTIONS_PER_STEP}."
                    )
                    msgs.append({"role": "assistant", "content": content, "tool_calls": hist_calls})
                    for entry in entries:
                        msgs.append(
                            {
                                "role": "tool",
                                "tool_call_id": entry.call_id or "",
                                "name": entry.name,
                                "content": rejection,
                            }
                        )
                    continue
                guard_items = [e.guard for e in entries if e.guard is not None]
                batch = evaluate(guard_items, review_mode=self._review_mode())
                for entry, decision in zip([e for e in entries if e.guard is not None], batch.decisions):
                    entry.decision = decision
                approval_allowed = True
                if batch.needs_approval:
                    approval_allowed = await self._request_approval(batch, ask_text="")
                results: list[tuple[str, str, str]] = []
                for entry in entries:
                    cid = entry.call_id or ""
                    name = entry.name
                    if entry.kind == "error":
                        results.append((cid, name, entry.error))
                        continue
                    if entry.decision is not None and entry.decision.outcome == APPROVAL and not approval_allowed:
                        results.append((cid, name, "User declined the action."))
                        continue
                    if entry.decision is not None and entry.decision.outcome == "deny":
                        results.append((cid, name, "Blocked by Reskydive guard: " + entry.decision.reason))
                        continue
                    try:
                        text = await self._execute_tool(name, entry.args)
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:  # noqa: BLE001
                        text = f"Tool {name} failed: {exc}"
                    results.append((cid, name, _truncate(text, MAX_TOOL_RESULT_CHARS)))
                    self._reflect_history.append(f"Verifier tool {name} -> {_truncate(text, 300)}")
                msgs.append({"role": "assistant", "content": content, "tool_calls": hist_calls})
                for cid, name, text in results:
                    msgs.append({"role": "tool", "tool_call_id": cid, "name": name, "content": text})
                continue

            plan = self._parse_plan_strict(content)
            if plan is None:
                repair_attempts += 1
                if repair_attempts > 1:
                    return PlanResult(
                        error="验证器返回的不是合法 JSON",
                        task_completed=(reason == "done"),
                        should_continue=(reason != "done"),
                        raw=content,
                    )
                msgs.append({"role": "assistant", "content": content})
                msgs.append(
                    {
                        "role": "user",
                        "content": (
                            "Your previous reply was not a valid JSON object with exactly "
                            "task_completed, should_continue and next_action_plan. "
                            "Return ONLY the JSON object now."
                        ),
                    }
                )
                continue
            plan.raw = content
            return plan

    def _entries_from_reflection_calls(self, flat_calls: list[dict[str, Any]]) -> list[StepEntry]:
        entries: list[StepEntry] = []
        for call in flat_calls:
            cid = str(call.get("id") or "")
            name = str(call.get("name") or "").strip().lower()
            args = call.get("arguments") if isinstance(call.get("arguments"), dict) else {}
            if name not in REFLECTION_TOOL_NAMES:
                entries.append(
                    StepEntry(
                        origin="native",
                        kind="error",
                        name=name,
                        call_id=cid,
                        args=args,
                        error=f"Tool {name} is not available during verification.",
                    )
                )
                continue
            declared_effect = args.get("effect")
            tool_args = _without_effect(args)
            entries.append(
                StepEntry(
                    origin="native",
                    kind="tool",
                    name=name,
                    call_id=cid,
                    args=tool_args,
                    guard=GuardItem("tool", name, tool_args, _tool_raw(name, tool_args), cid, effect=declared_effect),
                )
            )
        return entries

    @staticmethod
    def _parse_plan_strict(raw: str) -> PlanResult | None:
        try:
            data = parse_json_loose(raw)
        except Exception:
            return None
        if not isinstance(data, dict):
            return None
        if "task_completed" not in data or "should_continue" not in data or "next_action_plan" not in data:
            return None
        completed = data.get("task_completed")
        should = data.get("should_continue")
        if not isinstance(completed, bool) or not isinstance(should, bool):
            # Accept unambiguous 0/1 or strings, but not missing/garbage values.
            completed = _strict_bool(completed)
            should = _strict_bool(should)
            if completed is None or should is None:
                return None
        plan_text = data.get("next_action_plan")
        if isinstance(plan_text, list):
            plan_text = "\n".join(str(x) for x in plan_text)
        elif plan_text is None:
            plan_text = ""
        elif not isinstance(plan_text, str):
            plan_text = str(plan_text)
        return PlanResult(
            task_completed=bool(completed),
            should_continue=bool(should),
            plan_text=plan_text.strip()[:2000],
            raw=raw,
        )

    # ------------------------------------------------------------------
    # Tool execution
    # ------------------------------------------------------------------

    async def _execute_tool(self, name: str, args: dict[str, Any]) -> str:
        key = str(name or "").strip().lower()
        if key in ("plan", "update_plan"):
            return self._tool_plan(args)
        if key == "run_bash":
            return await self._tool_run_bash(args)
        if key == "recall_history":
            keyword = str(args.get("query") or args.get("keyword") or args.get("text") or "")
            limit = _safe_int(args.get("limit"), 8)
            try:
                result = self.history.recall_history(keyword, limit)
            except Exception as exc:
                return f"recall_history failed: {exc}"
            return "History search results:\n" + str(result)[:3500]
        if key == "remember":
            text = str(args.get("text") or args.get("content") or args.get("fact") or "").strip()
            if not text:
                return "remember: empty text; nothing saved."
            kind = str(args.get("kind") or "fact")[:24]
            mid = self.history.add_memory(text, kind=kind, source="tool")
            if mid is None:
                return f"Memory already exists or was empty: {text[:200]}"
            self._turn_action_lines.append(f"remember: {text[:120]}")
            return f"Remembered: {text[:300]}"
        if key == "recall":
            query = str(args.get("query") or args.get("keyword") or args.get("text") or "").strip()
            limit = _safe_int(args.get("limit"), 8)
            try:
                rows = self.history.search_memory(query, limit)
            except Exception as exc:
                return f"recall failed: {exc}"
            if not rows:
                return "No matching memories."
            lines = [f"- {r['text']}" for r in rows]
            return "Memories:\n" + "\n".join(lines)[:3000]
        if key == "browser":
            return await self._tool_browser(args)
        return f"Unknown tool: {name}"

    def _tool_plan(self, args: dict[str, Any]) -> str:
        plan = args.get("plan")
        if plan is None:
            plan = args.get("next_action_plan") or args.get("text") or args.get("steps")
        if isinstance(plan, list):
            plan = "\n".join(str(x) for x in plan)
        plan_text = str(plan or "").strip()
        if plan_text:
            self._plan_text = plan_text[:2000]
            self._planned = True
            self._reflect_history.append(f"Plan updated: {self._plan_text[:400]}")
            return f"Plan noted:\n{self._plan_text}"
        return "Plan noted (empty)."

    async def _tool_run_bash(self, args: dict[str, Any]) -> str:
        cmd = str(args.get("command") or args.get("cmd") or args.get("script") or "").strip()
        if not cmd:
            return "run_bash: empty command."
        cwd = None
        if self.session_id:
            try:
                cwd = str(self.history.session_dir(self.session_id))
            except Exception:
                cwd = None
        try:
            result = await self.executor.run_bash(cmd, cwd=cwd)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            return f"run_bash failed: {exc}"
        text = result.formatted()
        if self.session_id:
            try:
                self.history.add_action(
                    self.session_id,
                    f"run_bash {cmd}",
                    "done" if result.exit_code == 0 and not result.timed_out else "failed",
                    text[:500],
                )
            except Exception:
                pass
        self._turn_action_lines.append(f"run_bash: {cmd} -> exit {result.exit_code}")
        return text[:4000]

    async def _tool_browser(self, args: dict[str, Any]) -> str:
        browser_cfg = {}
        try:
            cfg = self.config.get()
            browser_cfg = cfg.get("browser") or {}
        except Exception:
            browser_cfg = {}
        if not isinstance(browser_cfg, dict):
            browser_cfg = {}
        if not _as_bool(browser_cfg.get("enabled"), True):
            return "browser is disabled in settings."
        if self._browser_sandbox is None:
            from .browser import BrowserSandbox

            timeout = _safe_int(browser_cfg.get("timeoutS"), 20)
            self._browser_sandbox = BrowserSandbox(self.config.data_dir, timeout_s=max(1, timeout))
        action = str(args.get("action") or "").strip().lower()
        try:
            text = await self._browser_sandbox.execute(args)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            self._reflect_history.append(f"browser {action} failed: {_truncate(str(exc), 200)}")
            return f"browser failed: {exc}"
        self._turn_action_lines.append(f"browser {action} -> {_truncate(text, 200)}")
        self._reflect_history.append(f"browser {action} -> {_truncate(text, 300)}")
        return str(text)

    # ------------------------------------------------------------------
    # Action execution & approval
    # ------------------------------------------------------------------

    async def _execute_action(self, action: ParsedAction, frame: Frame) -> ActionResult | None:
        self.set_state("working", action_detail(action))
        cwd = None
        if self.session_id:
            try:
                cwd = str(self.history.session_dir(self.session_id))
            except Exception:
                cwd = None
        try:
            result = await self.executor.execute(action, frame=frame, emit=self._emit, cwd=cwd)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            log.exception("action execution crashed: %r", action.raw)
            result = ActionResult(False, f"执行异常：{exc}", "failed")
        return result

    def _record_action_result(self, action: ParsedAction, result: ActionResult) -> None:
        self._last_result = result
        self._last_action_raw = action.raw
        if result.ok:
            self._consecutive_failures = 0
        else:
            self._consecutive_failures += 1
        if self.session_id:
            try:
                status = result.status or ("done" if result.ok else "failed")
                self.history.add_action(self.session_id, action.raw, status, result.detail)
            except Exception:
                log.exception("failed to record action")
        self._turn_action_lines.append(f"{action.raw} -> {result.status}: {result.detail[:200]}")
        self._reflect_history.append(f"Step {self._step}: ran `{action.raw}` -> {result.status}: {result.detail[:300]}")

    def _approval_timeout(self) -> float:
        brain = self._brain()
        raw = brain.get("approvalTimeoutS")
        if raw is None:
            return float(APPROVAL_TIMEOUT_S)
        try:
            value = float(raw)
        except (TypeError, ValueError):
            return float(APPROVAL_TIMEOUT_S)
        if not math.isfinite(value) or value <= 0:
            return float(APPROVAL_TIMEOUT_S)
        return min(3600.0, max(1.0, value))

    async def _request_approval(self, batch: GuardBatch, ask_text: str = "") -> bool:
        message = approval_message(batch, ask_text=ask_text)
        detail = batch.approval_detail()
        self._approval_seq += 1
        aid = f"ap{self._approval_seq}"
        self._pending_approval = {"id": aid, "message": message, "detail": detail}
        self._approval_event = asyncio.Event()
        self._approval_decision = None
        self.set_state("approval", message[:80])
        self._emit(
            {
                "type": "approval",
                "id": aid,
                "title": "需要你确认",
                "message": message,
                "detail": detail,
                "ts": now_ms(),
            }
        )
        decision = "timeout"
        try:
            await asyncio.wait_for(self._approval_event.wait(), timeout=self._approval_timeout())
            decision = "allow" if self._approval_decision == "allow" else "deny"
        except asyncio.TimeoutError:
            decision = "timeout"
            self._emit_notice("确认超时，已自动拒绝。", "warn")
        finally:
            self._pending_approval = None
            self._approval_event = None
            self._approval_decision = None
        if self.state == "approval":
            self.set_state("working", "正在思考…")
        self._last_activity = time.time()
        return decision == "allow"

    def _handle_approval_response(self, msg: dict[str, Any]) -> None:
        if self._pending_approval is None or self._approval_event is None:
            log.debug("approval_response without pending approval ignored")
            return
        rid = msg.get("id")
        pid = self._pending_approval.get("id")
        if rid is not None and pid is not None and str(rid) != str(pid):
            log.debug("approval_response id %r does not match pending %r; ignored", rid, pid)
            return
        raw = msg.get("allow", msg.get("decision", msg.get("approved", "")))
        if isinstance(raw, bool):
            allowed = raw
        else:
            allowed = str(raw or "").strip().lower() in (
                "allow",
                "allow_once",
                "allow_session",
                "approve",
                "approved",
                "yes",
                "true",
                "1",
            )
        self._approval_decision = "allow" if allowed else "deny"
        self._last_activity = time.time()
        self._approval_event.set()

    # ------------------------------------------------------------------
    # Inactivity lock
    # ------------------------------------------------------------------

    async def _cleanup_loop(self) -> None:
        try:
            while True:
                await asyncio.sleep(1.0)
                try:
                    self._check_inactivity()
                except Exception:
                    log.exception("inactivity check failed")
        except asyncio.CancelledError:
            raise

    def _check_inactivity(self) -> None:
        brain = self._brain()
        raw = brain.get("inactivityLockS")
        lock_s = 600.0 if raw is None else float(raw or 0)
        if lock_s <= 0:
            return
        if self.state == "idle" and not self.busy and (time.time() - self._last_activity) >= lock_s:
            if self.set_state("locked", ""):
                if lock_s >= 60:
                    minutes = max(1, int(round(lock_s / 60.0)))
                    text = f"已闲置 {minutes} 分钟，已锁定。点击浮条或按麦克风解锁。"
                else:
                    text = f"已闲置 {int(round(lock_s))} 秒，已锁定。点击浮条或按麦克风解锁。"
                self._emit_notice(text)

    # ------------------------------------------------------------------
    # Auto memory extraction (real mode only)
    # ------------------------------------------------------------------

    async def _extract_memories(self, request_text: str, assistant_text: str) -> None:
        if self.fake_mode:
            return
        try:
            user_text = build_memory_user_text(request_text, assistant_text, self._turn_action_lines[-20:])
            messages = [
                {"role": "system", "content": MEMORY_EXTRACTION_SYSTEM},
                {"role": "user", "content": user_text},
            ]
            response = await asyncio.wait_for(self.llm.complete(messages, max_tokens=300, label="memory"), timeout=30.0)
        except asyncio.CancelledError:
            raise
        except Exception:
            return
        try:
            data = parse_json_loose(response.content or "")
        except Exception:
            return
        if isinstance(data, dict):
            data = data.get("memories") or data.get("items") or data.get("memory") or []
        if not isinstance(data, list):
            return
        for item in data[:3]:
            if isinstance(item, str) and item.strip():
                try:
                    self.history.add_memory(item.strip()[:500], kind="fact", source="auto")
                except Exception:
                    pass


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _truncate(text: str, limit: int) -> str:
    s = str(text or "")
    if len(s) <= limit:
        return s
    return s[: max(0, limit - 1)].rstrip() + "…"


def _strict_bool(value: Any) -> bool | None:
    if isinstance(value, bool):
        return value
    if value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        v = value.strip().lower()
        if v in ("true", "yes", "1"):
            return True
        if v in ("false", "no", "0"):
            return False
    return None


def action_detail(action: ParsedAction) -> str:
    if action.verb == "run_bash":
        return "正在执行命令…"
    return _ACTION_DETAIL.get(action.verb, f"正在执行 {action.verb}…")


def _env_fake_screen() -> bool:
    from .llm import env_flag

    return env_flag("RESKYDIVE_FAKE_SCREEN")


def _env_dry_run() -> bool:
    from .llm import env_flag

    return env_flag("RESKYDIVE_DRY_RUN")


async def _sleep_cancellable(seconds: float) -> None:
    """Sleep in small slices so stop/cancel is responsive."""
    remaining = float(seconds)
    while remaining > 0:
        chunk = min(remaining, 0.1)
        await asyncio.sleep(chunk)
        remaining -= chunk
