"""In-process tests for the Reskydive MCP stdio server (protocol + tools).

The server is built with SyntheticScreen + DryRunInput, so these tests never
capture the real screen, touch the real mouse/keyboard/clipboard or run a shell.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import io
import json
import sys
from pathlib import Path
from typing import Any

from app import VERSION
from app.actions import DryRunInput, Executor
from app.guard import policy_fingerprint
from app.history import HistoryStore
from app.mcp_server import (
    DEFAULT_PROTOCOL_VERSION,
    INVALID_PARAMS,
    INVALID_REQUEST,
    METHOD_NOT_FOUND,
    PARSE_ERROR,
    TOOL_NAMES,
    MCPServer,
    handle_raw_line,
)
from app.screen import SyntheticScreen

BACKEND_DIR = Path(__file__).resolve().parents[1]
JPEG_MAGIC = b"\xff\xd8"


def make_server(
    data_dir: Path,
    *,
    allow_actions: bool = False,
    screen: SyntheticScreen | None = None,
    backend: DryRunInput | None = None,
) -> tuple[MCPServer, SyntheticScreen, DryRunInput]:
    screen = screen if screen is not None else SyntheticScreen()
    backend = backend if backend is not None else DryRunInput()
    server = MCPServer(
        data_dir=data_dir,
        allow_actions=allow_actions,
        screen=screen,
        executor=Executor(None, input_backend=backend),
    )
    return server, screen, backend


def request(server: MCPServer, method: str, params: Any = None, req_id: Any = 1) -> dict[str, Any] | None:
    msg: dict[str, Any] = {"jsonrpc": "2.0", "id": req_id, "method": method}
    if params is not None:
        msg["params"] = params
    return asyncio.run(server.handle_message(msg))


def tool_call(server: MCPServer, name: str, arguments: dict[str, Any] | None = None, req_id: Any = 1) -> dict[str, Any]:
    reply = request(server, "tools/call", {"name": name, "arguments": arguments or {}}, req_id)
    assert reply is not None and "result" in reply, reply
    return reply["result"]


def tool_payload(result: dict[str, Any]) -> dict[str, Any]:
    assert result["content"][0]["type"] == "text"
    return json.loads(result["content"][0]["text"])


def error_of(reply: dict[str, Any] | None, code: int) -> dict[str, Any]:
    assert reply is not None and "error" in reply, reply
    assert reply["jsonrpc"] == "2.0"
    assert reply["error"]["code"] == code
    assert isinstance(reply["error"]["message"], str) and reply["error"]["message"]
    return reply


# ---------------------------------------------------------------------------
# Handshake / discovery
# ---------------------------------------------------------------------------


def test_initialize_protocol_version_and_capabilities(tmp_path: Path) -> None:
    server, _, _ = make_server(tmp_path / "data")
    for requested in ("2024-11-05", "2099-01-01"):
        reply = request(
            server, "initialize", {"protocolVersion": requested, "capabilities": {}, "clientInfo": {"name": "t"}}
        )
        assert reply is not None and "result" in reply, reply
        result = reply["result"]
        assert result["protocolVersion"] == DEFAULT_PROTOCOL_VERSION
        assert result["capabilities"] == {"tools": {"listChanged": False}}
        assert result["serverInfo"] == {"name": "reskydive-mcp", "version": VERSION}
        assert "read-only" in result["instructions"]
    # Missing protocolVersion falls back to the 2024-11-05 baseline.
    reply = request(server, "initialize", {})
    assert reply is not None and reply["result"]["protocolVersion"] == "2024-11-05"
    # The version must be a string when supplied.
    error_of(request(server, "initialize", {"protocolVersion": 2024}), INVALID_PARAMS)


def test_initialized_notification_has_no_response_and_ping_works(tmp_path: Path) -> None:
    server, _, _ = make_server(tmp_path / "data")
    note = asyncio.run(server.handle_message({"jsonrpc": "2.0", "method": "notifications/initialized"}))
    assert note is None
    assert asyncio.run(server.handle_message({"jsonrpc": "2.0", "method": "notifications/cancelled"})) is None
    assert asyncio.run(server.handle_message({"jsonrpc": "2.0", "method": "no/such/notification"})) is None
    reply = request(server, "ping", req_id="ping-1")
    assert reply == {"jsonrpc": "2.0", "id": "ping-1", "result": {}}
    # A misbehaving client that gives the initialized notification an id still gets a reply.
    silly = request(server, "notifications/initialized")
    assert silly == {"jsonrpc": "2.0", "id": 1, "result": {}}


def test_tools_list_exposes_the_documented_tools(tmp_path: Path) -> None:
    server, _, _ = make_server(tmp_path / "data")
    reply = request(server, "tools/list")
    assert reply is not None
    tools = reply["result"]["tools"]
    assert [tool["name"] for tool in tools] == list(TOOL_NAMES)
    assert set(tool["name"] for tool in tools) == {
        "reskydive_screenshot",
        "reskydive_action",
        "reskydive_status",
        "reskydive_history",
    }
    by_name = {tool["name"]: tool for tool in tools}
    for tool in tools:
        assert tool["description"].strip()
        assert tool["inputSchema"]["type"] == "object"
    assert by_name["reskydive_action"]["inputSchema"]["required"] == ["action"]
    assert "allow-actions" in by_name["reskydive_action"]["description"]
    assert "read-only" in by_name["reskydive_screenshot"]["description"].lower()
    # Blueprint objects are shared across requests; a mutating client must not poison later lists.
    assert request(server, "tools/list") == reply
    assert tools[0]["inputSchema"]["additionalProperties"] is False


# ---------------------------------------------------------------------------
# reskydive_screenshot / reskydive_status
# ---------------------------------------------------------------------------


def test_screenshot_returns_jpeg_and_dimensions_without_writing_data(tmp_path: Path) -> None:
    data_dir = tmp_path / "never-created"
    screen = SyntheticScreen(width=1280, height=720)
    server, screen, _ = make_server(data_dir, screen=screen)

    result = tool_call(server, "reskydive_screenshot")
    assert result["isError"] is False
    payload = tool_payload(result)
    assert payload["type"] == "screenshot"
    assert (payload["width"], payload["height"]) == (1280, 720)
    assert (payload["screenWidth"], payload["screenHeight"]) == (1280, 720)
    assert payload["saved"] is False
    assert payload["mimeType"] == "image/jpeg"
    image_part = result["content"][1]
    assert image_part["type"] == "image"
    assert image_part["mimeType"] == "image/jpeg"
    raw = base64.b64decode(image_part["data"])
    assert raw.startswith(JPEG_MAGIC)
    assert len(raw) > 100
    assert screen.capture_count == 1

    # Downscale options map to the synthetic frame.
    result = tool_call(server, "reskydive_screenshot", {"max_edge": 640, "jpeg_quality": 50})
    payload = tool_payload(result)
    assert (payload["width"], payload["height"]) == (640, 360)
    assert (payload["screenWidth"], payload["screenHeight"]) == (1280, 720)
    assert screen.capture_count == 2

    # Nothing was written to (or created in) the data directory.
    assert not data_dir.exists()


def test_screenshot_failure_is_a_tool_error_not_a_crash(tmp_path: Path) -> None:
    screen = SyntheticScreen()
    screen.fail_capture = True
    server, _, _ = make_server(tmp_path / "data", screen=screen)
    result = tool_call(server, "reskydive_screenshot")
    assert result["isError"] is True
    assert "synthetic capture failure" in result["content"][0]["text"]


def test_status_reports_environment_and_read_only_default(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    screen = SyntheticScreen(width=1024, height=768)
    server, screen, _ = make_server(data_dir, screen=screen, allow_actions=False)
    payload = tool_payload(tool_call(server, "reskydive_status"))
    assert payload["type"] == "status"
    assert payload["version"] == VERSION
    assert payload["server"] == "reskydive-mcp"
    assert payload["protocolVersion"] == DEFAULT_PROTOCOL_VERSION
    assert payload["platform"] == sys.platform
    assert payload["dataDir"] == str(data_dir.resolve())
    assert payload["allowActions"] is False
    assert payload["dryRun"] is True
    assert payload["tools"] == list(TOOL_NAMES)
    assert payload["guardPolicy"] == policy_fingerprint()
    assert payload["screen"] == {"width": 1024, "height": 768, "screenWidth": 1024, "screenHeight": 768}
    assert "warning" not in payload
    assert not data_dir.exists()
    assert screen.capture_count == 1

    allowed, _, _ = make_server(tmp_path / "data2", allow_actions=True)
    allowed_payload = tool_payload(tool_call(allowed, "reskydive_status"))
    assert allowed_payload["allowActions"] is True
    assert "ENABLED" in allowed_payload["warning"]
    assert "WARNING" in request(allowed, "initialize", {})["result"]["instructions"]


def test_status_handles_capture_failure(tmp_path: Path) -> None:
    screen = SyntheticScreen()
    screen.fail_capture = True
    server, _, _ = make_server(tmp_path / "data", screen=screen)
    result = tool_call(server, "reskydive_status")
    assert result["isError"] is False
    payload = tool_payload(result)
    assert payload["screen"] is None
    assert "synthetic capture failure" in payload["screenError"]


# ---------------------------------------------------------------------------
# reskydive_action: default read-only gates
# ---------------------------------------------------------------------------


def test_action_default_is_read_only_and_rejects_side_effects(tmp_path: Path) -> None:
    server, screen, backend = make_server(tmp_path / "data", allow_actions=False)
    for action_line, verb in (
        ("click 100 100", "click"),
        ('type "hello"', "type"),
        ('open_url "https://example.com"', "open_url"),
        ('run_bash "echo hi"', "run_bash"),
        ("hotkey ctrl+a", "hotkey"),
    ):
        result = tool_call(server, "reskydive_action", {"action": action_line})
        assert result["isError"] is True, action_line
        payload = tool_payload(result)
        assert payload["allowActions"] is False
        assert payload["executed"] == []
        assert payload["rejected"][0]["verb"] == verb
        assert payload["rejected"][0]["outcome"] == "approval"
        assert "allow-actions" in payload["rejected"][0]["reason"]
        assert "nothing was executed" in payload["message"]
    # The gate runs before any input or screenshot is touched.
    assert backend.calls == []
    assert screen.capture_count == 0


def test_action_read_only_still_allows_wait(tmp_path: Path) -> None:
    server, screen, backend = make_server(tmp_path / "data", allow_actions=False)
    result = tool_call(server, "reskydive_action", {"action": ["wait 5"]})
    assert result["isError"] is False
    payload = tool_payload(result)
    assert payload["rejected"] == []
    assert payload["executed"][0]["verb"] == "wait"
    assert payload["executed"][0]["ok"] is True
    assert "5" in payload["executed"][0]["detail"]
    # wait is coordinate-free, so no screenshot is captured in read-only mode.
    assert screen.capture_count == 0
    assert backend.calls == []


def test_action_rejects_mixed_batch_atomically(tmp_path: Path) -> None:
    server, _, backend = make_server(tmp_path / "data", allow_actions=False)
    result = tool_call(server, "reskydive_action", {"action": 'wait 1\nclick 5 5\nsay "hi"'})
    assert result["isError"] is True
    payload = tool_payload(result)
    assert payload["executed"] == []
    rejected = {item["verb"] for item in payload["rejected"]}
    assert rejected == {"click", "say"}
    assert backend.calls == []


def test_action_rejects_unparsed_and_non_executable_lines(tmp_path: Path) -> None:
    server, _, _ = make_server(tmp_path / "data", allow_actions=False)
    result = tool_call(server, "reskydive_action", {"action": "frobnicate now\nwait 1"})
    assert result["isError"] is True
    payload = tool_payload(result)
    assert payload["executed"] == []
    assert payload["rejected"][0]["verb"] is None
    assert "unrecognized" in payload["rejected"][0]["reason"]

    # Guard-approved overlay/planner verbs have no executor over MCP, even with allow-actions.
    allowed, _, _ = make_server(tmp_path / "data2", allow_actions=True)
    for action_line, verb in (
        ("pen 10 10 100 100", "pen"),
        ('say "hello"', "say"),
        ('recall_history "x"', "recall_history"),
        ("circle 100 100 20 color=sky", "circle"),
    ):
        result = tool_call(allowed, "reskydive_action", {"action": action_line})
        assert result["isError"] is True, action_line
        payload = tool_payload(result)
        assert payload["executed"] == []
        assert payload["rejected"][0]["verb"] == verb
        assert "not executable" in payload["rejected"][0]["reason"]


def test_action_requires_an_action_string(tmp_path: Path) -> None:
    server, _, _ = make_server(tmp_path / "data")
    for params in ({}, {"action": ""}, {"action": "   "}, {"action": 5}, {"action": ["wait 1", 7]}, {"action": []}):
        reply = request(server, "tools/call", {"name": "reskydive_action", "arguments": params})
        error_of(reply, INVALID_PARAMS)
    error_of(
        request(server, "tools/call", {"name": "reskydive_action", "arguments": {"action": "wait 1", "extra": 1}}),
        INVALID_PARAMS,
    )


# ---------------------------------------------------------------------------
# reskydive_action: allow-actions + DryRunInput
# ---------------------------------------------------------------------------


def test_action_allow_actions_runs_through_dry_run_input(tmp_path: Path) -> None:
    server, screen, backend = make_server(tmp_path / "data", allow_actions=True)
    result = tool_call(server, "reskydive_action", {"action": 'click 100 50\nwait 1\ntype "hello"'.splitlines()})
    assert result["isError"] is False
    payload = tool_payload(result)
    assert payload["allowActions"] is True
    assert payload["dryRun"] is True
    assert payload["rejected"] == []
    assert [item["verb"] for item in payload["executed"]] == ["click", "wait", "type"]
    assert all(item["ok"] for item in payload["executed"])
    assert backend.calls == [("click", 100, 50, "left"), ("type", "hello")]
    # Coordinate action captured one fresh synthetic frame.
    assert screen.capture_count == 1


def test_action_coordinates_follow_latest_screenshot_frame(tmp_path: Path) -> None:
    server, screen, backend = make_server(tmp_path / "data", allow_actions=True)
    shot = tool_call(server, "reskydive_screenshot", {"max_edge": 640})
    assert tool_payload(shot)["width"] == 640
    assert screen.capture_count == 1

    result = tool_call(server, "reskydive_action", {"action": "click 100 50"})
    assert result["isError"] is False
    # 640x360 frame over a 1280x720 screen: frame (100, 50) -> screen (200, 100).
    assert backend.calls == [("click", 200, 100, "left")]
    # The coordinate space was not silently re-captured at full size.
    assert screen.capture_count == 1

    # A later action keeps using the same coordinate space until a new screenshot is requested.
    tool_call(server, "reskydive_action", {"action": "move 0 0"})
    assert backend.calls[-1] == ("move", 0, 0)
    assert screen.capture_count == 1


def test_action_stops_after_a_failed_action(tmp_path: Path) -> None:
    server, _, backend = make_server(tmp_path / "data", allow_actions=True)
    result = tool_call(server, "reskydive_action", {"action": "click 99999 99999\nclick 10 10"})
    assert result["isError"] is True
    payload = tool_payload(result)
    assert len(payload["executed"]) == 1
    assert payload["executed"][0]["ok"] is False
    assert "remaining" in payload["message"]
    assert backend.calls == []


def test_action_run_bash_is_refused_in_dry_run_mode(tmp_path: Path) -> None:
    server, _, backend = make_server(tmp_path / "data", allow_actions=True)
    result = tool_call(server, "reskydive_action", {"action": 'run_bash "echo should-not-run"'})
    assert result["isError"] is True
    payload = tool_payload(result)
    assert payload["executed"] == []
    assert payload["rejected"][0]["verb"] == "run_bash"
    assert "dry-run" in payload["rejected"][0]["reason"]
    assert backend.calls == []


def test_action_cli_flag_and_env_are_both_opt_in(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("RESKYDIVE_MCP_ALLOW_ACTIONS", "1")
    from_env = MCPServer(data_dir=tmp_path / "a", screen=SyntheticScreen(), input_backend=DryRunInput())
    assert from_env.allow_actions is True
    explicit_off = MCPServer(
        data_dir=tmp_path / "b", allow_actions=False, screen=SyntheticScreen(), input_backend=DryRunInput()
    )
    assert explicit_off.allow_actions is False


def test_fake_screen_and_dry_run_env_are_honored(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("RESKYDIVE_MCP_ALLOW_ACTIONS", raising=False)
    monkeypatch.setenv("RESKYDIVE_FAKE_SCREEN", "1")
    monkeypatch.setenv("RESKYDIVE_DRY_RUN", "1")
    server = MCPServer(data_dir=tmp_path / "data")
    assert isinstance(server.screen, SyntheticScreen)
    assert server._executor.dry_run is True
    assert server.allow_actions is False
    server2 = MCPServer(
        data_dir=tmp_path / "data2", allow_actions=True, screen=SyntheticScreen(), input_backend=DryRunInput()
    )
    result = tool_call(server2, "reskydive_action", {"action": 'run_bash "echo hi"'})
    payload = tool_payload(result)
    assert payload["dryRun"] is True
    assert "dry-run" in payload["rejected"][0]["reason"]


# ---------------------------------------------------------------------------
# reskydive_history: strictly read-only snapshot
# ---------------------------------------------------------------------------


def _seed_history(data_dir: Path) -> tuple[str, str]:
    store = HistoryStore(data_dir)
    try:
        done = store.create_session("hello history")
        store.add_message(done, "user", "hello history")
        store.add_message(done, "assistant", "all done")
        store.add_action(done, 'say "hi"', "done", "ok")
        store.finish_session(done, "done")
        running = store.create_session("still running")
        return done, running
    finally:
        store.close()


def _dir_snapshot(data_dir: Path) -> dict[str, bytes]:
    return {
        str(path.relative_to(data_dir)).replace("\\", "/"): path.read_bytes()
        for path in sorted(data_dir.rglob("*"))
        if path.is_file()
    }


def test_history_list_and_detail_are_read_only(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    done, running = _seed_history(data_dir)
    before = _dir_snapshot(data_dir)
    server, _, _ = make_server(data_dir, allow_actions=False)

    listed = tool_call(server, "reskydive_history", {"limit": 10})
    assert listed["isError"] is False
    payload = tool_payload(listed)
    assert payload["type"] == "history"
    assert payload["mode"] == "list"
    assert payload["readOnly"] is True
    assert payload["dataDir"] == str(data_dir.resolve())
    assert payload["count"] == 1
    assert [item["id"] for item in payload["sessions"]] == [done]
    assert payload["sessions"][0]["title"] == "hello history"
    assert running not in [item["id"] for item in payload["sessions"]]

    detail = tool_call(server, "reskydive_history", {"id": done})
    assert detail["isError"] is False
    payload = tool_payload(detail)
    assert payload["mode"] == "detail"
    assert payload["found"] is True
    assert payload["session"]["id"] == done
    assert [(m["role"], m["text"]) for m in payload["messages"]] == [
        ("user", "hello history"),
        ("assistant", "all done"),
    ]
    assert payload["actions"][0]["command"] == 'say "hi"'
    assert payload["actions"][0]["status"] == "done"

    missing = tool_call(server, "reskydive_history", {"id": "no-such-session"})
    assert missing["isError"] is False
    assert tool_payload(missing)["found"] is False

    # An in-flight session is not listed as finished, but its detail keeps status "running".
    running_detail = tool_call(server, "reskydive_history", {"id": running})
    running_payload = tool_payload(running_detail)
    assert running_payload["found"] is True
    assert running_payload["session"]["status"] == "running"

    # The original data directory is byte-for-byte unchanged, including WAL state.
    assert _dir_snapshot(data_dir) == before


def test_history_missing_data_dir_is_not_created(tmp_path: Path) -> None:
    data_dir = tmp_path / "missing-data"
    server, _, _ = make_server(data_dir)
    result = tool_call(server, "reskydive_history")
    assert result["isError"] is False
    payload = tool_payload(result)
    assert payload["sessions"] == []
    assert payload["count"] == 0
    assert "found" not in payload
    assert not data_dir.exists()

    # An existing directory without reskydive.db is also left untouched.
    plain = tmp_path / "plain"
    plain.mkdir()
    (plain / "config.json").write_text("{}", encoding="utf-8")
    before = _dir_snapshot(plain)
    server2, _, _ = make_server(plain)
    payload = tool_payload(tool_call(server2, "reskydive_history", {"id": "x"}))
    assert payload["found"] is False
    assert _dir_snapshot(plain) == before


def test_history_argument_validation(tmp_path: Path) -> None:
    server, _, _ = make_server(tmp_path / "data")
    for params in (
        {"limit": 0},
        {"limit": 201},
        {"limit": "5"},
        {"limit": True},
        {"id": 3},
        {"id": ""},
        {"id": "   "},
        {"id": "x" * 201},
        {"unknown": 1},
    ):
        error_of(request(server, "tools/call", {"name": "reskydive_history", "arguments": params}), INVALID_PARAMS)


# ---------------------------------------------------------------------------
# JSON-RPC errors, stdout purity
# ---------------------------------------------------------------------------


def test_unknown_method_and_invalid_params(tmp_path: Path) -> None:
    server, _, _ = make_server(tmp_path / "data")
    error_of(request(server, "no/such", req_id="abc"), METHOD_NOT_FOUND)
    assert request(server, "no/such", req_id="abc")["id"] == "abc"

    error_of(request(server, "tools/call", {"arguments": {}}), INVALID_PARAMS)
    error_of(request(server, "tools/call", {"name": "nope", "arguments": {}}), INVALID_PARAMS)
    error_of(request(server, "tools/call", []), INVALID_PARAMS)
    error_of(request(server, "tools/call", {"name": "reskydive_status", "arguments": "x"}), INVALID_PARAMS)
    error_of(
        request(server, "tools/call", {"name": "reskydive_screenshot", "arguments": {"max_edge": "big"}}),
        INVALID_PARAMS,
    )
    error_of(
        request(server, "tools/call", {"name": "reskydive_screenshot", "arguments": {"max_edge": 10}}), INVALID_PARAMS
    )
    error_of(
        request(server, "tools/call", {"name": "reskydive_screenshot", "arguments": {"jpeg_quality": 101}}),
        INVALID_PARAMS,
    )
    error_of(
        request(server, "tools/call", {"name": "reskydive_screenshot", "arguments": {"save_path": "x"}}), INVALID_PARAMS
    )
    error_of(request(server, "tools/call", {"name": "reskydive_status", "arguments": {"verbose": 1}}), INVALID_PARAMS)
    # Invalid params must not leak into tool output or execute anything.
    assert server._latest_frame is None


def test_invalid_requests_and_parse_errors(tmp_path: Path) -> None:
    server, _, _ = make_server(tmp_path / "data")
    error_of(asyncio.run(server.handle_message("not an object")), INVALID_REQUEST)
    error_of(asyncio.run(server.handle_message(["batch", "not-supported"])), INVALID_REQUEST)
    error_of(asyncio.run(server.handle_message({"id": 1, "method": "ping"})), INVALID_REQUEST)
    error_of(asyncio.run(server.handle_message({"jsonrpc": "1.0", "id": 1, "method": "ping"})), INVALID_REQUEST)
    error_of(asyncio.run(server.handle_message({"jsonrpc": "2.0", "id": 1})), INVALID_REQUEST)
    error_of(asyncio.run(server.handle_message({"jsonrpc": "2.0", "id": 1, "method": 7})), INVALID_REQUEST)
    bad_id = asyncio.run(server.handle_message({"jsonrpc": "2.0", "id": [1], "method": "ping"}))
    error_of(bad_id, INVALID_REQUEST)
    assert bad_id["id"] is None

    lines: list[dict[str, Any]] = []
    asyncio.run(handle_raw_line(server, b"{not valid json\n", lines.append))
    assert len(lines) == 1
    assert lines[0]["jsonrpc"] == "2.0" and lines[0]["id"] is None
    error_of(lines[0], PARSE_ERROR)

    lines = []
    asyncio.run(handle_raw_line(server, b'{"jsonrpc":"2.0","id":7,"method":"ping"}\n', lines.append))
    assert lines == [{"jsonrpc": "2.0", "id": 7, "result": {}}]


class _NoisyScreen(SyntheticScreen):
    async def capture(self, *, max_edge: int | None = None, jpeg_quality: int | None = None):
        print("noisy tool output that must not reach stdout")
        return await super().capture(max_edge=max_edge, jpeg_quality=jpeg_quality)


def test_stdout_guard_redirects_stray_prints_to_stderr(tmp_path: Path) -> None:
    server = MCPServer(
        data_dir=tmp_path / "data",
        allow_actions=False,
        screen=_NoisyScreen(),
        executor=Executor(None, input_backend=DryRunInput()),
    )
    out, err = io.StringIO(), io.StringIO()
    written: list[dict[str, Any]] = []
    raw = b'{"jsonrpc":"2.0","id":3,"method":"tools/call","params":{"name":"reskydive_status","arguments":{}}}\n'
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        asyncio.run(handle_raw_line(server, raw, written.append))
    assert out.getvalue() == ""
    assert "noisy tool output that must not reach stdout" in err.getvalue()
    assert written and written[0]["id"] == 3
    assert written[0]["result"]["isError"] is False


def test_serve_stdio_end_to_end_with_stringio_stdin(tmp_path: Path, monkeypatch) -> None:
    from app.mcp_server import serve_stdio

    server, _, _ = make_server(tmp_path / "data")
    stdin = io.StringIO(
        "\n".join(
            json.dumps(msg, ensure_ascii=False)
            for msg in (
                {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}},
                {"jsonrpc": "2.0", "method": "notifications/initialized"},
                {"jsonrpc": "2.0", "id": 2, "method": "ping"},
            )
        )
        + "\n"
    )
    stdout = io.StringIO()
    asyncio.run(serve_stdio(server, stdin=stdin, stdout=stdout))
    replies = [json.loads(line) for line in stdout.getvalue().splitlines()]
    assert [reply["id"] for reply in replies] == [1, 2]
    assert replies[0]["result"]["protocolVersion"] == DEFAULT_PROTOCOL_VERSION
    assert replies[1]["result"] == {}
