"""Agent orchestration: fast/slow loop, action execution, approval, steering,
proactive watch and history bookkeeping.

This module is deliberately independent from the transport layer: the server
(or tests) pushes events in via :meth:`Agent.handle_message` and receives
outgoing protocol events through ``broadcast``/``emitter``.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable

from .actions import (
    ActionResult,
    BaseInput,  # noqa: F401  (re-exported for tests that inject fakes)
    DryRunInput,
    Executor,
    ParsedAction,
    build_overlay_ops,
    is_overlay_action,
    is_ui_action,
    parse_script,
)
from .config import ConfigStore
from .history import HistoryStore, now_ms
from .llm import (
    FakeBackend,
    LLMClient,
    LLMError,
    is_fake_mode,
    parse_json_loose,
    parse_tool_calls,
    user_content,
)
from .prompts import (
    FAST_SYSTEM,
    MEMORY_EXTRACTION_SYSTEM,
    SLOW_SYSTEM,
    WATCH_SYSTEM,
    build_fast_user_text,
    build_memory_user_text,
    build_reflection_user_text,
    build_watch_user_text,
    unknown_action_note,
)
from .screen import Frame, ScreenProvider

log = logging.getLogger("reskydive.agent")

APPROVAL_TIMEOUT_S = 120.0
MAX_CONSECUTIVE_FAILURES = 5
STEER_REQUEST_PREFIX = "\n\n[用户追加指令] "

# Valid state transitions (see docs/ARCHITECTURE.md section 3).
ALLOWED_TRANSITIONS: dict[str, set[str]] = {
    "idle": {"working", "listening", "locked"},
    "listening": {"idle", "working", "locked"},
    "working": {"idle", "approval", "error"},
    "approval": {"working", "idle", "error"},
    "error": {"idle", "working", "listening", "locked", "error"},
    "locked": {"idle"},
}

NON_ACTION_VERBS = {"noop", "done", "escalate", "ask"}
# Planner tool verbs that the fast model may also emit directly as command lines.
FAST_TOOL_VERBS = {"run_bash", "recall_history", "remember", "recall", "watch", "unwatch"}
# Extra slow-reflect rounds allowed while the planned tool chain is still running.
MAX_REFLECT_TOOL_ROUNDS = 8

PLAN_TOOL_NAMES = {
    "plan",
    "update_plan",
    "run_bash",
    "recall_history",
    "remember",
    "recall",
    "watch",
    "unwatch",
}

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


def action_detail(action: ParsedAction) -> str:
    if action.verb == "run_bash":
        return "正在执行命令…"
    return _ACTION_DETAIL.get(action.verb, f"正在执行 {action.verb}…")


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

        self._emitter = emitter
        self.broadcast: Callable[[dict], Any] | None = None

        # Event plumbing ------------------------------------------------------
        self._inbox: asyncio.Queue[dict] = asyncio.Queue()
        self._out: asyncio.Queue[dict] = asyncio.Queue()
        self._worker: asyncio.Task | None = None
        self._pump: asyncio.Task | None = None
        self._cleanup_task: asyncio.Task | None = None
        self._proactive_task: asyncio.Task | None = None
        self._proactive_stop = asyncio.Event()
        self._bg_tasks: set[asyncio.Task] = set()

        # Session / turn state ------------------------------------------------
        self.session_id: str | None = None
        self._turn_id = 0
        self._current_task: asyncio.Task | None = None
        self._u_seq = 0
        self._a_seq = 0
        self._steers: list[str] = []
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

        # Public state --------------------------------------------------------
        self.state = "idle"
        self.state_detail = ""
        self._state_since = now_ms()
        self._last_activity = time.time()
        self.watch_condition = ""

        # Proactive watch bookkeeping ----------------------------------------
        self._watch_prev: Any = None
        self._watch_streak = 0
        self._watch_prev_condition = ""
        self._last_watch_check = 0.0

        # Emit the initial state once the event loop is running? Server reads
        # agent.state directly for the hello message; nothing to do here.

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
        if self._proactive_task is None or self._proactive_task.done():
            self._proactive_task = asyncio.create_task(self._proactive_loop(), name="agent-watch")

    async def shutdown(self) -> None:
        self._proactive_stop.set()
        await self.cancel_current("shutdown")
        tasks = [self._proactive_task, self._worker, self._pump, self._cleanup_task]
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
        self._worker = self._pump = self._cleanup_task = self._proactive_task = None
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
        # anything else is ignored here (server answers protocol errors)

    async def _handle_user_text(self, text: str) -> None:
        self._last_activity = time.time()
        if self.state == "locked":
            # Auto-unlock when a task arrives (per lead's usability decision).
            self.set_state("idle", "已从闲置锁定恢复")
            self._emit_notice("已从闲置锁定恢复")
        task = self._current_task
        if task is not None and not task.done():
            # Steering: inject into the running turn without killing the action.
            self._steers.append(text)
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
        """Publish/refresh the pending user transcript (partial)."""
        tid = self.peek_user_transcript_id()
        self._emit_transcript(tid, "user", text, True)

    def publish_voice_state(self, **fields: Any) -> None:
        payload = {"type": "voice"}
        payload.update(fields)
        self._emit(payload)

    # ------------------------------------------------------------------
    # Turn lifecycle
    # ------------------------------------------------------------------

    def _reset_turn_state(self) -> None:
        self._steers = []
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
        return tid

    def _start_turn(self, text: str) -> None:
        self._reset_turn_state()
        self._turn_id += 1
        self._request_text = text
        self._last_user_text = text
        self.session_id = self.history.create_session(
            text, session_id=f"s{int(time.time() * 1000)}-{uuid.uuid4().hex[:6]}"
        )
        self._publish_user(text, add_history=True)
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

    async def cancel_current(self, reason: str = "stop") -> None:
        """Cancel the running turn/task (if any) and return to idle."""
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
        self._steers.clear()
        if self.state != "idle":
            if self.state == "locked" and reason != "stop":
                # e.g. shutdown while locked: leave state alone unless stop/unlock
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
                and self._inbox.empty()
                and self._out.empty()
            ):
                await asyncio.sleep(0.01)
                if (
                    (self._current_task is None or self._current_task.done())
                    and self._inbox.empty()
                    and self._out.empty()
                ):
                    return True
            await asyncio.sleep(0.01)
        return False

    async def _run_turn(self, request: str) -> None:
        status: str | None = None
        try:
            status = await self._turn_loop(request)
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

    def _finalize_turn(self, status: str) -> None:
        self._pending_approval = None
        if self._approval_event is not None:
            try:
                self._approval_event.set()
            except Exception:
                pass
        self._approval_event = None
        self._steers.clear()
        if self.session_id:
            try:
                self.history.finish_session(self.session_id, status)
            except Exception:
                log.exception("failed to finish session")
        if status == "done" and self.session_id:
            if not self.fake_mode:
                self._spawn_bg(self._extract_memories(self._request_text, self._last_assistant_text))
            self._beep()
        # Return to idle unless a stop/shutdown already did it.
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
    # Main loop
    # ------------------------------------------------------------------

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

    def _memories(self) -> list[str]:
        try:
            return self.history.recent_memory(12)
        except Exception:
            return []

    def _status_line(self) -> str:
        brain = self._brain()
        txt = "proactive monitoring enabled" if _as_bool(brain.get("proactiveWatch")) else "proactive monitoring disabled"
        if self.watch_condition:
            txt += f"; watch condition: {self.watch_condition}"
        return txt

    def _last_result_text(self) -> str:
        parts: list[str] = []
        if self._last_action_raw and self._last_result is not None:
            res = self._last_result
            parts.append(f"Action: {self._last_action_raw}\nResult: {res.status} — {res.detail}")
        return "\n".join(parts)

    async def _turn_loop(self, request: str) -> str:
        brain = self._brain()
        max_steps = max(1, int(brain.get("maxSteps") or 50))
        reflection_enabled = _as_bool(brain.get("reflection"), True)
        while True:
            # Steering is applied at step boundaries so a running action is never killed.
            while self._steers:
                steer = self._steers.pop(0)
                self._request_text += STEER_REQUEST_PREFIX + steer
                self._plan_text = ""
                self._planned = False
                self._reflections = 0
                self._reflect_history.append(f"User steered the task: {steer}")
                request = self._request_text

            if self._step >= max_steps:
                self._emit_notice(f"已达到最大步数限制（{max_steps}），任务已停止。", "warn")
                return "failed"

            self._step += 1
            step = self._step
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

            # ---- prompt ----------------------------------------------------
            extra_parts: list[str] = []
            if self._tool_injections:
                extra_parts.extend(self._tool_injections)
                self._tool_injections = []
            if step == 1 and not self._planned:
                extra_parts.append(
                    "This is the first step: before acting, call the `plan` tool to decide your next actions "
                    "(unless the task is trivial)."
                )
            extra = "\n\n".join(extra_parts)
            max_tokens_fast = int(
                (self._llm_cfg().get("maxTokensFast") or 768) if isinstance(self._llm_cfg(), dict) else 768
            )
            user_text = build_fast_user_text(
                self._request_text,
                (frame.width, frame.height),
                step,
                max_steps,
                last_result=self._last_result_text(),
                plan=self._plan_text,
                status_line=self._status_line(),
                memories=self._memories(),
                extra=extra,
            )
            messages = [
                {"role": "system", "content": FAST_SYSTEM},
                {"role": "user", "content": user_content(user_text, [frame.jpeg])},
            ]

            # ---- LLM call with streaming partial --------------------------
            say_id = f"a{self._a_seq + 1}"
            partial_state = {"text": ""}

            def on_delta(delta: str) -> None:
                if not delta:
                    return
                # Track the concatenated `say` lines so far (complete + in-progress).
                raw = delta  # this chunk only; we keep our own accumulator below
                partial_state["raw"] = partial_state.get("raw", "") + raw
                text = _say_partial_from(raw_text=partial_state["raw"])
                if text and text != partial_state["text"]:
                    partial_state["text"] = text
                    self._emit_transcript(say_id, "assistant", text, True)

            partial_state["raw"] = ""
            try:
                response = await self.llm.stream(
                    messages, max_tokens=max_tokens_fast, label="fast", on_delta=on_delta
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

            content = response.content or ""
            script = parse_script(content)
            calls = parse_tool_calls(response)
            unknown_lines = list(script.skipped)
            if self._steers:
                # A steer arrived while the model was thinking: restart the step
                # with the new instruction before acting on stale output.
                self._reflect_history.append(f"Step {step}: steered mid-thought; stale output discarded.")
                continue

            # ---- `say` lines ----------------------------------------------
            say_text = "\n".join(
                str(a.args.get("text", "")).strip() for a in script.actions if a.verb == "say" and a.args.get("text")
            ).strip()
            if say_text:
                # If we already streamed partial text under this id, close it with
                # the final full text; otherwise this is the first event with the id.
                self._publish_assistant_final(say_text)
                self._reflect_history.append(f"Step {step}: assistant said: {say_text[:400]}")
            elif partial_state["text"]:
                # Partial leaked (e.g. stream cut off) — finalize what we showed.
                self._publish_assistant_final(partial_state["text"])

            # ---- overlay-only actions -------------------------------------
            overlay_actions = [a for a in script.actions if is_overlay_action(a)]
            for action in overlay_actions:
                try:
                    ops = list(build_overlay_ops(action, frame))
                    for op in ops:
                        self._emit({"type": "overlay", "op": op})
                    # Overlays are WDA_EXCLUDEFROMCAPTURE, so the model cannot see
                    # them in the next screenshot. Report the result in text so it
                    # knows the drawing happened and can move on to done.
                    note = f"已在屏幕上叠加绘制 {action.verb}（用户可见；不出现在你的截图中，无需再用其它工具重复绘制）"
                    self._last_result = ActionResult(True, note, "done")
                    self._last_action_raw = action.raw
                    self._turn_action_lines.append(f"{action.raw} -> overlay: {note}")
                    self._reflect_history.append(f"Step {step}: drew overlay `{action.raw[:300]}` -> {note}")
                except Exception:
                    log.exception("failed to build overlay for %r", action.raw)

            # ---- tool calls (plan & friends) ------------------------------
            tool_injections: list[str] = []
            for call in calls:
                name = str(call.get("name") or "").strip().lower()
                args = call.get("arguments") if isinstance(call.get("arguments"), dict) else {}
                try:
                    injection = await self._handle_tool(name, args)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001
                    injection = f"Tool {name} failed: {exc}"
                if injection:
                    tool_injections.append(injection)
                    self._reflect_history.append(f"Step {step}: tool {name} -> {injection[:300]}")
            # ---- planner tool command lines from the fast model ------------
            # The DSL also lets the fast model emit run_bash/recall_history/
            # remember/recall/watch/unwatch directly; run them as tools and feed
            # the results back on the next step.
            for action in script.actions:
                if action.verb not in FAST_TOOL_VERBS:
                    continue
                tname = action.verb
                ttext = str(action.args.get("text", "")).strip()
                if tname == "run_bash":
                    targs: dict[str, Any] = {"command": ttext}
                elif tname in ("recall_history", "recall"):
                    targs = {"query": ttext}
                elif tname == "remember":
                    targs = {"text": ttext}
                elif tname == "watch":
                    targs = {"condition": ttext}
                else:
                    targs = {}
                try:
                    injection = await self._handle_tool(tname, targs)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001
                    injection = f"Tool {tname} failed: {exc}"
                tool_injections.append(injection)
                self._reflect_history.append(f"Step {step}: tool {tname} -> {injection[:300]}")
            if tool_injections:
                self._tool_injections.extend(tool_injections)

            # ---- UI actions: only the first one is executed ---------------
            ui_actions = [a for a in script.actions if is_ui_action(a)]
            ask_actions = [a for a in script.actions if a.verb == "ask"]
            skipped_extra_ui = max(0, len(ui_actions) - 1)
            executed_ui = False
            for extra in ui_actions[1:]:
                self._emit_action(extra.raw, extra.verb, "skipped", "每步只执行一个 UI 动作")
            if ui_actions:
                action = ui_actions[0]
                approved = True
                if ask_actions:
                    # `ask` gates the batch's single UI action: wait for the
                    # user's approval before running it (120s auto-deny).
                    approved = await self._request_approval(ask_actions[0], action)
                if not approved:
                    self._emit_action(action.raw, action.verb, "skipped", "用户拒绝了操作")
                    self._tool_injections.append("User declined the action.")
                else:
                    executed_ui = True
                    self._emit_action(action.raw, action.verb, "running", action_detail(action))
                    result = await self._execute_action(action, frame)
                    if result is not None:
                        self._record_action_result(action, result)
                        self._emit_action(
                            action.raw,
                            action.verb,
                            result.status or ("done" if result.ok else "failed"),
                            result.detail,
                        )
                        if self._consecutive_failures >= MAX_CONSECUTIVE_FAILURES:
                            self._emit_notice(f"连续 {MAX_CONSECUTIVE_FAILURES} 次操作失败，已暂停。", "warn")
                            self.set_state("error", f"连续 {MAX_CONSECUTIVE_FAILURES} 次操作失败，已暂停")
                            self._reflect_history.append(
                                f"Step {step}: {MAX_CONSECUTIVE_FAILURES} consecutive failures; paused."
                            )
                            return "failed"
                if skipped_extra_ui:
                    self._tool_injections.append(
                        f"Only one UI action is executed per step; {skipped_extra_ui} extra UI action line(s) were ignored."
                    )
            elif ask_actions:
                # `ask` with no UI action in the same batch: still wait for the
                # user; if declined, tell the model so it can change course.
                approved = await self._request_approval(ask_actions[0], None)
                if not approved:
                    self._tool_injections.append("User declined the action.")

            if unknown_lines:
                note = unknown_action_note(unknown_lines)
                if note:
                    self._tool_injections.append(note)

            # ---- non-action verbs (done/noop/escalate) --------------------
            verbs = {a.verb for a in script.actions if a.verb in NON_ACTION_VERBS}
            done_text = next(
                (str(a.args.get("text", "")).strip() for a in script.actions if a.verb == "done"), ""
            )

            if "done" in verbs and not executed_ui:
                if not reflection_enabled:
                    self._ensure_final_reply(done_text)
                    return "done"
                plan = await self._reflect(request, "done", step, max_steps)
                if plan.error or plan.task_completed or not plan.should_continue or not plan.plan_text:
                    self._ensure_final_reply(done_text, "" if plan.error else plan.plan_text)
                    return "done"
                self._apply_plan(plan)
                continue

            if "noop" in verbs and not executed_ui:
                if not reflection_enabled:
                    if not ui_actions and not overlay_actions and not calls:
                        self._ensure_final_reply(done_text)
                        return "done"  # nothing left to do without reflection
                    continue
                plan = await self._reflect(request, "noop", step, max_steps)
                if plan.task_completed:
                    self._ensure_final_reply(plan.plan_text)
                    return "done"
                if plan.plan_text:
                    self._apply_plan(plan)
                    continue
                if plan.should_continue and not plan.error:
                    continue
                if plan.error:
                    continue
                return "stopped"

            if "escalate" in verbs and not executed_ui:
                if not reflection_enabled:
                    self._tool_injections.append("Reflection is disabled; `escalate` is ignored.")
                    continue
                plan = await self._reflect(request, "escalate", step, max_steps)
                if plan.task_completed:
                    self._ensure_final_reply(plan.plan_text)
                    return "done"
                if plan.plan_text:
                    self._apply_plan(plan)
                continue

            # ---- Failed actions get an extra look from the slow model -----
            if executed_ui and self._last_result is not None and not self._last_result.ok:
                if self._consecutive_failures >= 3 and reflection_enabled and not self._planned:
                    plan = await self._reflect(request, "action_failed", step, max_steps)
                    if plan.task_completed:
                        self._ensure_final_reply(plan.plan_text)
                        return "done"
                    if plan.plan_text:
                        self._apply_plan(plan)

            # If nothing at all happened this step (empty output, only skipped
            # lines, or only overlays/say), keep going; the model sees the result.

    def _apply_plan(self, plan: PlanResult) -> None:
        self._reflections += 1
        if plan.plan_text:
            self._plan_text = plan.plan_text
            self._planned = True
        self._reflect_history.append(
            f"Reflection: completed={plan.task_completed} continue={plan.should_continue} plan={plan.plan_text[:300]}"
        )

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
    # Reflection (slow model)
    # ------------------------------------------------------------------

    async def _reflect(self, request: str, reason: str, step: int, max_steps: int) -> PlanResult:
        self.set_state("working", "正在思考…")
        max_tokens_slow = int(
            (self._llm_cfg().get("maxTokensSlow") or 1024) if isinstance(self._llm_cfg(), dict) else 1024
        )
        reason_text = {
            "done": "The fast model called `done`; verify whether the user's request is truly complete.",
            "noop": "The fast model called `noop` (no progress). Reflect on what to do next.",
            "escalate": "The fast model called `escalate`; decide the next plan.",
            "action_failed": "Several actions failed in a row; decide the next plan.",
        }.get(reason, reason)
        rounds = 0
        while True:
            user_text = build_reflection_user_text(
                request,
                step,
                max_steps,
                self._reflect_history[-12:],
                reason=reason_text,
                status_line=self._status_line(),
                memories=self._memories(),
            )
            messages = [
                {"role": "system", "content": SLOW_SYSTEM},
                {"role": "user", "content": user_text},
            ]
            try:
                response = await self.llm.complete(messages, max_tokens=max_tokens_slow, label="slow")
            except asyncio.CancelledError:
                raise
            except LLMError as exc:
                self._emit_notice(f"反思失败：{exc}", "warn")
                return PlanResult(error=str(exc), task_completed=(reason == "done"), should_continue=(reason != "done"))
            except Exception as exc:  # noqa: BLE001
                log.exception("reflection failed")
                self._emit_notice(f"反思失败：{exc}", "warn")
                return PlanResult(error=str(exc), task_completed=(reason == "done"), should_continue=(reason != "done"))

            raw = response.content or ""
            plan = self._parse_plan(raw)
            tool = None if plan.error or plan.task_completed else self._plan_tool_from_text(plan.plan_text)
            if tool is None:
                return plan
            if rounds >= MAX_REFLECT_TOOL_ROUNDS:
                # Tool budget exhausted: hand the last plan back to the fast loop.
                return PlanResult(
                    task_completed=False,
                    should_continue=True,
                    plan_text=plan.plan_text[:800] or "Continue the task.",
                    raw=raw,
                )
            name, args = tool
            self._emit_action(f"tool {name}", name, "running", f"规划工具：{name}")
            try:
                injection = await self._handle_tool(name, args)
                self._emit_action(f"tool {name}", name, "done", injection[:200])
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                injection = f"Tool {name} failed: {exc}"
                self._emit_action(f"tool {name}", name, "failed", str(exc))
            rounds += 1
            # The slow model sees this line as `Planner tool result` on the next round.
            self._reflect_history.append(f"Planner tool result: {name} -> {injection[:600]}")

    @staticmethod
    def _plan_tool_from_text(text: str) -> tuple[str, dict[str, Any]] | None:
        """Parse a next_action_plan that starts with a planner tool verb."""
        text = str(text or "").strip()
        if not text:
            return None
        first, _, rest = text.partition(" ")
        verb = first.strip().strip("`").rstrip(":").lower()
        tool_names = ("run_bash", "recall_history", "remember", "recall", "watch", "unwatch")
        if verb not in tool_names:
            return None
        rest = rest.strip()
        if rest.startswith("(") and rest.endswith(")"):
            rest = rest[1:-1].strip()
        if len(rest) >= 2 and rest[0] == rest[-1] and rest[0] in ('"', "'"):
            rest = rest[1:-1].strip()
        if verb == "unwatch":
            return ("unwatch", {})
        if not rest:
            return None
        if verb == "run_bash":
            return ("run_bash", {"command": rest})
        if verb == "recall_history":
            return ("recall_history", {"query": rest})
        if verb == "remember":
            return ("remember", {"text": rest})
        if verb == "recall":
            return ("recall", {"query": rest})
        if verb == "watch":
            return ("watch", {"condition": rest})
        return None

    @staticmethod
    def _parse_plan(raw: str) -> PlanResult:
        try:
            data = parse_json_loose(raw)
        except ValueError:
            data = None
        if isinstance(data, dict):
            completed = _as_bool(data.get("task_completed"), False)
            plan_text = data.get("next_action_plan")
            if plan_text is None:
                plan_text = data.get("plan") or data.get("next_plan") or ""
            if isinstance(plan_text, list):
                plan_text = "\n".join(str(x) for x in plan_text)
            plan_text = str(plan_text or "").strip()
            should = data.get("should_continue")
            should_continue = _as_bool(should, bool(plan_text)) if should is not None else bool(plan_text)
            return PlanResult(
                task_completed=completed,
                should_continue=should_continue,
                plan_text=plan_text[:2000],
                raw=raw,
            )
        # Not JSON: treat prose as a plan if present.
        text = raw.strip()
        if text:
            return PlanResult(task_completed=False, should_continue=True, plan_text=text[:2000], raw=raw)
        return PlanResult(task_completed=False, should_continue=False, plan_text="", raw=raw)

    # ------------------------------------------------------------------
    # Tool handling (plan tools)
    # ------------------------------------------------------------------

    async def _handle_tool(self, name: str, args: dict[str, Any]) -> str:
        if name in ("plan", "update_plan"):
            return self._tool_plan(args)
        if name == "run_bash":
            return await self._tool_run_bash(args)
        if name == "recall_history":
            keyword = str(args.get("query") or args.get("keyword") or args.get("text") or "")
            limit = _safe_int(args.get("limit"), 8)
            try:
                result = self.history.recall_history(keyword, limit)
            except Exception as exc:
                return f"recall_history failed: {exc}"
            return "History search results:\n" + str(result)[:3500]
        if name == "remember":
            text = str(args.get("text") or args.get("content") or args.get("fact") or "").strip()
            if not text:
                return "remember: empty text; nothing saved."
            kind = str(args.get("kind") or "fact")[:24]
            mid = self.history.add_memory(text, kind=kind, source="tool")
            if mid is None:
                return f"Memory already exists or was empty: {text[:200]}"
            return f"Remembered: {text[:300]}"
        if name == "recall":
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
        if name == "watch":
            condition = str(args.get("condition") or args.get("text") or args.get("query") or "").strip()
            if not condition:
                return "watch: condition is required."
            self.watch_condition = condition[:1000]
            self._watch_prev = None
            self._watch_streak = 0
            self._watch_prev_condition = self.watch_condition
            brain = self._brain()
            enabled = _as_bool(brain.get("proactiveWatch"), False)
            note = (
                "Watcher armed; proactive monitoring is enabled and will check periodically."
                if enabled
                else "Watcher armed, but proactive monitoring is currently disabled in settings "
                "(`proactiveWatch=false`), so it will only start once enabled."
            )
            return f"Watch condition set: {self.watch_condition}\n{note}"
        if name == "unwatch":
            had = bool(self.watch_condition)
            self.watch_condition = ""
            self._watch_prev = None
            self._watch_streak = 0
            self._watch_prev_condition = ""
            return "Watch condition cleared." if had else "No watch condition was set."
        if name == "wait":
            ms = _safe_int(args.get("ms") or args.get("durationMs") or args.get("ms"), 1000)
            await _sleep_cancellable(max(0.0, min(ms, 30000)) / 1000.0)
            return f"Waited {ms} ms."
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
        self._reflect_history.append(
            f"Step {self._step}: ran `{action.raw}` -> {result.status}: {result.detail[:300]}"
        )

    async def _request_approval(self, ask: ParsedAction, action: ParsedAction | None = None) -> bool:
        message = str(ask.args.get("text") or "").strip() or "是否允许执行此操作？"
        detail = action.raw if action is not None else ""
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
            await asyncio.wait_for(self._approval_event.wait(), timeout=APPROVAL_TIMEOUT_S)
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
        if self.session_id:
            try:
                status = "done" if decision == "allow" else "failed"
                self.history.add_action(self.session_id, ask.raw, status, decision)
            except Exception:
                pass
        self._turn_action_lines.append(f"ask: {message[:100]} -> {decision}")
        self._reflect_history.append(f"Approval `{ask.raw}`: {decision}")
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
        lock_s = float(brain.get("inactivityLockS") or 600)
        if lock_s <= 0:
            return
        if self.state == "idle" and not self.busy and (time.time() - self._last_activity) >= lock_s:
            if self.set_state("locked", ""):
                self._emit_notice("已闲置 10 分钟，已锁定。点击浮条或按麦克风解锁。")

    # ------------------------------------------------------------------
    # Proactive watch
    # ------------------------------------------------------------------

    async def _proactive_loop(self) -> None:
        try:
            while not self._proactive_stop.is_set():
                try:
                    await self._proactive_tick()
                except asyncio.CancelledError:
                    raise
                except Exception:
                    log.exception("proactive watch tick failed")
                try:
                    await asyncio.wait_for(self._proactive_stop.wait(), timeout=1.0)
                except asyncio.TimeoutError:
                    pass
        except asyncio.CancelledError:
            raise

    async def _proactive_tick(self, *, force: bool = False) -> None:
        brain = self._brain()
        if not _as_bool(brain.get("proactiveWatch"), False):
            return
        condition = (self.watch_condition or "").strip()
        if not condition:
            return
        if self.state != "idle" or self.busy:
            return
        interval = max(0.5, float(brain.get("watchIntervalS") or 6))
        now = time.monotonic()
        if not force and (now - self._last_watch_check) < interval:
            return
        self._last_watch_check = now
        try:
            img = await self.screen.preview(320)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.debug("watch preview failed", exc_info=True)
            return
        if condition != self._watch_prev_condition:
            self._watch_prev = None
            self._watch_streak = 0
            self._watch_prev_condition = condition
        prev = self._watch_prev
        if prev is None:
            self._watch_prev = img
            self._watch_streak = 0
            return
        ratio = _image_change_ratio(prev, img)
        self._watch_prev = img
        if ratio > 0.06:
            self._watch_streak += 1
        else:
            self._watch_streak = 0
        single_big = ratio >= 0.40
        if not (self._watch_streak >= 2 or single_big):
            return
        self._watch_streak = 0
        # Only notify if the watcher is still armed and we're still idle.
        if self._current_task is not None and not self._current_task.done():
            return
        await self._watch_notify(condition, img)

    async def _watch_notify(self, condition: str, image: Any) -> None:
        self.set_state("working", "正在检查监控条件…")
        try:
            msg_text = build_watch_user_text(condition)
            jpeg = _image_to_jpeg(image)
            messages = [
                {"role": "system", "content": WATCH_SYSTEM},
                {"role": "user", "content": user_content(msg_text, [jpeg])},
            ]
            try:
                response = await self.llm.complete(messages, max_tokens=300, label="watch")
                raw = response.content or ""
                notify = False
                say = ""
                try:
                    data = parse_json_loose(raw)
                    if isinstance(data, dict):
                        notify = _as_bool(data.get("notify"), False)
                        say = str(data.get("say") or data.get("message") or "").strip()
                except ValueError:
                    notify = False
                if notify:
                    text = say or "监控条件已触发。"
                    self._publish_watch_transcript(text)
                    self._emit_notice(f"监控条件已触发：{condition}")
                    self.watch_condition = ""
                    self._watch_prev = None
                    self._watch_prev_condition = ""
                    self._beep()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                log.info("watch notify failed: %s", exc)
        finally:
            if self.state == "working":
                self.set_state("idle", "")

    def _publish_watch_transcript(self, text: str) -> None:
        self._a_seq += 1
        tid = f"a{self._a_seq}"
        self._emit_transcript(tid, "assistant", text, False)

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
            response = await asyncio.wait_for(
                self.llm.complete(messages, max_tokens=300, label="memory"), timeout=30.0
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            return  # silent failure by design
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


def _env_fake_screen() -> bool:
    from .llm import env_flag

    return env_flag("RESKYDIVE_FAKE_SCREEN")


def _env_dry_run() -> bool:
    from .llm import env_flag

    return env_flag("RESKYDIVE_DRY_RUN")


def _safe_int(value: Any, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


async def _sleep_cancellable(seconds: float) -> None:
    """Sleep in small slices so stop/cancel is responsive."""
    remaining = float(seconds)
    while remaining > 0:
        chunk = min(remaining, 0.1)
        await asyncio.sleep(chunk)
        remaining -= chunk


def _say_partial_from(raw_text: str) -> str:
    """Extract the accumulated ``say`` text from partial model output.

    Completed lines and an in-progress `say "..."` line are both considered; text
    inside the in-progress quote is shown as it streams.
    """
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
        if rest and not rest[0].isspace() and not rest[0] in ('"', "'"):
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
            # For the still-open last line, only show it if it's the final line
            # of raw_text (streaming in progress).
            if closed or idx == len(lines) - 1:
                parts.append(text)
        else:
            if idx != len(lines) - 1:
                parts.append(rest)
    return "\n".join(p for p in parts if p).strip()


def _image_to_jpeg(image: Any) -> bytes:
    import io

    buf = io.BytesIO()
    img = image
    if getattr(img, "mode", "RGB") != "RGB":
        img = img.convert("RGB")
    img.save(buf, format="JPEG", quality=70)
    return buf.getvalue()


def _image_change_ratio(prev: Any, cur: Any) -> float:
    """Fraction of pixels whose luma changed noticeably between two previews."""
    try:
        from PIL import Image

        size = (64, 36)
        a = prev.convert("L").resize(size, Image.Resampling.BILINEAR)
        b = cur.convert("L").resize(size, Image.Resampling.BILINEAR)
        pa = list(a.getdata())
        pb = list(b.getdata())
        n = min(len(pa), len(pb))
        if n == 0:
            return 0.0
        changed = sum(1 for x, y in zip(pa[:n], pb[:n]) if abs(x - y) > 24)
        return changed / float(n)
    except Exception:
        return 0.0
