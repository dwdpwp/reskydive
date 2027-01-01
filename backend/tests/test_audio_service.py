"""Async tests for :class:`app.audio.VoiceService`.

All tests run against injected fakes (simulated microphone stream, deterministic
VAD, fake local/HTTP recognizer, fake realtime connection) so no microphone,
model files or network access are required.
"""

from __future__ import annotations

import asyncio
import os
import shutil
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Any, Callable
from unittest import mock

from app import audio
from app.audio import (
    AsrError,
    DownloadCancelled,
    DownloadError,
    EnergyVad,
    VoiceService,
)
from app.realtime import RealtimeHandshakeError
from tests.test_audio import (
    FRAME_BYTES,
    Collector,
    EnvGuard,
    EscapeRecognizer,
    FakeConfig,
    FakeHttpClient,
    FakeRecognizer,
    FakeStream,
    LocalService,
    StreamFactory,
    ThresholdVad,
    base_voice,
    make_config_store,
    remove_tree,
    silence_bytes,
    speech_bytes,
    wait_until,
    write_sensevoice,
)

# Default VadSegmenter windows for the service configuration:
#   min_speech_s=0.064 -> 2 speech windows to begin
#   lookback_windows=2 -> up to 3 preroll windows (only 2 exist for a fresh start)
#   silence_flush_s=0.4 -> 13 silence windows to end (end window included)
END_SILENCE_FRAMES = 13
END_SILENCE_BYTES = END_SILENCE_FRAMES * FRAME_BYTES


def _frames(pcm: bytes) -> list[bytes]:
    """Split concatenated PCM into stream-sized frames (as a microphone would)."""
    return [pcm[i : i + FRAME_BYTES] for i in range(0, len(pcm), FRAME_BYTES)]


def _wire_realtime(holder: list[Any]) -> Callable[[Any, VoiceService], EscapeRecognizer]:
    """Build a realtime connection factory that records the fake connection."""

    def factory(cfg: Any, svc: VoiceService) -> EscapeRecognizer:
        esc = EscapeRecognizer()
        esc.cfg = cfg
        esc.on_partial = svc._rt_on_partial
        esc.on_final = svc._rt_on_final
        esc.on_state = svc._rt_on_state
        esc.on_error = svc._rt_on_error
        holder.append(esc)
        return esc

    return factory


class _ConcurrencyRecognizer(FakeRecognizer):
    """FakeRecognizer that records maximum concurrent partial inference."""

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._c_lock = threading.Lock()
        self.active = 0
        self.max_active = 0

    def partial(self, pcm16: bytes) -> str:
        with self._c_lock:
            self.active += 1
            self.max_active = max(self.max_active, self.active)
        try:
            return super().partial(pcm16)
        finally:
            with self._c_lock:
                self.active -= 1


class _SlowRealtime(EscapeRecognizer):
    """Fake realtime connection whose handshake blocks until cancelled."""

    async def start(self) -> None:
        await asyncio.sleep(5.0)


class _AsyncVoiceTest(unittest.IsolatedAsyncioTestCase):
    """Shared fixture: isolated data dir, fake model files, fake services."""

    def setUp(self) -> None:
        self._env = EnvGuard()
        self.tmp = tempfile.mkdtemp(prefix="reskydive-voice-svc-")
        # write_sensevoice(tmp) creates <tmp>/data/models/sensevoice, which is
        # where the service looks under RESKYDIVE_DATA_DIR=<tmp>/data.
        os.environ["RESKYDIVE_DATA_DIR"] = str(Path(self.tmp) / "data")
        for key in (
            "RESKYDIVE_DISABLE_VOICE",
            "RESKYDIVE_SILERO_VAD_PATH",
            "RESKYDIVE_VAD_PATH",
            "RESKYDIVE_SENSEVOICE_DIR",
            "RESKYDIVE_MODEL_DIR",
            "RESKYDIVE_RESOURCES_DIR",
        ):
            os.environ.pop(key, None)
        write_sensevoice(self.tmp)
        self._services: list[VoiceService] = []

    async def asyncTearDown(self) -> None:
        for svc in reversed(self._services):
            try:
                await asyncio.wait_for(svc.stop(), timeout=8.0)
            except Exception:  # noqa: BLE001
                pass

    def tearDown(self) -> None:
        self._env.restore()
        remove_tree(self.tmp)

    # -- construction helpers ------------------------------------------------

    def make_service(
        self,
        voice: dict[str, Any] | None = None,
        *,
        vad: Any = None,
        vad_factory: Callable[[], Any] | None = None,
        recognizer: Any = None,
        http_factory: Callable[[str, str, str], Any] | None = None,
        realtime_factory: Callable[[Any, VoiceService], Any] | None = None,
        stream_factory: StreamFactory | None = None,
        config: Any = None,
    ) -> tuple[LocalService, Collector]:
        cfg = config if config is not None else FakeConfig(base_voice(**(voice or {})))
        if (
            realtime_factory is not None
            and vad is None
            and vad_factory is None
            and (voice or {}).get("realtimeProvider", "off") != "off"
        ):
            # Realtime modes still need a VAD for utterance segmentation.
            vad = ThresholdVad()
        c = Collector()
        svc = LocalService(
            cfg,
            vad=vad,
            vad_factory=vad_factory,
            recognizer=recognizer,
            http_factory=http_factory,
            realtime_factory=realtime_factory,
            emit=c.emit,
            on_partial=c.on_partial,
            on_final=c.on_final,
            on_listening=c.on_listening,
            on_notice=c.on_notice,
        )
        if stream_factory is not None:
            svc._stream_factory = stream_factory
        self._services.append(svc)
        return svc, c

    async def start_local(
        self,
        voice: dict[str, Any] | None = None,
        *,
        rec: FakeRecognizer | None = None,
        vad: ThresholdVad | None = None,
        factory: StreamFactory | None = None,
        timeout: float = 5.0,
    ) -> tuple[LocalService, Collector, FakeStream, ThresholdVad, FakeRecognizer, StreamFactory]:
        vad = vad or ThresholdVad()
        rec = rec or FakeRecognizer()
        factory = factory or StreamFactory()
        svc, c = self.make_service(voice or {}, vad=vad, recognizer=rec, stream_factory=factory)
        await svc.start()
        ok = await wait_until(
            lambda: (
                svc.asr_ready
                and bool(factory.created)
                and factory.created[0].started
                and svc._capture_thread is not None
                and svc._capture_thread.is_alive()
            ),
            timeout=timeout,
        )
        self.assertTrue(ok, f"local service not ready: {c.last_voice()} notices={c.notices}")
        self.assertEqual(len(factory.created), 1)
        return svc, c, factory.created[0], vad, rec, factory

    async def start_realtime(
        self,
        voices: dict[str, Any] | None = None,
        *,
        factory: StreamFactory | None = None,
        timeout: float = 5.0,
        final_timeout: float = 2.0,
    ) -> tuple[LocalService, Collector, FakeStream, EscapeRecognizer, StreamFactory]:
        voice = {
            "realtimeProvider": "stream",
            "realtimeEndpoint": "ws://127.0.0.1:9/asr",
            **(voices or {}),
        }
        esc_holder: list[EscapeRecognizer] = []
        factory = factory or StreamFactory()
        svc, c = self.make_service(
            voice,
            stream_factory=factory,
            realtime_factory=_wire_realtime(esc_holder),
        )
        svc._realtime_final_timeout = final_timeout
        await svc.start()
        ok = await wait_until(
            lambda: (
                svc.asr_ready
                and bool(esc_holder)
                and esc_holder[0].started
                and bool(factory.created)
                and factory.created[0].started
                and svc._capture_thread is not None
                and svc._capture_thread.is_alive()
            ),
            timeout=timeout,
        )
        self.assertTrue(ok, f"realtime service not ready: {c.last_voice()}")
        return svc, c, factory.created[0], esc_holder[0], factory

    async def rt_begin(self, svc: VoiceService) -> int:
        """Invoke the realtime utterance-begin handler on the event loop."""
        prev_seq = svc._rt_seq
        svc._call_soon(svc._rt_utterance_begin, svc._generation)
        ok = await wait_until(
            lambda: svc._rt_seq == prev_seq + 1 and svc._rt_segment_active and svc._rt_utt_id is not None
        )
        self.assertTrue(ok, "realtime utterance begin did not run")
        return int(svc._rt_utt_id or 0)

    async def rt_end(self, svc: VoiceService) -> None:
        """Invoke the realtime utterance-end handler on the event loop."""
        svc._call_soon(svc._rt_utterance_end, svc._generation)
        ok = await wait_until(lambda: not svc._rt_segment_active)
        self.assertTrue(ok, "realtime utterance end did not run")

    async def wait_error(self, c: Collector, timeout: float = 5.0) -> dict[str, Any]:
        ok = await wait_until(lambda: bool(c.last_voice().get("error")), timeout=timeout)
        self.assertTrue(ok, f"no error event: {c.last_voice()} notices={c.notices}")
        return c.last_voice()


# ---------------------------------------------------------------------------
# Startup, config and lifecycle
# ---------------------------------------------------------------------------


class StartupTests(_AsyncVoiceTest):
    async def test_local_mode_sets_ready_and_starts_capture_thread(self) -> None:
        svc, c, stream, vad, rec, factory = await self.start_local()
        voice = c.last_voice()
        self.assertEqual(voice["type"], "voice")
        self.assertTrue(voice["enabled"])
        self.assertTrue(voice["asrReady"])
        self.assertEqual(voice["mode"], "local")
        self.assertEqual(voice["provider"], "local")
        self.assertIsNone(voice["downloading"])
        self.assertIsNone(voice["error"])
        self.assertEqual(
            set(voice),
            {"type", "enabled", "asrReady", "mode", "provider", "downloading", "error"},
        )
        self.assertTrue(stream.started)
        self.assertEqual(factory.calls[0]["samplerate"], 16000)
        self.assertEqual(factory.calls[0]["channels"], 1)
        self.assertEqual(factory.calls[0]["dtype"], "int16")
        self.assertIs(svc._capture_thread, svc._thread)
        self.assertEqual(svc._capture_thread.name, "voice-capture")
        self.assertTrue(svc._capture_thread.daemon)
        self.assertTrue(svc._vad_thread.daemon)
        self.assertTrue(svc._asr_thread.daemon)
        self.assertIsNotNone(vad)
        self.assertIsNotNone(rec)
        # Public state helpers agree with the event payload.
        self.assertTrue(svc.asr_ready)
        self.assertTrue(svc.enabled)
        self.assertEqual(svc.mode, "local")
        self.assertEqual(svc.provider, "local")
        self.assertEqual(svc.voice_info()["provider"], "local")
        self.assertNotIn("type", svc.voice_info())

    async def test_before_start_state_is_disabled(self) -> None:
        svc, c = self.make_service({})
        self.assertFalse(svc.enabled)
        self.assertFalse(svc.asr_ready)
        event = svc.voice_event()
        self.assertEqual(event["type"], "voice")
        self.assertFalse(event["enabled"])
        self.assertFalse(event["asrReady"])
        self.assertEqual(c.voice, [])

    async def test_enabled_false_disables_voice(self) -> None:
        factory = StreamFactory()
        svc, c = self.make_service({"enabled": False}, stream_factory=factory)
        await svc.start()
        ok = await wait_until(lambda: bool(c.voice))
        self.assertTrue(ok)
        await asyncio.sleep(0.05)
        voice = c.last_voice()
        self.assertFalse(voice["enabled"])
        self.assertFalse(voice["asrReady"])
        self.assertEqual(voice["mode"], "local")
        self.assertEqual(voice["provider"], "local")
        self.assertIsNone(voice["error"])
        self.assertEqual(factory.calls, [])
        self.assertIsNone(svc._capture_thread)
        self.assertIsNone(svc._thread)
        self.assertEqual(c.notices, [])

    async def test_env_disable_overrides_config(self) -> None:
        os.environ["RESKYDIVE_DISABLE_VOICE"] = "1"
        factory = StreamFactory()
        svc, c = self.make_service({}, stream_factory=factory)
        await svc.start()
        ok = await wait_until(lambda: bool(c.voice))
        self.assertTrue(ok)
        await asyncio.sleep(0.05)
        voice = c.last_voice()
        self.assertFalse(voice["enabled"])
        self.assertFalse(voice["asrReady"])
        self.assertIsNone(voice["error"])
        self.assertEqual(factory.calls, [])
        self.assertFalse(svc.asr_ready)

    async def test_http_mode_ready_and_reports_provider(self) -> None:
        factory = StreamFactory()
        client = FakeHttpClient()
        captured: list[tuple[str, str, str]] = []

        def http_factory(endpoint: str, model: str, key: str) -> FakeHttpClient:
            captured.append((endpoint, model, key))
            return client

        svc, c = self.make_service(
            {
                "asrMode": "http",
                "asrEndpoint": "https://asr.example/v1",
                "asrModel": "custom-model",
                "asrKey": "sk-http-secret",
            },
            vad=ThresholdVad(),
            http_factory=http_factory,
            stream_factory=factory,
        )
        await svc.start()
        ok = await wait_until(lambda: svc.asr_ready and bool(factory.created))
        self.assertTrue(ok, f"http service not ready: {c.last_voice()}")
        self.assertEqual(captured, [("https://asr.example/v1", "custom-model", "sk-http-secret")])
        voice = c.last_voice()
        self.assertEqual(voice["mode"], "remote")
        self.assertEqual(voice["provider"], "http")
        self.assertTrue(voice["asrReady"])
        self.assertTrue(voice["enabled"])
        self.assertIs(svc._recognizer, client)
        self.assertIs(svc._http_client, client)

    async def test_remote_alias_selects_http_mode(self) -> None:
        factory = StreamFactory()
        client = FakeHttpClient()
        svc, c = self.make_service(
            {"asrMode": "remote", "asrEndpoint": "https://asr.example/v1"},
            vad=ThresholdVad(),
            http_factory=lambda e, m, k: client,
            stream_factory=factory,
        )
        await svc.start()
        ok = await wait_until(lambda: svc.asr_ready and bool(factory.created))
        self.assertTrue(ok)
        self.assertEqual(c.last_voice()["mode"], "remote")
        self.assertEqual(c.last_voice()["provider"], "http")

    async def test_config_store_object_is_read(self) -> None:
        store = make_config_store(self.tmp, {"enabled": True, "asrMode": "local"})
        factory = StreamFactory()
        svc, c = self.make_service(
            config=store,
            vad=ThresholdVad(),
            recognizer=FakeRecognizer(),
            stream_factory=factory,
        )
        await svc.start()
        ok = await wait_until(lambda: svc.asr_ready and bool(factory.created))
        self.assertTrue(ok, f"config store service not ready: {c.last_voice()}")
        self.assertTrue(c.last_voice()["enabled"])
        self.assertTrue(c.last_voice()["asrReady"])
        self.assertEqual(c.last_voice()["mode"], "local")

    async def test_config_store_update_then_reload_switches_to_disabled(self) -> None:
        store = make_config_store(self.tmp, {"enabled": True, "asrMode": "local"})
        factory = StreamFactory()
        svc, c = self.make_service(
            config=store,
            vad=ThresholdVad(),
            recognizer=FakeRecognizer(),
            stream_factory=factory,
        )
        await svc.start()
        self.assertTrue(await wait_until(lambda: svc.asr_ready and bool(factory.created)))
        store.update({"voice": {"enabled": False}})
        await svc.reload()
        ok = await wait_until(lambda: not svc.enabled and not svc.asr_ready)
        self.assertTrue(ok)
        self.assertIsNone(svc._capture_thread)

    async def test_start_is_idempotent(self) -> None:
        vad = ThresholdVad()
        rec = FakeRecognizer()
        factory = StreamFactory()
        svc, c = self.make_service({}, vad=vad, recognizer=rec, stream_factory=factory)
        await svc.start()
        await svc.start()
        await svc.start()
        ok = await wait_until(lambda: svc.asr_ready and bool(factory.created))
        self.assertTrue(ok)
        first_task = svc._task
        first_thread = svc._capture_thread
        await svc.start()
        self.assertIs(svc._task, first_task)
        self.assertIs(svc._capture_thread, first_thread)
        self.assertEqual(len(factory.created), 1)
        self.assertEqual(len(factory.calls), 1)

    async def test_stop_before_start_is_safe(self) -> None:
        svc, c = self.make_service({})
        await svc.stop()
        await svc.stop()
        self.assertFalse(svc.enabled)
        self.assertFalse(svc.asr_ready)
        self.assertIsNone(svc._task)
        self.assertIsNone(svc._capture_thread)
        self.assertEqual(svc.voice_event()["error"], None)
        self.assertEqual(c.notices, [])

    async def test_stop_is_idempotent_and_closes_resources(self) -> None:
        svc, c, stream, vad, rec, factory = await self.start_local()
        await asyncio.wait_for(svc.stop(), timeout=5.0)
        self.assertTrue(stream.aborted)
        self.assertTrue(stream.closed)
        self.assertTrue(rec.closed)
        self.assertTrue(vad.closed)
        self.assertIsNone(svc._task)
        self.assertIsNone(svc._capture_thread)
        self.assertIsNone(svc._vad_thread)
        self.assertIsNone(svc._asr_thread)
        self.assertIsNone(svc._thread)
        self.assertFalse(svc.enabled)
        self.assertFalse(svc.asr_ready)
        self.assertIsNone(svc._vad_processor)
        self.assertIsNone(svc._recognizer)
        await asyncio.wait_for(svc.stop(), timeout=5.0)
        self.assertEqual(len(factory.created), 1)
        self.assertEqual(c.snapshot("finals"), [])

    async def test_start_after_stop_creates_new_pipeline(self) -> None:
        factory = StreamFactory()
        svc, c = self.make_service({}, vad=ThresholdVad(), recognizer=FakeRecognizer(), stream_factory=factory)
        await svc.start()
        self.assertTrue(await wait_until(lambda: svc.asr_ready and bool(factory.created)))
        await svc.stop()
        await svc.start()
        ok = await wait_until(lambda: svc.asr_ready and len(factory.created) == 2 and factory.created[1].started)
        self.assertTrue(ok, f"restart failed: {c.last_voice()}")
        self.assertIsNot(svc._capture_thread, None)
        stream = factory.created[1]
        stream.feed(*_frames(speech_bytes(12)))
        self.assertTrue(await wait_until(lambda: bool(c.snapshot("partials"))))
        stream.feed(*_frames(silence_bytes(END_SILENCE_FRAMES)))
        self.assertTrue(await wait_until(lambda: len(c.snapshot("finals")) == 1))
        self.assertEqual(c.snapshot("finals"), ["最终文本"])

    async def test_reload_same_config_keeps_pipeline(self) -> None:
        svc, c, stream, vad, rec, factory = await self.start_local()
        capture_thread = svc._capture_thread
        vad_thread = svc._vad_thread
        asr_thread = svc._asr_thread
        await svc.reload()
        self.assertIs(svc._capture_thread, capture_thread)
        self.assertIs(svc._vad_thread, vad_thread)
        self.assertIs(svc._asr_thread, asr_thread)
        self.assertEqual(len(factory.created), 1)
        self.assertFalse(rec.closed)
        self.assertFalse(vad.closed)
        # 12 speech windows (0.384 s) is enough for a partial (>= 0.3 s).
        stream.feed(*_frames(speech_bytes(12)))
        self.assertTrue(await wait_until(lambda: bool(c.snapshot("partials"))))
        stream.feed(*_frames(silence_bytes(END_SILENCE_FRAMES)))
        self.assertTrue(await wait_until(lambda: len(c.snapshot("finals")) == 1))
        self.assertEqual(c.snapshot("finals"), ["最终文本"])

    async def test_reload_changed_provider_restarts_cleanly(self) -> None:
        factory = StreamFactory()
        old_vad = ThresholdVad()
        old_rec = FakeRecognizer()
        client = FakeHttpClient()
        http_calls: list[tuple[str, str, str]] = []

        def http_factory(endpoint: str, model: str, key: str) -> FakeHttpClient:
            http_calls.append((endpoint, model, key))
            return client

        svc, c = self.make_service(
            {"asrMode": "local"},
            vad=old_vad,
            recognizer=old_rec,
            http_factory=http_factory,
            stream_factory=factory,
        )
        await svc.start()
        self.assertTrue(await wait_until(lambda: svc.asr_ready and bool(factory.created)))
        old_stream = factory.created[0]
        old_thread = svc._capture_thread
        svc._config._voice = base_voice(  # type: ignore[attr-defined]
            asrMode="http",
            asrEndpoint="https://asr.example/v1",
            asrModel="m1",
            asrKey="sk-key",
        )
        await svc.reload()
        ok = await wait_until(
            lambda: (
                svc.asr_ready
                and svc.mode == "remote"
                and svc.provider == "http"
                and len(factory.created) == 2
                and factory.created[1].started
            )
        )
        self.assertTrue(ok, f"reload did not switch: {c.last_voice()} notices={c.notices}")
        self.assertTrue(old_stream.aborted)
        self.assertTrue(old_stream.closed)
        self.assertTrue(old_rec.closed)
        self.assertIsNot(svc._capture_thread, old_thread)
        self.assertEqual(http_calls, [("https://asr.example/v1", "m1", "sk-key")])
        self.assertEqual(c.last_voice()["mode"], "remote")
        self.assertEqual(c.last_voice()["provider"], "http")
        stream2 = factory.created[1]
        stream2.feed(*_frames(speech_bytes(12)))
        stream2.feed(*_frames(silence_bytes(END_SILENCE_FRAMES)))
        self.assertTrue(await wait_until(lambda: len(c.snapshot("finals")) == 1))
        self.assertEqual(c.snapshot("finals"), ["远程1"])
        self.assertEqual(client.calls, 1)
        # No partials in HTTP mode.
        self.assertEqual(c.snapshot("partials"), [])

    async def test_reload_from_disabled_starts_capture(self) -> None:
        factory = StreamFactory()
        svc, c = self.make_service(
            {"enabled": False},
            vad=ThresholdVad(),
            recognizer=FakeRecognizer(),
            stream_factory=factory,
        )
        await svc.start()
        self.assertTrue(await wait_until(lambda: bool(c.voice)))
        self.assertFalse(svc.enabled)
        svc._config._voice = base_voice(enabled=True)  # type: ignore[attr-defined]
        await svc.reload()
        ok = await wait_until(lambda: svc.asr_ready and bool(factory.created))
        self.assertTrue(ok)
        self.assertTrue(c.last_voice()["enabled"])
        self.assertEqual(c.last_voice()["mode"], "local")


# ---------------------------------------------------------------------------
# Startup failure paths
# ---------------------------------------------------------------------------


class StartupFailureTests(_AsyncVoiceTest):
    async def test_missing_vad_model_reports_clear_error(self) -> None:
        factory = StreamFactory()
        rec = FakeRecognizer()
        svc, c = self.make_service({}, recognizer=rec, stream_factory=factory)
        with mock.patch.object(audio, "resolve_silero_path", return_value=None):
            await svc.start()
            voice = await self.wait_error(c)
        self.assertIn("未找到 Silero VAD 模型", voice["error"])
        self.assertIn("RESKYDIVE_VAD_PATH", voice["error"])
        self.assertFalse(voice["asrReady"])
        self.assertTrue(voice["enabled"])
        self.assertEqual(voice["mode"], "local")
        self.assertEqual(factory.calls, [])
        self.assertIsNone(svc._capture_thread)
        self.assertTrue(svc._vad_processor is None)
        self.assertIn("语音功能不可用：", c.notices[0])
        self.assertIn("Silero VAD", c.notices[0])
        # No recognizer or capture resources are created for a VAD failure.
        self.assertIsNone(svc._recognizer)

    async def test_local_download_failure_reports_progress_and_error(self) -> None:
        shutil.rmtree(Path(self.tmp) / "data" / "models")
        factory = StreamFactory()
        rec = FakeRecognizer()
        calls: list[tuple[str, str]] = []

        def failing_download(url: str, dest: Any, **kwargs: Any) -> Any:
            calls.append((url, str(dest)))
            self.assertIn("progress", kwargs)
            self.assertIn("cancel", kwargs)
            kwargs["progress"](100, 200)
            raise DownloadError("HTTPError HTTP 404")

        vad = ThresholdVad()
        svc, c = self.make_service({}, vad=vad, recognizer=rec, stream_factory=factory)
        with mock.patch.object(audio, "download_file", side_effect=failing_download):
            await svc.start()
            voice = await self.wait_error(c)
            await asyncio.sleep(0.05)
        self.assertIn("SenseVoice", voice["error"])
        self.assertIn("404", voice["error"])
        self.assertIn("model.int8.onnx", voice["error"])
        self.assertFalse(voice["asrReady"])
        self.assertTrue(voice["enabled"])
        self.assertIsNone(voice["downloading"])
        downloading_events = [v for v in c.voice if v.get("downloading")]
        self.assertTrue(downloading_events, "no progress event was emitted")
        self.assertEqual(downloading_events[0]["downloading"]["file"], "model.int8.onnx")
        self.assertEqual(downloading_events[-1]["downloading"]["progress"], 0.5)
        self.assertEqual(factory.calls, [])
        self.assertIsNone(svc._capture_thread)
        self.assertIsNone(svc._recognizer)
        self.assertFalse(rec.closed)
        self.assertTrue(vad.closed)
        self.assertIn("语音功能不可用：", c.notices[0])
        self.assertIn("SenseVoice", c.notices[0])
        # Both mirror URLs were attempted.
        self.assertEqual(len(calls), 2)
        self.assertTrue(calls[0][0].startswith("https://hf-mirror.com/"))
        self.assertTrue(calls[1][0].startswith("https://huggingface.co/"))

    async def test_local_download_success_reports_progress_and_starts(self) -> None:
        shutil.rmtree(Path(self.tmp) / "data" / "models")
        factory = StreamFactory()
        calls: list[tuple[str, str]] = []

        def good_download(url: str, dest: Any, **kwargs: Any) -> Any:
            calls.append((url, str(dest)))
            dest = Path(dest)
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(b"downloaded-model")
            progress = kwargs.get("progress")
            if progress is not None:
                progress(50, 100)
                progress(100, 100)
            return dest

        rec = FakeRecognizer()
        svc, c = self.make_service({}, vad=ThresholdVad(), recognizer=rec, stream_factory=factory)
        with mock.patch.object(audio, "download_file", side_effect=good_download):
            await svc.start()
            ok = await wait_until(
                lambda: (
                    svc.asr_ready
                    and bool(factory.created)
                    and factory.created[0].started
                    and c.last_voice().get("asrReady") is True
                )
            )
            self.assertTrue(ok, f"download did not become ready: {c.last_voice()}")
        self.assertEqual(len(calls), 2)
        self.assertTrue(calls[0][0].endswith("/model.int8.onnx"))
        self.assertTrue(calls[1][0].endswith("/tokens.txt"))
        model_dir = Path(self.tmp) / "data" / "models" / "sensevoice"
        self.assertEqual((model_dir / "model.int8.onnx").read_bytes(), b"downloaded-model")
        self.assertEqual((model_dir / "tokens.txt").read_bytes(), b"downloaded-model")
        downloads = [v["downloading"] for v in c.voice if v.get("downloading")]
        self.assertTrue(downloads)
        self.assertTrue(all(d["file"] in audio.SENSEVOICE_FILES for d in downloads))
        self.assertTrue(any(d["progress"] == 0.5 for d in downloads))
        final_voice = c.last_voice()
        self.assertIsNone(final_voice["downloading"])
        self.assertIsNone(final_voice["error"])
        self.assertTrue(final_voice["asrReady"])
        stream = factory.created[0]
        stream.feed(*_frames(speech_bytes(12)))
        self.assertTrue(await wait_until(lambda: bool(c.snapshot("partials"))))
        stream.feed(*_frames(silence_bytes(END_SILENCE_FRAMES)))
        self.assertTrue(await wait_until(lambda: len(c.snapshot("finals")) == 1))
        self.assertEqual(c.snapshot("finals"), ["最终文本"])

    async def test_local_existing_model_does_not_download(self) -> None:
        factory = StreamFactory()
        svc, c = self.make_service({}, vad=ThresholdVad(), recognizer=FakeRecognizer(), stream_factory=factory)
        with mock.patch.object(audio, "download_file", side_effect=AssertionError("must not download")):
            await svc.start()
            ok = await wait_until(lambda: svc.asr_ready and bool(factory.created))
            self.assertTrue(ok)
        self.assertIsNone(c.last_voice()["downloading"])

    async def test_stop_cancels_inflight_download_cleanly(self) -> None:
        shutil.rmtree(Path(self.tmp) / "data" / "models")
        factory = StreamFactory()
        vad = ThresholdVad()
        entered = threading.Event()

        def cancelled_download(url: str, dest: Any, **kwargs: Any) -> Any:
            entered.set()
            kwargs["progress"](10, 100)
            raise DownloadCancelled("cancelled")

        svc, c = self.make_service({}, vad=vad, stream_factory=factory)
        with mock.patch.object(audio, "download_file", side_effect=cancelled_download):
            await svc.start()
            self.assertTrue(await wait_until(entered.is_set, timeout=3.0))
            ok = await wait_until(
                lambda: svc._downloading is None and not svc.asr_ready and (svc._task is None or svc._task.done()),
                timeout=3.0,
            )
            self.assertTrue(ok)
            await asyncio.sleep(0.05)
        # A cancelled download is not an error: no error event and no notice.
        self.assertEqual(c.notices, [])
        self.assertEqual(c.last_voice()["error"], None)
        self.assertIsNone(svc._capture_thread)
        self.assertFalse(svc.asr_ready)
        self.assertEqual(factory.calls, [])
        self.assertIsNone(svc._recognizer)
        self.assertTrue(vad.closed)
        # The service is still enabled (it was not stopped) and can be stopped.
        self.assertTrue(svc.enabled)
        await svc.stop()
        self.assertFalse(svc.enabled)

    async def test_stop_during_download_cancels_and_joins(self) -> None:
        shutil.rmtree(Path(self.tmp) / "data" / "models")
        factory = StreamFactory()
        entered = threading.Event()
        finished = threading.Event()
        progress_events = threading.Event()

        def blocking_download(url: str, dest: Any, **kwargs: Any) -> Any:
            entered.set()
            kwargs["progress"](10, 100)
            progress_events.set()
            cancel = kwargs.get("cancel")
            if cancel is not None:
                cancel.wait(5.0)
            finished.set()
            raise DownloadCancelled("cancelled")

        svc, c = self.make_service({}, vad=ThresholdVad(), recognizer=FakeRecognizer(), stream_factory=factory)
        with mock.patch.object(audio, "download_file", side_effect=blocking_download):
            await svc.start()
            self.assertTrue(await wait_until(entered.is_set, timeout=3.0))
            await asyncio.wait_for(svc.stop(), timeout=3.0)
            self.assertTrue(await wait_until(finished.is_set, timeout=2.0))
        self.assertIsNone(svc._capture_thread)
        self.assertFalse(svc.enabled)
        self.assertFalse(svc.asr_ready)
        self.assertIsNone(svc.voice_event()["downloading"])
        self.assertEqual(factory.calls, [])
        self.assertNotIn("语音功能不可用", " ".join(c.notices))

    async def test_unknown_realtime_provider_reports_config_error(self) -> None:
        esc_holder: list[Any] = []
        factory = StreamFactory()
        svc, c = self.make_service(
            {"realtimeProvider": "bogus"},
            stream_factory=factory,
            realtime_factory=_wire_realtime(esc_holder),
        )
        await svc.start()
        voice = await self.wait_error(c)
        self.assertIn("实时语音", voice["error"])
        self.assertFalse(voice["asrReady"])
        self.assertTrue(voice["enabled"])
        self.assertEqual(esc_holder, [])
        self.assertEqual(factory.calls, [])
        self.assertIsNone(svc._capture_thread)

    async def test_realtime_config_errors(self) -> None:
        cases = [
            (
                "stream-missing-endpoint",
                {"realtimeProvider": "stream"},
                ["realtimeEndpoint"],
                "stream",
            ),
            (
                "stream-bad-scheme",
                {"realtimeProvider": "stream", "realtimeEndpoint": "http://example.com/ws"},
                ["ws://"],
                "stream",
            ),
            (
                "openai-missing-key",
                {"realtimeProvider": "openai-realtime"},
                ["realtimeKey"],
                "openai-realtime",
            ),
            (
                "gemini-missing-key",
                {"realtimeProvider": "gemini-live"},
                ["realtimeKey"],
                "gemini-live",
            ),
            (
                "openai-bad-scheme",
                {
                    "realtimeProvider": "openai-realtime",
                    "realtimeEndpoint": "https://example.com/rt",
                    "realtimeKey": "sk-x",
                },
                ["ws://"],
                "openai-realtime",
            ),
        ]
        for name, voice, needles, provider in cases:
            with self.subTest(case=name):
                esc_holder: list[Any] = []
                factory = StreamFactory()
                svc, c = self.make_service(
                    voice,
                    stream_factory=factory,
                    realtime_factory=_wire_realtime(esc_holder),
                )
                await svc.start()
                event = await self.wait_error(c)
                for needle in needles:
                    self.assertIn(needle, event["error"])
                self.assertFalse(event["asrReady"])
                self.assertTrue(event["enabled"])
                self.assertEqual(event["mode"], "remote")
                self.assertEqual(event["provider"], provider)
                self.assertEqual(esc_holder, [])
                self.assertEqual(factory.calls, [])
                self.assertIsNone(svc._capture_thread)
                self.assertIn("语音功能不可用：", c.notices[0])
                await svc.stop()

    async def test_realtime_handshake_failure_sanitizes_key(self) -> None:
        secret = "sk-rt-secret-1234567890"
        esc_holder: list[Any] = []

        def factory(cfg: Any, svc: VoiceService) -> EscapeRecognizer:
            esc = EscapeRecognizer(
                start_error=RealtimeHandshakeError(f"实时语音握手失败：HTTP 401，认证密钥 {secret} 被拒绝")
            )
            esc.cfg = cfg
            esc.on_partial = svc._rt_on_partial
            esc.on_final = svc._rt_on_final
            esc.on_state = svc._rt_on_state
            esc.on_error = svc._rt_on_error
            esc_holder.append(esc)
            return esc

        stream_factory = StreamFactory()
        svc, c = self.make_service(
            {
                "realtimeProvider": "stream",
                "realtimeEndpoint": "ws://127.0.0.1:9/asr",
                "realtimeKey": secret,
            },
            stream_factory=stream_factory,
            realtime_factory=factory,
        )
        await svc.start()
        event = await self.wait_error(c)
        self.assertIn("握手失败", event["error"])
        self.assertIn("HTTP 401", event["error"])
        self.assertNotIn(secret, event["error"])
        self.assertFalse(event["asrReady"])
        self.assertTrue(event["enabled"])
        self.assertEqual(event["mode"], "remote")
        self.assertEqual(event["provider"], "stream")
        self.assertIsNone(svc._rt_connection)
        self.assertIsNone(svc._capture_thread)
        self.assertEqual(stream_factory.calls, [])
        self.assertTrue(esc_holder[0].stopped)
        self.assertEqual(esc_holder[0].stop_calls, 1)
        notice = c.notices[0]
        self.assertIn("语音功能不可用：", notice)
        self.assertNotIn(secret, notice)
        self.assertNotIn(secret, " ".join(c.notices))

    async def test_stop_during_realtime_handshake_closes_connection(self) -> None:
        esc_holder: list[Any] = []

        def factory(cfg: Any, svc: VoiceService) -> _SlowRealtime:
            esc = _SlowRealtime()
            esc.cfg = cfg
            esc_holder.append(esc)
            return esc

        stream_factory = StreamFactory()
        svc, c = self.make_service(
            {
                "realtimeProvider": "stream",
                "realtimeEndpoint": "ws://127.0.0.1:9/asr",
            },
            stream_factory=stream_factory,
            realtime_factory=factory,
        )
        await svc.start()
        self.assertTrue(await wait_until(lambda: bool(esc_holder), timeout=3.0))
        t0 = time.monotonic()
        await asyncio.wait_for(svc.stop(), timeout=3.0)
        self.assertLess(time.monotonic() - t0, 2.0)
        self.assertTrue(esc_holder[0].stopped)
        self.assertGreaterEqual(esc_holder[0].stop_calls, 1)
        self.assertIsNone(svc._rt_connection)
        self.assertIsNone(svc._task)
        self.assertIsNone(svc._capture_thread)
        self.assertFalse(svc.enabled)
        self.assertEqual(stream_factory.calls, [])
        self.assertNotIn("语音功能不可用", " ".join(c.notices))


# ---------------------------------------------------------------------------
# Local pipeline: capture -> VAD -> ASR worker -> callbacks
# ---------------------------------------------------------------------------


class LocalPipelineTests(_AsyncVoiceTest):
    async def test_partials_then_final_from_synthetic_audio(self) -> None:
        svc, c, stream, vad, rec, factory = await self.start_local()
        stream.feed(*_frames(speech_bytes(10)))
        self.assertTrue(await wait_until(lambda: bool(c.snapshot("partials")), timeout=3.0))
        stream.feed(*_frames(silence_bytes(END_SILENCE_FRAMES)))
        self.assertTrue(await wait_until(lambda: len(c.snapshot("finals")) == 1, timeout=3.0))
        await asyncio.sleep(0.05)
        partials = c.snapshot("partials")
        finals = c.snapshot("finals")
        self.assertEqual(finals, ["最终文本"])
        self.assertGreaterEqual(len(partials), 1)
        self.assertEqual(partials[0], "片段1")
        self.assertTrue(all(p.startswith("片段") for p in partials))
        self.assertEqual(rec.final_calls, 1)
        self.assertEqual(rec.final_lengths, [(10 + END_SILENCE_FRAMES) * FRAME_BYTES])
        self.assertEqual(rec.partial_lengths[0], 10 * FRAME_BYTES)
        self.assertEqual(c.snapshot("listening"), [True, False])
        timeline = c.snapshot("timeline")
        final_idx = [i for i, item in enumerate(timeline) if item[0] == "final"]
        self.assertEqual(len(final_idx), 1)
        for i, item in enumerate(timeline):
            if item[0] == "partial":
                self.assertLess(i, final_idx[0], f"partial after final: {timeline}")
        self.assertEqual(
            [item[0] for item in timeline if item[0] in ("listening", "final")],
            ["listening", "listening", "final"],
        )

    async def test_two_utterances_deliver_ordered_finals_without_duplicates(self) -> None:
        svc, c, stream, vad, rec, factory = await self.start_local()
        for _ in range(2):
            stream.feed(*_frames(speech_bytes(12)))
            self.assertTrue(await wait_until(lambda: bool(c.snapshot("partials")), timeout=3.0))
            stream.feed(*_frames(silence_bytes(END_SILENCE_FRAMES)))
            before = len(c.snapshot("finals"))
            self.assertTrue(await wait_until(lambda: len(c.snapshot("finals")) > before, timeout=3.0))
        await asyncio.sleep(0.08)
        self.assertEqual(c.snapshot("finals"), ["最终文本", "最终文本2"])
        self.assertEqual(rec.final_calls, 2)
        # Each utterance: 12 speech frames (window 2 hosts "begin", which
        # still carries both preroll windows) + 13 silence frames ending it.
        self.assertEqual(
            rec.final_lengths,
            [(12 + END_SILENCE_FRAMES) * FRAME_BYTES, (12 + END_SILENCE_FRAMES) * FRAME_BYTES],
        )
        self.assertEqual(c.snapshot("listening"), [True, False, True, False])
        timeline = c.snapshot("timeline")
        kinds = [k for k, _ in timeline if k in ("final", "listening")]
        self.assertEqual(
            kinds,
            ["listening", "listening", "final", "listening", "listening", "final"],
        )

    async def test_short_noise_does_not_trigger_final(self) -> None:
        svc, c, stream, vad, rec, factory = await self.start_local()
        stream.feed(*_frames(speech_bytes(1)))
        stream.feed(*_frames(silence_bytes(END_SILENCE_FRAMES + 2)))
        self.assertTrue(await wait_until(lambda: vad.calls >= END_SILENCE_FRAMES + 3, timeout=3.0))
        await asyncio.sleep(0.1)
        self.assertEqual(c.snapshot("finals"), [])
        self.assertEqual(c.snapshot("listening"), [])
        self.assertEqual(rec.final_calls, 0)
        self.assertEqual(rec.partial_calls, 0)

    async def test_max_utterance_ends_without_silence(self) -> None:
        factory = StreamFactory()
        rec = FakeRecognizer()
        svc, c = self.make_service({}, vad=ThresholdVad(), recognizer=rec, stream_factory=factory)
        # The segmenter reads this when the VAD thread starts; 0.25 s = 8000
        # bytes hard cap: begin at window 2, forced end at window 8.
        svc._max_utterance_s = 0.25
        await svc.start()
        ok = await wait_until(
            lambda: svc.asr_ready and bool(factory.created) and factory.created[0].started,
            timeout=5.0,
        )
        self.assertTrue(ok, f"local service not ready: {c.last_voice()}")
        stream = factory.created[0]
        stream.feed(*_frames(speech_bytes(8)))
        self.assertTrue(await wait_until(lambda: len(c.snapshot("finals")) == 1, timeout=3.0))
        self.assertEqual(c.snapshot("finals"), ["最终文本"])
        self.assertEqual(rec.final_lengths, [8 * FRAME_BYTES])
        self.assertEqual(c.snapshot("listening"), [True, False])

    async def test_partial_inference_does_not_block_capture(self) -> None:
        rec = FakeRecognizer(partial_delay=0.4)
        svc, c, stream, vad, rec, factory = await self.start_local(rec=rec)
        t0 = time.monotonic()
        stream.feed(*_frames(speech_bytes(28)))
        self.assertTrue(await wait_until(lambda: rec.partial_started.is_set(), timeout=2.0))
        self.assertTrue(
            await wait_until(lambda: stream.reads == 28, timeout=0.3),
            f"capture blocked: reads={stream.reads} after {time.monotonic() - t0:.3f}s",
        )
        # The capture thread consumed every queued frame while inference is busy.
        self.assertEqual(stream.reads, 28)
        self.assertEqual(rec.partial_finished, 0)
        self.assertEqual(rec.partial_calls, 1)
        self.assertLess(time.monotonic() - t0, 0.4)
        self.assertTrue(await wait_until(lambda: bool(c.snapshot("partials")), timeout=3.0))
        stream.feed(*_frames(silence_bytes(END_SILENCE_FRAMES)))
        self.assertTrue(await wait_until(lambda: len(c.snapshot("finals")) == 1, timeout=3.0))
        self.assertEqual(c.snapshot("finals"), ["最终文本"])
        partials = c.snapshot("partials")
        self.assertTrue(all(p.startswith("片段") for p in partials))
        timeline = c.snapshot("timeline")
        final_idx = [i for i, item in enumerate(timeline) if item[0] == "final"][0]
        for i, item in enumerate(timeline):
            if item[0] == "partial":
                self.assertLess(i, final_idx)

    async def test_partial_jobs_are_serialized_on_single_worker(self) -> None:
        rec = _ConcurrencyRecognizer(partial_delay=0.08)
        svc, c, stream, vad, rec, factory = await self.start_local(rec=rec)
        # Feed in two waves, waiting for the previous partial to finish so a
        # second partial job is actually scheduled (the VAD loop is faster than
        # real time for buffered frames).
        stream.feed(*_frames(speech_bytes(12)))
        self.assertTrue(
            await wait_until(lambda: rec.partial_finished >= 1, timeout=3.0),
            f"partial_finished={rec.partial_finished}",
        )
        stream.feed(*_frames(speech_bytes(12)))
        self.assertTrue(
            await wait_until(lambda: rec.partial_calls >= 2, timeout=3.0),
            f"partial_calls={rec.partial_calls}",
        )
        stream.feed(*_frames(silence_bytes(END_SILENCE_FRAMES)))
        self.assertTrue(await wait_until(lambda: len(c.snapshot("finals")) == 1, timeout=5.0))
        self.assertEqual(rec.max_active, 1)
        self.assertEqual(rec.final_calls, 1)
        self.assertEqual(c.snapshot("finals"), ["最终文本"])
        timeline = c.snapshot("timeline")
        final_idx = [i for i, item in enumerate(timeline) if item[0] == "final"][0]
        for i, item in enumerate(timeline):
            if item[0] == "partial":
                self.assertLess(i, final_idx)
        self.assertTrue(await wait_until(lambda: rec.partial_finished == rec.partial_calls, timeout=3.0))

    async def test_partial_failure_does_not_prevent_final(self) -> None:
        rec = FakeRecognizer(partial_error=RuntimeError("partial boom"))
        svc, c, stream, vad, rec, factory = await self.start_local(rec=rec)
        stream.feed(*_frames(speech_bytes(12)))
        self.assertTrue(await wait_until(lambda: rec.partial_calls >= 1, timeout=3.0))
        stream.feed(*_frames(silence_bytes(END_SILENCE_FRAMES)))
        self.assertTrue(await wait_until(lambda: len(c.snapshot("finals")) == 1, timeout=3.0))
        await asyncio.sleep(0.05)
        self.assertEqual(c.snapshot("finals"), ["最终文本"])
        self.assertEqual(c.snapshot("partials"), [])
        self.assertEqual(c.snapshot("listening"), [True, False])
        voice = c.last_voice()
        self.assertTrue(voice["asrReady"])
        self.assertIsNone(voice["error"])
        self.assertEqual(svc._error, None)

    async def test_final_failure_reports_error_then_recovers(self) -> None:
        rec = FakeRecognizer(final_error=RuntimeError("final boom"))
        svc, c, stream, vad, rec, factory = await self.start_local(rec=rec)
        stream.feed(*_frames(speech_bytes(12)))
        self.assertTrue(await wait_until(lambda: bool(c.snapshot("partials"))))
        stream.feed(*_frames(silence_bytes(END_SILENCE_FRAMES)))
        self.assertTrue(await wait_until(lambda: len(c.snapshot("finals")) == 1, timeout=3.0))
        voice = await self.wait_error(c)
        self.assertIn("RuntimeError: final boom", voice["error"])
        self.assertTrue(voice["asrReady"])
        self.assertTrue(voice["enabled"])
        self.assertTrue(
            any("语音识别失败：" in n and "final boom" in n for n in c.notices),
            c.notices,
        )
        self.assertEqual(c.snapshot("finals"), [""])
        # A later successful utterance clears the transient error.
        rec.final_error = None
        stream.feed(*_frames(speech_bytes(12)))
        self.assertTrue(await wait_until(lambda: rec.partial_calls >= 2))
        stream.feed(*_frames(silence_bytes(END_SILENCE_FRAMES)))
        self.assertTrue(await wait_until(lambda: len(c.snapshot("finals")) == 2, timeout=3.0))
        self.assertEqual(c.snapshot("finals"), ["", "最终文本2"])
        ok = await wait_until(lambda: c.last_voice().get("error") is None)
        self.assertTrue(ok, f"stale error not cleared: {c.last_voice()}")
        self.assertTrue(c.last_voice()["asrReady"])
        self.assertTrue(svc.asr_ready)

    async def test_asr_error_message_is_sanitized(self) -> None:
        secret = "sk-local-secret-987654"
        rec = FakeRecognizer(final_error=AsrError(f"远程识别失败（HTTP 401），密钥 {secret} 无效"))
        svc, c, stream, vad, rec, factory = await self.start_local({"asrKey": secret}, rec=rec)
        stream.feed(*_frames(speech_bytes(4)))
        stream.feed(*_frames(silence_bytes(END_SILENCE_FRAMES)))
        self.assertTrue(await wait_until(lambda: len(c.snapshot("finals")) == 1, timeout=3.0))
        voice = await self.wait_error(c)
        self.assertIn("远程识别失败", voice["error"])
        self.assertNotIn(secret, voice["error"])
        self.assertTrue(all(secret not in n for n in c.notices))
        self.assertTrue(any("语音识别失败：" in n for n in c.notices))
        self.assertEqual(c.snapshot("finals"), [""])

    async def test_stop_mid_speech_cancels_and_joins_without_final(self) -> None:
        rec = FakeRecognizer(partial_delay=0.05)
        svc, c, stream, vad, rec, factory = await self.start_local(rec=rec)
        stream.feed(*_frames(speech_bytes(40)))
        self.assertTrue(await wait_until(lambda: bool(c.snapshot("partials")), timeout=3.0))
        self.assertTrue(svc._listening_active)
        await asyncio.wait_for(svc.stop(), timeout=5.0)
        await asyncio.sleep(0.15)
        self.assertEqual(c.snapshot("finals"), [])
        self.assertTrue(stream.aborted)
        self.assertTrue(rec.closed)
        self.assertTrue(vad.closed)
        for thread in (svc._capture_thread, svc._vad_thread, svc._asr_thread):
            self.assertIsNone(thread)
        self.assertFalse(svc.asr_ready)
        self.assertFalse(svc.enabled)
        self.assertFalse(svc._listening_active)
        # Pending partial work queued before stop is never delivered afterwards.
        partials_at_stop = len(c.snapshot("partials"))
        await asyncio.sleep(0.1)
        self.assertEqual(len(c.snapshot("partials")), partials_at_stop)

    async def test_vad_failure_degrades_to_energy_fallback(self) -> None:
        vad = ThresholdVad()
        svc, c, stream, vad, rec, factory = await self.start_local(vad=vad)
        vad.fail = True
        stream.feed(*_frames(speech_bytes(12)))
        self.assertTrue(
            await wait_until(lambda: any("降级为能量阈值模式" in n for n in c.notices), timeout=3.0),
            f"notices={c.notices}",
        )
        self.assertIn("VadError", c.notices[0])
        self.assertIsInstance(svc._vad_processor, EnergyVad)
        self.assertTrue(await wait_until(lambda: bool(c.snapshot("partials")), timeout=3.0))
        stream.feed(*_frames(silence_bytes(END_SILENCE_FRAMES)))
        self.assertTrue(await wait_until(lambda: len(c.snapshot("finals")) == 1, timeout=3.0))
        self.assertEqual(c.snapshot("finals"), ["最终文本"])
        self.assertTrue(svc.asr_ready)
        # Exactly one degradation notice even though the VAD keeps failing.
        self.assertEqual(sum("降级为能量阈值模式" in n for n in c.notices), 1)

    async def test_empty_stream_reads_do_not_break_capture(self) -> None:
        factory = StreamFactory()
        svc, c = self.make_service({}, vad=ThresholdVad(), recognizer=FakeRecognizer(), stream_factory=factory)
        await svc.start()
        self.assertTrue(await wait_until(lambda: svc.asr_ready and bool(factory.created)))
        await asyncio.sleep(0.12)
        stream = factory.created[0]
        self.assertEqual(stream.reads, 0)
        self.assertGreater(stream.read_calls, 0)
        self.assertTrue(svc._capture_thread.is_alive())
        stream.feed(*_frames(speech_bytes(12)))
        self.assertTrue(await wait_until(lambda: bool(c.snapshot("partials"))))
        stream.feed(*_frames(silence_bytes(END_SILENCE_FRAMES)))
        self.assertTrue(await wait_until(lambda: len(c.snapshot("finals")) == 1, timeout=3.0))
        self.assertEqual(c.snapshot("finals"), ["最终文本"])

    async def test_audio_level_events_are_emitted(self) -> None:
        svc, c, stream, vad, rec, factory = await self.start_local()
        stream.feed(*_frames(speech_bytes(4)))
        self.assertTrue(await wait_until(lambda: bool(c.snapshot("audio")), timeout=3.0))
        level = c.snapshot("audio")[-1]
        self.assertEqual(level["type"], "audio")
        self.assertIn("level", level)
        self.assertGreater(level["level"], 0.0)
        self.assertLessEqual(level["level"], 1.0)


# ---------------------------------------------------------------------------
# Capture (microphone) error handling
# ---------------------------------------------------------------------------


class CaptureErrorTests(_AsyncVoiceTest):
    async def test_stream_open_failure_reports_error_then_recovers(self) -> None:
        factory = StreamFactory([RuntimeError("Permission denied"), FakeStream()])
        svc, c = self.make_service({}, vad=ThresholdVad(), recognizer=FakeRecognizer(), stream_factory=factory)
        svc._capture_retry_delays = (0.05, 0.1)
        await svc.start()
        voice = await self.wait_error(c)
        self.assertEqual(voice["error"], "麦克风不可用：RuntimeError: Permission denied")
        self.assertFalse(voice["asrReady"])
        self.assertTrue(voice["enabled"])
        self.assertEqual(voice["mode"], "local")
        self.assertTrue(any("正在重试" in n for n in c.notices), c.notices)
        ok = await wait_until(
            lambda: (
                c.last_voice().get("asrReady") is True
                and c.last_voice().get("error") is None
                and len(factory.created) == 1
                and factory.created[0].started
            ),
            timeout=3.0,
        )
        self.assertTrue(ok, f"no recovery: {c.last_voice()} notices={c.notices}")
        self.assertIn("麦克风已恢复", c.notices)
        self.assertTrue(svc.asr_ready)
        self.assertEqual(svc._capture_thread.name, "voice-capture")
        stream = factory.created[0]
        stream.feed(*_frames(speech_bytes(12)))
        self.assertTrue(await wait_until(lambda: bool(c.snapshot("partials"))))
        stream.feed(*_frames(silence_bytes(END_SILENCE_FRAMES)))
        self.assertTrue(await wait_until(lambda: len(c.snapshot("finals")) == 1, timeout=3.0))
        self.assertEqual(c.snapshot("finals"), ["最终文本"])

    async def test_midstream_capture_error_then_recovers_on_new_stream(self) -> None:
        factory = StreamFactory()
        svc, c = self.make_service({}, vad=ThresholdVad(), recognizer=FakeRecognizer(), stream_factory=factory)
        svc._capture_retry_delays = (0.05,)
        await svc.start()
        self.assertTrue(await wait_until(lambda: svc.asr_ready and bool(factory.created)))
        stream1 = factory.created[0]
        stream1.feed(RuntimeError("device lost"))
        voice = await self.wait_error(c)
        self.assertIn("麦克风不可用：RuntimeError: device lost", voice["error"])
        self.assertFalse(voice["asrReady"])
        ok = await wait_until(
            lambda: (
                len(factory.created) == 2
                and factory.created[1].started
                and c.last_voice().get("asrReady") is True
                and c.last_voice().get("error") is None
            ),
            timeout=3.0,
        )
        self.assertTrue(ok, f"no recovery: {c.last_voice()} notices={c.notices}")
        self.assertTrue(stream1.closed)
        stream2 = factory.created[1]
        self.assertIs(svc._stream, stream2)
        stream2.feed(*_frames(speech_bytes(12)))
        self.assertTrue(await wait_until(lambda: bool(c.snapshot("partials"))))
        stream2.feed(*_frames(silence_bytes(END_SILENCE_FRAMES)))
        self.assertTrue(await wait_until(lambda: len(c.snapshot("finals")) == 1, timeout=3.0))
        self.assertEqual(c.snapshot("finals"), ["最终文本"])
        self.assertIn("麦克风已恢复", c.notices)

    async def test_capture_error_keeps_retrying_with_backoff(self) -> None:
        factory = StreamFactory([RuntimeError("err1"), RuntimeError("err2"), FakeStream()])
        svc, c = self.make_service({}, vad=ThresholdVad(), recognizer=FakeRecognizer(), stream_factory=factory)
        svc._capture_retry_delays = (0.04, 0.06)
        await svc.start()
        ok = await wait_until(
            lambda: len(factory.created) == 1 and factory.created[0].started and c.last_voice().get("asrReady") is True,
            timeout=3.0,
        )
        self.assertTrue(ok, f"no recovery after two failures: {c.last_voice()}")
        self.assertGreaterEqual(len(factory.calls), 3)
        self.assertTrue(all(call["samplerate"] == 16000 for call in factory.calls))
        self.assertTrue(c.last_voice()["enabled"])

    async def test_capture_error_is_sanitized_and_notice_throttled(self) -> None:
        secret = "sk-mic-secret-55555"
        factory = StreamFactory(
            [RuntimeError(f"bad token {secret}"), RuntimeError(f"bad token {secret}"), FakeStream()]
        )
        svc, c = self.make_service(
            {"asrKey": secret},
            vad=ThresholdVad(),
            recognizer=FakeRecognizer(),
            stream_factory=factory,
        )
        svc._capture_retry_delays = (0.04, 0.04)
        await svc.start()
        ok = await wait_until(
            lambda: len(factory.created) == 1 and c.last_voice().get("asrReady") is True,
            timeout=3.0,
        )
        self.assertTrue(ok)
        self.assertTrue(all(secret not in n for n in c.notices))
        self.assertTrue(all(secret not in (v.get("error") or "") for v in c.voice))
        # The retry notice is throttled: repeated identical failures do not spam.
        retry_notices = [n for n in c.notices if "正在重试" in n]
        self.assertLessEqual(len(retry_notices), 2)

    async def test_stop_during_capture_backoff_does_not_retry(self) -> None:
        factory = StreamFactory([RuntimeError("no mic")])
        svc, c = self.make_service({}, vad=ThresholdVad(), recognizer=FakeRecognizer(), stream_factory=factory)
        svc._capture_retry_delays = (5.0,)
        await svc.start()
        await self.wait_error(c)
        t0 = time.monotonic()
        await asyncio.wait_for(svc.stop(), timeout=3.0)
        self.assertLess(time.monotonic() - t0, 1.5)
        self.assertEqual(len(factory.calls), 1)
        self.assertEqual(len(factory.created), 0)
        self.assertIsNone(svc._capture_thread)
        self.assertFalse(svc.enabled)
        self.assertFalse(svc.asr_ready)
        self.assertEqual([n for n in c.notices if "麦克风已恢复" in n], [])
        await asyncio.sleep(0.1)
        self.assertEqual(len(factory.calls), 1)

    async def test_capture_error_hides_ready_while_pipeline_still_alive(self) -> None:
        factory = StreamFactory([RuntimeError("mic gone"), FakeStream()])
        svc, c = self.make_service({}, vad=ThresholdVad(), recognizer=FakeRecognizer(), stream_factory=factory)
        svc._capture_retry_delays = (0.15,)
        await svc.start()
        voice = await self.wait_error(c)
        self.assertFalse(voice["asrReady"])
        self.assertIsNotNone(svc._capture_thread)
        self.assertTrue(svc._capture_thread.is_alive())
        self.assertTrue(svc._vad_thread.is_alive())
        self.assertTrue(svc._asr_thread.is_alive())
        self.assertTrue(svc.enabled)
        self.assertEqual(svc.voice_event()["error"], voice["error"])

    async def test_capture_recovery_in_realtime_uses_connection_state(self) -> None:
        factory = StreamFactory([RuntimeError("mic unplugged"), FakeStream()])
        esc_holder: list[EscapeRecognizer] = []
        svc, c = self.make_service(
            {
                "realtimeProvider": "stream",
                "realtimeEndpoint": "ws://127.0.0.1:9/asr",
            },
            stream_factory=factory,
            realtime_factory=_wire_realtime(esc_holder),
        )
        svc._capture_retry_delays = (0.08,)
        svc._realtime_final_timeout = 2.0
        await svc.start()
        await self.wait_error(c)
        esc = esc_holder[0]
        esc.ready = False
        self.assertTrue(await wait_until(lambda: any("麦克风已恢复" in n for n in c.notices), timeout=3.0))
        await asyncio.sleep(0.05)
        voice = c.last_voice()
        self.assertFalse(voice["asrReady"])
        self.assertIn("麦克风不可用", voice["error"])
        self.assertEqual(voice["provider"], "stream")
        self.assertTrue(voice["enabled"])
        esc.on_state(True, None)
        ok = await wait_until(lambda: c.last_voice().get("asrReady") is True and c.last_voice().get("error") is None)
        self.assertTrue(ok, f"realtime did not recover: {c.last_voice()}")
        # Audio now flows through the realtime connection.
        stream = factory.created[0]
        stream.feed(*_frames(speech_bytes(4)))
        self.assertTrue(await wait_until(lambda: bool(esc.sent), timeout=3.0))

    async def test_capture_recovery_in_realtime_with_ready_connection(self) -> None:
        factory = StreamFactory([RuntimeError("mic glitch"), FakeStream()])
        esc_holder: list[EscapeRecognizer] = []
        svc, c = self.make_service(
            {
                "realtimeProvider": "stream",
                "realtimeEndpoint": "ws://127.0.0.1:9/asr",
            },
            stream_factory=factory,
            realtime_factory=_wire_realtime(esc_holder),
        )
        # Keep the first failure visible long enough for wait_error to observe
        # it; a 0.05s retry could recover before the poll runs under load.
        svc._capture_retry_delays = (0.75,)
        await svc.start()
        await self.wait_error(c)
        ok = await wait_until(
            lambda: (
                c.last_voice().get("asrReady") is True and c.last_voice().get("error") is None and bool(factory.created)
            ),
            timeout=3.0,
        )
        self.assertTrue(ok, f"no realtime recovery: {c.last_voice()} notices={c.notices}")


# ---------------------------------------------------------------------------
# HTTP / remote mode through the service
# ---------------------------------------------------------------------------


class HttpServiceTests(_AsyncVoiceTest):
    async def _start_http(
        self,
        client: FakeHttpClient | None = None,
        **voice_overrides: Any,
    ) -> tuple[LocalService, Collector, FakeStream, FakeHttpClient, StreamFactory]:
        client = client or FakeHttpClient()
        factory = StreamFactory()
        voice = {
            "asrMode": "http",
            "asrEndpoint": "https://asr.example/v1",
            **voice_overrides,
        }
        svc, c = self.make_service(
            voice,
            vad=ThresholdVad(),
            http_factory=lambda e, m, k: client,
            stream_factory=factory,
        )
        await svc.start()
        ok = await wait_until(lambda: svc.asr_ready and bool(factory.created))
        self.assertTrue(ok, f"http not ready: {c.last_voice()}")
        return svc, c, factory.created[0], client, factory

    async def test_http_delivers_final_and_no_partials(self) -> None:
        svc, c, stream, client, factory = await self._start_http()
        stream.feed(*_frames(speech_bytes(10)))
        self.assertTrue(await wait_until(lambda: c.snapshot("listening") == [True], timeout=3.0))
        # HTTP mode emits no partials; the HTTP call only happens on final.
        self.assertEqual(c.snapshot("partials"), [])
        self.assertEqual(client.calls, 0)
        stream.feed(*_frames(silence_bytes(END_SILENCE_FRAMES)))
        self.assertTrue(await wait_until(lambda: len(c.snapshot("finals")) == 1, timeout=3.0))
        self.assertEqual(c.snapshot("finals"), ["远程1"])
        self.assertEqual(client.calls, 1)
        self.assertEqual(len(client.requests), 1)
        self.assertEqual(len(client.requests[0]), (10 + END_SILENCE_FRAMES) * FRAME_BYTES)
        self.assertEqual(c.snapshot("listening"), [True, False])
        self.assertIs(svc._recognizer, client)
        self.assertIs(svc._http_client, client)

    async def test_http_requests_are_serialized_and_ordered(self) -> None:
        client = FakeHttpClient(delay=0.06)
        svc, c, stream, client, factory = await self._start_http(client)
        stream.feed(*_frames(speech_bytes(8)))
        stream.feed(*_frames(silence_bytes(END_SILENCE_FRAMES)))
        self.assertTrue(await wait_until(lambda: len(c.snapshot("finals")) == 1, timeout=3.0))
        stream.feed(*_frames(speech_bytes(8)))
        stream.feed(*_frames(silence_bytes(END_SILENCE_FRAMES)))
        self.assertTrue(await wait_until(lambda: len(c.snapshot("finals")) == 2, timeout=3.0))
        self.assertEqual(c.snapshot("finals"), ["远程1", "远程2"])
        self.assertEqual(client.max_active, 1)
        self.assertEqual(client.calls, 2)
        self.assertEqual([len(r) for r in client.requests], [21 * FRAME_BYTES, 21 * FRAME_BYTES])

    async def test_http_error_is_reported_without_key_and_recovers(self) -> None:
        secret = "sk-http-secret-424242"
        client = FakeHttpClient(error=AsrError(f"远程语音识别失败（HTTP 401），密钥 {secret} 无效"))
        svc, c, stream, client, factory = await self._start_http(client, asrKey=secret)
        stream.feed(*_frames(speech_bytes(5)))
        stream.feed(*_frames(silence_bytes(END_SILENCE_FRAMES)))
        self.assertTrue(await wait_until(lambda: len(c.snapshot("finals")) == 1, timeout=3.0))
        voice = await self.wait_error(c)
        self.assertIn("远程语音识别失败", voice["error"])
        self.assertNotIn(secret, voice["error"])
        self.assertTrue(voice["asrReady"])
        self.assertTrue(voice["enabled"])
        self.assertEqual(c.snapshot("finals"), [""])
        self.assertTrue(any("语音识别失败：" in n for n in c.notices))
        self.assertTrue(all(secret not in n for n in c.notices))
        # Recover on the next utterance.
        client.error = None
        stream.feed(*_frames(speech_bytes(5)))
        stream.feed(*_frames(silence_bytes(END_SILENCE_FRAMES)))
        self.assertTrue(await wait_until(lambda: len(c.snapshot("finals")) == 2, timeout=3.0))
        self.assertEqual(c.snapshot("finals"), ["", "远程2"])
        self.assertTrue(await wait_until(lambda: c.last_voice().get("error") is None))
        self.assertTrue(c.last_voice()["asrReady"])

    async def test_http_missing_endpoint_is_reported(self) -> None:
        for mode in ("http", "remote"):
            with self.subTest(mode=mode):
                factory = StreamFactory()
                svc, c = self.make_service(
                    {"asrMode": mode, "asrEndpoint": "   "},
                    stream_factory=factory,
                )
                await svc.start()
                voice = await self.wait_error(c)
                self.assertIn("asrEndpoint", voice["error"])
                self.assertEqual(voice["mode"], "remote")
                self.assertEqual(voice["provider"], "http")
                self.assertTrue(voice["enabled"])
                self.assertFalse(voice["asrReady"])
                self.assertEqual(factory.calls, [])
                self.assertIsNone(svc._capture_thread)
                self.assertIn("语音功能不可用：", c.notices[0])
                await svc.stop()

    async def test_http_final_failure_reports_type_and_message(self) -> None:
        client = FakeHttpClient(error=RuntimeError("socket closed"))
        svc, c, stream, client, factory = await self._start_http(client)
        stream.feed(*_frames(speech_bytes(4)))
        stream.feed(*_frames(silence_bytes(END_SILENCE_FRAMES)))
        self.assertTrue(await wait_until(lambda: len(c.snapshot("finals")) == 1, timeout=3.0))
        voice = await self.wait_error(c)
        self.assertEqual(voice["error"], "RuntimeError: socket closed")
        self.assertEqual(c.snapshot("finals"), [""])


# ---------------------------------------------------------------------------
# Realtime mode through the service (fake connection)
# ---------------------------------------------------------------------------


class RealtimeServiceTests(_AsyncVoiceTest):
    async def test_providers_config_resolution_and_ready_fields(self) -> None:
        cases = [
            (
                {
                    "realtimeProvider": "stream",
                    "realtimeEndpoint": "ws://127.0.0.1:9/asr",
                    "realtimeKey": "rt-key",
                    "language": "zh",
                },
                "stream",
                "ws://127.0.0.1:9/asr",
                "rt-key",
                "",
            ),
            (
                {
                    "realtimeProvider": "openai-realtime",
                    "realtimeKey": "sk-openai-test",
                    "language": "en",
                },
                "openai-realtime",
                "wss://api.openai.com/v1/realtime?intent=transcription",
                "sk-openai-test",
                "gpt-4o-transcribe",
            ),
            (
                {"realtimeProvider": "gemini-live", "realtimeKey": "gk-gemini-test"},
                "gemini-live",
                "wss://generativelanguage.googleapis.com/ws/google.ai.generativelanguage.v1beta.GenerativeService.BidiGenerateContent",
                "gk-gemini-test",
                "gemini-2.0-flash-exp",
            ),
        ]
        for voice, provider, endpoint, key, model in cases:
            with self.subTest(provider=provider):
                esc_holder: list[EscapeRecognizer] = []
                factory = StreamFactory()
                svc, c = self.make_service(
                    voice,
                    stream_factory=factory,
                    realtime_factory=_wire_realtime(esc_holder),
                )
                svc._realtime_final_timeout = 1.0
                await svc.start()
                ok = await wait_until(
                    lambda: (
                        svc.asr_ready
                        and bool(esc_holder)
                        and esc_holder[0].started
                        and bool(factory.created)
                        and factory.created[0].started
                    ),
                    timeout=5.0,
                )
                self.assertTrue(ok, f"not ready: {c.last_voice()}")
                event = c.last_voice()
                self.assertTrue(event["enabled"])
                self.assertTrue(event["asrReady"])
                self.assertEqual(event["mode"], "remote")
                self.assertEqual(event["provider"], provider)
                self.assertIsNone(event["error"])
                self.assertIsNone(event["downloading"])
                self.assertIsNone(svc._recognizer)
                self.assertIsNone(svc._http_client)
                esc = esc_holder[0]
                self.assertEqual(esc.cfg.provider, provider)
                self.assertEqual(esc.cfg.sample_rate, 16000)
                self.assertTrue(esc.cfg.endpoint.startswith(endpoint))
                if provider == "gemini-live":
                    self.assertIn("key=gk-gemini-test", esc.cfg.endpoint)
                self.assertEqual(esc.cfg.key, key)
                if model:
                    self.assertIn(model, esc.cfg.model)
                await svc.stop()
                self.assertTrue(esc.stopped)
                self.assertEqual(esc.stop_calls, 1)
                self.assertIsNone(svc._capture_thread)
                self.assertFalse(svc.enabled)
                self.assertFalse(svc.asr_ready)

    async def test_realtime_config_fallbacks_and_precedence(self) -> None:
        def make_voice(**overrides: Any) -> dict[str, Any]:
            return {
                "realtimeProvider": "stream",
                "realtimeEndpoint": "ws://rt.example/asr",
                "realtimeModel": "rt-model",
                "realtimeKey": "rt-key",
                "asrEndpoint": "wss://asr.example/ws",
                "asrModel": "asr-model",
                "asrKey": "asr-key",
                "language": "zh",
                **overrides,
            }

        async def resolved(voice: dict[str, Any]) -> Any:
            esc_holder: list[EscapeRecognizer] = []
            factory = StreamFactory()
            svc, c = self.make_service(
                voice,
                stream_factory=factory,
                realtime_factory=_wire_realtime(esc_holder),
            )
            svc._realtime_final_timeout = 1.0
            await svc.start()
            ok = await wait_until(
                lambda: svc.asr_ready and bool(esc_holder) and bool(factory.created),
                timeout=3.0,
            )
            self.assertTrue(ok, f"not ready: {c.last_voice()}")
            cfg = esc_holder[0].cfg
            await svc.stop()
            return cfg

        with self.subTest("realtime-specific wins"):
            cfg = await resolved(make_voice())
            self.assertEqual(cfg.endpoint, "ws://rt.example/asr")
            self.assertEqual(cfg.model, "rt-model")
            self.assertEqual(cfg.key, "rt-key")
            self.assertEqual(cfg.language, "zh")

        with self.subTest("falls back to shared asr fields"):
            cfg = await resolved(
                make_voice(
                    realtimeEndpoint="",
                    realtimeModel="",
                    realtimeKey="",
                )
            )
            self.assertEqual(cfg.endpoint, "wss://asr.example/ws")
            self.assertEqual(cfg.model, "asr-model")
            self.assertEqual(cfg.key, "asr-key")

        with self.subTest("legacy local model placeholder ignored"):
            cfg = await resolved(make_voice(realtimeModel="", asrModel="FunAudioLLM/SenseVoiceSmall"))
            self.assertNotEqual(cfg.model, "FunAudioLLM/SenseVoiceSmall")

        with self.subTest("openai shared key fallback"):
            cfg = await resolved(
                {
                    "realtimeProvider": "openai-realtime",
                    "realtimeKey": "",
                    "asrKey": "shared-openai-key",
                }
            )
            self.assertEqual(cfg.key, "shared-openai-key")
            self.assertEqual(cfg.provider, "openai-realtime")

        with self.subTest("gemini shared key fallback"):
            cfg = await resolved(
                {
                    "realtimeProvider": "gemini-live",
                    "realtimeKey": "",
                    "asrKey": "shared-gemini-key",
                }
            )
            self.assertEqual(cfg.key, "shared-gemini-key")
            self.assertEqual(cfg.provider, "gemini-live")

    async def test_stream_audio_chunks_commit_and_final(self) -> None:
        svc, c, stream, esc, factory = await self.start_realtime(final_timeout=1.0)
        self.assertIsNone(svc._recognizer)
        stream.feed(*_frames(speech_bytes(10)))
        self.assertTrue(
            await wait_until(lambda: len(esc.sent) >= 1, timeout=3.0),
            "no audio chunk reached the realtime connection",
        )
        stream.feed(*_frames(silence_bytes(END_SILENCE_FRAMES)))
        total = (10 + END_SILENCE_FRAMES) * FRAME_BYTES
        self.assertTrue(
            await wait_until(
                lambda: esc.commits == 1 and sum(len(x) for x in esc.sent) == total,
                timeout=3.0,
            ),
            f"commits={esc.commits} sent={sum(len(x) for x in esc.sent)}/{total}",
        )
        self.assertTrue(all(0 < len(x) <= 3072 for x in esc.sent))
        self.assertEqual(b"".join(esc.sent), speech_bytes(10) + silence_bytes(END_SILENCE_FRAMES))
        self.assertEqual(esc.commits, 1)
        # No final yet: server has not answered the commit.
        self.assertEqual(c.snapshot("finals"), [])
        # Listening turned off at VAD end (independently of the ASR final).
        self.assertEqual(c.snapshot("listening"), [True, False])
        esc.on_partial("实时文本")
        self.assertTrue(await wait_until(lambda: c.snapshot("partials") == ["实时文本"], timeout=3.0))
        esc.on_final("实时文本")
        self.assertTrue(await wait_until(lambda: c.snapshot("finals") == ["实时文本"], timeout=3.0))
        self.assertEqual(c.snapshot("listening"), [True, False])
        self.assertEqual(c.snapshot("partials"), ["实时文本"])

    async def test_realtime_final_timeout_falls_back_to_partial_once(self) -> None:
        svc, c, stream, esc, factory = await self.start_realtime(final_timeout=0.15)
        stream.feed(*_frames(speech_bytes(4)))
        self.assertTrue(await wait_until(lambda: len(esc.sent) >= 1, timeout=3.0))
        esc.on_partial("临时结果")
        self.assertTrue(await wait_until(lambda: c.snapshot("partials") == ["临时结果"]))
        stream.feed(*_frames(silence_bytes(END_SILENCE_FRAMES)))
        self.assertTrue(await wait_until(lambda: esc.commits == 1, timeout=3.0))
        self.assertTrue(
            await wait_until(lambda: c.snapshot("finals") == ["临时结果"], timeout=3.0),
            f"fallback final not delivered: finals={c.snapshot('finals')}",
        )
        self.assertEqual(c.snapshot("listening"), [True, False])
        await asyncio.sleep(0.25)
        self.assertEqual(c.snapshot("finals"), ["临时结果"])
        # Late server results for the already-finalized utterance are ignored.
        esc.on_final("迟到的完整结果")
        esc.on_partial("迟到片段")
        await asyncio.sleep(0.1)
        self.assertEqual(c.snapshot("finals"), ["临时结果"])
        self.assertEqual(c.snapshot("partials"), ["临时结果"])
        # A new utterance works normally and its own final is delivered.
        sent_before = sum(len(x) for x in esc.sent)
        stream.feed(*_frames(speech_bytes(4)))
        stream.feed(*_frames(silence_bytes(END_SILENCE_FRAMES)))
        self.assertTrue(
            await wait_until(
                lambda: sim_sent_len(esc) >= sent_before + (4 + END_SILENCE_FRAMES) * FRAME_BYTES,
                timeout=3.0,
            )
        )
        self.assertTrue(await wait_until(lambda: esc.commits == 2, timeout=3.0))
        esc.on_final("第二段结果")
        self.assertTrue(await wait_until(lambda: c.snapshot("finals") == ["临时结果", "第二段结果"], timeout=3.0))
        await asyncio.sleep(0.25)
        self.assertEqual(c.snapshot("finals"), ["临时结果", "第二段结果"])
        self.assertEqual(c.snapshot("listening"), [True, False, True, False])

    async def test_realtime_duplicate_final_and_empty_partial_filtered(self) -> None:
        svc, c, stream, esc, factory = await self.start_realtime(final_timeout=1.0)
        esc.on_partial("   ")
        await asyncio.sleep(0.05)
        self.assertEqual(c.snapshot("partials"), [])
        esc.on_partial("你好")
        esc.on_partial("你好")
        self.assertTrue(await wait_until(lambda: c.snapshot("partials") == ["你好"], timeout=3.0))
        await asyncio.sleep(0.05)
        self.assertEqual(c.snapshot("partials"), ["你好"])
        esc.on_final("你好")
        self.assertTrue(await wait_until(lambda: c.snapshot("finals") == ["你好"], timeout=3.0))
        esc.on_final("你好")
        await asyncio.sleep(0.08)
        self.assertEqual(c.snapshot("finals"), ["你好"])
        self.assertEqual(svc._rt_utt_id, None)

    async def test_realtime_late_final_after_next_begin_flushes_previous(self) -> None:
        svc, c, stream, esc, factory = await self.start_realtime(final_timeout=2.0)
        utt1 = await self.rt_begin(svc)
        esc.on_partial("第一段")
        self.assertTrue(await wait_until(lambda: c.snapshot("partials") == ["第一段"]))
        utt2 = await self.rt_begin(svc)
        self.assertNotEqual(utt1, utt2)
        self.assertTrue(
            await wait_until(lambda: c.snapshot("finals") == ["第一段"], timeout=3.0),
            f"previous utterance not flushed: {c.snapshot('finals')}",
        )
        self.assertIsNone(svc._rt_timer)
        esc.on_partial("第二段")
        self.assertTrue(await wait_until(lambda: c.snapshot("partials") == ["第一段", "第二段"], timeout=3.0))
        esc.on_final("第二段")
        self.assertTrue(await wait_until(lambda: c.snapshot("finals") == ["第一段", "第二段"], timeout=3.0))
        # Duplicate final for the completed utterance is ignored.
        esc.on_final("第二段")
        await asyncio.sleep(0.08)
        self.assertEqual(c.snapshot("finals"), ["第一段", "第二段"])
        self.assertEqual(c.snapshot("finals").count("第一段"), 1)

    async def test_realtime_final_without_partial_is_delivered(self) -> None:
        svc, c, stream, esc, factory = await self.start_realtime(final_timeout=1.0)
        await self.rt_begin(svc)
        esc.on_final("直接最终结果")
        self.assertTrue(await wait_until(lambda: c.snapshot("finals") == ["直接最终结果"], timeout=3.0))
        self.assertEqual(c.snapshot("partials"), [])

    async def test_realtime_state_error_and_recovery_events(self) -> None:
        secret = "sk-rt-secret-abcdef123456"
        esc_holder: list[EscapeRecognizer] = []
        factory = StreamFactory()
        svc, c = self.make_service(
            {
                "realtimeProvider": "stream",
                "realtimeEndpoint": "ws://127.0.0.1:9/asr",
                "realtimeKey": secret,
            },
            stream_factory=factory,
            realtime_factory=_wire_realtime(esc_holder),
        )
        svc._realtime_final_timeout = 1.0
        await svc.start()
        self.assertTrue(await wait_until(lambda: svc.asr_ready and bool(esc_holder)))
        esc = esc_holder[0]
        esc.on_state(False, f"网络中断，密钥 {secret}")
        ok = await wait_until(lambda: c.last_voice().get("asrReady") is False)
        self.assertTrue(ok)
        voice = c.last_voice()
        self.assertIn("网络中断", voice["error"])
        self.assertNotIn(secret, voice["error"])
        self.assertTrue(voice["enabled"])
        self.assertEqual(voice["provider"], "stream")
        esc.on_error("连接已断开，将自动重连")
        self.assertTrue(await wait_until(lambda: any("自动重连" in n for n in c.notices), timeout=3.0))
        # Notice-only errors do not flip state.
        self.assertFalse(c.last_voice()["asrReady"])
        self.assertIn("网络中断", c.last_voice()["error"])
        esc.on_state(True, None)
        ok = await wait_until(lambda: c.last_voice().get("asrReady") is True and c.last_voice().get("error") is None)
        self.assertTrue(ok, f"state did not recover: {c.last_voice()}")
        self.assertTrue(c.last_voice()["enabled"])

    async def test_realtime_stop_cancels_pending_timer_and_closes_connection(self) -> None:
        svc, c, stream, esc, factory = await self.start_realtime(final_timeout=0.2)
        stream.feed(*_frames(speech_bytes(4)))
        self.assertTrue(await wait_until(lambda: len(esc.sent) >= 1, timeout=3.0))
        stream.feed(*_frames(silence_bytes(END_SILENCE_FRAMES)))
        self.assertTrue(await wait_until(lambda: esc.commits == 1 and svc._rt_timer is not None, timeout=3.0))
        await asyncio.wait_for(svc.stop(), timeout=5.0)
        self.assertTrue(esc.stopped)
        self.assertEqual(esc.stop_calls, 1)
        self.assertIsNone(svc._rt_timer)
        self.assertIsNone(svc._rt_connection)
        self.assertIsNone(svc._rt_config)
        self.assertIsNone(svc._capture_thread)
        self.assertFalse(svc.enabled)
        self.assertFalse(svc.asr_ready)
        await asyncio.sleep(0.35)
        self.assertEqual(c.snapshot("finals"), [])
        await svc.stop()
        self.assertEqual(esc.stop_calls, 1)

    async def test_realtime_stop_mid_speech_sends_no_final(self) -> None:
        svc, c, stream, esc, factory = await self.start_realtime(final_timeout=0.2)
        stream.feed(*_frames(speech_bytes(20)))
        self.assertTrue(await wait_until(lambda: len(esc.sent) >= 2, timeout=3.0))
        await asyncio.wait_for(svc.stop(), timeout=5.0)
        await asyncio.sleep(0.1)
        self.assertEqual(c.snapshot("finals"), [])
        self.assertTrue(esc.stopped)
        self.assertEqual(svc._rt_utt_id, None)
        self.assertFalse(svc._rt_segment_active)

    async def test_realtime_deliveries_are_thread_safe_ordered(self) -> None:
        svc, c, stream, esc, factory = await self.start_realtime(final_timeout=1.0)
        stream.feed(*_frames(speech_bytes(12)))
        self.assertTrue(await wait_until(lambda: len(esc.sent) >= 1, timeout=3.0))

        def produce() -> None:
            for i in range(6):
                esc.on_partial(f"句子{i}")
            esc.on_final("句子5")

        worker = threading.Thread(target=produce)
        worker.start()
        worker.join(timeout=2.0)
        self.assertTrue(await wait_until(lambda: c.snapshot("finals") == ["句子5"], timeout=3.0))
        partials = c.snapshot("partials")
        self.assertEqual(partials, [f"句子{i}" for i in range(6)])
        # Listening turns off when VAD ends, which needs trailing silence.
        self.assertEqual(c.snapshot("listening"), [True])
        stream.feed(*_frames(silence_bytes(END_SILENCE_FRAMES)))
        self.assertTrue(await wait_until(lambda: c.snapshot("listening") == [True, False], timeout=3.0))
        # The utterance already received its server final: no timer fallback.
        await asyncio.sleep(0.05)
        self.assertEqual(c.snapshot("finals"), ["句子5"])


def sim_sent_len(esc: EscapeRecognizer) -> int:
    return sum(len(x) for x in esc.sent)


# ---------------------------------------------------------------------------
# Benchmarks (generous bounds; numbers recorded for the report)
# ---------------------------------------------------------------------------


class BenchmarkTests(_AsyncVoiceTest):
    @staticmethod
    def _five_second_frames() -> list[bytes]:
        frames: list[bytes] = []
        for _ in range(3):
            frames.append(speech_bytes(30))
            frames.append(silence_bytes(END_SILENCE_FRAMES))
        frames.append(speech_bytes(14))
        frames.append(silence_bytes(END_SILENCE_FRAMES))
        return frames

    async def test_benchmark_five_second_audio_processed_faster_than_realtime(self) -> None:
        factory = StreamFactory()
        rec = FakeRecognizer()
        svc, c = self.make_service({}, vad=ThresholdVad(), recognizer=rec, stream_factory=factory)
        await svc.start()
        self.assertTrue(await wait_until(lambda: svc.asr_ready and bool(factory.created)))
        stream = factory.created[0]
        frames = self._five_second_frames()
        total_samples = sum(len(f) for f in frames) // 2
        self.assertAlmostEqual(total_samples / 16000.0, 4.99, places=2)
        t0 = time.monotonic()
        for frame in frames:
            stream.feed(frame)
        self.assertTrue(
            await wait_until(lambda: len(c.snapshot("finals")) == 4, timeout=10.0),
            f"finals={c.snapshot('finals')}",
        )
        elapsed = time.monotonic() - t0
        self.assertEqual(rec.final_calls, 4)
        self.assertEqual(c.snapshot("finals"), ["最终文本", "最终文本2", "最终文本3", "最终文本4"])
        self.assertLess(elapsed, 5.0, f"5s audio took {elapsed:.3f}s to process")
        self.assertEqual(c.snapshot("listening"), [True, False, True, False, True, False, True, False])
        timeline = c.snapshot("timeline")
        final_indices = [i for i, item in enumerate(timeline) if item[0] == "final"]
        partial_indices = [i for i, item in enumerate(timeline) if item[0] == "partial"]
        self.assertEqual(len(final_indices), 4)
        self.assertTrue(partial_indices)
        # Under burst feeding the VAD can finish utterances before their
        # partials are delivered; partials for an utterance that is no longer
        # current are intentionally dropped.  Partials for the *last*
        # utterance are always delivered before its final (FIFO callbacks).
        self.assertLess(partial_indices[-1], final_indices[-1])
        self.assertEqual(c.snapshot("partials")[-1], f"片段{rec.partial_calls}")
        print(
            f"\n[bench] 5s synthetic audio: processed in {elapsed:.3f}s "
            f"(x{4.99 / elapsed:.1f} realtime), {len(partial_indices)} partials, "
            f"{len(final_indices)} finals"
        )

    async def test_benchmark_slow_partial_does_not_stall_capture_or_reorder(self) -> None:
        factory = StreamFactory()
        rec = _ConcurrencyRecognizer(partial_delay=0.05)
        svc, c = self.make_service({}, vad=ThresholdVad(), recognizer=rec, stream_factory=factory)
        await svc.start()
        self.assertTrue(await wait_until(lambda: svc.asr_ready and bool(factory.created)))
        stream = factory.created[0]
        frames = self._five_second_frames()
        t0 = time.monotonic()
        for frame in frames:
            stream.feed(frame)
        self.assertTrue(
            await wait_until(lambda: len(c.snapshot("finals")) == 4, timeout=10.0),
            f"finals={c.snapshot('finals')}",
        )
        elapsed = time.monotonic() - t0
        self.assertEqual(rec.max_active, 1)
        self.assertEqual(rec.final_calls, 4)
        self.assertEqual(c.snapshot("finals"), ["最终文本", "最终文本2", "最终文本3", "最终文本4"])
        self.assertLess(elapsed, 8.0, f"slow partials took {elapsed:.3f}s")
        timeline = c.snapshot("timeline")
        # Listening is strictly VAD-driven: one [True, False] pair per utterance.
        self.assertEqual(c.snapshot("listening"), [True, False] * 4)
        ordered: list[str] = []
        for kind, payload in timeline:
            if kind == "final":
                ordered.append("final")
            elif kind == "partial":
                ordered.append("partial")
            elif kind == "listening" and payload is True:
                ordered.append("begin")
        # Buffered audio lets the VAD run ahead of ASR, so a later utterance can
        # begin before the previous final is delivered. ASR is a single FIFO
        # worker, so finals still arrive in utterance order and each final is
        # preceded by at least one partial of its own utterance.
        self.assertEqual(ordered.count("begin"), 4)
        self.assertEqual(ordered.count("final"), 4)
        self.assertEqual(ordered[-1], "final")
        final_positions = [i for i, k in enumerate(ordered) if k == "final"]
        partial_positions = [i for i, k in enumerate(ordered) if k == "partial"]
        self.assertTrue(partial_positions)
        self.assertLess(partial_positions[0], final_positions[0])
        print(
            f"\n[bench] 5s audio with 50ms partial inference: processed in {elapsed:.3f}s, "
            f"{rec.partial_calls} partial calls, max concurrency {rec.max_active}"
        )


class ExternalPlaybackTests(_AsyncVoiceTest):
    """TTS/external playback mutes microphone input without touching the device."""

    async def test_local_discards_audio_while_muted_and_resumes(self) -> None:
        svc, c, stream, vad, rec, factory = await self.start_local()
        self.assertFalse(svc.is_externally_muted)
        svc.set_external_playback(True)
        self.assertTrue(svc.is_externally_muted)
        self.assertEqual(svc.external_playback_reason, "tts")
        stream.feed(*_frames(speech_bytes(10)))
        stream.feed(*_frames(silence_bytes(END_SILENCE_FRAMES)))
        self.assertTrue(await wait_until(lambda: stream.reads == 10 + END_SILENCE_FRAMES, timeout=3.0))
        await asyncio.sleep(0.15)
        self.assertEqual(c.snapshot("partials"), [])
        self.assertEqual(c.snapshot("finals"), [])
        self.assertEqual(rec.partial_calls, 0)
        self.assertEqual(rec.final_calls, 0)
        self.assertFalse(svc._speaking)

        svc.set_external_playback(False)
        self.assertFalse(svc.is_externally_muted)
        stream.feed(*_frames(speech_bytes(10)))
        self.assertTrue(await wait_until(lambda: bool(c.snapshot("partials")), timeout=3.0))
        stream.feed(*_frames(silence_bytes(END_SILENCE_FRAMES)))
        self.assertTrue(await wait_until(lambda: c.snapshot("finals") == ["最终文本"], timeout=3.0))
        self.assertEqual(rec.final_calls, 1)
        self.assertEqual(rec.final_lengths, [(10 + END_SILENCE_FRAMES) * FRAME_BYTES])

    async def test_mute_mid_utterance_resets_state_and_drops_pending_final(self) -> None:
        svc, c, stream, vad, rec, factory = await self.start_local()
        stream.feed(*_frames(speech_bytes(10)))
        self.assertTrue(await wait_until(lambda: bool(c.snapshot("partials")), timeout=3.0))
        self.assertTrue(await wait_until(lambda: svc._speaking, timeout=1.0))
        partials_before = len(c.snapshot("partials"))
        svc.set_external_playback(True)
        self.assertFalse(svc._speaking)
        self.assertIsNone(svc._active_utt_id)
        stream.feed(*_frames(silence_bytes(END_SILENCE_FRAMES)))
        self.assertTrue(await wait_until(lambda: stream.reads == 10 + END_SILENCE_FRAMES, timeout=3.0))
        await asyncio.sleep(0.2)
        self.assertEqual(c.snapshot("finals"), [])
        self.assertEqual(rec.final_calls, 0)
        self.assertEqual(len(c.snapshot("partials")), partials_before)

        svc.set_external_playback(False)
        stream.feed(*_frames(speech_bytes(10)))
        self.assertTrue(await wait_until(lambda: len(c.snapshot("partials")) > partials_before, timeout=3.0))
        stream.feed(*_frames(silence_bytes(END_SILENCE_FRAMES)))
        self.assertTrue(await wait_until(lambda: c.snapshot("finals") == ["最终文本"], timeout=3.0))
        self.assertEqual(rec.final_calls, 1)
        self.assertEqual(rec.final_lengths, [(10 + END_SILENCE_FRAMES) * FRAME_BYTES])

    async def test_http_asr_ignores_audio_during_external_playback(self) -> None:
        client = FakeHttpClient()
        factory = StreamFactory()
        svc, c = self.make_service(
            {"asrMode": "http", "asrEndpoint": "https://asr.example/v1"},
            vad=ThresholdVad(),
            http_factory=lambda e, m, k: client,
            stream_factory=factory,
        )
        await svc.start()
        self.assertTrue(await wait_until(lambda: svc.asr_ready and bool(factory.created)))
        stream = factory.created[0]
        svc.set_external_playback(True)
        stream.feed(*_frames(speech_bytes(10) + silence_bytes(END_SILENCE_FRAMES)))
        self.assertTrue(await wait_until(lambda: stream.reads == 10 + END_SILENCE_FRAMES, timeout=3.0))
        await asyncio.sleep(0.15)
        self.assertEqual(client.calls, 0)
        self.assertEqual(c.snapshot("finals"), [])
        svc.set_external_playback(False)
        stream.feed(*_frames(speech_bytes(10) + silence_bytes(END_SILENCE_FRAMES)))
        self.assertTrue(await wait_until(lambda: c.snapshot("finals") == ["远程1"], timeout=3.0))
        self.assertEqual(client.calls, 1)

    async def test_realtime_ignores_audio_and_late_events_during_mute(self) -> None:
        svc, c, stream, esc, factory = await self.start_realtime(final_timeout=0.5)
        stream.feed(*_frames(speech_bytes(10) + silence_bytes(END_SILENCE_FRAMES)))
        self.assertTrue(await wait_until(lambda: esc.commits == 1, timeout=3.0))
        total = (10 + END_SILENCE_FRAMES) * FRAME_BYTES
        self.assertTrue(await wait_until(lambda: sum(len(x) for x in esc.sent) == total, timeout=3.0))
        svc.set_external_playback(True)
        # Late server events for the pre-mute utterance are discarded.
        esc.on_final("旧文本")
        esc.on_partial("旧片段")
        # New microphone frames during TTS are dropped, never sent upstream.
        stream.feed(*_frames(speech_bytes(10) + silence_bytes(END_SILENCE_FRAMES)))
        self.assertTrue(await wait_until(lambda: stream.reads == 2 * (10 + END_SILENCE_FRAMES), timeout=3.0))
        await asyncio.sleep(0.3)
        self.assertEqual(c.snapshot("finals"), [])
        self.assertEqual(c.snapshot("partials"), [])
        self.assertEqual(esc.commits, 1)
        self.assertEqual(sum(len(x) for x in esc.sent), total)

        svc.set_external_playback(False)
        # Late events after resume but before a fresh utterance stay dropped.
        esc.on_final("旧文本迟到")
        esc.on_partial("旧片段迟到")
        await asyncio.sleep(0.1)
        self.assertEqual(c.snapshot("finals"), [])
        self.assertEqual(c.snapshot("partials"), [])
        stream.feed(*_frames(speech_bytes(10) + silence_bytes(END_SILENCE_FRAMES)))
        self.assertTrue(
            await wait_until(
                lambda: esc.commits == 2 and sum(len(x) for x in esc.sent) > total,
                timeout=3.0,
            )
        )
        esc.on_partial("新片段")
        esc.on_final("新文本")
        self.assertTrue(await wait_until(lambda: c.snapshot("finals") == ["新文本"], timeout=3.0))
        self.assertEqual(c.snapshot("partials"), ["新片段"])
        await asyncio.sleep(0.25)
        self.assertEqual(c.snapshot("finals"), ["新文本"])

    async def test_external_playback_state_survives_service_restart(self) -> None:
        factory = StreamFactory()
        svc, c = self.make_service({}, vad=ThresholdVad(), recognizer=FakeRecognizer(), stream_factory=factory)
        svc.set_external_playback(True, reason="tts")
        await svc.start()
        self.assertTrue(
            await wait_until(lambda: svc.asr_ready and len(factory.created) == 1 and factory.created[0].started)
        )
        self.assertTrue(svc.is_externally_muted)
        stream = factory.created[0]
        stream.feed(*_frames(speech_bytes(10) + silence_bytes(END_SILENCE_FRAMES)))
        self.assertTrue(await wait_until(lambda: stream.reads == 10 + END_SILENCE_FRAMES, timeout=3.0))
        await asyncio.sleep(0.1)
        self.assertEqual(c.snapshot("finals"), [])
        await svc.stop()
        self.assertTrue(svc.is_externally_muted)
        await svc.start()
        self.assertTrue(
            await wait_until(lambda: svc.asr_ready and len(factory.created) == 2 and factory.created[1].started)
        )
        stream2 = factory.created[1]
        stream2.feed(*_frames(speech_bytes(10) + silence_bytes(END_SILENCE_FRAMES)))
        self.assertTrue(await wait_until(lambda: stream2.reads == 10 + END_SILENCE_FRAMES, timeout=3.0))
        await asyncio.sleep(0.1)
        self.assertEqual(c.snapshot("finals"), [])
        svc.set_external_playback(False)
        stream2.feed(*_frames(speech_bytes(10) + silence_bytes(END_SILENCE_FRAMES)))
        self.assertTrue(await wait_until(lambda: c.snapshot("finals") == ["最终文本"], timeout=3.0))

    async def test_set_external_playback_is_idempotent_and_thread_safe(self) -> None:
        svc, c = self.make_service({}, vad=ThresholdVad(), recognizer=FakeRecognizer(), stream_factory=StreamFactory())
        svc.set_external_playback(True)
        epoch = svc._mute_epoch
        svc.set_external_playback(True, reason="other")
        self.assertEqual(svc._mute_epoch, epoch)
        self.assertEqual(svc.external_playback_reason, "other")
        worker = threading.Thread(target=svc.set_external_playback, args=(False,), kwargs={"reason": "done"})
        worker.start()
        worker.join(2.0)
        self.assertFalse(worker.is_alive())
        self.assertFalse(svc.is_externally_muted)
        self.assertGreater(svc._mute_epoch, epoch)
        await svc.stop()


if __name__ == "__main__":
    unittest.main()
