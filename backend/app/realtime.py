"""Realtime (streaming WebSocket) speech recognition support.

This module is deliberately independent of the FastAPI server and of the
operating-system audio stack so that every protocol detail can be unit-tested
against a local mock WebSocket server.  ``app.audio.VoiceService`` owns one
:class:`RealtimeConnection` when ``voice.realtimeProvider`` is not ``off``.

Supported providers
-------------------
``stream``
    Generic WebSocket ASR endpoint.  Client sends JSON text frames
    ``{"type": "audio", "data": "<base64 pcm16le>"}`` while an utterance is
    active and ``{"type": "eof"}`` when the local VAD ends the utterance.
    Server messages may be ``{"type": "partial"|"final", "text": ...}`` or one
    of the shorthand variants ``{"partial": ...}``, ``{"final": ...}`` and
    ``{"text": ..., "final": true}``.
``openai-realtime``
    OpenAI Realtime transcription over WebSocket.  Audio captured at 16 kHz is
    resampled to 24 kHz and appended with ``input_audio_buffer.append``; each
    VAD utterance is closed with ``input_audio_buffer.commit``.  The server's
    ``conversation.item.input_audio_transcription.delta/.completed`` events
    (and, defensively, ``response.audio_transcript.*``) become partial/final
    transcripts.
``gemini-live``
    Gemini Live API over WebSocket.  ``setup`` requests TEXT responses and
    input audio transcription; ``realtimeInput.audio`` carries 16 kHz PCM and
    ``serverContent.inputTranscription`` / ``turnComplete`` become
    partial/final transcripts.

Error messages never include API keys: every externally visible string goes
through :func:`sanitize_error_text`, and URLs are rendered through
:func:`redact_url` before appearing anywhere.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import re
import time
from dataclasses import dataclass
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence
from urllib.parse import parse_qsl, quote, urlencode, urlsplit, urlunsplit

import numpy as np

log = logging.getLogger("reskydive.audio")

# ---------------------------------------------------------------------------
# Shared text / language helpers (also re-exported from app.audio)
# ---------------------------------------------------------------------------

VOICE_LANGUAGES = ("zh", "en", "ja", "ko", "yue")

_ASCII_WORD_RE = re.compile(r"[A-Za-z0-9]")


def clean_asr_text(text: Any) -> str:
    """Normalize an ASR result for display and insertion into the chat box."""
    if text is None:
        return ""
    if isinstance(text, (list, tuple)):
        parts = [clean_asr_text(item) for item in text]
        return " ".join(part for part in parts if part).strip()
    raw = str(text)
    if not raw:
        return ""
    cleaned = raw.replace("\r\n", "\n").replace("\r", "\n")
    # Strip common SenseVoice event tags such as <|zh|><|NEUTRAL|><|Speech|>.
    cleaned = re.sub(r"<\|[^|>]*\|>", "", cleaned)
    cleaned = re.sub(r"<[^>\n]{0,20}>", "", cleaned) if "<" in cleaned else cleaned
    lines = [re.sub(r"[ \t]+", " ", line).strip() for line in cleaned.split("\n")]
    cleaned = "\n".join(line for line in lines if line)
    if not cleaned:
        return ""
    # CJK text does not use spaces between characters; collapse accidental
    # spaces between CJK code points while preserving spaces around ASCII.
    cleaned = re.sub(
        r"(?<=[\u3400-\u9fff\u3040-\u30ff\uac00-\ud7af])[ \t]+(?=[\u3400-\u9fff\u3040-\u30ff\uac00-\ud7af])",
        "",
        cleaned,
    )
    return cleaned.strip()


def normalize_language(value: Any) -> str:
    """Return a supported voice language code or an empty string (auto)."""
    if value is None:
        return ""
    code = str(value).strip().lower().replace("_", "-")
    if not code:
        return ""
    primary = code.split("-", 1)[0]
    if primary == "cmn" or primary == "zh":
        return "zh"
    if primary == "yue":
        return "yue"
    if primary in VOICE_LANGUAGES:
        return primary
    return ""


def sanitize_error_text(text: Any, secrets: Iterable[str] = (), *, limit: int = 300) -> str:
    """Collapse whitespace, strip secrets and truncate an error description."""
    raw = str(text or "")
    for secret in secrets:
        if secret:
            raw = raw.replace(secret, "***")
    # Common bearer/API-key shapes even if a caller forgot to list the secret.
    raw = re.sub(r"(?i)(bearer\s+)[A-Za-z0-9._\-]{8,}", r"\1***", raw)
    raw = re.sub(r"\b(?:sk|rk|pk)-[A-Za-z0-9_\-]{8,}\b", "***", raw)
    raw = re.sub(r"(?i)([?&](?:key|api_key|apikey|token)=)[^&\s]+", r"\1***", raw)
    raw = " ".join(raw.split())
    if len(raw) > limit:
        raw = raw[: limit - 1] + "…"
    return raw


def describe_exception(exc: BaseException, secrets: Iterable[str] = (), *, prefix: str = "") -> str:
    """Human-readable, secret-free description of an exception."""
    message = sanitize_error_text(str(exc) or exc.__class__.__name__, secrets)
    if not message:
        message = exc.__class__.__name__
    elif exc.__class__.__name__ not in ("RuntimeError", "ValueError", "OSError") and not message.startswith(
        exc.__class__.__name__
    ):
        message = f"{exc.__class__.__name__}: {message}"
    return sanitize_error_text(f"{prefix}{message}", secrets) if prefix else message


# ---------------------------------------------------------------------------
# Constants / configuration
# ---------------------------------------------------------------------------

REALTIME_PROVIDERS = ("off", "stream", "openai-realtime", "gemini-live")

_PROVIDER_ALIASES = {
    "": "off",
    "off": "off",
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

LEGACY_LOCAL_ASR_MODEL = "FunAudioLLM/SenseVoiceSmall"

OPENAI_REALTIME_DEFAULT_ENDPOINT = "wss://api.openai.com/v1/realtime?intent=transcription"
# Documented default: a current, widely available transcription model.  Users
# can override with voice.realtimeModel.
OPENAI_REALTIME_DEFAULT_MODEL = "gpt-4o-transcribe"
OPENAI_REALTIME_DEFAULT_LANGUAGE = ""

GEMINI_LIVE_DEFAULT_ENDPOINT = (
    "wss://generativelanguage.googleapis.com/ws/"
    "google.ai.generativelanguage.v1beta.GenerativeService.BidiGenerateContent"
)
# Documented default for native-audio style input transcription with text
# output.  Override with voice.realtimeModel (e.g. gemini-2.5-flash).
GEMINI_LIVE_DEFAULT_MODEL = "gemini-2.0-flash-exp"

CAPTURE_SAMPLE_RATE = 16000
OPENAI_SAMPLE_RATE = 24000
GEMINI_SAMPLE_RATE = 16000
SUPPORTED_INPUT_RATE = CAPTURE_SAMPLE_RATE

DEFAULT_CONNECT_TIMEOUT = 8.0
DEFAULT_HANDSHAKE_TIMEOUT = 8.0
DEFAULT_CLOSE_TIMEOUT = 2.0
DEFAULT_RECV_MAX_SIZE = 8 * 1024 * 1024
DEFAULT_BACKOFF_INITIAL = 0.25
DEFAULT_BACKOFF_MAX = 5.0

_SECRET_QUERY_KEYS = {"key", "api_key", "apikey", "token", "access_token", "auth"}
_URL_USERINFO_RE = re.compile(r"^(?P<scheme>[a-zA-Z][a-zA-Z0-9+.\-]*://)(?P<userinfo>[^/@]+)@")


def normalize_realtime_provider(value: Any) -> str:
    """Normalize ``voice.realtimeProvider`` to a canonical provider id.

    Empty / ``off`` / unknown aliases map to ``off``.  Unknown explicit values
    are returned lower-cased so the caller can report a configuration error
    instead of silently falling back.
    """
    raw = str(value or "").strip().lower()
    if not raw:
        return "off"
    alias = _PROVIDER_ALIASES.get(raw)
    if alias is not None:
        return alias
    return raw


def validate_ws_url(url: str, *, label: str = "realtimeEndpoint") -> str:
    """Validate a ws:// or wss:// URL; returns the stripped URL."""
    text = str(url or "").strip()
    if not text:
        raise RealtimeConfigError(f"{label} 未配置")
    try:
        parts = urlsplit(text)
    except ValueError as exc:
        raise RealtimeConfigError(f"{label} 不是合法的 WebSocket 地址：{exc}") from None
    if parts.scheme.lower() not in ("ws", "wss"):
        raise RealtimeConfigError(f"{label} 必须以 ws:// 或 wss:// 开头")
    if not parts.netloc:
        raise RealtimeConfigError(f"{label} 缺少主机名")
    return text


def redact_url(url: str) -> str:
    """Render a URL without credentials, query-key values or fragments."""
    text = str(url or "")
    try:
        parts = urlsplit(text)
    except ValueError:
        return sanitize_error_text(text)
    netloc = parts.netloc
    if "@" in netloc:
        netloc = "***@" + netloc.rsplit("@", 1)[1]
    query_pairs = []
    for key, value in parse_qsl(parts.query, keep_blank_values=True):
        if key.lower() in _SECRET_QUERY_KEYS:
            query_pairs.append((key, "***"))
        else:
            query_pairs.append((key, value))
    query = urlencode(query_pairs)
    return urlunsplit((parts.scheme, netloc, parts.path, query, ""))


def _append_query_secret(url: str, key: str, secret: str) -> str:
    parts = urlsplit(url)
    existing = {k.lower() for k, _ in parse_qsl(parts.query, keep_blank_values=True)}
    if "key" in existing:
        return url
    if not secret:
        return url
    sep = "&" if parts.query else "?"
    return f"{url}{sep}key={quote(secret, safe='')}"


class RealtimeConfigError(ValueError):
    """Raised when realtime ASR is enabled but its configuration is invalid."""


class RealtimeHandshakeError(RuntimeError):
    """Raised when the realtime server rejects the session during handshake."""


@dataclass(frozen=True)
class RealtimeConfig:
    """Resolved realtime ASR configuration."""

    provider: str
    endpoint: str
    model: str = ""
    key: str = ""
    language: str = ""
    sample_rate: int = CAPTURE_SAMPLE_RATE

    def secrets(self) -> tuple[str, ...]:
        """Secret strings that must never appear in logs or UI messages."""
        out: list[str] = []
        if self.key:
            out.append(self.key)
        try:
            parts = urlsplit(self.endpoint)
            for name, value in parse_qsl(parts.query, keep_blank_values=True):
                if name.lower() in _SECRET_QUERY_KEYS and value:
                    out.append(value)
        except ValueError:
            pass
        return tuple(out)

    def safe_url(self) -> str:
        return redact_url(self.endpoint)

    def host_label(self) -> str:
        try:
            parts = urlsplit(self.endpoint)
            return parts.hostname or parts.netloc or "实时语音服务"
        except ValueError:
            return "实时语音服务"


def realtime_requested(voice: Dict[str, Any]) -> bool:
    """Whether the config asks for realtime ASR instead of local/HTTP ASR.

    Two configuration generations are supported:

    * New schema (the voice mapping contains ``realtimeEnabled``): realtime is
      active only when that flag is true; ``realtimeProvider`` defaults to
      ``"openai"`` in the defaults and must not by itself enable streaming.
    * Legacy schema (no ``realtimeEnabled`` key): any non-``off``
      ``realtimeProvider`` enables realtime, per the original contract.
    """
    provider = normalize_realtime_provider(voice.get("realtimeProvider"))
    if "realtimeEnabled" in voice:
        return bool(voice.get("realtimeEnabled"))
    return provider != "off"


def resolve_realtime_config(
    voice: Dict[str, Any],
    *,
    allow_shared_fallback: Optional[bool] = None,
) -> RealtimeConfig:
    """Resolve and validate realtime settings from the voice config mapping.

    ``allow_shared_fallback`` controls whether empty realtime-specific fields
    (``realtimeEndpoint`` / ``realtimeModel`` / ``realtimeKey``) reuse the
    shared ``asrEndpoint`` / ``asrModel`` / ``asrKey`` fields.  It defaults to
    ``True`` regardless of the config generation: the realtime fields take
    precedence and only empty ones fall back, so a user who configured one ASR
    endpoint/key can enable realtime without duplicating credentials.  Pass
    ``False`` to require realtime-specific fields only.  The legacy local
    default model (``FunAudioLLM/SenseVoiceSmall``) is never treated as a
    realtime model, and provider defaults still apply when the fallback is
    empty.
    """
    provider = normalize_realtime_provider(voice.get("realtimeProvider"))
    if provider not in ("stream", "openai-realtime", "gemini-live"):
        if provider == "off":
            raise RealtimeConfigError("未启用实时语音（voice.realtimeProvider=off）")
        raise RealtimeConfigError(f"不支持的实时语音提供方：{provider}")

    if allow_shared_fallback is None:
        allow_shared_fallback = True

    endpoint = str(voice.get("realtimeEndpoint") or "").strip()
    model = str(voice.get("realtimeModel") or "").strip()
    key = str(voice.get("realtimeKey") or "").strip()
    language = normalize_language(voice.get("language"))

    if allow_shared_fallback:
        if not endpoint:
            endpoint = str(voice.get("asrEndpoint") or "").strip()
        if not key:
            key = str(voice.get("asrKey") or "").strip()
        if not model:
            fallback_model = str(voice.get("asrModel") or "").strip()
            if fallback_model and fallback_model != LEGACY_LOCAL_ASR_MODEL:
                model = fallback_model

    if provider == "stream":
        if not endpoint:
            raise RealtimeConfigError("实时语音 stream 需要配置 voice.realtimeEndpoint（ws:// 或 wss://）")
        url = validate_ws_url(endpoint, label="voice.realtimeEndpoint")
        return RealtimeConfig(
            provider=provider,
            endpoint=url,
            model=model,
            key=key,
            language=language,
            sample_rate=CAPTURE_SAMPLE_RATE,
        )

    if provider == "openai-realtime":
        if not endpoint:
            endpoint = OPENAI_REALTIME_DEFAULT_ENDPOINT
        url = validate_ws_url(endpoint, label="voice.realtimeEndpoint")
        if not key:
            raise RealtimeConfigError("实时语音 openai-realtime 需要配置 voice.realtimeKey")
        return RealtimeConfig(
            provider=provider,
            endpoint=url,
            model=model or OPENAI_REALTIME_DEFAULT_MODEL,
            key=key,
            language=language,
            sample_rate=CAPTURE_SAMPLE_RATE,
        )

    # gemini-live
    base = endpoint or GEMINI_LIVE_DEFAULT_ENDPOINT
    validate_ws_url(base, label="voice.realtimeEndpoint")
    if "{key}" in base:
        if not key:
            raise RealtimeConfigError("实时语音 gemini-live 需要配置 voice.realtimeKey")
        url = base.replace("{key}", quote(key, safe=""))
    else:
        parts = urlsplit(base)
        has_key = any(k.lower() == "key" for k, _ in parse_qsl(parts.query, keep_blank_values=True))
        if not key and not has_key:
            raise RealtimeConfigError("实时语音 gemini-live 需要配置 voice.realtimeKey")
        url = base if has_key else _append_query_secret(base, "key", key)
    if not model:
        model = GEMINI_LIVE_DEFAULT_MODEL
    if not model.startswith("models/"):
        model = f"models/{model}"
    return RealtimeConfig(
        provider=provider,
        endpoint=url,
        model=model,
        key=key,
        language=language,
        sample_rate=CAPTURE_SAMPLE_RATE,
    )


# ---------------------------------------------------------------------------
# Audio helpers
# ---------------------------------------------------------------------------


def pcm16_b64(pcm16: bytes) -> str:
    """Base64-encode PCM16 bytes."""
    return base64.b64encode(pcm16).decode("ascii")


def resample_pcm16(pcm16: bytes | bytearray | memoryview, src_rate: int, dst_rate: int) -> bytes:
    """Linear-interpolation resampler for little-endian signed 16-bit PCM.

    Used to convert the captured 16 kHz stream into the 24 kHz format that the
    OpenAI Realtime API expects.  Pure numpy, no extra dependencies.  An odd
    trailing byte is ignored.
    """
    raw = bytes(pcm16) if not isinstance(pcm16, bytes) else pcm16
    if src_rate <= 0 or dst_rate <= 0:
        raise ValueError("sample rates must be positive")
    if src_rate == dst_rate:
        return raw[: len(raw) - (len(raw) % 2)]
    n_in = len(raw) // 2
    if n_in == 0:
        return b""
    n_out = int(round(n_in * dst_rate / src_rate))
    if n_out <= 0:
        return b""
    src = np.frombuffer(raw[: n_in * 2], dtype="<i2").astype(np.float32)
    if n_in == 1:
        return np.repeat(np.clip(np.rint(src), -32768, 32767).astype("<i2"), n_out).tobytes()
    positions = np.arange(n_out, dtype=np.float64) * (float(src_rate) / float(dst_rate))
    i0 = np.floor(positions).astype(np.int64)
    frac = positions - i0
    # For positions beyond the last sample, hold the last sample (no wrap).
    last = n_in - 1
    i0 = np.clip(i0, 0, last)
    i1 = np.clip(i0 + 1, 0, last)
    frac = np.where(i0 >= last, 0.0, frac)
    out = src[i0] * (1.0 - frac) + src[i1] * frac
    return np.clip(np.rint(out), -32768, 32767).astype("<i2").tobytes()


# ---------------------------------------------------------------------------
# Protocol codecs
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RealtimeEvent:
    """A partial/final/error notification produced by a codec."""

    kind: str  # "partial" | "final" | "error"
    text: str = ""


class BaseCodec:
    """Common protocol interface for realtime providers."""

    provider = ""
    requires_handshake_ack = False

    def initial_messages(self) -> List[Dict[str, Any]]:
        return []

    def audio_message(self, pcm16: bytes) -> Dict[str, Any]:
        raise NotImplementedError

    def commit_message(self) -> Optional[Dict[str, Any]]:
        return None

    def handle(self, data: Dict[str, Any]) -> List[RealtimeEvent]:
        raise NotImplementedError


class StreamCodec(BaseCodec):
    """Generic JSON WebSocket ASR protocol (see module docstring)."""

    provider = "stream"
    requires_handshake_ack = False

    def __init__(self, language: str = "") -> None:
        self.language = normalize_language(language)

    def audio_message(self, pcm16: bytes) -> Dict[str, Any]:
        return {"type": "audio", "data": pcm16_b64(pcm16)}

    def commit_message(self) -> Optional[Dict[str, Any]]:
        return {"type": "eof"}

    def handle(self, data: Dict[str, Any]) -> List[RealtimeEvent]:
        if not isinstance(data, dict):
            return []
        # Common types first.
        kind = str(data.get("type") or data.get("event") or "").strip().lower()
        text_value = data.get("text")
        if text_value is None:
            text_value = data.get("transcript")

        is_final = bool(data.get("final")) or bool(data.get("is_final")) or bool(data.get("isFinal"))
        is_partial = bool(data.get("partial")) or kind in (
            "partial",
            "transcript.partial",
            "partial_transcript",
            "interim",
            "result.partial",
        )
        is_final = is_final or kind in (
            "final",
            "transcript.final",
            "final_transcript",
            "result",
            "result.final",
            "done",
        )

        # {"partial": "text"} / {"final": "text"} shorthand.
        partial_value = data.get("partial")
        final_value = data.get("final")
        if isinstance(partial_value, str) and partial_value:
            text_value = partial_value
            is_partial = True
        if isinstance(final_value, str) and final_value:
            text_value = final_value
            is_final = True

        text = clean_asr_text(text_value if text_value is not None else "")
        if not text:
            return []
        if is_final:
            return [RealtimeEvent("final", text)]
        if is_partial or text_value is not None:
            return [RealtimeEvent("partial", text)]
        return []


class OpenAIRealtimeCodec(BaseCodec):
    """OpenAI Realtime transcription protocol (manual commit)."""

    provider = "openai-realtime"
    requires_handshake_ack = True

    def __init__(self, model: str = "", language: str = "") -> None:
        self.model = (model or "").strip() or OPENAI_REALTIME_DEFAULT_MODEL
        self.language = normalize_language(language)
        self._input_partials: Dict[str, str] = {}
        self._output_partials: Dict[str, str] = {}
        self._last_final_text = ""
        self._last_final_at = 0.0
        self._last_final_source = ""
        self._last_completed_item: Optional[str] = None

    def session_update_message(self) -> Dict[str, Any]:
        transcription: Dict[str, Any] = {"model": self.model}
        if self.language:
            transcription["language"] = self.language
        return {
            "type": "session.update",
            "session": {
                "type": "transcription",
                "audio": {
                    "input": {
                        "format": {"type": "audio/pcm", "rate": OPENAI_SAMPLE_RATE},
                        "transcription": transcription,
                        "turn_detection": None,
                    }
                },
            },
        }

    def initial_messages(self) -> List[Dict[str, Any]]:
        return [self.session_update_message()]

    def audio_message(self, pcm16: bytes) -> Dict[str, Any]:
        converted = resample_pcm16(pcm16, CAPTURE_SAMPLE_RATE, OPENAI_SAMPLE_RATE)
        return {"type": "input_audio_buffer.append", "audio": pcm16_b64(converted)}

    def commit_message(self) -> Optional[Dict[str, Any]]:
        return {"type": "input_audio_buffer.commit"}

    # -- incoming events ---------------------------------------------------

    def _final_event(self, text: Any, source: str, item_id: Optional[str] = None) -> List[RealtimeEvent]:
        cleaned = clean_asr_text(text)
        if not cleaned:
            return []
        now = time.monotonic()
        if source == "completed" and item_id is not None and item_id == self._last_completed_item:
            return []
        if cleaned == self._last_final_text and now - self._last_final_at < 2.0 and source != self._last_final_source:
            # Same transcript delivered by both input-audio and response channels.
            return []
        if (
            source == "response"
            and cleaned == self._last_final_text
            and self._last_final_source == "response"
            and now - self._last_final_at < 2.0
        ):
            return []
        self._last_final_text = cleaned
        self._last_final_at = now
        self._last_final_source = source
        if source == "completed":
            self._last_completed_item = item_id
        return [RealtimeEvent("final", cleaned)]

    @staticmethod
    def _error_text(data: Dict[str, Any]) -> Optional[str]:
        if data.get("type") != "error":
            return None
        err = data.get("error")
        if isinstance(err, dict):
            return str(err.get("message") or err.get("code") or "OpenAI Realtime 返回错误")
        if err:
            return str(err)
        return str(data.get("message") or "OpenAI Realtime 返回错误")

    def handle(self, data: Dict[str, Any]) -> List[RealtimeEvent]:
        if not isinstance(data, dict):
            return []
        etype = str(data.get("type") or "")
        events: List[RealtimeEvent] = []

        if etype == "conversation.item.input_audio_transcription.delta":
            item_id = str(data.get("item_id") or "")
            delta = data.get("delta")
            if delta is None:
                delta = data.get("text") or ""
            if not isinstance(delta, str):
                delta = str(delta)
            # OpenAI Realtime deltas are incremental (a repeated token must be
            # appended, not mistaken for a cumulative snapshot).
            updated = self._input_partials.get(item_id, "") + delta
            self._input_partials[item_id] = updated
            cleaned = clean_asr_text(updated)
            if cleaned:
                events.append(RealtimeEvent("partial", cleaned))
            return events

        if etype == "conversation.item.input_audio_transcription.completed":
            item_id = str(data.get("item_id") or "")
            transcript = data.get("transcript")
            if not transcript:
                transcript = self._input_partials.get(item_id, "")
            self._input_partials.pop(item_id, None)
            events.extend(self._final_event(transcript, "completed", item_id or None))
            return events

        if etype == "conversation.item.input_audio_transcription.failed":
            err = data.get("error")
            message = err.get("message") if isinstance(err, dict) else err
            events.append(RealtimeEvent("error", f"OpenAI 转写失败：{message or '未知错误'}"))
            return events

        if etype in ("response.audio_transcript.delta", "response.output_audio_transcript.delta"):
            key = str(data.get("item_id") or data.get("response_id") or "response")
            delta = data.get("delta")
            if delta is None:
                delta = data.get("text") or ""
            delta = str(delta)
            updated = self._output_partials.get(key, "") + delta
            self._output_partials[key] = updated
            cleaned = clean_asr_text(updated)
            if cleaned:
                events.append(RealtimeEvent("partial", cleaned))
            return events

        if etype in ("response.audio_transcript.done", "response.output_audio_transcript.done"):
            key = str(data.get("item_id") or data.get("response_id") or "response")
            transcript = data.get("transcript")
            if not transcript:
                transcript = self._output_partials.get(key, "")
            self._output_partials.pop(key, None)
            events.extend(self._final_event(transcript, "response", key or None))
            return events

        if etype == "input_audio_buffer.committed":
            return []
        if etype == "error":
            err = self._error_text(data)
            if err:
                events.append(RealtimeEvent("error", err))
            return events
        return events


class GeminiLiveCodec(BaseCodec):
    """Gemini Live API protocol (TEXT output + input audio transcription)."""

    provider = "gemini-live"
    requires_handshake_ack = True

    def __init__(self, model: str = "", language: str = "") -> None:
        model = (model or "").strip() or GEMINI_LIVE_DEFAULT_MODEL
        if not model.startswith("models/"):
            model = f"models/{model}"
        self.model = model
        self.language = normalize_language(language)
        self._buffer = ""

    def setup_message(self) -> Dict[str, Any]:
        setup: Dict[str, Any] = {
            "model": self.model,
            "generationConfig": {"responseModalities": ["TEXT"]},
            "inputAudioTranscription": {},
        }
        return {"setup": setup}

    def initial_messages(self) -> List[Dict[str, Any]]:
        return [self.setup_message()]

    def audio_message(self, pcm16: bytes) -> Dict[str, Any]:
        return {
            "realtimeInput": {
                "audio": {
                    "data": pcm16_b64(pcm16),
                    "mimeType": f"audio/pcm;rate={GEMINI_SAMPLE_RATE}",
                }
            }
        }

    def commit_message(self) -> Optional[Dict[str, Any]]:
        # Gemini Live performs its own turn detection; local VAD boundaries do
        # not need an explicit protocol message.  A ``realtimeInput.audioStreamEnd``
        # marker would end the whole stream, which is undesirable across turns.
        return None

    def _final_from_buffer(self, source: str) -> List[RealtimeEvent]:
        text = clean_asr_text(self._buffer)
        self._buffer = ""
        if not text:
            return []
        return [RealtimeEvent("final", text)]

    def handle(self, data: Dict[str, Any]) -> List[RealtimeEvent]:
        if not isinstance(data, dict):
            return []
        events: List[RealtimeEvent] = []
        if "setupComplete" in data or "setup_complete" in data:
            return events
        if "error" in data:
            err = data.get("error")
            if isinstance(err, dict):
                message = str(err.get("message") or err.get("status") or "Gemini Live 返回错误")
            else:
                message = str(err or "Gemini Live 返回错误")
            events.append(RealtimeEvent("error", message))
            return events

        content = data.get("serverContent")
        if content is None:
            content = data.get("server_content")
        if not isinstance(content, dict):
            return events

        if content.get("interrupted"):
            self._buffer = ""
            return events

        transcription = content.get("inputTranscription")
        if transcription is None:
            transcription = content.get("input_transcription")
        if isinstance(transcription, dict):
            text = transcription.get("text")
            if text:
                self._buffer += str(text)
                cleaned = clean_asr_text(self._buffer)
                if cleaned:
                    events.append(RealtimeEvent("partial", cleaned))
            finished = transcription.get("finished") is True or transcription.get("isFinished") is True
            if finished:
                events.extend(self._final_from_buffer("transcription"))

        if content.get("turnComplete") is True or content.get("turn_complete") is True:
            events.extend(self._final_from_buffer("turnComplete"))
        return events


def build_codec(cfg: RealtimeConfig) -> BaseCodec:
    """Create the codec matching a resolved realtime configuration."""
    if cfg.provider == "stream":
        return StreamCodec(language=cfg.language)
    if cfg.provider == "openai-realtime":
        return OpenAIRealtimeCodec(model=cfg.model, language=cfg.language)
    if cfg.provider == "gemini-live":
        return GeminiLiveCodec(model=cfg.model, language=cfg.language)
    raise RealtimeConfigError(f"不支持的实时语音提供方：{cfg.provider}")


# ---------------------------------------------------------------------------
# Handshake / error helpers
# ---------------------------------------------------------------------------


def handshake_ack_matches(provider: str, data: Dict[str, Any]) -> bool:
    """Whether a decoded server message acknowledges the realtime handshake."""
    if provider == "openai-realtime":
        return str(data.get("type") or "") in ("session.updated", "session.created")
    if provider == "gemini-live":
        # Gemini sends ``{"setupComplete": {}}``: the value is an empty dict,
        # so check for key presence rather than truthiness.
        return "setupComplete" in data or "setup_complete" in data
    return True


def protocol_error_message(data: Dict[str, Any]) -> Optional[str]:
    """Extract an error message from a provider error payload, if any."""
    if not isinstance(data, dict):
        return None
    if data.get("type") == "error" or "error" in data:
        err = data.get("error")
        if isinstance(err, dict):
            message = err.get("message") or err.get("status") or err.get("code")
            return str(message) if message else "实时语音服务返回错误"
        if err:
            return str(err)
        if data.get("message"):
            return str(data.get("message"))
        return "实时语音服务返回错误"
    return None


# ---------------------------------------------------------------------------
# Connection manager
# ---------------------------------------------------------------------------

ConnectFactory = Callable[[str, Dict[str, str], float], Any]


def default_connect_factory(url: str, headers: Dict[str, str], open_timeout: float) -> Any:
    """Return the websockets client context manager for a URL + headers."""
    from websockets.asyncio.client import connect

    kwargs: Dict[str, Any] = {
        "open_timeout": open_timeout,
        "close_timeout": DEFAULT_CLOSE_TIMEOUT,
        "max_size": DEFAULT_RECV_MAX_SIZE,
    }
    if headers:
        kwargs["additional_headers"] = headers
    return connect(url, **kwargs)


class RealtimeConnection:
    """Owns one realtime ASR WebSocket session with reconnect/backoff.

    The connection is a single background asyncio task.  After the first
    successful connect+handshake it reports disconnects and reconnects through
    ``on_state(ready, error)``.  Audio frames and commit markers sent while
    disconnected are dropped (capture continues; the next utterance is
    processed after reconnecting).
    """

    def __init__(
        self,
        cfg: RealtimeConfig,
        *,
        on_partial: Optional[Callable[[str], None]] = None,
        on_final: Optional[Callable[[str], None]] = None,
        on_state: Optional[Callable[[bool, Optional[str]], None]] = None,
        on_error: Optional[Callable[[str], None]] = None,
        codec: Optional[BaseCodec] = None,
        connect_factory: Optional[ConnectFactory] = None,
        connect_timeout: float = DEFAULT_CONNECT_TIMEOUT,
        handshake_timeout: float = DEFAULT_HANDSHAKE_TIMEOUT,
        backoff_initial: float = DEFAULT_BACKOFF_INITIAL,
        backoff_max: float = DEFAULT_BACKOFF_MAX,
    ) -> None:
        self.cfg = cfg
        self._on_partial = on_partial
        self._on_final = on_final
        self._on_state = on_state
        self._on_error = on_error
        self._codec = codec or build_codec(cfg)
        self._connect_factory = connect_factory or default_connect_factory
        self._connect_timeout = max(0.05, float(connect_timeout))
        self._handshake_timeout = max(0.05, float(handshake_timeout))
        self._backoff_initial = max(0.01, float(backoff_initial))
        self._backoff_max = max(self._backoff_initial, float(backoff_max))
        self._task: Optional[asyncio.Task[None]] = None
        self._ws: Any = None
        self._cm: Any = None
        self._connected = False
        self._stopping = False
        self._ever_ready = False
        self._initial_error: Optional[BaseException] = None
        self._initial_done: Optional[asyncio.Event] = None
        self._malformed_reported = False

    # -- public API --------------------------------------------------------

    @property
    def ready(self) -> bool:
        return self._connected and self._ws is not None

    @property
    def task(self) -> Optional[asyncio.Task[None]]:
        return self._task

    async def start(self) -> None:
        """Connect and handshake; raises on the first failure."""
        if self._task is not None and not self._task.done():
            return
        if self._stopping:
            self._stopping = False
        self._initial_error = None
        self._initial_done = asyncio.Event()
        self._task = asyncio.create_task(self._run(), name=f"voice-realtime-{self.cfg.provider}")
        try:
            await asyncio.wait_for(
                self._initial_done.wait(), timeout=self._connect_timeout + self._handshake_timeout + 1.0
            )
        except asyncio.TimeoutError:
            await self.stop()
            raise RuntimeError("实时语音连接超时") from None
        if self._initial_error is not None:
            err = self._initial_error
            await self.stop()
            raise err

    async def send_audio(self, pcm16: bytes) -> bool:
        """Send one PCM16 frame; returns False when the socket is not ready."""
        ws = self._ws
        if ws is None or not self._connected or self._stopping:
            return False
        try:
            message = self._codec.audio_message(pcm16)
        except Exception as exc:  # pragma: no cover - defensive
            self._report_error(f"实时语音编码失败：{describe_exception(exc, self.cfg.secrets())}")
            return False
        return await self._send_json(message)

    async def commit(self) -> bool:
        """Signal the end of a VAD utterance (no-op for some providers)."""
        if not self._connected or self._ws is None or self._stopping:
            return False
        try:
            message = self._codec.commit_message()
        except Exception as exc:  # pragma: no cover - defensive
            self._report_error(f"实时语音编码失败：{describe_exception(exc, self.cfg.secrets())}")
            return False
        if message is None:
            return True
        return await self._send_json(message)

    async def stop(self) -> None:
        """Cancel the connection loop and close the socket; idempotent."""
        self._stopping = True
        task = self._task
        self._task = None
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            except Exception:
                log.debug("realtime task ended with error during stop", exc_info=True)
        elif task is not None:
            # Retrieve any exception so asyncio does not warn about it.
            try:
                task.result()
            except (asyncio.CancelledError, Exception):
                pass
        self._initial_done = None
        self._ws = None
        self._connected = False

    # -- internals ---------------------------------------------------------

    def _headers(self) -> Dict[str, str]:
        headers: Dict[str, str] = {}
        if self.cfg.key and self.cfg.provider != "gemini-live":
            headers["Authorization"] = f"Bearer {self.cfg.key}"
        return headers

    def _safe_error(self, text: str) -> str:
        return sanitize_error_text(text, self.cfg.secrets())

    def _report_error(self, message: str) -> None:
        if self._on_error is not None and not self._stopping:
            try:
                self._on_error(self._safe_error(message))
            except Exception:  # pragma: no cover - callback safety
                log.exception("realtime on_error callback failed")

    def _report_state(self, ready: bool, error: Optional[str]) -> None:
        if self._on_state is not None and not self._stopping:
            try:
                self._on_state(ready, self._safe_error(error) if error else None)
            except Exception:  # pragma: no cover - callback safety
                log.exception("realtime on_state callback failed")

    def _emit_events(self, events: Sequence[RealtimeEvent]) -> None:
        if self._stopping:
            return
        for event in events:
            if event.kind == "partial" and event.text and self._on_partial is not None:
                try:
                    self._on_partial(event.text)
                except Exception:  # pragma: no cover - callback safety
                    log.exception("realtime on_partial callback failed")
            elif event.kind == "final" and event.text and self._on_final is not None:
                try:
                    self._on_final(event.text)
                except Exception:  # pragma: no cover - callback safety
                    log.exception("realtime on_final callback failed")
            elif event.kind == "error" and event.text:
                self._report_error(event.text)

    async def _send_json(self, payload: Dict[str, Any]) -> bool:
        ws = self._ws
        if ws is None:
            return False
        try:
            await ws.send(json.dumps(payload, ensure_ascii=False))
            return True
        except asyncio.CancelledError:
            raise
        except Exception:
            # The receive loop reports the disconnect; do not log payloads.
            return False

    async def _close_transport(self) -> None:
        self._connected = False
        self._ws = None
        cm = self._cm
        self._cm = None
        if cm is not None:
            try:
                await cm.__aexit__(None, None, None)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.debug("error while closing realtime websocket", exc_info=True)

    async def _open(self) -> Any:
        cm = self._connect_factory(self.cfg.endpoint, self._headers(), self._connect_timeout)
        try:
            ws = await cm.__aenter__()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            error = RuntimeError(self._connect_error_message(exc))
            raise error from None
        self._cm = cm
        self._ws = ws
        return ws

    def _connect_error_message(self, exc: BaseException) -> str:
        reason = describe_exception(exc, self.cfg.secrets())
        # Strip URL-shaped substrings that might carry the API key.
        reason = re.sub(r"\bwss?://[^\s]+", redact_url(self.cfg.endpoint), reason)
        return self._safe_error(f"无法连接实时语音服务（{self.cfg.host_label()}）：{reason}")

    async def _handshake(self, ws: Any) -> None:
        """Send initial protocol messages and wait for acknowledgement."""
        try:
            for message in self._codec.initial_messages():
                await ws.send(json.dumps(message, ensure_ascii=False))
        except asyncio.CancelledError:
            raise
        except Exception:
            # The server closed the socket before/while we sent the setup
            # messages; treat it like a disconnect during the handshake so the
            # reconnect loop reports a consistent, sanitized error.
            raise RealtimeHandshakeError("实时语音服务在握手完成前断开连接") from None
        if not self._codec.requires_handshake_ack:
            return
        deadline = asyncio.get_running_loop().time() + self._handshake_timeout
        while True:
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                raise RealtimeHandshakeError("实时语音握手超时")
            try:
                raw = await asyncio.wait_for(ws.recv(), timeout=remaining)
            except asyncio.TimeoutError:
                raise RealtimeHandshakeError("实时语音握手超时") from None
            except asyncio.CancelledError:
                raise
            except Exception:
                raise RealtimeHandshakeError("实时语音服务在握手完成前断开连接") from None
            data = self._decode_message(raw)
            if data is None:
                continue
            error = protocol_error_message(data)
            if error:
                raise RealtimeHandshakeError(self._safe_error(f"实时语音握手失败：{error}"))
            if handshake_ack_matches(self.cfg.provider, data):
                return
            # A transcript event before the ack is unusual but valid; surface it.
            self._emit_events(self._codec.handle(data))

    def _decode_message(self, raw: Any) -> Optional[Dict[str, Any]]:
        try:
            if isinstance(raw, (bytes, bytearray, memoryview)):
                text = bytes(raw).decode("utf-8")
            else:
                text = str(raw)
            data = json.loads(text)
        except Exception:
            if not self._malformed_reported:
                self._malformed_reported = True
                self._report_error("实时语音服务返回了无法解析的消息")
            return None
        if not isinstance(data, dict):
            return None
        return data

    async def _run(self) -> None:
        first = True
        backoff = self._backoff_initial
        try:
            while not self._stopping:
                try:
                    ws = await self._open()
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    self._connected = False
                    if first:
                        self._initial_error = exc
                        self._signal_initial_done()
                        return
                    if not self._stopping:
                        backoff = await self._sleep_backoff(backoff)
                    continue
                try:
                    await self._handshake(ws)
                    self._connected = True
                    backoff = self._backoff_initial
                    if first:
                        first = False
                        self._ever_ready = True
                        self._signal_initial_done()
                    else:
                        self._report_state(True, None)
                    await self._receive_loop(ws)
                    # receive loop returned: connection closed or stopped.
                    if self._stopping:
                        return
                    self._report_state(False, "实时语音连接已断开，正在重连")
                except asyncio.CancelledError:
                    raise
                except RealtimeHandshakeError as exc:
                    if first:
                        self._initial_error = exc
                        self._signal_initial_done()
                    else:
                        self._report_error(str(exc))
                except Exception as exc:
                    if first:
                        self._initial_error = RuntimeError(
                            self._safe_error(f"实时语音连接失败：{describe_exception(exc, self.cfg.secrets())}")
                        )
                        self._signal_initial_done()
                    else:
                        self._report_state(False, f"实时语音连接异常：{describe_exception(exc, self.cfg.secrets())}")
                finally:
                    try:
                        await self._close_transport()
                    except asyncio.CancelledError:
                        raise
                if self._stopping or first:
                    return
                backoff = await self._sleep_backoff(backoff)
        except asyncio.CancelledError:
            raise
        finally:
            self._connected = False
            try:
                await self._close_transport()
            except asyncio.CancelledError:
                pass
            self._signal_initial_done()

    async def _sleep_backoff(self, backoff: float) -> float:
        """Wait for the reconnect delay (cancellable); returns next backoff."""
        delay = max(0.01, backoff)
        try:
            await asyncio.sleep(delay)
        except asyncio.CancelledError:
            raise
        return min(delay * 2.0, self._backoff_max)

    async def _receive_loop(self, ws: Any) -> None:
        while not self._stopping:
            try:
                raw = await ws.recv()
            except asyncio.CancelledError:
                raise
            except Exception:
                return
            data = self._decode_message(raw)
            if data is None:
                continue
            self._emit_events(self._codec.handle(data))

    def _signal_initial_done(self) -> None:
        event = self._initial_done
        if event is not None and not event.is_set():
            event.set()


__all__ = [
    "BaseCodec",
    "CAPTURE_SAMPLE_RATE",
    "DEFAULT_BACKOFF_INITIAL",
    "DEFAULT_BACKOFF_MAX",
    "DEFAULT_CONNECT_TIMEOUT",
    "DEFAULT_HANDSHAKE_TIMEOUT",
    "GEMINI_LIVE_DEFAULT_ENDPOINT",
    "GEMINI_LIVE_DEFAULT_MODEL",
    "GEMINI_SAMPLE_RATE",
    "LEGACY_LOCAL_ASR_MODEL",
    "OPENAI_REALTIME_DEFAULT_ENDPOINT",
    "OPENAI_REALTIME_DEFAULT_MODEL",
    "OPENAI_SAMPLE_RATE",
    "REALTIME_PROVIDERS",
    "RealtimeConfig",
    "RealtimeConfigError",
    "RealtimeConnection",
    "RealtimeEvent",
    "RealtimeHandshakeError",
    "StreamCodec",
    "GeminiLiveCodec",
    "OpenAIRealtimeCodec",
    "build_codec",
    "clean_asr_text",
    "default_connect_factory",
    "describe_exception",
    "handshake_ack_matches",
    "normalize_language",
    "normalize_realtime_provider",
    "pcm16_b64",
    "protocol_error_message",
    "redact_url",
    "resample_pcm16",
    "realtime_requested",
    "resolve_realtime_config",
    "sanitize_error_text",
    "validate_ws_url",
]
