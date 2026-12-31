"""Parameterized tests for realtime ASR helpers, configuration and codecs."""

from __future__ import annotations

import base64

import pytest

from app.realtime import (
    OPENAI_REALTIME_DEFAULT_ENDPOINT,
    OPENAI_REALTIME_DEFAULT_MODEL,
    RealtimeConfig,
    RealtimeConfigError,
    RealtimeEvent,
    StreamCodec,
    build_codec,
    clean_asr_text,
    describe_exception,
    handshake_ack_matches,
    normalize_language,
    normalize_realtime_provider,
    pcm16_b64,
    protocol_error_message,
    realtime_requested,
    redact_url,
    resample_pcm16,
    resolve_realtime_config,
    sanitize_error_text,
    validate_ws_url,
)


@pytest.mark.parametrize(
    "raw,expected",
    [
        (None, ""),
        ("", ""),
        (" hello ", "hello"),
        ("a\r\nb", "a\nb"),
        ("a\rb", "a\nb"),
        ("a\t\tb", "a b"),
        ("<|zh|><|NEUTRAL|><|Speech|>你好", "你好"),
        ("你 好", "你好"),
        ("hello world", "hello world"),
        ("你好 world", "你好 world"),
        ("<b>bold</b>", "bold"),
        ("a\n\n b \n c", "a\nb\nc"),
        (["a", "b"], "a b"),
        (("a", None, "b"), "a b"),
        ("<|en|>Hello", "Hello"),
    ],
)
def test_clean_asr_text(raw, expected):
    assert clean_asr_text(raw) == expected


@pytest.mark.parametrize(
    "value,expected",
    [
        (None, ""),
        ("", ""),
        ("zh", "zh"),
        ("ZH", "zh"),
        ("zh-CN", "zh"),
        ("zh_CN", "zh"),
        ("cmn", "zh"),
        ("cmn-Hans", "zh"),
        ("en", "en"),
        ("en-US", "en"),
        ("EN-us", "en"),
        ("ja", "ja"),
        ("ja-JP", "ja"),
        ("ko", "ko"),
        ("yue", "yue"),
        ("yue-HK", "yue"),
        ("fr", ""),
        ("de", ""),
        ("es", ""),
        ("xx-YY", ""),
        (" ", ""),
    ],
)
def test_normalize_language(value, expected):
    assert normalize_language(value) == expected


@pytest.mark.parametrize(
    "value,expected",
    [
        ("", "off"),
        (None, "off"),
        ("off", "off"),
        ("none", "off"),
        ("disabled", "off"),
        ("false", "off"),
        ("stream", "stream"),
        ("websocket", "stream"),
        ("ws", "stream"),
        ("generic", "stream"),
        ("openai", "openai-realtime"),
        ("openai-realtime", "openai-realtime"),
        ("openai_realtime", "openai-realtime"),
        ("openai_realtime_transcription", "openai-realtime"),
        ("gemini", "gemini-live"),
        ("gemini-live", "gemini-live"),
        ("gemini_live", "gemini-live"),
        ("google", "gemini-live"),
        ("google-gemini-live", "gemini-live"),
        ("OPENAI", "openai-realtime"),
        ("gemini-live", "gemini-live"),
        ("bogus", "bogus"),
    ],
)
def test_normalize_realtime_provider(value, expected):
    assert normalize_realtime_provider(value) == expected


@pytest.mark.parametrize(
    "url,ok",
    [
        ("wss://example.com/ws", True),
        ("ws://127.0.0.1:8080/stream", True),
        ("WSS://example.com/ws", True),
        ("https://example.com/ws", False),
        ("http://example.com", False),
        ("", False),
        ("   ", False),
        ("ws://", False),
        ("not-a-url", False),
    ],
)
def test_validate_ws_url(url, ok):
    if ok:
        assert validate_ws_url(url) == url.strip()
    else:
        with pytest.raises(RealtimeConfigError):
            validate_ws_url(url)


@pytest.mark.parametrize(
    "url,expected",
    [
        ("wss://user:pass@example.com/ws?key=secret123&x=1#frag", "wss://***@example.com/ws?key=%2A%2A%2A&x=1"),
        ("wss://example.com/ws?token=abc", "wss://example.com/ws?token=%2A%2A%2A"),
        ("wss://example.com/ws?api_key=abc&apikey=def", "wss://example.com/ws?api_key=%2A%2A%2A&apikey=%2A%2A%2A"),
        ("wss://example.com/ws", "wss://example.com/ws"),
        ("https://x.test/v1", "https://x.test/v1"),
    ],
)
def test_redact_url(url, expected):
    assert redact_url(url) == expected


@pytest.mark.parametrize(
    "voice,expected",
    [
        ({"realtimeEnabled": True, "realtimeProvider": "openai"}, True),
        ({"realtimeEnabled": False, "realtimeProvider": "openai"}, False),
        ({"realtimeEnabled": False, "realtimeProvider": "stream"}, False),
        ({"realtimeEnabled": True, "realtimeProvider": "off"}, True),
        ({"realtimeProvider": "openai"}, True),
        ({"realtimeProvider": "stream"}, True),
        ({"realtimeProvider": "off"}, False),
        ({}, False),
    ],
)
def test_realtime_requested(voice, expected):
    assert realtime_requested(voice) is expected


@pytest.mark.parametrize("provider", ["stream", "openai-realtime", "gemini-live"])
def test_resolve_realtime_codec_build(provider):
    cfg = RealtimeConfig(provider=provider, endpoint="wss://example.com/ws", model="m", key="k", language="zh")
    codec = build_codec(cfg)
    assert (
        codec.provider
        == ({"stream": "stream", "openai-realtime": "openai-realtime", "gemini-live": "gemini-live"}[provider])
    )


def test_build_codec_rejects_unknown():
    with pytest.raises(RealtimeConfigError):
        build_codec(RealtimeConfig(provider="nope", endpoint="wss://x"))


@pytest.mark.parametrize(
    "voice,match",
    [
        ({"realtimeProvider": "off"}, "未启用"),
        ({"realtimeProvider": "bogus"}, "不支持"),
        ({"realtimeProvider": "stream"}, "realtimeEndpoint"),
    ],
)
def test_resolve_realtime_config_errors(voice, match):
    with pytest.raises(RealtimeConfigError) as exc:
        resolve_realtime_config(voice)
    assert match in str(exc.value)


def test_resolve_stream_config():
    cfg = resolve_realtime_config(
        {"realtimeProvider": "stream", "realtimeEndpoint": "wss://x.test/ws", "realtimeModel": "m", "language": "en-US"}
    )
    assert cfg.provider == "stream"
    assert cfg.endpoint == "wss://x.test/ws"
    assert cfg.model == "m"
    assert cfg.language == "en"
    assert cfg.sample_rate == 16000


def test_resolve_openai_config_requires_key():
    with pytest.raises(RealtimeConfigError):
        resolve_realtime_config({"realtimeProvider": "openai-realtime"})
    cfg = resolve_realtime_config({"realtimeProvider": "openai-realtime", "realtimeKey": "sk-rt"})
    assert cfg.endpoint == OPENAI_REALTIME_DEFAULT_ENDPOINT
    assert cfg.model == OPENAI_REALTIME_DEFAULT_MODEL
    assert cfg.secrets() == ("sk-rt",)


def test_resolve_gemini_config_with_placeholder_and_query():
    cfg = resolve_realtime_config({"realtimeProvider": "gemini-live", "realtimeKey": "gm-key"})
    assert cfg.endpoint.startswith("wss://generativelanguage.googleapis.com/")
    assert "key=gm-key" in cfg.endpoint
    assert cfg.model.startswith("models/")
    assert "gm-key" in cfg.secrets()
    assert "gm-key" not in cfg.safe_url()
    cfg2 = resolve_realtime_config(
        {"realtimeProvider": "gemini-live", "realtimeKey": "k2", "realtimeEndpoint": "wss://x.test/ws?key={key}&alt=1"}
    )
    assert "key=k2" in cfg2.endpoint and "alt=1" in cfg2.endpoint


def test_resolve_shared_fallback_rules():
    voice = {
        "realtimeProvider": "openai-realtime",
        "realtimeKey": "",
        "asrKey": "shared-key",
        "asrEndpoint": "wss://shared.test/ws",
        "asrModel": "shared-model",
    }
    cfg = resolve_realtime_config(voice, allow_shared_fallback=True)
    assert cfg.endpoint == "wss://shared.test/ws"
    assert cfg.model == "shared-model"
    assert cfg.key == "shared-key"
    cfg2 = resolve_realtime_config({**voice, "realtimeKey": "rt-key"}, allow_shared_fallback=False)
    assert cfg2.key == "rt-key"
    assert cfg2.endpoint == OPENAI_REALTIME_DEFAULT_ENDPOINT


def test_legacy_local_model_not_used_as_realtime_model_fallback():
    voice = {"realtimeProvider": "openai-realtime", "realtimeKey": "k", "asrModel": "FunAudioLLM/SenseVoiceSmall"}
    cfg = resolve_realtime_config(voice)
    assert cfg.model == OPENAI_REALTIME_DEFAULT_MODEL


@pytest.mark.parametrize(
    "pcm,src,dst,expected_len",
    [
        (b"\x00\x00" * 1600, 16000, 16000, 3200),
        (b"\x00\x00" * 800, 8000, 16000, 3200),
        (b"\x00\x00" * 1600, 16000, 8000, 1600),
        (b"", 16000, 24000, 0),
        (b"\x00", 16000, 24000, 0),
    ],
)
def test_resample_pcm16(pcm, src, dst, expected_len):
    out = resample_pcm16(pcm, src, dst)
    assert isinstance(out, (bytes, bytearray))
    assert len(out) == expected_len


def test_pcm16_b64_roundtrip():
    data = b"\x01\x02\x03\x04"
    assert base64.b64decode(pcm16_b64(data)) == data


@pytest.mark.parametrize(
    "text,secrets,expected_absent,expected_max",
    [
        ("Bearer abcdefgh12345", [], "abcdefgh12345", 300),
        ("header sk-1234567890", [], "sk-1234567890", 300),
        ("url?token=abc123", [], "abc123", 300),
        ("my secret is TOP-SECRET", ["TOP-SECRET"], "TOP-SECRET", 300),
        ("x" * 400, [], None, 300),
        ("", [], None, 300),
    ],
)
def test_sanitize_error_text(text, secrets, expected_absent, expected_max):
    out = sanitize_error_text(text, secrets)
    assert len(out) <= expected_max
    if expected_absent:
        assert expected_absent not in out


def test_describe_exception_prefixes_and_hides_secret():
    exc = RuntimeError("failed with sk-secret-123456")
    out = describe_exception(exc, ["sk-secret-123456"], prefix="上下文：")
    assert out.startswith("上下文：")
    assert "sk-secret-123456" not in out
    assert "***" in out


@pytest.mark.parametrize(
    "provider,data,expected",
    [
        ("openai-realtime", {"type": "session.created"}, True),
        ("openai-realtime", {"type": "session.updated"}, True),
        ("openai-realtime", {"type": "error"}, False),
        ("gemini-live", {"setupComplete": {"x": 1}}, True),
        ("gemini-live", {"setup_complete": True}, True),
        ("gemini-live", {"x": 1}, False),
        ("stream", {"anything": 1}, True),
    ],
)
def test_handshake_ack_matches(provider, data, expected):
    assert handshake_ack_matches(provider, data) is expected


@pytest.mark.parametrize(
    "data,expected",
    [
        ({"type": "error", "error": {"message": "bad key"}}, "bad key"),
        ({"error": {"code": "x"}}, "x"),
        ({"error": {"status": "denied"}}, "denied"),
        ({"error": {"message": ""}}, "实时语音服务返回错误"),
        ({"type": "error"}, "实时语音服务返回错误"),
        ({"type": "error", "message": "boom"}, "boom"),
        ({"error": "plain"}, "plain"),
        ({"type": "ok"}, None),
        ("x", None),
    ],
)
def test_protocol_error_message(data, expected):
    assert protocol_error_message(data) == expected


def test_stream_codec_audio_and_commit_messages():
    codec = StreamCodec(language="zh-CN")
    assert codec.language == "zh"
    msg = codec.audio_message(b"\x01\x02")
    assert msg["type"] == "audio"
    assert base64.b64decode(msg["data"]) == b"\x01\x02"
    assert codec.commit_message() == {"type": "eof"}


@pytest.mark.parametrize(
    "data,expected_kind,expected_text",
    [
        ({"type": "partial", "text": "你 好"}, "partial", "你好"),
        ({"type": "final", "text": "完成"}, "final", "完成"),
        ({"type": "transcript.partial", "transcript": "abc"}, "partial", "abc"),
        ({"type": "transcript.final", "transcript": "abc"}, "final", "abc"),
        ({"partial": "p"}, "partial", "p"),
        ({"final": "f"}, "final", "f"),
        ({"text": "plain"}, "partial", "plain"),
        ({"text": ""}, None, ""),
        ({}, None, ""),
    ],
)
def test_stream_codec_handle(data, expected_kind, expected_text):
    events = StreamCodec().handle(data)
    if expected_kind is None:
        assert events == []
    else:
        assert events
        assert isinstance(events[0], RealtimeEvent)
        assert events[0].kind == expected_kind
        assert events[0].text == expected_text


def test_realtime_config_helpers_and_secret_redaction():
    cfg = RealtimeConfig(provider="stream", endpoint="wss://x.test/ws?token=secret&x=1", key="k-1")
    assert "secret" in cfg.secrets()
    assert "k-1" in cfg.secrets()
    assert "secret" not in cfg.safe_url()
    assert cfg.host_label() == "x.test"
    cfg2 = RealtimeConfig(provider="stream", endpoint="not a url", key="")
    assert cfg2.safe_url()
    assert cfg2.host_label()
