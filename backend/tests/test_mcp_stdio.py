"""Subprocess tests for the Reskydive MCP stdio server.

A real ``python -m app.mcp_server`` (and ``backend/mcp_server_entry.py``) process
is launched with RESKYDIVE_FAKE_SCREEN=1 and RESKYDIVE_DRY_RUN=1 so no real
screen, mouse, keyboard, clipboard or shell is touched.  Every stdout line must
be a JSON-RPC protocol message; logs must go to stderr.
"""

from __future__ import annotations

import base64
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

from app import VERSION

BACKEND_DIR = Path(__file__).resolve().parents[1]
ENTRY_SCRIPT = BACKEND_DIR / "mcp_server_entry.py"
JPEG_MAGIC = b"\xff\xd8"


def clean_env(tmp: Path, **extra: str) -> dict[str, str]:
    env = os.environ.copy()
    for key in (
        "RESKYDIVE_MCP_ALLOW_ACTIONS",
        "RESKYDIVE_DATA_DIR",
        "RESKYDIVE_FAKE_SCREEN",
        "RESKYDIVE_DRY_RUN",
        "RESKYDIVE_WS_TOKEN",
        "RESKYDIVE_PORT",
        "RESKYDIVE_FAKE_LLM",
        "RESKYDIVE_FAKE_SCRIPT",
    ):
        env.pop(key, None)
    env["RESKYDIVE_FAKE_SCREEN"] = "1"
    env["RESKYDIVE_DRY_RUN"] = "1"
    env["RESKYDIVE_DATA_DIR"] = str(tmp / "data")
    env["LOCALAPPDATA"] = str(tmp / "_localappdata")
    env["APPDATA"] = str(tmp / "_appdata")
    env["USERPROFILE"] = str(tmp / "_home")
    env.update(extra)
    return env


def ndjson(*messages: dict[str, Any] | str) -> str:
    lines = []
    for message in messages:
        lines.append(message if isinstance(message, str) else json.dumps(message, ensure_ascii=False))
    return "\n".join(lines) + "\n"


def run_server(
    stdin_text: str,
    tmp: Path,
    *,
    entry_script: bool = False,
    args: list[str] | None = None,
    cwd: Path | None = None,
    env_extra: dict[str, str] | None = None,
    timeout: float = 120.0,
) -> subprocess.CompletedProcess[bytes]:
    if entry_script:
        command = [sys.executable, str(ENTRY_SCRIPT), *(args or [])]
        run_cwd = cwd if cwd is not None else tmp
    else:
        command = [sys.executable, "-m", "app.mcp_server", *(args or [])]
        run_cwd = cwd if cwd is not None else BACKEND_DIR
    return subprocess.run(
        command,
        input=stdin_text.encode("utf-8"),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        cwd=str(run_cwd),
        env=clean_env(tmp, **(env_extra or {})),
        timeout=timeout,
    )


def parse_stdout(proc: subprocess.CompletedProcess[bytes]) -> list[dict[str, Any]]:
    """Every stdout line must be a JSON-RPC 2.0 message (and nothing else)."""
    assert proc.returncode == 0, proc.stderr.decode("utf-8", errors="replace")
    text = proc.stdout.decode("utf-8")
    lines = [line for line in text.splitlines() if line.strip()]
    messages: list[dict[str, Any]] = []
    for line in lines:
        try:
            payload = json.loads(line)
        except json.JSONDecodeError as exc:  # pragma: no cover - assertion message path
            raise AssertionError(f"stdout carried a non-JSON line: {line!r} ({exc})") from exc
        assert isinstance(payload, dict), payload
        assert payload.get("jsonrpc") == "2.0", payload
        assert ("result" in payload) ^ ("error" in payload), payload
        messages.append(payload)
    return messages


def by_id(messages: list[dict[str, Any]]) -> dict[Any, dict[str, Any]]:
    out: dict[Any, dict[str, Any]] = {}
    for message in messages:
        assert "id" in message and message["id"] is not None, message
        assert message["id"] not in out, f"duplicate response id {message['id']}"
        out[message["id"]] = message
    return out


def tool_payload(reply: dict[str, Any]) -> dict[str, Any]:
    result = reply["result"]
    assert result["content"][0]["type"] == "text", result
    return json.loads(result["content"][0]["text"])


INITIALIZE = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2024-11-05",
        "capabilities": {},
        "clientInfo": {"name": "reskydive-tests", "version": "0.0.0"},
    },
}


def test_module_entry_initialize_list_screenshot_and_default_read_only(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    stdin_text = ndjson(
        INITIALIZE,
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {"name": "reskydive_screenshot", "arguments": {"max_edge": 640}},
        },
        {
            "jsonrpc": "2.0",
            "id": 4,
            "method": "tools/call",
            "params": {"name": "reskydive_action", "arguments": {"action": "click 10 10"}},
        },
        {"jsonrpc": "2.0", "id": 5, "method": "ping"},
        {"jsonrpc": "2.0", "id": 6, "method": "no/such/method"},
    )
    proc = run_server(stdin_text, tmp_path, args=["--data-dir", str(data_dir)])
    messages = parse_stdout(proc)
    replies = by_id(messages)
    # The initialized notification produces no reply: exactly 6 responses for 7 messages.
    assert sorted(replies) == [1, 2, 3, 4, 5, 6]

    init = replies[1]["result"]
    assert init["protocolVersion"] == "2024-11-05"
    assert init["serverInfo"] == {"name": "reskydive-mcp", "version": VERSION}
    assert init["capabilities"] == {"tools": {"listChanged": False}}

    assert [tool["name"] for tool in replies[2]["result"]["tools"]] == [
        "reskydive_screenshot",
        "reskydive_action",
        "reskydive_status",
        "reskydive_history",
    ]

    shot = replies[3]["result"]
    assert shot["isError"] is False
    shot_text = json.loads(shot["content"][0]["text"])
    assert (shot_text["width"], shot_text["height"]) == (640, 360)
    assert (shot_text["screenWidth"], shot_text["screenHeight"]) == (1280, 720)
    assert shot_text["saved"] is False
    image = shot["content"][1]
    assert image["type"] == "image" and image["mimeType"] == "image/jpeg"
    assert base64.b64decode(image["data"]).startswith(JPEG_MAGIC)

    action = replies[4]["result"]
    assert action["isError"] is True
    action_payload = json.loads(action["content"][0]["text"])
    assert action_payload["allowActions"] is False
    assert action_payload["executed"] == []
    assert action_payload["rejected"][0]["verb"] == "click"
    assert "allow-actions" in action_payload["rejected"][0]["reason"]

    assert replies[5]["result"] == {}
    assert replies[6]["error"]["code"] == -32601

    # stdout is pure protocol; startup/log lines went to stderr.
    stderr = proc.stderr.decode("utf-8", errors="replace")
    assert "reskydive-mcp" in stderr and "ready on stdio" in stderr
    assert "allow-actions=False" in stderr
    # Screenshot/action calls do not create or write the data directory.
    assert not data_dir.exists()


def test_cli_allow_actions_uses_dry_run_input_and_status_warns(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    stdin_text = ndjson(
        INITIALIZE,
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "reskydive_status"}},
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {"name": "reskydive_action", "arguments": {"action": "click 100 50"}},
        },
        {
            "jsonrpc": "2.0",
            "id": 4,
            "method": "tools/call",
            "params": {"name": "reskydive_action", "arguments": {"action": 'run_bash "echo should-not-run"'}},
        },
    )
    proc = run_server(stdin_text, tmp_path, args=["--data-dir", str(data_dir), "--allow-actions"])
    replies = by_id(parse_stdout(proc))
    assert sorted(replies) == [1, 2, 3, 4]
    assert "WARNING" in replies[1]["result"]["instructions"]

    status = tool_payload(replies[2])
    assert status["allowActions"] is True
    assert status["dryRun"] is True
    assert status["dataDir"] == str(data_dir.resolve())
    assert "ENABLED" in status["warning"]

    click = replies[3]["result"]
    assert click["isError"] is False
    click_payload = json.loads(click["content"][0]["text"])
    assert click_payload["allowActions"] is True
    assert [item["verb"] for item in click_payload["executed"]] == ["click"]
    assert click_payload["executed"][0]["ok"] is True

    bash = replies[4]["result"]
    assert bash["isError"] is True
    bash_payload = json.loads(bash["content"][0]["text"])
    assert bash_payload["executed"] == []
    assert bash_payload["rejected"][0]["verb"] == "run_bash"
    assert "dry-run" in bash_payload["rejected"][0]["reason"]

    stderr = proc.stderr.decode("utf-8", errors="replace")
    assert "allow-actions is ENABLED" in stderr
    # Action text is echoed only to the client that sent it; it is never logged or executed here.
    assert "should-not-run" not in stderr
    assert "exit_code" not in json.dumps(bash_payload)
    assert not data_dir.exists()


def test_env_opt_in_and_entry_script_from_another_working_directory(tmp_path: Path) -> None:
    stdin_text = ndjson(
        INITIALIZE,
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "reskydive_status"}},
    )
    proc = run_server(
        stdin_text,
        tmp_path,
        entry_script=True,
        cwd=tmp_path,
        env_extra={"RESKYDIVE_MCP_ALLOW_ACTIONS": "1"},
    )
    replies = by_id(parse_stdout(proc))
    assert sorted(replies) == [1, 2]
    assert replies[1]["result"]["protocolVersion"] == "2024-11-05"
    status = tool_payload(replies[2])
    assert status["allowActions"] is True
    assert "ENABLED" in status["warning"]
    # The default data dir is reported (the entry script resolves it from the environment).
    assert status["dataDir"] == str((tmp_path / "data").resolve())


def test_protocol_errors_and_version_fallback_over_stdio(tmp_path: Path) -> None:
    stdin_text = ndjson(
        "{not valid json",
        {"jsonrpc": "2.0", "id": 2, "method": "initialize", "params": {"protocolVersion": "2099-01-01"}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "unknown_tool", "arguments": {}}},
        {
            "jsonrpc": "2.0",
            "id": 4,
            "method": "tools/call",
            "params": {"name": "reskydive_screenshot", "arguments": {"max_edge": "big"}},
        },
        {"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "reskydive_screenshot"}},
        {"jsonrpc": "2.0", "id": 6},
    )
    proc = run_server(stdin_text, tmp_path, entry_script=True)
    messages = parse_stdout(proc)
    # Parse-error response has id null; the rest keep their ids.
    parsed_error = [m for m in messages if m.get("id") is None]
    assert len(parsed_error) == 1
    assert parsed_error[0]["error"]["code"] == -32700
    replies = by_id([m for m in messages if m.get("id") is not None])
    assert sorted(replies) == [2, 3, 4, 5, 6]
    assert replies[2]["result"]["protocolVersion"] == "2024-11-05"
    assert replies[3]["error"]["code"] == -32602
    assert replies[4]["error"]["code"] == -32602
    shot = replies[5]["result"]
    assert shot["isError"] is False
    assert json.loads(shot["content"][0]["text"])["width"] == 1280
    assert replies[6]["error"]["code"] == -32600


def test_history_over_stdio_reads_existing_data_without_modifying_it(tmp_path: Path) -> None:
    from app.history import HistoryStore

    data_dir = tmp_path / "history-data"
    store = HistoryStore(data_dir)
    try:
        session_id = store.create_session("stdio history")
        store.add_message(session_id, "user", "stdio history")
        store.add_message(session_id, "assistant", "recorded")
        store.finish_session(session_id, "done")
    finally:
        store.close()
    before = {str(path.relative_to(data_dir)): path.read_bytes() for path in data_dir.rglob("*") if path.is_file()}
    stdin_text = ndjson(
        INITIALIZE,
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {"name": "reskydive_history", "arguments": {"limit": 5}},
        },
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {"name": "reskydive_history", "arguments": {"id": session_id}},
        },
    )
    proc = run_server(stdin_text, tmp_path, args=["--data-dir", str(data_dir)])
    replies = by_id(parse_stdout(proc))
    listed = tool_payload(replies[2])
    assert listed["count"] == 1
    assert listed["sessions"][0]["id"] == session_id
    detail = tool_payload(replies[3])
    assert detail["found"] is True
    assert [message["role"] for message in detail["messages"]] == ["user", "assistant"]
    assert proc.returncode == 0
    after = {str(path.relative_to(data_dir)): path.read_bytes() for path in data_dir.rglob("*") if path.is_file()}
    assert after == before


def test_help_mentions_safety_flags(tmp_path: Path) -> None:
    proc = run_server("", tmp_path, args=["--help"], timeout=60.0)
    assert proc.returncode == 0
    text = proc.stdout.decode("utf-8", errors="replace")
    assert "--data-dir" in text
    assert "--allow-actions" in text
    assert "RESKYDIVE_MCP_ALLOW_ACTIONS" in text
    # --help is local CLI output, not an MCP session; stderr stays clean.
    assert proc.stderr == b""
