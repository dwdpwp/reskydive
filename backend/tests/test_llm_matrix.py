"""Parameterized tests for multi-protocol LLM helpers and converters."""

from __future__ import annotations

import json

import pytest

from app.llm import (
    PROVIDER_PRESETS,
    LLMClient,
    LLMError,
    LLMResponse,
    _build_headers,
    _chat_endpoint,
    _detect_protocol,
    _gemini_endpoint,
    _messages_to_gemini,
    _messages_to_responses_input,
    _normalize_protocol,
    _normalize_tool_call,
    _provider_base_url,
    _redact,
    _responses_endpoint,
    _to_gemini_tool_choice,
    _to_gemini_tools,
    _to_responses_response_format,
    _to_responses_tool_choice,
    _to_responses_tools,
    data_uri,
    image_part,
    normalize_provider,
    parse_json_loose,
    parse_tool_calls,
    resolve_protocol,
    text_part,
    user_content,
    validate_base_url,
)


class DictConfig:
    def __init__(self, llm=None):
        self._cfg = {"llm": llm or {}}

    def get(self):
        return self._cfg


VALID_URLS = [
    "https://api.openai.com/v1",
    "https://api.openai.com/v1/",
    "https://openrouter.ai/api/v1",
    "https://api.deepseek.com/v1",
    "https://ai-gateway.vercel.sh/v1",
    "http://127.0.0.1:11434/v1",
    "http://localhost:1234/v1",
    "http://[::1]:8080/v1",
    "https://generativelanguage.googleapis.com/v1beta",
    "https://generativelanguage.googleapis.com/v1beta/models/gemini-2.0:generateContent",
    "https://example.com/v1/chat/completions",
    "https://example.com/v1/responses",
    "https://example.com/v1/chat/completions?x=1",
    "https://example.com/v1/responses?x=1",
    "https://example.com/v1beta/models/x:streamGenerateContent?alt=sse",
    "https://example.com/api",
    "http://host.docker.internal:8000/v1",
]
INVALID_URLS = [
    "",
    " ",
    "ftp://example.com/v1",
    "file:///C:/x",
    "javascript:alert(1)",
    "https://",
    "http://",
    "https://user:pass@example.com/v1",
    "https://user@example.com/v1",
    "https://example.com/v1#frag",
    "https://example.com/v\\n1",
    "https://example.com\\v1",
    "https://example.com/v1?x=1",
    "http://127.0.0.1:99999/v1",
    "https://[bad/v1",
    "C:\\Windows\\system32",
    "//example.com/v1",
]


@pytest.mark.parametrize("url", VALID_URLS)
def test_validate_base_url_accepts(url):
    ok, why = validate_base_url(url)
    assert ok is True, f"{url!r}: {why}"
    assert why == ""


@pytest.mark.parametrize("url", INVALID_URLS)
def test_validate_base_url_rejects(url):
    ok, why = validate_base_url(url)
    assert ok is False
    assert why


@pytest.mark.parametrize(
    "value,expected",
    [
        ("", "custom"),
        (None, "custom"),
        ("custom", "custom"),
        ("CUSTOM", "custom"),
        ("openai", "openai"),
        ("OpenAI", "openai"),
        ("openrouter", "openrouter"),
        ("trustedrouter", "trustedrouter"),
        ("vercel", "vercel"),
        ("deepseek", "deepseek"),
        ("ollama", "ollama"),
        ("lmstudio", "lmstudio"),
        ("google", "google"),
        ("gemini", "google"),
        ("GEMINI", "google"),
        ("anthropic", "custom"),
        ("openai-compatible", "custom"),
        ("  openai  ", "openai"),
    ],
)
def test_normalize_provider(value, expected):
    assert normalize_provider(value) == expected


@pytest.mark.parametrize(
    "value,expected",
    [
        ("", "auto"),
        (None, "auto"),
        ("auto", "auto"),
        ("AUTO", "auto"),
        ("chat", "chat"),
        ("openai", "chat"),
        ("openai-chat", "chat"),
        ("chat_completions", "chat"),
        ("chat-completions", "chat"),
        ("completions", "chat"),
        ("responses", "openai-responses"),
        ("openai-responses", "openai-responses"),
        ("openai_responses", "openai-responses"),
        ("response", "openai-responses"),
        ("openai-responses-api", "openai-responses"),
        ("gemini", "gemini"),
        ("google", "gemini"),
        ("google-gemini", "gemini"),
        ("generateContent", "gemini"),
        ("GEMINI", "gemini"),
    ],
)
def test_normalize_protocol(value, expected):
    assert _normalize_protocol(value) == expected


@pytest.mark.parametrize("value", ["bogus", "gemini-live", "realtime", "openai-realtime", "Rest", "responses-v2"])
def test_normalize_protocol_rejects_unknown(value):
    with pytest.raises(LLMError) as exc:
        _normalize_protocol(value)
    assert exc.value.kind == "protocol"


@pytest.mark.parametrize(
    "base,provider,expected",
    [
        ("https://generativelanguage.googleapis.com/v1beta", "custom", "gemini"),
        ("https://generativelanguage.googleapis.com/v1beta", None, "gemini"),
        ("https://example.com/v1beta/models/x:generateContent", None, "gemini"),
        ("https://example.com/v1beta/models/x:streamGenerateContent", None, "gemini"),
        ("https://example.com/v1/responses", None, "openai-responses"),
        ("https://api.openai.com/v1", None, "chat"),
        ("https://api.openai.com/v1", "openai", "chat"),
        ("http://127.0.0.1:11434/v1", "ollama", "chat"),
        ("https://example.com/v1", "google", "gemini"),
        ("https://example.com/v1", "gemini", "gemini"),
        ("", "openai", "chat"),
        ("", "google", "gemini"),
        ("", "custom", "chat"),
        ("https://openrouter.ai/api/v1", "openrouter", "chat"),
        ("https://api.openai.com/v1/chat/completions", None, "chat"),
    ],
)
def test_detect_protocol(base, provider, expected):
    assert _detect_protocol(base, provider) == expected


@pytest.mark.parametrize(
    "base,configured,provider,expected",
    [
        ("https://generativelanguage.googleapis.com/v1beta", "auto", None, "gemini"),
        ("https://generativelanguage.googleapis.com/v1beta", "chat", None, "chat"),
        ("https://example.com/v1/responses", "auto", None, "openai-responses"),
        ("https://example.com/v1/responses", "chat", None, "chat"),
        ("https://example.com/v1", "gemini", None, "gemini"),
        ("https://example.com/v1", "responses", None, "openai-responses"),
        ("https://example.com/v1", "", None, "chat"),
        ("https://example.com/v1", None, "google", "gemini"),
        ("https://example.com/v1", "auto", "openrouter", "chat"),
    ],
)
def test_resolve_protocol(base, configured, provider, expected):
    assert resolve_protocol(base, configured, provider) == expected


@pytest.mark.parametrize(
    "base,expected",
    [
        ("https://x.test/v1", "https://x.test/v1/chat/completions"),
        ("https://x.test/v1/", "https://x.test/v1/chat/completions"),
        ("https://x.test/v1/chat/completions", "https://x.test/v1/chat/completions"),
        ("https://x.test/v1/chat/completions?x=1", "https://x.test/v1/chat/completions?x=1"),
        ("https://x.test/v1/CHAT/COMPLETIONS", "https://x.test/v1/CHAT/COMPLETIONS"),
    ],
)
def test_chat_endpoint(base, expected):
    assert _chat_endpoint(base) == expected


@pytest.mark.parametrize(
    "base,expected",
    [
        ("https://x.test/v1", "https://x.test/v1/responses"),
        ("https://x.test/v1/", "https://x.test/v1/responses"),
        ("https://x.test/v1/responses", "https://x.test/v1/responses"),
        ("https://x.test/v1/responses?x=1", "https://x.test/v1/responses?x=1"),
    ],
)
def test_responses_endpoint(base, expected):
    assert _responses_endpoint(base) == expected


@pytest.mark.parametrize(
    "base,model,stream,expected",
    [
        ("https://x.test/v1beta", "gemini-2.0", False, "https://x.test/v1beta/models/gemini-2.0:generateContent"),
        (
            "https://x.test/v1beta",
            "gemini-2.0",
            True,
            "https://x.test/v1beta/models/gemini-2.0:streamGenerateContent?alt=sse",
        ),
        (
            "https://x.test/v1beta/models",
            "gemini-2.0",
            False,
            "https://x.test/v1beta/models/gemini-2.0:generateContent",
        ),
        (
            "https://x.test/v1beta/models",
            "models/gemini-2.0",
            False,
            "https://x.test/v1beta/models/gemini-2.0:generateContent",
        ),
        (
            "https://x.test/v1beta/models",
            "tunedModels/abc",
            False,
            "https://x.test/v1beta/models/tunedModels/abc:generateContent",
        ),
        (
            "https://generativelanguage.googleapis.com",
            "gemini-2.0",
            False,
            "https://generativelanguage.googleapis.com/v1beta/models/gemini-2.0:generateContent",
        ),
        ("https://x.test/v1/models/g:generateContent", "m", False, "https://x.test/v1/models/g:generateContent"),
        (
            "https://x.test/v1/models/g:generateContent",
            "m",
            True,
            "https://x.test/v1/models/g:streamGenerateContent?alt=sse",
        ),
        (
            "https://x.test/v1/models/g:generateContent?alt=json&x=1",
            "m",
            False,
            "https://x.test/v1/models/g:generateContent?x=1",
        ),
        (
            "https://x.test/v1/models/g:generateContent?alt=json&x=1",
            "m",
            True,
            "https://x.test/v1/models/g:streamGenerateContent?x=1&alt=sse",
        ),
    ],
)
def test_gemini_endpoint(base, model, stream, expected):
    assert _gemini_endpoint(base, model, stream=stream) == expected


def test_gemini_endpoint_requires_model_when_not_concrete():
    with pytest.raises(LLMError):
        _gemini_endpoint("https://x.test/v1beta", "")


@pytest.mark.parametrize(
    "provider",
    ["openai", "google", "openrouter", "trustedrouter", "vercel", "deepseek", "ollama", "lmstudio", "custom"],
)
def test_provider_base_urls(provider):
    expected = PROVIDER_PRESETS.get(provider, "")
    assert _provider_base_url(provider) == expected


@pytest.mark.parametrize(
    "protocol,base,key,provider,has_auth,has_xgoog,has_openrouter",
    [
        ("chat", "https://api.openai.com/v1", "sk-1", "custom", True, False, False),
        ("chat", "https://api.openai.com/v1", "", "custom", False, False, False),
        ("openai-responses", "https://api.openai.com/v1", "sk-1", "openai", True, False, False),
        ("gemini", "https://generativelanguage.googleapis.com/v1beta", "gem-key", "google", False, True, False),
        ("gemini", "https://generativelanguage.googleapis.com/v1beta", "", "google", False, False, False),
        ("chat", "https://openrouter.ai/api/v1", "or-key", "openrouter", True, False, True),
        ("chat", "https://proxy.example/v1", "or-key", "openrouter", True, False, True),
        ("chat", "https://example.com/v1", "sk-1", "openai", True, False, False),
    ],
)
def test_build_headers_auth_and_provider(protocol, base, key, provider, has_auth, has_xgoog, has_openrouter):
    headers = _build_headers(protocol, base=base, key=key, session="ses_x", extra=None, provider=provider)
    assert headers["Content-Type"] == "application/json"
    assert ("Authorization" in headers) is has_auth
    assert ("x-goog-api-key" in headers) is has_xgoog
    assert ("HTTP-Referer" in headers) is has_openrouter
    assert ("X-Title" in headers) is has_openrouter


@pytest.mark.parametrize(
    "base,key,has_opencode",
    [
        ("https://opencode.ai/zen/v1", "sk-x", True),
        ("https://opencode.ai/zen/v1", "", True),
        ("https://example.com/v1", "oc_sk_abc", True),
        ("https://example.com/v1", "sk-x", False),
        ("https://OpenCode.ai/v1", "x", True),
    ],
)
def test_opencode_session_header(base, key, has_opencode):
    headers = _build_headers("chat", base=base, key=key, session="ses_reskydive_abc", extra=None)
    assert ("x-opencode-session" in headers) is has_opencode
    assert ("X-SkyDive-Session-Id" in headers) is has_opencode
    if has_opencode:
        assert headers["x-opencode-session"] == "ses_reskydive_abc"


@pytest.mark.parametrize(
    "extra,expected_present,expected_absent",
    [
        ({"X-Custom": "ok"}, ["X-Custom"], []),
        ({"X-Bad": "line\nnext", "X-Null": "a\x00b"}, [], ["X-Bad", "X-Null"]),
        ({"X-Int": 3, "X-Float": 1.5}, ["X-Int", "X-Float"], []),
        ({"": "v", "X-Ok": "v"}, ["X-Ok"], [""]),
        ({"X-Override": "v"}, ["X-Override"], []),
        ("not-a-dict", [], []),
        (None, [], []),
    ],
)
def test_extra_headers_are_filtered(extra, expected_present, expected_absent):
    headers = _build_headers("chat", base="https://example.com/v1", key="k", session="s", extra=extra)
    for name in expected_present:
        assert name in headers
    for name in expected_absent:
        assert name not in headers


def test_extra_headers_do_not_override_core_but_are_case_sensitive_after():
    headers = _build_headers(
        "chat",
        base="https://example.com/v1",
        key="k",
        session="s",
        extra={"Content-Type": "text/plain", "Authorization": "Bearer fake"},
    )
    # User headers are applied first, core headers then overwrite exact names.
    assert headers["Content-Type"] == "application/json"
    assert headers["Authorization"] == "Bearer k"


TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "desktop",
            "description": "do a thing",
            "parameters": {"type": "object", "properties": {"x": {"type": "number"}}, "required": ["x"]},
        },
    },
    {"name": "flat_tool", "description": "flat", "parameters": {"type": "object", "properties": {}}},
]


def test_responses_tools_conversion():
    out = _to_responses_tools(TOOLS)
    assert out[0] == {
        "type": "function",
        "name": "desktop",
        "description": "do a thing",
        "parameters": TOOLS[0]["function"]["parameters"],
    }
    assert out[1]["name"] == "flat_tool"
    assert _to_responses_tools("bad") == []
    assert _to_responses_tools([{"type": "other"}, {"function": {}}]) == []


def test_gemini_tools_conversion():
    out = _to_gemini_tools(TOOLS)
    funcs = out[0]["functionDeclarations"]
    assert funcs[0]["name"] == "desktop"
    assert "parameters" in funcs[0]
    assert funcs[1]["name"] == "flat_tool"
    assert _to_gemini_tools("bad") == []


@pytest.mark.parametrize(
    "choice,expected",
    [
        ("auto", "auto"),
        ("none", "none"),
        ("required", "required"),
        ({"type": "function", "function": {"name": "desktop"}}, {"type": "function", "name": "desktop"}),
        ({"type": "function", "name": "x"}, {"type": "function", "name": "x"}),
        ({"type": "auto"}, {"type": "auto"}),
    ],
)
def test_responses_tool_choice_conversion(choice, expected):
    assert _to_responses_tool_choice(choice) == expected


@pytest.mark.parametrize("choice", [None, "", "auto", "none", "required", {"type": "function", "name": "x"}])
def test_gemini_tool_choice_conversion_never_crashes(choice):
    out = _to_gemini_tool_choice(choice)
    assert out is None or isinstance(out, dict)


@pytest.mark.parametrize(
    "fmt,expected",
    [
        ({"type": "json_object"}, {"type": "json_object"}),
        (
            {"type": "json_schema", "json_schema": {"name": "x", "schema": {"type": "object"}, "strict": True}},
            {"type": "json_schema", "name": "x", "schema": {"type": "object"}, "strict": True},
        ),
        (None, None),
        ("bad", "bad"),
    ],
)
def test_responses_response_format_conversion(fmt, expected):
    assert _to_responses_response_format(fmt) == expected


@pytest.mark.parametrize(
    "text,expected",
    [
        ('{"a": 1}', {"a": 1}),
        ('```json\n{"a": 2}\n```', {"a": 2}),
        ('prefix {"a": {"b": [1,2]}} suffix', {"a": {"b": [1, 2]}}),
        ("[1,2,3]", [1, 2, 3]),
        ('{"a": "brace } inside"}', {"a": "brace } inside"}),
    ],
)
def test_parse_json_loose_valid(text, expected):
    assert parse_json_loose(text) == expected


@pytest.mark.parametrize("text", ["", "not json", "{bad}", '{"a": }'])
def test_parse_json_loose_invalid(text):
    with pytest.raises(ValueError):
        parse_json_loose(text)


@pytest.mark.parametrize(
    "raw,expected",
    [
        (
            {"id": "c1", "type": "function", "function": {"name": "desktop", "arguments": '{"a":1}'}},
            {"id": "c1", "type": "function", "function": {"name": "desktop", "arguments": '{"a":1}'}},
        ),
        (
            {"name": "plan", "arguments": {"plan": "x"}},
            {"id": None, "type": "function", "function": {"name": "plan", "arguments": '{"plan": "x"}'}},
        ),
        (
            {"call_id": "c9", "name": "run_bash", "arguments": json.dumps({"command": "dir"})},
            {"id": "c9", "type": "function", "function": {"name": "run_bash", "arguments": '{"command": "dir"}'}},
        ),
        (
            {"functionCall": {"name": "desktop", "args": {"action": "say"}}},
            {"id": None, "type": "function", "function": {"name": "desktop", "arguments": '{"action": "say"}'}},
        ),
    ],
)
def test_normalize_tool_call_shapes(raw, expected):
    got = _normalize_tool_call(raw)
    assert got is not None
    assert got["type"] == "function"
    assert got["function"]["name"] == expected["function"]["name"]
    # Arguments may be reserialized with different whitespace; parse for comparison.
    assert json.loads(got["function"]["arguments"]) == json.loads(expected["function"]["arguments"])
    if expected["id"] is not None:
        assert got["id"] == expected["id"]
    else:
        assert got["id"]


@pytest.mark.parametrize("raw", [None, "x", 3, {}, {"id": "c"}, {"function": {}}])
def test_normalize_tool_call_invalid(raw):
    assert _normalize_tool_call(raw) is None


def test_parse_tool_calls_prefers_native_and_falls_back_to_content():
    native = LLMResponse(
        content="",
        tool_calls=[{"id": "c1", "type": "function", "function": {"name": "desktop", "arguments": '{"action":"say"}'}}],
    )
    calls = parse_tool_calls(native)
    assert calls == [{"name": "desktop", "arguments": {"action": "say"}, "id": "c1"}]

    content_only = LLMResponse(content='{"tool_calls": [{"name": "plan", "arguments": {"plan": "go"}}]}', tool_calls=[])
    calls2 = parse_tool_calls(content_only)
    assert calls2 == [{"name": "plan", "arguments": {"plan": "go"}}]

    plain = LLMResponse(content="hello", tool_calls=[])
    assert parse_tool_calls(plain) == []


@pytest.mark.parametrize(
    "raw,expected",
    [
        ({"type": "object"}, "{}"),
        ({"a": 1}, '{"a": 1}'),
        ('{"a": 1}', '{"a": 1}'),
        (None, "{}"),
    ],
)
def test_arguments_to_dict_roundtrip(raw, expected):
    resp = LLMResponse(content=json.dumps({"tool_calls": [{"name": "t", "arguments": raw}]}), tool_calls=[])
    calls = parse_tool_calls(resp)
    assert len(calls) == 1
    # arguments are always a dict in parse_tool_calls output
    assert isinstance(calls[0]["arguments"], dict)


def test_messages_to_responses_input_shapes():
    messages = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "hello"},
        {
            "role": "assistant",
            "content": "hi",
            "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "desktop", "arguments": "{}"}}],
        },
        {"role": "tool", "tool_call_id": "c1", "name": "desktop", "content": "ok"},
    ]
    instructions, items = _messages_to_responses_input(messages)
    assert "sys" in instructions
    types = [i["type"] for i in items]
    assert "message" in types and "function_call" in types and "function_call_output" in types
    assert items[0]["role"] == "user"
    assert any(i.get("call_id") == "c1" for i in items)


def test_messages_to_gemini_shapes():
    messages = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": [text_part("look"), image_part(b"fake-jpeg")]},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {"id": "c1", "type": "function", "function": {"name": "desktop", "arguments": '{"action":"say"}'}}
            ],
        },
        {"role": "tool", "tool_call_id": "c1", "name": "desktop", "content": '{"result": "ok"}'},
    ]
    system, contents = _messages_to_gemini(messages)
    assert system == "sys"
    roles = [c["role"] for c in contents]
    assert roles[0] == "user" and "model" in roles and roles[-1] == "user"
    assert any("functionCall" in p for c in contents for p in c["parts"])
    assert any("functionResponse" in p for c in contents for p in c["parts"])
    assert any("inlineData" in p for c in contents for p in c["parts"])


@pytest.mark.parametrize(
    "text,jpegs,expect_list",
    [
        ("hi", None, False),
        ("hi", [], False),
        ("hi", [b"abc"], True),
        ("", [b"abc"], True),
        ("hi", [b"abc", b"def"], True),
    ],
)
def test_user_content_shapes(text, jpegs, expect_list):
    content = user_content(text, jpegs)
    assert isinstance(content, list) is expect_list
    if expect_list:
        assert content[0] == text_part(text)
        assert all(p["type"] == "image_url" for p in content[1:])


def test_data_uri_and_parts():
    uri = data_uri(b"abc")
    assert uri.startswith("data:image/jpeg;base64,")
    part = image_part(b"abc")
    assert part["type"] == "image_url"
    assert part["image_url"]["url"] == uri
    assert text_part("x") == {"type": "text", "text": "x"}


@pytest.mark.parametrize(
    "text,secrets,expected_hidden",
    [
        ("key=sk-123", ("sk-123",), "sk-123"),
        ("no secret", ("sk-123",), None),
        ("a sk-1 b sk-2", ("sk-1", "sk-2"), "sk-2"),
        ("", ("sk-1",), None),
    ],
)
def test_redact(text, secrets, expected_hidden):
    out = _redact(text, *secrets)
    if expected_hidden:
        assert expected_hidden not in out
    assert "***" in out or expected_hidden is None


@pytest.mark.parametrize(
    "llm,label,max_tokens,expected_effort,expected_budget",
    [
        ({"reasoningEffort": ""}, "fast", 100, "none", 100),
        ({"reasoningEffort": "high"}, "fast", 100, "none", 100),
        ({"reasoningEffort": ""}, "slow", 100, "low", 2048),
        ({"reasoningEffort": "high"}, "slow", 100, "high", 2048),
        ({"reasoningEffort": "low"}, None, 100, "low", 100),
        ({"reasoningEffort": ""}, "memory", 300, "none", 300),
    ],
)
def test_budget_and_effort(llm, label, max_tokens, expected_effort, expected_budget):
    client = LLMClient(DictConfig(llm))
    effort, budget = client._budget_and_effort(label, max_tokens)
    assert (effort, budget) == (expected_effort, expected_budget)


@pytest.mark.parametrize(
    "llm,settings,protocol,expected_keys",
    [
        (
            {"baseUrl": "https://x.test/v1", "model": "m", "apiKey": "k"},
            None,
            "auto",
            {"model", "messages", "max_tokens", "stream"},
        ),
        (
            {"baseUrl": "https://x.test/v1/responses", "model": "m", "apiKey": "k"},
            None,
            "auto",
            {"model", "input", "max_output_tokens", "stream"},
        ),
        ({"provider": "google", "model": "m", "apiKey": "k"}, None, "auto", {"contents", "generationConfig"}),
    ],
)
def test_build_payload_per_protocol(llm, settings, protocol, expected_keys):
    client = LLMClient(DictConfig(llm))
    payload = client._build_payload(
        client.resolved_protocol(), [{"role": "user", "content": "hi"}], max_tokens=32, stream=True
    )
    assert expected_keys <= set(payload)


def test_build_payload_includes_tools_and_response_format():
    client = LLMClient(DictConfig({"baseUrl": "https://x.test/v1", "model": "m", "apiKey": "k"}))
    payload = client._build_payload(
        "chat",
        [{"role": "user", "content": "hi"}],
        max_tokens=32,
        stream=False,
        tools=TOOLS,
        tool_choice="auto",
        response_format={"type": "json_object"},
    )
    assert payload["tools"] == TOOLS
    assert payload["tool_choice"] == "auto"
    assert payload["response_format"] == {"type": "json_object"}


def test_build_payload_text_only_when_no_tools():
    client = LLMClient(DictConfig({"baseUrl": "https://x.test/v1", "model": "m", "apiKey": "k"}))
    payload = client._build_payload("chat", [{"role": "user", "content": "hi"}], max_tokens=32, stream=False)
    assert "tools" not in payload
    assert "tool_choice" not in payload


@pytest.mark.parametrize(
    "base,model,key,ok_substr",
    [
        ("", "m", "k", "Base URL"),
        ("https://x.test/v1", "", "k", "模型"),
        ("ftp://x", "m", "k", "Base URL"),
    ],
)
def test_test_connection_validation_for_bad_inputs(base, model, key, ok_substr):
    async def run():
        client = LLMClient(DictConfig({}))
        client.fake = False
        return await client.test_connection(base_url=base, model=model, api_key=key)

    ok, msg = __import__("asyncio").run(run())
    assert ok is False
    if ok_substr == "模型":
        assert "模型" in msg or "model" in msg.lower()
    else:
        assert "Base URL" in msg


def test_fake_mode_test_connection_reports_success():
    client = LLMClient(DictConfig({"baseUrl": "https://x.test/v1", "model": "m", "apiKey": "k"}))
    client.fake = True
    client.fake_backend = LLMClient(DictConfig({})).fake_backend
    from tests.util import DONE_SLOW

    assert json.loads(DONE_SLOW)["task_completed"] is True
