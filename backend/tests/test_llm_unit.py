"""Unit tests for the multi-protocol LLM client (no network).

Covers pure helpers, parsers, protocol resolution, URL validation, headers,
message conversion, payload construction, FakeBackend and fake-mode client
behaviour.  Protocol round-trips against a local scripted HTTP server live in
``test_llm_protocols.py`` / ``test_llm_connection.py``.
"""

from __future__ import annotations

import json
import os

import pytest

from app.llm import (
    DEFAULT_FAKE_FAST,
    DEFAULT_FAKE_PLAN,
    DEFAULT_FAKE_SLOW,
    FakeBackend,
    LLMClient,
    LLMError,
    LLMResponse,
    _accumulate_tool_calls,
    _build_headers,
    _chat_endpoint,
    _connection_timeout,
    _data_url_to_inline,
    _error_text,
    _extract_sse_data,
    _finalize_tool_calls,
    _gemini_endpoint,
    _http_error,
    _looks_like_sse,
    _looks_like_tool_declaration_error,
    _messages_to_gemini,
    _messages_to_responses_input,
    _normalize_protocol,
    _normalize_tool_call,
    _normalize_tool_calls,
    _redact,
    _responses_endpoint,
    _snippet,
    _to_gemini_tool_choice,
    _to_gemini_tools,
    _to_responses_response_format,
    _to_responses_tool_choice,
    _to_responses_tools,
    data_uri,
    image_part,
    is_fake_mode,
    parse_gemini_body,
    parse_json_loose,
    parse_nonstream_body,
    parse_responses_body,
    parse_tool_calls,
    resolve_protocol,
    text_part,
    user_content,
    validate_base_url,
)
from tests.test_llm_support import (
    DictStore,
    clean_env,  # noqa: F401 - fixture used through usefixtures
    fast_retry,  # noqa: F401 - fixture used through usefixtures
    make_config,
    run,
)

pytestmark = pytest.mark.usefixtures("clean_env", "fast_retry")


def make_client(**kwargs):
    return LLMClient(DictStore(make_config(**kwargs)))


# ---------------------------------------------------------------------------
# parse_json_loose
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ('{"a": 1}', {"a": 1}),
        ("  [1, 2, 3]  ", [1, 2, 3]),
        ('```json\n{"a": 2}\n```', {"a": 2}),
        ('```\n[{"name": "x"}]\n```', [{"name": "x"}]),
        ('Here: {"x": {"y": [1, 2]}} done', {"x": {"y": [1, 2]}}),
        ('text {"s": "brace } inside"} tail', {"s": "brace } inside"}),
        ('{"u": "中文", "n": 3}', {"u": "中文", "n": 3}),
        ('object {"a": 1} then array [2]', {"a": 1}),
        ('```json\n{"a": "```"}\n```', {"a": "```"}),
        ('"just a string"', "just a string"),
    ],
)
def test_parse_json_loose_valid(raw, expected):
    assert parse_json_loose(raw) == expected


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "   ",
        "no json here",
        "{'a': 1}",
        '{"a": 1,}',
        "[1, 2",
        '{"a": "unterminated',
        "}",
        "```json\nnot json\n```",
    ],
)
def test_parse_json_loose_invalid_raises_value_error(raw):
    with pytest.raises(ValueError):
        parse_json_loose(raw)


# ---------------------------------------------------------------------------
# parse_tool_calls / tool normalization
# ---------------------------------------------------------------------------


def test_parse_tool_calls_native_openai_shape_preserves_id_and_parses_args():
    response = LLMResponse(
        content="",
        tool_calls=[
            {
                "id": "call_abc",
                "type": "function",
                "function": {"name": "click", "arguments": '{"x": 1, "y": 2}'},
            }
        ],
    )
    calls = parse_tool_calls(response)
    assert calls == [{"name": "click", "arguments": {"x": 1, "y": 2}, "id": "call_abc"}]


def test_parse_tool_calls_native_multiple_generates_missing_ids():
    response = LLMResponse(
        content="",
        tool_calls=[
            {"type": "function", "function": {"name": "a", "arguments": "{}"}},
            {"id": "keep", "type": "function", "function": {"name": "b", "arguments": '{"k": true}'}},
        ],
    )
    calls = parse_tool_calls(response)
    assert [c["name"] for c in calls] == ["a", "b"]
    assert calls[0]["id"].startswith("call_")
    assert calls[1]["id"] == "keep"
    assert calls[1]["arguments"] == {"k": True}


def test_parse_tool_calls_flat_shape_accepted():
    response = LLMResponse(content="", tool_calls=[{"name": "flat", "arguments": {"z": 1}}])
    calls = parse_tool_calls(response)
    assert calls[0]["name"] == "flat"
    assert calls[0]["arguments"] == {"z": 1}
    assert calls[0]["id"].startswith("call_")


def test_parse_tool_calls_gemini_function_call_shape_accepted():
    response = LLMResponse(content="", tool_calls=[{"functionCall": {"name": "g", "args": {"a": 1}}}])
    calls = parse_tool_calls(response)
    assert calls == [{"name": "g", "arguments": {"a": 1}, "id": calls[0]["id"]}]
    assert calls[0]["id"].startswith("call_")


def test_parse_tool_calls_invalid_arguments_fall_back_to_empty_dict():
    response = LLMResponse(
        content="",
        tool_calls=[{"id": "c1", "type": "function", "function": {"name": "x", "arguments": "not json"}}],
    )
    assert parse_tool_calls(response) == [{"name": "x", "arguments": {}, "id": "c1"}]


def test_parse_tool_calls_json_in_content_object_list():
    content = json.dumps({"tool_calls": [{"name": "foo", "arguments": {"q": 1}}]})
    calls = parse_tool_calls(LLMResponse(content=content, tool_calls=[]))
    assert calls == [{"name": "foo", "arguments": {"q": 1}}]


def test_parse_tool_calls_json_in_fenced_content_array():
    content = '```json\n[{"name": "a", "arguments": "{\\"x\\": 2}"}]\n```'
    calls = parse_tool_calls(LLMResponse(content=content, tool_calls=[]))
    assert calls == [{"name": "a", "arguments": {"x": 2}}]


def test_parse_tool_calls_prefers_native_over_content_json():
    content = json.dumps({"tool_calls": [{"name": "from-content", "arguments": {}}]})
    response = LLMResponse(
        content=content,
        tool_calls=[{"id": "n1", "type": "function", "function": {"name": "native", "arguments": "{}"}}],
    )
    calls = parse_tool_calls(response)
    assert [c["name"] for c in calls] == ["native"]
    assert calls[0]["id"] == "n1"


@pytest.mark.parametrize(
    "content",
    [
        "",
        "plain text answer",
        '{"tool_calls": []}',
        '{"tool_calls": "nope"}',
        '{"foo": 1}',
        "[]",
        '[{"arguments": {}}]',
        '{"name": "flat_without_tool_calls"}',
        "```json\n{bad json}\n```",
    ],
)
def test_parse_tool_calls_returns_empty_when_nothing_matches(content):
    assert parse_tool_calls(LLMResponse(content=content, tool_calls=[])) == []


def test_normalize_tool_calls_skips_unusable_entries():
    calls = _normalize_tool_calls(
        [
            {"function": {"name": "ok", "arguments": "{}"}},
            {"name": ""},
            "not a dict",
            {"name": "flat", "args": [1, 2]},
            None,
        ]
    )
    assert [c["function"]["name"] for c in calls] == ["ok", "flat"]
    assert calls[1]["function"]["arguments"] == "[1, 2]"
    assert all(c["type"] == "function" and c["id"] for c in calls)


def test_normalize_tool_call_rejects_non_dict_and_missing_name():
    assert _normalize_tool_call("x") is None
    assert _normalize_tool_call({"arguments": "{}"}) is None
    assert _normalize_tool_call({"name": ""}) is None


@pytest.mark.parametrize(
    "raw",
    [
        {"id": "c1", "type": "function", "function": {"name": "n", "arguments": '{"a": 1}'}},
        {"call_id": "c2", "type": "function_call", "name": "n", "arguments": '{"a": 1}'},
        {"functionCall": {"name": "n", "args": {"a": 1}}},
        {"name": "n", "arguments": {"a": 1}},
        {"function": {"name": "n", "args": {"a": 1}}},
    ],
)
def test_normalize_tool_call_accepts_all_provider_shapes(raw):
    normalized = _normalize_tool_call(raw)
    assert normalized["type"] == "function"
    assert normalized["function"]["name"] == "n"
    assert json.loads(normalized["function"]["arguments"]) == {"a": 1}
    assert normalized["id"]


def test_accumulate_and_finalize_tool_calls_fragments():
    acc: dict[int, dict[str, str]] = {}
    events = _accumulate_tool_calls(
        acc,
        [
            {"index": 0, "id": "call_1", "function": {"name": "search", "arguments": '{"q":'}},
            {"index": 0, "function": {"arguments": '"hi"}'}},
            {"index": 1, "id": "call_2", "function": {"name": "noop"}},
        ],
    )
    assert [e["arguments_delta"] for e in events] == ['{"q":', '"hi"}', ""]
    assert events[0]["name"] == "search"
    calls = _finalize_tool_calls(acc)
    assert calls[0] == {
        "id": "call_1",
        "type": "function",
        "function": {"name": "search", "arguments": '{"q":"hi"}'},
    }
    assert calls[1]["function"] == {"name": "noop", "arguments": "{}"}


def test_accumulate_tool_calls_generates_id_and_handles_dict_args():
    acc: dict[int, dict[str, str]] = {}
    _accumulate_tool_calls(acc, [{"function": {"name": "f", "arguments": {"a": 1}}}])
    calls = _finalize_tool_calls(acc)
    assert calls[0]["id"].startswith("call_")
    assert json.loads(calls[0]["function"]["arguments"]) == {"a": 1}


def test_accumulate_tool_calls_skips_non_dict_deltas():
    acc: dict[int, dict[str, str]] = {}
    assert _accumulate_tool_calls(acc, ["bad", None, {"index": "x", "function": {"name": "n"}}]) == [
        {"index": 2, "id": "", "name": "n", "arguments_delta": ""}
    ]


# ---------------------------------------------------------------------------
# parse_nonstream_body (chat)
# ---------------------------------------------------------------------------


def test_parse_nonstream_body_text_and_metadata():
    result = parse_nonstream_body(
        {"choices": [{"message": {"role": "assistant", "content": "hello"}}], "usage": {"total_tokens": 3}}
    )
    assert result == LLMResponse(content="hello", tool_calls=[], streamed=False)


def test_parse_nonstream_body_content_parts_joined():
    body = {
        "choices": [
            {
                "message": {
                    "content": [
                        {"type": "text", "text": "a"},
                        {"type": "image_url", "image_url": {"url": "x"}},
                        {"type": "output_text", "text": "b"},
                    ]
                }
            }
        ]
    }
    assert parse_nonstream_body(body).content == "ab"


def test_parse_nonstream_body_null_content_with_tool_calls():
    body = {
        "choices": [
            {
                "message": {
                    "content": None,
                    "tool_calls": [
                        {"id": "c1", "type": "function", "function": {"name": "click", "arguments": '{"x":1}'}}
                    ],
                }
            }
        ]
    }
    result = parse_nonstream_body(body)
    assert result.content == ""
    assert result.tool_calls == [
        {"id": "c1", "type": "function", "function": {"name": "click", "arguments": '{"x":1}'}}
    ]


def test_parse_nonstream_body_legacy_function_call():
    body = {"choices": [{"message": {"content": None, "function_call": {"name": "legacy", "arguments": '{"a": 1}'}}}]}
    result = parse_nonstream_body(body)
    assert result.tool_calls[0]["function"]["name"] == "legacy"
    assert result.tool_calls[0]["id"].startswith("call_")


def test_parse_nonstream_body_missing_message_and_bad_tool_calls():
    body = {"choices": [{"message": {"content": "ok", "tool_calls": "oops"}}]}
    result = parse_nonstream_body(body)
    assert result.content == "ok"
    assert result.tool_calls == []


def test_parse_nonstream_body_error_object_raises():
    with pytest.raises(LLMError, match="bad key") as excinfo:
        parse_nonstream_body({"error": {"message": "bad key"}})
    assert excinfo.value.kind != "tool_declaration"


@pytest.mark.parametrize(
    "body",
    [
        None,
        "text",
        [],
        {},
        {"choices": []},
        {"choices": "nope"},
        {"choices": [None]},
    ],
)
def test_parse_nonstream_body_malformed_shapes(body):
    if body in ({}, {"choices": []}):
        with pytest.raises(LLMError, match="choices"):
            parse_nonstream_body(body)
    elif body == {"choices": [None]}:
        assert parse_nonstream_body(body).content == ""
    else:
        with pytest.raises(LLMError):
            parse_nonstream_body(body)


# ---------------------------------------------------------------------------
# parse_responses_body
# ---------------------------------------------------------------------------


def test_parse_responses_body_message_output_text_joined():
    body = {
        "id": "resp_1",
        "status": "completed",
        "output": [
            {
                "type": "message",
                "role": "assistant",
                "content": [{"type": "output_text", "text": "hel"}, {"type": "output_text", "text": "lo"}],
            }
        ],
    }
    result = parse_responses_body(body)
    assert result.content == "hello"
    assert result.tool_calls == []
    assert result.streamed is False


@pytest.mark.parametrize("part_type", ["text", "input_text", "output_text"])
def test_parse_responses_body_message_part_types(part_type):
    body = {"output": [{"type": "message", "content": [{"type": part_type, "text": "x"}]}]}
    assert parse_responses_body(body).content == "x"


def test_parse_responses_body_refusal_text_collected():
    body = {"output": [{"type": "message", "content": [{"type": "refusal", "refusal": "cannot"}]}]}
    assert parse_responses_body(body).content == "cannot"


def test_parse_responses_body_output_text_fallback():
    assert parse_responses_body({"output_text": "hi"}).content == "hi"


def test_parse_responses_body_function_call_becomes_openai_tool_call():
    body = {
        "output": [
            {"type": "function_call", "id": "fc_1", "call_id": "call_9", "name": "search", "arguments": '{"q": 1}'},
            {"type": "function_call", "name": "no_call_id", "arguments": "{}"},
        ]
    }
    result = parse_responses_body(body)
    assert result.tool_calls[0] == {
        "id": "call_9",
        "type": "function",
        "function": {"name": "search", "arguments": '{"q": 1}'},
    }
    assert result.tool_calls[1]["id"].startswith("call_")
    assert result.tool_calls[1]["function"]["name"] == "no_call_id"


def test_parse_responses_body_function_call_uses_item_id_without_call_id():
    body = {"output": [{"type": "function_call", "id": "fc_77", "name": "f", "arguments": "{}"}]}
    assert parse_responses_body(body).tool_calls[0]["id"] == "fc_77"


def test_parse_responses_body_function_call_dict_arguments_serialized():
    body = {"output": [{"type": "function_call", "call_id": "c", "name": "f", "arguments": {"a": 1}}]}
    assert json.loads(parse_responses_body(body).tool_calls[0]["function"]["arguments"]) == {"a": 1}


def test_parse_responses_body_mixed_message_and_function_call():
    body = {
        "output": [
            {"type": "message", "content": [{"type": "output_text", "text": "thinking"}]},
            {"type": "function_call", "call_id": "c1", "name": "act", "arguments": "{}"},
            {"type": "reasoning", "summary": []},
        ]
    }
    result = parse_responses_body(body)
    assert result.content == "thinking"
    assert len(result.tool_calls) == 1


def test_parse_responses_body_reasoning_only_is_empty_content():
    body = {"output": [{"type": "reasoning", "summary": []}]}
    result = parse_responses_body(body)
    assert result.content == ""
    assert result.tool_calls == []


def test_parse_responses_body_error_object_raises():
    with pytest.raises(LLMError, match="bad key"):
        parse_responses_body({"error": {"message": "bad key"}})


def test_parse_responses_body_failed_status_raises_error_message():
    with pytest.raises(LLMError, match="boom"):
        parse_responses_body({"status": "failed", "error": {"code": "x", "message": "boom"}})


@pytest.mark.parametrize(
    "body",
    [{"output": []}, {"status": "completed"}, {}, {"output": "nope"}],
)
def test_parse_responses_body_empty_output_raises(body):
    with pytest.raises(LLMError, match="output"):
        parse_responses_body(body)


@pytest.mark.parametrize("body", ["str", None, 5, []])
def test_parse_responses_body_non_dict_raises(body):
    with pytest.raises(LLMError):
        parse_responses_body(body)


# ---------------------------------------------------------------------------
# parse_gemini_body
# ---------------------------------------------------------------------------


def test_parse_gemini_body_text_parts_joined_and_thought_skipped():
    body = {
        "candidates": [
            {
                "content": {
                    "parts": [
                        {"text": "a"},
                        {"thought": True, "text": "hidden thinking"},
                        {"text": "b"},
                    ]
                },
                "finishReason": "STOP",
            }
        ]
    }
    result = parse_gemini_body(body)
    assert result.content == "ab"
    assert result.tool_calls == []
    assert result.streamed is False


def test_parse_gemini_body_function_call_becomes_openai_tool_call():
    body = {"candidates": [{"content": {"parts": [{"functionCall": {"name": "fn", "args": {"x": 1}}}]}}]}
    result = parse_gemini_body(body)
    assert result.content == ""
    assert result.tool_calls[0]["type"] == "function"
    assert result.tool_calls[0]["id"].startswith("call_")
    assert result.tool_calls[0]["function"]["name"] == "fn"
    assert json.loads(result.tool_calls[0]["function"]["arguments"]) == {"x": 1}


def test_parse_gemini_body_multiple_function_calls():
    parts = [{"functionCall": {"name": "a", "args": {}}}, {"functionCall": {"name": "b", "args": {"k": 2}}}]
    result = parse_gemini_body({"candidates": [{"content": {"parts": parts}}]})
    assert [c["function"]["name"] for c in result.tool_calls] == ["a", "b"]
    assert json.loads(result.tool_calls[1]["function"]["arguments"]) == {"k": 2}


def test_parse_gemini_body_text_and_function_call_together():
    parts = [{"text": "calling"}, {"functionCall": {"name": "a", "args": {}}}]
    result = parse_gemini_body({"candidates": [{"content": {"parts": parts}}]})
    assert result.content == "calling"
    assert len(result.tool_calls) == 1


@pytest.mark.parametrize(
    "body",
    [{"candidates": []}, {}, {"candidates": "x"}],
)
def test_parse_gemini_body_missing_candidates_raises(body):
    with pytest.raises(LLMError, match="candidates"):
        parse_gemini_body(body)


@pytest.mark.parametrize(
    ("body", "fragment"),
    [
        ({"promptFeedback": {"blockReason": "SAFETY"}}, "SAFETY"),
        ({"candidates": [{"finishReason": "SAFETY"}]}, "SAFETY"),
        ({"candidates": [{"finishReason": "PROHIBITED_CONTENT", "content": {"parts": []}}]}, "PROHIBITED_CONTENT"),
    ],
)
def test_parse_gemini_body_blocked_responses_raise(body, fragment):
    with pytest.raises(LLMError, match=fragment):
        parse_gemini_body(body)


def test_parse_gemini_body_error_object_raises():
    with pytest.raises(LLMError, match="bad"):
        parse_gemini_body({"error": {"message": "bad"}})


@pytest.mark.parametrize("body", ["str", None, 5, []])
def test_parse_gemini_body_non_dict_raises(body):
    with pytest.raises(LLMError):
        parse_gemini_body(body)


def test_parse_gemini_body_empty_parts_is_empty_content():
    result = parse_gemini_body({"candidates": [{"content": {"parts": []}}]})
    assert result.content == ""
    assert result.tool_calls == []


# ---------------------------------------------------------------------------
# Protocol resolution
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("base", "configured", "provider", "expected"),
    [
        ("https://api.openai.com/v1", "auto", "custom", "chat"),
        ("https://api.openai.com/v1", None, "custom", "chat"),
        ("https://api.openai.com/v1", "", "custom", "chat"),
        ("https://api.openai.com/v1/responses", "auto", "custom", "openai-responses"),
        ("https://gateway.example/v1/responses", "auto", "custom", "openai-responses"),
        ("https://generativelanguage.googleapis.com/v1beta", "auto", "custom", "gemini"),
        (
            "https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent",
            "auto",
            "custom",
            "gemini",
        ),
        ("https://x.example/v1beta/models/g:streamGenerateContent", "auto", "custom", "gemini"),
        ("", "auto", "google", "gemini"),
        ("https://api.openai.com/v1", "auto", "google", "gemini"),
        ("https://api.openai.com/v1", "auto", "openai", "chat"),
        ("https://opencode.ai/zen/v1", "auto", "custom", "chat"),
        ("https://openrouter.ai/api/v1", "auto", "openrouter", "chat"),
        ("http://127.0.0.1:8000/v1", "auto", "custom", "chat"),
        ("https://x/v1/chat/completions", "auto", "custom", "chat"),
        # explicit protocol always wins over detection
        ("https://api.openai.com/v1", "chat", "google", "chat"),
        ("https://api.openai.com/v1", "responses", "custom", "openai-responses"),
        ("https://api.openai.com/v1", "openai-responses", "custom", "openai-responses"),
        ("https://api.openai.com/v1", "gemini", "custom", "gemini"),
        ("https://api.openai.com/v1", "AUTO", "custom", "chat"),
        ("https://x/v1beta/models/gemini:generateContent", "Chat", "custom", "chat"),
        ("https://api.openai.com/v1", "openai", "custom", "chat"),
        ("https://api.openai.com/v1", "response", "custom", "openai-responses"),
        ("https://api.openai.com/v1", "google", "custom", "gemini"),
        ("https://api.openai.com/v1", "auto", "openai", "chat"),
    ],
)
def test_resolve_protocol(base, configured, provider, expected):
    assert resolve_protocol(base, configured, provider) == expected


@pytest.mark.parametrize("value", ["bogus", "anthropic", "claude", "chat2", "gemini2"])
def test_normalize_protocol_rejects_unknown(value):
    with pytest.raises(LLMError, match="不支持的 LLM 协议"):
        _normalize_protocol(value)


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("openai", "chat"),
        ("openai-chat", "chat"),
        ("chat-completions", "chat"),
        ("completions", "chat"),
        ("response", "openai-responses"),
        ("openai_responses", "openai-responses"),
        ("google", "gemini"),
        ("google-gemini", "gemini"),
        ("generatecontent", "gemini"),
    ],
)
def test_normalize_protocol_aliases(value, expected):
    assert _normalize_protocol(value) == expected


@pytest.mark.parametrize(
    ("overrides", "expected"),
    [
        ({"base_url": "https://api.openai.com/v1"}, "chat"),
        ({"base_url": "https://api.openai.com/v1/responses"}, "openai-responses"),
        ({"base_url": "", "provider": "google"}, "gemini"),
        ({"base_url": "", "provider": "openai"}, "chat"),
        ({"base_url": "", "provider": "custom"}, "chat"),
        ({"base_url": "https://generativelanguage.googleapis.com/v1beta"}, "gemini"),
        ({"base_url": "https://api.openai.com/v1", "protocol": "responses"}, "openai-responses"),
        ({"base_url": "https://api.openai.com/v1", "protocol": "gemini"}, "gemini"),
        ({"base_url": "https://api.openai.com/v1", "protocol": "chat", "provider": "google"}, "chat"),
        ({"base_url": "https://api.openai.com/v1", "protocol": ""}, "chat"),
    ],
)
def test_client_resolved_protocol(overrides, expected):
    client = make_client(**overrides)
    assert client.resolved_protocol() == expected
    assert client.protocol() == expected


def test_client_resolved_protocol_unknown_raises():
    client = make_client(protocol="bogus")
    with pytest.raises(LLMError, match="不支持的 LLM 协议"):
        client.resolved_protocol()


def test_client_settings_accepts_plain_dict():
    cfg = make_config(base_url="http://127.0.0.1:9/v1", protocol="chat")
    client = LLMClient(cfg)
    assert client.resolved_protocol() == "chat"

    class Obj:
        llm = {"protocol": "responses", "baseUrl": "https://api.openai.com/v1", "model": "m", "apiKey": "k"}

    assert LLMClient(Obj()).resolved_protocol() == "openai-responses"
    nested = LLMClient({"llm": {"protocol": "gemini", "baseUrl": "https://api.openai.com/v1"}})
    assert nested.resolved_protocol() == "gemini"


def test_client_settings_missing_llm_section_is_empty():
    client = LLMClient(DictStore({"voice": {}}))
    assert client.resolved_protocol() == "chat"
    assert client._settings() == {}


# ---------------------------------------------------------------------------
# URL validation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "url",
    [
        "https://api.openai.com/v1",
        "https://api.openai.com/v1/",
        "http://localhost:11434/v1",
        "http://127.0.0.1:1234/v1",
        "https://opencode.ai/zen/v1",
        "https://generativelanguage.googleapis.com/v1beta",
        "https://x.example/v1beta/models/gemini:generateContent",
        "https://x.example/v1beta/models/gemini:streamGenerateContent?alt=sse",
        "https://x.example/v1beta/models/gemini:generateContent?key=abc",
        "https://x.example/v1/chat/completions?foo=1",
        "https://x.example/v1/responses?x=1",
        "https://example.com:8443/base",
        "https://[::1]:8080/v1",
    ],
)
def test_validate_base_url_accepts_valid(url):
    assert validate_base_url(url) == (True, "")


@pytest.mark.parametrize(
    ("url", "fragment"),
    [
        ("", "请填写 Base URL"),
        ("   ", "请填写 Base URL"),
        ("ftp://x.example/v1", "http/https"),
        ("file:///etc/passwd", "http/https"),
        ("ws://127.0.0.1/v1", "http/https"),
        ("api.openai.com/v1", "http/https"),
        ("https://user:pass@x.example/v1", "用户名或密码"),
        ("https://user@x.example/v1", "用户名或密码"),
        ("http:///v1", "缺少主机名"),
        ("https://", "缺少主机名"),
        ("https://x.example/v1?foo=1", "查询参数"),
        ("https://x.example/v1#frag", "片段"),
        ("https://x.example/v1 bad", "非法字符"),
        ("https://x.example\\v1", "非法字符"),
        ("https://x.example:abc/v1", "端口无效"),
    ],
)
def test_validate_base_url_rejects_invalid(url, fragment):
    ok, reason = validate_base_url(url)
    assert ok is False
    assert fragment in reason


# ---------------------------------------------------------------------------
# Endpoint construction
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("base", "expected"),
    [
        ("https://api.openai.com/v1", "https://api.openai.com/v1/chat/completions"),
        ("https://api.openai.com/v1/", "https://api.openai.com/v1/chat/completions"),
        ("https://api.openai.com/v1/chat/completions", "https://api.openai.com/v1/chat/completions"),
        ("https://x/v1/chat/completions?foo=1", "https://x/v1/chat/completions?foo=1"),
        ("http://127.0.0.1:1234", "http://127.0.0.1:1234/chat/completions"),
    ],
)
def test_chat_endpoint(base, expected):
    assert _chat_endpoint(base) == expected


@pytest.mark.parametrize(
    ("base", "expected"),
    [
        ("https://api.openai.com/v1", "https://api.openai.com/v1/responses"),
        ("https://api.openai.com/v1/", "https://api.openai.com/v1/responses"),
        ("https://api.openai.com/v1/responses", "https://api.openai.com/v1/responses"),
        ("https://x/v1/responses?x=1", "https://x/v1/responses?x=1"),
    ],
)
def test_responses_endpoint(base, expected):
    assert _responses_endpoint(base) == expected


@pytest.mark.parametrize(
    ("base", "model", "stream", "expected"),
    [
        (
            "https://generativelanguage.googleapis.com/v1beta",
            "gemini-2.5-flash",
            False,
            "https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent",
        ),
        (
            "https://generativelanguage.googleapis.com/v1beta",
            "gemini-2.5-flash",
            True,
            "https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:streamGenerateContent?alt=sse",
        ),
        (
            "https://generativelanguage.googleapis.com",
            "gemini-2.5-flash",
            False,
            "https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent",
        ),
        (
            "https://x.example/v1beta/models",
            "gemini-2.0-flash",
            False,
            "https://x.example/v1beta/models/gemini-2.0-flash:generateContent",
        ),
        (
            "https://x.example/v1beta/models",
            "models/gemini-2.0-flash",
            False,
            "https://x.example/v1beta/models/gemini-2.0-flash:generateContent",
        ),
        (
            "https://x.example/v1beta",
            "models/gemini-2.0-flash",
            False,
            "https://x.example/v1beta/models/gemini-2.0-flash:generateContent",
        ),
        (
            "https://x.example/v1beta/models/gemini-pro:generateContent",
            "ignored-model",
            False,
            "https://x.example/v1beta/models/gemini-pro:generateContent",
        ),
        (
            "https://x.example/v1beta/models/gemini-pro:generateContent?alt=sse",
            "ignored-model",
            False,
            "https://x.example/v1beta/models/gemini-pro:generateContent",
        ),
        (
            "https://x.example/v1beta/models/gemini-pro:generateContent?alt=sse&key=k",
            "ignored-model",
            True,
            "https://x.example/v1beta/models/gemini-pro:streamGenerateContent?key=k&alt=sse",
        ),
        (
            "https://x.example/v1beta/models/gemini-pro:streamGenerateContent?key=k",
            "ignored-model",
            False,
            "https://x.example/v1beta/models/gemini-pro:generateContent?key=k",
        ),
    ],
)
def test_gemini_endpoint(base, model, stream, expected):
    assert _gemini_endpoint(base, model, stream=stream) == expected


def test_gemini_endpoint_requires_model_without_concrete_path():
    with pytest.raises(LLMError, match="模型"):
        _gemini_endpoint("https://x.example/v1beta", "")


# ---------------------------------------------------------------------------
# Headers
# ---------------------------------------------------------------------------


def test_build_headers_chat_basic():
    headers = _build_headers("chat", base="https://api.example/v1", key="sk-1", session="ses_1")
    assert headers["Authorization"] == "Bearer sk-1"
    assert headers["Content-Type"] == "application/json"
    assert headers["Accept"] == "text/event-stream, application/json"
    assert "x-opencode-session" not in headers
    assert "X-SkyDive-Session-Id" not in headers
    assert "HTTP-Referer" not in headers


def test_build_headers_opencode_by_base_url():
    headers = _build_headers("chat", base="https://opencode.ai/zen/v1", key="sk-1", session="ses_abc")
    assert headers["x-opencode-session"] == "ses_abc"
    assert headers["X-SkyDive-Session-Id"] == "ses_abc"


def test_build_headers_opencode_by_key_prefix():
    headers = _build_headers("chat", base="https://gateway.example/v1", key="oc_sk_secret", session="ses_xyz")
    assert headers["x-opencode-session"] == "ses_xyz"
    assert headers["X-SkyDive-Session-Id"] == "ses_xyz"


def test_build_headers_non_opencode_key_has_no_session_headers():
    headers = _build_headers("chat", base="https://gateway.example/v1", key="oc_other", session="ses_xyz")
    assert "x-opencode-session" not in headers


def test_build_headers_gemini_uses_goog_api_key_only():
    headers = _build_headers(
        "gemini", base="https://generativelanguage.googleapis.com/v1beta", key="AIza-x", session="s"
    )
    assert headers["x-goog-api-key"] == "AIza-x"
    assert "Authorization" not in headers
    assert "x-opencode-session" not in headers


def test_build_headers_gemini_without_key_has_no_auth():
    headers = _build_headers("gemini", base="https://x/v1beta", key="", session="s")
    assert "x-goog-api-key" not in headers
    assert "Authorization" not in headers


def test_build_headers_openrouter_provider_adds_attribution():
    headers = _build_headers(
        "chat", base="https://openrouter.ai/api/v1", key="sk-or", session="s", provider="openrouter"
    )
    assert headers["HTTP-Referer"] == "https://reskydive.app"
    assert headers["X-Title"] == "Reskydive"


def test_build_headers_openrouter_detected_from_base_url():
    headers = _build_headers("chat", base="https://openrouter.ai/api/v1", key="sk-1", session="s")
    assert headers["X-Title"] == "Reskydive"


def test_build_headers_extra_headers_sanitized():
    extra = {
        "X-Custom": "1",
        "X-Num": 5,
        "X-Bad": "a\nb",
        "": "empty-name",
        3: "non-str-name",
        "X-None": None,
    }
    headers = _build_headers("chat", base="https://api.example/v1", key="sk-1", session="s", extra=extra)
    assert headers["X-Custom"] == "1"
    assert headers["X-Num"] == "5"
    assert "X-Bad" not in headers
    assert "" not in headers
    assert "X-None" not in headers


def test_build_headers_extra_ignored_when_not_dict():
    headers = _build_headers("chat", base="https://api.example/v1", key="sk-1", session="s", extra=["X: 1"])
    assert "X: 1" not in headers


def test_build_headers_opencode_and_openrouter_combined():
    headers = _build_headers(
        "chat", base="https://opencode.ai/zen/v1", key="oc_sk_1", session="ses_9", provider="openrouter"
    )
    assert headers["x-opencode-session"] == "ses_9"
    assert headers["X-Title"] == "Reskydive"


def test_client_headers_gateway_session_is_stable():
    cfg = make_config(base_url="https://opencode.ai/zen/v1", api_key="sk-1")
    client = LLMClient(DictStore(cfg))
    headers = client._headers("chat")
    assert headers["x-opencode-session"] == client._gateway_session
    assert headers["x-opencode-session"] == headers["X-SkyDive-Session-Id"]
    assert client._gateway_session.startswith("ses_reskydive_")


def test_client_headers_require_api_key():
    cfg = make_config(base_url="https://api.example/v1", api_key="")
    client = LLMClient(DictStore(cfg))
    with pytest.raises(LLMError, match="API Key") as excinfo:
        client._headers("chat")
    assert excinfo.value.kind == "config"


def test_client_headers_openrouter_provider_sets_referer():
    cfg = make_config(base_url="", provider="openrouter", api_key="sk-or")
    client = LLMClient(DictStore(cfg))
    headers = client._headers("chat")
    assert headers["Authorization"] == "Bearer sk-or"
    assert headers["HTTP-Referer"] == "https://reskydive.app"
    assert headers["X-Title"] == "Reskydive"


# ---------------------------------------------------------------------------
# Timeouts
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("timeout_s", "read", "connect"),
    [
        (120, 120.0, 15.0),
        (30, 30.0, 15.0),
        (10, 10.0, 10.0),
        (5, 5.0, 5.0),
        (1, 5.0, 5.0),
        (-5, 5.0, 5.0),
        (0, 5.0, 5.0),
        (9999, 600.0, 15.0),
        ("bad", 120.0, 15.0),
        (None, 120.0, 15.0),
        ("30", 30.0, 15.0),
    ],
)
def test_client_timeout_clamps(timeout_s, read, connect):
    client = make_client(timeout_s=timeout_s)
    timeout = client._timeout()
    assert timeout.read == read
    assert timeout.connect == connect
    assert timeout.read == timeout.write == timeout.pool


def test_client_timeout_default_when_missing():
    cfg = make_config()
    del cfg["llm"]["timeoutS"]
    client = LLMClient(DictStore(cfg))
    assert client._timeout().read == 120.0


@pytest.mark.parametrize(
    ("value", "total", "connect"),
    [
        (30, 30.0, 15.0),
        (10, 10.0, 10.0),
        (0.5, 0.5, 0.5),
        (0, 30.0, 15.0),
        (-1, 30.0, 15.0),
        (None, 30.0, 15.0),
        ("abc", 30.0, 15.0),
        ("12", 12.0, 12.0),
        (float("nan"), 30.0, 15.0),
        (float("inf"), 30.0, 15.0),
        (9999, 600.0, 15.0),
    ],
)
def test_connection_timeout_helper(value, total, connect):
    timeout = _connection_timeout(value)
    assert timeout.read == total
    assert timeout.connect == connect


# ---------------------------------------------------------------------------
# Budget / reasoning effort + chat payload
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("label", "max_tokens", "reasoning_effort", "effort", "budget"),
    [
        (None, 768, "", "none", 768),
        ("fast", 768, "", "none", 768),
        ("FAST", 4096, "high", "none", 4096),
        (None, 768, "high", "high", 768),
        ("slow", 768, "", "low", 2048),
        ("slow", 768, "high", "high", 2048),
        ("slow", 4096, "", "low", 4096),
        ("slow", 100, "", "low", 2048),
        ("plan", 512, "low", "low", 512),
        ("plan", 512, "", "none", 512),
        (None, 768, " HIGH ", "high", 768),
        (None, 0, "", "none", 768),
        (None, -5, "", "none", 768),
        (None, "abc", "", "none", 768),
        (None, "1000", "", "none", 1000),
        (None, None, "", "none", 768),
    ],
)
def test_chat_payload_budget_and_effort(label, max_tokens, reasoning_effort, effort, budget):
    client = make_client(reasoningEffort=reasoning_effort)
    payload = client._build_payload(
        "chat", [{"role": "user", "content": "hi"}], max_tokens=max_tokens, stream=False, label=label
    )
    assert payload["reasoning_effort"] == effort
    assert payload["max_tokens"] == budget
    assert payload["model"] == "test-model"
    assert payload["stream"] is False
    assert payload["messages"] == [{"role": "user", "content": "hi"}]


def test_chat_payload_stream_true():
    client = make_client()
    payload = client._build_payload("chat", [], max_tokens=32, stream=True)
    assert payload["stream"] is True
    assert payload["max_tokens"] == 32


BASE_TOOL = {
    "type": "function",
    "function": {
        "name": "open_app",
        "description": "Open an application",
        "parameters": {"type": "object", "properties": {"name": {"type": "string"}}},
    },
}


@pytest.mark.parametrize("tools", [None, [], ()])
def test_chat_payload_omits_tools_when_empty(tools):
    client = make_client()
    payload = client._build_payload("chat", [], max_tokens=10, stream=False, tools=tools)
    assert "tools" not in payload
    assert "tool_choice" not in payload


def test_chat_payload_tools_passed_through_with_default_auto():
    client = make_client()
    payload = client._build_payload("chat", [], max_tokens=10, stream=False, tools=[BASE_TOOL])
    assert payload["tools"] == [BASE_TOOL]
    assert payload["tool_choice"] == "auto"


@pytest.mark.parametrize(
    "choice",
    ["auto", "none", "required", {"type": "function", "function": {"name": "open_app"}}],
)
def test_chat_payload_explicit_tool_choice(choice):
    client = make_client()
    payload = client._build_payload("chat", [], max_tokens=10, stream=False, tools=[BASE_TOOL], tool_choice=choice)
    assert payload["tool_choice"] == choice


def test_chat_payload_filters_falsy_tools():
    client = make_client()
    payload = client._build_payload("chat", [], max_tokens=10, stream=False, tools=[None, BASE_TOOL, {}])
    assert payload["tools"] == [BASE_TOOL]


def test_chat_payload_response_format_included_when_truthy():
    client = make_client()
    payload = client._build_payload("chat", [], max_tokens=10, stream=False, response_format={"type": "json_object"})
    assert payload["response_format"] == {"type": "json_object"}


@pytest.mark.parametrize("fmt", [None, {}])
def test_chat_payload_response_format_omitted_when_falsy(fmt):
    client = make_client()
    payload = client._build_payload("chat", [], max_tokens=10, stream=False, response_format=fmt)
    assert "response_format" not in payload


def test_chat_payload_requires_model():
    client = make_client(model="")
    with pytest.raises(LLMError, match="模型") as excinfo:
        client._build_payload("chat", [], max_tokens=10, stream=False)
    assert excinfo.value.kind == "config"


@pytest.mark.parametrize("messages", [None, "not a list", 5])
def test_build_payload_rejects_bad_messages(messages):
    client = make_client()
    with pytest.raises(LLMError, match="消息"):
        client._build_payload("chat", messages, max_tokens=10, stream=False)


# ---------------------------------------------------------------------------
# Responses payload
# ---------------------------------------------------------------------------


def test_responses_payload_basic():
    client = make_client(model="gpt-5")
    payload = client._build_payload(
        "openai-responses",
        [{"role": "system", "content": "be terse"}, {"role": "user", "content": "hi"}],
        max_tokens=300,
        stream=False,
    )
    assert payload["model"] == "gpt-5"
    assert payload["instructions"] == "be terse"
    assert payload["max_output_tokens"] == 300
    assert payload["stream"] is False
    assert payload["input"] == [{"type": "message", "role": "user", "content": [{"type": "input_text", "text": "hi"}]}]
    assert "tools" not in payload
    assert "tool_choice" not in payload
    assert "reasoning" not in payload
    assert "text" not in payload


def test_responses_payload_tools_and_choice_and_format():
    client = make_client(model="gpt-5")
    payload = client._build_payload(
        "openai-responses",
        [{"role": "user", "content": "hi"}],
        max_tokens=300,
        stream=True,
        tools=[BASE_TOOL],
        tool_choice="required",
        response_format={"type": "json_object"},
        label="slow",
    )
    assert payload["tools"] == [
        {
            "type": "function",
            "name": "open_app",
            "description": "Open an application",
            "parameters": BASE_TOOL["function"]["parameters"],
        }
    ]
    assert payload["tool_choice"] == "required"
    assert payload["text"] == {"format": {"type": "json_object"}}
    assert payload["stream"] is True
    assert payload["max_output_tokens"] == 2048
    assert payload["reasoning"] == {"effort": "low"}


def test_responses_payload_reasoning_included_only_when_not_none():
    client = make_client(model="gpt-5", reasoningEffort="high")
    payload = client._build_payload("openai-responses", [], max_tokens=100, stream=False, label="fast")
    assert "reasoning" not in payload
    payload2 = client._build_payload("openai-responses", [], max_tokens=100, stream=False)
    assert payload2["reasoning"] == {"effort": "high"}


def test_responses_payload_missing_model_raises():
    client = make_client(model="")
    with pytest.raises(LLMError, match="模型"):
        client._build_payload("openai-responses", [], max_tokens=10, stream=False)


def test_responses_payload_omits_instructions_when_no_system():
    client = make_client(model="m")
    payload = client._build_payload(
        "openai-responses", [{"role": "user", "content": "hi"}], max_tokens=10, stream=False
    )
    assert "instructions" not in payload


# ---------------------------------------------------------------------------
# Gemini payload
# ---------------------------------------------------------------------------


def test_gemini_payload_basic():
    client = make_client(model="")  # gemini does not embed the model in the payload
    payload = client._build_payload(
        "gemini",
        [{"role": "system", "content": "sys"}, {"role": "user", "content": "hi"}],
        max_tokens=200,
        stream=True,
        label="slow",
    )
    assert payload["systemInstruction"] == {"parts": [{"text": "sys"}]}
    assert payload["contents"] == [{"role": "user", "parts": [{"text": "hi"}]}]
    assert payload["generationConfig"] == {"maxOutputTokens": 2048}
    assert "tools" not in payload
    assert "toolConfig" not in payload
    assert "model" not in payload


def test_gemini_payload_tools_and_tool_choice():
    client = make_client()
    payload = client._build_payload(
        "gemini",
        [{"role": "user", "content": "hi"}],
        max_tokens=100,
        stream=False,
        tools=[BASE_TOOL],
        tool_choice="required",
    )
    assert payload["tools"] == [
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
    assert payload["toolConfig"] == {"functionCallingConfig": {"mode": "ANY"}}


def test_gemini_payload_tool_choice_without_tools_omitted():
    client = make_client()
    payload = client._build_payload("gemini", [], max_tokens=100, stream=False, tool_choice="auto")
    assert "tools" not in payload
    assert "toolConfig" not in payload


def test_gemini_payload_omits_system_instruction_when_none():
    client = make_client()
    payload = client._build_payload("gemini", [{"role": "user", "content": "hi"}], max_tokens=100, stream=False)
    assert "systemInstruction" not in payload


# ---------------------------------------------------------------------------
# Message conversion: OpenAI Responses
# ---------------------------------------------------------------------------


def test_messages_to_responses_system_and_developer_become_instructions():
    messages = [
        {"role": "system", "content": "sys"},
        {"role": "developer", "content": "dev"},
        {"role": "system", "content": [{"type": "text", "text": "a"}, {"type": "text", "text": "b"}]},
    ]
    instructions, items = _messages_to_responses_input(messages)
    assert instructions == "sys\n\ndev\n\na\nb"
    assert items == []


def test_messages_to_responses_user_text_and_image():
    messages = [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "what is this"},
                {
                    "type": "image_url",
                    "image_url": {"url": "data:image/png;base64,QUJD", "detail": "high"},
                },
                {"type": "image_url", "image_url": {"url": "https://x.example/i.png"}},
            ],
        }
    ]
    instructions, items = _messages_to_responses_input(messages)
    assert instructions == ""
    assert items == [
        {
            "type": "message",
            "role": "user",
            "content": [
                {"type": "input_text", "text": "what is this"},
                {"type": "input_image", "image_url": "data:image/png;base64,QUJD", "detail": "high"},
                {"type": "input_image", "image_url": "https://x.example/i.png"},
            ],
        }
    ]


def test_messages_to_responses_string_user_content():
    _, items = _messages_to_responses_input([{"role": "user", "content": "hello"}])
    assert items == [{"type": "message", "role": "user", "content": [{"type": "input_text", "text": "hello"}]}]


def test_messages_to_responses_empty_user_content_fallback():
    _, items = _messages_to_responses_input([{"role": "user", "content": ""}])
    assert items == [{"type": "message", "role": "user", "content": [{"type": "input_text", "text": ""}]}]


def test_messages_to_responses_assistant_text_and_tool_calls():
    messages = [
        {"role": "assistant", "content": "answer"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {"id": "c1", "type": "function", "function": {"name": "t", "arguments": '{"a": 1}'}},
                {"type": "function", "function": {"name": "u", "arguments": ""}},
            ],
        },
    ]
    _, items = _messages_to_responses_input(messages)
    assert items[0] == {
        "type": "message",
        "role": "assistant",
        "content": [{"type": "output_text", "text": "answer"}],
    }
    assert items[1] == {"type": "function_call", "call_id": "c1", "name": "t", "arguments": '{"a": 1}'}
    assert items[2]["name"] == "u"
    assert items[2]["arguments"] == "{}"
    assert items[2]["call_id"].startswith("call_")


def test_messages_to_responses_tool_results():
    messages = [
        {"role": "user", "content": "do it"},
        {"role": "tool", "tool_call_id": "c1", "content": '{"r": 2}'},
        {"role": "tool", "name": "lookup", "content": "plain"},
        {
            "role": "tool",
            "tool_call_id": "c2",
            "content": [{"type": "text", "text": "a"}, {"type": "text", "text": "b"}],
        },
    ]
    _, items = _messages_to_responses_input(messages)
    assert items[1] == {"type": "function_call_output", "call_id": "c1", "output": '{"r": 2}'}
    assert items[2] == {"type": "function_call_output", "call_id": "lookup", "output": "plain"}
    assert items[3] == {"type": "function_call_output", "call_id": "c2", "output": "a\nb"}


def test_messages_to_responses_unknown_role_treated_as_user():
    _, items = _messages_to_responses_input([{"role": "weird", "content": "x"}])
    assert items == [{"type": "message", "role": "user", "content": [{"type": "input_text", "text": "x"}]}]


def test_messages_to_responses_assistant_without_text_skips_message_item():
    _, items = _messages_to_responses_input(
        [
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [{"id": "c", "function": {"name": "n", "arguments": "{}"}}],
            }
        ]
    )
    assert len(items) == 1
    assert items[0]["type"] == "function_call"


# ---------------------------------------------------------------------------
# Message conversion: Gemini
# ---------------------------------------------------------------------------


def test_messages_to_gemini_system_and_contents():
    system_text, contents = _messages_to_gemini(
        [
            {"role": "system", "content": "sys"},
            {"role": "developer", "content": "dev"},
            {"role": "user", "content": "hi"},
            {"role": "assistant", "content": "ans"},
        ]
    )
    assert system_text == "sys\n\ndev"
    assert contents == [
        {"role": "user", "parts": [{"text": "hi"}]},
        {"role": "model", "parts": [{"text": "ans"}]},
    ]


def test_messages_to_gemini_user_text_and_data_url_image():
    _, contents = _messages_to_gemini(
        [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "what"},
                    {"type": "image_url", "image_url": {"url": "data:image/png;base64,QUJD"}},
                    {"type": "image_url", "image_url": {"url": "https://x.example/i.png"}},
                ],
            }
        ]
    )
    assert contents == [
        {
            "role": "user",
            "parts": [
                {"text": "what"},
                {"inlineData": {"mimeType": "image/png", "data": "QUJD"}},
            ],
        }
    ]


def test_messages_to_gemini_assistant_tool_calls_become_function_call():
    system_text, contents = _messages_to_gemini(
        [
            {"role": "user", "content": "go"},
            {
                "role": "assistant",
                "content": "calling",
                "tool_calls": [
                    {"id": "c1", "type": "function", "function": {"name": "t", "arguments": '{"a": 1}'}},
                    {"type": "function", "function": {"name": "u", "arguments": "{}"}},
                ],
            },
        ]
    )
    assert system_text == ""
    assert contents[1] == {
        "role": "model",
        "parts": [
            {"text": "calling"},
            {"functionCall": {"name": "t", "args": {"a": 1}}},
            {"functionCall": {"name": "u", "args": {}}},
        ],
    }


def test_messages_to_gemini_tool_result_uses_call_id_name_mapping():
    _, contents = _messages_to_gemini(
        [
            {"role": "user", "content": "go"},
            {
                "role": "assistant",
                "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "t", "arguments": "{}"}}],
            },
            {"role": "tool", "tool_call_id": "c1", "content": '{"r": 2}'},
        ]
    )
    assert contents[1]["role"] == "model"
    assert contents[2] == {"role": "user", "parts": [{"functionResponse": {"name": "t", "response": {"r": 2}}}]}


def test_messages_to_gemini_tool_result_plain_text_wrapped_as_result():
    _, contents = _messages_to_gemini(
        [
            {"role": "user", "content": "go"},
            {"role": "tool", "name": "foo", "content": "bar"},
        ]
    )
    assert contents[-1]["parts"][-1]["functionResponse"] == {"name": "foo", "response": {"result": "bar"}}


def test_messages_to_gemini_tool_result_json_list_wrapped():
    _, contents = _messages_to_gemini(
        [
            {"role": "user", "content": "go"},
            {"role": "tool", "tool_call_id": "missing", "content": "[1, 2]"},
        ]
    )
    assert contents[-1]["parts"][-1]["functionResponse"] == {"name": "tool", "response": {"result": [1, 2]}}


def test_messages_to_gemini_merges_consecutive_same_role():
    _, contents = _messages_to_gemini(
        [
            {"role": "user", "content": "one"},
            {"role": "user", "content": "two"},
            {"role": "assistant", "content": "a"},
            {"role": "assistant", "content": "b"},
        ]
    )
    assert contents == [
        {"role": "user", "parts": [{"text": "one"}, {"text": "two"}]},
        {"role": "model", "parts": [{"text": "a"}, {"text": "b"}]},
    ]


def test_messages_to_gemini_empty_user_content_skipped():
    _, contents = _messages_to_gemini([{"role": "user", "content": ""}, {"role": "user", "content": "x"}])
    assert contents == [{"role": "user", "parts": [{"text": "x"}]}]


def test_messages_to_gemini_unknown_role_treated_as_user():
    _, contents = _messages_to_gemini([{"role": "weird", "content": "x"}])
    assert contents == [{"role": "user", "parts": [{"text": "x"}]}]


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("data:image/png;base64,QUJD", {"mimeType": "image/png", "data": "QUJD"}),
        ("data:text/plain;base64,aGk=", {"mimeType": "text/plain", "data": "aGk="}),
        ("data:image/png,abc%20def", {"mimeType": "image/png", "data": "YWJjIGRlZg=="}),
        ("data:image/jpeg;base64,", None),
        ("data:;base64,QQ==", {"mimeType": "image/jpeg", "data": "QQ=="}),
        ("http://x.example/a.png", None),
        ("", None),
    ],
)
def test_data_url_to_inline(url, expected):
    assert _data_url_to_inline(url) == expected


# ---------------------------------------------------------------------------
# Tool definitions / choices mapping
# ---------------------------------------------------------------------------


def test_to_responses_tools_maps_to_flat_shape():
    tools = [
        {"type": "function", "function": {"name": "a", "description": "d", "parameters": {"type": "object"}}},
        {"type": "function", "function": {"name": "b"}},
        "bad",
        {"type": "function", "function": {"name": ""}},
    ]
    assert _to_responses_tools(tools) == [
        {"type": "function", "name": "a", "description": "d", "parameters": {"type": "object"}},
        {
            "type": "function",
            "name": "b",
            "description": "",
            "parameters": {"type": "object", "properties": {}},
        },
    ]


def test_to_responses_tools_empty_when_not_list():
    assert _to_responses_tools(None) == []
    assert _to_responses_tools("x") == []


def test_to_gemini_tools_wraps_function_declarations():
    tools = [
        {"type": "function", "function": {"name": "a", "description": "d", "parameters": {"type": "object"}}},
        {"type": "function", "function": {"name": "b"}},
        "bad",
        {"type": "function", "function": {"name": ""}},
    ]
    assert _to_gemini_tools(tools) == [
        {
            "functionDeclarations": [
                {"name": "a", "description": "d", "parameters": {"type": "object"}},
                {
                    "name": "b",
                    "description": "",
                    "parameters": {"type": "object", "properties": {}},
                },
            ]
        }
    ]


def test_to_gemini_tools_empty_when_not_list():
    assert _to_gemini_tools(None) == []
    assert _to_gemini_tools({}) == []


@pytest.mark.parametrize(
    ("choice", "expected"),
    [
        ("auto", "auto"),
        ("none", "none"),
        ("required", "required"),
        ({"type": "function", "function": {"name": "a"}}, {"type": "function", "name": "a"}),
        ({"type": "function", "name": "b"}, {"type": "function", "name": "b"}),
        ({"name": "c"}, {"name": "c"}),
        ("weird", "weird"),
        ({}, {}),
    ],
)
def test_to_responses_tool_choice(choice, expected):
    assert _to_responses_tool_choice(choice) == expected


@pytest.mark.parametrize(
    ("choice", "expected"),
    [
        (None, None),
        ("auto", {"functionCallingConfig": {"mode": "AUTO"}}),
        ("none", {"functionCallingConfig": {"mode": "NONE"}}),
        ("required", {"functionCallingConfig": {"mode": "ANY"}}),
        (
            {"type": "function", "function": {"name": "a"}},
            {"functionCallingConfig": {"mode": "ANY", "allowedFunctionNames": ["a"]}},
        ),
        (
            {"type": "function", "name": "b"},
            {"functionCallingConfig": {"mode": "ANY", "allowedFunctionNames": ["b"]}},
        ),
        ("weird", None),
        ({}, None),
    ],
)
def test_to_gemini_tool_choice(choice, expected):
    assert _to_gemini_tool_choice(choice) == expected


@pytest.mark.parametrize(
    ("fmt", "expected"),
    [
        (None, None),
        ({}, {}),
        ({"type": "json_object"}, {"type": "json_object"}),
        (
            {"type": "json_schema", "json_schema": {"name": "s", "schema": {"type": "object"}}},
            {"type": "json_schema", "name": "s", "schema": {"type": "object"}},
        ),
        (
            {"type": "json_schema", "json_schema": {"name": "s", "schema": {"type": "object"}, "strict": True}},
            {"type": "json_schema", "name": "s", "schema": {"type": "object"}, "strict": True},
        ),
        (
            {"type": "json_schema", "name": "s", "schema": {"type": "object"}},
            {"type": "json_schema", "name": "s", "schema": {"type": "object"}},
        ),
    ],
)
def test_to_responses_response_format(fmt, expected):
    assert _to_responses_response_format(fmt) == expected


# ---------------------------------------------------------------------------
# Small helpers: data_uri, parts, user_content, redaction, snippets, SSE
# ---------------------------------------------------------------------------


def test_data_uri_and_parts():
    assert data_uri(b"\xff\xd8") == "data:image/jpeg;base64,/9g="
    assert image_part(b"\xff\xd8") == {
        "type": "image_url",
        "image_url": {"url": "data:image/jpeg;base64,/9g=", "detail": "auto"},
    }
    assert text_part("x") == {"type": "text", "text": "x"}


def test_user_content_without_images_is_plain_text():
    assert user_content("hi") == "hi"
    assert user_content("hi", []) == "hi"
    assert user_content("hi", None) == "hi"


def test_user_content_with_images_includes_text_and_images():
    content = user_content("hi", [b"\xff\xd8"])
    assert content == [
        {"type": "text", "text": "hi"},
        {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,/9g=", "detail": "auto"}},
    ]


def test_user_content_with_empty_text_and_image_keeps_empty_text_part():
    content = user_content("", [b"\xff\xd8"])
    assert content[0] == {"type": "text", "text": ""}
    assert len(content) == 2


def test_redact_removes_secret_and_handles_empty():
    assert _redact("key=sk-abc here sk-abc", "sk-abc") == "key=*** here ***"
    assert _redact("nothing", "") == "nothing"
    assert _redact("x", None) == "x"


def test_snippet_truncates_and_collapses_whitespace():
    text = "x" * 400
    snippet = _snippet(text, 300)
    assert len(snippet) == 300
    assert _snippet("   ", 10) == ""
    assert _snippet("a\n\n  b", 10) == "a b"
    assert _snippet(123) == "123"


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        ("data: {}", "{}"),
        ("data:{}", "{}"),
        (" data: {}", "{}"),
        ("data: ", ""),
        ("event: x", None),
        ("", None),
        (": ping", None),
        ("data: [DONE]", "[DONE]"),
        ('data: {"a": "data: x"}', '{"a": "data: x"}'),
    ],
)
def test_extract_sse_data(line, expected):
    assert _extract_sse_data(line) == expected


def test_looks_like_sse():
    assert _looks_like_sse("data: {}\n") is True
    assert _looks_like_sse("event: x\n") is True
    assert _looks_like_sse('{"choices": []}') is False
    assert _looks_like_sse("") is False


def test_error_text_variants():
    assert _error_text({"message": "m"}) == "m"
    assert _error_text("str") == "str"
    assert "m2" in _error_text({"error": {"message": "m2"}})
    assert _error_text(None) == "None"


def test_looks_like_tool_declaration_error():
    for msg in (
        "tools is not supported",
        "unknown field tools",
        "invalid tools",
        "tool_choice not supported",
        "tool use not supported",
        "function calling is not supported",
    ):
        assert _looks_like_tool_declaration_error(msg) is True
    for msg in ("bad request", "model not found", "max_tokens too large", ""):
        assert _looks_like_tool_declaration_error(msg) is False


@pytest.mark.parametrize(
    ("status", "body", "kind", "retryable", "tool_error"),
    [
        (400, '{"error":{"message":"tools is not supported"}}', "tool_declaration", False, True),
        (400, '{"error":{"message":"bad request"}}', "http", False, False),
        (401, '{"error":{"message":"bad key"}}', "http", False, False),
        (404, "not found", "http", False, False),
        (422, '{"detail":"unknown parameter tool_choice"}', "tool_declaration", False, True),
        (429, "rate limited", "rate_limit", True, False),
        (500, "boom", "server", True, False),
        (503, "unavailable", "server", True, False),
    ],
)
def test_http_error_classification(status, body, kind, retryable, tool_error):
    err = _http_error(status, body, key="sk-secret")
    assert isinstance(err, LLMError)
    assert err.status == status
    assert err.kind == kind
    assert err.retryable is retryable
    assert err.tool_error is tool_error
    assert "sk-secret" not in str(err)
    assert f"HTTP {status}" in str(err)


def test_http_error_truncates_long_body_to_snippet():
    err = _http_error(502, "<html>" + "x" * 5000 + "</html>")
    assert len(str(err)) < 330
    assert "HTTP 502" in str(err)


def test_http_error_redacts_api_key_echo():
    err = _http_error(401, '{"error":{"message":"invalid key sk-echo"}}', key="sk-echo")
    assert "sk-echo" not in str(err)
    assert "***" in str(err)


# ---------------------------------------------------------------------------
# FakeBackend
# ---------------------------------------------------------------------------


def test_is_fake_mode_env(monkeypatch):
    assert is_fake_mode() is False
    monkeypatch.setenv("RESKYDIVE_FAKE_LLM", "1")
    assert is_fake_mode() is True
    monkeypatch.setenv("RESKYDIVE_FAKE_LLM", "0")
    assert is_fake_mode() is False
    monkeypatch.setenv("RESKYDIVE_FAKE_LLM", "true")
    assert is_fake_mode() is True


def test_fake_backend_defaults_and_calls_log():
    backend = FakeBackend()
    fast = backend.next_response([], "fast")
    assert fast.content in DEFAULT_FAKE_FAST
    assert fast.tool_calls == []
    assert fast.streamed is False
    slow = backend.next_response([], "slow")
    assert slow.content in DEFAULT_FAKE_SLOW
    plan = backend.next_response([], "plan")
    assert plan.content in DEFAULT_FAKE_PLAN
    assert backend.calls == [
        {"label": "fast", "content": fast.content},
        {"label": "slow", "content": slow.content},
        {"label": "plan", "content": plan.content},
    ]


@pytest.mark.parametrize(
    ("system_prompt", "expected_label"),
    [
        ("the task_completed flag is set", "slow"),
        ("please do a reflection", "slow"),
        ("请进行反思", "slow"),
        ("Available tools: click, type", "plan"),
        ("respond with tool_calls json", "plan"),
        ("use 计划工具 now", "plan"),
        ('return a JSON array of memories; "memor"', "memory"),
        ("return a json array of 记忆", "memory"),
        ('you are a watcher; output condition and "notify"', "watch"),
        ("plain system prompt", "fast"),
        ("", "fast"),
    ],
)
def test_fake_backend_infers_label_from_system_prompt(monkeypatch, system_prompt, expected_label):
    monkeypatch.delenv("RESKYDIVE_FAKE_SCRIPT", raising=False)
    backend = FakeBackend()
    backend.next_response([{"role": "system", "content": system_prompt}, {"role": "user", "content": "hi"}])
    assert backend.calls[-1]["label"] == expected_label


def test_fake_backend_list_content_system_prompt():
    backend = FakeBackend()
    backend.next_response([{"role": "system", "content": [{"type": "text", "text": "reflection"}]}])
    assert backend.calls[-1]["label"] == "slow"


def test_fake_backend_script_file_labels_cycle_and_repeat(tmp_path):
    script = {
        "fast": ["fast-1", "fast-2"],
        "slow": [{"content": "slow-1"}],
        "plan": [{"text": "plan-1"}],
    }
    path = tmp_path / "fake.json"
    path.write_text(json.dumps(script), encoding="utf-8")
    backend = FakeBackend(str(path))
    assert [backend.next_response([], "fast").content for _ in range(3)] == ["fast-1", "fast-2", "fast-2"]
    assert backend.next_response([], "slow").content == "slow-1"
    assert backend.next_response([], "plan").content == "plan-1"


def test_fake_backend_script_calls_list_with_labels_and_unlabeled(tmp_path):
    script = {
        "calls": [
            {"label": "slow", "content": "s1"},
            {"content": "u1"},
            {"content": "u2"},
        ]
    }
    path = tmp_path / "fake.json"
    path.write_text(json.dumps(script), encoding="utf-8")
    backend = FakeBackend(str(path))
    assert backend.next_response([], "fast").content == "u1"
    assert backend.next_response([], "fast").content == "u2"
    assert backend.next_response([], "fast").content == "u2"
    assert backend.next_response([], "slow").content == "s1"


def test_fake_backend_script_string_label_seq(tmp_path):
    path = tmp_path / "fake.json"
    path.write_text(json.dumps({"fast": "only", "memory": ["m1", "m2"]}), encoding="utf-8")
    backend = FakeBackend(str(path))
    assert backend.next_response([], "fast").content == "only"
    assert backend.next_response([], "memory").content == "m1"


def test_fake_backend_script_env_var(tmp_path, monkeypatch):
    path = tmp_path / "env.json"
    path.write_text(json.dumps({"fast": ["from-env"]}), encoding="utf-8")
    monkeypatch.setenv("RESKYDIVE_FAKE_SCRIPT", str(path))
    backend = FakeBackend()
    assert backend.next_response([], "fast").content == "from-env"


@pytest.mark.parametrize("content", ["{bad json", "[]", "{}"])
def test_fake_backend_invalid_or_empty_script_falls_back_to_defaults(tmp_path, content):
    path = tmp_path / "fake.json"
    path.write_text(content, encoding="utf-8")
    backend = FakeBackend(str(path))
    assert backend.next_response([], "fast").content in DEFAULT_FAKE_FAST


def test_fake_backend_missing_script_file_falls_back_to_defaults(tmp_path):
    backend = FakeBackend(str(tmp_path / "does-not-exist.json"))
    assert backend.next_response([], "fast").content in DEFAULT_FAKE_FAST


def test_fake_backend_tool_calls_are_normalized(tmp_path):
    script = {
        "plan": [
            {
                "content": "",
                "tool_calls": [
                    {"id": "c1", "type": "function", "function": {"name": "open_app", "arguments": '{"name":"calc"}'}},
                    {"name": "flat", "arguments": {"x": 1}},
                    {"functionCall": {"name": "gem", "args": {"y": 2}}},
                    {"name": ""},
                ],
            }
        ]
    }
    path = tmp_path / "fake.json"
    path.write_text(json.dumps(script), encoding="utf-8")
    backend = FakeBackend(str(path))
    result = backend.next_response([], "plan")
    assert result.content == ""
    assert [c["function"]["name"] for c in result.tool_calls] == ["open_app", "flat", "gem"]
    assert result.tool_calls[0]["id"] == "c1"
    assert json.loads(result.tool_calls[0]["function"]["arguments"]) == {"name": "calc"}
    assert json.loads(result.tool_calls[1]["function"]["arguments"]) == {"x": 1}
    assert result.tool_calls[1]["id"].startswith("call_")
    assert json.loads(result.tool_calls[2]["function"]["arguments"]) == {"y": 2}


def test_fake_backend_slow_reflect_label_fallback(tmp_path):
    path = tmp_path / "fake.json"
    path.write_text(json.dumps({"reflect": ["reflect-only"]}), encoding="utf-8")
    backend = FakeBackend(str(path))
    assert backend.next_response([], "slow").content == "reflect-only"

    path.write_text(json.dumps({"slow": ["slow-only"]}), encoding="utf-8")
    os.utime(path, (path.stat().st_atime + 5, path.stat().st_mtime + 5))
    backend2 = FakeBackend(str(path))
    assert backend2.next_response([], "reflect").content == "slow-only"


def test_fake_backend_reloads_script_when_file_changes(tmp_path):
    path = tmp_path / "fake.json"
    path.write_text(json.dumps({"fast": ["one"]}), encoding="utf-8")
    backend = FakeBackend(str(path))
    assert backend.next_response([], "fast").content == "one"
    path.write_text(json.dumps({"fast": ["two"]}), encoding="utf-8")
    stat = path.stat()
    os.utime(path, (stat.st_atime + 10, stat.st_mtime + 10))
    assert backend.next_response([], "fast").content == "two"


def test_fake_backend_label_used_for_unknown_label_defaults(tmp_path):
    path = tmp_path / "fake.json"
    path.write_text(json.dumps({"plan": ["p1"]}), encoding="utf-8")
    backend = FakeBackend(str(path))
    result = backend.next_response([], "fast")
    assert result.content in DEFAULT_FAKE_FAST


# ---------------------------------------------------------------------------
# Fake-mode client behaviour
# ---------------------------------------------------------------------------


def test_client_fake_flag_from_env_and_explicit_backend(monkeypatch):
    cfg = DictStore(make_config())
    assert LLMClient(cfg).fake is False
    assert LLMClient(cfg).fake_backend is None
    monkeypatch.setenv("RESKYDIVE_FAKE_LLM", "1")
    client = LLMClient(cfg)
    assert client.fake is True
    assert isinstance(client.fake_backend, FakeBackend)
    explicit = FakeBackend()
    client2 = LLMClient(cfg, explicit)
    assert client2.fake is True
    assert client2.fake_backend is explicit


def test_fake_client_complete_and_stream_work_without_config(tmp_path):
    script = {
        "fast": ["hello world from fake"],
        "plan": [{"content": "", "tool_calls": [{"name": "open_app", "arguments": {"name": "calc"}}]}],
    }
    path = tmp_path / "fake.json"
    path.write_text(json.dumps(script), encoding="utf-8")
    client = LLMClient(DictStore(make_config(base_url="", api_key="", model="")), FakeBackend(str(path)))
    result = run(client.complete([{"role": "user", "content": "hi"}], label="fast"))
    assert result.content == "hello world from fake"
    assert result.streamed is False
    # tools/response_format are ignored in fake mode
    result2 = run(
        client.complete([{"role": "user", "content": "hi"}], label="fast", tools=[BASE_TOOL], tool_choice="required")
    )
    assert result2.content == "hello world from fake"


def test_fake_client_stream_emits_deltas_and_tool_deltas(tmp_path):
    script = {"plan": [{"content": "", "tool_calls": [{"name": "open_app", "arguments": {"name": "calc"}}]}]}
    path = tmp_path / "fake.json"
    path.write_text(json.dumps(script), encoding="utf-8")
    client = LLMClient(DictStore(make_config()), FakeBackend(str(path)))
    deltas: list[str] = []
    tool_deltas: list[dict] = []
    result = run(
        client.stream(
            [{"role": "user", "content": "hi"}],
            label="plan",
            on_delta=deltas.append,
            on_tool_delta=tool_deltas.append,
        )
    )
    assert result.streamed is True
    assert result.content == ""
    assert result.tool_calls[0]["function"]["name"] == "open_app"
    assert tool_deltas == [
        {
            "index": 0,
            "id": result.tool_calls[0]["id"],
            "name": "open_app",
            "arguments_delta": '{"name": "calc"}',
            "final": True,
        }
    ]


def test_fake_client_stream_text_deltas_concatenate(tmp_path):
    script = {"fast": ["hello world"]}
    path = tmp_path / "fake.json"
    path.write_text(json.dumps(script), encoding="utf-8")
    client = LLMClient(DictStore(make_config()), FakeBackend(str(path)))
    deltas: list[str] = []
    result = run(client.stream([{"role": "user", "content": "hi"}], label="fast", on_delta=deltas.append))
    assert result.content == "hello world"
    assert result.streamed is True
    assert len(deltas) >= 2
    assert "".join(deltas) == "hello world"


def test_fake_client_stream_accepts_async_callbacks(tmp_path):
    path = tmp_path / "fake.json"
    path.write_text(json.dumps({"fast": ["async text"]}), encoding="utf-8")
    client = LLMClient(DictStore(make_config()), FakeBackend(str(path)))
    seen: list[str] = []

    async def on_delta(piece: str) -> None:
        seen.append(piece)

    result = run(client.stream([{"role": "user", "content": "hi"}], label="fast", on_delta=on_delta))
    assert result.content == "async text"
    assert "".join(seen) == "async text"


def test_fake_client_stream_callback_exception_is_swallowed(tmp_path):
    path = tmp_path / "fake.json"
    path.write_text(json.dumps({"fast": ["abc"]}), encoding="utf-8")
    client = LLMClient(DictStore(make_config()), FakeBackend(str(path)))

    def failing(piece: str) -> None:
        raise RuntimeError("boom")

    result = run(client.stream([{"role": "user", "content": "hi"}], label="fast", on_delta=failing))
    assert result.content == "abc"


def test_fake_client_stream_without_backend_uses_env(monkeypatch):
    monkeypatch.setenv("RESKYDIVE_FAKE_LLM", "1")
    client = LLMClient(DictStore(make_config()))
    result = run(client.stream([{"role": "user", "content": "hi"}]))
    assert result.streamed is True
    assert result.content in DEFAULT_FAKE_FAST


def test_fake_client_test_connection_never_touches_network():
    client = LLMClient(DictStore(make_config()), FakeBackend())
    ok, message = run(
        client.test_connection(base_url="ftp://not-a-url", model="", api_key="sk-secret", protocol="bogus")
    )
    assert ok is True
    assert message == "连接成功（模拟模式，0 ms）"
    assert "sk-secret" not in message


def test_client_fake_backend_receives_messages_and_label():
    backend = FakeBackend()
    client = LLMClient(DictStore(make_config()), backend)
    run(client.complete([{"role": "user", "content": "hi"}], label="memory"))
    assert backend.calls[-1]["label"] == "memory"
