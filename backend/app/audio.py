"""Reskydive audio pipeline.

Microphone capture (sounddevice, 16 kHz mono, 30 ms frames) -> Silero VAD
(sherpa-onnx, bundled ``resources/models/silero_vad.onnx``) -> speech
utterances -> local SenseVoice-Small int8 (sherpa-onnx) or remote
OpenAI-compatible ``/audio/transcriptions`` endpoint.

Design notes
------------
* Audio work runs in one dedicated capture thread (blocking ``stream.read``),
  so the asyncio event loop is never blocked by ALSA/PortAudio or SenseVoice.
* Results are marshalled back onto the loop with ``call_soon_threadsafe`` and
  dispatched through plain callbacks (set by :class:`app.server.Server`):
  ``emit(event)``, ``on_partial(text)``, ``on_final(text)``,
  ``on_listening(active)`` and ``on_notice(text)``.
* Every failure path is non-fatal: :class:`VoiceService` reports a ``voice``
  event with ``error`` (and at most a ``notice``) and leaves the text/desktop
  pipeline fully functional.
* ``voice.enabled=false`` or ``RESKYDIVE_DISABLE_VOICE=1`` means the
  microphone is never opened and no ``audio`` events are emitted.
"""

from __future__ import annotations

import asyncio
import io
import logging
import math
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.request
import wave
from pathlib import Path
from typing import Any, Callable

import numpy as np

from .config import ConfigStore

log = logging.getLogger("reskydive.audio")

SAMPLE_RATE = 16000
FRAME_SAMPLES = 480  # 30 ms
LEVEL_EVERY_FRAMES = 2  # 480 * 2 / 16000 = 60 ms -> ~15 Hz audio events
PARTIAL_INTERVAL_S = 0.35
MAX_UTTERANCE_S = 15.0
MIN_PARTIAL_S = 0.25
SILENCE_FLUSH_S = 0.9

SENSEVOICE_FILES = ("model.int8.onnx", "tokens.txt")
SENSEVOICE_HF_BASES = (
    "https://hf-mirror.com/csukuangfj/sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17/resolve/main",
    "https://huggingface.co/csukuangfj/sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17/resolve/main",
)
VOICE_LANGUAGES = ("", "auto", "zh", "en", "ja", "ko", "yue")
_TAG_RE = re.compile(r"<\|[^|]*\|>")


# ---------------------------------------------------------------------------
# Pure helpers (unit-testable, no audio devices / models involved)
# ---------------------------------------------------------------------------


def _env_true(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in ("1", "true", "yes", "on")


def voice_disabled_by_env() -> bool:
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
    arr = np.clip(np.asarray(samples, dtype=np.float32).reshape(-1), -1.0, 1.0)
    return (arr * 32767.0).astype(np.int16).tobytes()


def samples_to_wav(samples: np.ndarray, rate: int = SAMPLE_RATE) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(float_samples_to_pcm16(samples))
    return buf.getvalue()


def clean_asr_text(text: str) -> str:
    """Strip SenseVoice metadata tags (``<|zh|><|NEUTRAL|>...``) and whitespace."""
    if not text:
        return ""
    cleaned = _TAG_RE.sub("", str(text))
    return " ".join(cleaned.split()).strip()


def normalize_language(language: str) -> str:
    """Map config language to the SenseVoice ``language`` parameter.

    ``""``/``"auto"`` mean automatic detection (passed as ``""``).
    """
    lang = str(language or "").strip().lower()
    if lang in ("", "auto"):
        return ""
    return lang


def _bundled_resources_dir() -> Path:
    """Directory that holds the bundled ``resources`` folder at runtime."""
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        cand = Path(meipass) / "resources"
        if cand.is_dir():
            return cand
    here = Path(__file__).resolve()
    # backend/app/audio.py -> backend/resources ; frozen one-dir: <exe>/_internal/resources
    for base in (here.parent.parent, Path(sys.executable).resolve().parent, Path.cwd()):
        for prefix in ("", "_internal"):
            cand = base / prefix / "resources" if prefix else base / "resources"
            if cand.is_dir():
                return cand
    return here.parent.parent / "resources"


def resolve_silero_path() -> Path | None:
    """Locate ``silero_vad.onnx`` (env -> bundled -> data dir -> dev checkout)."""
    env_path = os.environ.get("RESKYDIVE_SILERO_PATH", "").strip()
    candidates: list[Path] = []
    if env_path:
        candidates.append(Path(env_path).expanduser())
    candidates.extend(
        [
            _bundled_resources_dir() / "models" / "silero_vad.onnx",
            Path(__file__).resolve().parent.parent / "resources" / "models" / "silero_vad.onnx",
            Path.cwd() / "resources" / "models" / "silero_vad.onnx",
            Path.cwd() / "models" / "silero_vad.onnx",
            _default_data_dir() / "models" / "silero_vad.onnx",
            Path("D:/MiniSkydive-Windows/models/silero_vad.onnx"),
        ]
    )
    for cand in candidates:
        try:
            if cand.is_file():
                return cand
        except OSError:
            continue
    return None


def _default_data_dir() -> Path:
    env = os.environ.get("RESKYDIVE_DATA_DIR", "").strip()
    if env:
        return Path(env).expanduser()
    local = os.environ.get("LOCALAPPDATA")
    base = Path(local) if local else (Path.home() / "AppData" / "Local")
    return base / "Reskydive"


def _has_sensevoice(directory: Path) -> bool:
    try:
        return all(
            (directory / name).is_file() and (directory / name).stat().st_size > 0
            for name in SENSEVOICE_FILES
        )
    except OSError:
        return False


def sensevoice_candidates(data_dir: Path | None = None) -> list[Path]:
    """Lookup order from docs: env -> bundled -> MiniSkydive models -> download dir."""
    candidates: list[Path] = []
    env_dir = os.environ.get("RESKYDIVE_SENSEVOICE_DIR", "").strip()
    if env_dir:
        candidates.append(Path(env_dir).expanduser())
    candidates.append(_bundled_resources_dir() / "models" / "sensevoice")

    local_appdata = os.environ.get("LOCALAPPDATA")
    if local_appdata:
        ms = Path(local_appdata) / "MiniSkydive" / "models"
        candidates.append(ms)
        candidates.append(ms / "sensevoice")
    candidates.append(Path("D:/MiniSkydive-Windows/models/sensevoice"))
    base = data_dir if data_dir is not None else _default_data_dir()
    candidates.append(Path(base) / "models" / "sensevoice")
    return candidates


def resolve_sensevoice_dir(data_dir: Path | None = None) -> tuple[Path, bool]:
    """Return ``(directory, exists)`` where ``directory`` is the first hit or
    the download target (``%LOCALAPPDATA%\\Reskydive\\models\\sensevoice``)."""
    candidates = sensevoice_candidates(data_dir)
    for cand in candidates:
        if _has_sensevoice(cand):
            return cand, True
    return candidates[-1], False


class DownloadCancelled(Exception):
    pass


def download_file(
    url: str,
    dest: Path,
    *,
    on_progress: Callable[[int, int], None] | None = None,
    cancel: threading.Event | None = None,
    timeout: float = 30.0,
    chunk_size: int = 256 * 1024,
) -> None:
    """Download ``url`` to ``dest`` atomically through a ``.part`` file."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_name(dest.name + ".part")
    req = urllib.request.Request(url, headers={"User-Agent": "Reskydive/0.2"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp, open(part, "wb") as out:
            try:
                total = int(resp.headers.get("Content-Length") or 0)
            except (TypeError, ValueError):
                total = 0
            done = 0
            last_emit = 0.0
            while True:
                if cancel is not None and cancel.is_set():
                    raise DownloadCancelled()
                chunk = resp.read(chunk_size)
                if not chunk:
                    break
                out.write(chunk)
                done += len(chunk)
                now = time.monotonic()
                if on_progress is not None and (now - last_emit >= 0.4 or (total and done >= total)):
                    last_emit = now
                    on_progress(done, total)
            if on_progress is not None:
                on_progress(done, total)
        os.replace(part, dest)
    except BaseException:
        try:
            if part.exists():
                part.unlink()
        except OSError:
            pass
        raise


# ---------------------------------------------------------------------------
# Voice service
# ---------------------------------------------------------------------------


class VoiceService:
    """Manage the microphone capture lifecycle and speech recognition."""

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

        self._loop: asyncio.AbstractEventLoop | None = None
        self._task: asyncio.Task | None = None
        self._thread: threading.Thread | None = None
        self._stop_event = threading.Event()
        self._cancel_download = threading.Event()
        self._http_tasks: set[asyncio.Task] = set()

        # Runtime state -----------------------------------------------------
        self._mode = "local"
        self._enabled = False
        self._asr_ready = False
        self._downloading: dict[str, Any] | None = None
        self._error: str | None = None
        self._running_sig: tuple[Any, ...] | None = None
        self._voice_cfg: dict[str, Any] = {}
        self._language = ""
        self._recognizer: Any = None
        self._vad: Any = None
        self._speaking = False
        self._utterance: list[np.ndarray] = []
        self._utterance_len = 0
        self._last_partial_len = 0
        self._silence_since: float | None = None

    # -- config helpers ------------------------------------------------------

    def _read_voice_cfg(self) -> dict[str, Any]:
        try:
            cfg = self._config.get()
            voice = cfg.get("voice") or {}
            return voice if isinstance(voice, dict) else {}
        except Exception:
            return {}

    @staticmethod
    def _signature(voice: dict[str, Any]) -> tuple[Any, ...]:
        return (
            bool(voice.get("enabled", True)),
            str(voice.get("asrMode") or "local"),
            str(voice.get("language") or ""),
            str(voice.get("asrEndpoint") or ""),
            str(voice.get("asrModel") or ""),
            str(voice.get("asrKey") or ""),
        )

    def enabled_by_config(self) -> bool:
        voice = self._read_voice_cfg()
        if voice_disabled_by_env():
            return False
        return bool(voice.get("enabled", True))

    # -- public state --------------------------------------------------------

    def voice_event(self) -> dict[str, Any]:
        return {
            "type": "voice",
            "enabled": bool(self._enabled),
            "asrReady": bool(self._asr_ready),
            "mode": self._mode,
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
            except Exception:
                log.exception("on_partial failed")

    def _invoke_final(self, text: str) -> None:
        if self._on_listening is not None:
            try:
                self._on_listening(False)
            except Exception:
                log.exception("on_listening failed")
        if self._on_final is not None:
            try:
                self._on_final(text)
            except Exception:
                log.exception("on_final failed")

    def _invoke_listening(self, active: bool) -> None:
        if self._on_listening is not None:
            try:
                self._on_listening(active)
            except Exception:
                log.exception("on_listening failed")

    def _notice(self, text: str) -> None:
        if self._on_notice is not None:
            try:
                self._on_notice(text)
            except Exception:
                log.exception("on_notice failed")

    def _publish_voice(self) -> None:
        try:
            self._emit_cb(self.voice_event())
        except Exception:
            log.exception("failed to emit voice event")

    # -- lifecycle -----------------------------------------------------------

    async def start(self) -> None:
        """Start (or restart) the voice pipeline according to the config."""
        if self._task is not None and not self._task.done():
            return
        self._loop = asyncio.get_running_loop()
        self._stop_event.clear()
        self._cancel_download.clear()
        self._task = asyncio.create_task(self._run(), name="voice-service")

    async def reload(self) -> None:
        """Apply a config change (set_config voice patch)."""
        voice = self._read_voice_cfg()
        sig = self._signature(voice)
        running = self._task is not None and not self._task.done()
        if running and sig == self._running_sig:
            # Only e.g. appearance changed: publish fresh state but keep the mic.
            self._publish_voice()
            return
        await self.stop()
        await self.start()

    async def stop(self) -> None:
        """Stop capture, cancel downloads / pending HTTP finals."""
        self._stop_event.set()
        self._cancel_download.set()
        task, self._task = self._task, None
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            except Exception:
                log.exception("voice task ended with an error")
        for http_task in list(self._http_tasks):
            if not http_task.done():
                http_task.cancel()
        if self._http_tasks:
            await asyncio.gather(*self._http_tasks, return_exceptions=True)
            self._http_tasks.clear()
        thread, self._thread = self._thread, None
        if thread is not None and thread.is_alive():
            try:
                await asyncio.to_thread(thread.join, 2.0)
            except Exception:
                pass
        self._speaking = False
        self._utterance = []
        self._utterance_len = 0
        self._last_partial_len = 0
        self._silence_since = None
        self._asr_ready = False
        self._downloading = None
        self._enabled = False
        self._running_sig = None
        self._recognizer = None
        self._vad = None

    async def shutdown(self) -> None:
        await self.stop()

    def wait_ready(self, timeout: float = 10.0) -> bool:
        """Blocking test helper: wait until the capture thread is running."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            thread = self._thread
            if self._asr_ready and thread is not None and thread.is_alive():
                return True
            if self._task is not None and self._task.done():
                return False
            time.sleep(0.02)
        return False

    # -- preparation (runs in a worker thread) -------------------------------

    async def _run(self) -> None:
        voice = self._read_voice_cfg()
        self._voice_cfg = voice
        self._mode = str(voice.get("asrMode") or "local").strip().lower() or "local"
        self._language = str(voice.get("language") or "").strip()
        self._running_sig = self._signature(voice)
        self._error = None
        self._downloading = None
        self._asr_ready = False

        if voice_disabled_by_env() or not bool(voice.get("enabled", True)):
            self._enabled = False
            self._publish_voice()
            return

        self._enabled = True
        self._publish_voice()
        try:
            if self._mode == "http":
                await asyncio.to_thread(self._prepare_http_sync)
            else:
                self._mode = "local"
                await asyncio.to_thread(self._prepare_local_sync)
        except asyncio.CancelledError:
            raise
        except DownloadCancelled:
            log.info("SenseVoice download cancelled")
        except Exception as exc:  # noqa: BLE001
            log.exception("voice pipeline preparation failed")
            self._error = f"{type(exc).__name__}: {exc}"
            self._asr_ready = False
            self._downloading = None
            self._enabled = False
            self._publish_voice()
            self._notice(f"语音功能不可用：{self._error}")
            return

        self._publish_voice()
        if self._asr_ready and not self._stop_event.is_set():
            self._start_capture_thread()

    # -- local (SenseVoice) ---------------------------------------------------

    def _prepare_local_sync(self) -> None:
        vad_path = resolve_silero_path()
        if vad_path is None:
            raise FileNotFoundError("找不到 silero_vad.onnx，请设置 RESKYDIVE_SILERO_PATH")
        model_dir, exists = resolve_sensevoice_dir(self._data_dir())
        if not exists:
            self._download_sensevoice(model_dir)
        self._load_vad(vad_path)
        self._load_recognizer(model_dir)

    def _data_dir(self) -> Path:
        try:
            return Path(self._config.data_dir)
        except Exception:
            return _default_data_dir()

    def _download_sensevoice(self, model_dir: Path) -> None:
        try:
            model_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise OSError(f"无法创建模型目录 {model_dir}: {exc}") from exc
        for fname in SENSEVOICE_FILES:
            if self._cancel_download.is_set():
                raise DownloadCancelled()
            dest = model_dir / fname
            if dest.is_file() and dest.stat().st_size > 0:
                continue
            self._set_downloading(fname, 0.0)
            last_err: Exception | None = None
            for base in SENSEVOICE_HF_BASES:
                url = f"{base}/{fname}"
                try:
                    log.info("downloading SenseVoice %s -> %s", fname, dest)
                    download_file(
                        url,
                        dest,
                        on_progress=lambda done, total, _f=fname: self._set_downloading(
                            _f, (done / total) if total else 0.0
                        ),
                        cancel=self._cancel_download,
                    )
                    last_err = None
                    break
                except DownloadCancelled:
                    raise
                except Exception as exc:  # noqa: BLE001
                    last_err = exc
                    log.warning("SenseVoice download failed from %s: %s", url, exc)
            if last_err is not None:
                raise RuntimeError(f"下载 SenseVoice 模型失败（{fname}）：{last_err}")
        self._downloading = None
        self._call_soon(self._publish_voice)

    def _set_downloading(self, fname: str, progress: float) -> None:
        self._downloading = {"file": fname, "progress": round(max(0.0, min(1.0, progress)), 3)}
        self._call_soon(self._publish_voice)

    def _load_vad(self, vad_path: Path) -> None:
        import sherpa_onnx

        cfg = sherpa_onnx.SileroVadModelConfig(
            model=str(vad_path),
            threshold=0.5,
            min_silence_duration=0.35,
            min_speech_duration=0.15,
            window_size=512,
            max_speech_duration=MAX_UTTERANCE_S,
        )
        vad_cfg = sherpa_onnx.VadModelConfig(
            silero_vad=cfg,
            sample_rate=SAMPLE_RATE,
            num_threads=1,
            provider="cpu",
            debug=False,
        )
        self._vad = sherpa_onnx.VoiceActivityDetector(vad_cfg, buffer_size_in_seconds=30)
        log.info("Silero VAD loaded: %s", vad_path)

    def _load_recognizer(self, model_dir: Path) -> None:
        import sherpa_onnx

        model_path = model_dir / "model.int8.onnx"
        tokens_path = model_dir / "tokens.txt"
        if not model_path.is_file() or not tokens_path.is_file():
            raise FileNotFoundError(f"SenseVoice 模型文件不完整：{model_dir}")
        t0 = time.perf_counter()
        self._recognizer = sherpa_onnx.OfflineRecognizer.from_sense_voice(
            model=str(model_path),
            tokens=str(tokens_path),
            num_threads=2,
            use_itn=True,
            language=normalize_language(self._language),
        )
        log.info(
            "SenseVoice loaded in %.0f ms from %s",
            (time.perf_counter() - t0) * 1000.0,
            model_dir,
        )

    # -- remote (OpenAI /audio/transcriptions) --------------------------------

    def _prepare_http_sync(self) -> None:
        vad_path = resolve_silero_path()
        if vad_path is None:
            raise FileNotFoundError("找不到 silero_vad.onnx，请设置 RESKYDIVE_SILERO_PATH")
        endpoint = str(self._voice_cfg.get("asrEndpoint") or "").strip()
        if not endpoint:
            raise ValueError("远程 ASR 模式需要配置 asrEndpoint")
        self._load_vad(vad_path)
        self._asr_ready = True
        log.info("remote ASR mode enabled: %s", endpoint)

    async def _http_final_task(self, samples: np.ndarray) -> None:
        try:
            text = await self._transcribe_http(samples)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            log.warning("remote ASR failed: %s", exc)
            self._notice(f"远程语音识别失败：{exc}")
            self._invoke_listening(False)
            return
        if text:
            self._invoke_final(text)
        else:
            self._invoke_listening(False)

    def _schedule_http_final(self, samples: np.ndarray) -> None:
        task = asyncio.create_task(self._http_final_task(samples), name="voice-http-final")
        self._http_tasks.add(task)
        task.add_done_callback(self._http_tasks.discard)

    async def _transcribe_http(self, samples: np.ndarray) -> str:
        import httpx

        endpoint = str(self._voice_cfg.get("asrEndpoint") or "").strip().rstrip("/")
        if not endpoint:
            raise RuntimeError("未配置 asrEndpoint")
        url = endpoint if endpoint.endswith("/audio/transcriptions") else endpoint + "/audio/transcriptions"
        model = str(self._voice_cfg.get("asrModel") or "FunAudioLLM/SenseVoiceSmall")
        key = str(self._voice_cfg.get("asrKey") or "").strip()
        data: dict[str, str] = {"model": model}
        lang = normalize_language(self._language)
        if lang:
            data["language"] = lang
        headers = {"Authorization": f"Bearer {key}"} if key else {}
        wav_bytes = samples_to_wav(samples)
        timeout = httpx.Timeout(60.0, connect=10.0)
        async with httpx.AsyncClient(timeout=timeout) as client:
            resp = await client.post(
                url,
                data=data,
                files={"file": ("speech.wav", wav_bytes, "audio/wav")},
                headers=headers,
            )
            resp.raise_for_status()
            ctype = (resp.headers.get("content-type") or "").lower()
            if "json" in ctype:
                payload = resp.json()
                if isinstance(payload, dict):
                    text = payload.get("text")
                    if text is None:
                        text = payload.get("result")
                    if text is None and isinstance(payload.get("data"), dict):
                        text = payload["data"].get("text")
                    if text is None and isinstance(payload.get("choices"), list) and payload["choices"]:
                        first = payload["choices"][0]
                        msg = first.get("message") if isinstance(first, dict) else None
                        if isinstance(msg, dict):
                            text = msg.get("content")
                    return clean_asr_text(str(text or ""))
                return ""
            return clean_asr_text(resp.text)

    # -- capture thread --------------------------------------------------------

    def _start_capture_thread(self) -> None:
        thread = threading.Thread(target=self._capture_worker, name="voice-capture", daemon=True)
        self._thread = thread
        thread.start()

    def _fail_capture(self, message: str) -> None:
        self._error = message
        self._asr_ready = False
        self._enabled = False
        self._call_soon(self._publish_voice)
        self._call_soon(self._notice, f"语音采集不可用：{message}")

    def _capture_worker(self) -> None:
        try:
            import sounddevice as sd
        except Exception as exc:  # noqa: BLE001
            self._fail_capture(f"sounddevice 不可用：{exc}")
            return
        stream = None
        try:
            stream = sd.InputStream(
                samplerate=SAMPLE_RATE,
                channels=1,
                dtype="float32",
                blocksize=FRAME_SAMPLES,
            )
            stream.start()
        except Exception as exc:  # noqa: BLE001
            self._fail_capture(f"无法打开麦克风：{exc}")
            if stream is not None:
                try:
                    stream.close()
                except Exception:
                    pass
            return

        frame_idx = 0
        try:
            while not self._stop_event.is_set():
                try:
                    data, _overflowed = stream.read(FRAME_SAMPLES)
                except Exception as exc:  # noqa: BLE001
                    if not self._stop_event.is_set():
                        self._fail_capture(f"麦克风读取失败：{exc}")
                    break
                mono = np.asarray(data, dtype=np.float32).reshape(-1)
                if mono.size == 0:
                    continue
                mono = np.clip(mono, -1.0, 1.0).astype(np.float32)
                rms, level = rms_level(mono)
                if frame_idx % LEVEL_EVERY_FRAMES == 0:
                    self._call_soon(
                        self._emit_audio,
                        round(level, 3),
                        bool(self._speaking),
                        round(rms, 4),
                    )
                frame_idx += 1
                self._process_frame(mono)
        finally:
            try:
                if stream is not None:
                    stream.stop()
                    stream.close()
            except Exception:
                pass
            if self._speaking:
                self._speaking = False
                self._call_soon(self._invoke_listening, False)

    def _emit_audio(self, level: float, speaking: bool, rms: float) -> None:
        self._emit_cb({"type": "audio", "level": level, "speaking": bool(speaking), "rms": rms})

    def _process_frame(self, mono: np.ndarray) -> None:
        vad = self._vad
        if vad is None:
            return
        try:
            vad.accept_waveform(np.ascontiguousarray(mono, dtype=np.float32))
            detected = bool(vad.is_speech_detected())
        except Exception:
            log.exception("VAD step failed")
            return
        now = time.monotonic()
        max_samples = int(MAX_UTTERANCE_S * SAMPLE_RATE)

        if detected and not self._speaking:
            self._speaking = True
            self._utterance = []
            self._utterance_len = 0
            self._last_partial_len = 0
            self._silence_since = None
            self._call_soon(self._invoke_listening, True)

        if self._speaking:
            self._utterance.append(mono.copy())
            self._utterance_len += mono.size
            # Bound the buffer to the trailing MAX_UTTERANCE_S seconds.
            while self._utterance_len > max_samples and len(self._utterance) > 1:
                dropped = self._utterance.pop(0)
                self._utterance_len -= dropped.size
            if detected:
                self._silence_since = None
            elif self._silence_since is None:
                self._silence_since = now

            if (
                self._utterance_len >= int(MIN_PARTIAL_S * SAMPLE_RATE)
                and (self._utterance_len - self._last_partial_len) >= int(PARTIAL_INTERVAL_S * SAMPLE_RATE)
            ):
                self._last_partial_len = self._utterance_len
                # Remote ASR is final-only (docs); partials are local-only.
                if self._mode != "http":
                    text = self._transcribe_local(self._concat_utterance())
                    if text:
                        self._call_soon(self._invoke_partial, text)

        # Finished speech segments from the VAD.
        try:
            while not vad.empty():
                seg = vad.front
                vad.pop()
                samples = np.asarray(seg.samples, dtype=np.float32).reshape(-1)
                self._finish_speech(samples)
        except Exception:
            log.exception("VAD segment handling failed")

        # Fallback: VAD flagged silence end but no segment was emitted.
        if (
            self._speaking
            and self._silence_since is not None
            and (now - self._silence_since) >= SILENCE_FLUSH_S
        ):
            self._finish_speech(self._concat_utterance())

    def _concat_utterance(self) -> np.ndarray:
        if not self._utterance:
            return np.zeros(0, dtype=np.float32)
        return np.concatenate(self._utterance).astype(np.float32)

    def _finish_speech(self, samples: np.ndarray) -> None:
        self._speaking = False
        self._utterance = []
        self._utterance_len = 0
        self._last_partial_len = 0
        self._silence_since = None
        self._call_soon(self._invoke_listening, False)
        if samples is None or samples.size == 0:
            return
        max_samples = int(MAX_UTTERANCE_S * SAMPLE_RATE)
        if samples.size > max_samples:
            samples = samples[-max_samples:]
        if self._mode == "http":
            self._call_soon(self._schedule_http_final, samples.copy())
            return
        text = self._transcribe_local(samples)
        if text:
            self._call_soon(self._invoke_final, text)

    def _transcribe_local(self, samples: np.ndarray) -> str:
        recognizer = self._recognizer
        if recognizer is None or samples is None or samples.size < 320:
            return ""
        try:
            stream = recognizer.create_stream()
            stream.accept_waveform(SAMPLE_RATE, np.ascontiguousarray(samples, dtype=np.float32))
            recognizer.decode_stream(stream)
            raw = getattr(getattr(stream, "result", None), "text", "") or ""
            return clean_asr_text(str(raw))
        except Exception:  # noqa: BLE001
            log.exception("local ASR failed")
            return ""
