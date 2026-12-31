"""Shared helpers for the multi-protocol LLM client tests.

The tests never touch the external network: protocol tests run against a
local scripted HTTP server bound to 127.0.0.1, and pure unit tests never open
a socket at all.
"""

from __future__ import annotations

import asyncio
import json
import socket
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))


@pytest.fixture(autouse=True)
def clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Ensure ambient fake-mode variables never leak between tests."""
    for name in ("RESKYDIVE_FAKE_LLM", "RESKYDIVE_FAKE_SCRIPT"):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture(autouse=True)
def fast_retry(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make retry backoff instant for tests."""
    from app import llm as llm_mod

    monkeypatch.setattr(llm_mod.LLMClient, "RETRY_DELAY_S", 0)


@pytest.fixture()
def server() -> Any:
    srv = ScriptedServer()
    try:
        yield srv
    finally:
        srv.close()


def make_config(
    base_url: str = "",
    model: str = "test-model",
    api_key: str = "sk-test-key",
    *,
    protocol: str = "auto",
    provider: str = "custom",
    timeout_s: float = 10.0,
    **overrides: Any,
) -> dict[str, Any]:
    """Build a config dict shaped like ``ConfigStore.get()``."""
    llm: dict[str, Any] = {
        "provider": provider,
        "protocol": protocol,
        "baseUrl": base_url,
        "model": model,
        "apiKey": api_key,
        "timeoutS": timeout_s,
        "maxTokensFast": 768,
        "maxTokensSlow": 4096,
        "reasoningEffort": "",
    }
    llm.update(overrides)
    return {"llm": llm}


class DictStore:
    """ConfigStore stand-in: ``.get()`` returns an independent copy."""

    def __init__(self, config: dict[str, Any]) -> None:
        self._config = config

    def get(self) -> dict[str, Any]:
        return json.loads(json.dumps(self._config))


def run(coro: Any) -> Any:
    """Run an async coroutine from a sync test."""
    return asyncio.run(coro)


def sse_data(obj: Any) -> str:
    """One SSE frame carrying a JSON object."""
    return "data: " + json.dumps(obj, ensure_ascii=False) + "\n\n"


SSE_DONE = "data: [DONE]\n\n"


def chat_delta(text: str, **extra: Any) -> dict[str, Any]:
    choice: dict[str, Any] = {"index": 0, "delta": {"content": text}}
    choice.update(extra)
    return {"id": "chatcmpl-test", "object": "chat.completion.chunk", "choices": [choice]}


def unused_local_url() -> str:
    """URL on 127.0.0.1 whose port is (almost certainly) closed."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    finally:
        sock.close()
    return f"http://127.0.0.1:{port}"


class ScriptedServer:
    """Tiny local HTTP server with scripted responses and request capture.

    Register responses per ``(method, full_path)`` with :meth:`add`.  A list
    registers a sequence: each request consumes the next script; once the
    sequence is exhausted its last entry is repeated.  Response specs:

    - ``{"json": obj}``   JSON body (default status 200)
    - ``{"text": str}``   raw text body
    - ``{"body": bytes}`` raw bytes body
    - ``{"sse": [dict | str]}`` ``text/event-stream``; dicts become ``data:``
      frames, strings are written verbatim
    - ``{"drop": True}``  close the socket without responding (transport error)
    - ``{"status": 500, ...}`` any status code
    - ``{"delay": 0.1, ...}`` sleep before responding
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._routes: dict[tuple[str, str], list[dict[str, Any]]] = {}
        self.requests: list[dict[str, Any]] = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args: Any) -> None:  # silence test server
                return None

            def do_POST(self) -> None:  # noqa: N802 - http.server API
                outer._handle(self, "POST")

            def do_GET(self) -> None:  # noqa: N802 - http.server API
                outer._handle(self, "GET")

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._httpd.daemon_threads = True
        # Short poll interval: the default 0.5s polling makes every fixture
        # teardown cost half a second; 0.02s keeps teardown instant.
        self._thread = threading.Thread(target=self._httpd.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        self._thread.start()

    # -- lifecycle ---------------------------------------------------------

    @property
    def port(self) -> int:
        return int(self._httpd.server_address[1])

    def url(self, path: str = "") -> str:
        return f"http://127.0.0.1:{self.port}{path}"

    def close(self) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()
        self._thread.join(timeout=2.0)

    # -- routing -----------------------------------------------------------

    def add(
        self,
        path: str = "/v1/chat/completions",
        spec: Any = None,
        *,
        method: str = "POST",
        **spec_kwargs: Any,
    ) -> "ScriptedServer":
        if spec is None:
            spec = spec_kwargs
        if isinstance(spec, list):
            specs = list(spec)
        else:
            specs = [dict(spec, **spec_kwargs) if spec_kwargs else spec]
        if not specs:
            raise ValueError("at least one response spec is required")
        key = (method.upper(), path)
        with self._lock:
            self._routes.setdefault(key, []).extend(specs)
        return self

    def _next_spec(self, method: str, path: str) -> dict[str, Any] | None:
        key = (method.upper(), path)
        with self._lock:
            specs = self._routes.get(key)
            if not specs:
                return None
            if len(specs) > 1:
                return specs.pop(0)
            return specs[0]

    # -- request handling --------------------------------------------------

    def _handle(self, handler: BaseHTTPRequestHandler, method: str) -> None:
        length_header = handler.headers.get("Content-Length")
        try:
            length = int(length_header or 0)
        except ValueError:
            length = 0
        raw = handler.rfile.read(length) if length else b""
        parsed: Any = None
        if raw:
            try:
                parsed = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                parsed = None
        record = {
            "method": method,
            "path": handler.path,
            "headers": {k.lower(): v for k, v in handler.headers.items()},
            "raw": raw,
            "json": parsed,
        }
        with self._lock:
            self.requests.append(record)
        spec = self._next_spec(method, handler.path)
        if spec is None:
            payload = json.dumps({"error": {"message": "no scripted response for " + handler.path}}).encode("utf-8")
            self._send(handler, 404, "application/json", payload)
            return
        if spec.get("drop"):
            handler.close_connection = True
            try:
                handler.connection.close()
            except OSError:
                pass
            return
        delay = spec.get("delay")
        if delay:
            time.sleep(float(delay))
        status = int(spec.get("status", 200))
        if "sse" in spec:
            content_type = spec.get("content_type", "text/event-stream; charset=utf-8")
            frames: list[str] = []
            for item in spec["sse"]:
                frames.append(item if isinstance(item, str) else sse_data(item))
            body = "".join(frames).encode("utf-8")
        elif "json" in spec:
            content_type = spec.get("content_type", "application/json")
            body = json.dumps(spec["json"], ensure_ascii=False).encode("utf-8")
        elif "text" in spec:
            content_type = spec.get("content_type", "text/plain; charset=utf-8")
            body = str(spec["text"]).encode("utf-8")
        elif "body" in spec:
            content_type = spec.get("content_type", "application/octet-stream")
            raw_body = spec["body"]
            body = raw_body if isinstance(raw_body, bytes) else str(raw_body).encode("utf-8")
        else:
            content_type = "application/json"
            body = b"{}"
        self._send(handler, status, content_type, body)

    @staticmethod
    def _send(handler: BaseHTTPRequestHandler, status: int, content_type: str, body: bytes) -> None:
        handler.send_response(status)
        handler.send_header("Content-Type", content_type)
        handler.send_header("Content-Length", str(len(body)))
        handler.send_header("Connection", "close")
        handler.end_headers()
        try:
            handler.wfile.write(body)
            handler.wfile.flush()
        except OSError:
            pass
        handler.close_connection = True
