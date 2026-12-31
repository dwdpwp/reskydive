"""Optional assistant voice output (TTS).

Two modes are supported, configured under ``voice``:

* ``local``  — Windows SAPI (System.Speech) through PowerShell, fully offline.
* ``remote`` — an OpenAI-compatible ``/audio/speech`` endpoint returning WAV.

``off`` (the default) keeps Reskydive text-only.  TTS never blocks the agent
loop: playback runs in an asyncio subprocess / worker thread and the Agent can
cancel it when a new reply is produced or the user stops the task.
"""

from __future__ import annotations

import asyncio
import io
import logging
import os
import sys
import tempfile
import wave
from typing import Any, Callable

from .llm import validate_base_url

log = logging.getLogger("reskydive.tts")

TTS_MODES = ("off", "local", "remote")
MAX_TTS_CHARS = 2000
_LOCAL_PS_SCRIPT = (
    "$ErrorActionPreference='Stop'; "
    "Add-Type -AssemblyName System.Speech; "
    "$s = New-Object System.Speech.Synthesis.SpeechSynthesizer; "
    "$t = [Console]::In.ReadToEnd(); "
    "if ($t -and $t.Trim().Length -gt 0) { $s.Speak($t) }"
)


class TTSError(RuntimeError):
    """A user-presentable TTS failure (never contains secrets)."""


class TTSClient:
    def __init__(self, config: Any, *, emit: Callable[[dict[str, Any]], Any] | None = None) -> None:
        self.config = config
        self._emit = emit
        self._lock = asyncio.Lock()
        self._proc: Any = None
        self._cancelled = False

    # -- configuration ----------------------------------------------------

    def _voice_cfg(self) -> dict[str, Any]:
        try:
            data = self.config.get()
        except Exception:
            data = {}
        if not isinstance(data, dict):
            return {}
        voice = data.get("voice") or {}
        return voice if isinstance(voice, dict) else {}

    @property
    def mode(self) -> str:
        mode = str(self._voice_cfg().get("ttsMode") or "off").strip().lower()
        return mode if mode in TTS_MODES else "off"

    @property
    def enabled(self) -> bool:
        return self.mode != "off"

    # -- public API -------------------------------------------------------

    async def speak(self, text: str) -> None:
        clean = _clean_text(text)
        if not clean or not self.enabled:
            return
        mode = self.mode
        try:
            if mode == "remote":
                data = await self._remote_wav(clean)
                await self._play_wav(data)
            else:
                await self._speak_local(clean)
        except asyncio.CancelledError:
            raise
        except TTSError:
            raise
        except Exception as exc:  # noqa: BLE001 - playback errors must not crash the agent
            raise TTSError(f"语音播报失败：{type(exc).__name__}") from exc

    async def stop(self) -> None:
        """Best-effort interruption of the local PowerShell process."""
        self._cancelled = True
        proc = self._proc
        if proc is not None and getattr(proc, "returncode", None) is None:
            try:
                proc.terminate()
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
        self._proc = None

    # -- local SAPI -------------------------------------------------------

    async def _speak_local(self, text: str) -> None:
        if sys.platform != "win32":
            raise TTSError("本地语音播报仅支持 Windows；请切换为 remote 或关闭 TTS。")
        exe = _find_powershell()
        if not exe:
            raise TTSError("找不到 PowerShell，无法使用 Windows 本地语音播报。")
        self._cancelled = False
        flags = 0
        create_no_window = getattr(asyncio.subprocess, "CREATE_NO_WINDOW", 0)
        flags |= create_no_window
        try:
            proc = await asyncio.create_subprocess_exec(
                exe,
                "-NoProfile",
                "-NonInteractive",
                "-Command",
                _LOCAL_PS_SCRIPT,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.PIPE,
                creationflags=flags,
            )
        except OSError as exc:
            raise TTSError(f"无法启动本地语音播报：{exc.__class__.__name__}") from exc
        self._proc = proc
        try:
            _stdout, stderr = await asyncio.wait_for(proc.communicate(text.encode("utf-8")), timeout=90.0)
        except asyncio.TimeoutError:
            await self.stop()
            raise TTSError("本地语音播报超时。")
        finally:
            self._proc = None
        if self._cancelled:
            return
        if proc.returncode != 0:
            detail = (stderr or b"").decode("utf-8", "replace").strip().splitlines()
            message = detail[-1][:160] if detail else f"exit {proc.returncode}"
            raise TTSError(f"本地语音播报失败：{message}")

    # -- remote WAV -------------------------------------------------------

    async def _remote_wav(self, text: str) -> bytes:
        voice = self._voice_cfg()
        endpoint = str(voice.get("ttsEndpoint") or "").strip().rstrip("/")
        model = str(voice.get("ttsModel") or "").strip()
        key = str(voice.get("ttsKey") or "").strip()
        if not endpoint:
            raise TTSError("远程语音播报需要配置接口地址。")
        ok, why = validate_base_url(endpoint)
        if not ok:
            raise TTSError("语音播报接口地址无效：" + why)
        url = endpoint if endpoint.lower().endswith("/audio/speech") else endpoint + "/audio/speech"
        payload: dict[str, Any] = {
            "model": model or "tts-1",
            "input": text,
            "response_format": "wav",
        }
        if voice.get("ttsVoice"):
            payload["voice"] = str(voice.get("ttsVoice"))
        headers = {"Content-Type": "application/json"}
        if key:
            headers["Authorization"] = f"Bearer {key}"
        if "opencode.ai" in endpoint.lower() or key.startswith("oc_sk_"):
            sid = "ses_reskydive_" + os.urandom(12).hex()
            headers["x-opencode-session"] = sid
            headers["X-SkyDive-Session-Id"] = sid
        import httpx

        timeout = httpx.Timeout(60.0, connect=10.0)
        try:
            async with httpx.AsyncClient(timeout=timeout) as client:
                resp = await client.post(url, headers=headers, json=payload)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise TTSError(f"语音播报请求失败：{type(exc).__name__}") from exc
        if resp.status_code != 200:
            snippet = resp.text[:160].replace("\n", " ") if resp.text else ""
            raise TTSError(f"语音播报失败（HTTP {resp.status_code}）" + (f"：{snippet}" if snippet else ""))
        data = resp.content
        if not data or not data.startswith(b"RIFF"):
            raise TTSError("语音播报接口返回的不是 WAV 音频。")
        return data

    async def _play_wav(self, data: bytes) -> None:
        # Validate the WAV header up front for a clear error.
        try:
            with wave.open(io.BytesIO(data), "rb") as wf:
                if wf.getnchannels() < 1 or wf.getsampwidth() < 1:
                    raise wave.Error("invalid wav")
        except Exception as exc:  # noqa: BLE001
            raise TTSError("语音播报音频无法解析。") from exc
        try:
            await asyncio.to_thread(_play_wav_sync, data)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise TTSError(f"播放语音失败：{type(exc).__name__}") from exc


def _clean_text(text: Any) -> str:
    s = " ".join(str(text or "").split())
    if len(s) > MAX_TTS_CHARS:
        s = s[: MAX_TTS_CHARS - 1] + "…"
    return s


def _find_powershell() -> str | None:
    for name in ("powershell.exe", "powershell", "pwsh.exe", "pwsh"):
        for directory in os.environ.get("PATH", "").split(os.pathsep):
            candidate = os.path.join(directory.strip('"'), name)
            if candidate and os.path.isfile(candidate):
                return candidate
    return None


def _play_wav_sync(data: bytes) -> None:
    if sys.platform == "win32":
        import winsound

        fd, path = tempfile.mkstemp(prefix="reskydive-tts-", suffix=".wav")
        os.close(fd)
        try:
            with open(path, "wb") as handle:
                handle.write(data)
            winsound.PlaySound(path, winsound.SND_FILENAME)
        finally:
            try:
                os.unlink(path)
            except OSError:
                pass
        return
    # Cross-platform fallback for development machines (sounddevice is already
    # a backend dependency for microphone capture).
    try:
        import numpy as np
        import sounddevice as sd

        with wave.open(io.BytesIO(data), "rb") as wf:
            rate = wf.getframerate()
            channels = wf.getnchannels()
            width = wf.getsampwidth()
            raw = wf.readframes(wf.getnframes())
        if width == 2:
            samples = np.frombuffer(raw, dtype="<i2").astype("float32") / 32768.0
        elif width == 1:
            samples = (np.frombuffer(raw, dtype="u1").astype("float32") - 128.0) / 128.0
        else:
            raise TTSError("不支持的 WAV 位深。")
        if channels > 1:
            samples = samples.reshape(-1, channels)
        sd.play(samples, rate)
        sd.wait()
    except TTSError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise TTSError(f"当前系统无法播放 WAV：{type(exc).__name__}") from exc
