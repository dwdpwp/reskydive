"""Unit tests for server authentication helpers and test_llm guards."""

from __future__ import annotations

import os

import pytest

from app.config import ConfigStore
from app.server import Server, _ensure_ws_token, _host_ok, _origin_ok, _valid_llm_url


@pytest.mark.parametrize(
    "host,expected",
    [
        ("127.0.0.1:8765", True),
        ("127.0.0.1", True),
        ("localhost", True),
        ("localhost:1234", True),
        ("LOCALHOST:1", True),
        ("[::1]:8080", True),
        ("::1", True),
        ("[::1]", True),
        ("192.168.1.1", False),
        ("evil.example", False),
        ("127.0.0.1.evil.example", False),
        ("localhost.evil", False),
        ("", False),
        ("   ", False),
        ("127.0.0.1:abc", True),
        ("0.0.0.0", False),
    ],
)
def test_host_ok(host, expected):
    assert _host_ok(host) is expected


@pytest.mark.parametrize(
    "origin,expected",
    [
        (None, True),
        ("", True),
        ("   ", True),
        ("http://127.0.0.1:5173", True),
        ("https://localhost:3080", True),
        ("http://[::1]:8080", True),
        ("http://localhost", True),
        ("https://127.0.0.1", True),
        ("http://evil.example", False),
        ("https://localhost.evil.example", False),
        ("file:///x", False),
        ("null", False),
        ("javascript:alert(1)", False),
        ("ftp://localhost", False),
        ("http://localhost:8080/path", True),
        ("//localhost", False),
    ],
)
def test_origin_ok(origin, expected):
    assert _origin_ok(origin) is expected


@pytest.mark.parametrize(
    "url,expected",
    [
        ("https://api.example.com/v1", True),
        ("https://api.example.com/v1/", True),
        ("http://127.0.0.1:11434/v1", True),
        ("http://localhost:1234/v1", True),
        ("http://[::1]:1234/v1", True),
        ("http://example.com/v1", False),
        ("ftp://example.com", False),
        ("file:///C:/x", False),
        ("https://user:pass@example.com/v1", False),
        ("https://example.com/v1?x=1", True),
        ("", False),
        ("not a url", False),
        ("https://", False),
    ],
)
def test_valid_llm_url(url, expected):
    assert _valid_llm_url(url) is expected


def test_ensure_ws_token_prefers_env(tmp_path, monkeypatch):
    monkeypatch.setenv("RESKYDIVE_WS_TOKEN", "env-token")
    assert _ensure_ws_token(tmp_path) == "env-token"
    assert not (tmp_path / "ws-token").exists()


def test_ensure_ws_token_generates_and_reuses_file(tmp_path, monkeypatch):
    monkeypatch.delenv("RESKYDIVE_WS_TOKEN", raising=False)
    first = _ensure_ws_token(tmp_path)
    assert len(first) >= 32
    path = tmp_path / "ws-token"
    assert path.is_file()
    assert path.read_text(encoding="utf-8").strip() == first
    assert _ensure_ws_token(tmp_path) == first


def test_ensure_ws_token_replaces_short_file(tmp_path, monkeypatch):
    monkeypatch.delenv("RESKYDIVE_WS_TOKEN", raising=False)
    (tmp_path / "ws-token").write_text("short", encoding="utf-8")
    token = _ensure_ws_token(tmp_path)
    assert len(token) >= 32


def _server(tmp_path, token="unit-token", auth=True):
    cfg = ConfigStore(tmp_path)
    srv = Server(config=cfg, auth_token=token)
    srv.auth_required = auth
    return srv


def test_authorized_variants(tmp_path):
    srv = _server(tmp_path)
    assert srv._authorized({"X-Reskydive-Token": "unit-token"}) is True
    assert srv._authorized({"x-reskydive-token": "unit-token"}) is True
    assert srv._authorized({"Authorization": "Bearer unit-token"}) is True
    assert srv._authorized({"authorization": "bearer unit-token"}) is True
    assert srv._authorized({}, "unit-token") is True
    assert srv._authorized({"X-Reskydive-Token": "wrong"}) is False
    assert srv._authorized({}) is False
    assert srv._authorized({"Authorization": "Basic unit-token"}) is False
    assert srv._authorized({"X-Reskydive-Token": "unit-token"}, "other") is True  # header wins


def test_authorized_when_auth_not_required(tmp_path):
    srv = _server(tmp_path, auth=False)
    assert srv._authorized({}) is True


def test_http_authorized_checks_host_and_token(tmp_path):
    srv = _server(tmp_path)
    assert srv.http_authorized({"host": "127.0.0.1:8765", "x-reskydive-token": "unit-token"}) is True
    assert srv.http_authorized({"host": "evil.example", "x-reskydive-token": "unit-token"}) is False
    assert srv.http_authorized({"host": "127.0.0.1:8765"}) is False
    assert srv.http_authorized({"host": "127.0.0.1:8765"}, {"token": "unit-token"}) is True
    assert srv.http_authorized({"host": "127.0.0.1:8765"}, {"token": "bad"}) is False


@pytest.mark.parametrize(
    "msg,ok_substr",
    [
        ({"baseUrl": "https://x.test/v1", "model": "m"}, "显式填写 API Key"),
        ({"baseUrl": "http://127.0.0.1:9/v1", "model": "m"}, "显式填写 API Key"),
        ({"baseUrl": "file:///C:/x", "model": "m", "apiKey": "k"}, "接口地址"),
    ],
)
def test_test_llm_blocks_without_explicit_key_or_valid_url(tmp_path, monkeypatch, msg, ok_substr):
    monkeypatch.delenv("RESKYDIVE_FAKE_LLM", raising=False)
    srv = _server(tmp_path)
    srv.config.update({"llm": {"baseUrl": "https://saved.example/v1", "model": "saved", "apiKey": "sk-saved"}})
    import asyncio

    ok, message = asyncio.run(srv.test_llm(msg))
    assert ok is False
    assert ok_substr in message
    assert "sk-saved" not in message


def test_test_llm_fake_mode_short_circuits(tmp_path, monkeypatch):
    monkeypatch.setenv("RESKYDIVE_FAKE_LLM", "1")
    srv = _server(tmp_path)
    import asyncio

    ok, message = asyncio.run(srv.test_llm({}))
    assert ok is True
    assert "模拟模式" in message


def test_error_event_shape():
    ev = Server._error_event("boom")
    assert ev == {"type": "error", "message": "boom", "fatal": False}
    assert Server._error_event("x", True)["fatal"] is True


def test_health_includes_version_and_pid(tmp_path):
    srv = _server(tmp_path)
    h = srv.health()
    assert h["status"] == "ok"
    assert h["service"] == "reskydive-brain"
    assert h["version"] == __import__("app").VERSION
    assert h["pid"] == os.getpid()
    assert h["uptimeMs"] >= 0
