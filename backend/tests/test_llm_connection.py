"""Tests for ``LLMClient.test_connection`` — explicit-parameter probing only.

The probe must use ONLY its arguments (never saved config secrets), validate
the URL, route to the selected protocol, report short redacted messages, and
never retry.  All network tests run against ``ScriptedServer`` on 127.0.0.1.
"""

from __future__ import annotations

import re

import pytest

from app.llm import FakeBackend, LLMClient
from tests.test_llm_support import (
    DictStore,
    ScriptedServer,
    clean_env,  # noqa: F401 - fixture used through usefixtures
    fast_retry,  # noqa: F401 - fixture used through usefixtures
    make_config,
    run,
    unused_local_url,
)
from tests.test_llm_support import server as server  # noqa: F401,PLC0414 - fixture re-export

pytestmark = pytest.mark.usefixtures("clean_env", "fast_retry")

CHAT_PATH = "/v1/chat/completions"
RESP_PATH = "/v1/responses"
GEMINI_BASE = "/v1beta"
GEMINI_MODEL = "test-model"
GEMINI_PATH = f"{GEMINI_BASE}/models/{GEMINI_MODEL}:generateContent"

OK_CHAT = {"json": {"id": "x", "choices": [{"message": {"role": "assistant", "content": "pong"}}]}}
OK_RESP = {"json": {"id": "resp", "output": []}}
OK_GEMINI = {"json": {"candidates": [{"content": {"role": "model", "parts": [{"text": "pong"}]}}]}}
SECRET = "sk-explicit-secret-123"
SUCCESS_RE = re.compile(r"^连接成功（\d+ ms）$")

# (protocol, base_path, ok_spec, request_path)
PROTOCOLS = [
    ("auto", "/v1", OK_CHAT, CHAT_PATH),
    ("chat", "/v1", OK_CHAT, CHAT_PATH),
    ("openai-responses", "/v1", OK_RESP, RESP_PATH),
    ("gemini", GEMINI_BASE, OK_GEMINI, GEMINI_PATH),
]


def make_client(**overrides) -> LLMClient:
    return LLMClient(DictStore(make_config(**overrides)))


def probe(client: LLMClient, base_url: str, **overrides):
    kwargs = {"model": "test-model", "api_key": SECRET, "timeout_s": 5.0}
    kwargs.update(overrides)
    return run(client.test_connection(base_url=base_url, **kwargs))


def assert_short_redacted(message: str, key: str = SECRET) -> None:
    assert key not in message
    assert len(message) <= 300


# ===========================================================================
# Validation (no network)
# ===========================================================================


@pytest.mark.parametrize("base", ["", "   ", None])
def test_missing_base_url(base):
    client = make_client(base_url="https://saved.example.invalid/v1", api_key="sk-saved")
    ok, msg = probe(client, base)
    assert ok is False
    assert msg == "请填写 Base URL"


@pytest.mark.parametrize(
    "base",
    [
        "ftp://example.com/v1",
        "file:///etc/passwd",
        "ws://example.com/v1",
        "wss://example.com/v1",
        "javascript:alert(1)",
        "example.com/v1",
        "//example.com/v1",
    ],
)
def test_rejects_non_http_schemes(base):
    ok, msg = probe(make_client(), base)
    assert ok is False
    assert msg == "Base URL 仅支持 http/https"


@pytest.mark.parametrize(
    "base",
    [
        "http://user:pass@example.com/v1",
        "http://user@example.com/v1",
        "https://user@example.com/v1",
        "https://:pass@example.com/v1",
        "http://user:p@ss@example.com/v1",
    ],
)
def test_rejects_userinfo(base):
    ok, msg = probe(make_client(), base)
    assert ok is False
    assert msg == "Base URL 不能包含用户名或密码"


@pytest.mark.parametrize(
    "base", ["http:///v1", "https://", "http://:8080/v1", "http:/example.com/v1", "https:example.com"]
)
def test_rejects_missing_host(base):
    ok, msg = probe(make_client(), base)
    assert ok is False
    assert msg == "Base URL 缺少主机名"


@pytest.mark.parametrize(
    "base", ["http://example.com:bad/v1", "https://example.com:99999/v1", "http://example.com:-1/v1"]
)
def test_rejects_invalid_port(base):
    ok, msg = probe(make_client(), base)
    assert ok is False
    assert msg == "Base URL 端口无效"


def test_rejects_fragment():
    ok, msg = probe(make_client(), "https://example.com/v1#frag")
    assert ok is False
    assert msg == "Base URL 不能包含 # 片段"


@pytest.mark.parametrize("base", ["https://example.com/v1?x=1", "https://example.com/v1?api_key=abc"])
def test_rejects_query_parameters(base):
    ok, msg = probe(make_client(), base)
    assert ok is False
    assert msg == "Base URL 不能包含查询参数"


@pytest.mark.parametrize(
    "base",
    [
        "https://example.com/v1\nX-Injected: 1",
        "https://example.com/v1\r\nX-Injected: 1",
        "https://example.com/v 1",
        "https://example.com/v1\\x",
        "https://example.com/v1\tX",
    ],
)
def test_rejects_control_or_whitespace_characters(base):
    ok, msg = probe(make_client(), base)
    assert ok is False
    assert msg == "Base URL 含有非法字符"


def test_query_allowed_for_concrete_endpoint(server: ScriptedServer):
    # A concrete endpoint with (non-alt) query parameters is accepted by URL
    # validation; the query is preserved while ``alt=`` is stripped/normalized.
    server.add(f"{GEMINI_PATH}?foo=1", OK_GEMINI)
    client = make_client()
    ok, msg = probe(client, server.url(f"{GEMINI_PATH}?foo=1"), protocol="gemini")
    assert ok is True
    assert SUCCESS_RE.match(msg)
    assert server.requests[0]["path"] == f"{GEMINI_PATH}?foo=1"


def test_requires_model(server: ScriptedServer):
    client = make_client()
    ok, msg = probe(client, server.url("/v1"), model="")
    assert ok is False
    assert msg == "请填写模型名称"
    assert server.requests == []


def test_requires_model_whitespace_only(server: ScriptedServer):
    ok, msg = probe(make_client(), server.url("/v1"), model="   ")
    assert ok is False
    assert msg == "请填写模型名称"
    assert server.requests == []


@pytest.mark.parametrize("bad_key", ["sk-a\nb", "sk-a\rb", "sk-a\x00b"])
def test_rejects_control_characters_in_api_key(server: ScriptedServer, bad_key):
    ok, msg = probe(make_client(), server.url("/v1"), api_key=bad_key)
    assert ok is False
    assert msg == "API Key 含有非法字符"
    assert server.requests == []


def test_requires_model_for_gemini_concrete_base(server: ScriptedServer):
    ok, msg = probe(make_client(), server.url(GEMINI_PATH), model="", protocol="gemini")
    assert ok is False
    assert msg == "请填写模型名称"
    assert server.requests == []


def test_invalid_protocol_argument(server: ScriptedServer):
    ok, msg = probe(make_client(), server.url("/v1"), protocol="bogus")
    assert ok is False
    assert msg == "不支持的 LLM 协议：bogus"
    assert server.requests == []


def test_validation_order_base_before_model_and_key(server: ScriptedServer):
    # Even with an invalid key and empty model, a bad URL is reported first.
    ok, msg = probe(make_client(), "ftp://example.com/v1", model="", api_key="a\nb")
    assert ok is False
    assert msg == "Base URL 仅支持 http/https"


def test_validation_order_model_before_key(server: ScriptedServer):
    ok, msg = probe(make_client(), server.url("/v1"), model="", api_key="a\nb")
    assert ok is False
    assert msg == "请填写模型名称"


# ===========================================================================
# Fake mode
# ===========================================================================


@pytest.mark.parametrize("flag", ["1", "true", "TRUE", "yes", "on"])
def test_fake_mode_env_returns_success_without_network_or_validation(server: ScriptedServer, monkeypatch, flag):
    server.add(CHAT_PATH, OK_CHAT)
    monkeypatch.setenv("RESKYDIVE_FAKE_LLM", flag)
    client = make_client(base_url=server.url("/v1"), model="saved-model", api_key="sk-saved")
    assert client.fake is True
    ok, msg = probe(client, "ftp://definitely-invalid/v1", model="", api_key="")
    assert ok is True
    assert msg == "连接成功（模拟模式，0 ms）"
    assert server.requests == []


@pytest.mark.parametrize("flag", ["0", "false", "", "no", "off"])
def test_fake_mode_env_falsey_values_do_not_bypass_validation(monkeypatch, flag):
    monkeypatch.setenv("RESKYDIVE_FAKE_LLM", flag)
    client = make_client()
    assert client.fake is False
    ok, msg = probe(client, "ftp://definitely-invalid/v1")
    assert ok is False
    assert msg == "Base URL 仅支持 http/https"


def test_fake_mode_injected_backend_returns_success_without_network(server: ScriptedServer):
    server.add(CHAT_PATH, OK_CHAT)
    client = LLMClient(DictStore(make_config(base_url=server.url("/v1"))), fake_backend=FakeBackend())
    ok, msg = probe(client, server.url("/v1"))
    assert ok is True
    assert msg == "连接成功（模拟模式，0 ms）"
    assert server.requests == []


# ===========================================================================
# Explicit parameters only (saved config secrets are never used)
# ===========================================================================


def test_saved_base_url_is_not_used(server: ScriptedServer):
    server.add(CHAT_PATH, OK_CHAT)
    client = make_client(base_url=server.url("/v1"), model="saved-model", api_key="sk-saved-key")
    ok, msg = probe(client, unused_local_url() + "/v1")
    assert ok is False
    assert msg.startswith("连接失败（")
    assert server.requests == []


def test_saved_api_key_is_not_sent_when_explicit_key_missing(server: ScriptedServer):
    server.add(CHAT_PATH, OK_CHAT)
    client = make_client(base_url=server.url("/v1"), model="saved-model", api_key="sk-saved-key")
    ok, msg = probe(client, server.url("/v1"), api_key="")
    assert ok is True
    assert SUCCESS_RE.match(msg)
    headers = server.requests[0]["headers"]
    assert "authorization" not in headers
    assert "sk-saved-key" not in str(headers)


def test_explicit_key_overrides_saved_key(server: ScriptedServer):
    server.add(CHAT_PATH, OK_CHAT)
    client = make_client(base_url=server.url("/v1"), model="saved-model", api_key="sk-saved-key")
    ok, _ = probe(client, server.url("/v1"), api_key=SECRET)
    assert ok is True
    assert server.requests[0]["headers"]["authorization"] == f"Bearer {SECRET}"


def test_saved_model_and_protocol_are_not_used(server: ScriptedServer):
    server.add(CHAT_PATH, OK_CHAT)
    client = make_client(base_url=server.url("/v1"), model="saved-model", protocol="gemini")
    ok, _ = probe(client, server.url("/v1"), model="explicit-model", protocol="auto")
    assert ok is True
    body = server.requests[0]["json"]
    assert body["model"] == "explicit-model"
    assert server.requests[0]["path"] == CHAT_PATH


def test_saved_provider_is_not_used(server: ScriptedServer):
    server.add(CHAT_PATH, OK_CHAT)
    client = make_client(base_url=server.url("/v1"), provider="google")
    ok, _ = probe(client, server.url("/v1"), protocol="chat", provider="custom")
    assert ok is True
    assert server.requests[0]["path"] == CHAT_PATH
    assert "x-goog-api-key" not in server.requests[0]["headers"]


def test_saved_extra_headers_are_not_sent(server: ScriptedServer):
    server.add(CHAT_PATH, OK_CHAT)
    client = make_client(extraHeaders={"X-Saved-Only": "secret"})
    ok, _ = probe(client, server.url("/v1"))
    assert ok is True
    assert "x-saved-only" not in server.requests[0]["headers"]


def test_probe_does_not_mutate_config(server: ScriptedServer):
    server.add(CHAT_PATH, OK_CHAT)
    cfg = make_config(base_url=server.url("/v1"), api_key="sk-saved")
    snapshot = repr(cfg)
    client = LLMClient(DictStore(cfg))
    ok, _ = probe(client, server.url("/v1"), model="other", api_key=SECRET)
    assert ok is True
    assert repr(cfg) == snapshot


# ===========================================================================
# Protocol routing and request shapes
# ===========================================================================


@pytest.mark.parametrize("base_suffix", ["/v1", "/v1/"])
def test_chat_probe_path_and_payload(server: ScriptedServer, base_suffix):
    server.add(CHAT_PATH, OK_CHAT)
    ok, msg = probe(make_client(), server.url(base_suffix))
    assert ok is True
    assert SUCCESS_RE.match(msg)
    req = server.requests[0]
    assert req["path"] == CHAT_PATH
    assert req["headers"]["authorization"] == f"Bearer {SECRET}"
    assert req["headers"]["accept"] == "application/json"
    assert "application/json" in req["headers"]["content-type"]
    assert req["json"] == {
        "model": "test-model",
        "messages": [{"role": "user", "content": "ping"}],
        "max_tokens": 8,
        "stream": False,
    }


def test_chat_probe_accepts_json_content_type_without_retry(server: ScriptedServer):
    server.add(CHAT_PATH, {"json": {}})
    ok, msg = probe(make_client(), server.url("/v1"))
    assert ok is True
    assert SUCCESS_RE.match(msg)
    assert len(server.requests) == 1


def test_explicit_chat_protocol(server: ScriptedServer):
    server.add(CHAT_PATH, OK_CHAT)
    ok, _ = probe(make_client(), server.url("/v1"), protocol="chat")
    assert ok is True
    assert server.requests[0]["path"] == CHAT_PATH


def test_chat_opencode_headers_with_explicit_key(server: ScriptedServer):
    server.add(CHAT_PATH, OK_CHAT)
    ok, _ = probe(make_client(base_url=server.url("/v1"), api_key="saved"), server.url("/v1"), api_key="oc_sk_probe")
    assert ok is True
    headers = server.requests[0]["headers"]
    assert headers["authorization"] == "Bearer oc_sk_probe"
    assert headers["x-opencode-session"]
    assert headers["x-opencode-session"] == headers["x-skydive-session-id"]


def test_chat_no_opencode_headers_for_plain_key(server: ScriptedServer):
    server.add(CHAT_PATH, OK_CHAT)
    ok, _ = probe(make_client(), server.url("/v1"), api_key="sk-plain")
    assert ok is True
    headers = server.requests[0]["headers"]
    assert "x-opencode-session" not in headers
    assert "x-skydive-session-id" not in headers


def test_chat_openrouter_provider_headers(server: ScriptedServer):
    server.add(CHAT_PATH, OK_CHAT)
    ok, _ = probe(make_client(), server.url("/v1"), provider="openrouter")
    assert ok is True
    headers = server.requests[0]["headers"]
    assert headers["http-referer"] == "https://reskydive.app"
    assert headers["x-title"] == "Reskydive"


def test_responses_probe_path_and_payload(server: ScriptedServer):
    server.add(RESP_PATH, OK_RESP)
    ok, msg = probe(make_client(), server.url("/v1"), protocol="openai-responses")
    assert ok is True
    assert SUCCESS_RE.match(msg)
    req = server.requests[0]
    assert req["path"] == RESP_PATH
    assert req["headers"]["authorization"] == f"Bearer {SECRET}"
    assert req["json"] == {"model": "test-model", "input": "ping", "max_output_tokens": 16, "stream": False}


def test_responses_probe_auto_detected_from_responses_base(server: ScriptedServer):
    server.add(RESP_PATH, OK_RESP)
    ok, _ = probe(make_client(), server.url(RESP_PATH))
    assert ok is True
    assert server.requests[0]["path"] == RESP_PATH


def test_openai_base_is_not_silently_routed_to_responses(server: ScriptedServer):
    server.add(CHAT_PATH, OK_CHAT)
    ok, _ = probe(make_client(), server.url("/v1"), protocol="auto")
    assert ok is True
    assert server.requests[0]["path"] == CHAT_PATH
    assert server.requests[0]["path"] != RESP_PATH


def test_gemini_probe_detected_from_google_provider(server: ScriptedServer):
    server.add(GEMINI_PATH, OK_GEMINI)
    ok, msg = probe(make_client(), server.url(GEMINI_BASE), provider="google")
    assert ok is True
    assert SUCCESS_RE.match(msg)
    req = server.requests[0]
    assert req["path"] == GEMINI_PATH
    assert req["headers"]["x-goog-api-key"] == SECRET
    assert "authorization" not in req["headers"]
    assert req["json"] == {
        "contents": [{"role": "user", "parts": [{"text": "ping"}]}],
        "generationConfig": {"maxOutputTokens": 16},
    }


@pytest.mark.parametrize("base_suffix", [GEMINI_BASE, GEMINI_BASE + "/"])
def test_gemini_probe_explicit_protocol(server: ScriptedServer, base_suffix):
    server.add(GEMINI_PATH, OK_GEMINI)
    ok, _ = probe(make_client(), server.url(base_suffix), protocol="gemini")
    assert ok is True
    assert server.requests[0]["path"] == GEMINI_PATH
    assert server.requests[0]["headers"]["x-goog-api-key"] == SECRET


def test_gemini_probe_uses_concrete_generate_content_base_as_is(server: ScriptedServer):
    server.add(GEMINI_PATH, OK_GEMINI)
    ok, _ = probe(make_client(), server.url(GEMINI_PATH))
    assert ok is True
    assert server.requests[0]["path"] == GEMINI_PATH


def test_whitespace_around_arguments_is_trimmed(server: ScriptedServer):
    server.add(CHAT_PATH, OK_CHAT)
    ok, _ = probe(
        make_client(),
        f"  {server.url('/v1')}  ",
        model="  test-model  ",
        api_key=f"  {SECRET}  ",
    )
    assert ok is True
    req = server.requests[0]
    assert req["headers"]["authorization"] == f"Bearer {SECRET}"
    assert req["json"]["model"] == "test-model"


# ===========================================================================
# Success detection
# ===========================================================================


def test_success_requires_http_200_and_valid_json(server: ScriptedServer):
    server.add(CHAT_PATH, {"status": 201, "json": {"ok": True}})
    ok, msg = probe(make_client(), server.url("/v1"))
    assert ok is False
    assert msg.startswith("连接失败（HTTP 201）")


def test_200_invalid_json_is_failure(server: ScriptedServer):
    server.add(CHAT_PATH, {"text": "<html>not json</html>"})
    ok, msg = probe(make_client(), server.url("/v1"))
    assert ok is False
    assert msg == "连接失败：响应不是合法 JSON"


def test_200_error_object_is_failure(server: ScriptedServer):
    server.add(CHAT_PATH, {"json": {"error": {"message": "invalid api key"}}})
    ok, msg = probe(make_client(), server.url("/v1"))
    assert ok is False
    assert msg == "连接失败：invalid api key"


def test_200_error_string_is_failure(server: ScriptedServer):
    server.add(CHAT_PATH, {"json": {"error": "plain failure message"}})
    ok, msg = probe(make_client(), server.url("/v1"))
    assert ok is False
    assert msg == "连接失败：plain failure message"


def test_200_error_object_with_key_echo_is_redacted(server: ScriptedServer):
    server.add(CHAT_PATH, {"json": {"error": {"message": f"key {SECRET} rejected"}}})
    ok, msg = probe(make_client(), server.url("/v1"))
    assert ok is False
    assert msg.startswith("连接失败：")
    assert "***" in msg
    assert_short_redacted(msg)


def test_200_error_object_message_truncated_to_300(server: ScriptedServer):
    server.add(CHAT_PATH, {"json": {"error": {"message": "E" * 500}}})
    ok, msg = probe(make_client(), server.url("/v1"))
    assert ok is False
    assert len(msg) == 300
    assert msg.startswith("连接失败：EEEE")


def test_success_message_has_no_key_and_no_saved_secret(server: ScriptedServer):
    server.add(CHAT_PATH, OK_CHAT)
    client = make_client(base_url=server.url("/v1"), api_key="sk-saved-secret-value")
    ok, msg = probe(client, server.url("/v1"), api_key=SECRET)
    assert ok is True
    assert_short_redacted(msg)
    assert "sk-saved-secret-value" not in msg
    assert "连接成功" in msg


# ===========================================================================
# HTTP error messages, snippets, redaction, no retry
# ===========================================================================


@pytest.mark.parametrize(
    ("protocol", "base_path", "ok_spec", "req_path"),
    PROTOCOLS,
)
def test_401_authentication_failure_message(server: ScriptedServer, protocol, base_path, ok_spec, req_path):
    server.add(req_path, {"status": 401, "text": f"Unauthorized for key {SECRET}"})
    ok, msg = probe(make_client(), server.url(base_path), protocol=protocol)
    assert ok is False
    assert msg.startswith("连接失败（HTTP 401，认证失败，请检查 API Key）")
    assert "***" in msg
    assert_short_redacted(msg)


@pytest.mark.parametrize(
    ("protocol", "base_path", "ok_spec", "req_path"),
    PROTOCOLS,
)
def test_403_authentication_failure_message(server: ScriptedServer, protocol, base_path, ok_spec, req_path):
    server.add(req_path, {"status": 403, "text": "forbidden"})
    ok, msg = probe(make_client(), server.url(base_path), protocol=protocol)
    assert ok is False
    assert msg.startswith("连接失败（HTTP 403，认证失败，请检查 API Key）")
    assert msg.endswith("：forbidden")


@pytest.mark.parametrize(
    ("protocol", "base_path", "ok_spec", "req_path"),
    PROTOCOLS,
)
def test_404_endpoint_not_found_message(server: ScriptedServer, protocol, base_path, ok_spec, req_path):
    server.add(req_path, {"status": 404, "text": "not found"})
    ok, msg = probe(make_client(), server.url(base_path), protocol=protocol)
    assert ok is False
    assert msg.startswith("连接失败（HTTP 404，接口不存在，请检查 Base URL 与协议）")
    assert msg.endswith("：not found")


@pytest.mark.parametrize(
    ("protocol", "base_path", "ok_spec", "req_path"),
    PROTOCOLS,
)
def test_429_rate_limit_message(server: ScriptedServer, protocol, base_path, ok_spec, req_path):
    server.add(req_path, {"status": 429, "text": "slow down"})
    ok, msg = probe(make_client(), server.url(base_path), protocol=protocol)
    assert ok is False
    assert msg.startswith("连接失败（HTTP 429，请求过于频繁或额度不足）")
    assert msg.endswith("：slow down")


@pytest.mark.parametrize("status", [400, 500, 502, 503, 418])
def test_generic_http_error_message(server: ScriptedServer, status):
    server.add(CHAT_PATH, {"status": status, "text": "oops"})
    ok, msg = probe(make_client(), server.url("/v1"))
    assert ok is False
    assert msg == f"连接失败（HTTP {status}）：oops"


def test_500_is_not_retried(server: ScriptedServer):
    server.add(CHAT_PATH, [{"status": 500, "text": "first fails"}, OK_CHAT])
    ok, msg = probe(make_client(), server.url("/v1"))
    assert ok is False
    assert msg.startswith("连接失败（HTTP 500）")
    assert len(server.requests) == 1


def test_429_is_not_retried(server: ScriptedServer):
    server.add(CHAT_PATH, [{"status": 429, "text": "busy"}, OK_CHAT])
    ok, msg = probe(make_client(), server.url("/v1"))
    assert ok is False
    assert msg.startswith("连接失败（HTTP 429")
    assert len(server.requests) == 1


def test_400_is_not_retried(server: ScriptedServer):
    server.add(CHAT_PATH, [{"status": 400, "text": "bad"}, OK_CHAT])
    ok, msg = probe(make_client(), server.url("/v1"))
    assert ok is False
    assert msg.startswith("连接失败（HTTP 400）")
    assert len(server.requests) == 1


def test_error_snippet_collapses_whitespace(server: ScriptedServer):
    server.add(CHAT_PATH, {"status": 500, "text": "line1\n\n  line2\tline3  \r\n"})
    ok, msg = probe(make_client(), server.url("/v1"))
    assert ok is False
    assert msg == "连接失败（HTTP 500）：line1 line2 line3"


def test_error_snippet_truncated_to_180(server: ScriptedServer):
    server.add(CHAT_PATH, {"status": 500, "text": "z" * 2000})
    ok, msg = probe(make_client(), server.url("/v1"))
    assert ok is False
    assert len(msg) <= 300
    assert msg == "连接失败（HTTP 500）：" + "z" * 180
    assert msg.count("z") == 180


def test_long_error_body_truncated_to_180_snippet(server: ScriptedServer):
    # The 404 head is long; with the 180-char snippet cap the message stays
    # under the 300-character overall cap.
    server.add(CHAT_PATH, {"status": 404, "text": "n" * 400})
    ok, msg = probe(make_client(), server.url("/v1"))
    assert ok is False
    assert len(msg) < 300
    assert msg.count("n") == 180
    assert msg.startswith("连接失败（HTTP 404，接口不存在，请检查 Base URL 与协议）：")
    assert msg.endswith("n" * 180)


def test_empty_error_body_has_no_trailing_colon(server: ScriptedServer):
    server.add(CHAT_PATH, {"status": 500, "text": ""})
    ok, msg = probe(make_client(), server.url("/v1"))
    assert ok is False
    assert msg == "连接失败（HTTP 500）"


def test_empty_401_body_message(server: ScriptedServer):
    server.add(CHAT_PATH, {"status": 401, "text": ""})
    ok, msg = probe(make_client(), server.url("/v1"))
    assert ok is False
    assert msg == "连接失败（HTTP 401，认证失败，请检查 API Key）"


def test_error_body_echoing_key_is_redacted_in_snippet(server: ScriptedServer):
    server.add(CHAT_PATH, {"status": 400, "text": f"bad request: key={SECRET} is invalid"})
    ok, msg = probe(make_client(), server.url("/v1"))
    assert ok is False
    assert "***" in msg
    assert_short_redacted(msg)
    assert "bad request: key=" in msg


def test_gemini_error_body_echoing_key_is_redacted(server: ScriptedServer):
    server.add(GEMINI_PATH, {"status": 400, "text": f'{{"error":{{"message":"API key not valid: {SECRET}"}}}}'})
    ok, msg = probe(make_client(), server.url(GEMINI_BASE), protocol="gemini")
    assert ok is False
    assert msg.startswith("连接失败（HTTP 400）")
    assert "***" in msg
    assert_short_redacted(msg)


def test_html_error_body_is_reported_as_snippet(server: ScriptedServer):
    server.add(CHAT_PATH, {"status": 502, "text": "<html><body>Bad Gateway</body></html>", "content_type": "text/html"})
    ok, msg = probe(make_client(), server.url("/v1"))
    assert ok is False
    assert msg == "连接失败（HTTP 502）：<html><body>Bad Gateway</body></html>"


# ===========================================================================
# Transport failures
# ===========================================================================


def test_connection_refused():
    client = make_client()
    ok, msg = probe(client, unused_local_url() + "/v1", timeout_s=3.0)
    assert ok is False
    assert msg.startswith("连接失败（")
    assert "Error" in msg or "Timeout" in msg or "Connect" in msg
    assert_short_redacted(msg)


def test_timeout_reports_failure_without_retry(server: ScriptedServer):
    server.add(CHAT_PATH, {"delay": 0.6, "json": {"choices": []}})
    ok, msg = probe(make_client(), server.url("/v1"), timeout_s=0.15)
    assert ok is False
    assert msg.startswith("连接失败（ReadTimeout")
    assert_short_redacted(msg)
    assert len(server.requests) == 1


def test_timeout_reports_read_timeout_type(server: ScriptedServer):
    server.add(CHAT_PATH, {"delay": 0.5, "json": {"choices": []}})
    ok, msg = probe(make_client(), server.url("/v1"), timeout_s=0.1)
    assert ok is False
    assert "Timeout" in msg


def test_network_error_during_send_is_reported(server: ScriptedServer):
    server.add(CHAT_PATH, {"drop": True})
    ok, msg = probe(make_client(), server.url("/v1"), timeout_s=3.0)
    assert ok is False
    assert msg.startswith("连接失败（")
    assert_short_redacted(msg)
    assert len(server.requests) == 1


def test_exception_detail_echoing_key_is_redacted(server: ScriptedServer):
    # The exception detail (if any) must be redacted; a dropped connection
    # reports a short ConnectError/RemoteProtocolError style message.
    server.add(CHAT_PATH, {"drop": True})
    ok, msg = probe(make_client(), server.url("/v1"), timeout_s=3.0)
    assert ok is False
    assert_short_redacted(msg)


@pytest.mark.parametrize("timeout_s", [None, "abc", 0, -5, 0.0, 1.5, "2"])
def test_timeout_argument_variants_still_succeed(server: ScriptedServer, timeout_s):
    server.add(CHAT_PATH, OK_CHAT)
    ok, msg = probe(make_client(), server.url("/v1"), timeout_s=timeout_s)
    assert ok is True
    assert SUCCESS_RE.match(msg)


# ===========================================================================
# Response message hygiene
# ===========================================================================


@pytest.mark.parametrize(
    ("protocol", "base_path", "ok_spec", "req_path"),
    PROTOCOLS,
)
def test_all_messages_are_short_and_redacted(server: ScriptedServer, protocol, base_path, ok_spec, req_path):
    server.add(req_path, {"status": 401, "text": f"leaked {SECRET} " + "x" * 500})
    ok, msg = probe(make_client(), server.url(base_path), protocol=protocol)
    assert ok is False
    assert_short_redacted(msg)
    assert "认证失败" in msg


def test_success_message_matches_expected_format(server: ScriptedServer):
    server.add(CHAT_PATH, OK_CHAT)
    ok, msg = probe(make_client(), server.url("/v1"))
    assert ok is True
    assert SUCCESS_RE.match(msg), msg
    assert msg.startswith("连接成功（")
    assert msg.endswith(" ms）")


def test_401_snippet_without_key_is_kept(server: ScriptedServer):
    server.add(CHAT_PATH, {"status": 401, "text": "Incorrect API key provided"})
    ok, msg = probe(make_client(), server.url("/v1"))
    assert ok is False
    assert msg == "连接失败（HTTP 401，认证失败，请检查 API Key）：Incorrect API key provided"
