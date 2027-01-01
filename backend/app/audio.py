"""Reskydive audio pipeline.

Microphone capture (sounddevice, 16 kHz mono PCM16) -> Silero VAD
(``resources/models/silero_vad.onnx`` via onnxruntime) -> speech utterances
-> local SenseVoice-Small int8 (sherpa-onnx), remote OpenAI-compatible
``/audio/transcriptions`` HTTP API, or a realtime WebSocket provider
(``stream``, ``openai-realtime``, ``gemini-live``; implemented in
:mod:`app.realtime`).

Architecture
------------
* **Capture thread** (``voice-capture``) only opens the microphone and reads
  fixed 32 ms (512 sample) PCM16 frames into a bounded queue.  A slow ASR
  engine or a stalled network request can therefore never stop the
  microphone from being drained.
* **VAD thread** (``voice-vad``) consumes frames, runs the VAD and turns
  per-window speech decisions into utterance actions via
  :class:`VadSegmenter` (begin / frame / partial / end).  It never runs an
  ASR model itself.
* **ASR worker** (``voice-asr``) is a single serial worker.  For local/HTTP
  mode it receives ``("partial", utt_id, pcm)`` and ``("final", utt_id,
  pcm)`` jobs; because there is at most one partial job in flight (plus one
  queued final per utterance) partials can never pile up or overtake the
  final of the same utterance.  HTTP requests are serialised by this worker
  so async responses cannot complete out of order.
* **Realtime mode** uses the same capture/VAD threads, but instead of the
  ASR worker the VAD thread schedules chunked PCM (about 96 ms) sends and a
  commit at each VAD segment end onto the asyncio loop, where
  :class:`app.realtime.RealtimeConnection` owns the WebSocket.  Partials and
  finals arrive through its callbacks; a fallback timer guarantees a final
  (with the latest partial text) per VAD segment even if the server never
  answers.

Threading / callbacks
---------------------
All user-visible callbacks (``emit``, ``on_partial``, ``on_final``,
``on_listening``, ``on_notice``) are invoked on the asyncio event loop via
``loop.call_soon_threadsafe`` (the existing ``_call_soon`` pattern), in
FIFO order, so partial -> final ordering is preserved.  Threads are daemon
threads and are signalled with per-pipeline stop events, unblocked with
``stream.abort()``, and joined on :meth:`VoiceService.stop` / ``reload``.

Configuration
-------------
``voice.asrMode``: ``"local"`` (default) or ``"remote"``/``"http"``
(``"http"`` is accepted as a legacy alias of ``"remote"``; both are reported
as ``mode="remote"``).

``voice.realtimeEnabled`` (bool, default false): when the key is present in
the voice config, realtime mode is active only when it is true.  A legacy
config without the key enables realtime whenever ``voice.realtimeProvider``
is not ``"off"``.  ``voice.realtimeProvider``: ``openai``, ``gemini``,
``stream`` (aliases ``openai-realtime`` / ``gemini-live``) or ``off``.

``voice.realtimeEndpoint`` / ``voice.realtimeModel`` /
``voice.realtimeKey``: empty fields fall back to the shared
``asrEndpoint`` / ``asrModel`` / ``asrKey`` values (when those are usable),
then endpoint/model fall back to provider defaults; ``realtimeKey`` is
required for OpenAI/Gemini unless a Gemini endpoint already carries
``?key=`` or ``{key}``; ``stream`` keys are optional.
``voice.language`` is shared.

``voice.asrEndpoint`` / ``voice.asrModel`` / ``voice.asrKey``: remote HTTP
ASR (``asrModel`` falls back to ``FunAudioLLM/SenseVoiceSmall``).
``RESKYDIVE_DISABLE_VOICE`` disables voice entirely.

Filesystem / model locations (no hard-coded absolute fallbacks)
---------------------------------------------------------------
* VAD model: ``RESKYDIVE_VAD_PATH`` (or legacy ``RESKYDIVE_SILERO_PATH``),
  then ``RESKYDIVE_RESOURCES_DIR``, PyInstaller ``sys._MEIPASS/resources``,
  ``backend/resources``, ``cwd/resources``, ``cwd``, and
  ``<data_dir>/models`` (``silero_vad.onnx``).
* SenseVoice: ``RESKYDIVE_SENSEVOICE_DIR`` (or ``RESKYDIVE_MODEL_DIR``),
  then ``<data_dir>/models/sensevoice``, packaged resources (``models/
  sensevoice``), and ``cwd`` variants.  If missing it is downloaded from the
  Hugging Face mirror/primary into ``<data_dir>/models/sensevoice``.
* Data dir: ``RESKYDIVE_DATA_DIR``, ``ConfigStore.data_dir`` /
  ``config.default_data_dir()``, then ``%LOCALAPPDATA%\\Reskydive`` /
  ``~/.local/share/reskydive``.

Test seams (override on an instance)
------------------------------------
``_build_vad()``, ``_build_recognizer(model_dir)``,
``_build_http_client(endpoint, model, key)``, ``_resolve_realtime(voice)``,
``_build_realtime_connection(cfg)``, ``_open_input_stream()`` (or set
``_stream_factory``).  Timing/size knobs: ``_partial_interval_s``,
``_min_speech_s``, ``_silence_flush_s``, ``_max_utterance_s``,
``_realtime_final_timeout``, ``_capture_retry_delays``,
``_frame_queue_maxsize``, ``_rt_chunk_bytes``.
"""

from __future__ import annotations

import asyncio
import io
import logging
import math
import os
import queue
import re
import sys
import threading
import time
import urllib.error
import urllib.request
import wave
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterable
from urllib.parse import urlsplit

import numpy as np

from .config import ConfigStore
from .realtime import (
    VOICE_LANGUAGES,
    RealtimeConfigError,
    RealtimeConnection,
    RealtimeHandshakeError,
    clean_asr_text,
    normalize_language,
    normalize_realtime_provider,
    realtime_requested,
    resolve_realtime_config,
    sanitize_error_text,
)

log = logging.getLogger("reskydive.audio")

__all__ = [
    "SAMPLE_RATE",
    "FRAME_SAMPLES",
    "VAD_WINDOW_SAMPLES",
    "PARTIAL_INTERVAL_S",
    "MAX_UTTERANCE_S",
    "MIN_PARTIAL_S",
    "SILENCE_FLUSH_S",
    "SENSEVOICE_FILES",
    "SENSEVOICE_HF_BASES",
    "VOICE_LANGUAGES",
    "ACTIVE_REALTIME_PROVIDERS",
    "AudioConfigError",
    "AsrError",
    "VadError",
    "DownloadError",
    "DownloadCancelled",
    "UtteranceAction",
    "VadSegmenter",
    "SileroVad",
    "EnergyVad",
    "LocalRecognizer",
    "HttpAsrClient",
    "VoiceService",
    "voice_disabled_by_env",
    "resolve_voice_target",
    "resolve_silero_path",
    "sensevoice_candidates",
    "resolve_sensevoice_dir",
    "download_file",
    "rms_level",
    "float_samples_to_pcm16",
    "samples_to_wav",
    "clean_asr_text",
    "normalize_language",
]

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

SAMPLE_RATE = 16000
FRAME_SAMPLES = 512  # 32 ms at 16 kHz; matches the Silero VAD window
VAD_WINDOW_SAMPLES = 512
LEVEL_EVERY_FRAMES = 2  # one audio-level event per ~64 ms
PARTIAL_INTERVAL_S = 0.3  # audio-time interval between local partials
MIN_PARTIAL_S = 0.3
MAX_UTTERANCE_S = 15.0
SILENCE_FLUSH_S = 0.4  # trailing silence that closes an utterance
MIN_SPEECH_S = 0.064  # 2 VAD windows
LOOKBACK_WINDOWS = 2

SENSEVOICE_FILES = ("model.int8.onnx", "tokens.txt")
SENSEVOICE_HF_BASES = (
    "https://hf-mirror.com/csukuangfj/sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17/resolve/main",
    "https://huggingface.co/csukuangfj/sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17/resolve/main",
)
LEGACY_LOCAL_ASR_MODEL = "FunAudioLLM/SenseVoiceSmall"
DEFAULT_HTTP_ASR_MODEL = LEGACY_LOCAL_ASR_MODEL

ACTIVE_REALTIME_PROVIDERS = ("stream", "openai-realtime", "gemini-live")

MAX_DOWNLOAD_BYTES = 512 * 1024 * 1024
DOWNLOAD_TIMEOUT_S = 60.0
DOWNLOAD_CHUNK_BYTES = 256 * 1024
DOWNLOAD_RETRIES = 2

_LEVEL_RE = re.compile(r"<\|[^|]*\|>")
_URL_KEY_RE = re.compile(r"[?&](?:key|api_key|apiKey|token)=([^&\s]+)")


# ---------------------------------------------------------------------------
# Exceptions
# ---------------------------------------------------------------------------


class AudioConfigError(ValueError):
    """Invalid or incomplete voice configuration (safe to show to the user)."""


class AsrError(RuntimeError):
    """Speech recognition failure (message is sanitized, never contains keys)."""


class VadError(RuntimeError):
    """Voice activity detection failure."""


class DownloadError(RuntimeError):
    """Model download failure."""


class DownloadCancelled(Exception):
    """A model download or preparation was cancelled by stop/reload."""


# ---------------------------------------------------------------------------
# Pure helpers (unit-testable, no audio devices / models involved)
# ---------------------------------------------------------------------------


def _env_true(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in ("1", "true", "yes", "on")


def voice_disabled_by_env() -> bool:
    """True when ``RESKYDIVE_DISABLE_VOICE`` disables the voice pipeline."""
    return _env_true("RESKYDIVE_DISABLE_VOICE")


def rms_level(samples: np.ndarray) -> tuple[float, float]:
    """Return ``(rms, level)`` for float samples in [-1, 1].

    ``rms`` is the raw root-mean-square value; ``level`` is a 0..1 value
    suitable for driving the waveform bars (about 0.08 RMS -> 1.0).
    """
    arr = np.asarray(samples, dtype=np.float32).reshape(-1)
    if arr.size == 0:
        return 0.0, 0.0
    rms = float(np.sqrt(np.mean(np.square(arr), dtype=np.float64)))
    level = min(1.0, max(0.0, rms / 0.08))
    return rms, level


def float_samples_to_pcm16(samples: np.ndarray) -> bytes:
    """Convert float samples in [-1, 1] to little-endian PCM16 bytes."""
    arr = np.clip(np.asarray(samples, dtype=np.float32).reshape(-1), -1.0, 1.0)
    return (arr * 32767.0).astype("<i2").tobytes()


def pcm16_to_float_samples(pcm16: bytes) -> np.ndarray:
    """Convert little-endian PCM16 bytes to float32 samples in [-1, 1]."""
    if not pcm16:
        return np.zeros(0, dtype=np.float32)
    arr = np.frombuffer(pcm16, dtype="<i2")
    return (arr.astype(np.float32) / 32768.0).copy()


def samples_to_wav(samples: np.ndarray, rate: int = SAMPLE_RATE) -> bytes:
    """Build a mono 16-bit WAV file from float samples in [-1, 1]."""
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(float_samples_to_pcm16(samples))
    return buf.getvalue()


def pcm16_to_wav(pcm16: bytes, rate: int = SAMPLE_RATE) -> bytes:
    """Wrap little-endian PCM16 bytes in a mono 16-bit WAV container.

    The payload is copied bit-for-bit (lossless), so reading the WAV back
    yields exactly the original samples.  A trailing odd byte is dropped.
    """
    payload = pcm16 if len(pcm16) % 2 == 0 else pcm16[:-1]
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(int(rate))
        w.writeframes(payload)
    return buf.getvalue()


def implicit_realtime_provider(voice: dict[str, Any]) -> str | None:
    """When the frontend/API chooses remote mode with a live-style model or a
    ws(s) endpoint, upgrade to realtime without requiring a second hidden flag.

    This makes the existing "在线识别" form usable for OpenAI Realtime /
    Gemini Live (the settings hint already mentions gpt-live/gemini-live):
    entering a model containing ``live``/``realtime`` or a ``ws(s)`` endpoint
    routes to the realtime codec.  Explicit ``realtimeEnabled`` continues to
    take precedence; ordinary HTTP ASR model names stay on the HTTP path.
    """
    if realtime_requested(voice):
        return None
    raw_mode = str(voice.get("asrMode") or "local").strip().lower() or "local"
    if raw_mode not in ("http", "remote"):
        return None
    endpoint = str(voice.get("asrEndpoint") or "").strip().lower()
    model = str(voice.get("asrModel") or "").strip()
    model_low = model.lower()
    looks_ws = endpoint.startswith(("ws://", "wss://"))
    looks_live = (
        bool(model) and ("live" in model_low or "realtime" in model_low) and not model_low.startswith("funaudiollm")
    )
    if not (looks_ws or looks_live):
        return None
    if "gemini" in model_low or "generativelanguage" in endpoint or "gemini" in endpoint:
        return "gemini-live"
    if looks_ws and not looks_live:
        return "stream"
    return "openai-realtime"


def resolve_voice_target(voice: dict[str, Any]) -> tuple[str, str]:
    """Resolve ``(mode, provider)`` for a voice config mapping.

    ``mode`` is ``"local"`` or ``"remote"`` (the value reported to the
    frontend).  ``provider`` is one of ``local``, ``http``,
    ``openai-realtime``, ``gemini-live``, ``stream``.  Raises
    :class:`AudioConfigError` with a user-safe message on invalid config.
    """
    if realtime_requested(voice):
        provider = normalize_realtime_provider(voice.get("realtimeProvider"))
        if provider in ACTIVE_REALTIME_PROVIDERS:
            return "remote", provider
        if provider == "off":
            raise AudioConfigError(
                "实时语音已启用（realtimeEnabled=true），但 voice.realtimeProvider 为 off；"
                "请设置为 openai、gemini 或 stream"
            )
        raise AudioConfigError(
            f"不支持的实时语音提供方：{voice.get('realtimeProvider')!r}（支持 openai、gemini、stream、off）"
        )
    implicit = implicit_realtime_provider(voice)
    if implicit:
        return "remote", implicit
    raw_mode = str(voice.get("asrMode") or "local").strip().lower() or "local"
    if raw_mode == "local":
        return "local", "local"
    if raw_mode in ("http", "remote"):
        return "remote", "http"
    raise AudioConfigError(
        f"不支持的语音模式 asrMode={voice.get('asrMode')!r}（支持 local、remote；旧值 http 等价于 remote）"
    )


def _guess_mode(voice: dict[str, Any]) -> str:
    """Best-effort mode label for error states before a target is resolved."""
    if realtime_requested(voice) or implicit_realtime_provider(voice):
        return "remote"
    raw_mode = str(voice.get("asrMode") or "local").strip().lower() or "local"
    return "remote" if raw_mode in ("http", "remote") else "local"


def _guess_provider(voice: dict[str, Any]) -> str:
    """Best-effort provider label for error states before a target is resolved."""
    if realtime_requested(voice):
        provider = normalize_realtime_provider(voice.get("realtimeProvider"))
        return provider or "off"
    implicit = implicit_realtime_provider(voice)
    if implicit:
        return implicit
    raw_mode = str(voice.get("asrMode") or "local").strip().lower() or "local"
    if raw_mode in ("http", "remote"):
        return "http"
    return "local" if raw_mode == "local" else raw_mode


# ---------------------------------------------------------------------------
# Model / resource path resolution
# ---------------------------------------------------------------------------


def _env_path(name: str) -> Path | None:
    value = os.environ.get(name, "").strip()
    return Path(value).expanduser() if value else None


def _dedupe_paths(paths: Iterable[Path]) -> list[Path]:
    seen: set[str] = set()
    result: list[Path] = []
    for path in paths:
        try:
            key = os.path.normcase(os.path.abspath(str(path)))
        except Exception:  # noqa: BLE001
            key = str(path)
        if key in seen:
            continue
        seen.add(key)
        result.append(path)
    return result


def _default_data_dir() -> Path:
    """Resolve the application data directory without importing circulars."""
    env_dir = _env_path("RESKYDIVE_DATA_DIR")
    if env_dir is not None:
        return env_dir
    try:
        from . import config as _config_module

        factory = getattr(_config_module, "default_data_dir", None)
        if callable(factory):
            return Path(factory())
    except Exception:  # noqa: BLE001
        pass
    local_appdata = os.environ.get("LOCALAPPDATA")
    if local_appdata:
        return Path(local_appdata) / "Reskydive"
    return Path.home() / ".local" / "share" / "reskydive"


def _bundled_resources_dir() -> Path:
    """Return the first existing bundled ``resources`` directory (or a default)."""
    candidates: list[Path] = []
    env_res = _env_path("RESKYDIVE_RESOURCES_DIR")
    if env_res is not None:
        candidates.append(env_res)
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        candidates.append(Path(meipass) / "resources")
    candidates.append(Path(__file__).resolve().parent.parent / "resources")
    candidates.append(Path.cwd() / "resources")
    candidates.append(Path.cwd())
    for cand in candidates:
        if cand.is_dir():
            return cand
    return candidates[0] if candidates else Path(__file__).resolve().parent.parent / "resources"


def resolve_silero_path() -> Path | None:
    """Locate ``silero_vad.onnx`` using env overrides and standard roots.

    There is deliberately no hard-coded absolute fallback path.  Search
    order: ``RESKYDIVE_VAD_PATH`` / legacy ``RESKYDIVE_SILERO_PATH`` (file or
    directory), bundled ``resources/models`` (which includes
    ``RESKYDIVE_RESOURCES_DIR`` and PyInstaller ``sys._MEIPASS``),
    ``cwd/models``, ``cwd``, and ``<data_dir>/models``.
    """
    for env_name in ("RESKYDIVE_VAD_PATH", "RESKYDIVE_SILERO_PATH"):
        value = _env_path(env_name)
        if value is None:
            continue
        candidates = [value / "silero_vad.onnx"] if value.is_dir() else [value]
        candidates.append(value / "models" / "silero_vad.onnx")
        for cand in candidates:
            if cand.is_file():
                return cand

    roots: list[Path] = []
    resources = _bundled_resources_dir()
    roots.append(resources)
    env_res = _env_path("RESKYDIVE_RESOURCES_DIR")
    if env_res is not None:
        roots.append(env_res)
    roots.append(Path.cwd())
    roots.append(_default_data_dir())
    for root in roots:
        for rel in (
            Path("models") / "silero_vad.onnx",
            Path("resources") / "models" / "silero_vad.onnx",
            Path("silero_vad.onnx"),
        ):
            cand = root / rel
            if cand.is_file():
                return cand
    return None


def _has_sensevoice(directory: Path) -> bool:
    try:
        return all((directory / name).is_file() for name in SENSEVOICE_FILES)
    except OSError:
        return False


def sensevoice_candidates(data_dir: Path | None = None) -> list[Path]:
    """Return candidate SenseVoice directories in priority order."""
    data = Path(data_dir) if data_dir is not None else _default_data_dir()
    candidates: list[Path] = []
    for env_name in ("RESKYDIVE_SENSEVOICE_DIR", "RESKYDIVE_MODEL_DIR"):
        env_dir = _env_path(env_name)
        if env_dir is not None:
            candidates.extend([env_dir, env_dir / "sensevoice", env_dir / "SenseVoiceSmall"])
    candidates.extend(
        [
            data / "models" / "sensevoice",
            data / "models" / "SenseVoiceSmall",
            data / "sensevoice",
        ]
    )
    resources = _bundled_resources_dir()
    candidates.extend(
        [
            resources / "models" / "sensevoice",
            resources / "models" / "SenseVoiceSmall",
            Path.cwd() / "models" / "sensevoice",
            Path.cwd() / "sensevoice",
            Path.cwd() / "models" / "SenseVoiceSmall",
            Path(__file__).resolve().parent.parent / "models" / "sensevoice",
        ]
    )
    return _dedupe_paths(candidates)


def resolve_sensevoice_dir(data_dir: Path | None = None) -> tuple[Path, bool]:
    """Return ``(model_dir, exists)`` for the SenseVoice model.

    When no existing directory is found the returned path is the download
    target: an explicit ``RESKYDIVE_SENSEVOICE_DIR`` if set, otherwise
    ``<data_dir>/models/sensevoice``.
    """
    data = Path(data_dir) if data_dir is not None else _default_data_dir()
    for candidate in sensevoice_candidates(data):
        if _has_sensevoice(candidate):
            return candidate, True
    env_dir = _env_path("RESKYDIVE_SENSEVOICE_DIR") or _env_path("RESKYDIVE_MODEL_DIR")
    target = env_dir if env_dir is not None else data / "models" / "sensevoice"
    return target, False


# ---------------------------------------------------------------------------
# Downloading (SenseVoice)
# ---------------------------------------------------------------------------


def _call_cancel(cancel: Any) -> bool:
    if cancel is None:
        return False
    is_set = getattr(cancel, "is_set", None)
    if callable(is_set):
        return bool(is_set())
    if callable(cancel):
        return bool(cancel())
    return bool(cancel)


def _host_of(url: str) -> str:
    try:
        return urlsplit(url).hostname or "server"
    except Exception:  # noqa: BLE001
        return "server"


def download_file(
    url: str,
    dest: Path,
    *,
    progress: Callable[[int, int], None] | None = None,
    on_progress: Callable[[int, int], None] | None = None,
    cancel: Any = None,
    timeout: float = DOWNLOAD_TIMEOUT_S,
    max_bytes: int = MAX_DOWNLOAD_BYTES,
    retries: int = DOWNLOAD_RETRIES,
    chunk_size: int = DOWNLOAD_CHUNK_BYTES,
    headers: dict[str, str] | None = None,
) -> Path:
    """Download ``url`` to ``dest`` atomically with size guards and retries.

    * Writes to ``<dest>.part`` and renames into place only after the full
      body has been received (``Content-Length`` verified when present).
    * Rejects bodies larger than ``max_bytes``; reports progress via
      ``progress(done, total)``; stops promptly when ``cancel`` is set.
    * Retries transient network errors up to ``retries`` extra times.
    * Error messages never include query strings/credentials.
    """
    dest = Path(dest)
    progress_cb = progress or on_progress
    try:
        dest.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise DownloadError(f"无法创建模型目录 {dest.parent}：{exc}") from exc
    part = dest.with_name(dest.name + ".part")
    attempts = max(1, int(retries) + 1)
    last_error: BaseException | None = None
    for attempt in range(attempts):
        if _call_cancel(cancel):
            raise DownloadCancelled()
        try:
            request = urllib.request.Request(
                url,
                headers={"User-Agent": "Reskydive/1.0", **(headers or {})},
            )
            with urllib.request.urlopen(request, timeout=timeout) as resp:
                total_hdr = resp.headers.get("Content-Length") if resp.headers else None
                try:
                    total = int(total_hdr) if total_hdr else 0
                except (TypeError, ValueError):
                    total = 0
                if total > max_bytes:
                    raise DownloadError(f"模型文件过大（{total} 字节，超过上限 {max_bytes} 字节）：{dest.name}")
                done = 0
                with open(part, "wb") as fh:
                    while True:
                        if _call_cancel(cancel):
                            raise DownloadCancelled()
                        chunk = resp.read(chunk_size)
                        if not chunk:
                            break
                        done += len(chunk)
                        if done > max_bytes:
                            raise DownloadError(f"模型文件过大（超过上限 {max_bytes} 字节）：{dest.name}")
                        fh.write(chunk)
                        if progress_cb is not None:
                            try:
                                progress_cb(done, total)
                            except Exception:  # noqa: BLE001
                                log.debug("download progress callback failed", exc_info=True)
                if total and done != total:
                    raise urllib.error.ContentTooShortError(f"incomplete body ({done}/{total})", None)
            if _call_cancel(cancel):
                raise DownloadCancelled()
            os.replace(part, dest)
            return dest
        except DownloadCancelled:
            _safe_unlink(part)
            raise
        except DownloadError:
            _safe_unlink(part)
            raise
        except Exception as exc:  # noqa: BLE001
            _safe_unlink(part)
            last_error = exc
            non_retryable = False
            if isinstance(exc, urllib.error.HTTPError) and 400 <= int(exc.code) < 500:
                non_retryable = int(exc.code) not in (408, 429)
            log.warning(
                "model download attempt %d/%d failed for %s (%s): %s",
                attempt + 1,
                attempts,
                dest.name,
                _host_of(url),
                type(exc).__name__,
            )
            if non_retryable or attempt == attempts - 1:
                break
            if _call_cancel(cancel):
                raise DownloadCancelled() from None
            time.sleep(min(2.0, 0.4 * (attempt + 1)))
    if last_error is None:
        reason = "unknown error"
    elif isinstance(last_error, urllib.error.HTTPError):
        # Include the HTTP status code (e.g. "HTTP 404") so callers can tell
        # a missing asset apart from a network failure, without exposing
        # query strings or credentials from the URL.
        reason = f"HTTPError HTTP {last_error.code}"
    else:
        reason = type(last_error).__name__
    raise DownloadError(f"下载 {dest.name} 失败（{_host_of(url)}）：{reason}")


def _safe_unlink(path: Path) -> None:
    try:
        if path.exists():
            path.unlink()
    except OSError:
        pass


# ---------------------------------------------------------------------------
# Local recognizer and HTTP client
# ---------------------------------------------------------------------------


class LocalRecognizer:
    """SenseVoice offline recognizer wrapper (sherpa-onnx).

    Exposes ``partial(pcm16)`` and ``final(pcm16)``.  SenseVoice is an
    offline model, so a "partial" is simply a decode of the audio received so
    far; running it on the ASR worker keeps it off the capture and VAD
    threads.
    """

    supports_partial = True

    def __init__(self, model_dir: Path, *, language: str = "", num_threads: int = 2) -> None:
        self._model_dir = Path(model_dir)
        self._language = normalize_language(language)
        self._num_threads = int(num_threads)
        self._recognizer: Any = None

    def load(self) -> None:
        """Create the sherpa-onnx recognizer (raises :class:`AsrError`)."""
        if not _has_sensevoice(self._model_dir):
            raise AsrError(f"SenseVoice 模型文件不完整：{self._model_dir}")
        try:
            import sherpa_onnx
        except Exception as exc:  # noqa: BLE001
            raise AsrError(f"sherpa_onnx 不可用，无法使用本地语音识别（{type(exc).__name__}）") from exc
        model_path = self._model_dir / "model.int8.onnx"
        tokens_path = self._model_dir / "tokens.txt"
        t0 = time.perf_counter()
        try:
            self._recognizer = sherpa_onnx.OfflineRecognizer.from_sense_voice(
                model=str(model_path),
                tokens=str(tokens_path),
                num_threads=self._num_threads,
                use_itn=True,
                language=self._language,
            )
        except Exception as exc:  # noqa: BLE001
            raise AsrError(f"无法加载 SenseVoice 模型：{type(exc).__name__}: {str(exc)[:160]}") from exc
        log.info(
            "SenseVoice loaded in %.0f ms from %s",
            (time.perf_counter() - t0) * 1000.0,
            self._model_dir,
        )

    def _decode(self, pcm16: bytes) -> str:
        recognizer = self._recognizer
        if recognizer is None:
            raise AsrError("本地语音识别模型尚未加载")
        samples = pcm16_to_float_samples(pcm16)
        if samples.size < 320:
            return ""
        try:
            stream = recognizer.create_stream()
            stream.accept_waveform(SAMPLE_RATE, np.ascontiguousarray(samples, dtype=np.float32))
            recognizer.decode_stream(stream)
            raw = getattr(getattr(stream, "result", None), "text", "") or ""
            return clean_asr_text(str(raw))
        except Exception as exc:  # noqa: BLE001
            raise AsrError(f"本地语音识别失败：{type(exc).__name__}: {str(exc)[:160]}") from exc

    def partial(self, pcm16: bytes) -> str:
        """Recognize the utterance prefix received so far."""
        return self._decode(pcm16)

    def final(self, pcm16: bytes) -> str:
        """Recognize the complete utterance."""
        return self._decode(pcm16)

    def close(self) -> None:
        self._recognizer = None


def _extract_transcript(payload: Any) -> str:
    """Extract text from common OpenAI-compatible transcription responses."""
    if isinstance(payload, str):
        return payload
    if not isinstance(payload, dict):
        return ""

    def _text(value: Any) -> str:
        if isinstance(value, str):
            return value
        # Some gateways return numeric payloads; coerce plain ints/floats
        # (but not bools, dicts or lists).
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return str(value)
        return ""

    for key in ("text", "result", "transcript"):
        text = _text(payload.get(key))
        if text:
            return text
    data = payload.get("data")
    if isinstance(data, dict):
        for key in ("text", "result", "transcript"):
            text = _text(data.get(key))
            if text:
                return text
    choices = payload.get("choices")
    if isinstance(choices, list) and choices:
        first = choices[0]
        if isinstance(first, dict):
            message = first.get("message")
            if isinstance(message, dict):
                text = _text(message.get("content"))
                if text:
                    return text
            text = _text(first.get("text"))
            if text:
                return text
    return ""


def _validate_http_endpoint(endpoint: str) -> str:
    value = str(endpoint or "").strip()
    if not value:
        raise AudioConfigError("远程 ASR 模式需要配置 voice.asrEndpoint")
    try:
        parts = urlsplit(value)
    except Exception:  # noqa: BLE001
        raise AudioConfigError("voice.asrEndpoint 配置无效：不是合法 URL") from None
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise AudioConfigError("voice.asrEndpoint 配置无效：需要以 http:// 或 https:// 开头的地址")
    return value


class HttpAsrClient:
    """OpenAI-compatible ``/audio/transcriptions`` client (final-only)."""

    supports_partial = False

    def __init__(
        self,
        endpoint: str,
        *,
        model: str = "",
        api_key: str = "",
        language: str = "",
        timeout_s: float = 60.0,
        connect_timeout_s: float = 10.0,
        transport: Any = None,
    ) -> None:
        endpoint = _validate_http_endpoint(endpoint)
        base = endpoint.rstrip("/")
        self._url = base if base.endswith("/audio/transcriptions") else base + "/audio/transcriptions"
        self._model = str(model or "").strip() or DEFAULT_HTTP_ASR_MODEL
        self._key = str(api_key or "").strip()
        self._language = normalize_language(language)
        self._timeout_s = float(timeout_s)
        self._connect_timeout_s = float(connect_timeout_s)
        self._transport = transport
        self._client: Any = None
        self._closed = False

    @property
    def url(self) -> str:
        return self._url

    def _secrets(self) -> tuple[str, ...]:
        return (self._key,) if self._key else ()

    def _get_client(self) -> Any:
        if self._closed:
            raise AsrError("远程语音识别客户端已关闭")
        if self._client is not None:
            return self._client
        try:
            import httpx
        except Exception as exc:  # noqa: BLE001
            raise AsrError(f"httpx 不可用，无法使用远程语音识别（{type(exc).__name__}）") from exc
        timeout = httpx.Timeout(self._timeout_s, connect=self._connect_timeout_s)
        kwargs: dict[str, Any] = {"timeout": timeout}
        if self._transport is not None:
            kwargs["transport"] = self._transport
        self._client = httpx.Client(**kwargs)
        return self._client

    def final(self, pcm16: bytes) -> str:
        """POST the utterance as WAV and return the cleaned transcript."""
        try:
            import httpx
        except Exception as exc:  # noqa: BLE001
            raise AsrError(f"httpx 不可用，无法使用远程语音识别（{type(exc).__name__}）") from exc
        client = self._get_client()
        data: dict[str, str] = {"model": self._model}
        if self._language:
            data["language"] = self._language
        headers = {"Authorization": f"Bearer {self._key}"} if self._key else {}
        try:
            wav_bytes = pcm16_to_wav(pcm16)
            resp = client.post(
                self._url,
                data=data,
                files={"file": ("speech.wav", wav_bytes, "audio/wav")},
                headers=headers,
            )
            resp.raise_for_status()
        except httpx.HTTPStatusError as exc:
            status = exc.response.status_code if exc.response is not None else 0
            detail = ""
            if exc.response is not None:
                try:
                    body = exc.response.text or ""
                except Exception:  # noqa: BLE001
                    body = ""
                detail = sanitize_error_text(body[:300], secrets=self._secrets(), limit=160).replace("\n", " ")
            hint = "，请检查 voice.asrKey" if status in (401, 403) else ""
            suffix = f"：{detail}" if detail else ""
            raise AsrError(f"远程语音识别失败（HTTP {status}{hint}）{suffix}") from None
        except httpx.RequestError as exc:
            host = _host_of(self._url)
            raise AsrError(f"远程语音识别请求失败（{host}）：{type(exc).__name__}（无法连接服务或超时）") from None
        ctype = (resp.headers.get("content-type") or "").lower()
        try:
            if "json" in ctype:
                payload = resp.json()
                text = _extract_transcript(payload)
            elif ctype.startswith("text/") or not ctype:
                stripped = resp.text.strip()
                if stripped.startswith("{") or stripped.startswith("["):
                    try:
                        payload = resp.json()
                    except ValueError:
                        payload = None
                    text = _extract_transcript(payload) if payload is not None else resp.text
                else:
                    text = resp.text
            else:
                text = _extract_transcript(resp.json()) if "json" in ctype else resp.text
            return clean_asr_text(str(text or ""))
        except ValueError:
            raise AsrError("远程语音识别返回了无法解析的响应") from None
        except Exception as exc:  # noqa: BLE001
            raise AsrError(f"远程语音识别响应解析失败：{type(exc).__name__}") from None

    def close(self) -> None:
        self._closed = True
        client, self._client = self._client, None
        if client is not None:
            try:
                client.close()
            except Exception:  # noqa: BLE001
                pass


# ---------------------------------------------------------------------------
# VAD engines and utterance segmentation
# ---------------------------------------------------------------------------


class SileroVad:
    """Streaming Silero VAD (ONNX, v5/v6 ``state [2, batch, 128]`` format).

    ``process(pcm16)`` accepts arbitrary PCM16 byte chunks and returns one
    boolean per completed 512-sample window.  The bundled model expects the
    previous 64 samples as context concatenated to each 512-sample window
    (576 samples) plus an opaque recurrent ``state``.
    """

    def __init__(
        self,
        model_path: Path,
        *,
        threshold: float = 0.5,
        sample_rate: int = SAMPLE_RATE,
        window_samples: int = VAD_WINDOW_SAMPLES,
    ) -> None:
        self._model_path = Path(model_path)
        self._threshold = float(threshold)
        self._sample_rate = int(sample_rate)
        self._window_samples = int(window_samples)
        self._session: Any = None
        self._state = np.zeros((2, 1, 128), dtype=np.float32)
        self._context = np.zeros(64, dtype=np.float32)
        self._pending = np.zeros(0, dtype=np.float32)

    @property
    def model_path(self) -> Path:
        return self._model_path

    def load(self) -> None:
        """Create the ONNX Runtime session (raises :class:`VadError`)."""
        if not self._model_path.is_file():
            raise VadError(
                f"Silero VAD 模型不存在：{self._model_path}。请确认安装包包含 "
                "resources/models/silero_vad.onnx，或设置 RESKYDIVE_VAD_PATH"
            )
        try:
            import onnxruntime as ort

            options = ort.SessionOptions()
            options.inter_op_num_threads = 1
            options.intra_op_num_threads = 1
            self._session = ort.InferenceSession(
                str(self._model_path),
                providers=["CPUExecutionProvider"],
                sess_options=options,
            )
        except Exception as exc:  # noqa: BLE001
            raise VadError(
                f"无法加载 Silero VAD 模型（{self._model_path}）：{type(exc).__name__}: {str(exc)[:160]}"
            ) from exc
        self.reset()
        log.info("Silero VAD loaded: %s", self._model_path)

    def reset(self) -> None:
        """Reset recurrent state and pending samples."""
        self._state = np.zeros((2, 1, 128), dtype=np.float32)
        self._context = np.zeros(64, dtype=np.float32)
        self._pending = np.zeros(0, dtype=np.float32)

    def _infer(self, chunk: np.ndarray) -> bool:
        session = self._session
        if session is None:
            self.load()
            session = self._session
        x = np.concatenate([self._context, chunk])[None, :].astype(np.float32)
        try:
            out, state = session.run(
                None,
                {
                    "input": x,
                    "state": self._state,
                    "sr": np.array(self._sample_rate, dtype=np.int64),
                },
            )
        except Exception as exc:  # noqa: BLE001
            raise VadError(f"Silero VAD 推理失败：{type(exc).__name__}: {str(exc)[:160]}") from exc
        self._state = np.asarray(state, dtype=np.float32)
        self._context = x[0, -64:].copy()
        prob = float(np.asarray(out).reshape(-1)[0])
        return prob >= self._threshold

    def process(self, pcm16: bytes) -> list[bool]:
        """Feed PCM16 bytes; return speech decisions for completed windows."""
        if not pcm16:
            return []
        samples = pcm16_to_float_samples(pcm16)
        if self._pending.size:
            self._pending = np.concatenate([self._pending, samples])
        else:
            self._pending = samples
        flags: list[bool] = []
        while self._pending.size >= self._window_samples:
            chunk = self._pending[: self._window_samples]
            self._pending = self._pending[self._window_samples :]
            flags.append(self._infer(chunk))
        return flags

    def close(self) -> None:
        self._session = None


class EnergyVad:
    """Adaptive-RMS fallback VAD used if the Silero model fails at runtime."""

    def __init__(
        self,
        *,
        window_samples: int = VAD_WINDOW_SAMPLES,
        min_threshold: float = 0.02,
        noise_multiplier: float = 3.5,
    ) -> None:
        self._window = int(window_samples)
        self._min_threshold = float(min_threshold)
        self._noise_multiplier = float(noise_multiplier)
        self._pending = np.zeros(0, dtype=np.float32)
        self._noise = 0.005

    def reset(self) -> None:
        self._pending = np.zeros(0, dtype=np.float32)
        self._noise = 0.005

    def process(self, pcm16: bytes) -> list[bool]:
        if not pcm16:
            return []
        samples = pcm16_to_float_samples(pcm16)
        self._pending = np.concatenate([self._pending, samples]) if self._pending.size else samples
        flags: list[bool] = []
        while self._pending.size >= self._window:
            chunk = self._pending[: self._window]
            self._pending = self._pending[self._window :]
            rms = float(np.sqrt(np.mean(np.square(chunk), dtype=np.float64)))
            threshold = max(self._min_threshold, self._noise * self._noise_multiplier)
            speech = rms >= threshold
            if not speech:
                self._noise = 0.92 * self._noise + 0.08 * rms
            flags.append(speech)
        return flags

    def close(self) -> None:
        self.reset()


@dataclass(frozen=True)
class UtteranceAction:
    """One lifecycle event produced by :class:`VadSegmenter`."""

    kind: str  # "begin" | "frame" | "partial" | "end"
    utt_id: int
    audio: bytes = b""


class VadSegmenter:
    """Turn per-window VAD decisions into utterance actions.

    Partial scheduling is driven by audio duration (not wall-clock time) so
    it behaves identically for live audio and synthetic test frames.
    """

    def __init__(
        self,
        *,
        window_samples: int = VAD_WINDOW_SAMPLES,
        sample_rate: int = SAMPLE_RATE,
        min_speech_s: float = MIN_SPEECH_S,
        min_silence_s: float = SILENCE_FLUSH_S,
        partial_interval_s: float = PARTIAL_INTERVAL_S,
        min_partial_s: float = MIN_PARTIAL_S,
        lookback_windows: int = LOOKBACK_WINDOWS,
        max_utterance_s: float = MAX_UTTERANCE_S,
    ) -> None:
        self.window_bytes = max(1, int(window_samples) * 2)
        self._sample_rate = int(sample_rate)
        self._min_speech_windows = max(
            1, int(math.ceil(float(min_speech_s) * self._sample_rate / float(window_samples)))
        )
        self._end_silence_windows = max(
            1, int(math.ceil(float(min_silence_s) * self._sample_rate / float(window_samples)))
        )
        self._partial_interval_samples = max(1, int(round(float(partial_interval_s) * self._sample_rate)))
        self._min_partial_samples = max(1, int(round(float(min_partial_s) * self._sample_rate)))
        self._max_bytes = max(self.window_bytes, int(float(max_utterance_s) * self._sample_rate) * 2)
        self._preroll: deque[bytes] = deque(maxlen=max(0, int(lookback_windows)) + 1)
        self._next_utt_id = 0
        self._active = False
        self._utt_id = 0
        self._audio = bytearray()
        self._speech_streak = 0
        self._silence_windows = 0
        self._last_partial_samples = 0

    @property
    def active(self) -> bool:
        return self._active

    @property
    def current_utterance_id(self) -> int | None:
        return self._utt_id if self._active else None

    @property
    def end_silence_windows(self) -> int:
        return self._end_silence_windows

    @property
    def min_speech_windows(self) -> int:
        return self._min_speech_windows

    def reset(self) -> None:
        self._preroll.clear()
        self._active = False
        self._utt_id = 0
        self._audio = bytearray()
        self._speech_streak = 0
        self._silence_windows = 0
        self._last_partial_samples = 0

    def push(self, window: bytes, is_speech: bool) -> list[UtteranceAction]:
        """Feed one 512-sample window and return resulting actions."""
        w = bytes(window)
        if not self._active:
            self._preroll.append(w)
            if is_speech:
                self._speech_streak += 1
            else:
                self._speech_streak = 0
            if self._speech_streak >= self._min_speech_windows:
                self._next_utt_id += 1
                self._utt_id = self._next_utt_id
                self._audio = bytearray(b"".join(self._preroll))
                self._preroll.clear()
                self._active = True
                self._speech_streak = 0
                self._silence_windows = 0
                self._last_partial_samples = 0
                return [UtteranceAction("begin", self._utt_id, bytes(self._audio))]
            return []
        self._audio.extend(w)
        actions: list[UtteranceAction] = [UtteranceAction("frame", self._utt_id, w)]
        if is_speech:
            self._silence_windows = 0
        else:
            self._silence_windows += 1
        should_end = self._silence_windows >= self._end_silence_windows or len(self._audio) >= self._max_bytes
        if not should_end:
            samples = len(self._audio) // 2
            if (
                samples >= self._min_partial_samples
                and (samples - self._last_partial_samples) >= self._partial_interval_samples
            ):
                self._last_partial_samples = samples
                actions.append(UtteranceAction("partial", self._utt_id, bytes(self._audio)))
            return actions
        actions.append(UtteranceAction("end", self._utt_id, bytes(self._audio)))
        self._active = False
        self._audio = bytearray()
        self._silence_windows = 0
        self._speech_streak = 0
        self._last_partial_samples = 0
        self._preroll.clear()
        return actions


# ---------------------------------------------------------------------------
# VoiceService
# ---------------------------------------------------------------------------


class VoiceService:
    """Manage microphone capture, VAD, ASR (local/HTTP/realtime) lifecycle."""

    def __init__(
        self,
        config: ConfigStore,
        *,
        emit: Callable[[dict[str, Any]], None] | None = None,
        on_partial: Callable[[str], None] | None = None,
        on_final: Callable[[str], None] | None = None,
        on_listening: Callable[[bool], None] | None = None,
        on_notice: Callable[[str], None] | None = None,
    ) -> None:
        self._config = config
        self._emit_cb = emit or (lambda event: None)
        self._on_partial = on_partial
        self._on_final = on_final
        self._on_listening = on_listening
        self._on_notice = on_notice

        # Event-loop / lifecycle state.
        self._loop: asyncio.AbstractEventLoop | None = None
        self._task: asyncio.Task | None = None
        self._thread: threading.Thread | None = None
        self._stop_event = threading.Event()
        self._cancel_download = threading.Event()
        # External playback (TTS) gate: while set, capture/VAD/ASR entries
        # discard microphone input instead of treating it as user speech.
        self._external_playback = threading.Event()
        self._external_playback_reason = ""
        self._mute_epoch = 0
        self._generation = 0
        self._running_sig: tuple[Any, ...] | None = None
        self._prepare_lock = threading.Lock()
        self._state_lock = threading.RLock()
        self._partial_lock = threading.Lock()
        self._stream_lock = threading.Lock()

        # Runtime state (read by server.py / tests).
        self._mode = "local"
        self._provider = "local"
        self._enabled = False
        self._asr_ready = False
        self._downloading: dict[str, Any] | None = None
        self._error: str | None = None
        self._voice_cfg: dict[str, Any] = {}
        self._language = ""
        self._capture_error_active = False

        # Pipeline objects.
        self._vad_processor: Any = None
        self._recognizer: Any = None  # LocalRecognizer or HttpAsrClient
        self._http_client: HttpAsrClient | None = None
        self._supports_partial = False
        self._rt_config: Any = None
        self._rt_connection: Any = None
        self._rt_send_tasks: set[asyncio.Task] = set()

        # Threads / queues (per pipeline instance).
        self._capture_thread: threading.Thread | None = None
        self._vad_thread: threading.Thread | None = None
        self._asr_thread: threading.Thread | None = None
        self._frame_queue: queue.Queue = queue.Queue()
        self._asr_queue: queue.Queue = queue.Queue()
        self._pipe_stop = threading.Event()
        self._stream: Any = None

        # Utterance / ASR bookkeeping (single writer per field unless noted).
        self._active_utt_id: int | None = None
        self._partial_busy = False
        self._speaking = False
        self._delivered_final_ids: set[int] = set()
        self._listening_active = False
        self._last_partial_utt: int | None = None
        self._last_partial_emit = ""
        self._last_notice_key = ""
        self._last_notice_at = 0.0

        # Realtime manager state (mutated only on the loop thread).
        self._rt_seq = 0
        self._rt_utt_id: int | None = None
        self._rt_segment_active = False
        self._rt_segment_committed = False
        self._rt_has_fresh_signal = False
        self._rt_awaiting_late = False
        self._rt_last_partial = ""
        self._rt_last_partial_emitted = ""
        self._rt_timer: threading.Timer | None = None
        self._rt_send_buffer = bytearray()
        self._rt_suppress_events = False

        # Tunables / test seams.
        self._partial_interval_s = PARTIAL_INTERVAL_S
        self._min_speech_s = MIN_SPEECH_S
        self._silence_flush_s = SILENCE_FLUSH_S
        self._max_utterance_s = MAX_UTTERANCE_S
        self._realtime_final_timeout = 2.5
        self._capture_retry_delays: tuple[float, ...] = (0.5, 1.0, 2.0, 4.0, 5.0)
        self._frame_queue_maxsize = 256
        self._rt_chunk_bytes = 3 * VAD_WINDOW_SAMPLES * 2  # ~96 ms chunks
        self._stream_factory: Callable[..., Any] | None = None

    # -- config helpers -----------------------------------------------------

    def _read_voice_cfg(self) -> dict[str, Any]:
        try:
            try:
                cfg = self._config.get()
                if isinstance(cfg, dict):
                    voice = cfg.get("voice")
                    if isinstance(voice, dict):
                        return voice
            except TypeError:
                pass
            voice = self._config.get("voice")
            return voice if isinstance(voice, dict) else {}
        except Exception:  # noqa: BLE001
            return {}

    @staticmethod
    def _signature(voice: dict[str, Any]) -> tuple[Any, ...]:
        def _s(key: str) -> str:
            return str(voice.get(key) or "").strip()

        return (
            bool(voice.get("enabled", True)),
            _s("asrMode") or "local",
            _s("language"),
            _s("asrEndpoint"),
            _s("asrModel"),
            _s("asrKey"),
            "realtimeEnabled" in voice,
            bool(voice.get("realtimeEnabled")),
            normalize_realtime_provider(voice.get("realtimeProvider")),
            _s("realtimeEndpoint"),
            _s("realtimeModel"),
            _s("realtimeKey"),
        )

    def enabled_by_config(self) -> bool:
        voice = self._read_voice_cfg()
        if voice_disabled_by_env():
            return False
        return bool(voice.get("enabled", True))

    # -- public state --------------------------------------------------------

    def voice_event(self) -> dict[str, Any]:
        """Return the ``voice`` event payload (frontend-compatible fields)."""
        return {
            "type": "voice",
            "enabled": bool(self._enabled),
            "asrReady": bool(self._asr_ready),
            "mode": self._mode,
            "provider": self._provider,
            "downloading": dict(self._downloading) if self._downloading else None,
            "error": self._error,
        }

    def voice_info(self) -> dict[str, Any]:
        info = self.voice_event()
        info.pop("type", None)
        return info

    @property
    def asr_ready(self) -> bool:
        return self._asr_ready

    @property
    def enabled(self) -> bool:
        return self._enabled

    @property
    def mode(self) -> str:
        return self._mode

    @property
    def provider(self) -> str:
        return self._provider

    @property
    def is_externally_muted(self) -> bool:
        """True while external playback (e.g. TTS) is muting microphone input."""
        return self._external_playback.is_set()

    @property
    def external_playback_reason(self) -> str:
        return self._external_playback_reason

    def set_external_playback(self, active: bool, *, reason: str = "tts") -> None:
        """Pause/resume microphone-driven recognition around external playback.

        Thread-safe: callable from the event loop or any worker thread, before
        the service starts, while it runs, or across reload/stop/start.  The
        capture device is never stopped or restarted; frames are read and
        discarded while muted.  Both transitions bump the mute epoch so the
        VAD/ASR worker threads reset their utterance state and any result
        derived from muted/pre-mute audio is dropped even if already queued.
        """
        active = bool(active)
        reason_text = str(reason or "tts")
        notify_stop = False
        with self._state_lock:
            was_active = self._external_playback.is_set()
            if active == was_active:
                if active:
                    self._external_playback_reason = reason_text
                return
            if active:
                self._external_playback.set()
                self._external_playback_reason = reason_text
                notify_stop = bool(self._listening_active or self._speaking)
            else:
                self._external_playback.clear()
                self._external_playback_reason = ""
            self._mute_epoch += 1
            # Invalidate utterance bookkeeping now so loop callbacks already
            # queued (partials/finals/listening) cannot leak through.
            self._reset_for_external_playback_locked()
            epoch = self._mute_epoch
        if active and notify_stop:
            self._call_soon(self._deliver_listening, self._generation, False, epoch)

    def _playback_blocked(self, epoch: int | None = None) -> bool:
        """True when audio input must be discarded (muted or stale epoch)."""
        if self._external_playback.is_set():
            return True
        return epoch is not None and epoch != self._mute_epoch

    def _reset_for_external_playback_locked(self) -> None:
        """Reset utterance state; caller holds ``_state_lock``."""
        self._speaking = False
        self._active_utt_id = None
        self._listening_active = False
        self._last_partial_utt = None
        self._last_partial_emit = ""
        with self._partial_lock:
            self._partial_busy = False
        self._reset_realtime_state()
        # Realtime server events (late partial/final for a pre-mute segment)
        # stay ignored until a fresh local utterance begins after resume.
        self._rt_suppress_events = True

    # -- thread-safe dispatch ------------------------------------------------

    def _call_soon(self, fn: Callable[..., Any], *args: Any) -> None:
        loop = self._loop
        if loop is None:
            return
        try:
            loop.call_soon_threadsafe(fn, *args)
        except RuntimeError:
            pass

    def _invoke_partial(self, text: str) -> None:
        if self._on_partial is not None:
            try:
                self._on_partial(text)
            except Exception:  # noqa: BLE001
                log.exception("on_partial failed")

    def _invoke_final_text(self, text: str) -> None:
        if self._on_final is not None:
            try:
                self._on_final(text)
            except Exception:  # noqa: BLE001
                log.exception("on_final failed")

    def _invoke_final(self, text: str) -> None:
        """Legacy helper: signal end-of-listening then deliver final text."""
        self._invoke_listening(False)
        self._invoke_final_text(text)

    def _invoke_listening(self, active: bool) -> None:
        if self._on_listening is not None:
            try:
                self._on_listening(active)
            except Exception:  # noqa: BLE001
                log.exception("on_listening failed")

    def _notice(self, text: str) -> None:
        if self._on_notice is not None:
            try:
                self._on_notice(text)
            except Exception:  # noqa: BLE001
                log.exception("on_notice failed")

    def _publish_voice(self, downloading: dict[str, Any] | None = None) -> None:
        """Emit a ``voice`` event.

        ``downloading`` overrides the payload snapshot when the publish is
        deferred to the event loop (progress snapshots must reflect the moment
        they were scheduled, not whatever state exists when the loop runs).
        """
        event = self.voice_event()
        if downloading is not None:
            event["downloading"] = dict(downloading)
        try:
            self._emit_cb(event)
        except Exception:  # noqa: BLE001
            log.exception("failed to emit voice event")

    def _active_secrets(self) -> list[str]:
        secrets: list[str] = []
        for key in ("asrKey", "realtimeKey"):
            value = str(self._voice_cfg.get(key) or "").strip()
            if value and value not in secrets:
                secrets.append(value)
        rt_cfg = self._rt_config
        secrets_fn = getattr(rt_cfg, "secrets", None)
        if callable(secrets_fn):
            try:
                for value in secrets_fn():
                    if value and value not in secrets:
                        secrets.append(str(value))
            except Exception:  # noqa: BLE001
                pass
        for key in ("asrEndpoint", "realtimeEndpoint"):
            value = str(self._voice_cfg.get(key) or "")
            for match in _URL_KEY_RE.finditer(value):
                secret = match.group(1)
                if secret and secret not in secrets:
                    secrets.append(secret)
        return secrets

    def _format_error(self, exc: BaseException) -> str:
        known = (
            AudioConfigError,
            AsrError,
            VadError,
            DownloadError,
            RealtimeConfigError,
            RealtimeHandshakeError,
            RuntimeError,
        )
        if isinstance(exc, known):
            raw = str(exc) or type(exc).__name__
        else:
            raw = f"{type(exc).__name__}: {exc}"
        cleaned = sanitize_error_text(raw, secrets=self._active_secrets(), limit=500)
        return cleaned.replace("\n", " ").strip() or type(exc).__name__

    def _notice_throttled(self, text: str, key: str, min_interval: float = 2.0) -> None:
        now = time.monotonic()
        if key == self._last_notice_key and (now - self._last_notice_at) < min_interval:
            return
        self._last_notice_key = key
        self._last_notice_at = now
        self._notice(text)

    # -- lifecycle -----------------------------------------------------------

    def _service_alive(self) -> bool:
        """True while startup is in flight or the capture pipeline is running.

        The startup task finishes as soon as the pipeline threads are started,
        so task liveness alone is not enough to detect a running service.
        """
        if self._task is not None and not self._task.done():
            return True
        for thread in (self._capture_thread, self._vad_thread, self._asr_thread):
            if thread is not None and thread.is_alive():
                return True
        return False

    async def start(self) -> None:
        """Start (or restart) the voice pipeline according to the config."""
        if self._service_alive():
            return
        self._loop = asyncio.get_running_loop()
        self._generation += 1
        self._stop_event.clear()
        self._cancel_download.clear()
        self._task = asyncio.create_task(self._run(), name="voice-service")

    async def reload(self) -> None:
        """Apply a config change (set_config voice patch)."""
        voice = self._read_voice_cfg()
        sig = self._signature(voice)
        if self._service_alive() and sig == self._running_sig:
            # Only unrelated fields (e.g. appearance) changed: keep the mic.
            self._publish_voice()
            return
        await self.stop()
        await self.start()

    async def stop(self) -> None:
        """Stop capture/ASR, cancel downloads and pending realtime work.

        Idempotent: safe to call repeatedly or when never started.
        """
        self._stop_event.set()
        self._cancel_download.set()
        self._generation += 1
        task, self._task = self._task, None
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            except Exception:  # noqa: BLE001
                log.exception("voice task ended with an error")
        try:
            await asyncio.to_thread(self._stop_pipeline_sync)
        except Exception:  # noqa: BLE001
            log.exception("failed to stop voice pipeline")
        await self._cancel_rt_tasks()
        conn, self._rt_connection = self._rt_connection, None
        if conn is not None:
            try:
                await asyncio.wait_for(conn.stop(), timeout=5.0)
            except asyncio.TimeoutError:
                log.warning("timed out closing realtime ASR connection")
            except Exception as exc:  # noqa: BLE001
                log.warning("failed to close realtime ASR connection: %s", type(exc).__name__)
        self._rt_cancel_timer()
        self._reset_realtime_state()
        self._rt_config = None
        with self._state_lock:
            self._asr_ready = False
            self._downloading = None
            self._enabled = False
            self._error = None
            self._capture_error_active = False
            self._speaking = False
            self._active_utt_id = None
            self._listening_active = False
            self._running_sig = None

    async def shutdown(self) -> None:
        await self.stop()

    def wait_ready(self, timeout: float = 10.0) -> bool:
        """Blocking helper: wait until ASR is ready and capture is alive."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            thread = self._thread
            if self._asr_ready and thread is not None and thread.is_alive():
                return True
            if self._task is not None and self._task.done():
                return False
            time.sleep(0.02)
        thread = self._thread
        return bool(self._asr_ready and thread is not None and thread.is_alive())

    # -- preparation / run ---------------------------------------------------

    async def _run(self) -> None:
        voice = self._read_voice_cfg()
        self._voice_cfg = voice
        gen = self._generation
        self._loop = asyncio.get_running_loop()
        self._running_sig = self._signature(voice)
        self._downloading = None
        if voice_disabled_by_env() or not bool(voice.get("enabled", True)):
            self._enabled = False
            self._asr_ready = False
            self._error = None
            self._mode = _guess_mode(voice)
            self._provider = "local"
            self._publish_voice()
            return
        self._enabled = True
        self._asr_ready = False
        self._error = None
        self._capture_error_active = False
        self._language = str(voice.get("language") or "").strip()
        try:
            mode, provider = resolve_voice_target(voice)
        except AudioConfigError as exc:
            self._mode = _guess_mode(voice)
            self._provider = _guess_provider(voice)
            self._error = self._format_error(exc)
            self._asr_ready = False
            self._downloading = None
            self._publish_voice()
            self._notice(f"语音功能不可用：{self._error}")
            return
        self._mode = mode
        self._provider = provider
        self._publish_voice()
        self._reset_realtime_state()
        try:
            if provider == "local":
                await asyncio.to_thread(self._prepare_local_sync)
            elif provider == "http":
                await asyncio.to_thread(self._prepare_http_sync)
            else:
                await self._prepare_realtime()
        except asyncio.CancelledError:
            raise
        except DownloadCancelled:
            self._downloading = None
            self._asr_ready = False
            if gen == self._generation:
                self._publish_voice()
            return
        except Exception as exc:  # noqa: BLE001
            log.warning("voice pipeline preparation failed: %s", type(exc).__name__)
            self._downloading = None
            self._asr_ready = False
            self._error = self._format_error(exc)
            self._publish_voice()
            self._notice(f"语音功能不可用：{self._error}")
            await self._cleanup_after_failure()
            return
        if gen != self._generation or self._stop_event.is_set():
            await self._cleanup_after_failure()
            return
        self._asr_ready = True
        self._error = None
        self._downloading = None
        self._publish_voice()
        self._start_pipeline()

    async def _cleanup_after_failure(self) -> None:
        conn, self._rt_connection = self._rt_connection, None
        if conn is not None:
            try:
                await conn.stop()
            except Exception:  # noqa: BLE001
                pass
        try:
            await asyncio.to_thread(self._cleanup_prepared_sync)
        except Exception:  # noqa: BLE001
            log.exception("failed to clean up voice resources")

    def _cleanup_prepared_sync(self) -> None:
        with self._prepare_lock:
            rec, self._recognizer = self._recognizer, None
            client, self._http_client = self._http_client, None
            vad, self._vad_processor = self._vad_processor, None
            self._supports_partial = False
            for obj in (rec, client):
                if obj is not None:
                    self._safe_close(obj)
            if vad is not None:
                self._safe_close(vad)

    @staticmethod
    def _safe_close(obj: Any) -> None:
        close = getattr(obj, "close", None)
        if callable(close):
            try:
                close()
            except Exception:  # noqa: BLE001
                pass

    def _data_dir(self) -> Path:
        try:
            data_dir = getattr(self._config, "data_dir", None)
            if data_dir is not None:
                return Path(data_dir)
        except Exception:  # noqa: BLE001
            pass
        return _default_data_dir()

    # -- local (SenseVoice) ---------------------------------------------------

    def _build_vad(self) -> Any:
        """Create and load the VAD engine (test seam)."""
        vad_path = resolve_silero_path()
        if vad_path is None:
            raise VadError(
                "未找到 Silero VAD 模型（resources/models/silero_vad.onnx）。"
                "请确认安装包完整，或设置 RESKYDIVE_VAD_PATH 指向模型文件"
            )
        vad = SileroVad(vad_path)
        vad.load()
        return vad

    def _build_recognizer(self, model_dir: Path) -> Any:
        """Create and load the local recognizer (test seam)."""
        recognizer = LocalRecognizer(model_dir, language=self._language)
        recognizer.load()
        return recognizer

    def _prepare_local_sync(self) -> None:
        """Load VAD + SenseVoice; runs in a worker thread.

        NOTE: sets ``_asr_ready = True`` on success.  The previous
        implementation only set it in the HTTP branch, so local mode never
        started the capture thread (the reported "voice input does nothing"
        bug).
        """
        with self._prepare_lock:
            if self._cancel_download.is_set():
                raise DownloadCancelled()
            vad = self._build_vad()
            try:
                model_dir, exists = resolve_sensevoice_dir(self._data_dir())
                if not exists:
                    self._download_sensevoice(model_dir)
                if self._cancel_download.is_set():
                    raise DownloadCancelled()
                recognizer = self._build_recognizer(model_dir)
            except BaseException:
                self._safe_close(vad)
                raise
            if self._cancel_download.is_set():
                self._safe_close(recognizer)
                self._safe_close(vad)
                raise DownloadCancelled()
            self._vad_processor = vad
            self._recognizer = recognizer
            self._http_client = None
            self._supports_partial = True
            self._asr_ready = True

    def _download_sensevoice(self, model_dir: Path) -> None:
        """Download missing SenseVoice files with progress and cancellation."""
        try:
            model_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise DownloadError(f"无法创建模型目录 {model_dir}：{exc}") from exc
        for fname in SENSEVOICE_FILES:
            if self._cancel_download.is_set():
                raise DownloadCancelled()
            dest = model_dir / fname
            if dest.is_file() and dest.stat().st_size > 0:
                continue
            self._set_downloading(fname, 0.0)
            errors: list[str] = []
            downloaded = False
            for base in SENSEVOICE_HF_BASES:
                if self._cancel_download.is_set():
                    raise DownloadCancelled()
                url = f"{base}/{fname}"
                try:
                    log.info("downloading SenseVoice %s from %s", fname, _host_of(url))
                    download_file(
                        url,
                        dest,
                        progress=lambda done, total, _f=fname: self._set_downloading(
                            _f, (done / total) if total else 0.0
                        ),
                        cancel=self._cancel_download,
                    )
                    downloaded = True
                    break
                except DownloadCancelled:
                    raise
                except Exception as exc:  # noqa: BLE001
                    errors.append(self._format_error(exc))
                    log.warning(
                        "SenseVoice download failed for %s from %s: %s",
                        fname,
                        _host_of(url),
                        type(exc).__name__,
                    )
            if not downloaded or not dest.is_file() or dest.stat().st_size <= 0:
                self._downloading = None
                self._call_soon(self._publish_voice)
                detail = errors[-1] if errors else "未知错误"
                raise DownloadError(f"下载 SenseVoice 模型失败（{fname}）：{detail}")
        self._downloading = None
        self._call_soon(self._publish_voice)

    def _set_downloading(self, fname: str, progress: float) -> None:
        snapshot = {
            "file": fname,
            "progress": round(max(0.0, min(1.0, float(progress))), 3),
        }
        self._downloading = snapshot
        self._call_soon(self._publish_voice, dict(snapshot))

    # -- remote HTTP -----------------------------------------------------------

    def _build_http_client(self, endpoint: str, model: str, key: str) -> Any:
        """Create the HTTP ASR client (test seam)."""
        return HttpAsrClient(
            endpoint,
            model=model,
            api_key=key,
            language=self._language,
        )

    def _prepare_http_sync(self) -> None:
        with self._prepare_lock:
            if self._cancel_download.is_set():
                raise DownloadCancelled()
            endpoint = _validate_http_endpoint(str(self._voice_cfg.get("asrEndpoint") or "").strip())
            model = str(self._voice_cfg.get("asrModel") or "").strip() or DEFAULT_HTTP_ASR_MODEL
            key = str(self._voice_cfg.get("asrKey") or "").strip()
            vad = self._build_vad()
            try:
                client = self._build_http_client(endpoint, model, key)
            except BaseException:
                self._safe_close(vad)
                raise
            if self._cancel_download.is_set():
                self._safe_close(client)
                self._safe_close(vad)
                raise DownloadCancelled()
            self._vad_processor = vad
            self._http_client = client
            self._recognizer = client
            self._supports_partial = False
            self._asr_ready = True

    # -- realtime --------------------------------------------------------------

    def _resolve_realtime(self, voice: dict[str, Any]) -> Any:
        """Resolve realtime config (test seam)."""
        # Per the realtime contract, empty realtimeEndpoint/realtimeModel/
        # realtimeKey fall back to the shared asrEndpoint/asrModel/asrKey
        # fields in every config generation (realtimeEnabled present or not).
        return resolve_realtime_config(voice, allow_shared_fallback=True)

    def _build_realtime_connection(self, cfg: Any) -> Any:
        """Create the realtime connection (test seam)."""
        return RealtimeConnection(
            cfg,
            on_partial=self._rt_on_partial,
            on_final=self._rt_on_final,
            on_state=self._rt_on_state,
            on_error=self._rt_on_error,
        )

    async def _prepare_realtime(self) -> None:
        voice = self._voice_cfg
        gen = self._generation
        cfg = self._resolve_realtime(voice)
        self._rt_config = cfg
        # Realtime providers still rely on the local VAD to segment speech
        # into utterances (begin/end events drive commit and fallback finals).
        vad = await asyncio.to_thread(self._build_vad)
        conn: Any = None
        try:
            conn = self._build_realtime_connection(cfg)
            await conn.start()
        except BaseException:
            self._safe_close(vad)
            if conn is not None:
                try:
                    await conn.stop()
                except Exception:  # noqa: BLE001
                    pass
            raise
        if gen != self._generation or self._stop_event.is_set():
            self._safe_close(vad)
            try:
                await conn.stop()
            except Exception:  # noqa: BLE001
                pass
            raise DownloadCancelled()
        self._vad_processor = vad
        self._rt_connection = conn
        self._asr_ready = True

    # -- pipeline startup / shutdown --------------------------------------------

    def _start_pipeline(self) -> None:
        self._frame_queue = queue.Queue(maxsize=self._frame_queue_maxsize)
        self._asr_queue = queue.Queue()
        self._pipe_stop = threading.Event()
        gen = self._generation
        self._active_utt_id = None
        self._speaking = False
        self._rt_send_buffer = bytearray()
        self._listening_active = False
        self._delivered_final_ids.clear()
        self._last_partial_utt = None
        self._last_partial_emit = ""
        with self._partial_lock:
            self._partial_busy = False
        stop_event = self._pipe_stop
        capture = threading.Thread(
            target=self._capture_loop,
            args=(gen, stop_event),
            name="voice-capture",
            daemon=True,
        )
        vad = threading.Thread(
            target=self._vad_loop,
            args=(gen, stop_event),
            name="voice-vad",
            daemon=True,
        )
        asr = threading.Thread(
            target=self._asr_loop,
            args=(gen, stop_event),
            name="voice-asr",
            daemon=True,
        )
        self._capture_thread = capture
        self._vad_thread = vad
        self._asr_thread = asr
        self._thread = capture
        capture.start()
        vad.start()
        asr.start()

    def _stop_pipeline_sync(self) -> None:
        self._pipe_stop.set()
        with self._stream_lock:
            stream, self._stream = self._stream, None
        if stream is not None:
            self._abort_stream(stream)
        for q in (self._frame_queue, self._asr_queue):
            try:
                q.put_nowait(None)
            except Exception:  # noqa: BLE001
                pass
        for thread, name, timeout in (
            (self._capture_thread, "capture", 2.0),
            (self._vad_thread, "vad", 1.5),
            (self._asr_thread, "asr", 2.0),
        ):
            if thread is not None and thread.is_alive():
                thread.join(timeout)
                if thread.is_alive():
                    log.warning(
                        "voice %s thread did not stop within %.1fs (daemon, results discarded)",
                        name,
                        timeout,
                    )
        self._capture_thread = None
        self._vad_thread = None
        self._asr_thread = None
        self._thread = None
        self._rt_cancel_timer()
        with self._prepare_lock:
            rec, self._recognizer = self._recognizer, None
            client, self._http_client = self._http_client, None
            vad, self._vad_processor = self._vad_processor, None
            self._supports_partial = False
            if rec is not None:
                self._safe_close(rec)
            if client is not None and client is not rec:
                self._safe_close(client)
            if vad is not None:
                self._safe_close(vad)
        self._speaking = False
        self._active_utt_id = None
        self._frame_queue = queue.Queue()
        self._asr_queue = queue.Queue()
        with self._partial_lock:
            self._partial_busy = False
        self._reset_realtime_state()

    def _reset_speaking(self) -> None:
        self._speaking = False
        self._active_utt_id = None
        self._listening_active = False

    # -- capture thread --------------------------------------------------------

    def _open_input_stream(self) -> Any:
        """Open the mono 16 kHz int16 microphone input stream (test seam)."""
        factory = self._stream_factory
        if factory is None:
            try:
                import sounddevice as sd
            except Exception as exc:  # noqa: BLE001
                raise RuntimeError(f"sounddevice 不可用：{type(exc).__name__}: {str(exc)[:120]}") from exc
            factory = sd.InputStream
        return factory(
            samplerate=SAMPLE_RATE,
            channels=1,
            dtype="int16",
            blocksize=FRAME_SAMPLES,
        )

    @staticmethod
    def _abort_stream(stream: Any) -> None:
        try:
            abort = getattr(stream, "abort", None)
            if callable(abort):
                abort()
                return
            stop = getattr(stream, "stop", None)
            if callable(stop):
                stop()
        except Exception:  # noqa: BLE001
            pass

    @staticmethod
    def _close_stream(stream: Any) -> None:
        if stream is None:
            return
        VoiceService._abort_stream(stream)
        try:
            close = getattr(stream, "close", None)
            if callable(close):
                close()
        except Exception:  # noqa: BLE001
            pass

    @staticmethod
    def _frames_to_pcm(data: Any) -> bytes:
        """Normalize a stream.read() result to little-endian PCM16 bytes."""
        if data is None:
            return b""
        if isinstance(data, (bytes, bytearray, memoryview)):
            return bytes(data)
        arr = np.asarray(data)
        if arr.size == 0:
            return b""
        if arr.dtype == np.int16:
            return arr.reshape(-1).astype("<i2", copy=False).tobytes()
        if np.issubdtype(arr.dtype, np.floating):
            flat = np.clip(arr.reshape(-1), -1.0, 1.0).astype(np.float32)
            return (flat * 32767.0).astype("<i2").tobytes()
        return arr.reshape(-1).astype("<i2").tobytes()

    def _capture_loop(self, gen: int, stop_event: threading.Event) -> None:
        attempt = 0
        frame_count = 0
        # Set in this thread as soon as an error notification is queued.  The
        # loop may reopen the device before the event loop has run that
        # notification, so relying only on ``_capture_error_active`` could
        # miss the recovery and leave the service permanently "unavailable".
        error_notified = False
        while not stop_event.is_set() and gen == self._generation:
            stream: Any = None
            try:
                stream = self._open_input_stream()
                with self._stream_lock:
                    self._stream = stream
                start = getattr(stream, "start", None)
                if callable(start):
                    start()
                # The stream is open again: report recovery as soon as the
                # device is usable rather than waiting for the next frame (a
                # silent microphone must not keep the service "unavailable").
                # The recovery callback is queued after the error callback, so
                # FIFO ordering on the event loop applies them in order.
                if error_notified or self._capture_error_active:
                    error_notified = False
                    self._call_soon(self._report_capture_recovered, gen)
                while not stop_event.is_set() and gen == self._generation:
                    data = stream.read(FRAME_SAMPLES)
                    if isinstance(data, tuple):
                        data = data[0] if data else None
                    pcm = self._frames_to_pcm(data)
                    if not pcm:
                        stop_event.wait(0.005)
                        continue
                    attempt = 0
                    frame_count += 1
                    if self._external_playback.is_set():
                        # External playback (e.g. TTS) is active: keep draining
                        # the device but discard frames so the assistant's own
                        # voice can never be captured as user input.
                        continue
                    if frame_count % LEVEL_EVERY_FRAMES == 0:
                        samples = pcm16_to_float_samples(pcm)
                        rms, level = rms_level(samples)
                        self._call_soon(
                            self._emit_audio,
                            round(level, 3),
                            bool(self._speaking),
                            round(rms, 4),
                        )
                    self._enqueue_frame(pcm)
            except Exception as exc:  # noqa: BLE001
                if stop_event.is_set() or gen != self._generation:
                    break
                message = f"麦克风不可用：{type(exc).__name__}: {str(exc)[:140]}"
                error_notified = True
                self._call_soon(self._report_capture_error, gen, message)
                delay = self._capture_retry_delays[min(attempt, len(self._capture_retry_delays) - 1)]
                attempt += 1
                stop_event.wait(delay)
            finally:
                with self._stream_lock:
                    if self._stream is stream:
                        self._stream = None
                self._close_stream(stream)

    def _enqueue_frame(self, pcm: bytes) -> None:
        if self._external_playback.is_set():
            return
        tagged = (self._mute_epoch, pcm)
        q = self._frame_queue
        try:
            q.put_nowait(tagged)
        except queue.Full:
            # Drop the oldest queued frame to bound latency; capture never blocks.
            try:
                q.get_nowait()
            except queue.Empty:
                pass
            try:
                q.put_nowait(tagged)
            except queue.Full:
                pass

    @staticmethod
    def _drain_queue(q: Any) -> None:
        """Drop every queued item; keep a pipeline stop sentinel (``None``)."""
        while True:
            try:
                item = q.get_nowait()
            except queue.Empty:
                return
            except Exception:  # noqa: BLE001
                return
            if item is None:
                try:
                    q.put_nowait(None)
                except Exception:  # noqa: BLE001
                    pass
                return

    def _emit_audio(self, level: float, speaking: bool, rms: float) -> None:
        try:
            self._emit_cb({"type": "audio", "level": level, "speaking": bool(speaking), "rms": rms})
        except Exception:  # noqa: BLE001
            log.debug("audio emit callback failed", exc_info=True)

    def _report_capture_error(self, gen: int, message: str) -> None:
        if gen != self._generation:
            return
        self._capture_error_active = True
        self._asr_ready = False
        self._error = sanitize_error_text(message, secrets=self._active_secrets(), limit=300)
        self._publish_voice()
        self._notice_throttled(f"{self._error}，正在重试…", key="capture-error")

    def _report_capture_recovered(self, gen: int) -> None:
        if gen != self._generation or not self._capture_error_active:
            return
        self._capture_error_active = False
        if self._provider in ACTIVE_REALTIME_PROVIDERS:
            conn = self._rt_connection
            ready = bool(conn is not None and getattr(conn, "ready", True))
            self._asr_ready = ready
            if ready:
                self._error = None
        else:
            self._asr_ready = True
            self._error = None
        self._publish_voice()
        self._notice_throttled("麦克风已恢复", key="capture-recovered")

    # -- VAD thread ------------------------------------------------------------

    def _vad_loop(self, gen: int, stop_event: threading.Event) -> None:
        vad = self._vad_processor
        if vad is None:
            return
        segmenter = VadSegmenter(
            window_samples=VAD_WINDOW_SAMPLES,
            sample_rate=SAMPLE_RATE,
            min_speech_s=self._min_speech_s,
            min_silence_s=self._silence_flush_s,
            partial_interval_s=self._partial_interval_s,
            min_partial_s=self._partial_interval_s,
            lookback_windows=LOOKBACK_WINDOWS,
            max_utterance_s=self._max_utterance_s,
        )
        fallback_used = False
        window_bytes = VAD_WINDOW_SAMPLES * 2
        last_epoch = self._mute_epoch
        while not stop_event.is_set() and gen == self._generation:
            epoch = self._mute_epoch
            if epoch != last_epoch:
                # Mute state changed: drop any partially built utterance and
                # reset VAD/segmenter state before consuming new audio.
                last_epoch = epoch
                segmenter.reset()
                reset = getattr(vad, "reset", None)
                if callable(reset):
                    try:
                        reset()
                    except Exception:  # noqa: BLE001
                        pass
                if self._external_playback.is_set():
                    self._drain_queue(self._frame_queue)
            if self._external_playback.is_set():
                self._drain_queue(self._frame_queue)
                stop_event.wait(0.02)
                continue
            try:
                frame = self._frame_queue.get(timeout=0.1)
            except queue.Empty:
                continue
            frame_epoch: int | None = None
            if isinstance(frame, tuple) and len(frame) == 2 and isinstance(frame[0], int):
                frame_epoch, frame = frame
            if frame is None or gen != self._generation:
                break
            if (
                self._external_playback.is_set()
                or self._mute_epoch != last_epoch
                or (frame_epoch is not None and frame_epoch != self._mute_epoch)
            ):
                # Frame raced with a mute transition or was captured under an
                # old epoch; let the loop head reset before accepting audio.
                continue
            try:
                flags = vad.process(frame)
            except Exception as exc:  # noqa: BLE001
                flags = None
                if not fallback_used:
                    fallback_used = True
                    log.warning("VAD processing failed (%s); degrading to energy VAD", type(exc).__name__)
                    self._call_soon(
                        self._report_notice,
                        gen,
                        f"语音活动检测失败，已降级为能量阈值模式（{type(exc).__name__}）",
                    )
                    try:
                        energy = EnergyVad()
                        energy.reset()
                        vad = energy
                        self._vad_processor = energy
                        flags = vad.process(frame)
                    except Exception:  # noqa: BLE001
                        flags = None
            if not flags:
                continue
            if self._external_playback.is_set() or self._mute_epoch != last_epoch:
                # Mute transitioned while the VAD was running: discard results.
                continue
            for idx, speech in enumerate(flags):
                window = frame[idx * window_bytes : (idx + 1) * window_bytes]
                if not window:
                    break
                if len(window) < window_bytes:
                    window = window + b"\x00" * (window_bytes - len(window))
                for action in segmenter.push(window, bool(speech)):
                    self._dispatch_action(gen, action)

    def _report_notice(self, gen: int, text: str) -> None:
        if gen != self._generation:
            return
        self._notice(text)

    def _dispatch_action(self, gen: int, action: UtteranceAction) -> None:
        if self._external_playback.is_set():
            return
        epoch = self._mute_epoch
        kind = action.kind
        utt = action.utt_id
        audio = action.audio
        is_realtime = self._provider in ACTIVE_REALTIME_PROVIDERS
        if kind == "begin":
            self._speaking = True
            self._call_soon(self._deliver_listening, gen, True, epoch)
            if is_realtime:
                self._rt_send_buffer = bytearray(audio)
                self._rt_flush_send_buffer(gen, force=False, epoch=epoch)
                self._call_soon(self._rt_utterance_begin, gen, epoch)
            else:
                self._active_utt_id = utt
        elif kind == "frame":
            if is_realtime:
                self._rt_send_buffer.extend(audio)
                self._rt_flush_send_buffer(gen, force=False, epoch=epoch)
        elif kind == "partial":
            if not is_realtime and self._supports_partial:
                with self._partial_lock:
                    if not self._partial_busy:
                        self._partial_busy = True
                        self._asr_queue.put(("partial", utt, audio, epoch))
        elif kind == "end":
            self._speaking = False
            self._call_soon(self._deliver_listening, gen, False, epoch)
            if is_realtime:
                self._rt_flush_send_buffer(gen, force=True, epoch=epoch)
                self._call_soon(self._rt_schedule_commit, gen, epoch)
                self._call_soon(self._rt_utterance_end, gen, epoch)
            else:
                if self._active_utt_id == utt:
                    self._active_utt_id = None
                self._asr_queue.put(("final", utt, audio, epoch))

    # -- realtime send plumbing (VAD thread -> loop) ---------------------------

    def _rt_flush_send_buffer(self, gen: int, *, force: bool, epoch: int | None = None) -> None:
        if self._playback_blocked(epoch):
            self._rt_send_buffer = bytearray()
            return
        buf = self._rt_send_buffer
        if not buf:
            return
        if not force and len(buf) < self._rt_chunk_bytes:
            return
        data = bytes(buf)
        buf.clear()
        self._call_soon(self._rt_schedule_audio, gen, data, epoch)

    def _rt_schedule_audio(self, gen: int, data: bytes, epoch: int | None = None) -> None:
        if gen != self._generation or self._playback_blocked(epoch):
            return
        conn = self._rt_connection
        if conn is None or not data:
            return
        self._spawn_rt_task(conn.send_audio(data))

    def _rt_schedule_commit(self, gen: int, epoch: int | None = None) -> None:
        if gen != self._generation or self._playback_blocked(epoch):
            return
        conn = self._rt_connection
        if conn is None:
            return
        self._spawn_rt_task(conn.commit())

    def _spawn_rt_task(self, coro: Any) -> asyncio.Task | None:
        try:
            task = asyncio.ensure_future(coro)
        except Exception:  # noqa: BLE001
            log.warning("failed to schedule realtime send task")
            return None
        self._rt_send_tasks.add(task)
        task.add_done_callback(self._rt_task_done)
        return task

    def _rt_task_done(self, task: asyncio.Task) -> None:
        self._rt_send_tasks.discard(task)
        if task.cancelled():
            return
        try:
            exc = task.exception()
        except asyncio.CancelledError:
            return
        if exc is not None:
            log.warning("realtime send failed: %s", self._format_error(exc))

    async def _cancel_rt_tasks(self) -> None:
        tasks = [t for t in list(self._rt_send_tasks) if not t.done()]
        for task in tasks:
            task.cancel()
        if tasks:
            try:
                await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), timeout=2.0)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                pass
        self._rt_send_tasks.clear()

    # -- realtime callbacks (any thread -> loop) -------------------------------

    def _rt_on_partial(self, text: str) -> None:
        self._call_soon(self._handle_rt_partial, self._generation, str(text), self._mute_epoch)

    def _rt_on_final(self, text: str) -> None:
        # Events arriving while muted carry the post-mute epoch but are still
        # discarded by _rt_suppress_events until a fresh utterance begins.
        self._call_soon(self._handle_rt_final, self._generation, str(text), self._mute_epoch)

    def _rt_on_state(self, ready: bool, error: str | None) -> None:
        self._call_soon(self._handle_rt_state, self._generation, bool(ready), error)

    def _rt_on_error(self, message: str) -> None:
        self._call_soon(self._report_notice, self._generation, str(message))

    def _handle_rt_state(self, gen: int, ready: bool, error: str | None) -> None:
        if gen != self._generation:
            return
        self._asr_ready = bool(ready) and not self._capture_error_active
        if error:
            self._error = sanitize_error_text(str(error), secrets=self._active_secrets(), limit=400)
        elif ready and not self._capture_error_active:
            self._error = None
        self._publish_voice()

    # -- realtime utterance state machine (loop thread) ------------------------

    def _rt_next_utt_id(self) -> int:
        self._rt_seq += 1
        return 1_000_000 + self._rt_seq

    def _rt_alloc_utt(self) -> int:
        self._rt_utt_id = self._rt_next_utt_id()
        self._rt_last_partial = ""
        self._rt_last_partial_emitted = ""
        return self._rt_utt_id

    def _rt_cancel_timer(self) -> None:
        timer, self._rt_timer = self._rt_timer, None
        if timer is not None:
            try:
                timer.cancel()
            except Exception:  # noqa: BLE001
                pass

    def _reset_realtime_state(self) -> None:
        self._rt_cancel_timer()
        self._rt_utt_id = None
        self._rt_segment_active = False
        self._rt_segment_committed = False
        self._rt_has_fresh_signal = False
        self._rt_awaiting_late = False
        self._rt_last_partial = ""
        self._rt_last_partial_emitted = ""
        self._rt_send_buffer = bytearray()
        self._rt_suppress_events = False

    def _rt_utterance_begin(self, gen: int, epoch: int | None = None) -> None:
        if gen != self._generation:
            return
        if self._playback_blocked(epoch):
            self._rt_suppress_events = True
            return
        self._rt_suppress_events = False
        self._rt_segment_active = True
        self._rt_segment_committed = False
        if self._rt_utt_id is not None:
            # Previous utterance still awaited a server final: close it now
            # with the latest partial text so finals stay ordered per segment.
            prev = self._rt_utt_id
            self._rt_cancel_timer()
            self._rt_utt_id = None
            self._rt_awaiting_late = True
            self._deliver_rt_final(prev, self._rt_last_partial, self._mute_epoch)
        else:
            self._rt_awaiting_late = False
        self._rt_alloc_utt()
        self._rt_has_fresh_signal = True

    def _rt_utterance_end(self, gen: int, epoch: int | None = None) -> None:
        if gen != self._generation or self._playback_blocked(epoch):
            return
        self._rt_segment_active = False
        self._rt_segment_committed = True
        if self._rt_utt_id is None:
            return
        self._rt_cancel_timer()
        utt_id = self._rt_utt_id
        timer = threading.Timer(
            self._realtime_final_timeout,
            self._rt_timer_fired,
            args=(gen, utt_id, self._mute_epoch),
        )
        timer.daemon = True
        self._rt_timer = timer
        timer.start()

    def _rt_timer_fired(self, gen: int, utt_id: int, epoch: int | None = None) -> None:
        self._call_soon(self._handle_rt_fallback, gen, utt_id, epoch)

    def _handle_rt_fallback(self, gen: int, utt_id: int, epoch: int | None = None) -> None:
        if gen != self._generation or self._playback_blocked(epoch):
            return
        if self._rt_suppress_events:
            return
        if self._rt_utt_id != utt_id:
            return
        self._rt_timer = None
        self._rt_utt_id = None
        self._rt_awaiting_late = True
        self._rt_has_fresh_signal = False
        self._deliver_rt_final(utt_id, self._rt_last_partial, epoch)

    def _handle_rt_partial(self, gen: int, text: str, epoch: int | None = None) -> None:
        if gen != self._generation or self._playback_blocked(epoch):
            return
        if self._rt_suppress_events:
            # No fresh local utterance since TTS resumed: this is a late event
            # for a pre-mute (or muted) segment and must not reach the Agent.
            return
        cleaned = clean_asr_text(text)
        if not cleaned:
            return
        if self._rt_awaiting_late and not self._rt_segment_active:
            # Late partial from an utterance whose final fallback already ran.
            return
        if self._rt_utt_id is None:
            self._rt_alloc_utt()
        self._rt_has_fresh_signal = True
        if cleaned != self._rt_last_partial_emitted:
            self._rt_last_partial = cleaned
            self._rt_last_partial_emitted = cleaned
            self._invoke_partial(cleaned)

    def _handle_rt_final(self, gen: int, text: str, epoch: int | None = None) -> None:
        if gen != self._generation or self._playback_blocked(epoch):
            return
        if self._rt_suppress_events:
            return
        cleaned = clean_asr_text(text)
        if self._rt_utt_id is None:
            if self._rt_awaiting_late and not self._rt_segment_active:
                # Late final for an utterance already finalized by the timer
                # fallback. Keep `_rt_awaiting_late` set so any further late
                # partials are also ignored until the next segment begins.
                return
            if not self._rt_has_fresh_signal:
                # Duplicate final for an utterance that was already delivered.
                return
            self._rt_alloc_utt()
        utt_id = self._rt_utt_id
        self._rt_cancel_timer()
        self._rt_utt_id = None
        self._rt_awaiting_late = False
        self._rt_has_fresh_signal = False
        self._rt_last_partial = cleaned
        self._deliver_rt_final(utt_id, cleaned, epoch)

    def _deliver_rt_final(self, utt_id: int, text: str, epoch: int | None = None) -> None:
        if utt_id in self._delivered_final_ids:
            return
        if self._playback_blocked(epoch):
            return
        self._delivered_final_ids.add(utt_id)
        if len(self._delivered_final_ids) > 128:
            self._delivered_final_ids = set(sorted(self._delivered_final_ids)[-64:])
        self._clear_transient_error(None, epoch)
        self._invoke_final_text(clean_asr_text(text))

    def _clear_transient_error(self, gen: int | None = None, epoch: int | None = None) -> None:
        """Clear a previous ASR error after a successful final delivery."""
        if gen is not None and gen != self._generation:
            return
        if self._playback_blocked(epoch):
            return
        if self._error is not None and not self._capture_error_active:
            self._error = None
            self._publish_voice()

    # -- ASR worker thread -----------------------------------------------------

    def _asr_loop(self, gen: int, stop_event: threading.Event) -> None:
        while not stop_event.is_set() and gen == self._generation:
            try:
                job = self._asr_queue.get(timeout=0.1)
            except queue.Empty:
                continue
            if job is None:
                break
            if gen != self._generation or stop_event.is_set():
                if job[0] == "partial":
                    self._clear_partial_busy(gen)
                continue
            kind = job[0]
            utt_id = job[1]
            audio = job[2]
            job_epoch = job[3] if len(job) > 3 else None
            if self._playback_blocked(job_epoch):
                # Job belongs to audio captured before a TTS mute transition
                # (or arrived while muted): discard it without recognizing.
                if kind == "partial":
                    self._clear_partial_busy(gen)
                continue
            recognizer = self._recognizer
            if kind == "partial":
                text = ""
                if recognizer is not None:
                    try:
                        text = recognizer.partial(audio)
                    except Exception as exc:  # noqa: BLE001
                        log.warning("partial ASR failed: %s", self._format_error(exc))
                        text = ""
                self._clear_partial_busy(gen)
                if (
                    text
                    and gen == self._generation
                    and not stop_event.is_set()
                    and not self._playback_blocked(job_epoch)
                ):
                    self._call_soon(self._deliver_partial, gen, utt_id, str(text), job_epoch)
            else:
                text = ""
                error_text: str | None = None
                if recognizer is None:
                    error_text = "语音识别器不可用"
                else:
                    try:
                        text = recognizer.final(audio)
                    except Exception as exc:  # noqa: BLE001
                        error_text = str(exc) if isinstance(exc, AsrError) else f"{type(exc).__name__}: {exc}"
                if gen != self._generation or stop_event.is_set() or self._playback_blocked(job_epoch):
                    continue
                if error_text is not None:
                    self._call_soon(self._report_asr_error, gen, error_text, job_epoch)
                    text = ""
                else:
                    self._call_soon(self._clear_transient_error, gen, job_epoch)
                self._call_soon(self._deliver_final, gen, utt_id, str(text or ""), job_epoch)

    def _clear_partial_busy(self, gen: int) -> None:
        if gen != self._generation:
            return
        with self._partial_lock:
            self._partial_busy = False

    def _report_asr_error(self, gen: int, message: str, epoch: int | None = None) -> None:
        if gen != self._generation or self._playback_blocked(epoch):
            return
        cleaned = sanitize_error_text(message, secrets=self._active_secrets(), limit=400).replace("\n", " ").strip()
        self._error = cleaned or "语音识别失败"
        self._publish_voice()
        self._notice_throttled(f"语音识别失败：{self._error}", key="asr-error")

    # -- result delivery (loop thread) ------------------------------------------

    def _deliver_listening(self, gen: int, active: bool, epoch: int | None = None) -> None:
        if gen != self._generation:
            return
        if epoch is not None and epoch != self._mute_epoch:
            return
        if active and self._external_playback.is_set():
            return
        self._listening_active = bool(active)
        self._invoke_listening(bool(active))

    def _deliver_partial(self, gen: int, utt_id: int, text: str, epoch: int | None = None) -> None:
        if gen != self._generation or self._playback_blocked(epoch):
            return
        # Suppress partials for an utterance that has been superseded by a newer
        # one. When no utterance is active (the utterance just ended and its
        # final is still queued ahead of this partial in the FIFO ASR worker),
        # the partial still belongs to the utterance that just ended and is
        # delivered before that final.
        if self._active_utt_id is not None and self._active_utt_id != utt_id:
            return
        cleaned = clean_asr_text(text)
        if not cleaned:
            return
        if self._last_partial_utt == utt_id and self._last_partial_emit == cleaned:
            return
        self._last_partial_utt = utt_id
        self._last_partial_emit = cleaned
        self._invoke_partial(cleaned)

    def _deliver_final(self, gen: int, utt_id: int, text: str, epoch: int | None = None) -> None:
        if gen != self._generation or self._playback_blocked(epoch):
            return
        if utt_id in self._delivered_final_ids:
            return
        self._delivered_final_ids.add(utt_id)
        if len(self._delivered_final_ids) > 128:
            self._delivered_final_ids = set(sorted(self._delivered_final_ids)[-64:])
        if self._active_utt_id == utt_id:
            self._active_utt_id = None
        self._last_partial_utt = None
        self._last_partial_emit = ""
        self._invoke_final_text(clean_asr_text(text))
