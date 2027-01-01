"""Round-trip tests for the three LLM wire protocols against a local server.

Every test drives ``LLMClient.complete`` / ``LLMClient.stream`` over real HTTP
against ``ScriptedServer`` (127.0.0.1, random port) and asserts both the
outgoing request (URL, headers, JSON payload) and the parsed response.
"""

from __future__ import annotations

import json

import httpx
import pytest

from app.llm import LLMClient, LLMError
from tests.test_llm_support import (
    SSE_DONE,
    ScriptedServer,
    chat_delta,
    clean_env,  # noqa: F401 - fixture used through usefixtures
    fast_retry,  # noqa: F401 - fixture used through usefixtures
    make_config,
    run,
    sse_data,
    unused_local_url,
)
from tests.test_llm_support import server as server  # noqa: F401,PLC0414 - fixture re-export

pytestmark = pytest.mark.usefixtures("clean_env", "fast_retry")

CHAT_PATH = "/v1/chat/completions"
RESP_PATH = "/v1/responses"
GEMINI_BASE = "/v1beta"
GEMINI_MODEL = "test-model"
GEMINI_PATH = f"{GEMINI_BASE}/models/{GEMINI_MODEL}:generateContent"
GEMINI_STREAM_PATH = f"{GEMINI_BASE}/models/{GEMINI_MODEL}:streamGenerateContent?alt=sse"

CHAT_BODY = {
    "id": "chatcmpl-1",
    "object": "chat.completion",
    "choices": [{"index": 0, "message": {"role": "assistant", "content": "hello"}, "finish_reason": "stop"}],
}
CHAT_TOOL_BODY = {
    "choices": [
        {
            "index": 0,
            "message": {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "call_abc",
                        "type": "function",
                        "function": {"name": "open_app", "arguments": '{"name": "calc"}'},
                    }
                ],
            },
            "finish_reason": "tool_calls",
        }
    ]
}
RESP_BODY = {
    "id": "resp_1",
    "status": "completed",
    "output": [
        {
            "type": "message",
            "role": "assistant",
            "content": [{"type": "output_text", "text": "resp hello"}],
        }
    ],
}
RESP_TOOL_BODY = {
    "id": "resp_2",
    "status": "completed",
    "output": [
        {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "calling"}]},
        {
            "type": "function_call",
            "id": "fc_1",
            "call_id": "call_77",
            "name": "open_app",
            "arguments": '{"name": "calc"}',
        },
    ],
}
GEMINI_BODY = {"candidates": [{"content": {"role": "model", "parts": [{"text": "gem hello"}]}, "finishReason": "STOP"}]}
GEMINI_TOOL_BODY = {
    "candidates": [
        {
            "content": {
                "role": "model",
                "parts": [
                    {"text": "calling"},
                    {"functionCall": {"name": "open_app", "args": {"name": "calc"}}},
                ],
            },
            "finishReason": "STOP",
        }
    ]
}
BASE_TOOL = {
    "type": "function",
    "function": {
        "name": "open_app",
        "description": "Open an application",
        "parameters": {"type": "object", "properties": {"name": {"type": "string"}}, "required": ["name"]},
    },
}


def make_client(srv: ScriptedServer, base_path: str = "/v1", **overrides) -> LLMClient:
    from tests.test_llm_support import DictStore

    overrides.setdefault("base_url", srv.url(base_path))
    return LLMClient(DictStore(make_config(**overrides)))


def sse_frame(obj) -> str:
    return "data: " + json.dumps(obj, ensure_ascii=False) + "\n\n"


# ===========================================================================
# chat: complete
# ===========================================================================


def test_chat_complete_happy_path_and_request(server: ScriptedServer):
    server.add(CHAT_PATH, {"json": CHAT_BODY})
    client = make_client(server, api_key="sk-test-key")
    result = run(client.complete([{"role": "user", "content": "hi"}], max_tokens=123, label="fast"))
    assert result.content == "hello"
    assert result.tool_calls == []
    assert result.streamed is False
    assert len(server.requests) == 1
    req = server.requests[0]
    assert req["method"] == "POST"
    assert req["path"] == CHAT_PATH
    assert req["json"]["model"] == "test-model"
    assert req["json"]["messages"] == [{"role": "user", "content": "hi"}]
    assert req["json"]["max_tokens"] == 123
    assert req["json"]["reasoning_effort"] == "none"
    assert req["json"]["stream"] is False
    assert "tools" not in req["json"]
    assert "tool_choice" not in req["json"]
    assert "response_format" not in req["json"]
    assert req["headers"]["authorization"] == "Bearer sk-test-key"
    assert "application/json" in req["headers"]["content-type"]


def test_chat_complete_tool_calls_round_trip(server: ScriptedServer):
    server.add(CHAT_PATH, {"json": CHAT_TOOL_BODY})
    client = make_client(server)
    result = run(
        client.complete(
            [{"role": "user", "content": "open calc"}],
            tools=[BASE_TOOL],
            tool_choice="required",
            response_format={"type": "json_object"},
        )
    )
    assert result.content == ""
    assert result.tool_calls == [
        {
            "id": "call_abc",
            "type": "function",
            "function": {"name": "open_app", "arguments": '{"name": "calc"}'},
        }
    ]
    body = server.requests[0]["json"]
    assert body["tools"] == [BASE_TOOL]
    assert body["tool_choice"] == "required"
    assert body["response_format"] == {"type": "json_object"}


def test_chat_complete_defaults_tool_choice_to_auto(server: ScriptedServer):
    server.add(CHAT_PATH, {"json": CHAT_BODY})
    client = make_client(server)
    run(client.complete([{"role": "user", "content": "x"}], tools=[BASE_TOOL]))
    body = server.requests[0]["json"]
    assert body["tools"] == [BASE_TOOL]
    assert body["tool_choice"] == "auto"


def test_chat_complete_slow_label_reasoning_and_budget(server: ScriptedServer):
    server.add(CHAT_PATH, {"json": CHAT_BODY})
    client = make_client(server)
    run(client.complete([{"role": "user", "content": "x"}], max_tokens=500, label="slow"))
    body = server.requests[0]["json"]
    assert body["reasoning_effort"] == "low"
    assert body["max_tokens"] == 2048


def test_chat_complete_configured_reasoning_effort(server: ScriptedServer):
    server.add(CHAT_PATH, {"json": CHAT_BODY})
    client = make_client(server, reasoningEffort="high")
    run(client.complete([{"role": "user", "content": "x"}], label="slow"))
    assert server.requests[0]["json"]["reasoning_effort"] == "high"


def test_chat_complete_sends_extra_headers(server: ScriptedServer):
    server.add(CHAT_PATH, {"json": CHAT_BODY})
    client = make_client(server, extraHeaders={"X-Custom": "custom-value", "X-Num": 7})
    run(client.complete([{"role": "user", "content": "x"}]))
    headers = server.requests[0]["headers"]
    assert headers["x-custom"] == "custom-value"
    assert headers["x-num"] == "7"


def test_chat_complete_opencode_headers_from_key_prefix(server: ScriptedServer):
    server.add(CHAT_PATH, {"json": CHAT_BODY})
    client = make_client(server, api_key="oc_sk_live_123")
    run(client.complete([{"role": "user", "content": "x"}]))
    headers = server.requests[0]["headers"]
    assert headers["x-opencode-session"] == client._gateway_session
    assert headers["x-skydive-session-id"] == client._gateway_session
    assert headers["x-opencode-session"] == headers["x-skydive-session-id"]
    assert headers["authorization"] == "Bearer oc_sk_live_123"


def test_chat_complete_non_opencode_has_no_session_headers(server: ScriptedServer):
    server.add(CHAT_PATH, {"json": CHAT_BODY})
    client = make_client(server, api_key="sk-plain")
    run(client.complete([{"role": "user", "content": "x"}]))
    headers = server.requests[0]["headers"]
    assert "x-opencode-session" not in headers
    assert "x-skydive-session-id" not in headers


def test_chat_complete_openrouter_provider_headers(server: ScriptedServer):
    server.add(CHAT_PATH, {"json": CHAT_BODY})
    client = make_client(server, provider="openrouter", api_key="sk-or-1")
    run(client.complete([{"role": "user", "content": "x"}]))
    headers = server.requests[0]["headers"]
    assert headers["http-referer"] == "https://reskydive.app"
    assert headers["x-title"] == "Reskydive"


def test_chat_complete_error_object_in_200_body(server: ScriptedServer):
    server.add(CHAT_PATH, {"json": {"error": {"message": "bad key"}}})
    client = make_client(server)
    with pytest.raises(LLMError, match="bad key") as excinfo:
        run(client.complete([{"role": "user", "content": "x"}]))
    assert excinfo.value.kind != "tool_declaration"


def test_chat_complete_non_json_200_body(server: ScriptedServer):
    server.add(CHAT_PATH, {"text": "not json at all"})
    client = make_client(server)
    with pytest.raises(LLMError, match="合法 JSON") as excinfo:
        run(client.complete([{"role": "user", "content": "x"}]))
    assert excinfo.value.kind == "protocol"
    assert excinfo.value.status == 200


def test_chat_complete_missing_choices(server: ScriptedServer):
    server.add(CHAT_PATH, {"json": {"id": "x"}})
    client = make_client(server)
    with pytest.raises(LLMError, match="choices"):
        run(client.complete([{"role": "user", "content": "x"}]))


def test_chat_complete_tool_declaration_error_not_retried(server: ScriptedServer):
    server.add(CHAT_PATH, [{"status": 400, "text": '{"error":{"message":"tools is not supported"}}'}])
    client = make_client(server)
    with pytest.raises(LLMError) as excinfo:
        run(client.complete([{"role": "user", "content": "x"}], tools=[BASE_TOOL]))
    assert excinfo.value.kind == "tool_declaration"
    assert excinfo.value.tool_error is True
    assert excinfo.value.status == 400
    assert len(server.requests) == 1


def test_chat_complete_401_not_retried(server: ScriptedServer):
    server.add(CHAT_PATH, [{"status": 401, "text": "invalid api key"}])
    client = make_client(server)
    with pytest.raises(LLMError) as excinfo:
        run(client.complete([{"role": "user", "content": "x"}]))
    assert excinfo.value.kind == "http"
    assert excinfo.value.retryable is False
    assert len(server.requests) == 1


def test_chat_complete_error_redacts_api_key(server: ScriptedServer):
    server.add(CHAT_PATH, [{"status": 401, "text": "bad key sk-secret-echo"}])
    client = make_client(server, api_key="sk-secret-echo")
    with pytest.raises(LLMError) as excinfo:
        run(client.complete([{"role": "user", "content": "x"}]))
    assert "sk-secret-echo" not in str(excinfo.value)
    assert "***" in str(excinfo.value)


def test_chat_complete_400_plain_not_retried_and_not_tool_error(server: ScriptedServer):
    server.add(CHAT_PATH, [{"status": 400, "text": "bad request"}])
    client = make_client(server)
    with pytest.raises(LLMError) as excinfo:
        run(client.complete([{"role": "user", "content": "x"}]))
    assert excinfo.value.kind == "http"
    assert excinfo.value.tool_error is False
    assert len(server.requests) == 1


@pytest.mark.parametrize("status", [429, 500, 502, 503])
def test_chat_complete_retries_retryable_status_then_succeeds(server: ScriptedServer, status):
    server.add(CHAT_PATH, [{"status": status, "text": "transient"}, {"json": CHAT_BODY}])
    client = make_client(server)
    result = run(client.complete([{"role": "user", "content": "x"}]))
    assert result.content == "hello"
    assert len(server.requests) == 2


@pytest.mark.parametrize("status", [429, 500])
def test_chat_complete_retries_only_once(server: ScriptedServer, status):
    server.add(CHAT_PATH, [{"status": status, "text": "still failing"}, {"status": status, "text": "again"}])
    client = make_client(server)
    with pytest.raises(LLMError) as excinfo:
        run(client.complete([{"role": "user", "content": "x"}]))
    assert excinfo.value.status == status
    assert excinfo.value.retryable is True
    assert len(server.requests) == 2


def test_chat_complete_retries_network_drop(server: ScriptedServer):
    server.add(CHAT_PATH, [{"drop": True}, {"json": CHAT_BODY}])
    client = make_client(server)
    result = run(client.complete([{"role": "user", "content": "x"}]))
    assert result.content == "hello"
    assert len(server.requests) == 2


def test_chat_complete_network_error_after_retry(server: ScriptedServer):
    server.add(CHAT_PATH, [{"drop": True}, {"drop": True}])
    client = make_client(server)
    with pytest.raises(LLMError, match="LLM 网络错误") as excinfo:
        run(client.complete([{"role": "user", "content": "x"}]))
    assert excinfo.value.kind == "network"
    assert len(server.requests) == 2


def test_chat_complete_timeout_is_retried(server: ScriptedServer):
    server.add(CHAT_PATH, [{"delay": 0.5, "json": CHAT_BODY}, {"json": CHAT_BODY}])
    client = make_client(server)
    client._timeout = lambda: httpx.Timeout(0.2, connect=0.2)
    result = run(client.complete([{"role": "user", "content": "x"}]))
    assert result.content == "hello"
    assert len(server.requests) == 2


def test_chat_complete_timeout_error_after_retry(server: ScriptedServer):
    server.add(CHAT_PATH, [{"delay": 0.5, "json": CHAT_BODY}, {"delay": 0.5, "json": CHAT_BODY}])
    client = make_client(server)
    client._timeout = lambda: httpx.Timeout(0.15, connect=0.15)
    with pytest.raises(LLMError, match="LLM 网络错误") as excinfo:
        run(client.complete([{"role": "user", "content": "x"}]))
    assert excinfo.value.kind == "network"
    assert len(server.requests) == 2


def test_chat_complete_connection_refused():
    client = LLMClient(
        __import__("tests.test_llm_support", fromlist=["DictStore"]).DictStore(
            make_config(base_url=unused_local_url() + "/v1")
        )
    )
    with pytest.raises(LLMError, match="LLM 网络错误") as excinfo:
        run(client.complete([{"role": "user", "content": "x"}]))
    assert excinfo.value.kind == "network"


def test_chat_complete_missing_model_is_config_error(server: ScriptedServer):
    client = make_client(server, model="")
    with pytest.raises(LLMError) as excinfo:
        run(client.complete([{"role": "user", "content": "x"}]))
    assert excinfo.value.kind == "config"
    assert "模型" in str(excinfo.value)
    assert server.requests == []


def test_chat_complete_missing_api_key_is_config_error():
    from tests.test_llm_support import DictStore

    # A remote provider still requires a key. Loopback/local providers
    # (Ollama/LM Studio) are allowed to omit it; tested separately.
    client = LLMClient(DictStore(make_config(base_url="https://api.example.com/v1", api_key="")))
    with pytest.raises(LLMError) as excinfo:
        run(client.complete([{"role": "user", "content": "x"}]))
    assert excinfo.value.kind == "config"
    assert "API Key" in str(excinfo.value)


def test_chat_complete_missing_base_url_is_config_error():
    from tests.test_llm_support import DictStore

    client = LLMClient(DictStore(make_config(base_url="")))
    with pytest.raises(LLMError) as excinfo:
        run(client.complete([{"role": "user", "content": "x"}]))
    assert excinfo.value.kind == "config"
    assert "Base URL" in str(excinfo.value)


def test_chat_complete_chat_completions_base_used_as_is(server: ScriptedServer):
    server.add(CHAT_PATH, {"json": CHAT_BODY})
    from tests.test_llm_support import DictStore

    client = LLMClient(DictStore(make_config(base_url=server.url(CHAT_PATH))))
    result = run(client.complete([{"role": "user", "content": "x"}]))
    assert result.content == "hello"
    assert server.requests[0]["path"] == CHAT_PATH


# ===========================================================================
# chat: stream
# ===========================================================================


def test_chat_stream_sse_text_deltas(server: ScriptedServer):
    server.add(CHAT_PATH, {"sse": [chat_delta("Hello "), chat_delta("world"), SSE_DONE]})
    client = make_client(server)
    deltas: list[str] = []
    result = run(
        client.stream(
            [{"role": "user", "content": "hi"}],
            on_delta=deltas.append,
            tools=[BASE_TOOL],
            tool_choice="auto",
            label="fast",
        )
    )
    assert result.content == "Hello world"
    assert result.tool_calls == []
    assert result.streamed is True
    assert deltas == ["Hello ", "world"]
    body = server.requests[0]["json"]
    assert body["stream"] is True
    assert body["tools"] == [BASE_TOOL]
    assert body["tool_choice"] == "auto"
    assert body["reasoning_effort"] == "none"


def test_chat_stream_without_callback_still_returns_content(server: ScriptedServer):
    server.add(CHAT_PATH, {"sse": [chat_delta("abc"), chat_delta("def"), SSE_DONE]})
    client = make_client(server)
    result = run(client.stream([{"role": "user", "content": "hi"}]))
    assert result.content == "abcdef"
    assert result.streamed is True


def test_chat_stream_tool_call_deltas(server: ScriptedServer):
    frames = [
        {
            "choices": [
                {
                    "index": 0,
                    "delta": {
                        "tool_calls": [
                            {
                                "index": 0,
                                "id": "call_1",
                                "type": "function",
                                "function": {"name": "open_app", "arguments": ""},
                            }
                        ]
                    },
                }
            ]
        },
        {"choices": [{"index": 0, "delta": {"tool_calls": [{"index": 0, "function": {"arguments": '{"name":'}}]}}]},
        {"choices": [{"index": 0, "delta": {"tool_calls": [{"index": 0, "function": {"arguments": '"calc"}'}}]}}]},
        {"choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}]},
    ]
    server.add(CHAT_PATH, {"sse": [*frames, SSE_DONE]})
    client = make_client(server)
    tool_events: list[dict] = []
    result = run(
        client.stream(
            [{"role": "user", "content": "open calc"}],
            on_tool_delta=tool_events.append,
        )
    )
    assert result.content == ""
    assert result.tool_calls == [
        {
            "id": "call_1",
            "type": "function",
            "function": {"name": "open_app", "arguments": '{"name":"calc"}'},
        }
    ]
    assert len(tool_events) == 3
    assert tool_events[0] == {"index": 0, "id": "call_1", "name": "open_app", "arguments_delta": ""}
    assert "".join(e["arguments_delta"] for e in tool_events) == '{"name":"calc"}'
    assert all(e["id"] == "call_1" and e["name"] == "open_app" for e in tool_events)


def test_chat_stream_tool_calls_via_message_field(server: ScriptedServer):
    frame = {
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "tool_calls": CHAT_TOOL_BODY["choices"][0]["message"]["tool_calls"]},
            }
        ]
    }
    server.add(CHAT_PATH, {"sse": [frame, SSE_DONE]})
    client = make_client(server)
    result = run(client.stream([{"role": "user", "content": "x"}]))
    assert result.tool_calls[0]["id"] == "call_abc"
    assert result.tool_calls[0]["function"]["name"] == "open_app"


def test_chat_stream_ignores_malformed_frames(server: ScriptedServer):
    frames = [
        ": keep-alive\n\n",
        "event: ping\n\n",
        "data: {not json\n\n",
        "data: 123\n\n",
        "data: [1, 2]\n\n",
        "data: \n\n",
        sse_data({"choices": []}),
        chat_delta("ok"),
        SSE_DONE,
    ]
    server.add(CHAT_PATH, {"sse": frames})
    client = make_client(server)
    deltas: list[str] = []
    result = run(client.stream([{"role": "user", "content": "x"}], on_delta=deltas.append))
    assert result.content == "ok"
    assert deltas == ["ok"]


def test_chat_stream_handles_content_parts_in_delta(server: ScriptedServer):
    frame = {
        "choices": [{"index": 0, "delta": {"content": [{"type": "text", "text": "a"}, {"type": "text", "text": "b"}]}}]
    }
    server.add(CHAT_PATH, {"sse": [frame, SSE_DONE]})
    client = make_client(server)
    result = run(client.stream([{"role": "user", "content": "x"}]))
    assert result.content == "ab"


def test_chat_stream_error_object_in_sse(server: ScriptedServer):
    server.add(CHAT_PATH, {"sse": [sse_data({"error": {"message": "stream broke"}}), SSE_DONE]})
    client = make_client(server)
    with pytest.raises(LLMError, match="LLM 流式返回错误：stream broke"):
        run(client.stream([{"role": "user", "content": "x"}]))


def test_chat_stream_content_type_json_with_plain_json_body(server: ScriptedServer):
    server.add(CHAT_PATH, {"json": CHAT_BODY})
    client = make_client(server)
    deltas: list[str] = []
    result = run(client.stream([{"role": "user", "content": "x"}], on_delta=deltas.append))
    assert result.content == "hello"
    assert result.streamed is False
    assert deltas == ["hello"]
    assert server.requests[0]["json"]["stream"] is True


def test_chat_stream_content_type_json_but_sse_text_body(server: ScriptedServer):
    body = sse_data(chat_delta("sse-in-json")) + SSE_DONE
    server.add(CHAT_PATH, {"text": body, "content_type": "application/json"})
    client = make_client(server)
    deltas: list[str] = []
    result = run(client.stream([{"role": "user", "content": "x"}], on_delta=deltas.append))
    assert result.content == "sse-in-json"
    assert result.streamed is True
    assert deltas == ["sse-in-json"]


def test_chat_stream_200_unparseable_body(server: ScriptedServer):
    server.add(CHAT_PATH, {"text": "garbage that is neither json nor sse"})
    client = make_client(server)
    with pytest.raises(LLMError, match="无法解析") as excinfo:
        run(client.stream([{"role": "user", "content": "x"}]))
    assert excinfo.value.kind == "protocol"
    assert len(server.requests) == 1


@pytest.mark.parametrize("status", [400, 404, 405, 422])
def test_chat_stream_falls_back_to_nonstream_on_stream_unsupported(server: ScriptedServer, status):
    server.add(CHAT_PATH, [{"status": status, "text": "stream unsupported"}, {"json": CHAT_BODY}])
    client = make_client(server)
    result = run(client.stream([{"role": "user", "content": "x"}]))
    assert result.content == "hello"
    assert result.streamed is False
    assert len(server.requests) == 2
    assert server.requests[0]["json"]["stream"] is True
    assert server.requests[1]["json"]["stream"] is False


def test_chat_stream_fallback_emits_full_text_once(server: ScriptedServer):
    server.add(CHAT_PATH, [{"status": 400, "text": "no stream"}, {"json": CHAT_BODY}])
    client = make_client(server)
    deltas: list[str] = []
    result = run(client.stream([{"role": "user", "content": "x"}], on_delta=deltas.append))
    assert result.content == "hello"
    assert deltas == ["hello"]


def test_chat_stream_fallback_emits_tool_deltas_once(server: ScriptedServer):
    server.add(CHAT_PATH, [{"status": 400, "text": "no stream"}, {"json": CHAT_TOOL_BODY}])
    client = make_client(server)
    events: list[dict] = []
    result = run(client.stream([{"role": "user", "content": "x"}], on_tool_delta=events.append))
    assert result.tool_calls[0]["id"] == "call_abc"
    assert events == [
        {
            "index": 0,
            "id": "call_abc",
            "name": "open_app",
            "arguments_delta": '{"name": "calc"}',
            "final": True,
        }
    ]


def test_chat_stream_400_tool_declaration_does_not_fallback(server: ScriptedServer):
    server.add(CHAT_PATH, [{"status": 400, "text": '{"error":{"message":"tools is not supported"}}'}])
    client = make_client(server)
    with pytest.raises(LLMError) as excinfo:
        run(client.stream([{"role": "user", "content": "x"}], tools=[BASE_TOOL]))
    assert excinfo.value.kind == "tool_declaration"
    assert excinfo.value.tool_error is True
    assert len(server.requests) == 1


def test_chat_stream_fallback_failure_raises_nonstream_http_error(server: ScriptedServer):
    server.add(CHAT_PATH, [{"status": 400, "text": "stream no"}, {"status": 400, "text": "nonstream no"}])
    client = make_client(server)
    with pytest.raises(LLMError, match="HTTP 400") as excinfo:
        run(client.stream([{"role": "user", "content": "x"}]))
    # The non-stream fallback reports the provider's non-stream error as an HTTP error.
    assert excinfo.value.kind == "http"
    assert excinfo.value.status == 400
    assert len(server.requests) == 2


@pytest.mark.parametrize("status", [429, 500, 503])
def test_chat_stream_retries_retryable_status_then_succeeds(server: ScriptedServer, status):
    server.add(CHAT_PATH, [{"status": status, "text": "transient"}, {"sse": [chat_delta("ok"), SSE_DONE]}])
    client = make_client(server)
    deltas: list[str] = []
    result = run(client.stream([{"role": "user", "content": "x"}], on_delta=deltas.append))
    assert result.content == "ok"
    assert deltas == ["ok"]
    assert len(server.requests) == 2
    assert all(r["json"]["stream"] is True for r in server.requests)


def test_chat_stream_retries_network_drop_then_succeeds(server: ScriptedServer):
    server.add(CHAT_PATH, [{"drop": True}, {"sse": [chat_delta("ok"), SSE_DONE]}])
    client = make_client(server)
    result = run(client.stream([{"role": "user", "content": "x"}]))
    assert result.content == "ok"
    assert len(server.requests) == 2


def test_chat_stream_transient_error_retried_once_only(server: ScriptedServer):
    server.add(
        CHAT_PATH, [{"status": 500, "text": "x"}, {"status": 500, "text": "y"}, {"sse": [chat_delta("late"), SSE_DONE]}]
    )
    client = make_client(server)
    with pytest.raises(LLMError) as excinfo:
        run(client.stream([{"role": "user", "content": "x"}]))
    assert excinfo.value.status == 500
    assert len(server.requests) == 2


def test_chat_stream_401_not_retried(server: ScriptedServer):
    server.add(CHAT_PATH, [{"status": 401, "text": "unauthorized"}])
    client = make_client(server)
    with pytest.raises(LLMError) as excinfo:
        run(client.stream([{"role": "user", "content": "x"}]))
    assert excinfo.value.kind == "http"
    assert len(server.requests) == 1


def test_chat_stream_timeout_retried_then_succeeds(server: ScriptedServer):
    server.add(
        CHAT_PATH, [{"delay": 0.5, "sse": [chat_delta("late"), SSE_DONE]}, {"sse": [chat_delta("ok"), SSE_DONE]}]
    )
    client = make_client(server)
    client._timeout = lambda: httpx.Timeout(0.2, connect=0.2)
    result = run(client.stream([{"role": "user", "content": "x"}]))
    assert result.content == "ok"
    assert len(server.requests) == 2


def test_chat_stream_empty_sse_falls_back_to_nonstream(server: ScriptedServer):
    server.add(CHAT_PATH, [{"sse": [": only comment\n\n", SSE_DONE]}, {"json": CHAT_BODY}])
    client = make_client(server)
    result = run(client.stream([{"role": "user", "content": "x"}]))
    assert result.content == "hello"
    assert len(server.requests) == 2
    assert server.requests[1]["json"]["stream"] is False


# ===========================================================================
# openai-responses: complete
# ===========================================================================


def test_responses_complete_happy_path_and_request(server: ScriptedServer):
    server.add(RESP_PATH, {"json": RESP_BODY})
    client = make_client(server, protocol="openai-responses")
    result = run(
        client.complete(
            [{"role": "system", "content": "be terse"}, {"role": "user", "content": "hi"}],
            max_tokens=111,
            label="fast",
        )
    )
    assert result.content == "resp hello"
    assert result.tool_calls == []
    assert result.streamed is False
    assert len(server.requests) == 1
    req = server.requests[0]
    assert req["path"] == RESP_PATH
    assert req["headers"]["authorization"] == "Bearer sk-test-key"
    body = req["json"]
    assert body["model"] == "test-model"
    assert body["instructions"] == "be terse"
    assert body["max_output_tokens"] == 111
    assert body["stream"] is False
    assert body["input"] == [{"type": "message", "role": "user", "content": [{"type": "input_text", "text": "hi"}]}]
    assert "tools" not in body
    assert "reasoning" not in body
    assert "text" not in body


def test_responses_complete_auto_detected_from_responses_base(server: ScriptedServer):
    server.add(RESP_PATH, {"json": RESP_BODY})
    from tests.test_llm_support import DictStore

    client = LLMClient(DictStore(make_config(base_url=server.url(RESP_PATH))))
    assert client.resolved_protocol() == "openai-responses"
    result = run(client.complete([{"role": "user", "content": "hi"}]))
    assert result.content == "resp hello"
    assert server.requests[0]["path"] == RESP_PATH


def test_responses_complete_function_call_becomes_tool_call(server: ScriptedServer):
    server.add(RESP_PATH, {"json": RESP_TOOL_BODY})
    client = make_client(server, protocol="openai-responses")
    result = run(
        client.complete(
            [
                {"role": "user", "content": "open calc"},
                {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        {"id": "c1", "type": "function", "function": {"name": "open_app", "arguments": "{}"}}
                    ],
                },
                {"role": "tool", "tool_call_id": "c1", "content": '{"ok": true}'},
                {"role": "developer", "content": "dev rules"},
            ],
            tools=[BASE_TOOL],
            tool_choice={"type": "function", "function": {"name": "open_app"}},
            response_format={"type": "json_object"},
            label="slow",
        )
    )
    assert result.content == "calling"
    assert result.tool_calls == [
        {
            "id": "call_77",
            "type": "function",
            "function": {"name": "open_app", "arguments": '{"name": "calc"}'},
        }
    ]
    body = server.requests[0]["json"]
    assert body["instructions"] == "dev rules"
    assert body["input"] == [
        {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "open calc"}]},
        {"type": "function_call", "call_id": "c1", "name": "open_app", "arguments": "{}"},
        {"type": "function_call_output", "call_id": "c1", "output": '{"ok": true}'},
    ]
    assert body["tools"] == [
        {
            "type": "function",
            "name": "open_app",
            "description": "Open an application",
            "parameters": BASE_TOOL["function"]["parameters"],
        }
    ]
    assert body["tool_choice"] == {"type": "function", "name": "open_app"}
    assert body["text"] == {"format": {"type": "json_object"}}
    assert body["reasoning"] == {"effort": "low"}
    assert body["max_output_tokens"] == 2048


def test_responses_complete_missing_model_config_error(server: ScriptedServer):
    client = make_client(server, protocol="openai-responses", model="")
    with pytest.raises(LLMError, match="模型") as excinfo:
        run(client.complete([{"role": "user", "content": "x"}]))
    assert excinfo.value.kind == "config"
    assert server.requests == []


def test_responses_complete_500_then_success(server: ScriptedServer):
    server.add(RESP_PATH, [{"status": 500, "text": "oops"}, {"json": RESP_BODY}])
    client = make_client(server, protocol="openai-responses")
    result = run(client.complete([{"role": "user", "content": "x"}]))
    assert result.content == "resp hello"
    assert len(server.requests) == 2


def test_responses_complete_400_error(server: ScriptedServer):
    server.add(RESP_PATH, [{"status": 400, "text": '{"error":{"message":"bad input"}}'}])
    client = make_client(server, protocol="openai-responses")
    with pytest.raises(LLMError, match="bad input") as excinfo:
        run(client.complete([{"role": "user", "content": "x"}]))
    assert excinfo.value.status == 400
    assert excinfo.value.kind == "http"
    assert len(server.requests) == 1


def test_responses_complete_non_json_200(server: ScriptedServer):
    server.add(RESP_PATH, {"text": "<html>nope</html>"})
    client = make_client(server, protocol="openai-responses")
    with pytest.raises(LLMError, match="合法 JSON") as excinfo:
        run(client.complete([{"role": "user", "content": "x"}]))
    assert excinfo.value.kind == "protocol"


def test_responses_complete_error_object_in_200_body(server: ScriptedServer):
    server.add(RESP_PATH, {"json": {"error": {"message": "quota"}}})
    client = make_client(server, protocol="openai-responses")
    with pytest.raises(LLMError, match="quota"):
        run(client.complete([{"role": "user", "content": "x"}]))


def test_responses_complete_network_error_after_retry(server: ScriptedServer):
    server.add(RESP_PATH, [{"drop": True}, {"drop": True}])
    client = make_client(server, protocol="openai-responses")
    with pytest.raises(LLMError, match="网络错误") as excinfo:
        run(client.complete([{"role": "user", "content": "x"}]))
    assert excinfo.value.kind == "network"
    assert len(server.requests) == 2


# ===========================================================================
# openai-responses: stream
# ===========================================================================


def _responses_text_frames() -> list[dict]:
    return [
        {"type": "response.output_text.delta", "delta": "Hel"},
        {"type": "response.output_text.delta", "delta": "lo"},
        {"type": "response.completed", "response": RESP_BODY},
    ]


def test_responses_stream_sse_text_deltas(server: ScriptedServer):
    server.add(RESP_PATH, {"sse": [*_responses_text_frames(), SSE_DONE]})
    client = make_client(server, protocol="openai-responses")
    deltas: list[str] = []
    result = run(client.stream([{"role": "user", "content": "hi"}], on_delta=deltas.append, max_tokens=64))
    assert result.content == "Hello"
    assert result.tool_calls == []
    assert result.streamed is True
    assert deltas == ["Hel", "lo"]
    body = server.requests[0]["json"]
    assert body["stream"] is True
    assert body["max_output_tokens"] == 64
    assert "reasoning" not in body


def test_responses_stream_tool_call_deltas_and_completed_output(server: ScriptedServer):
    completed = {
        "id": "resp_t",
        "status": "completed",
        "output": [
            {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "Hello"}]},
            {
                "type": "function_call",
                "id": "fc_1",
                "call_id": "call_9",
                "name": "open_app",
                "arguments": '{"name":"calc"}',
            },
        ],
    }
    frames = [
        {"type": "response.output_item.added", "output_index": 0, "item": {"type": "message", "role": "assistant"}},
        {"type": "response.output_text.delta", "delta": "Hel"},
        {"type": "response.output_text.delta", "delta": "lo"},
        {
            "type": "response.output_item.added",
            "output_index": 1,
            "item": {"type": "function_call", "id": "fc_1", "call_id": "call_9", "name": "open_app", "arguments": ""},
        },
        {"type": "response.function_call_arguments.delta", "item_id": "fc_1", "output_index": 1, "delta": '{"name":'},
        {"type": "response.function_call_arguments.delta", "item_id": "fc_1", "output_index": 1, "delta": '"calc"}'},
        {
            "type": "response.output_item.done",
            "output_index": 1,
            "item": {
                "type": "function_call",
                "id": "fc_1",
                "call_id": "call_9",
                "name": "open_app",
                "arguments": '{"name":"calc"}',
            },
        },
        {"type": "response.completed", "response": completed},
    ]
    server.add(RESP_PATH, {"sse": [*[sse_data(f) for f in frames], SSE_DONE]})
    client = make_client(server, protocol="openai-responses")
    deltas: list[str] = []
    tool_events: list[dict] = []
    result = run(
        client.stream(
            [{"role": "user", "content": "open calc"}],
            on_delta=deltas.append,
            on_tool_delta=tool_events.append,
            tools=[BASE_TOOL],
        )
    )
    assert result.content == "Hello"
    assert result.streamed is True
    assert result.tool_calls == [
        {
            "id": "call_9",
            "type": "function",
            "function": {"name": "open_app", "arguments": '{"name":"calc"}'},
        }
    ]
    assert deltas == ["Hel", "lo"]
    assert tool_events[0] == {"index": 1, "id": "call_9", "name": "open_app", "arguments_delta": ""}
    args = "".join(e["arguments_delta"] for e in tool_events if not e.get("final"))
    assert args == '{"name":"calc"}'
    assert all(e["id"] == "call_9" for e in tool_events)
    body = server.requests[0]["json"]
    assert body["tools"][0]["name"] == "open_app"
    # tools alone are enough for the Responses API; tool_choice is omitted unless provided.
    assert "tool_choice" not in body


def test_responses_stream_uses_output_item_done_when_no_completed(server: ScriptedServer):
    frames = [
        {"type": "response.output_text.delta", "delta": "Hi"},
        {
            "type": "response.output_item.done",
            "output_index": 1,
            "item": {"type": "function_call", "call_id": "call_5", "name": "act", "arguments": "{}"},
        },
    ]
    server.add(RESP_PATH, {"sse": [sse_data(f) for f in frames] + [SSE_DONE]})
    client = make_client(server, protocol="openai-responses")
    result = run(client.stream([{"role": "user", "content": "x"}]))
    assert result.content == "Hi"
    assert result.tool_calls == [{"id": "call_5", "type": "function", "function": {"name": "act", "arguments": "{}"}}]
    assert result.streamed is True


def test_responses_stream_tool_call_from_deltas_only(server: ScriptedServer):
    frames = [
        {
            "type": "response.output_item.added",
            "output_index": 0,
            "item": {"type": "function_call", "id": "fc_2", "call_id": "call_2", "name": "search", "arguments": ""},
        },
        {"type": "response.function_call_arguments.delta", "item_id": "fc_2", "output_index": 0, "delta": '{"q":'},
        {"type": "response.function_call_arguments.delta", "item_id": "fc_2", "output_index": 0, "delta": '"x"}'},
        {
            "type": "response.function_call_arguments.done",
            "item_id": "fc_2",
            "output_index": 0,
            "arguments": '{"q":"x"}',
        },
    ]
    server.add(RESP_PATH, {"sse": [sse_data(f) for f in frames] + [SSE_DONE]})
    client = make_client(server, protocol="openai-responses")
    result = run(client.stream([{"role": "user", "content": "x"}]))
    assert result.content == ""
    assert result.tool_calls == [
        {"id": "call_2", "type": "function", "function": {"name": "search", "arguments": '{"q":"x"}'}}
    ]


def test_responses_stream_output_text_done_fallback(server: ScriptedServer):
    frames = [
        {"type": "response.output_text.done", "text": "final text"},
        {
            "type": "response.completed",
            "response": {"output": [{"type": "message", "content": [{"type": "output_text", "text": "final text"}]}]},
        },
    ]
    server.add(RESP_PATH, {"sse": [sse_data(f) for f in frames] + [SSE_DONE]})
    client = make_client(server, protocol="openai-responses")
    deltas: list[str] = []
    result = run(client.stream([{"role": "user", "content": "x"}], on_delta=deltas.append))
    assert result.content == "final text"
    assert deltas == ["final text"]


def test_responses_stream_error_event(server: ScriptedServer):
    server.add(RESP_PATH, {"sse": [sse_data({"type": "error", "error": {"message": "bad event"}}), SSE_DONE]})
    client = make_client(server, protocol="openai-responses")
    with pytest.raises(LLMError, match="LLM 流式返回错误：bad event"):
        run(client.stream([{"role": "user", "content": "x"}]))


def test_responses_stream_failed_event(server: ScriptedServer):
    frame = {"type": "response.failed", "response": {"error": {"message": "server exploded"}}}
    server.add(RESP_PATH, {"sse": [sse_data(frame), SSE_DONE]})
    client = make_client(server, protocol="openai-responses")
    with pytest.raises(LLMError, match="server exploded"):
        run(client.stream([{"role": "user", "content": "x"}]))


def test_responses_stream_empty_sse_falls_back_to_nonstream(server: ScriptedServer):
    server.add(RESP_PATH, [{"sse": [SSE_DONE]}, {"json": RESP_BODY}])
    client = make_client(server, protocol="openai-responses")
    result = run(client.stream([{"role": "user", "content": "x"}]))
    assert result.content == "resp hello"
    assert result.streamed is False
    assert len(server.requests) == 2
    assert server.requests[0]["json"]["stream"] is True
    assert server.requests[1]["json"]["stream"] is False


def test_responses_stream_completed_without_deltas_emits_once(server: ScriptedServer):
    server.add(RESP_PATH, {"sse": [sse_data({"type": "response.completed", "response": RESP_BODY}), SSE_DONE]})
    client = make_client(server, protocol="openai-responses")
    deltas: list[str] = []
    result = run(client.stream([{"role": "user", "content": "x"}], on_delta=deltas.append))
    assert result.content == "resp hello"
    assert deltas == ["resp hello"]
    assert result.streamed is True


def test_responses_stream_nonstream_json_response(server: ScriptedServer):
    server.add(RESP_PATH, {"json": RESP_BODY})
    client = make_client(server, protocol="openai-responses")
    deltas: list[str] = []
    result = run(client.stream([{"role": "user", "content": "x"}], on_delta=deltas.append))
    assert result.content == "resp hello"
    assert result.streamed is False
    assert deltas == ["resp hello"]


def test_responses_stream_content_type_json_sse_text_body(server: ScriptedServer):
    text = "".join(sse_data(f) for f in _responses_text_frames()) + SSE_DONE
    server.add(RESP_PATH, {"text": text, "content_type": "application/json"})
    client = make_client(server, protocol="openai-responses")
    result = run(client.stream([{"role": "user", "content": "x"}]))
    assert result.content == "Hello"
    assert result.streamed is True


def test_responses_stream_200_garbage_body(server: ScriptedServer):
    server.add(RESP_PATH, {"text": "definitely not json"})
    client = make_client(server, protocol="openai-responses")
    with pytest.raises(LLMError, match="无法解析") as excinfo:
        run(client.stream([{"role": "user", "content": "x"}]))
    assert excinfo.value.kind == "protocol"
    assert len(server.requests) == 1


@pytest.mark.parametrize("status", [400, 404, 405, 422])
def test_responses_stream_falls_back_on_stream_unsupported(server: ScriptedServer, status):
    server.add(RESP_PATH, [{"status": status, "text": "no stream"}, {"json": RESP_BODY}])
    client = make_client(server, protocol="openai-responses")
    result = run(client.stream([{"role": "user", "content": "x"}]))
    assert result.content == "resp hello"
    assert result.streamed is False
    assert len(server.requests) == 2
    assert server.requests[1]["json"]["stream"] is False


def test_responses_stream_400_tool_declaration_not_fallback(server: ScriptedServer):
    server.add(RESP_PATH, [{"status": 400, "text": '{"error":{"message":"tool_choice not supported"}}'}])
    client = make_client(server, protocol="openai-responses")
    with pytest.raises(LLMError) as excinfo:
        run(client.stream([{"role": "user", "content": "x"}], tools=[BASE_TOOL]))
    assert excinfo.value.kind == "tool_declaration"
    assert len(server.requests) == 1


@pytest.mark.parametrize("status", [429, 502])
def test_responses_stream_retries_retryable_status(server: ScriptedServer, status):
    server.add(
        RESP_PATH,
        [{"status": status, "text": "later"}, {"sse": [sse_data(f) for f in _responses_text_frames()] + [SSE_DONE]}],
    )
    client = make_client(server, protocol="openai-responses")
    result = run(client.stream([{"role": "user", "content": "x"}]))
    assert result.content == "Hello"
    assert len(server.requests) == 2


def test_responses_stream_401_not_retried(server: ScriptedServer):
    server.add(RESP_PATH, [{"status": 401, "text": "nope"}])
    client = make_client(server, protocol="openai-responses")
    with pytest.raises(LLMError) as excinfo:
        run(client.stream([{"role": "user", "content": "x"}]))
    assert excinfo.value.status == 401
    assert len(server.requests) == 1


def test_responses_stream_network_error_final(server: ScriptedServer):
    server.add(RESP_PATH, [{"drop": True}, {"drop": True}])
    client = make_client(server, protocol="openai-responses")
    with pytest.raises(LLMError, match="网络错误") as excinfo:
        run(client.stream([{"role": "user", "content": "x"}]))
    assert excinfo.value.kind == "network"
    assert len(server.requests) == 2


# ===========================================================================
# gemini: complete
# ===========================================================================


def test_gemini_complete_happy_path_and_request(server: ScriptedServer):
    server.add(GEMINI_PATH, {"json": GEMINI_BODY})
    client = make_client(server, base_path=GEMINI_BASE, provider="google", api_key="AIza-key")
    assert client.resolved_protocol() == "gemini"
    result = run(
        client.complete(
            [{"role": "system", "content": "sys"}, {"role": "user", "content": "hi"}],
            max_tokens=100,
            label="fast",
        )
    )
    assert result.content == "gem hello"
    assert result.tool_calls == []
    assert result.streamed is False
    req = server.requests[0]
    assert req["path"] == GEMINI_PATH
    assert req["headers"]["x-goog-api-key"] == "AIza-key"
    assert "authorization" not in req["headers"]
    body = req["json"]
    assert body["contents"] == [{"role": "user", "parts": [{"text": "hi"}]}]
    assert body["systemInstruction"] == {"parts": [{"text": "sys"}]}
    assert body["generationConfig"] == {"maxOutputTokens": 100}
    assert "model" not in body
    assert "stream" not in body


def test_gemini_complete_with_explicit_protocol(server: ScriptedServer):
    server.add(GEMINI_PATH, {"json": GEMINI_BODY})
    client = make_client(server, base_path=GEMINI_BASE, protocol="gemini")
    result = run(client.complete([{"role": "user", "content": "hi"}]))
    assert result.content == "gem hello"


def test_gemini_complete_generate_content_base_used_as_is(server: ScriptedServer):
    from tests.test_llm_support import DictStore

    server.add(GEMINI_PATH, {"json": GEMINI_BODY})
    client = LLMClient(DictStore(make_config(base_url=server.url(GEMINI_PATH))))
    assert client.resolved_protocol() == "gemini"
    result = run(client.complete([{"role": "user", "content": "hi"}]))
    assert result.content == "gem hello"
    assert server.requests[0]["path"] == GEMINI_PATH


def test_gemini_complete_tools_and_function_call(server: ScriptedServer):
    server.add(GEMINI_PATH, {"json": GEMINI_TOOL_BODY})
    client = make_client(server, base_path=GEMINI_BASE, protocol="gemini")
    result = run(
        client.complete(
            [{"role": "user", "content": "open calc"}],
            tools=[BASE_TOOL],
            tool_choice={"type": "function", "function": {"name": "open_app"}},
            label="slow",
        )
    )
    assert result.content == "calling"
    assert result.tool_calls[0]["type"] == "function"
    assert result.tool_calls[0]["id"].startswith("call_")
    assert result.tool_calls[0]["function"]["name"] == "open_app"
    assert json.loads(result.tool_calls[0]["function"]["arguments"]) == {"name": "calc"}
    body = server.requests[0]["json"]
    assert body["tools"] == [
        {
            "functionDeclarations": [
                {
                    "name": "open_app",
                    "description": "Open an application",
                    "parameters": BASE_TOOL["function"]["parameters"],
                }
            ]
        }
    ]
    assert body["toolConfig"] == {"functionCallingConfig": {"mode": "ANY", "allowedFunctionNames": ["open_app"]}}
    assert body["generationConfig"]["maxOutputTokens"] == 2048


def test_gemini_complete_tool_choice_required(server: ScriptedServer):
    server.add(GEMINI_PATH, {"json": GEMINI_BODY})
    client = make_client(server, base_path=GEMINI_BASE, protocol="gemini")
    run(client.complete([{"role": "user", "content": "x"}], tools=[BASE_TOOL], tool_choice="required"))
    assert server.requests[0]["json"]["toolConfig"] == {"functionCallingConfig": {"mode": "ANY"}}


def test_gemini_complete_requires_model_in_endpoint(server: ScriptedServer):
    client = make_client(server, base_path=GEMINI_BASE, protocol="gemini", model="")
    with pytest.raises(LLMError, match="模型"):
        run(client.complete([{"role": "user", "content": "x"}]))
    assert server.requests == []


@pytest.mark.parametrize(
    "body",
    [
        {"promptFeedback": {"blockReason": "SAFETY"}},
        {"candidates": [{"finishReason": "SAFETY", "content": {"parts": []}}]},
        {"candidates": []},
    ],
)
def test_gemini_complete_blocked_or_empty_raises(server: ScriptedServer, body):
    server.add(GEMINI_PATH, {"json": body})
    client = make_client(server, base_path=GEMINI_BASE, protocol="gemini")
    with pytest.raises(LLMError) as excinfo:
        run(client.complete([{"role": "user", "content": "x"}]))
    assert excinfo.value.kind != "tool_declaration"
    assert len(server.requests) == 1


def test_gemini_complete_500_then_success(server: ScriptedServer):
    server.add(GEMINI_PATH, [{"status": 500, "text": "oops"}, {"json": GEMINI_BODY}])
    client = make_client(server, base_path=GEMINI_BASE, protocol="gemini")
    result = run(client.complete([{"role": "user", "content": "x"}]))
    assert result.content == "gem hello"
    assert len(server.requests) == 2


def test_gemini_complete_400_error(server: ScriptedServer):
    server.add(GEMINI_PATH, [{"status": 400, "text": '{"error":{"message":"API key not valid"}}'}])
    client = make_client(server, base_path=GEMINI_BASE, protocol="gemini", api_key="AIza-secret")
    with pytest.raises(LLMError, match="API key not valid") as excinfo:
        run(client.complete([{"role": "user", "content": "x"}]))
    assert excinfo.value.status == 400
    assert "AIza-secret" not in str(excinfo.value)
    assert len(server.requests) == 1


def test_gemini_complete_400_tool_declaration_classified(server: ScriptedServer):
    server.add(GEMINI_PATH, [{"status": 400, "text": '{"error":{"message":"function calling is not supported"}}'}])
    client = make_client(server, base_path=GEMINI_BASE, protocol="gemini")
    with pytest.raises(LLMError) as excinfo:
        run(client.complete([{"role": "user", "content": "x"}], tools=[BASE_TOOL]))
    assert excinfo.value.kind == "tool_declaration"
    assert len(server.requests) == 1


def test_gemini_complete_non_json_200(server: ScriptedServer):
    server.add(GEMINI_PATH, {"text": "<html>bad gateway</html>"})
    client = make_client(server, base_path=GEMINI_BASE, protocol="gemini")
    with pytest.raises(LLMError, match="合法 JSON") as excinfo:
        run(client.complete([{"role": "user", "content": "x"}]))
    assert excinfo.value.kind == "protocol"


def test_gemini_complete_error_object_in_200_body(server: ScriptedServer):
    server.add(GEMINI_PATH, {"json": {"error": {"message": "quota exceeded"}}})
    client = make_client(server, base_path=GEMINI_BASE, protocol="gemini")
    with pytest.raises(LLMError, match="quota exceeded"):
        run(client.complete([{"role": "user", "content": "x"}]))


def test_gemini_complete_network_error_after_retry(server: ScriptedServer):
    server.add(GEMINI_PATH, [{"drop": True}, {"drop": True}])
    client = make_client(server, base_path=GEMINI_BASE, protocol="gemini")
    with pytest.raises(LLMError, match="网络错误") as excinfo:
        run(client.complete([{"role": "user", "content": "x"}]))
    assert excinfo.value.kind == "network"
    assert len(server.requests) == 2


# ===========================================================================
# gemini: stream
# ===========================================================================


def test_gemini_stream_sse_text_deltas(server: ScriptedServer):
    frames = [
        {"candidates": [{"content": {"role": "model", "parts": [{"text": "Hel"}]}}]},
        {"candidates": [{"content": {"role": "model", "parts": [{"text": "lo"}]}, "finishReason": "STOP"}]},
    ]
    server.add(GEMINI_STREAM_PATH, {"sse": [sse_data(f) for f in frames] + [SSE_DONE]})
    client = make_client(server, base_path=GEMINI_BASE, protocol="gemini")
    deltas: list[str] = []
    result = run(client.stream([{"role": "user", "content": "hi"}], on_delta=deltas.append, max_tokens=50))
    assert result.content == "Hello"
    assert result.tool_calls == []
    assert result.streamed is True
    assert deltas == ["Hel", "lo"]
    req = server.requests[0]
    assert req["path"] == GEMINI_STREAM_PATH
    assert req["json"]["generationConfig"] == {"maxOutputTokens": 50}
    assert "stream" not in req["json"]


def test_gemini_stream_function_call_part(server: ScriptedServer):
    frames = [
        {"candidates": [{"content": {"role": "model", "parts": [{"text": "calling"}]}}]},
        {
            "candidates": [
                {
                    "content": {
                        "role": "model",
                        "parts": [{"functionCall": {"name": "open_app", "args": {"name": "calc"}}}],
                    }
                }
            ]
        },
    ]
    server.add(GEMINI_STREAM_PATH, {"sse": [sse_data(f) for f in frames] + [SSE_DONE]})
    client = make_client(server, base_path=GEMINI_BASE, protocol="gemini")
    deltas: list[str] = []
    tool_events: list[dict] = []
    result = run(
        client.stream(
            [{"role": "user", "content": "x"}],
            on_delta=deltas.append,
            on_tool_delta=tool_events.append,
            tools=[BASE_TOOL],
        )
    )
    assert result.content == "calling"
    assert deltas == ["calling"]
    assert len(result.tool_calls) == 1
    call = result.tool_calls[0]
    assert call["id"].startswith("call_")
    assert call["function"]["name"] == "open_app"
    assert json.loads(call["function"]["arguments"]) == {"name": "calc"}
    assert tool_events == [
        {
            "index": 0,
            "id": call["id"],
            "name": "open_app",
            "arguments_delta": call["function"]["arguments"],
            "final": True,
        }
    ]
    body = server.requests[0]["json"]
    assert body["tools"][0]["functionDeclarations"][0]["name"] == "open_app"


def test_gemini_stream_style_json_array_body(server: ScriptedServer):
    chunks = [
        {"candidates": [{"content": {"role": "model", "parts": [{"text": "a"}]}}]},
        {
            "candidates": [
                {
                    "content": {
                        "role": "model",
                        "parts": [{"text": "b"}, {"functionCall": {"name": "f", "args": {"k": 1}}}],
                    }
                }
            ]
        },
    ]
    server.add(GEMINI_STREAM_PATH, {"json": chunks})
    client = make_client(server, base_path=GEMINI_BASE, protocol="gemini")
    deltas: list[str] = []
    result = run(client.stream([{"role": "user", "content": "x"}], on_delta=deltas.append))
    assert result.content == "ab"
    assert result.streamed is False
    assert result.tool_calls[0]["function"]["name"] == "f"
    assert deltas == ["ab"]


def test_gemini_stream_nonstream_json_body(server: ScriptedServer):
    server.add(GEMINI_STREAM_PATH, {"json": GEMINI_BODY})
    client = make_client(server, base_path=GEMINI_BASE, protocol="gemini")
    deltas: list[str] = []
    result = run(client.stream([{"role": "user", "content": "x"}], on_delta=deltas.append))
    assert result.content == "gem hello"
    assert result.streamed is False
    assert deltas == ["gem hello"]


def test_gemini_stream_content_type_json_sse_text_body(server: ScriptedServer):
    text = sse_data({"candidates": [{"content": {"parts": [{"text": "sse"}]}}]}) + SSE_DONE
    server.add(GEMINI_STREAM_PATH, {"text": text, "content_type": "application/json"})
    client = make_client(server, base_path=GEMINI_BASE, protocol="gemini")
    result = run(client.stream([{"role": "user", "content": "x"}]))
    assert result.content == "sse"
    assert result.streamed is True


def test_gemini_stream_error_chunk(server: ScriptedServer):
    server.add(GEMINI_STREAM_PATH, {"sse": [sse_data({"error": {"message": "bad gemini"}}), SSE_DONE]})
    client = make_client(server, base_path=GEMINI_BASE, protocol="gemini")
    with pytest.raises(LLMError, match="LLM 流式返回错误：bad gemini"):
        run(client.stream([{"role": "user", "content": "x"}]))


def test_gemini_stream_prompt_blocked(server: ScriptedServer):
    server.add(
        GEMINI_STREAM_PATH,
        {"sse": [sse_data({"promptFeedback": {"blockReason": "SAFETY"}}), SSE_DONE]},
    )
    client = make_client(server, base_path=GEMINI_BASE, protocol="gemini")
    with pytest.raises(LLMError, match="拦截") as excinfo:
        run(client.stream([{"role": "user", "content": "x"}]))
    assert excinfo.value.kind == "protocol"


def test_gemini_stream_finish_reason_safety_without_content(server: ScriptedServer):
    frame = {"candidates": [{"finishReason": "SAFETY", "content": {"parts": []}}]}
    server.add(GEMINI_STREAM_PATH, {"sse": [sse_data(frame), SSE_DONE]})
    client = make_client(server, base_path=GEMINI_BASE, protocol="gemini")
    with pytest.raises(LLMError, match="安全策略") as excinfo:
        run(client.stream([{"role": "user", "content": "x"}]))
    assert excinfo.value.kind == "protocol"


def test_gemini_stream_empty_sse_falls_back_to_generate_content(server: ScriptedServer):
    server.add(GEMINI_STREAM_PATH, {"sse": [": ping\n\n", SSE_DONE]})
    server.add(GEMINI_PATH, {"json": GEMINI_BODY})
    client = make_client(server, base_path=GEMINI_BASE, protocol="gemini")
    deltas: list[str] = []
    result = run(client.stream([{"role": "user", "content": "x"}], on_delta=deltas.append))
    assert result.content == "gem hello"
    assert result.streamed is False
    assert deltas == ["gem hello"]
    assert [r["path"] for r in server.requests] == [GEMINI_STREAM_PATH, GEMINI_PATH]


@pytest.mark.parametrize("status", [400, 404, 405, 422])
def test_gemini_stream_falls_back_to_generate_content(server: ScriptedServer, status):
    server.add(GEMINI_STREAM_PATH, [{"status": status, "text": "stream unsupported"}])
    server.add(GEMINI_PATH, {"json": GEMINI_BODY})
    client = make_client(server, base_path=GEMINI_BASE, protocol="gemini")
    result = run(client.stream([{"role": "user", "content": "x"}]))
    assert result.content == "gem hello"
    assert result.streamed is False
    assert [r["path"] for r in server.requests] == [GEMINI_STREAM_PATH, GEMINI_PATH]


def test_gemini_stream_400_tool_declaration_not_fallback(server: ScriptedServer):
    server.add(GEMINI_STREAM_PATH, [{"status": 400, "text": '{"error":{"message":"tools not supported"}}'}])
    client = make_client(server, base_path=GEMINI_BASE, protocol="gemini")
    with pytest.raises(LLMError) as excinfo:
        run(client.stream([{"role": "user", "content": "x"}], tools=[BASE_TOOL]))
    assert excinfo.value.kind == "tool_declaration"
    assert [r["path"] for r in server.requests] == [GEMINI_STREAM_PATH]


@pytest.mark.parametrize("status", [429, 500])
def test_gemini_stream_retries_retryable_status(server: ScriptedServer, status):
    server.add(
        GEMINI_STREAM_PATH,
        [
            {"status": status, "text": "transient"},
            {"sse": [sse_data({"candidates": [{"content": {"parts": [{"text": "ok"}]}}]}), SSE_DONE]},
        ],
    )
    client = make_client(server, base_path=GEMINI_BASE, protocol="gemini")
    deltas: list[str] = []
    result = run(client.stream([{"role": "user", "content": "x"}], on_delta=deltas.append))
    assert result.content == "ok"
    assert deltas == ["ok"]
    assert len(server.requests) == 2


def test_gemini_stream_401_not_retried(server: ScriptedServer):
    server.add(GEMINI_STREAM_PATH, [{"status": 401, "text": "invalid key"}])
    client = make_client(server, base_path=GEMINI_BASE, protocol="gemini")
    with pytest.raises(LLMError) as excinfo:
        run(client.stream([{"role": "user", "content": "x"}]))
    assert excinfo.value.status == 401
    assert len(server.requests) == 1


def test_gemini_stream_200_garbage_body(server: ScriptedServer):
    server.add(GEMINI_STREAM_PATH, {"text": "garbage"})
    client = make_client(server, base_path=GEMINI_BASE, protocol="gemini")
    with pytest.raises(LLMError, match="无法解析") as excinfo:
        run(client.stream([{"role": "user", "content": "x"}]))
    assert excinfo.value.kind == "protocol"
    assert len(server.requests) == 1


def test_gemini_stream_network_error_final(server: ScriptedServer):
    server.add(GEMINI_STREAM_PATH, [{"drop": True}, {"drop": True}])
    client = make_client(server, base_path=GEMINI_BASE, protocol="gemini")
    with pytest.raises(LLMError, match="网络错误") as excinfo:
        run(client.stream([{"role": "user", "content": "x"}]))
    assert excinfo.value.kind == "network"
    assert len(server.requests) == 2


# ===========================================================================
# auto protocol / misc
# ===========================================================================


def test_auto_protocol_on_plain_openai_base_is_chat_not_responses(server: ScriptedServer):
    server.add(CHAT_PATH, {"json": CHAT_BODY})
    client = make_client(server)
    assert client.resolved_protocol() == "chat"
    result = run(client.complete([{"role": "user", "content": "x"}]))
    assert result.content == "hello"
    assert server.requests[0]["path"] == CHAT_PATH


def test_explicit_openai_protocol_overrides_responses_base(server: ScriptedServer):
    client = make_client(server, protocol="chat")
    assert client.resolved_protocol() == "chat"


def test_auto_protocol_gemini_with_google_provider(server: ScriptedServer):
    server.add(GEMINI_PATH, {"json": GEMINI_BODY})
    client = make_client(server, base_path=GEMINI_BASE, provider="google")
    assert client.resolved_protocol() == "gemini"
    result = run(client.complete([{"role": "user", "content": "x"}]))
    assert result.content == "gem hello"


def test_auto_protocol_gemini_from_generate_content_path(server: ScriptedServer):
    server.add(GEMINI_PATH, {"json": GEMINI_BODY})
    from tests.test_llm_support import DictStore

    client = LLMClient(DictStore(make_config(base_url=server.url(GEMINI_PATH))))
    assert client.resolved_protocol() == "gemini"
    result = run(client.complete([{"role": "user", "content": "x"}]))
    assert result.content == "gem hello"


def test_auto_protocol_gemini_uses_model_in_base_url_path(server: ScriptedServer):
    server.add(GEMINI_PATH, {"json": GEMINI_BODY})
    from tests.test_llm_support import DictStore

    base = server.url(f"{GEMINI_BASE}/models/{GEMINI_MODEL}:generateContent")
    client = LLMClient(DictStore(make_config(base_url=base, model="")))
    assert client.resolved_protocol() == "gemini"
    result = run(client.complete([{"role": "user", "content": "x"}]))
    assert result.content == "gem hello"
    assert server.requests[0]["path"] == GEMINI_PATH


def test_invalid_protocol_config_raises_before_network(server: ScriptedServer):
    client = make_client(server, protocol="bogus")
    with pytest.raises(LLMError, match="不支持的 LLM 协议") as excinfo:
        run(client.complete([{"role": "user", "content": "x"}]))
    assert excinfo.value.kind == "protocol"
    assert server.requests == []


def test_invalid_base_url_config_raises_before_network():
    from tests.test_llm_support import DictStore

    client = LLMClient(DictStore(make_config(base_url="ftp://example.com/v1")))
    with pytest.raises(LLMError) as excinfo:
        run(client.complete([{"role": "user", "content": "x"}]))
    assert excinfo.value.kind == "config"


def test_image_content_round_trips_through_chat_payload(server: ScriptedServer):
    server.add(CHAT_PATH, {"json": CHAT_BODY})
    client = make_client(server)
    messages = [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "see image"},
                {"type": "image_url", "image_url": {"url": "data:image/png;base64,QUJD"}},
            ],
        }
    ]
    run(client.complete(messages))
    sent = server.requests[0]["json"]["messages"]
    assert sent == messages


def test_image_content_round_trips_through_responses_payload(server: ScriptedServer):
    server.add(RESP_PATH, {"json": RESP_BODY})
    client = make_client(server, protocol="openai-responses")
    messages = [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "see image"},
                {"type": "image_url", "image_url": {"url": "data:image/png;base64,QUJD"}},
            ],
        }
    ]
    run(client.complete(messages))
    assert server.requests[0]["json"]["input"] == [
        {
            "type": "message",
            "role": "user",
            "content": [
                {"type": "input_text", "text": "see image"},
                {"type": "input_image", "image_url": "data:image/png;base64,QUJD"},
            ],
        }
    ]


def test_image_content_round_trips_through_gemini_payload(server: ScriptedServer):
    server.add(GEMINI_PATH, {"json": GEMINI_BODY})
    client = make_client(server, base_path=GEMINI_BASE, protocol="gemini")
    messages = [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "see image"},
                {"type": "image_url", "image_url": {"url": "data:image/png;base64,QUJD"}},
            ],
        }
    ]
    run(client.complete(messages))
    assert server.requests[0]["json"]["contents"] == [
        {
            "role": "user",
            "parts": [
                {"text": "see image"},
                {"inlineData": {"mimeType": "image/png", "data": "QUJD"}},
            ],
        }
    ]


def test_stream_with_async_callbacks_over_http(server: ScriptedServer):
    server.add(CHAT_PATH, {"sse": [chat_delta("async "), chat_delta("works"), SSE_DONE]})
    client = make_client(server)
    seen: list[str] = []

    async def on_delta(piece: str) -> None:
        seen.append(piece)

    result = run(client.stream([{"role": "user", "content": "x"}], on_delta=on_delta))
    assert result.content == "async works"
    assert seen == ["async ", "works"]


def test_stream_callback_exception_does_not_break_stream(server: ScriptedServer):
    server.add(CHAT_PATH, {"sse": [chat_delta("ok"), SSE_DONE]})
    client = make_client(server)

    def boom(piece: str) -> None:
        raise RuntimeError("callback failed")

    result = run(client.stream([{"role": "user", "content": "x"}], on_delta=boom))
    assert result.content == "ok"


def test_client_accepts_plain_dict_config_against_server(server: ScriptedServer):
    server.add(CHAT_PATH, {"json": CHAT_BODY})
    cfg = make_config(base_url=server.url("/v1"))
    client = LLMClient(cfg)  # plain {"llm": {...}} dict, not a ConfigStore
    result = run(client.complete([{"role": "user", "content": "x"}]))
    assert result.content == "hello"
