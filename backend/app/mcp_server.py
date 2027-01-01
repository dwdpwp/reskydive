"""Reskydive MCP (Model Context Protocol) stdio server.

Exposes a small, local-only MCP tool surface over newline-delimited JSON-RPC
2.0 on stdin/stdout:

* ``reskydive_screenshot`` - read-only primary-screen capture (JPEG base64 + size)
* ``reskydive_action`` - Reskydive DSL actions; side effects are REFUSED unless
  the server is started with ``--allow-actions`` / ``RESKYDIVE_MCP_ALLOW_ACTIONS=1``
* ``reskydive_status`` - server capabilities and environment summary
* ``reskydive_history`` - read-only view of session history (temp copy)

stdout is reserved for protocol messages; diagnostics go to stderr.  The MCP
client reads every tool result (including screenshots), and MCP has no approval
dialog, so enabling actions is a blanket, explicit opt-in (see ``docs/MCP.md``).

Run with ``python -m app.mcp_server`` (from ``backend/``) or
``python backend/mcp_server_entry.py`` (from anywhere).
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import contextlib
import json
import logging
import os
import platform
import shutil
import sqlite3
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, AsyncIterator, Callable

from . import VERSION
from .actions import DryRunInput, Executor, ParsedAction, is_overlay_action, parse_script
from .config import default_data_dir
from .guard import GuardItem, evaluate, policy_fingerprint
from .history import HistoryStore
from .screen import Frame, ScreenProvider, SyntheticScreen

log = logging.getLogger("reskydive.mcp")

SERVER_NAME = "reskydive-mcp"
SERVER_VERSION = VERSION
DEFAULT_PROTOCOL_VERSION = "2024-11-05"
SUPPORTED_PROTOCOL_VERSIONS = ("2024-11-05",)
MAX_STDIO_LINE_BYTES = 16 * 1024 * 1024
MAX_HISTORY_LIMIT = 200
DEFAULT_HISTORY_LIMIT = 30

# JSON-RPC 2.0 error codes
PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
INTERNAL_ERROR = -32603

# Same classification rules the desktop agent uses before consulting guard.py.
_FAST_TOOL_VERBS = frozenset({"run_bash", "recall_history", "remember", "recall"})
# Executor.execute() does not need a screenshot for these verbs (mirrors its check).
_COORDINATE_FREE_VERBS = frozenset({"open_app", "open_url", "press", "hotkey", "type", "wait", "run_bash"})
# Verbs the Executor (and run_bash) can actually perform.  Overlay/planner text
# verbs are guard-approved in the desktop app but have no executor over MCP.
_EXECUTABLE_VERBS = frozenset(
    {
        "move",
        "click",
        "double_click",
        "right_click",
        "drag",
        "stroke",
        "scroll",
        "type",
        "press",
        "hotkey",
        "wait",
        "open_app",
        "open_url",
        "run_bash",
        "circle",
        "ellipse",
    }
)


# ---------------------------------------------------------------------------
# Tool definitions (MCP 2024-11-05 tools/list shape)
# ---------------------------------------------------------------------------

TOOLS: list[dict[str, Any]] = [
    {
        "name": "reskydive_screenshot",
        "description": (
            "Capture the primary screen as a JPEG image and return it as base64 together with the exact pixel "
            "dimensions. Read-only: nothing is written to disk. The image (and therefore whatever is on screen) "
            "is returned to the MCP client. Coordinates used by reskydive_action refer to the pixel space of the "
            "most recent reskydive_screenshot result."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "max_edge": {
                    "type": "integer",
                    "minimum": 64,
                    "maximum": 4096,
                    "description": "Downscale so the longest edge is at most this many pixels (default 1280).",
                },
                "jpeg_quality": {
                    "type": "integer",
                    "minimum": 20,
                    "maximum": 95,
                    "description": "JPEG quality 20..95 (default 72).",
                },
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "reskydive_action",
        "description": (
            "Execute Reskydive desktop DSL actions, using the same syntax as the desktop agent: "
            "`click X Y [left|right|middle]`, `double_click X Y`, `right_click X Y`, `move X Y`, "
            "`drag X1 Y1 X2 Y2`, `stroke X1 Y1 X2 Y2 ...`, `circle CX CY R`, `ellipse CX CY RX RY`, "
            '`scroll X Y DX DY`, `type "text"`, `press KEY`, `hotkey KEY+KEY`, `open_app "Name"`, '
            '`open_url "https://..."`, `wait MS`, `run_bash "command"`. '
            "SAFETY: by default the server is read-only; only guard-approved harmless actions (e.g. `wait 100`) "
            "are executed, and every side-effecting action (click/type/open/run_bash/...) is rejected. "
            "Side effects require the server to be started with --allow-actions or RESKYDIVE_MCP_ALLOW_ACTIONS=1. "
            "Every action is still classified by app.guard; unknown or denied actions are refused, and a batch "
            "containing any rejected line executes nothing. MCP has no interactive approval dialog: enabling "
            "allow-actions is the explicit authorization for ALL side effects. The whole request is rejected if "
            "any line cannot be parsed."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {
                    "oneOf": [
                        {"type": "string"},
                        {"type": "array", "items": {"type": "string"}},
                    ],
                    "description": "One DSL command line, a newline-separated block, or a list of command lines.",
                }
            },
            "required": ["action"],
            "additionalProperties": False,
        },
    },
    {
        "name": "reskydive_status",
        "description": (
            "Report read-only Reskydive MCP status: version, platform, data directory, screen size, whether "
            "side-effecting actions are enabled, whether input is dry-run, and the available tools."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
    },
    {
        "name": "reskydive_history",
        "description": (
            "Read Reskydive session history from the configured data directory. Without `id`, list recent "
            "finished sessions (newest first, up to `limit`). With `id`, return that session's messages and "
            "actions. Read-only: the database is copied to a temporary directory before HistoryStore reads it, "
            "so the configured data directory is never modified (and is never created if missing)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "limit": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": MAX_HISTORY_LIMIT,
                    "default": DEFAULT_HISTORY_LIMIT,
                    "description": "Maximum number of sessions to list (default 30).",
                },
                "id": {
                    "type": "string",
                    "description": "Session id whose full detail (messages + actions) should be returned.",
                },
            },
            "additionalProperties": False,
        },
    },
]

TOOL_NAMES = tuple(tool["name"] for tool in TOOLS)


# ---------------------------------------------------------------------------
# Errors / helpers
# ---------------------------------------------------------------------------


class RpcError(Exception):
    """A JSON-RPC protocol error (invalid params, unknown tool, ...)."""

    def __init__(self, code: int, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def _env_flag(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in ("1", "true", "yes", "on")


def _valid_id(value: Any) -> bool:
    if value is None:
        return True
    return isinstance(value, (str, int, float)) and not isinstance(value, bool)


def _error(req_id: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}


def _result(req_id: Any, result: dict[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def _text_result(text: str, *, is_error: bool = False) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": text}], "isError": bool(is_error)}


def _json_text_result(payload: dict[str, Any], *, is_error: bool = False) -> dict[str, Any]:
    return _text_result(json.dumps(payload, ensure_ascii=False), is_error=is_error)


def _check_unknown(args: dict[str, Any], allowed: set[str], tool: str) -> None:
    unknown = sorted(set(args) - allowed)
    if unknown:
        raise RpcError(INVALID_PARAMS, f"Unknown argument(s) for {tool}: {', '.join(unknown)}")


def _int_arg(
    args: dict[str, Any],
    key: str,
    *,
    minimum: int | None = None,
    maximum: int | None = None,
    default: int | None = None,
) -> int | None:
    if key not in args:
        return default
    value = args[key]
    if isinstance(value, bool) or not isinstance(value, int):
        raise RpcError(INVALID_PARAMS, f"Argument `{key}` must be an integer")
    if minimum is not None and value < minimum:
        raise RpcError(INVALID_PARAMS, f"Argument `{key}` must be >= {minimum}")
    if maximum is not None and value > maximum:
        raise RpcError(INVALID_PARAMS, f"Argument `{key}` must be <= {maximum}")
    return value


# ---------------------------------------------------------------------------
# Action classification (mirrors app.agent, but stays local and fail-closed)
# ---------------------------------------------------------------------------


def _guard_kind(action: ParsedAction) -> str:
    verb = action.verb
    if verb == "ask":
        return "question"
    if verb in ("say", "done", "noop", "escalate"):
        return "text"
    if verb in _FAST_TOOL_VERBS:
        return "tool"
    if is_overlay_action(action):
        return "overlay"
    return "ui"


def _guard_args(action: ParsedAction) -> dict[str, Any]:
    if action.verb == "run_bash":
        return {"command": str(action.args.get("text") or "").strip()}
    return dict(action.args or {})


def _action_text(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, list) and all(isinstance(item, str) for item in value):
        return "\n".join(value)
    raise RpcError(INVALID_PARAMS, "Argument `action` must be a string or an array of strings")


# ---------------------------------------------------------------------------
# History snapshot (strictly read-only for the configured data directory)
# ---------------------------------------------------------------------------


def _running_session_ids(db_path: Path) -> set[str]:
    """Ids that were in flight when the snapshot was taken.

    ``HistoryStore.__init__`` marks running sessions as stopped (recovery for
    the live app).  In the temporary copy that is harmless, but a read-only
    view must not report an in-flight session as finished, so remember the ids
    first and restore their meaning in the tool output.
    """
    connection = sqlite3.connect(str(db_path), timeout=5.0)
    try:
        rows = connection.execute("SELECT id FROM sessions WHERE status='running'").fetchall()
    finally:
        connection.close()
    return {str(row[0]) for row in rows}


def _read_history_snapshot(data_dir: Path, *, limit: int, session_id: str | None) -> dict[str, Any]:
    db_path = data_dir / "reskydive.db"
    payload: dict[str, Any] = {"type": "history", "dataDir": str(data_dir), "readOnly": True}
    if session_id is None:
        payload.update({"mode": "list", "limit": limit})
    else:
        payload.update({"mode": "detail", "id": session_id})
    if not db_path.is_file():
        if session_id is None:
            payload.update({"sessions": [], "count": 0})
        else:
            payload["found"] = False
        payload["note"] = "No reskydive.db in dataDir; nothing was created or modified."
        return payload
    with tempfile.TemporaryDirectory(prefix="reskydive-mcp-history-") as tmp:
        tmp_dir = Path(tmp)
        for suffix in ("", "-wal", "-shm"):
            source = Path(str(db_path) + suffix)
            if source.is_file():
                shutil.copy2(source, tmp_dir / source.name)
        running_ids = _running_session_ids(tmp_dir / "reskydive.db")
        store = HistoryStore(tmp_dir)
        try:
            if session_id is None:
                # Ask for extra rows so filtering in-flight sessions cannot shrink the page below `limit`.
                sessions = store.list_history(min(MAX_HISTORY_LIMIT, limit + len(running_ids)))
                sessions = [item for item in sessions if item["id"] not in running_ids][:limit]
                payload.update({"sessions": sessions, "count": len(sessions)})
            else:
                detail = store.get_detail(session_id)
                if detail is None:
                    payload["found"] = False
                else:
                    payload["found"] = True
                    payload.update(detail)
                    if session_id in running_ids:
                        payload["session"]["status"] = "running"
        finally:
            store.close()
    payload["note"] = "Read-only snapshot read from a temporary copy; the configured data directory was not modified."
    return payload


# ---------------------------------------------------------------------------
# MCP server
# ---------------------------------------------------------------------------


class MCPServer:
    """Protocol + tool dispatcher.  Dependencies are injectable for tests."""

    def __init__(
        self,
        *,
        data_dir: str | Path | None = None,
        allow_actions: bool | None = None,
        screen: Any = None,
        executor: Executor | None = None,
        input_backend: Any = None,
    ) -> None:
        self._data_dir: Path | None = Path(data_dir).expanduser().resolve() if data_dir else None
        if allow_actions is None:
            allow_actions = _env_flag("RESKYDIVE_MCP_ALLOW_ACTIONS")
        self.allow_actions = bool(allow_actions)
        if screen is not None:
            self.screen = screen
        elif _env_flag("RESKYDIVE_FAKE_SCREEN"):
            self.screen = SyntheticScreen()
        else:
            self.screen = ScreenProvider()
        if executor is not None:
            self._executor = executor
        elif input_backend is not None:
            self._executor = Executor(None, input_backend=input_backend)
        elif _env_flag("RESKYDIVE_DRY_RUN"):
            self._executor = Executor(None, input_backend=DryRunInput())
        else:
            self._executor = Executor(None)
        self._latest_frame: Frame | None = None

    # -- helpers -----------------------------------------------------------

    def _resolve_data_dir(self) -> Path:
        if self._data_dir is not None:
            return self._data_dir
        return default_data_dir()

    async def _capture(self, *, max_edge: int | None = None, jpeg_quality: int | None = None) -> Frame:
        frame = await self.screen.capture(max_edge=max_edge, jpeg_quality=jpeg_quality)
        self._latest_frame = frame
        return frame

    def _instructions(self) -> str:
        text = (
            "Reskydive exposes local desktop screen capture and CLI-style desktop actions over MCP. "
            "It is read-only by default: reskydive_screenshot, reskydive_status and reskydive_history are safe; "
            "reskydive_action only runs guard-approved harmless actions such as `wait`. Side-effecting actions "
            "(click, type, open, run_bash, ...) are rejected unless the server was started with --allow-actions "
            "or RESKYDIVE_MCP_ALLOW_ACTIONS=1. Tool outputs (including screenshots) are returned to the MCP client."
        )
        if self.allow_actions:
            text += (
                " WARNING: allow-actions is ENABLED. Every action still passes app.guard, but approved "
                "side effects run without any interactive approval dialog."
            )
        return text

    # -- tools -------------------------------------------------------------

    async def _tool_screenshot(self, args: dict[str, Any]) -> dict[str, Any]:
        _check_unknown(args, {"max_edge", "jpeg_quality"}, "reskydive_screenshot")
        max_edge = _int_arg(args, "max_edge", minimum=64, maximum=4096)
        quality = _int_arg(args, "jpeg_quality", minimum=20, maximum=95)
        frame = await self._capture(max_edge=max_edge, jpeg_quality=quality)
        payload = {
            "type": "screenshot",
            "width": frame.width,
            "height": frame.height,
            "screenWidth": frame.screen_width,
            "screenHeight": frame.screen_height,
            "mimeType": "image/jpeg",
            "saved": False,
            "note": (
                f"Coordinates for reskydive_action use this image's pixel space: x in [0, {frame.width - 1}], "
                f"y in [0, {frame.height - 1}]."
            ),
        }
        return {
            "content": [
                {"type": "text", "text": json.dumps(payload, ensure_ascii=False)},
                {
                    "type": "image",
                    "data": base64.b64encode(frame.jpeg).decode("ascii"),
                    "mimeType": "image/jpeg",
                },
            ],
            "isError": False,
        }

    async def _tool_action(self, args: dict[str, Any]) -> dict[str, Any]:
        _check_unknown(args, {"action"}, "reskydive_action")
        if "action" not in args:
            raise RpcError(INVALID_PARAMS, "reskydive_action requires `action`")
        text = _action_text(args["action"])
        if not text.strip():
            raise RpcError(INVALID_PARAMS, "Argument `action` must not be empty")

        script = parse_script(text)
        executed: list[dict[str, Any]] = []
        rejected: list[dict[str, Any]] = []
        base: dict[str, Any] = {
            "type": "action",
            "allowActions": self.allow_actions,
            "dryRun": bool(self._executor.dry_run),
            "guardPolicy": policy_fingerprint(),
        }

        if script.skipped:
            rejected.extend(
                {"verb": None, "raw": line, "outcome": "deny", "reason": "unrecognized action line (not parsed)"}
                for line in script.skipped
            )
        if not script.actions and not script.skipped:
            payload = dict(base, executed=[], rejected=[], message="No action lines found; nothing was executed.")
            return _json_text_result(payload, is_error=True)

        # Gate the WHOLE batch before executing anything.
        runnable: list[ParsedAction] = []
        for action in script.actions:
            decision = evaluate(
                [GuardItem(_guard_kind(action), action.verb, _guard_args(action), action.raw)]
            ).decisions[0]
            if decision.denied:
                rejected.append(
                    {
                        "verb": action.verb,
                        "raw": action.raw,
                        "outcome": decision.outcome,
                        "reason": f"denied by guard: {decision.reason}",
                    }
                )
                continue
            if decision.requires_approval and not self.allow_actions:
                rejected.append(
                    {
                        "verb": action.verb,
                        "raw": action.raw,
                        "outcome": decision.outcome,
                        "reason": (
                            f"side effect needs explicit opt-in ({decision.reason}). Start the MCP server with "
                            "--allow-actions or RESKYDIVE_MCP_ALLOW_ACTIONS=1 to permit it."
                        ),
                    }
                )
                continue
            if action.verb not in _EXECUTABLE_VERBS or is_overlay_action(action):
                rejected.append(
                    {
                        "verb": action.verb,
                        "raw": action.raw,
                        "outcome": decision.outcome,
                        "reason": (
                            f"`{action.verb}` is not executable over MCP (overlays, planner/text and memory verbs "
                            "have no MCP executor here)"
                        ),
                    }
                )
                continue
            if action.verb == "run_bash" and self._executor.dry_run:
                rejected.append(
                    {
                        "verb": action.verb,
                        "raw": action.raw,
                        "outcome": decision.outcome,
                        "reason": "run_bash is disabled in dry-run mode (RESKYDIVE_DRY_RUN / DryRunInput)",
                    }
                )
                continue
            runnable.append(action)

        if rejected:
            payload = dict(
                base,
                executed=[],
                rejected=rejected,
                message="Rejected; nothing was executed.",
            )
            return _json_text_result(payload, is_error=True)

        frame: Frame | None = None
        if any(action.verb not in _COORDINATE_FREE_VERBS for action in runnable):
            frame = self._latest_frame
            if frame is None:
                try:
                    frame = await self._capture()
                except Exception as exc:  # noqa: BLE001 - tool error, not protocol error
                    payload = dict(
                        base,
                        executed=[],
                        rejected=[],
                        message=f"Could not capture a screenshot for coordinate mapping: {exc}",
                    )
                    return _json_text_result(payload, is_error=True)

        message = ""
        is_error = False
        for index, action in enumerate(runnable):
            started = time.perf_counter()
            try:
                if action.verb == "run_bash":
                    command = str(action.args.get("text") or "").strip()
                    bash = await self._executor.run_bash(command)
                    ok = bash.exit_code == 0 and not bash.timed_out
                    detail = bash.formatted()
                else:
                    outcome = await self._executor.execute(action, frame=frame)
                    ok = bool(outcome.ok)
                    detail = str(outcome.detail or "")
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - never crash the protocol loop
                log.exception("action %s failed unexpectedly", action.verb)
                ok = False
                detail = f"{action.verb} failed: {exc}"
            elapsed_ms = round((time.perf_counter() - started) * 1000.0, 1)
            executed.append(
                {
                    "verb": action.verb,
                    "raw": action.raw,
                    "ok": ok,
                    "detail": detail,
                    "elapsedMs": elapsed_ms,
                }
            )
            if not ok:
                is_error = True
                remaining = len(runnable) - index - 1
                message = "Stopped after a failed action" + (
                    f"; {remaining} remaining action(s) were not executed." if remaining else "."
                )
                break

        payload = dict(base, executed=executed, rejected=rejected, message=message)
        return _json_text_result(payload, is_error=is_error)

    async def _tool_status(self, args: dict[str, Any]) -> dict[str, Any]:
        _check_unknown(args, set(), "reskydive_status")
        payload: dict[str, Any] = {
            "type": "status",
            "server": SERVER_NAME,
            "version": SERVER_VERSION,
            "protocolVersion": DEFAULT_PROTOCOL_VERSION,
            "platform": sys.platform,
            "platformRelease": platform.release(),
            "python": platform.python_version(),
            "dataDir": str(self._resolve_data_dir()),
            "allowActions": self.allow_actions,
            "dryRun": bool(self._executor.dry_run),
            "tools": list(TOOL_NAMES),
            "guardPolicy": policy_fingerprint(),
        }
        try:
            frame = await self.screen.capture()
            payload["screen"] = {
                "width": frame.width,
                "height": frame.height,
                "screenWidth": frame.screen_width,
                "screenHeight": frame.screen_height,
            }
        except Exception as exc:  # noqa: BLE001 - report status even without a display
            payload["screen"] = None
            payload["screenError"] = str(exc)
        if self.allow_actions:
            payload["warning"] = (
                "allow-actions is ENABLED: MCP clients can trigger real mouse/keyboard/shell side effects, and "
                "MCP has no interactive approval dialog. Side effects still pass app.guard."
            )
        return _json_text_result(payload)

    async def _tool_history(self, args: dict[str, Any]) -> dict[str, Any]:
        _check_unknown(args, {"limit", "id"}, "reskydive_history")
        limit = _int_arg(args, "limit", minimum=1, maximum=MAX_HISTORY_LIMIT, default=DEFAULT_HISTORY_LIMIT)
        session_id_raw = args.get("id")
        session_id: str | None = None
        if session_id_raw is not None:
            if not isinstance(session_id_raw, str):
                raise RpcError(INVALID_PARAMS, "Argument `id` must be a string")
            session_id = session_id_raw.strip()
            if not session_id:
                raise RpcError(INVALID_PARAMS, "Argument `id` must not be empty")
            if len(session_id) > 200:
                raise RpcError(INVALID_PARAMS, "Argument `id` is too long")
        data_dir = self._resolve_data_dir()
        try:
            payload = await asyncio.to_thread(
                _read_history_snapshot, data_dir, limit=int(limit or DEFAULT_HISTORY_LIMIT), session_id=session_id
            )
        except Exception as exc:  # noqa: BLE001 - tool error, not protocol error
            log.exception("history snapshot failed")
            return _json_text_result(
                {"type": "history", "dataDir": str(data_dir), "error": f"Could not read history: {exc}"},
                is_error=True,
            )
        return _json_text_result(payload)

    async def handle_tool_call(self, name: str, arguments: dict[str, Any] | None) -> dict[str, Any]:
        if name not in TOOL_NAMES:
            raise RpcError(INVALID_PARAMS, f"Unknown tool: {name}")
        args = {} if arguments is None else arguments
        if not isinstance(args, dict):
            raise RpcError(INVALID_PARAMS, "Tool `arguments` must be a JSON object")
        try:
            if name == "reskydive_screenshot":
                return await self._tool_screenshot(args)
            if name == "reskydive_action":
                return await self._tool_action(args)
            if name == "reskydive_status":
                return await self._tool_status(args)
            return await self._tool_history(args)
        except RpcError:
            raise
        except Exception as exc:  # noqa: BLE001 - tool failures are results, not protocol errors
            log.exception("tool %s failed", name)
            return _text_result(f"Tool error ({name}): {exc}", is_error=True)

    # -- JSON-RPC dispatch -------------------------------------------------

    async def handle_message(self, msg: Any) -> dict[str, Any] | None:
        if not isinstance(msg, dict):
            return _error(None, INVALID_REQUEST, "Invalid Request: message must be a JSON object")
        has_id = "id" in msg
        req_id = msg.get("id")
        if has_id and not _valid_id(req_id):
            return _error(None, INVALID_REQUEST, "Invalid Request: `id` must be a string, number or null")
        if not has_id:
            req_id = None
        if msg.get("jsonrpc") != "2.0":
            return _error(req_id if has_id else None, INVALID_REQUEST, "Invalid Request: jsonrpc must be '2.0'")
        method = msg.get("method")
        if not isinstance(method, str) or not method:
            return _error(
                req_id if has_id else None, INVALID_REQUEST, "Invalid Request: method must be a non-empty string"
            )

        # Notifications (no id) never get a response, per JSON-RPC/MCP.
        if not has_id:
            return None
        assert isinstance(req_id, (str, int, float, type(None)))

        if method == "notifications/initialized":
            return _result(req_id, {})
        try:
            if method == "initialize":
                return _result(req_id, self._initialize(msg.get("params")))
            if method == "ping":
                return _result(req_id, {})
            if method == "tools/list":
                return _result(req_id, {"tools": TOOLS})
            if method == "tools/call":
                params = msg.get("params")
                if not isinstance(params, dict):
                    raise RpcError(INVALID_PARAMS, "tools/call params must be a JSON object")
                name = params.get("name")
                if not isinstance(name, str) or not name:
                    raise RpcError(INVALID_PARAMS, "tools/call requires a non-empty tool `name`")
                if name not in TOOL_NAMES:
                    raise RpcError(INVALID_PARAMS, f"Unknown tool: {name}")
                result = await self.handle_tool_call(name, params.get("arguments"))
                return _result(req_id, result)
            return _error(req_id, METHOD_NOT_FOUND, f"Method not found: {method}")
        except RpcError as exc:
            return _error(req_id, exc.code, exc.message)
        except Exception as exc:  # noqa: BLE001 - never crash on a bad request
            log.exception("unhandled error while handling %s", method)
            return _error(req_id, INTERNAL_ERROR, f"Internal error: {exc}")

    def _initialize(self, params: Any) -> dict[str, Any]:
        if params is None:
            params = {}
        if not isinstance(params, dict):
            raise RpcError(INVALID_PARAMS, "initialize params must be a JSON object")
        requested = params.get("protocolVersion")
        if requested is not None and not isinstance(requested, str):
            raise RpcError(INVALID_PARAMS, "protocolVersion must be a string")
        version = requested if requested in SUPPORTED_PROTOCOL_VERSIONS else DEFAULT_PROTOCOL_VERSION
        return {
            "protocolVersion": version,
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
            "instructions": self._instructions(),
        }


# ---------------------------------------------------------------------------
# stdio transport
# ---------------------------------------------------------------------------


def _make_writer(stdout: Any) -> Callable[[dict[str, Any]], None]:
    """Write one JSON object per line as UTF-8 bytes (no CRLF translation)."""

    buffer = getattr(stdout, "buffer", None)

    def _write(payload: dict[str, Any]) -> None:
        data = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
        if buffer is not None:
            buffer.write(data)
            buffer.flush()
        else:
            stdout.write(data.decode("utf-8"))
            stdout.flush()

    return _write


@contextlib.contextmanager
def _stdout_guard() -> Any:
    """Send stray stdout writes from tool code to stderr so the protocol stays clean."""
    real_stdout = sys.stdout
    if sys.stderr is None:
        yield
        return
    sys.stdout = sys.stderr
    try:
        yield
    finally:
        sys.stdout = real_stdout


async def handle_raw_line(server: MCPServer, raw: bytes, write: Callable[[dict[str, Any]], None]) -> None:
    line = raw.decode("utf-8", errors="replace").strip()
    if not line:
        return
    try:
        msg = json.loads(line)
    except json.JSONDecodeError as exc:
        write(_error(None, PARSE_ERROR, f"Parse error: {exc}"))
        return
    try:
        with _stdout_guard():
            reply = await server.handle_message(msg)
    except Exception as exc:  # noqa: BLE001 - transport must not die on one message
        log.exception("unhandled error while processing message")
        msg_id = msg.get("id") if isinstance(msg, dict) and _valid_id(msg.get("id")) else None
        reply = _error(msg_id, INTERNAL_ERROR, f"Internal error: {exc}")
    if reply is not None:
        write(reply)


async def _iter_stdin_lines(stdin: Any) -> AsyncIterator[bytes]:
    buffer = getattr(stdin, "buffer", None)
    while True:
        if buffer is not None:
            raw = await asyncio.to_thread(buffer.readline, MAX_STDIO_LINE_BYTES)
        else:
            text = await asyncio.to_thread(stdin.readline, MAX_STDIO_LINE_BYTES)
            raw = text.encode("utf-8") if isinstance(text, str) else text
        if not raw:
            break
        yield raw


async def serve_stdio(server: MCPServer, *, stdin: Any = None, stdout: Any = None) -> None:
    """Serve newline-delimited JSON-RPC until stdin reaches EOF."""
    stdin = sys.stdin if stdin is None else stdin
    stdout = sys.stdout if stdout is None else stdout
    write = _make_writer(stdout)
    async for raw in _iter_stdin_lines(stdin):
        await handle_raw_line(server, raw, write)


# ---------------------------------------------------------------------------
# CLI entry point
# ---------------------------------------------------------------------------


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="reskydive-mcp",
        description=(
            "Reskydive MCP stdio server. Newline-delimited JSON-RPC 2.0 on stdin/stdout; "
            "stdout carries protocol messages only, logs go to stderr. Read-only unless --allow-actions."
        ),
    )
    parser.add_argument(
        "--data-dir",
        default=None,
        help="Reskydive data directory containing reskydive.db (used only by reskydive_history; read-only).",
    )
    parser.add_argument(
        "--allow-actions",
        action="store_true",
        help=(
            "Enable side-effecting desktop actions (click/type/open/run_bash/...). DANGEROUS: MCP has no "
            "approval dialog, so this is blanket authorization. Default read-only. Env: RESKYDIVE_MCP_ALLOW_ACTIONS=1."
        ),
    )
    return parser


def _configure_stdio() -> None:
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:
            continue
        try:
            reconfigure(encoding="utf-8", errors="replace")
        except Exception:  # noqa: BLE001 - best effort only
            pass


def _configure_logging() -> None:
    root = logging.getLogger()
    if not root.handlers:
        logging.basicConfig(
            stream=sys.stderr,
            level=logging.INFO,
            format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        )


def main(argv: list[str] | None = None) -> int:
    args = build_arg_parser().parse_args(argv)
    _configure_stdio()
    _configure_logging()
    allow_actions = bool(args.allow_actions) or _env_flag("RESKYDIVE_MCP_ALLOW_ACTIONS")
    server = MCPServer(data_dir=args.data_dir, allow_actions=allow_actions)
    log.info("reskydive-mcp %s ready on stdio (allow-actions=%s)", SERVER_VERSION, allow_actions)
    if allow_actions:
        log.warning(
            "allow-actions is ENABLED: MCP clients can trigger real mouse/keyboard/shell side effects. "
            "MCP cannot show an approval dialog; app.guard still denies unknown actions."
        )
    try:
        asyncio.run(serve_stdio(server))
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
