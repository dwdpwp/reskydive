"""Optional assistant voice output (TTS).

Two modes are supported, configured under ``voice``:

* ``local``  — Windows SAPI (System.Speech) through PowerShell, fully offline.
* ``remote`` — an OpenAI-compatible ``/audio/speech`` endpoint returning WAV.

``off`` (the default) keeps Reskydive text-only.  TTS never blocks the agent
loop: playback runs in an asyncio subprocess / worker thread and the Agent can
cancel it (or call :meth:`TTSClient.stop`) when a new reply is produced or the
user stops the task.

Stopping is real: :meth:`TTSClient.stop` is an async operation that terminates
the local PowerShell process tree (via ``taskkill /T /F`` on Windows), stops a
remote WAV playback (``winsound.PlaySound(None, 0)`` on Windows,
``sounddevice.stop()`` elsewhere) and lets the in-flight :meth:`speak` return
quietly instead of waiting for the rest of the audio.  :meth:`TTSClient.request_stop`
is the synchronous signal-only counterpart for callers that cannot await.
"""

from __future__ import annotations

import asyncio
import inspect
import io
import logging
import os
import subprocess
import sys
import tempfile
import threading
import time
import wave
from typing import Any, Callable

from .llm import validate_base_url

log = logging.getLogger("reskydive.tts")

TTS_MODES = ("off", "local", "remote")
MAX_TTS_CHARS = 2000
_LOCAL_WAIT_TIMEOUT = 90.0
_LOCAL_STOP_WAIT = 1.0
_PLAYBACK_STOP_WAIT = 0.5
_LOCAL_PS_SCRIPT = (
    "$ErrorActionPreference='Stop'; "
    "Add-Type -AssemblyName System.Speech; "
    "$s = New-Object System.Speech.Synthesis.SpeechSynthesizer; "
    "$t = [Console]::In.ReadToEnd(); "
    "if ($t -and $t.Trim().Length -gt 0) { $s.Speak($t) }"
)


class TTSError(RuntimeError):
    """A user-presentable TTS failure (never contains secrets)."""


class _Stopped:
    """Internal marker returned when a playback attempt was stopped."""

    __slots__ = ()


_STOPPED = _Stopped()


def _consume_future(fut: asyncio.Future[Any]) -> None:
    """Retrieve (and ignore) a future's outcome so no warning is logged."""
    if fut.cancelled():
        return
    if fut.done():
        try:
            fut.exception()
        except BaseException:  # noqa: BLE001 - only retrieving the outcome
            pass
        return

    def _done(f: asyncio.Future[Any]) -> None:
        if f.cancelled():
            return
        try:
            f.exception()
        except BaseException:  # noqa: BLE001
            pass

    fut.add_done_callback(_done)


def _discard_future(fut: asyncio.Future[Any]) -> None:
    """Cancel a pending awaitable (if needed) and consume its outcome."""
    if not fut.done():
        fut.cancel()
    _consume_future(fut)


def _set_async_event(loop: asyncio.AbstractEventLoop | None, event: asyncio.Event | None) -> None:
    """Set an asyncio.Event safely from the loop thread or any other thread."""
    if event is None:
        return
    try:
        running = asyncio.get_running_loop()
    except RuntimeError:
        running = None
    if loop is not None and running is loop:
        event.set()
        return
    if loop is None or loop.is_closed():
        return
    try:
        loop.call_soon_threadsafe(event.set)
    except RuntimeError:
        pass


def _new_local_loop() -> asyncio.AbstractEventLoop | None:
    try:
        return asyncio.get_running_loop()
    except RuntimeError:
        return None


class _Playback:
    """State of one playback attempt, shared between the loop and workers."""

    __slots__ = ("cancel", "cancel_async", "loop", "done", "proc", "audio_backend", "terminating")

    def __init__(self, loop: asyncio.AbstractEventLoop | None = None) -> None:
        self.cancel = threading.Event()
        self.loop = loop
        if loop is not None:
            self.cancel_async: asyncio.Event | None = asyncio.Event()
            self.done: asyncio.Event | None = asyncio.Event()
        else:
            self.cancel_async = None
            self.done = None
        self.proc: Any = None
        self.audio_backend: str | None = None
        self.terminating = False


class TTSClient:
    def __init__(self, config: Any, *, emit: Callable[[dict[str, Any]], Any] | None = None) -> None:
        self.config = config
        self._emit = emit
        self._lock = asyncio.Lock()
        self._proc: Any = None
        self._cancelled = False
        self._stop_seq = 0
        self._current: _Playback | None = None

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

    @property
    def cancelled(self) -> bool:
        """True after a stop request until the next playback attempt starts."""
        return self._cancelled

    @property
    def active(self) -> bool:
        """True while a :meth:`speak` attempt is in flight."""
        return self._current is not None

    # -- public API -------------------------------------------------------

    async def speak(self, text: str) -> None:
        clean = _clean_text(text)
        if not clean or not self.enabled:
            return
        mode = self.mode
        entry_seq = self._stop_seq
        current = self._current
        if current is not None:
            # A newer request supersedes the one in flight so two replies can
            # never play over each other.  The old speak() returns quietly.
            self._begin_run_stop(current, terminate_proc=False)
            await self._terminate_proc(current)
            done = current.done
            if done is not None:
                try:
                    await asyncio.wait_for(done.wait(), timeout=2.0)
                except (asyncio.TimeoutError, asyncio.CancelledError):
                    pass
        async with self._lock:
            if self._stop_seq != entry_seq:
                # stop() was requested while this request was waiting.
                return
            run = _Playback(_new_local_loop())
            self._current = run
            self._proc = None
            self._cancelled = False  # a fresh attempt clears the old stop state
            try:
                if mode == "remote":
                    data = await self._fetch_remote(clean, run)
                    if data is _STOPPED or run.cancel.is_set():
                        return
                    await self._play_wav(data)
                else:
                    await self._speak_local(clean)
            except asyncio.CancelledError:
                self._begin_run_stop(run, terminate_proc=False)
                await self._terminate_proc(run)
                raise
            except TTSError:
                if run.cancel.is_set():
                    return
                raise
            except Exception as exc:  # noqa: BLE001 - playback errors must not crash the agent
                if run.cancel.is_set():
                    return
                raise TTSError(f"语音播报失败：{type(exc).__name__}") from exc
            finally:
                run.cancel.set()
                _set_async_event(run.loop, run.cancel_async)
                self._stop_audio(run)
                proc = run.proc
                if proc is not None:
                    await self._terminate_proc(run)
                run.proc = None
                if self._proc is proc:
                    self._proc = None
                if self._current is run:
                    self._current = None
                if run.done is not None:
                    run.done.set()

    def request_stop(self) -> None:
        """Synchronously signal any active playback to stop.

        Safe to call from any thread.  This only sets the stop signal and asks
        the direct process handle to terminate; use ``await client.stop()`` for
        full cleanup (process-tree kill, waiting for the in-flight ``speak``).
        """
        self._begin_run_stop(self._current, terminate_proc=True, bump_seq=True)

    async def stop(self) -> None:
        """Stop the active playback and wait (bounded) for ``speak`` to return.

        Idempotent and safe when nothing is playing.  The local PowerShell
        process tree is killed and remote audio playback is cut off.
        """
        run = self._begin_run_stop(self._current, terminate_proc=False, bump_seq=True)
        if run is None:
            return
        await self._terminate_proc(run)
        done = run.done
        if done is not None:
            try:
                await asyncio.wait_for(done.wait(), timeout=2.5)
            except asyncio.TimeoutError:
                log.debug("TTS playback did not finish within the stop timeout")

    # -- stop plumbing ----------------------------------------------------

    def _begin_run_stop(
        self,
        run: _Playback | None,
        *,
        terminate_proc: bool = False,
        bump_seq: bool = False,
    ) -> _Playback | None:
        if bump_seq:
            self._cancelled = True
            self._stop_seq += 1
        if run is None:
            return None
        run.cancel.set()
        _set_async_event(run.loop, run.cancel_async)
        self._stop_audio(run)
        if terminate_proc:
            proc = run.proc
            if proc is not None and getattr(proc, "returncode", None) is None:
                try:
                    proc.terminate()
                except ProcessLookupError:
                    pass
                except Exception:  # noqa: BLE001
                    try:
                        proc.kill()
                    except Exception:  # noqa: BLE001
                        pass
        return run

    @staticmethod
    def _stop_audio(run: _Playback) -> None:
        """Cut off the audio backend used by ``run`` (thread-safe, best effort)."""
        backend = run.audio_backend
        try:
            if backend == "winsound":
                import winsound

                winsound.PlaySound(None, 0)
            elif backend == "sounddevice":
                import sounddevice as sd

                sd.stop()
        except Exception:  # noqa: BLE001 - stopping must never raise
            pass

    async def _terminate_proc(self, run: _Playback) -> None:
        proc = run.proc
        if proc is None or getattr(proc, "returncode", None) is not None or run.terminating:
            return
        run.terminating = True
        await _terminate_process_tree(proc)

    # -- local SAPI -------------------------------------------------------

    async def _speak_local(self, text: str) -> None:
        if sys.platform != "win32":
            raise TTSError("本地语音播报仅支持 Windows；请切换为 remote 或关闭 TTS。")
        exe = _find_powershell()
        if not exe:
            raise TTSError("找不到 PowerShell，无法使用 Windows 本地语音播报。")
        run = self._current if self._current is not None else _Playback(None)
        if run.cancel.is_set():
            return
        create_no_window = getattr(subprocess, "CREATE_NO_WINDOW", 0)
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
                creationflags=create_no_window,
            )
        except OSError as exc:
            raise TTSError(f"无法启动本地语音播报：{exc.__class__.__name__}") from exc
        run.proc = proc
        self._proc = proc
        if run.cancel.is_set():
            await self._terminate_proc(run)
            if self._proc is proc:
                self._proc = None
            run.proc = None
            return
        comm = asyncio.ensure_future(proc.communicate(text.encode("utf-8")))
        cancel_wait: asyncio.Future[Any] | None = None
        if run.cancel_async is not None:
            cancel_wait = asyncio.ensure_future(run.cancel_async.wait())
        wait_set: set[asyncio.Future[Any]] = {comm}
        if cancel_wait is not None:
            wait_set.add(cancel_wait)
        try:
            done, _pending = await asyncio.wait(
                wait_set,
                timeout=_LOCAL_WAIT_TIMEOUT,
                return_when=asyncio.FIRST_COMPLETED,
            )
        except asyncio.CancelledError:
            self._begin_run_stop(run, terminate_proc=False)
            await self._terminate_proc(run)
            _discard_future(comm)
            if cancel_wait is not None:
                _discard_future(cancel_wait)
            if self._proc is proc:
                self._proc = None
            raise
        if run.cancel.is_set():
            await self._terminate_proc(run)
            _discard_future(comm)
            if cancel_wait is not None:
                _discard_future(cancel_wait)
            if self._proc is proc:
                self._proc = None
            run.proc = None
            return
        if not done:
            # Timed out: kill the process tree and report the timeout.  This is
            # not a stop() request, so the error must still reach the caller.
            self._cancelled = True
            await self._terminate_proc(run)
            _discard_future(comm)
            if cancel_wait is not None:
                _discard_future(cancel_wait)
            if self._proc is proc:
                self._proc = None
            run.proc = None
            if run.cancel.is_set():
                return
            raise TTSError("本地语音播报超时。")
        if cancel_wait is not None:
            _discard_future(cancel_wait)
        if comm.cancelled():
            if self._proc is proc:
                self._proc = None
            if run.cancel.is_set():
                return
            raise TTSError("本地语音播报失败：进程已取消。")
        try:
            _stdout, stderr = comm.result()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            if self._proc is proc:
                self._proc = None
            run.proc = None
            if run.cancel.is_set():
                return
            raise TTSError(f"本地语音播报失败：{type(exc).__name__}") from exc
        if self._proc is proc:
            self._proc = None
        if run.cancel.is_set():
            return
        if proc.returncode != 0:
            detail = (stderr or b"").decode("utf-8", "replace").strip().splitlines()
            message = detail[-1][:160] if detail else f"exit {proc.returncode}"
            raise TTSError(f"本地语音播报失败：{message}")

    # -- remote WAV -------------------------------------------------------

    async def _fetch_remote(self, text: str, run: _Playback) -> bytes | _Stopped:
        fetch = asyncio.ensure_future(self._remote_wav(text))
        cancel_wait: asyncio.Future[Any] | None = None
        if run.cancel_async is not None:
            cancel_wait = asyncio.ensure_future(run.cancel_async.wait())
        wait_set: set[asyncio.Future[Any]] = {fetch}
        if cancel_wait is not None:
            wait_set.add(cancel_wait)
        try:
            done, _pending = await asyncio.wait(wait_set, return_when=asyncio.FIRST_COMPLETED)
        except asyncio.CancelledError:
            _discard_future(fetch)
            if cancel_wait is not None:
                _discard_future(cancel_wait)
            raise
        if run.cancel.is_set() or (cancel_wait is not None and cancel_wait in done and fetch not in done):
            _discard_future(fetch)
            if cancel_wait is not None:
                _discard_future(cancel_wait)
            return _STOPPED
        if cancel_wait is not None:
            _discard_future(cancel_wait)
        return fetch.result()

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
            snippet = resp.text[:160].replace("\\n", " ") if resp.text else ""
            raise TTSError(f"语音播报失败（HTTP {resp.status_code}）" + (f"：{snippet}" if snippet else ""))
        data = resp.content
        if not data or not data.startswith(b"RIFF"):
            raise TTSError("语音播报接口返回的不是 WAV 音频。")
        return data

    async def _play_wav(self, data: bytes) -> None:
        # Validate the WAV header up front for a clear error.
        try:
            with wave.open(io.BytesIO(data), "rb") as wf:
                if wf.getnchannels() < 1 or wf.getsampwidth() < 1 or wf.getframerate() <= 0:
                    raise wave.Error("invalid wav")
        except Exception as exc:  # noqa: BLE001
            raise TTSError("语音播报音频无法解析。") from exc
        run = self._current if self._current is not None else _Playback(None)
        if run.cancel.is_set():
            return
        # Set the backend before the worker starts so stop() can cut it off even
        # if it arrives before the worker calls the playback API.
        run.audio_backend = "winsound" if _playback_is_windows() else "sounddevice"
        play = asyncio.ensure_future(asyncio.to_thread(_play_wav_sync, data, run))
        cancel_wait: asyncio.Future[Any] | None = None
        if run.cancel_async is not None:
            cancel_wait = asyncio.ensure_future(run.cancel_async.wait())
        wait_set: set[asyncio.Future[Any]] = {play}
        if cancel_wait is not None:
            wait_set.add(cancel_wait)
        try:
            done, _pending = await asyncio.wait(wait_set, return_when=asyncio.FIRST_COMPLETED)
        except asyncio.CancelledError:
            self._begin_run_stop(run, terminate_proc=False)
            if cancel_wait is not None:
                _discard_future(cancel_wait)
            await _wait_worker(play, _PLAYBACK_STOP_WAIT)
            raise
        if run.cancel.is_set() or (cancel_wait is not None and cancel_wait in done and play not in done):
            # Stop requested: cut the backend off and give the worker a moment
            # to run its cleanup so it cannot clobber the next playback.
            self._begin_run_stop(run, terminate_proc=False)
            if cancel_wait is not None:
                _discard_future(cancel_wait)
            await _wait_worker_discard(play, _PLAYBACK_STOP_WAIT)
            return
        if cancel_wait is not None:
            _discard_future(cancel_wait)
        try:
            play.result()
        except asyncio.CancelledError:
            raise
        except TTSError:
            if run.cancel.is_set():
                return
            raise
        except Exception as exc:  # noqa: BLE001
            if run.cancel.is_set():
                return
            raise TTSError(f"播放语音失败：{type(exc).__name__}") from exc


async def _wait_worker(fut: asyncio.Future[Any], timeout: float) -> None:
    """Wait briefly for a playback worker (retrieving its outcome)."""
    try:
        await asyncio.wait_for(asyncio.shield(fut), timeout=timeout)
    except asyncio.TimeoutError:
        _discard_future(fut)
        return
    except asyncio.CancelledError:
        _discard_future(fut)
        raise
    except Exception:  # noqa: BLE001 - worker errors are handled by the caller
        _consume_future(fut)
        return
    _consume_future(fut)


async def _wait_worker_discard(fut: asyncio.Future[Any], timeout: float) -> None:
    """Like :func:`_wait_worker` but never re-raises worker errors."""
    try:
        await asyncio.wait_for(asyncio.shield(fut), timeout=timeout)
    except asyncio.TimeoutError:
        _discard_future(fut)
        return
    except asyncio.CancelledError:
        _discard_future(fut)
        raise
    except Exception:  # noqa: BLE001
        pass
    _consume_future(fut)


async def _taskkill_tree(pid: int) -> None:
    """Force-kill a Windows process and all of its children (best effort)."""
    try:
        create_no_window = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        killer = await asyncio.create_subprocess_exec(
            "taskkill",
            "/PID",
            str(pid),
            "/T",
            "/F",
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
            creationflags=create_no_window,
        )
    except asyncio.CancelledError:
        raise
    except Exception:  # noqa: BLE001
        return
    try:
        await asyncio.wait_for(killer.wait(), timeout=3.0)
    except asyncio.TimeoutError:
        try:
            killer.kill()
        except Exception:  # noqa: BLE001
            pass
    except asyncio.CancelledError:
        raise
    except Exception:  # noqa: BLE001
        pass


async def _terminate_process_tree(proc: Any) -> None:
    """Terminate ``proc`` and (on Windows) its entire process tree."""
    if proc is None:
        return
    pid = getattr(proc, "pid", None)
    if sys.platform == "win32" and isinstance(pid, int) and pid > 0:
        await _taskkill_tree(pid)
    if getattr(proc, "returncode", None) is None:
        try:
            proc.terminate()
        except ProcessLookupError:
            pass
        except Exception:  # noqa: BLE001
            try:
                proc.kill()
            except Exception:  # noqa: BLE001
                pass
    wait = getattr(proc, "wait", None)
    if callable(wait) and getattr(proc, "returncode", None) is None:
        try:
            result = wait()
            if inspect.isawaitable(result):
                await asyncio.wait_for(result, timeout=_LOCAL_STOP_WAIT)
        except (asyncio.TimeoutError, asyncio.CancelledError):
            pass
        except Exception:  # noqa: BLE001
            pass
    if getattr(proc, "returncode", None) is None:
        try:
            proc.kill()
        except ProcessLookupError:
            pass
        except Exception:  # noqa: BLE001
            pass
        if callable(wait):
            try:
                result = wait()
                if inspect.isawaitable(result):
                    await asyncio.wait_for(result, timeout=_LOCAL_STOP_WAIT)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                pass
            except Exception:  # noqa: BLE001
                pass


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


def _playback_is_windows() -> bool:
    """Platform seam for the remote WAV playback backend (overridable in tests)."""
    return sys.platform == "win32"


def _unlink_quietly(path: str) -> None:
    for _ in range(5):
        try:
            os.unlink(path)
            return
        except FileNotFoundError:
            return
        except OSError:
            time.sleep(0.05)
    try:
        os.unlink(path)
    except OSError:
        pass


def _play_wav_sync(data: bytes, run: _Playback | None = None) -> None:
    """Play WAV bytes on a worker thread; interruptible via ``run.cancel``.

    Windows uses async ``winsound`` playback; other systems use ``sounddevice``.
    Both wait on the cancel event only for the clip's duration, so ``stop()``
    makes this return promptly and the audio backend is cut off explicitly.
    """
    if run is None:
        run = _Playback(None)
    with wave.open(io.BytesIO(data), "rb") as wf:
        rate = wf.getframerate()
        channels = wf.getnchannels()
        width = wf.getsampwidth()
        nframes = wf.getnframes()
        raw = wf.readframes(nframes) if not _playback_is_windows() else b""
    duration = float(nframes) / float(rate) if rate > 0 else 0.0
    wait_for = max(duration, 0.05) + 0.05
    if _playback_is_windows():
        import winsound

        fd, path = tempfile.mkstemp(prefix="reskydive-tts-", suffix=".wav")
        os.close(fd)
        try:
            with open(path, "wb") as handle:
                handle.write(data)
            if run.cancel.is_set():
                return
            winsound.PlaySound(path, winsound.SND_FILENAME | winsound.SND_ASYNC)
            run.cancel.wait(wait_for)
        finally:
            try:
                winsound.PlaySound(None, 0)
            except Exception:  # noqa: BLE001
                pass
            _unlink_quietly(path)
        return
    # Cross-platform fallback for development machines (sounddevice is already
    # a backend dependency for microphone capture).
    try:
        import numpy as np
        import sounddevice as sd

        if width == 2:
            samples = np.frombuffer(raw, dtype="<i2").astype("float32") / 32768.0
        elif width == 1:
            samples = (np.frombuffer(raw, dtype="u1").astype("float32") - 128.0) / 128.0
        else:
            raise TTSError("不支持的 WAV 位深。")
        if channels > 1:
            samples = samples.reshape(-1, channels)
        if run.cancel.is_set():
            return
        sd.play(samples, rate)
        try:
            run.cancel.wait(wait_for)
        finally:
            try:
                sd.stop()
            except Exception:  # noqa: BLE001
                pass
    except TTSError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise TTSError(f"当前系统无法播放 WAV：{type(exc).__name__}") from exc
