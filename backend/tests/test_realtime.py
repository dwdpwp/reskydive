"""Unit tests for :mod:`app.realtime` config resolution and protocol codecs.

No network or API keys are used here; live WebSocket behaviour is covered in
``test_realtime_ws.py`` against local mock servers.
"""

from __future__ import annotations

import base64
import struct
import unittest
from typing import Any
from urllib.parse import parse_qs, urlsplit

from app import realtime as rt
from app.realtime import (
    CAPTURE_SAMPLE_RATE,
    GEMINI_LIVE_DEFAULT_ENDPOINT,
    GEMINI_LIVE_DEFAULT_MODEL,
    OPENAI_REALTIME_DEFAULT_ENDPOINT,
    OPENAI_REALTIME_DEFAULT_MODEL,
    OPENAI_SAMPLE_RATE,
    GeminiLiveCodec,
    OpenAIRealtimeCodec,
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


def _pcm(*values: int) -> bytes:
    return b"".join(struct.pack("<h", v) for v in values)


def _decode_b64_pcm(text: str) -> tuple[int, ...]:
    raw = base64.b64decode(text)
    return struct.unpack(f"<{len(raw) // 2}h", raw)


class _ConfigBase(unittest.TestCase):
    """Shared helpers for ``resolve_realtime_config`` tests."""

    def resolve(self, **voice: Any) -> RealtimeConfig:
        payload: dict[str, Any] = {"realtimeProvider": "stream"}
        payload.update(voice)
        return resolve_realtime_config(payload)

    def assert_resolve_error(self, fragment: str, **voice: Any) -> None:
        with self.assertRaises(RealtimeConfigError) as ctx:
            self.resolve(**voice)
        self.assertIn(fragment, str(ctx.exception))


class ProviderNormalizationTests(unittest.TestCase):
    """``normalize_realtime_provider`` accepts documented aliases."""

    def test_aliases(self) -> None:
        cases = {
            None: "off",
            "": "off",
            "off": "off",
            " OFF ": "off",
            "none": "off",
            "disabled": "off",
            "false": "off",
            "stream": "stream",
            "websocket": "stream",
            "ws": "stream",
            "generic": "stream",
            "openai": "openai-realtime",
            "openai-realtime": "openai-realtime",
            "openai_realtime": "openai-realtime",
            "openai_realtime_transcription": "openai-realtime",
            "gemini": "gemini-live",
            "gemini-live": "gemini-live",
            "gemini_live": "gemini-live",
            "google": "gemini-live",
            "google-gemini-live": "gemini-live",
        }
        for raw, expected in cases.items():
            with self.subTest(raw=raw):
                self.assertEqual(normalize_realtime_provider(raw), expected)

    def test_unknown_value_is_preserved_lowercased(self) -> None:
        self.assertEqual(normalize_realtime_provider("Deepgram-Live "), "deepgram-live")

    def test_non_string_values(self) -> None:
        self.assertEqual(normalize_realtime_provider(123), "123")
        self.assertEqual(normalize_realtime_provider(["stream"]), "['stream']")


class UrlTests(unittest.TestCase):
    """``validate_ws_url`` and ``redact_url``."""

    def test_valid_urls(self) -> None:
        for url in (
            "ws://127.0.0.1:9001/asr",
            "wss://example.com/realtime?intent=transcription",
            "  ws://localhost:8080  ",
        ):
            with self.subTest(url=url):
                self.assertEqual(validate_ws_url(url), url.strip())

    def test_invalid_urls(self) -> None:
        cases = {
            "": "未配置",
            "   ": "未配置",
            "https://example.com/ws": "必须以 ws:// 或 wss:// 开头",
            "http://localhost:8000": "必须以 ws:// 或 wss:// 开头",
            "ws://": "缺少主机名",
            "wss:///path": "缺少主机名",
            "not a url": "必须以 ws:// 或 wss:// 开头",
        }
        for url, fragment in cases.items():
            with self.subTest(url=url):
                with self.assertRaises(RealtimeConfigError) as ctx:
                    validate_ws_url(url, label="voice.realtimeEndpoint")
                self.assertIn("voice.realtimeEndpoint", str(ctx.exception))
                self.assertIn(fragment, str(ctx.exception))

    def test_redact_url_hides_query_secrets_and_fragment(self) -> None:
        redacted = redact_url(
            "wss://user:pass@example.com/ws?key=topsecret&api_key=k2&apikey=k3"
            "&token=t4&access_token=t5&auth=a6&intent=transcription#frag"
        )
        self.assertNotIn("topsecret", redacted)
        self.assertNotIn("user:pass", redacted)
        self.assertNotIn("k2", redacted)
        self.assertNotIn("k3", redacted)
        self.assertNotIn("t4", redacted)
        self.assertNotIn("t5", redacted)
        self.assertNotIn("a6", redacted)
        self.assertNotIn("frag", redacted)
        self.assertIn("***", redacted)
        self.assertIn("intent=transcription", redacted)
        self.assertIn("example.com", redacted)

    def test_redact_url_without_secrets_is_unchanged(self) -> None:
        self.assertEqual(redact_url("ws://127.0.0.1:9001/asr"), "ws://127.0.0.1:9001/asr")

    def test_redact_url_empty(self) -> None:
        self.assertEqual(redact_url(""), "")


class RealtimeRequestedTests(unittest.TestCase):
    """Legacy (no flag) vs. new (``realtimeEnabled``) schema selection."""

    def test_legacy_schema_provider_enables(self) -> None:
        self.assertTrue(realtime_requested({"realtimeProvider": "stream"}))
        self.assertTrue(realtime_requested({"realtimeProvider": "openai"}))
        self.assertTrue(realtime_requested({"realtimeProvider": "gemini-live"}))
        self.assertFalse(realtime_requested({"realtimeProvider": "off"}))
        self.assertFalse(realtime_requested({"realtimeProvider": ""}))
        self.assertFalse(realtime_requested({}))
        # Unknown explicit providers count as "requested" so the resolver can
        # report a configuration error instead of silently using local ASR.
        self.assertTrue(realtime_requested({"realtimeProvider": "bogus"}))

    def test_new_schema_requires_flag(self) -> None:
        self.assertFalse(realtime_requested({"realtimeEnabled": False, "realtimeProvider": "stream"}))
        self.assertFalse(realtime_requested({"realtimeEnabled": False, "realtimeProvider": "openai"}))
        self.assertTrue(realtime_requested({"realtimeEnabled": True, "realtimeProvider": "stream"}))
        self.assertTrue(realtime_requested({"realtimeEnabled": True, "realtimeProvider": "off"}))
        self.assertTrue(realtime_requested({"realtimeEnabled": True}))

    def test_new_schema_truthy_values(self) -> None:
        self.assertTrue(realtime_requested({"realtimeEnabled": 1, "realtimeProvider": "off"}))
        self.assertFalse(realtime_requested({"realtimeEnabled": 0, "realtimeProvider": "stream"}))
        self.assertFalse(realtime_requested({"realtimeEnabled": None, "realtimeProvider": "stream"}))


class StreamConfigTests(_ConfigBase):
    """``resolve_realtime_config`` for the generic stream provider."""

    def test_requires_endpoint(self) -> None:
        self.assert_resolve_error("需要配置 voice.realtimeEndpoint", realtimeEndpoint="")
        self.assert_resolve_error("需要配置 voice.realtimeEndpoint", realtimeEndpoint="   ")

    def test_rejects_non_ws_endpoint(self) -> None:
        self.assert_resolve_error("必须以 ws:// 或 wss:// 开头", realtimeEndpoint="https://asr.example/ws")

    def test_minimal_config(self) -> None:
        cfg = self.resolve(realtimeEndpoint="ws://127.0.0.1:9001/asr")
        self.assertEqual(cfg.provider, "stream")
        self.assertEqual(cfg.endpoint, "ws://127.0.0.1:9001/asr")
        self.assertEqual(cfg.key, "")
        self.assertEqual(cfg.model, "")
        self.assertEqual(cfg.language, "")
        self.assertEqual(cfg.sample_rate, CAPTURE_SAMPLE_RATE)

    def test_all_fields(self) -> None:
        cfg = self.resolve(
            realtimeEndpoint="wss://asr.example/stream",
            realtimeKey="secret-key",
            realtimeModel="ignored-model",
            language="zh-CN",
        )
        self.assertEqual(cfg.endpoint, "wss://asr.example/stream")
        self.assertEqual(cfg.key, "secret-key")
        self.assertEqual(cfg.model, "ignored-model")
        self.assertEqual(cfg.language, "zh")

    def test_falls_back_to_shared_asr_fields(self) -> None:
        cfg = self.resolve(
            asrEndpoint="wss://shared.example/asr",
            asrModel="shared-asr-model",
            asrKey="shared-key",
        )
        self.assertEqual(cfg.endpoint, "wss://shared.example/asr")
        self.assertEqual(cfg.model, "shared-asr-model")
        self.assertEqual(cfg.key, "shared-key")

    def test_realtime_fields_take_precedence(self) -> None:
        cfg = self.resolve(
            realtimeEndpoint="wss://rt.example/ws",
            realtimeModel="rt-model",
            realtimeKey="rt-key",
            asrEndpoint="wss://shared.example/asr",
            asrModel="shared-model",
            asrKey="shared-key",
        )
        self.assertEqual(cfg.endpoint, "wss://rt.example/ws")
        self.assertEqual(cfg.model, "rt-model")
        self.assertEqual(cfg.key, "rt-key")

    def test_legacy_local_model_is_not_a_fallback_model(self) -> None:
        cfg = self.resolve(
            realtimeEndpoint="ws://127.0.0.1:9001/asr",
            asrModel="FunAudioLLM/SenseVoiceSmall",
        )
        self.assertEqual(cfg.model, "")

    def test_shared_fallback_can_be_disabled(self) -> None:
        with self.assertRaises(RealtimeConfigError) as ctx:
            resolve_realtime_config(
                {
                    "realtimeProvider": "stream",
                    "asrEndpoint": "wss://shared.example/asr",
                    "asrKey": "shared-key",
                },
                allow_shared_fallback=False,
            )
        self.assertIn("voice.realtimeEndpoint", str(ctx.exception))

    def test_off_provider_raises(self) -> None:
        with self.assertRaises(RealtimeConfigError) as ctx:
            resolve_realtime_config({"realtimeProvider": "off"})
        self.assertIn("未启用实时语音", str(ctx.exception))

    def test_unknown_provider_raises(self) -> None:
        with self.assertRaises(RealtimeConfigError) as ctx:
            resolve_realtime_config({"realtimeProvider": "deepgram"})
        self.assertIn("deepgram", str(ctx.exception))
        self.assertIn("不支持", str(ctx.exception))

    def test_non_string_fields_tolerated(self) -> None:
        with self.assertRaises(RealtimeConfigError):
            self.resolve(realtimeEndpoint=123)
        self.assertIsInstance(validate_ws_url("ws://h/x"), str)


class OpenAIConfigTests(_ConfigBase):
    """``resolve_realtime_config`` for ``openai-realtime``."""

    def test_requires_key(self) -> None:
        self.assert_resolve_error("需要配置 voice.realtimeKey", realtimeProvider="openai-realtime")

    def test_default_endpoint_and_model(self) -> None:
        cfg = self.resolve(realtimeProvider="openai-realtime", realtimeKey="sk-test")
        self.assertEqual(cfg.provider, "openai-realtime")
        self.assertEqual(cfg.endpoint, OPENAI_REALTIME_DEFAULT_ENDPOINT)
        self.assertEqual(cfg.model, OPENAI_REALTIME_DEFAULT_MODEL)
        self.assertEqual(cfg.language, "")
        self.assertEqual(cfg.sample_rate, CAPTURE_SAMPLE_RATE)

    def test_custom_endpoint_model_language(self) -> None:
        cfg = self.resolve(
            realtimeProvider="openai-realtime",
            realtimeEndpoint="wss://mock.local/realtime",
            realtimeModel="gpt-4o-mini-transcribe",
            realtimeKey="sk-test",
            language="en-US",
        )
        self.assertEqual(cfg.endpoint, "wss://mock.local/realtime")
        self.assertEqual(cfg.model, "gpt-4o-mini-transcribe")
        self.assertEqual(cfg.language, "en")

    def test_key_falls_back_to_asr_key(self) -> None:
        cfg = self.resolve(realtimeProvider="openai-realtime", asrKey="sk-shared")
        self.assertEqual(cfg.key, "sk-shared")

    def test_realtime_key_wins_over_asr_key(self) -> None:
        cfg = self.resolve(realtimeProvider="openai-realtime", realtimeKey="sk-rt", asrKey="sk-shared")
        self.assertEqual(cfg.key, "sk-rt")

    def test_endpoint_falls_back_to_asr_endpoint(self) -> None:
        cfg = self.resolve(
            realtimeProvider="openai-realtime",
            realtimeKey="sk-test",
            asrEndpoint="wss://shared.example/realtime",
        )
        self.assertEqual(cfg.endpoint, "wss://shared.example/realtime")

    def test_invalid_endpoint_scheme(self) -> None:
        self.assert_resolve_error(
            "必须以 ws:// 或 wss:// 开头",
            realtimeProvider="openai-realtime",
            realtimeKey="sk-test",
            realtimeEndpoint="https://api.openai.com/v1/realtime",
        )

    def test_model_fallback_to_asr_model_except_local(self) -> None:
        cfg = self.resolve(
            realtimeProvider="openai-realtime",
            realtimeKey="sk-test",
            asrModel="whisper-1",
        )
        self.assertEqual(cfg.model, "whisper-1")
        cfg2 = self.resolve(
            realtimeProvider="openai-realtime",
            realtimeKey="sk-test",
            asrModel="FunAudioLLM/SenseVoiceSmall",
        )
        self.assertEqual(cfg2.model, OPENAI_REALTIME_DEFAULT_MODEL)

    def test_whitespace_is_stripped(self) -> None:
        cfg = self.resolve(
            realtimeProvider="openai-realtime",
            realtimeKey="  sk-test  ",
            realtimeModel="  gpt-4o-transcribe  ",
            realtimeEndpoint="  wss://mock.local/realtime  ",
        )
        self.assertEqual(cfg.key, "sk-test")
        self.assertEqual(cfg.model, "gpt-4o-transcribe")
        self.assertEqual(cfg.endpoint, "wss://mock.local/realtime")


class GeminiConfigTests(_ConfigBase):
    """``resolve_realtime_config`` for ``gemini-live``."""

    def test_requires_key(self) -> None:
        self.assert_resolve_error("需要配置 voice.realtimeKey", realtimeProvider="gemini-live")

    def test_default_endpoint_gets_key_query(self) -> None:
        cfg = self.resolve(realtimeProvider="gemini-live", realtimeKey="AIza-secret")
        self.assertTrue(cfg.endpoint.startswith(GEMINI_LIVE_DEFAULT_ENDPOINT))
        self.assertEqual(cfg.endpoint, f"{GEMINI_LIVE_DEFAULT_ENDPOINT}?key=AIza-secret")
        self.assertEqual(cfg.model, f"models/{GEMINI_LIVE_DEFAULT_MODEL}")
        self.assertEqual(cfg.sample_rate, CAPTURE_SAMPLE_RATE)

    def test_endpoint_with_query_appends_with_ampersand(self) -> None:
        cfg = self.resolve(
            realtimeProvider="gemini-live",
            realtimeEndpoint="wss://gemini.local/ws?alt=sse",
            realtimeKey="AIza-secret",
        )
        self.assertEqual(cfg.endpoint, "wss://gemini.local/ws?alt=sse&key=AIza-secret")

    def test_key_placeholder_is_substituted_and_quoted(self) -> None:
        cfg = self.resolve(
            realtimeProvider="gemini-live",
            realtimeEndpoint="wss://gemini.local/ws?key={key}",
            realtimeKey="a/b+c=d",
        )
        query = parse_qs(urlsplit(cfg.endpoint).query)
        self.assertEqual(query["key"], ["a/b+c=d"])
        self.assertNotIn("{key}", cfg.endpoint)

    def test_key_placeholder_requires_key(self) -> None:
        self.assert_resolve_error(
            "需要配置 voice.realtimeKey",
            realtimeProvider="gemini-live",
            realtimeEndpoint="wss://gemini.local/ws?key={key}",
        )

    def test_endpoint_with_existing_key_needs_no_config_key(self) -> None:
        cfg = self.resolve(
            realtimeProvider="gemini-live",
            realtimeEndpoint="wss://gemini.local/ws?key=already-there",
        )
        self.assertEqual(cfg.endpoint, "wss://gemini.local/ws?key=already-there")
        self.assertIn("already-there", cfg.secrets())
        self.assertEqual(cfg.model, f"models/{GEMINI_LIVE_DEFAULT_MODEL}")

    def test_key_falls_back_to_asr_key(self) -> None:
        cfg = self.resolve(realtimeProvider="gemini-live", asrKey="AIza-shared")
        self.assertIn("key=AIza-shared", cfg.endpoint)

    def test_model_prefixing(self) -> None:
        cfg = self.resolve(realtimeProvider="gemini-live", realtimeKey="k", realtimeModel="gemini-2.5-flash")
        self.assertEqual(cfg.model, "models/gemini-2.5-flash")
        cfg2 = self.resolve(
            realtimeProvider="gemini-live",
            realtimeKey="k",
            realtimeModel="models/gemini-2.5-flash",
        )
        self.assertEqual(cfg2.model, "models/gemini-2.5-flash")
        cfg3 = self.resolve(realtimeProvider="gemini-live", realtimeKey="k")
        self.assertEqual(cfg3.model, f"models/{GEMINI_LIVE_DEFAULT_MODEL}")

    def test_invalid_scheme(self) -> None:
        self.assert_resolve_error(
            "必须以 ws:// 或 wss:// 开头",
            realtimeProvider="gemini-live",
            realtimeKey="k",
            realtimeEndpoint="https://generativelanguage.googleapis.com/ws",
        )


class RealtimeConfigObjectTests(unittest.TestCase):
    """``RealtimeConfig`` helper methods."""

    def test_secrets_include_key_and_query_secrets(self) -> None:
        cfg = RealtimeConfig(
            provider="gemini-live",
            endpoint="wss://example.com/ws?key=q-secret&api_key=q2&token=q3&intent=x",
            key="header-secret",
        )
        secrets = cfg.secrets()
        self.assertIn("header-secret", secrets)
        self.assertIn("q-secret", secrets)
        self.assertIn("q2", secrets)
        self.assertIn("q3", secrets)
        self.assertNotIn("x", secrets)

    def test_secrets_empty_without_key(self) -> None:
        self.assertEqual(RealtimeConfig(provider="stream", endpoint="ws://h/x").secrets(), ())

    def test_safe_url_redacts(self) -> None:
        cfg = RealtimeConfig(provider="gemini-live", endpoint="wss://h/ws?key=topsecret&alt=sse")
        safe = cfg.safe_url()
        self.assertNotIn("topsecret", safe)
        self.assertIn("key=", safe)
        self.assertIn("alt=sse", safe)

    def test_host_label(self) -> None:
        self.assertEqual(
            RealtimeConfig(provider="stream", endpoint="wss://api.example.com:8443/ws").host_label(),
            "api.example.com",
        )
        self.assertEqual(
            RealtimeConfig(provider="stream", endpoint="ws://127.0.0.1:9001").host_label(),
            "127.0.0.1",
        )
        self.assertEqual(RealtimeConfig(provider="stream", endpoint="not-a-url").host_label(), "实时语音服务")

    def test_frozen(self) -> None:
        cfg = RealtimeConfig(provider="stream", endpoint="ws://h/x")
        with self.assertRaises(Exception):
            cfg.provider = "other"  # type: ignore[misc]


class AudioHelperTests(unittest.TestCase):
    """PCM16 base64 encoding and the 16k→24k resampler."""

    def test_pcm16_b64_roundtrip(self) -> None:
        pcm = _pcm(0, 1, -1, 32767, -32768, 1234)
        encoded = pcm16_b64(pcm)
        self.assertEqual(base64.b64decode(encoded), pcm)

    def test_pcm16_b64_empty(self) -> None:
        self.assertEqual(pcm16_b64(b""), "")

    def test_resample_16k_to_24k_length(self) -> None:
        # 160 samples @16k = 10 ms → 240 samples @24k.
        out = resample_pcm16(_pcm(*range(160)), 16000, 24000)
        self.assertEqual(len(out), 240 * 2)

    def test_resample_one_second(self) -> None:
        pcm = _pcm(*([1000] * 16000))
        out = resample_pcm16(pcm, 16000, 24000)
        self.assertEqual(len(out), 24000 * 2)
        self.assertEqual(_decode_b64_pcm(pcm16_b64(out)), (1000,) * 24000)

    def test_resample_constant_signal_preserved(self) -> None:
        out = resample_pcm16(_pcm(*([-1234] * 100)), 16000, 24000)
        self.assertEqual(_decode_b64_pcm(pcm16_b64(out)), (-1234,) * 150)

    def test_resample_ramp_endpoints(self) -> None:
        src = [int(-10000 + i * 100) for i in range(101)]
        out = _decode_b64_pcm(pcm16_b64(resample_pcm16(_pcm(*src), 16000, 24000)))
        self.assertEqual(len(out), 152)  # round(101 * 1.5)
        self.assertEqual(out[0], -10000)
        self.assertEqual(out[150], 0)
        self.assertEqual(out[151], 0)  # held last sample

    def test_resample_identity_same_rate(self) -> None:
        pcm = _pcm(1, 2, 3, 4)
        self.assertEqual(resample_pcm16(pcm, 16000, 16000), pcm)
        self.assertIs(resample_pcm16(pcm, 16000, 16000), pcm)

    def test_resample_same_rate_trims_odd_byte(self) -> None:
        self.assertEqual(resample_pcm16(b"\x01\x00\x02", 16000, 16000), b"\x01\x00")

    def test_resample_empty(self) -> None:
        self.assertEqual(resample_pcm16(b"", 16000, 24000), b"")
        self.assertEqual(resample_pcm16(b"\x01", 16000, 24000), b"")

    def test_resample_single_sample(self) -> None:
        self.assertEqual(resample_pcm16(_pcm(500), 16000, 24000), _pcm(500, 500))
        self.assertEqual(resample_pcm16(_pcm(500), 8000, 8000), _pcm(500))

    def test_resample_ignores_trailing_odd_byte(self) -> None:
        out = resample_pcm16(b"\x00\x01\xff", 16000, 24000)  # 1 sample (256) + 1 stray byte
        self.assertEqual(len(out), 4)
        self.assertEqual(_decode_b64_pcm(pcm16_b64(out)), (256, 256))

    def test_resample_accepts_bytearray_and_memoryview(self) -> None:
        pcm = _pcm(10, 20, 30)
        self.assertEqual(
            resample_pcm16(bytearray(pcm), 16000, 24000),
            resample_pcm16(memoryview(pcm), 16000, 24000),
        )

    def test_resample_invalid_rates(self) -> None:
        for src, dst in ((0, 16000), (16000, 0), (-1, 16000), (16000, -5)):
            with self.subTest(src=src, dst=dst):
                with self.assertRaises(ValueError):
                    resample_pcm16(_pcm(1, 2), src, dst)

    def test_resample_clips_extremes_without_wrap(self) -> None:
        out = _decode_b64_pcm(pcm16_b64(resample_pcm16(_pcm(32767, 32767, 32767), 16000, 24000)))
        self.assertTrue(all(-32768 <= v <= 32767 for v in out))
        self.assertEqual(set(out), {32767})
        out2 = _decode_b64_pcm(pcm16_b64(resample_pcm16(_pcm(-32768, -32768), 16000, 24000)))
        self.assertEqual(set(out2), {-32768})

    def test_resample_downsample_length(self) -> None:
        out = resample_pcm16(_pcm(*range(480)), 48000, 16000)
        self.assertEqual(len(out), 160 * 2)


class TextHelperTests(unittest.TestCase):
    """Text normalization, cleaning, and error redaction helpers."""

    def test_normalize_language(self) -> None:
        cases = {
            None: "",
            "": "",
            "  ": "",
            "zh": "zh",
            "ZH-CN": "zh",
            "zh_CN": "zh",
            "cmn": "zh",
            "cmn-Hans-CN": "zh",
            "en-US": "en",
            "en_US": "en",
            "ja-JP": "ja",
            "ko-KR": "ko",
            "yue": "yue",
            "yue-HK": "yue",
            "fr": "",
            "de-DE": "",
            "auto": "",
        }
        for raw, expected in cases.items():
            with self.subTest(raw=raw):
                self.assertEqual(normalize_language(raw), expected)

    def test_clean_asr_text_basic(self) -> None:
        self.assertEqual(clean_asr_text(None), "")
        self.assertEqual(clean_asr_text(""), "")
        self.assertEqual(clean_asr_text("   "), "")
        self.assertEqual(clean_asr_text("  你好  "), "你好")
        self.assertEqual(clean_asr_text("hello   world"), "hello world")
        self.assertEqual(clean_asr_text("a\t\tb"), "a b")

    def test_clean_asr_text_strips_sensevoice_tags(self) -> None:
        self.assertEqual(clean_asr_text("<|zh|><|NEUTRAL|><|Speech|><|withitn|>你好"), "你好")
        self.assertEqual(clean_asr_text("<|en|><|NEUTRAL|><|Speech|> hello world "), "hello world")

    def test_clean_asr_text_strips_short_angle_tokens(self) -> None:
        self.assertEqual(clean_asr_text("<tag>hi"), "hi")
        self.assertEqual(clean_asr_text("hi<noise>"), "hi")

    def test_clean_asr_text_newlines_and_cjk_spaces(self) -> None:
        # Non-empty lines are kept on separate lines; blank lines are dropped.
        self.assertEqual(clean_asr_text("第一行\r\n第二行"), "第一行\n第二行")
        self.assertEqual(clean_asr_text("第一行\r\n\r\n第二行"), "第一行\n第二行")
        self.assertEqual(clean_asr_text("第一行\r第二行"), "第一行\n第二行")
        self.assertEqual(clean_asr_text("你 好 世 界"), "你好世界")
        self.assertEqual(clean_asr_text("hello 世界 你好"), "hello 世界你好")

    def test_clean_asr_text_sequences(self) -> None:
        self.assertEqual(clean_asr_text(["你好", " ", "world"]), "你好 world")
        self.assertEqual(clean_asr_text(("a", "b")), "a b")
        self.assertEqual(clean_asr_text([None, "", "  "]), "")
        self.assertEqual(clean_asr_text(42), "42")

    def test_clean_asr_text_only_tags(self) -> None:
        self.assertEqual(clean_asr_text("<|zh|><|NEUTRAL|>"), "")

    def test_sanitize_error_text_replaces_listed_secrets(self) -> None:
        out = sanitize_error_text("failed with key topsecret and topsecret again", ["topsecret"])
        self.assertNotIn("topsecret", out)
        self.assertEqual(out.count("***"), 2)

    def test_sanitize_error_text_generic_patterns(self) -> None:
        out = sanitize_error_text("Authorization: Bearer abcdefghijklmnop and sk-1234567890abcdef")
        self.assertNotIn("abcdefghijklmnop", out)
        self.assertNotIn("sk-1234567890abcdef", out)
        self.assertIn("Bearer ***", out)
        out2 = sanitize_error_text("wss://h/ws?key=secret123&x=1&token=abc")
        self.assertNotIn("secret123", out2)
        self.assertNotIn("token=abc", out2)

    def test_sanitize_error_text_whitespace_and_truncation(self) -> None:
        self.assertEqual(sanitize_error_text("  a\n\n b\tc  "), "a b c")
        long = sanitize_error_text("x" * 500, limit=20)
        self.assertEqual(len(long), 20)
        self.assertTrue(long.endswith("…"))
        self.assertEqual(sanitize_error_text("abcdefghij", limit=5), "abcd…")
        self.assertEqual(sanitize_error_text(""), "")
        self.assertEqual(sanitize_error_text(None), "")

    def test_describe_exception(self) -> None:
        self.assertEqual(describe_exception(RuntimeError("boom")), "boom")
        self.assertEqual(describe_exception(ValueError("bad value")), "bad value")
        self.assertEqual(describe_exception(RuntimeError("")), "RuntimeError")

        class WeirdError(Exception):
            pass

        self.assertEqual(describe_exception(WeirdError("oops")), "WeirdError: oops")
        self.assertEqual(describe_exception(OSError("boom")), "boom")

    def test_describe_exception_secrets_and_prefix(self) -> None:
        self.assertEqual(
            describe_exception(ValueError("bad key=sk-secret123"), ["sk-secret123"], prefix="连接失败："),
            "连接失败：bad key=***",
        )


class StreamCodecTests(unittest.TestCase):
    """Generic WebSocket ASR codec."""

    def setUp(self) -> None:
        self.codec = StreamCodec(language="zh")

    def test_audio_message(self) -> None:
        pcm = _pcm(1, -2, 3)
        msg = self.codec.audio_message(pcm)
        self.assertEqual(msg, {"type": "audio", "data": base64.b64encode(pcm).decode("ascii")})

    def test_commit_message(self) -> None:
        self.assertEqual(self.codec.commit_message(), {"type": "eof"})

    def test_initial_messages_empty(self) -> None:
        self.assertEqual(self.codec.initial_messages(), [])
        self.assertFalse(self.codec.requires_handshake_ack)

    def test_handle_partial_type(self) -> None:
        self.assertEqual(self.codec.handle({"type": "partial", "text": "你"}), [RealtimeEvent("partial", "你")])

    def test_handle_final_type(self) -> None:
        self.assertEqual(self.codec.handle({"type": "final", "text": "你好"}), [RealtimeEvent("final", "你好")])

    def test_handle_event_key(self) -> None:
        self.assertEqual(self.codec.handle({"event": "partial", "text": "a"}), [RealtimeEvent("partial", "a")])
        self.assertEqual(self.codec.handle({"event": "final", "text": "b"}), [RealtimeEvent("final", "b")])

    def test_handle_shorthand_partial_and_final(self) -> None:
        self.assertEqual(self.codec.handle({"partial": "临时"}), [RealtimeEvent("partial", "临时")])
        self.assertEqual(self.codec.handle({"final": "完成"}), [RealtimeEvent("final", "完成")])

    def test_handle_text_with_final_flag(self) -> None:
        self.assertEqual(self.codec.handle({"text": "句子", "final": True}), [RealtimeEvent("final", "句子")])
        self.assertEqual(self.codec.handle({"text": "句子", "is_final": True}), [RealtimeEvent("final", "句子")])
        self.assertEqual(self.codec.handle({"text": "句子", "isFinal": True}), [RealtimeEvent("final", "句子")])
        self.assertEqual(self.codec.handle({"text": "句子"}), [RealtimeEvent("partial", "句子")])

    def test_handle_result_type_is_final(self) -> None:
        self.assertEqual(self.codec.handle({"type": "result", "text": "ok"}), [RealtimeEvent("final", "ok")])
        self.assertEqual(self.codec.handle({"type": "result.final", "text": "ok"}), [RealtimeEvent("final", "ok")])
        self.assertEqual(
            self.codec.handle({"type": "transcript.partial", "text": "ok"}), [RealtimeEvent("partial", "ok")]
        )

    def test_handle_transcript_key(self) -> None:
        self.assertEqual(
            self.codec.handle({"type": "final", "transcript": "完成了"}), [RealtimeEvent("final", "完成了")]
        )

    def test_handle_cleans_text(self) -> None:
        self.assertEqual(
            self.codec.handle({"type": "final", "text": " <|zh|>你好  世界 "}),
            [RealtimeEvent("final", "你好世界")],
        )

    def test_handle_empty_and_invalid(self) -> None:
        for data in (
            {},
            {"type": "partial"},
            {"type": "partial", "text": ""},
            {"type": "partial", "text": "   "},
            {"type": "final", "final": True},
            {"partial": ""},
            {"final": True},
            None,
            "text",
            ["x"],
        ):
            with self.subTest(data=data):
                self.assertEqual(self.codec.handle(data), [])  # type: ignore[arg-type]

    def test_handle_unknown_type_with_text_is_partial(self) -> None:
        # Any text-bearing message that is not marked final is a partial.
        self.assertEqual(self.codec.handle({"type": "unknown", "text": "x"}), [RealtimeEvent("partial", "x")])

    def test_handle_final_flag_beats_partial_field(self) -> None:
        self.assertEqual(
            self.codec.handle({"partial": "旧", "final": "新"}),
            [RealtimeEvent("final", "新")],
        )

    def test_language_validation(self) -> None:
        self.assertEqual(StreamCodec(language="zh-CN").language, "zh")
        self.assertEqual(StreamCodec(language="fr").language, "")


class OpenAIRealtimeCodecTests(unittest.TestCase):
    """OpenAI Realtime transcription codec."""

    def codec(self, **kwargs: Any) -> OpenAIRealtimeCodec:
        return OpenAIRealtimeCodec(**kwargs)

    def test_session_update_defaults(self) -> None:
        msg = self.codec().session_update_message()
        self.assertEqual(
            msg,
            {
                "type": "session.update",
                "session": {
                    "type": "transcription",
                    "audio": {
                        "input": {
                            "format": {"type": "audio/pcm", "rate": OPENAI_SAMPLE_RATE},
                            "transcription": {"model": OPENAI_REALTIME_DEFAULT_MODEL},
                            "turn_detection": None,
                        }
                    },
                },
            },
        )

    def test_session_update_custom_model_and_language(self) -> None:
        msg = self.codec(model="gpt-4o-mini-transcribe", language="zh-CN").session_update_message()
        input_cfg = msg["session"]["audio"]["input"]
        self.assertEqual(input_cfg["format"], {"type": "audio/pcm", "rate": 24000})
        self.assertEqual(input_cfg["transcription"], {"model": "gpt-4o-mini-transcribe", "language": "zh"})

    def test_initial_messages(self) -> None:
        c = self.codec()
        self.assertEqual(c.initial_messages(), [c.session_update_message()])
        self.assertTrue(c.requires_handshake_ack)

    def test_audio_message_resamples_to_24k(self) -> None:
        pcm = _pcm(*([100] * 160))
        msg = self.codec().audio_message(pcm)
        self.assertEqual(msg["type"], "input_audio_buffer.append")
        decoded = _decode_b64_pcm(msg["audio"])
        self.assertEqual(len(decoded), 240)
        self.assertEqual(set(decoded), {100})

    def test_audio_message_raw_frame(self) -> None:
        pcm = _pcm(10, 20, 30, 40)
        msg = self.codec().audio_message(pcm)
        self.assertEqual(len(_decode_b64_pcm(msg["audio"])), 6)

    def test_commit_message(self) -> None:
        self.assertEqual(self.codec().commit_message(), {"type": "input_audio_buffer.commit"})

    def test_delta_events_are_incremental(self) -> None:
        c = self.codec()
        self.assertEqual(
            c.handle({"type": "conversation.item.input_audio_transcription.delta", "item_id": "i1", "delta": "你"}),
            [RealtimeEvent("partial", "你")],
        )
        self.assertEqual(
            c.handle({"type": "conversation.item.input_audio_transcription.delta", "item_id": "i1", "delta": "好"}),
            [RealtimeEvent("partial", "你好")],
        )
        self.assertEqual(
            c.handle({"type": "conversation.item.input_audio_transcription.delta", "item_id": "i1", "delta": "你"}),
            [RealtimeEvent("partial", "你好你")],
        )

    def test_delta_repeated_token_is_appended_not_deduped(self) -> None:
        c = self.codec()
        c.handle({"type": "conversation.item.input_audio_transcription.delta", "item_id": "i1", "delta": "哈"})
        ev = c.handle({"type": "conversation.item.input_audio_transcription.delta", "item_id": "i1", "delta": "哈"})
        self.assertEqual(ev, [RealtimeEvent("partial", "哈哈")])

    def test_delta_items_are_independent(self) -> None:
        c = self.codec()
        c.handle({"type": "conversation.item.input_audio_transcription.delta", "item_id": "a", "delta": "A"})
        ev = c.handle({"type": "conversation.item.input_audio_transcription.delta", "item_id": "b", "delta": "B"})
        self.assertEqual(ev, [RealtimeEvent("partial", "B")])

    def test_delta_without_item_id_and_with_text_fallback(self) -> None:
        c = self.codec()
        self.assertEqual(
            c.handle({"type": "conversation.item.input_audio_transcription.delta", "delta": "x"}),
            [RealtimeEvent("partial", "x")],
        )
        self.assertEqual(
            c.handle({"type": "conversation.item.input_audio_transcription.delta", "text": "y"}),
            [RealtimeEvent("partial", "xy")],
        )

    def test_delta_blank_does_not_emit(self) -> None:
        c = self.codec()
        self.assertEqual(
            c.handle({"type": "conversation.item.input_audio_transcription.delta", "item_id": "i", "delta": "  "}),
            [],
        )
        self.assertEqual(c.handle({"type": "conversation.item.input_audio_transcription.delta", "item_id": "i"}), [])

    def test_completed_with_transcript_emits_final(self) -> None:
        c = self.codec()
        ev = c.handle(
            {
                "type": "conversation.item.input_audio_transcription.completed",
                "item_id": "i1",
                "transcript": "你好世界",
            }
        )
        self.assertEqual(ev, [RealtimeEvent("final", "你好世界")])

    def test_completed_uses_accumulated_partials_when_no_transcript(self) -> None:
        c = self.codec()
        c.handle({"type": "conversation.item.input_audio_transcription.delta", "item_id": "i1", "delta": "你"})
        c.handle({"type": "conversation.item.input_audio_transcription.delta", "item_id": "i1", "delta": "好"})
        ev = c.handle({"type": "conversation.item.input_audio_transcription.completed", "item_id": "i1"})
        self.assertEqual(ev, [RealtimeEvent("final", "你好")])

    def test_completed_ignores_blank_transcript_without_partials(self) -> None:
        c = self.codec()
        ev = c.handle(
            {"type": "conversation.item.input_audio_transcription.completed", "item_id": "i1", "transcript": ""}
        )
        self.assertEqual(ev, [])

    def test_completed_duplicate_item_ignored(self) -> None:
        c = self.codec()
        ev1 = c.handle(
            {"type": "conversation.item.input_audio_transcription.completed", "item_id": "i1", "transcript": "同一句"}
        )
        ev2 = c.handle(
            {"type": "conversation.item.input_audio_transcription.completed", "item_id": "i1", "transcript": "同一句"}
        )
        ev3 = c.handle(
            {"type": "conversation.item.input_audio_transcription.completed", "item_id": "i1", "transcript": "别的"}
        )
        self.assertEqual(ev1, [RealtimeEvent("final", "同一句")])
        self.assertEqual(ev2, [])
        self.assertEqual(ev3, [])

    def test_completed_different_items_emit_separate_finals(self) -> None:
        c = self.codec()
        ev1 = c.handle(
            {"type": "conversation.item.input_audio_transcription.completed", "item_id": "i1", "transcript": "第一句"}
        )
        ev2 = c.handle(
            {"type": "conversation.item.input_audio_transcription.completed", "item_id": "i2", "transcript": "第二句"}
        )
        self.assertEqual(ev1, [RealtimeEvent("final", "第一句")])
        self.assertEqual(ev2, [RealtimeEvent("final", "第二句")])

    def test_completed_clears_partial_buffer(self) -> None:
        c = self.codec()
        c.handle({"type": "conversation.item.input_audio_transcription.delta", "item_id": "i1", "delta": "旧"})
        c.handle({"type": "conversation.item.input_audio_transcription.completed", "item_id": "i1", "transcript": "旧"})
        ev = c.handle({"type": "conversation.item.input_audio_transcription.delta", "item_id": "i1", "delta": "新"})
        self.assertEqual(ev, [RealtimeEvent("partial", "新")])

    def test_completed_cleans_text(self) -> None:
        c = self.codec()
        ev = c.handle(
            {
                "type": "conversation.item.input_audio_transcription.completed",
                "item_id": "i1",
                "transcript": " <|zh|>你好   世界 ",
            }
        )
        self.assertEqual(ev, [RealtimeEvent("final", "你好世界")])

    def test_cross_channel_duplicate_final_suppressed(self) -> None:
        c = self.codec()
        c.handle(
            {"type": "conversation.item.input_audio_transcription.completed", "item_id": "i1", "transcript": "重复"}
        )
        ev = c.handle({"type": "response.audio_transcript.done", "item_id": "r1", "transcript": "重复"})
        self.assertEqual(ev, [])

    def test_response_transcript_delta_and_done(self) -> None:
        c = self.codec()
        self.assertEqual(
            c.handle({"type": "response.audio_transcript.delta", "item_id": "r1", "delta": "回"}),
            [RealtimeEvent("partial", "回")],
        )
        self.assertEqual(
            c.handle({"type": "response.audio_transcript.delta", "item_id": "r1", "delta": "复"}),
            [RealtimeEvent("partial", "回复")],
        )
        self.assertEqual(
            c.handle({"type": "response.audio_transcript.done", "item_id": "r1", "transcript": "回复"}),
            [RealtimeEvent("final", "回复")],
        )

    def test_response_output_audio_transcript_variants(self) -> None:
        c = self.codec()
        self.assertEqual(
            c.handle({"type": "response.output_audio_transcript.delta", "item_id": "r2", "delta": "A"}),
            [RealtimeEvent("partial", "A")],
        )
        self.assertEqual(
            c.handle({"type": "response.output_audio_transcript.done", "item_id": "r2"}),
            [RealtimeEvent("final", "A")],
        )

    def test_response_done_uses_accumulated_when_no_transcript(self) -> None:
        c = self.codec()
        c.handle({"type": "response.audio_transcript.delta", "response_id": "resp", "delta": "文本"})
        ev = c.handle({"type": "response.audio_transcript.done", "response_id": "resp"})
        self.assertEqual(ev, [RealtimeEvent("final", "文本")])

    def test_response_done_blank_emits_nothing(self) -> None:
        c = self.codec()
        self.assertEqual(c.handle({"type": "response.audio_transcript.done", "item_id": "r"}), [])

    def test_transcription_failed_event(self) -> None:
        c = self.codec()
        ev = c.handle(
            {
                "type": "conversation.item.input_audio_transcription.failed",
                "error": {"message": "audio too short"},
            }
        )
        self.assertEqual(ev, [RealtimeEvent("error", "OpenAI 转写失败：audio too short")])
        ev2 = c.handle({"type": "conversation.item.input_audio_transcription.failed"})
        self.assertEqual(ev2, [RealtimeEvent("error", "OpenAI 转写失败：未知错误")])

    def test_error_events(self) -> None:
        c = self.codec()
        self.assertEqual(
            c.handle({"type": "error", "error": {"message": "invalid api key"}}),
            [RealtimeEvent("error", "invalid api key")],
        )
        self.assertEqual(
            c.handle({"type": "error", "error": {"code": "bad_request"}}),
            [RealtimeEvent("error", "bad_request")],
        )
        self.assertEqual(
            c.handle({"type": "error", "error": "plain error"}),
            [RealtimeEvent("error", "plain error")],
        )
        self.assertEqual(
            c.handle({"type": "error", "message": "top-level"}),
            [RealtimeEvent("error", "top-level")],
        )
        self.assertEqual(
            c.handle({"type": "error"}),
            [RealtimeEvent("error", "OpenAI Realtime 返回错误")],
        )

    def test_ignored_events(self) -> None:
        c = self.codec()
        for data in (
            {"type": "input_audio_buffer.committed"},
            {"type": "session.updated"},
            {"type": "unknown", "text": "x"},
            {"type": "response.audio_transcript.delta"},
            {"type": "response.audio_transcript.delta", "delta": ""},
            {"type": "conversation.item.input_audio_transcription.completed"},
            None,
            [],
        ):
            with self.subTest(data=data):
                self.assertEqual(c.handle(data), [])  # type: ignore[arg-type]

    def test_default_model_used_for_empty_string(self) -> None:
        self.assertEqual(self.codec(model="   ").model, OPENAI_REALTIME_DEFAULT_MODEL)
        self.assertEqual(self.codec(model="custom").model, "custom")


class GeminiLiveCodecTests(unittest.TestCase):
    """Gemini Live API codec."""

    def codec(self, **kwargs: Any) -> GeminiLiveCodec:
        return GeminiLiveCodec(**kwargs)

    def test_setup_message_defaults(self) -> None:
        msg = self.codec().setup_message()
        self.assertEqual(
            msg,
            {
                "setup": {
                    "model": f"models/{GEMINI_LIVE_DEFAULT_MODEL}",
                    "generationConfig": {"responseModalities": ["TEXT"]},
                    "inputAudioTranscription": {},
                }
            },
        )

    def test_setup_message_custom_model(self) -> None:
        self.assertEqual(
            self.codec(model="gemini-2.5-flash").setup_message()["setup"]["model"],
            "models/gemini-2.5-flash",
        )
        self.assertEqual(
            self.codec(model="models/gemini-2.5-flash").setup_message()["setup"]["model"],
            "models/gemini-2.5-flash",
        )

    def test_initial_messages_and_ack_requirement(self) -> None:
        c = self.codec()
        self.assertEqual(c.initial_messages(), [c.setup_message()])
        self.assertTrue(c.requires_handshake_ack)

    def test_audio_message(self) -> None:
        pcm = _pcm(1, 2, 3)
        msg = self.codec().audio_message(pcm)
        self.assertEqual(
            msg,
            {
                "realtimeInput": {
                    "audio": {
                        "data": base64.b64encode(pcm).decode("ascii"),
                        "mimeType": "audio/pcm;rate=16000",
                    }
                }
            },
        )

    def test_commit_is_noop(self) -> None:
        self.assertIsNone(self.codec().commit_message())

    def test_setup_complete_ignored(self) -> None:
        c = self.codec()
        self.assertEqual(c.handle({"setupComplete": {}}), [])
        self.assertEqual(c.handle({"setup_complete": {}}), [])

    def test_input_transcription_partial_accumulates(self) -> None:
        c = self.codec()
        self.assertEqual(
            c.handle({"serverContent": {"inputTranscription": {"text": "你"}}}),
            [RealtimeEvent("partial", "你")],
        )
        self.assertEqual(
            c.handle({"serverContent": {"inputTranscription": {"text": "好"}}}),
            [RealtimeEvent("partial", "你好")],
        )

    def test_input_transcription_finished_emits_final(self) -> None:
        c = self.codec()
        c.handle({"serverContent": {"inputTranscription": {"text": "你好"}}})
        ev = c.handle({"serverContent": {"inputTranscription": {"finished": True}}})
        self.assertEqual(ev, [RealtimeEvent("final", "你好")])

    def test_finished_with_text_appends_before_final(self) -> None:
        c = self.codec()
        c.handle({"serverContent": {"inputTranscription": {"text": "你好"}}})
        ev = c.handle({"serverContent": {"inputTranscription": {"text": "世界", "finished": True}}})
        self.assertEqual(ev, [RealtimeEvent("partial", "你好世界"), RealtimeEvent("final", "你好世界")])

    def test_finished_variant_isFinished(self) -> None:
        c = self.codec()
        c.handle({"serverContent": {"inputTranscription": {"text": "ok"}}})
        self.assertEqual(
            c.handle({"serverContent": {"inputTranscription": {"isFinished": True}}}),
            [RealtimeEvent("final", "ok")],
        )

    def test_finished_with_empty_buffer_emits_nothing(self) -> None:
        c = self.codec()
        self.assertEqual(c.handle({"serverContent": {"inputTranscription": {"finished": True}}}), [])
        self.assertEqual(c.handle({"serverContent": {"inputTranscription": {"text": "  "}}}), [])

    def test_turn_complete_emits_final_from_buffer(self) -> None:
        c = self.codec()
        c.handle({"serverContent": {"inputTranscription": {"text": "一句话"}}})
        self.assertEqual(
            c.handle({"serverContent": {"turnComplete": True}}),
            [RealtimeEvent("final", "一句话")],
        )

    def test_turn_complete_after_finished_does_not_duplicate(self) -> None:
        c = self.codec()
        c.handle({"serverContent": {"inputTranscription": {"text": "一"}}})
        ev1 = c.handle(
            {"serverContent": {"inputTranscription": {"text": "二", "finished": True}, "turnComplete": False}}
        )
        ev2 = c.handle({"serverContent": {"turnComplete": True}})
        self.assertEqual(ev1[-1], RealtimeEvent("final", "一二"))
        self.assertEqual(ev2, [])

    def test_turn_complete_without_buffer(self) -> None:
        self.assertEqual(self.codec().handle({"serverContent": {"turnComplete": True}}), [])

    def test_snake_case_server_content(self) -> None:
        c = self.codec()
        self.assertEqual(
            c.handle({"server_content": {"input_transcription": {"text": "蛇"}}}),
            [RealtimeEvent("partial", "蛇")],
        )
        self.assertEqual(
            c.handle({"server_content": {"turn_complete": True}}),
            [RealtimeEvent("final", "蛇")],
        )

    def test_interrupted_clears_buffer(self) -> None:
        c = self.codec()
        c.handle({"serverContent": {"inputTranscription": {"text": "丢掉"}}})
        self.assertEqual(c.handle({"serverContent": {"interrupted": True}}), [])
        ev = c.handle({"serverContent": {"inputTranscription": {"text": "新"}}})
        self.assertEqual(ev, [RealtimeEvent("partial", "新")])
        self.assertEqual(
            c.handle({"serverContent": {"inputTranscription": {"finished": True}}}),
            [RealtimeEvent("final", "新")],
        )

    def test_interrupted_with_text_same_message_skips_text(self) -> None:
        c = self.codec()
        ev = c.handle({"serverContent": {"interrupted": True, "inputTranscription": {"text": "x"}}})
        self.assertEqual(ev, [])
        self.assertEqual(c.handle({"serverContent": {"turnComplete": True}}), [])

    def test_error_payloads(self) -> None:
        c = self.codec()
        self.assertEqual(
            c.handle({"error": {"message": "API key not valid"}}),
            [RealtimeEvent("error", "API key not valid")],
        )
        self.assertEqual(
            c.handle({"error": {"status": "PERMISSION_DENIED"}}),
            [RealtimeEvent("error", "PERMISSION_DENIED")],
        )
        self.assertEqual(c.handle({"error": "boom"}), [RealtimeEvent("error", "boom")])
        self.assertEqual(c.handle({"error": {}}), [RealtimeEvent("error", "Gemini Live 返回错误")])

    def test_text_cleaning(self) -> None:
        c = self.codec()
        ev = c.handle({"serverContent": {"inputTranscription": {"text": " 你 好  世界 "}}})
        self.assertEqual(ev, [RealtimeEvent("partial", "你好世界")])

    def test_ignored_messages(self) -> None:
        c = self.codec()
        for data in (
            {},
            {"serverContent": {}},
            {"serverContent": {"turnComplete": False}},
            {"serverContent": {"inputTranscription": {}}},
            {"serverContent": {"inputTranscription": {"finished": False}}},
            {"serverContent": "text"},
            {"other": 1},
            None,
            "str",
            [1, 2],
        ):
            with self.subTest(data=data):
                self.assertEqual(c.handle(data), [])  # type: ignore[arg-type]

    def test_language_attribute(self) -> None:
        self.assertEqual(self.codec(language="en-US").language, "en")


class MiscProtocolTests(unittest.TestCase):
    """Codec factory and handshake/error helpers."""

    def cfg(self, provider: str, **kwargs: Any) -> RealtimeConfig:
        return RealtimeConfig(provider=provider, endpoint="wss://example.com/ws", **kwargs)

    def test_build_codec_dispatch(self) -> None:
        self.assertIsInstance(build_codec(self.cfg("stream")), StreamCodec)
        self.assertIsInstance(build_codec(self.cfg("openai-realtime", model="m", language="zh")), OpenAIRealtimeCodec)
        self.assertIsInstance(build_codec(self.cfg("gemini-live", model="m")), GeminiLiveCodec)
        gem = build_codec(self.cfg("gemini-live", model="gemini-x"))
        self.assertEqual(gem.model, "models/gemini-x")  # type: ignore[attr-defined]
        oa = build_codec(self.cfg("openai-realtime", model=""))
        self.assertEqual(oa.model, OPENAI_REALTIME_DEFAULT_MODEL)  # type: ignore[attr-defined]

    def test_build_codec_unknown_provider(self) -> None:
        with self.assertRaises(RealtimeConfigError):
            build_codec(self.cfg("off"))
        with self.assertRaises(RealtimeConfigError):
            build_codec(self.cfg("bogus"))

    def test_build_codec_stream_language(self) -> None:
        codec = build_codec(self.cfg("stream", language="zh-CN"))
        self.assertEqual(codec.language, "zh")  # type: ignore[attr-defined]

    def test_handshake_ack_matches(self) -> None:
        self.assertTrue(handshake_ack_matches("openai-realtime", {"type": "session.updated"}))
        self.assertTrue(handshake_ack_matches("openai-realtime", {"type": "session.created"}))
        self.assertFalse(handshake_ack_matches("openai-realtime", {"type": "error"}))
        self.assertFalse(handshake_ack_matches("openai-realtime", {}))
        # Gemini acknowledges with an empty object: key presence must count.
        self.assertTrue(handshake_ack_matches("gemini-live", {"setupComplete": {}}))
        self.assertTrue(handshake_ack_matches("gemini-live", {"setup_complete": {}}))
        self.assertFalse(handshake_ack_matches("gemini-live", {"serverContent": {}}))
        self.assertFalse(handshake_ack_matches("gemini-live", {}))
        self.assertTrue(handshake_ack_matches("stream", {}))
        self.assertTrue(handshake_ack_matches("stream", {"type": "anything"}))

    def test_protocol_error_message(self) -> None:
        self.assertEqual(protocol_error_message({"type": "error", "error": {"message": "bad"}}), "bad")
        self.assertEqual(protocol_error_message({"type": "error", "error": {"status": "DENIED"}}), "DENIED")
        self.assertEqual(protocol_error_message({"type": "error", "error": {"code": 400}}), "400")
        self.assertEqual(protocol_error_message({"type": "error", "error": "plain"}), "plain")
        self.assertEqual(protocol_error_message({"type": "error", "message": "msg"}), "msg")
        self.assertEqual(protocol_error_message({"type": "error"}), "实时语音服务返回错误")
        self.assertEqual(protocol_error_message({"error": {"message": "gemini"}}), "gemini")
        self.assertEqual(protocol_error_message({"error": "raw"}), "raw")
        self.assertIsNone(protocol_error_message({"type": "session.updated"}))
        self.assertIsNone(protocol_error_message({}))
        self.assertIsNone(protocol_error_message(None))  # type: ignore[arg-type]
        # An "error" key with an empty value still yields a generic message.
        self.assertEqual(protocol_error_message({"error": ""}), "实时语音服务返回错误")

    def test_realtime_event_defaults(self) -> None:
        self.assertEqual(RealtimeEvent("final", "x"), RealtimeEvent("final", "x"))
        self.assertEqual(RealtimeEvent("error"), RealtimeEvent("error", ""))

    def test_provider_constants(self) -> None:
        self.assertEqual(rt.REALTIME_PROVIDERS, ("off", "stream", "openai-realtime", "gemini-live"))
        self.assertTrue(OPENAI_REALTIME_DEFAULT_ENDPOINT.startswith("wss://api.openai.com/"))
        self.assertIn("generativelanguage.googleapis.com", GEMINI_LIVE_DEFAULT_ENDPOINT)
        self.assertEqual(rt.CAPTURE_SAMPLE_RATE, 16000)
        self.assertEqual(rt.OPENAI_SAMPLE_RATE, 24000)
        self.assertEqual(rt.GEMINI_SAMPLE_RATE, 16000)
        self.assertEqual(rt.SUPPORTED_INPUT_RATE, 16000)
        self.assertIn("gpt-4o-transcribe", OPENAI_REALTIME_DEFAULT_MODEL)
        self.assertTrue(GEMINI_LIVE_DEFAULT_MODEL)


if __name__ == "__main__":
    unittest.main()
