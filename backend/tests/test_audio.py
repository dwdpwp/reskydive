"""Tests for ``app.audio``: pure helpers, VAD segmentation, HTTP ASR and the
:class:`~app.audio.VoiceService` pipeline (local, remote and realtime modes).

The tests never touch a real microphone, real models or the network: capture is
simulated through ``_stream_factory``, model loading through the
``_build_vad`` / ``_build_recognizer`` / ``_build_http_client`` /
``_build_realtime_connection`` seams, and HTTP through ``httpx.MockTransport`` or
a fake client.
"""

from __future__ import annotations

import asyncio
import http.server
import io
import json
import os
import queue
import shutil
import tempfile
import threading
import time
import unittest
import urllib.error
import wave
from pathlib import Path
from typing import Any, Callable
from unittest import mock

import httpx
import numpy as np

from app import audio
from app.audio import (
    SAMPLE_RATE,
    AsrError,
    AudioConfigError,
    DownloadCancelled,
    DownloadError,
    EnergyVad,
    HttpAsrClient,
    LocalRecognizer,
    UtteranceAction,
    VadError,
    VadSegmenter,
    VoiceService,
    _extract_transcript,
    _validate_http_endpoint,
    download_file,
    float_samples_to_pcm16,
    pcm16_to_float_samples,
    pcm16_to_wav,
    resolve_sensevoice_dir,
    resolve_silero_path,
    resolve_voice_target,
    rms_level,
    samples_to_wav,
    sensevoice_candidates,
    voice_disabled_by_env,
)

FRAME_SAMPLES = audio.FRAME_SAMPLES  # 512
FRAME_BYTES = FRAME_SAMPLES * 2
WINDOW = FRAME_SAMPLES
SPEECH = np.full(WINDOW, 6000, dtype=np.int16)
SILENCE = np.zeros(WINDOW, dtype=np.int16)


def speech_bytes(n: int = 1) -> bytes:
    return SPEECH.tobytes() * n


def silence_bytes(n: int = 1) -> bytes:
    return SILENCE.tobytes() * n


def write_sensevoice(root: str | Path) -> Path:
    """Create a fake SenseVoice model dir under ``root/data/models/sensevoice``."""
    model_dir = Path(root) / "data" / "models" / "sensevoice"
    model_dir.mkdir(parents=True, exist_ok=True)
    (model_dir / "model.int8.onnx").write_bytes(b"fake-onnx")
    (model_dir / "tokens.txt").write_text("a\nb\n", encoding="utf-8")
    return model_dir


def base_voice(**overrides: Any) -> dict[str, Any]:
    voice: dict[str, Any] = {
        "enabled": True,
        "asrMode": "local",
        "language": "",
        "asrEndpoint": "",
        "asrModel": "",
        "asrKey": "",
        "realtimeProvider": "off",
    }
    voice.update(overrides)
    return voice


def remove_tree(path: str | Path) -> None:
    """Best-effort rmtree with retries for Windows file-handle release races."""
    target = Path(path)
    for _ in range(15):
        if not target.exists():
            return
        try:
            shutil.rmtree(target)
            return
        except OSError:
            time.sleep(0.15)
    shutil.rmtree(target, ignore_errors=True)


class EnvGuard:
    """Snapshot/restore all ``RESKYDIVE_*`` environment variables around a test.

    Audio tests avoid importing ``tests.util`` because that module pulls in the
    whole agent stack; only environment isolation is needed here.
    """

    def __init__(self) -> None:
        self._saved = {k: v for k, v in os.environ.items() if k.startswith("RESKYDIVE_")}

    def restore(self) -> None:
        for key in [k for k in os.environ if k.startswith("RESKYDIVE_")]:
            if key not in self._saved:
                os.environ.pop(key, None)
        os.environ.update(self._saved)


async def wait_until(pred: Callable[[], bool], timeout: float = 5.0, interval: float = 0.01) -> bool:
    """Poll ``pred`` until true or the timeout elapses (asyncio-friendly)."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return True
        await asyncio.sleep(interval)
    return pred()


# ---------------------------------------------------------------------------
# Pure helpers
# ---------------------------------------------------------------------------


class PureHelpersTests(unittest.TestCase):
    def test_rms_level_silence(self) -> None:
        rms, level = rms_level(np.zeros(512, dtype=np.float32))
        self.assertEqual((rms, level), (0.0, 0.0))

    def test_rms_level_empty(self) -> None:
        self.assertEqual(rms_level(np.zeros(0, dtype=np.float32)), (0.0, 0.0))

    def test_rms_level_full_scale(self) -> None:
        rms, level = rms_level(np.ones(512, dtype=np.float32))
        self.assertAlmostEqual(rms, 1.0, places=6)
        self.assertEqual(level, 1.0)

    def test_rms_level_soft_signal_is_proportional(self) -> None:
        rms, level = rms_level(np.full(100, 0.04, dtype=np.float32))
        self.assertAlmostEqual(rms, 0.04, places=5)
        self.assertAlmostEqual(level, 0.5, places=3)

    def test_rms_level_clamps_level_to_one(self) -> None:
        _, level = rms_level(np.full(10, 0.5, dtype=np.float32))
        self.assertEqual(level, 1.0)

    def test_float_pcm16_roundtrip(self) -> None:
        samples = np.array([0.0, 0.25, -0.25, 0.5, -0.5], dtype=np.float32)
        pcm = float_samples_to_pcm16(samples)
        self.assertEqual(len(pcm), len(samples) * 2)
        back = pcm16_to_float_samples(pcm)
        np.testing.assert_allclose(back, samples, atol=1e-3)

    def test_float_pcm16_clips_out_of_range(self) -> None:
        pcm = float_samples_to_pcm16(np.array([2.0, -2.0], dtype=np.float32))
        np.testing.assert_array_equal(np.frombuffer(pcm, dtype="<i2"), np.array([32767, -32767], dtype="<i2"))

    def test_pcm16_to_float_empty(self) -> None:
        out = pcm16_to_float_samples(b"")
        self.assertEqual(out.size, 0)
        self.assertEqual(out.dtype, np.float32)

    def test_pcm16_to_wav_header_and_rate(self) -> None:
        pcm = speech_bytes(2)
        wav = pcm16_to_wav(pcm, rate=16000)
        self.assertTrue(wav.startswith(b"RIFF"))
        with wave.open(io.BytesIO(wav), "rb") as w:
            self.assertEqual(w.getnchannels(), 1)
            self.assertEqual(w.getsampwidth(), 2)
            self.assertEqual(w.getframerate(), 16000)
            self.assertEqual(w.readframes(w.getnframes()), pcm)

    def test_samples_to_wav_default_rate(self) -> None:
        wav = samples_to_wav(np.zeros(10, dtype=np.float32))
        with wave.open(io.BytesIO(wav), "rb") as w:
            self.assertEqual(w.getframerate(), SAMPLE_RATE)
            self.assertEqual(w.getnframes(), 10)

    def test_voice_disabled_by_env(self) -> None:
        guard = EnvGuard()
        self.addCleanup(guard.restore)
        for value in ("1", "true", "YES", "on"):
            os.environ["RESKYDIVE_DISABLE_VOICE"] = value
            self.assertTrue(voice_disabled_by_env(), value)
        for value in ("0", "false", "", "no"):
            os.environ["RESKYDIVE_DISABLE_VOICE"] = value
            self.assertFalse(voice_disabled_by_env(), value)
        os.environ.pop("RESKYDIVE_DISABLE_VOICE", None)
        self.assertFalse(voice_disabled_by_env())


class ResolveTargetTests(unittest.TestCase):
    def test_local_defaults(self) -> None:
        self.assertEqual(resolve_voice_target({}), ("local", "local"))
        self.assertEqual(resolve_voice_target({"asrMode": "local"}), ("local", "local"))
        self.assertEqual(resolve_voice_target({"asrMode": "  "}), ("local", "local"))

    def test_http_and_remote_are_remote(self) -> None:
        self.assertEqual(resolve_voice_target({"asrMode": "http"}), ("remote", "http"))
        self.assertEqual(resolve_voice_target({"asrMode": "remote"}), ("remote", "http"))
        self.assertEqual(resolve_voice_target({"asrMode": "HTTP"}), ("remote", "http"))

    def test_remote_with_provider_off(self) -> None:
        self.assertEqual(
            resolve_voice_target({"asrMode": "remote", "realtimeProvider": "off"}),
            ("remote", "http"),
        )

    def test_realtime_requested_overrides_http(self) -> None:
        for provider in ("stream", "openai-realtime", "gemini-live"):
            self.assertEqual(
                resolve_voice_target({"asrMode": "http", "realtimeProvider": provider}),
                ("remote", provider),
            )

    def test_realtime_requested_overrides_local(self) -> None:
        self.assertEqual(
            resolve_voice_target({"asrMode": "local", "realtimeProvider": "openai-realtime"}),
            ("remote", "openai-realtime"),
        )

    def test_legacy_enabled_flag_requires_provider(self) -> None:
        with self.assertRaises(AudioConfigError) as ctx:
            resolve_voice_target({"realtimeProvider": "off", "realtimeEnabled": True})
        self.assertIn("realtimeProvider", str(ctx.exception))

    def test_legacy_enabled_flag_with_provider(self) -> None:
        self.assertEqual(
            resolve_voice_target({"realtimeProvider": "stream", "realtimeEnabled": True}),
            ("remote", "stream"),
        )

    def test_unknown_realtime_provider_rejected(self) -> None:
        with self.assertRaises(AudioConfigError) as ctx:
            resolve_voice_target({"realtimeProvider": "deepgram"})
        self.assertIn("deepgram", str(ctx.exception))

    def test_noted_legacy_provider_is_accepted(self) -> None:
        # "openai"/"gemini" are accepted by realtime_requested for legacy configs;
        # resolve_voice_target normalises them to realtime providers.
        mode, provider = resolve_voice_target({"realtimeProvider": "openai"})
        self.assertEqual(mode, "remote")
        self.assertIn(provider, ("openai-realtime", "openai"))

    def test_unknown_asr_mode_rejected(self) -> None:
        with self.assertRaises(AudioConfigError) as ctx:
            resolve_voice_target({"asrMode": "bogus"})
        self.assertIn("bogus", str(ctx.exception))

    def test_realtime_provider_none_is_off(self) -> None:
        self.assertEqual(
            resolve_voice_target({"asrMode": "remote", "realtimeProvider": None}),
            ("remote", "http"),
        )


class ExtractTranscriptTests(unittest.TestCase):
    def test_plain_string(self) -> None:
        self.assertEqual(_extract_transcript("hello"), "hello")

    def test_dict_text(self) -> None:
        self.assertEqual(_extract_transcript({"text": "hello"}), "hello")

    def test_dict_result(self) -> None:
        self.assertEqual(_extract_transcript({"result": "hi"}), "hi")

    def test_dict_transcript(self) -> None:
        self.assertEqual(_extract_transcript({"transcript": "yo"}), "yo")

    def test_nested_data(self) -> None:
        self.assertEqual(_extract_transcript({"data": {"text": "nested"}}), "nested")

    def test_choices_message_content(self) -> None:
        payload = {"choices": [{"message": {"content": "from-choices"}}]}
        self.assertEqual(_extract_transcript(payload), "from-choices")

    def test_choices_text(self) -> None:
        self.assertEqual(_extract_transcript({"choices": [{"text": "plain"}]}), "plain")

    def test_unknown_payload_is_empty(self) -> None:
        self.assertEqual(_extract_transcript({"foo": "bar"}), "")
        self.assertEqual(_extract_transcript(None), "")

    def test_non_string_value_coerced(self) -> None:
        self.assertEqual(_extract_transcript({"text": 42}), "42")


class EndpointValidationTests(unittest.TestCase):
    def test_empty_rejected(self) -> None:
        with self.assertRaises(AudioConfigError):
            _validate_http_endpoint("")

    def test_relative_rejected(self) -> None:
        with self.assertRaises(AudioConfigError):
            _validate_http_endpoint("/v1/audio")

    def test_ftp_rejected(self) -> None:
        with self.assertRaises(AudioConfigError):
            _validate_http_endpoint("ftp://example.com/asr")

    def test_http_ok(self) -> None:
        self.assertEqual(
            _validate_http_endpoint(" http://127.0.0.1:8000/v1 "),
            "http://127.0.0.1:8000/v1",
        )

    def test_https_ok(self) -> None:
        self.assertEqual(
            _validate_http_endpoint("https://api.example.com/v1/audio/transcriptions"),
            "https://api.example.com/v1/audio/transcriptions",
        )


class ResolveModelPathTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="reskydive-models-")
        self.guard = EnvGuard()
        self.addCleanup(self.guard.restore)
        self.addCleanup(remove_tree, self.tmp)
        for key in (
            "RESKYDIVE_DISABLE_VOICE",
            "RESKYDIVE_SENSEVOICE_DIR",
            "RESKYDIVE_MODEL_DIR",
            "RESKYDIVE_VAD_PATH",
            "RESKYDIVE_SILERO_PATH",
            "RESKYDIVE_DATA_DIR",
            "RESKYDIVE_RESOURCES_DIR",
        ):
            os.environ.pop(key, None)

    def test_no_hardcoded_drive_path(self) -> None:
        source = Path(audio.__file__).read_text(encoding="utf-8")
        self.assertNotIn("D:/MiniSkydive-Windows", source)
        self.assertNotIn("D:\\MiniSkydive-Windows", source)
        self.assertNotIn("MiniSkydive", source)

    def test_silero_env_file(self) -> None:
        model = Path(self.tmp) / "custom-vad.onnx"
        model.write_bytes(b"x")
        os.environ["RESKYDIVE_VAD_PATH"] = str(model)
        self.assertEqual(resolve_silero_path(), model)

    def test_silero_env_directory(self) -> None:
        directory = Path(self.tmp) / "vad-dir"
        directory.mkdir()
        model = directory / "silero_vad.onnx"
        model.write_bytes(b"x")
        os.environ["RESKYDIVE_VAD_PATH"] = str(directory)
        self.assertEqual(resolve_silero_path(), model)

    def test_silero_legacy_env(self) -> None:
        model = Path(self.tmp) / "legacy" / "silero_vad.onnx"
        model.parent.mkdir()
        model.write_bytes(b"x")
        os.environ["RESKYDIVE_SILERO_PATH"] = str(model.parent)
        self.assertEqual(resolve_silero_path(), model)

    def test_silero_resources_dir(self) -> None:
        resources = Path(self.tmp) / "resources"
        (resources / "models").mkdir(parents=True)
        model = resources / "models" / "silero_vad.onnx"
        model.write_bytes(b"x")
        os.environ["RESKYDIVE_RESOURCES_DIR"] = str(resources)
        self.assertEqual(resolve_silero_path(), model)

    def test_silero_missing_returns_none(self) -> None:
        os.environ["RESKYDIVE_RESOURCES_DIR"] = str(Path(self.tmp) / "empty")
        os.environ["RESKYDIVE_DATA_DIR"] = str(Path(self.tmp) / "data")
        # cwd may ship a real bundled model only in packaging; in a source
        # checkout there is none, so the result is either None or an existing file.
        found = resolve_silero_path()
        if found is not None:
            self.assertTrue(found.is_file())

    def test_sensevoice_candidates_include_env_and_data(self) -> None:
        custom = Path(self.tmp) / "custom-sv"
        os.environ["RESKYDIVE_SENSEVOICE_DIR"] = str(custom)
        data_dir = Path(self.tmp) / "data"
        candidates = sensevoice_candidates(data_dir)
        self.assertEqual(candidates[0], custom)
        self.assertIn(data_dir / "models" / "sensevoice", candidates)

    def test_sensevoice_resolve_existing_in_data_dir(self) -> None:
        data_dir = Path(self.tmp) / "data"
        model_dir = data_dir / "models" / "sensevoice"
        model_dir.mkdir(parents=True)
        (model_dir / "model.int8.onnx").write_bytes(b"m")
        (model_dir / "tokens.txt").write_text("t", encoding="utf-8")
        resolved, found = resolve_sensevoice_dir(data_dir)
        self.assertEqual(resolved, model_dir)
        self.assertTrue(found)

    def test_sensevoice_resolve_incomplete_falls_back_to_default(self) -> None:
        data_dir = Path(self.tmp) / "data"
        model_dir = data_dir / "models" / "sensevoice"
        model_dir.mkdir(parents=True)
        (model_dir / "tokens.txt").write_text("t", encoding="utf-8")
        resolved, found = resolve_sensevoice_dir(data_dir)
        self.assertFalse(found)
        self.assertEqual(resolved, model_dir)

    def test_sensevoice_resolve_env_dir(self) -> None:
        env_dir = Path(self.tmp) / "env-sv"
        env_dir.mkdir()
        (env_dir / "model.int8.onnx").write_bytes(b"m")
        (env_dir / "tokens.txt").write_text("t", encoding="utf-8")
        os.environ["RESKYDIVE_SENSEVOICE_DIR"] = str(env_dir)
        resolved, found = resolve_sensevoice_dir(Path(self.tmp) / "data")
        self.assertEqual(resolved, env_dir)
        self.assertTrue(found)

    def test_sensevoice_resolve_legacy_env(self) -> None:
        env_dir = Path(self.tmp) / "legacy-sv"
        env_dir.mkdir()
        (env_dir / "model.int8.onnx").write_bytes(b"m")
        (env_dir / "tokens.txt").write_text("t", encoding="utf-8")
        os.environ["RESKYDIVE_MODEL_DIR"] = str(env_dir)
        resolved, found = resolve_sensevoice_dir(Path(self.tmp) / "data")
        self.assertEqual(resolved, env_dir)
        self.assertTrue(found)


# ---------------------------------------------------------------------------
# VadSegmenter
# ---------------------------------------------------------------------------


class VadSegmenterTests(unittest.TestCase):
    def _ramp_window(self, index: int) -> bytes:
        return np.full(WINDOW, 1000 + index, dtype=np.int16).tobytes()

    def test_defaults(self) -> None:
        seg = VadSegmenter()
        self.assertEqual(seg.end_silence_windows, 13)
        self.assertEqual(seg.min_speech_windows, 2)
        self.assertFalse(seg.active)
        self.assertIsNone(seg.current_utterance_id)

    def test_single_speech_window_does_not_begin(self) -> None:
        seg = VadSegmenter()
        self.assertEqual(seg.push(speech_bytes(), True), [])
        self.assertFalse(seg.active)
        self.assertIsNone(seg.current_utterance_id)

    def test_two_speech_windows_begin_with_both_windows(self) -> None:
        seg = VadSegmenter()
        self.assertEqual(seg.push(speech_bytes(), True), [])
        actions = seg.push(speech_bytes(), True)
        self.assertEqual([a.kind for a in actions], ["begin"])
        self.assertEqual(actions[0].utt_id, 1)
        self.assertEqual(len(actions[0].audio), 2 * FRAME_BYTES)
        self.assertTrue(seg.active)
        self.assertEqual(seg.current_utterance_id, 1)

    def test_brief_noise_resets_streak(self) -> None:
        seg = VadSegmenter()
        for _ in range(5):
            self.assertEqual(seg.push(speech_bytes(), True), [])
            self.assertEqual(seg.push(silence_bytes(), False), [])
        self.assertFalse(seg.active)

    def test_full_utterance_lifecycle_and_partials(self) -> None:
        seg = VadSegmenter()
        kinds: list[str] = []
        by_utt: list[tuple[str, int]] = []
        end_audio = b""
        begin_id = None
        for _ in range(31):
            for act in seg.push(speech_bytes(), True):
                kinds.append(act.kind)
                by_utt.append((act.kind, act.utt_id))
                if act.kind == "begin":
                    begin_id = act.utt_id
        self.assertEqual(kinds[0], "begin")
        self.assertEqual(kinds.count("begin"), 1)
        self.assertEqual(kinds.count("end"), 0)
        self.assertEqual(kinds.count("partial"), 3)
        self.assertEqual(kinds.count("frame"), 29)
        self.assertEqual(len(kinds), 33)
        self.assertTrue(seg.active)
        for _ in range(12):
            actions = seg.push(silence_bytes(), False)
            self.assertNotIn("end", [a.kind for a in actions])
        actions = seg.push(silence_bytes(), False)
        self.assertIn("end", [a.kind for a in actions])
        end = [a for a in actions if a.kind == "end"][0]
        end_audio = end.audio
        self.assertEqual(end.utt_id, begin_id)
        self.assertEqual(len(end_audio), 44 * FRAME_BYTES)
        self.assertFalse(seg.active)
        self.assertEqual(seg.push(silence_bytes(), False), [])

    def test_partials_are_ordered_and_cover_utterance(self) -> None:
        seg = VadSegmenter()
        partials: list[UtteranceAction] = []
        for i in range(31):
            actions = seg.push(self._ramp_window(i), True)
            partials.extend(a for a in actions if a.kind == "partial")
        self.assertEqual([len(p.audio) // 2 for p in partials], [5120, 10240, 15360])
        for p in partials:
            self.assertEqual(p.utt_id, 1)

    def test_partial_audio_is_prefix_of_final(self) -> None:
        seg = VadSegmenter()
        partials: list[bytes] = []
        final = b""
        for i in range(31):
            for act in seg.push(self._ramp_window(i), True):
                if act.kind == "partial":
                    partials.append(act.audio)
        for i in range(31, 50):
            for act in seg.push(self._ramp_window(i), False):
                if act.kind == "end":
                    final = act.audio
        self.assertTrue(final)
        for partial in partials:
            self.assertTrue(final.startswith(partial))

    def test_final_audio_includes_silence_tail(self) -> None:
        seg = VadSegmenter()
        for _ in range(5):
            seg.push(speech_bytes(), True)
        actions: list[UtteranceAction] = []
        for i in range(13):
            actions.extend(seg.push(self._ramp_window(100 + i), False))
        end = [a for a in actions if a.kind == "end"][0]
        self.assertEqual(len(end.audio), 18 * FRAME_BYTES)
        # The final window is the 13th silence window (index 12 -> ramp 112).
        self.assertEqual(end.audio[-FRAME_BYTES:], self._ramp_window(112))

    def test_partial_interval_configurable(self) -> None:
        seg = VadSegmenter(partial_interval_s=0.1, min_partial_s=0.1)
        sizes: list[int] = []
        for _ in range(25):
            for act in seg.push(speech_bytes(), True):
                if act.kind == "partial":
                    sizes.append(len(act.audio) // 2)
        # begin has 1024 samples; partials at 2048, 4096, 6144, 8192, 10240...
        self.assertGreaterEqual(len(sizes), 2)
        self.assertEqual(sizes[0], 2048)
        diffs = {b - a for a, b in zip(sizes, sizes[1:])}
        self.assertEqual(diffs, {2048})

    def test_min_partial_s_prevents_early_partials(self) -> None:
        seg = VadSegmenter(min_partial_s=1.0, partial_interval_s=0.01)
        partials = 0
        for _ in range(28):  # 14336 samples < 16000
            partials += sum(1 for a in seg.push(speech_bytes(), True) if a.kind == "partial")
        self.assertEqual(partials, 0)
        for _ in range(4):  # reaches 16384 >= 16000
            partials += sum(1 for a in seg.push(speech_bytes(), True) if a.kind == "partial")
        self.assertGreaterEqual(partials, 1)

    def test_min_speech_threshold(self) -> None:
        seg = VadSegmenter(min_speech_s=0.1)  # 4 windows
        self.assertEqual(seg.min_speech_windows, 4)
        actions = []
        for _ in range(3):
            actions.extend(seg.push(speech_bytes(), True))
        self.assertEqual(actions, [])
        actions = seg.push(speech_bytes(), True)
        self.assertEqual([a.kind for a in actions], ["begin"])
        # The begin event carries the preroll (lookback+1 = 3 windows here).
        self.assertEqual(len(actions[0].audio), 3 * FRAME_BYTES)

    def test_min_speech_short_burst_is_discarded(self) -> None:
        seg = VadSegmenter(min_speech_s=0.1)
        for _ in range(3):
            seg.push(speech_bytes(), True)
        for _ in range(20):
            self.assertEqual(seg.push(silence_bytes(), False), [])
        self.assertFalse(seg.active)

    def test_min_silence_zero_still_requires_one_window(self) -> None:
        seg = VadSegmenter(min_silence_s=0.0)
        self.assertEqual(seg.end_silence_windows, 1)
        seg.push(speech_bytes(), True)
        seg.push(speech_bytes(), True)
        actions = seg.push(silence_bytes(), False)
        self.assertIn("end", [a.kind for a in actions])

    def test_min_silence_custom_one_window(self) -> None:
        seg = VadSegmenter(min_silence_s=0.016)
        self.assertEqual(seg.end_silence_windows, 1)
        seg.push(speech_bytes(), True)
        seg.push(speech_bytes(), True)
        end_actions = [a for a in seg.push(silence_bytes(), False) if a.kind == "end"]
        self.assertEqual(len(end_actions), 1)

    def test_max_utterance_forces_end(self) -> None:
        # max_utterance_s=0.1 -> 1600 samples / 3200 bytes, but audio is only
        # checked at whole-window boundaries, so an utterance ends on the
        # first window push that reaches >=3200 bytes: 4 windows = 2048 samples.
        seg = VadSegmenter(max_utterance_s=0.1)
        kinds: list[str] = []
        for _ in range(10):
            kinds.extend(a.kind for a in seg.push(speech_bytes(), True))
        self.assertEqual(kinds.count("end"), 2)
        self.assertIn("begin", kinds)
        lengths: list[int] = []
        seg2 = VadSegmenter(max_utterance_s=0.1)
        for _ in range(10):
            for a in seg2.push(speech_bytes(), True):
                if a.kind == "end":
                    lengths.append(len(a.audio) // 2)
        self.assertEqual(lengths, [2048, 2048])

    def test_new_utterance_after_forced_end(self) -> None:
        seg = VadSegmenter(max_utterance_s=0.1)
        for _ in range(4):
            seg.push(speech_bytes(), True)
        self.assertFalse(seg.active)
        # One speech window is not enough to begin (min_speech_s=0.064 = 2).
        self.assertEqual(seg.push(speech_bytes(), True), [])
        actions = seg.push(speech_bytes(), True)
        self.assertEqual([a.kind for a in actions], ["begin"])
        self.assertEqual(actions[0].utt_id, 2)

    def test_end_then_new_utterance_increments_id(self) -> None:
        seg = VadSegmenter(min_silence_s=0.016)
        seg.push(speech_bytes(), True)
        begin1 = seg.push(speech_bytes(), True)[0]
        seg.push(silence_bytes(), False)
        seg.push(speech_bytes(), True)
        begin2 = seg.push(speech_bytes(), True)[0]
        self.assertEqual(begin1.utt_id, 1)
        self.assertEqual(begin2.utt_id, 2)

    def test_reset_clears_active_utterance(self) -> None:
        seg = VadSegmenter()
        seg.push(speech_bytes(), True)
        seg.push(speech_bytes(), True)
        self.assertTrue(seg.active)
        seg.reset()
        self.assertFalse(seg.active)
        self.assertIsNone(seg.current_utterance_id)
        # No stray end for the abandoned utterance.
        for _ in range(20):
            self.assertEqual(seg.push(silence_bytes(), False), [])
        self.assertFalse(seg.active)

    def test_reset_keeps_utterance_ids_monotonic(self) -> None:
        seg = VadSegmenter()
        seg.push(speech_bytes(), True)
        seg.push(speech_bytes(), True)
        seg.reset()
        seg.push(speech_bytes(), True)
        actions = seg.push(speech_bytes(), True)
        self.assertEqual(actions[0].utt_id, 2)

    def test_push_accepts_short_last_window(self) -> None:
        seg = VadSegmenter()
        seg.push(self._ramp_window(0), True)
        seg.push(self._ramp_window(1), True)
        short = self._ramp_window(2)[:100]
        actions = seg.push(short, True)
        self.assertEqual([a.kind for a in actions], ["frame"])
        self.assertEqual(actions[0].audio, short)

    def test_action_is_frozen_dataclass(self) -> None:
        action = UtteranceAction("frame", 1, b"x")
        with self.assertRaises(Exception):
            action.kind = "end"  # type: ignore[misc]

    def test_lookback_override(self) -> None:
        seg = VadSegmenter(lookback_windows=4, min_speech_s=0.064)
        for _ in range(3):
            seg.push(silence_bytes(), False)
        actions = []
        for index in range(4):
            actions.extend(seg.push(self._ramp_window(index), True))
        begin = [a for a in actions if a.kind == "begin"][0]
        # The preroll keeps at most lookback_windows + 1 = 5 windows; with 3
        # leading silences and 2 speech windows at begin, plus the 2 speech
        # windows that follow, the begin payload is 5 windows and the utterance
        # reaches 7 windows before VAD end.
        self.assertEqual(len(begin.audio), 5 * FRAME_BYTES)
        for _ in range(13):
            actions.extend(seg.push(silence_bytes(), False))
        end = [a for a in actions if a.kind == "end"][0]
        self.assertEqual(len(end.audio), 20 * FRAME_BYTES)


# ---------------------------------------------------------------------------
# EnergyVad fallback
# ---------------------------------------------------------------------------


class EnergyVadTests(unittest.TestCase):
    def test_process_empty(self) -> None:
        self.assertEqual(EnergyVad().process(b""), [])

    def test_partial_window_buffered_until_complete(self) -> None:
        vad = EnergyVad()
        half = speech_bytes()[: FRAME_BYTES // 2]
        self.assertEqual(vad.process(half), [])
        self.assertEqual(vad.process(half), [True])

    def test_loud_window_is_speech(self) -> None:
        vad = EnergyVad()
        self.assertEqual(vad.process(speech_bytes()), [True])

    def test_silence_is_not_speech(self) -> None:
        vad = EnergyVad()
        flags = []
        for _ in range(20):
            flags.extend(vad.process(silence_bytes()))
        self.assertFalse(any(flags))

    def test_flags_per_window_for_large_chunk(self) -> None:
        vad = EnergyVad()
        chunk = speech_bytes(3) + silence_bytes(2)
        flags = vad.process(chunk)
        self.assertEqual(flags, [True, True, True, False, False])

    def test_contains_noise_floor_adaptive(self) -> None:
        vad = EnergyVad(min_threshold=0.02)
        rng = np.random.default_rng(7)
        # Quiet hiss below the minimum threshold must not trigger speech.
        quiet = (rng.standard_normal(WINDOW) * 50).astype(np.int16)
        for _ in range(30):
            self.assertEqual(vad.process(quiet.tobytes()), [False])

    def test_reset_clears_pending(self) -> None:
        vad = EnergyVad()
        half = speech_bytes()[: FRAME_BYTES // 2]
        vad.process(half)
        vad.reset()
        self.assertEqual(vad.process(silence_bytes()), [False])

    def test_close_resets(self) -> None:
        vad = EnergyVad()
        vad.close()
        self.assertEqual(vad.process(speech_bytes()), [True])


# ---------------------------------------------------------------------------
# download_file
# ---------------------------------------------------------------------------


class _FakeResponse:
    def __init__(self, payload: bytes = b"", *, length: int | None = None, chunks: list[bytes] | None = None):
        self._chunks = list(chunks) if chunks is not None else [payload]
        self._pos = 0
        self.headers = {"Content-Length": str(len(payload) if length is None else length)}
        self.status = 200
        self.reason = "OK"
        self.closed = False

    def __enter__(self) -> "_FakeResponse":
        return self

    def __exit__(self, *exc: Any) -> bool:
        self.close()
        return False

    def read(self, amt: int | None = None) -> bytes:
        if not self._chunks:
            return b""
        chunk = self._chunks.pop(0)
        if amt is None or amt <= 0 or amt >= len(chunk):
            return chunk
        self._chunks.insert(0, chunk[amt:])
        return chunk[:amt]

    def close(self) -> None:
        self.closed = True


class DownloadFileTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="reskydive-dl-")
        self.addCleanup(remove_tree, self.tmp)
        self.dest = Path(self.tmp) / "models" / "model.bin"

    def _patch(self, side_effect: Callable[..., Any], **kwargs: Any) -> Any:
        return mock.patch("urllib.request.urlopen", side_effect=side_effect, **kwargs)

    def test_writes_file_and_reports_progress(self) -> None:
        payload = b"x" * 1000
        seen: list[tuple[int, int]] = []
        calls: list[tuple[str, float]] = []

        def opener(req: Any, timeout: float = 0) -> _FakeResponse:
            calls.append((req.full_url, timeout))
            return _FakeResponse(payload)

        with self._patch(opener):
            result = download_file(
                "https://example.com/model.bin?sig=secret",
                self.dest,
                progress=lambda d, t: seen.append((d, t)),
                timeout=3.0,
                chunk_size=256,
                retries=0,
            )
        self.assertEqual(result, self.dest)
        self.assertEqual(self.dest.read_bytes(), payload)
        self.assertFalse(self.dest.with_name(self.dest.name + ".part").exists())
        self.assertEqual(seen[-1], (1000, 1000))
        self.assertEqual(seen[0], (256, 1000))
        self.assertEqual(len(seen), 4)
        self.assertEqual(calls[0][1], 3.0)

    def test_mkdir_parent(self) -> None:
        with self._patch(lambda req, timeout=0: _FakeResponse(b"ok")):
            download_file("https://example.com/a", self.dest, retries=0)
        self.assertTrue(self.dest.parent.is_dir())

    def test_retries_transient_error_then_succeeds(self) -> None:
        calls = {"n": 0}

        def opener(req: Any, timeout: float = 0) -> _FakeResponse:
            calls["n"] += 1
            if calls["n"] <= 2:
                raise urllib.error.URLError("temporary failure")
            return _FakeResponse(b"payload")

        with mock.patch("time.sleep") as sleep, self._patch(opener):
            result = download_file("https://example.com/x", self.dest, retries=2)
        self.assertEqual(result, self.dest)
        self.assertEqual(calls["n"], 3)
        self.assertEqual(sleep.call_count, 2)

    def test_retries_exhausted_raises_download_error(self) -> None:
        calls = {"n": 0}

        def opener(req: Any, timeout: float = 0) -> _FakeResponse:
            calls["n"] += 1
            raise urllib.error.URLError("down")

        with mock.patch("time.sleep"), self._patch(opener):
            with self.assertRaises(DownloadError) as ctx:
                download_file("https://example.com/x?token=topsecret", self.dest, retries=2)
        self.assertEqual(calls["n"], 3)
        self.assertIn("example.com", str(ctx.exception))
        self.assertIn("URLError", str(ctx.exception))
        self.assertNotIn("topsecret", str(ctx.exception))
        self.assertFalse(self.dest.exists())

    def test_http_404_is_not_retried(self) -> None:
        calls = {"n": 0}

        def opener(req: Any, timeout: float = 0) -> _FakeResponse:
            calls["n"] += 1
            raise urllib.error.HTTPError(req.full_url, 404, "Not Found", {}, None)

        with mock.patch("time.sleep") as sleep, self._patch(opener):
            with self.assertRaises(DownloadError) as ctx:
                download_file("https://example.com/x", self.dest, retries=3)
        self.assertEqual(calls["n"], 1)
        sleep.assert_not_called()
        self.assertIn("404", str(ctx.exception))

    def test_http_429_is_retried(self) -> None:
        calls = {"n": 0}

        def opener(req: Any, timeout: float = 0) -> _FakeResponse:
            calls["n"] += 1
            if calls["n"] == 1:
                raise urllib.error.HTTPError(req.full_url, 429, "Too Many", {}, None)
            return _FakeResponse(b"ok")

        with mock.patch("time.sleep"), self._patch(opener):
            download_file("https://example.com/x", self.dest, retries=1)
        self.assertEqual(calls["n"], 2)
        self.assertEqual(self.dest.read_bytes(), b"ok")

    def test_http_500_is_retried(self) -> None:
        calls = {"n": 0}

        def opener(req: Any, timeout: float = 0) -> _FakeResponse:
            calls["n"] += 1
            if calls["n"] == 1:
                raise urllib.error.HTTPError(req.full_url, 500, "Boom", {}, None)
            return _FakeResponse(b"ok")

        with mock.patch("time.sleep"), self._patch(opener):
            download_file("https://example.com/x", self.dest, retries=1)
        self.assertEqual(calls["n"], 2)

    def test_content_length_over_limit_rejected(self) -> None:
        payload = b"a" * 1000
        with self._patch(lambda req, timeout=0: _FakeResponse(payload, length=1000)):
            with self.assertRaises(DownloadError) as ctx:
                download_file("https://example.com/big", self.dest, max_bytes=500, retries=3)
        self.assertIn("过大", str(ctx.exception))
        self.assertFalse(self.dest.exists())

    def test_streaming_over_limit_rejected_without_length(self) -> None:
        payload = b"a" * 1000
        with self._patch(
            lambda req, timeout=0: _FakeResponse(payload, length=0, chunks=[b"a" * 300, b"a" * 300, b"a" * 400])
        ):
            with self.assertRaises(DownloadError):
                download_file("https://example.com/big", self.dest, max_bytes=500, retries=0)
        self.assertFalse(self.dest.exists())
        self.assertFalse(self.dest.with_name(self.dest.name + ".part").exists())

    def test_content_too_short_raises(self) -> None:
        with self._patch(lambda req, timeout=0: _FakeResponse(b"12345", length=10)):
            with mock.patch("time.sleep"):
                with self.assertRaises(DownloadError):
                    download_file("https://example.com/x", self.dest, retries=0)

    def test_cancel_before_start(self) -> None:
        cancel = threading.Event()
        cancel.set()
        with self._patch(lambda req, timeout=0: _FakeResponse(b"ok")):
            with self.assertRaises(DownloadCancelled):
                download_file("https://example.com/x", self.dest, cancel=cancel, retries=0)
        self.assertFalse(self.dest.exists())

    def test_cancel_mid_download(self) -> None:
        cancel = threading.Event()
        chunks = [b"a" * 100, b"b" * 100, b"c" * 100]

        def progress(done: int, total: int) -> None:
            if done >= 100:
                cancel.set()

        def opener(req: Any, timeout: float = 0) -> _FakeResponse:
            return _FakeResponse(b"x" * 300, length=300, chunks=list(chunks))

        with self._patch(opener):
            with self.assertRaises(DownloadCancelled):
                download_file(
                    "https://example.com/x",
                    self.dest,
                    progress=progress,
                    cancel=cancel,
                    retries=0,
                )
        self.assertFalse(self.dest.exists())
        self.assertFalse(self.dest.with_name(self.dest.name + ".part").exists())

    def test_cancel_callable(self) -> None:
        with self._patch(lambda req, timeout=0: _FakeResponse(b"ok")):
            with self.assertRaises(DownloadCancelled):
                download_file("https://example.com/x", self.dest, cancel=lambda: True, retries=0)

    def test_progress_callback_exception_is_ignored(self) -> None:
        def boom(done: int, total: int) -> None:
            raise RuntimeError("callback bug")

        with self._patch(lambda req, timeout=0: _FakeResponse(b"payload", length=7)):
            result = download_file("https://example.com/x", self.dest, progress=boom, retries=0)
        self.assertEqual(result.read_bytes(), b"payload")

    def test_custom_headers_and_user_agent(self) -> None:
        captured: dict[str, str] = {}

        def opener(req: Any, timeout: float = 0) -> _FakeResponse:
            captured.update({k.lower(): v for k, v in req.header_items()})
            return _FakeResponse(b"ok")

        with self._patch(opener):
            download_file("https://example.com/x", self.dest, headers={"X-Test": "yes"}, retries=0)
        self.assertEqual(captured.get("x-test"), "yes")
        self.assertIn("Reskydive", captured.get("user-agent", ""))

    def test_atomic_replace_overwrites_existing(self) -> None:
        self.dest.parent.mkdir(parents=True, exist_ok=True)
        self.dest.write_bytes(b"old")
        with self._patch(lambda req, timeout=0: _FakeResponse(b"new")):
            download_file("https://example.com/x", self.dest, retries=0)
        self.assertEqual(self.dest.read_bytes(), b"new")


# ---------------------------------------------------------------------------
# LocalRecognizer (fakes for sherpa_onnx)
# ---------------------------------------------------------------------------


class _FakeStream:
    def __init__(self) -> None:
        self.waveform: np.ndarray | None = None
        self.rate: int | None = None
        self.result = None

    def accept_waveform(self, rate: int, samples: np.ndarray) -> None:
        self.rate = rate
        self.waveform = samples


class _FakeSherpaRecognizer:
    def __init__(self, text: str = " 你好，世界。 ", *, fail: bool = False) -> None:
        self.text = text
        self.fail = fail
        self.streams: list[_FakeStream] = []

    def create_stream(self) -> _FakeStream:
        stream = _FakeStream()
        self.streams.append(stream)
        return stream

    def decode_stream(self, stream: _FakeStream) -> None:
        if self.fail:
            raise RuntimeError("decode boom")
        from types import SimpleNamespace

        stream.result = SimpleNamespace(text=self.text)


class LocalRecognizerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="reskydive-local-")
        self.addCleanup(remove_tree, self.tmp)
        self.model_dir = write_sensevoice(self.tmp)

    def test_load_calls_sherpa_with_expected_args(self) -> None:
        fake_module = mock.MagicMock()
        fake_instance = _FakeSherpaRecognizer()
        fake_module.OfflineRecognizer.from_sense_voice.return_value = fake_instance
        with mock.patch.dict("sys.modules", {"sherpa_onnx": fake_module}):
            rec = LocalRecognizer(self.model_dir, language="zh")
            rec.load()
        kwargs = fake_module.OfflineRecognizer.from_sense_voice.call_args.kwargs
        self.assertEqual(kwargs["model"], str(self.model_dir / "model.int8.onnx"))
        self.assertEqual(kwargs["tokens"], str(self.model_dir / "tokens.txt"))
        self.assertEqual(kwargs["language"], "zh")
        self.assertTrue(kwargs["use_itn"])
        self.assertEqual(kwargs["num_threads"], 2)

    def test_load_missing_files_raises_asr_error(self) -> None:
        rec = LocalRecognizer(Path(self.tmp) / "missing")
        with self.assertRaises(AsrError) as ctx:
            rec.load()
        self.assertIn("SenseVoice", str(ctx.exception))

    def test_load_missing_sherpa_module(self) -> None:
        with mock.patch.dict("sys.modules", {"sherpa_onnx": None}):
            rec = LocalRecognizer(self.model_dir)
            with self.assertRaises(AsrError) as ctx:
                rec.load()
        self.assertIn("sherpa_onnx", str(ctx.exception))

    def test_load_factory_failure_wrapped(self) -> None:
        fake_module = mock.MagicMock()
        fake_module.OfflineRecognizer.from_sense_voice.side_effect = ValueError("bad onnx")
        with mock.patch.dict("sys.modules", {"sherpa_onnx": fake_module}):
            rec = LocalRecognizer(self.model_dir)
            with self.assertRaises(AsrError) as ctx:
                rec.load()
        self.assertIn("bad onnx", str(ctx.exception))

    def _loaded(self, text: str = " 你好，世界。 ", *, fail: bool = False) -> LocalRecognizer:
        fake_module = mock.MagicMock()
        instance = _FakeSherpaRecognizer(text, fail=fail)
        fake_module.OfflineRecognizer.from_sense_voice.return_value = instance
        with mock.patch.dict("sys.modules", {"sherpa_onnx": fake_module}):
            rec = LocalRecognizer(self.model_dir)
            rec.load()
        self._instance = instance  # type: ignore[attr-defined]
        return rec

    def test_partial_and_final_return_cleaned_text(self) -> None:
        rec = self._loaded(" 你好，世界。 ")
        pcm = speech_bytes(2)
        self.assertEqual(rec.partial(pcm), rec.final(pcm))
        self._instance.streams[-1].result.text  # type: ignore[attr-defined]
        self.assertEqual(self._instance.streams[0].rate, SAMPLE_RATE)  # type: ignore[attr-defined]
        self._instance.streams[0].waveform  # type: ignore[attr-defined]

    def test_partial_and_final_both_decode_independently(self) -> None:
        rec = self._loaded("text")
        rec.partial(speech_bytes())
        rec.final(speech_bytes(2))
        self.assertEqual(len(self._instance.streams), 2)  # type: ignore[attr-defined]

    def test_short_audio_returns_empty_without_decoding(self) -> None:
        rec = self._loaded("text")
        self.assertEqual(rec.final(b"\x00" * 100), "")
        self.assertEqual(len(self._instance.streams), 0)  # type: ignore[attr-defined]

    def test_decode_failure_wrapped(self) -> None:
        rec = self._loaded("text", fail=True)
        with self.assertRaises(AsrError) as ctx:
            rec.final(speech_bytes())
        self.assertIn("decode boom", str(ctx.exception))

    def test_decode_before_load_raises(self) -> None:
        rec = LocalRecognizer(self.model_dir)
        with self.assertRaises(AsrError) as ctx:
            rec.partial(speech_bytes())
        self.assertIn("尚未加载", str(ctx.exception))

    def test_close_clears_recognizer(self) -> None:
        rec = self._loaded("text")
        rec.close()
        with self.assertRaises(AsrError):
            rec.final(speech_bytes())


# ---------------------------------------------------------------------------
# HttpAsrClient
# ---------------------------------------------------------------------------


class HttpAsrClientTests(unittest.TestCase):
    def _client(self, handler: Callable[[httpx.Request], httpx.Response], **kwargs: Any) -> HttpAsrClient:
        transport = httpx.MockTransport(handler)
        return HttpAsrClient(**kwargs, transport=transport)

    def test_url_appends_transcriptions_path(self) -> None:
        client = self._client(lambda r: httpx.Response(200, json={"text": ""}), endpoint="https://asr.example.com/v1")
        self.assertEqual(client._url, "https://asr.example.com/v1/audio/transcriptions")
        client.close()

    def test_url_keeps_existing_path(self) -> None:
        endpoint = "https://asr.example.com/v1/audio/transcriptions"
        client = self._client(lambda r: httpx.Response(200, json={"text": ""}), endpoint=endpoint)
        self.assertEqual(client._url, endpoint)
        client.close()

    def test_default_model(self) -> None:
        client = self._client(lambda r: httpx.Response(200, json={"text": ""}), endpoint="https://asr.example.com/v1")
        self.assertEqual(client._model, audio.DEFAULT_HTTP_ASR_MODEL)
        client.close()

    def test_posts_wav_and_fields(self) -> None:
        captured: dict[str, Any] = {}

        def handler(request: httpx.Request) -> httpx.Response:
            captured["method"] = request.method
            captured["url"] = str(request.url)
            captured["headers"] = dict(request.headers)
            captured["body"] = request.content
            return httpx.Response(200, json={"text": " 远程结果 "})

        client = self._client(
            handler,
            endpoint="https://asr.example.com/v1",
            model="whisper-1",
            api_key="sk-test",
            language="zh",
        )
        result = client.final(speech_bytes(2))
        self.assertEqual(result, "远程结果")
        self.assertEqual(captured["method"], "POST")
        self.assertEqual(captured["url"], "https://asr.example.com/v1/audio/transcriptions")
        self.assertEqual(captured["headers"]["authorization"], "Bearer sk-test")
        self.assertIn("multipart/form-data", captured["headers"]["content-type"])
        body = captured["body"]
        self.assertIn(b"speech.wav", body)
        self.assertIn(b"whisper-1", body)
        self.assertIn(b"zh", body)
        self.assertIn(b"RIFF", body)

    def test_no_auth_header_without_key(self) -> None:
        captured: dict[str, Any] = {}

        def handler(request: httpx.Request) -> httpx.Response:
            captured["headers"] = dict(request.headers)
            captured["body"] = request.content
            return httpx.Response(200, json={"text": "ok"})

        client = self._client(handler, endpoint="https://asr.example.com/v1")
        client.final(speech_bytes())
        self.assertNotIn("authorization", captured["headers"])
        self.assertIn(b'name="model"', captured["body"])
        client.close()

    def test_plain_text_response(self) -> None:
        client = self._client(
            lambda r: httpx.Response(200, text="plain text result"),
            endpoint="https://asr.example.com/v1",
        )
        self.assertEqual(client.final(speech_bytes()), "plain text result")
        client.close()

    def test_choices_response(self) -> None:
        payload = {"choices": [{"message": {"content": "choice text"}}]}
        client = self._client(
            lambda r: httpx.Response(200, json=payload),
            endpoint="https://asr.example.com/v1",
        )
        self.assertEqual(client.final(speech_bytes()), "choice text")
        client.close()

    def test_http_error_message_and_no_key_leak(self) -> None:
        client = self._client(
            lambda r: httpx.Response(401, json={"error": {"message": "bad key sk-secret"}}),
            endpoint="https://asr.example.com/v1",
            api_key="sk-secret",
        )
        with self.assertRaises(AsrError) as ctx:
            client.final(speech_bytes())
        message = str(ctx.exception)
        self.assertIn("401", message)
        self.assertNotIn("sk-secret", message)
        client.close()

    def test_connection_error_wrapped(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("refused", request=request)

        client = self._client(handler, endpoint="https://asr.example.com/v1")
        with self.assertRaises(AsrError) as ctx:
            client.final(speech_bytes())
        self.assertIn("ConnectError", str(ctx.exception))
        client.close()

    def test_close_is_idempotent(self) -> None:
        client = self._client(lambda r: httpx.Response(200, json={"text": ""}), endpoint="https://asr.example.com/v1")
        client.close()
        client.close()

    def test_final_after_close_raises_asr_error(self) -> None:
        client = self._client(lambda r: httpx.Response(200, json={"text": ""}), endpoint="https://asr.example.com/v1")
        client.close()
        with self.assertRaises(AsrError):
            client.final(speech_bytes())

    def test_local_http_server_roundtrip(self) -> None:
        """Exercise the real httpx transport against a local HTTP server."""
        received: dict[str, Any] = {}

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length", "0"))
                received["body"] = self.rfile.read(length)
                received["path"] = self.path
                received["auth"] = self.headers.get("Authorization")
                body = json.dumps({"text": "本地服务结果"}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args: Any) -> None:
                pass

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 2.0)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        port = server.server_address[1]
        client = HttpAsrClient(
            f"http://127.0.0.1:{port}/v1",
            model="sensevoice",
            api_key="local-key",
            timeout_s=5.0,
        )
        try:
            result = client.final(speech_bytes(2))
        finally:
            client.close()
        self.assertEqual(result, "本地服务结果")
        self.assertEqual(received["path"], "/v1/audio/transcriptions")
        self.assertEqual(received["auth"], "Bearer local-key")
        self.assertIn(b"RIFF", received["body"])


# ---------------------------------------------------------------------------
# VoiceService tests: helpers
# ---------------------------------------------------------------------------


class FakeStream:
    """Simulated microphone stream with the sounddevice InputStream surface."""

    def __init__(self, frames: list[bytes] | None = None) -> None:
        self._q: queue.Queue[Any] = queue.Queue()
        for frame in frames or []:
            self._q.put(frame)
        self.started = False
        self.aborted = False
        self.closed = False
        self.reads = 0
        self.read_calls = 0
        self.abort_event = threading.Event()

    def start(self) -> None:
        self.started = True

    def feed(self, *frames: bytes) -> None:
        for frame in frames:
            self._q.put(frame)

    def read(self, frames: int = FRAME_SAMPLES) -> bytes | None:
        self.read_calls += 1
        if self.abort_event.is_set() or self.closed:
            raise RuntimeError("stream aborted")
        try:
            item = self._q.get(timeout=0.02)
        except queue.Empty:
            return None
        if isinstance(item, BaseException):
            raise item
        self.reads += 1
        return item

    def abort(self) -> None:
        self.aborted = True
        self.abort_event.set()

    def close(self) -> None:
        self.closed = True


class StreamFactory:
    """Callable factory returning queued streams or raising queued exceptions."""

    def __init__(self, actions: list[Any] | None = None) -> None:
        self._actions = list(actions or [])
        self.lock = threading.Lock()
        self.calls: list[dict[str, Any]] = []
        self.created: list[FakeStream] = []

    def __call__(self, **kwargs: Any) -> FakeStream:
        with self.lock:
            self.calls.append(dict(kwargs))
            if self._actions:
                action = self._actions.pop(0)
                if isinstance(action, BaseException):
                    raise action
                if isinstance(action, FakeStream):
                    self.created.append(action)
                    return action
            stream = FakeStream()
            self.created.append(stream)
            return stream


class ThresholdVad:
    """Deterministic VAD: windows whose RMS exceeds ``threshold`` are speech."""

    def __init__(self, threshold: float = 1000.0) -> None:
        self.threshold = threshold
        self.calls = 0
        self.closed = False
        self.fail = False

    def process(self, pcm16: bytes) -> list[bool]:
        self.calls += 1
        if self.fail:
            raise VadError("vad boom")
        arr = np.frombuffer(pcm16, dtype="<i2")
        n = audio.VAD_WINDOW_SAMPLES
        flags: list[bool] = []
        for i in range(0, len(arr) - n + 1, n):
            window = arr[i : i + n].astype(np.float64)
            rms = float(np.sqrt(np.mean(np.square(window))))
            flags.append(rms > self.threshold)
        return flags

    def close(self) -> None:
        self.closed = True


class FakeRecognizer:
    """Thread-safe fake local recognizer with controllable latency/errors."""

    def __init__(
        self,
        *,
        partial_text: str = "片段",
        final_text: str = "最终文本",
        partial_delay: float = 0.0,
        final_delay: float = 0.0,
        partial_error: BaseException | None = None,
        final_error: BaseException | None = None,
        start_error: BaseException | None = None,
    ) -> None:
        self.partial_text = partial_text
        self.final_text = final_text
        self.partial_delay = partial_delay
        self.final_delay = final_delay
        self.partial_error = partial_error
        self.final_error = final_error
        self.start_error = start_error
        self.lock = threading.Lock()
        self.partial_calls = 0
        self.final_calls = 0
        self.partial_finished = 0
        self.partial_lengths: list[int] = []
        self.final_lengths: list[int] = []
        self.partial_started = threading.Event()
        self.closed = False

    def partial(self, pcm16: bytes) -> str:
        with self.lock:
            self.partial_calls += 1
            n = self.partial_calls
            self.partial_lengths.append(len(pcm16))
        self.partial_started.set()
        if self.partial_delay:
            time.sleep(self.partial_delay)
        if self.partial_error is not None:
            raise self.partial_error
        with self.lock:
            self.partial_finished += 1
        return f"{self.partial_text}{n}"

    def final(self, pcm16: bytes) -> str:
        with self.lock:
            self.final_calls += 1
            n = self.final_calls
            self.final_lengths.append(len(pcm16))
        if self.final_delay:
            time.sleep(self.final_delay)
        if self.final_error is not None:
            raise self.final_error
        return self.final_text if n == 1 else f"{self.final_text}{n}"

    def close(self) -> None:
        self.closed = True


class FakeHttpClient:
    """Async-callable fake for :class:`HttpAsrClient` used by the service."""

    def __init__(
        self, *, prefix: str = "远程", delay: float = 0.0, error: BaseException | None = None, **kwargs: Any
    ) -> None:
        self.prefix = prefix
        self.delay = delay
        self.error = error
        self.kwargs = kwargs
        self.calls = 0
        self.requests: list[bytes] = []
        self.active = 0
        self.max_active = 0
        self.lock = threading.Lock()
        self.closed = False

    def final(self, pcm16: bytes) -> str:
        with self.lock:
            self.calls += 1
            n = self.calls
            self.requests.append(pcm16)
            self.active += 1
            self.max_active = max(self.max_active, self.active)
        try:
            if self.delay:
                time.sleep(self.delay)
            if self.error is not None:
                raise self.error
            return f"{self.prefix}{n}"
        finally:
            with self.lock:
                self.active -= 1

    def close(self) -> None:
        self.closed = True


class EscapeRecognizer:
    """Fake realtime connection that lets tests inject events."""

    def __init__(self, *, start_error: BaseException | None = None) -> None:
        self.start_error = start_error
        self.on_partial: Callable[[str], None] | None = None
        self.on_final: Callable[[str], None] | None = None
        self.on_state: Callable[[bool, str | None], None] | None = None
        self.on_error: Callable[[str], None] | None = None
        self.cfg: Any = None
        self.started = False
        self.stopped = False
        self.sent: list[bytes] = []
        self.commits = 0
        self.ready = False
        self.stop_calls = 0

    async def start(self) -> None:
        if self.start_error is not None:
            raise self.start_error
        self.started = True
        self.ready = True

    async def stop(self) -> None:
        self.stop_calls += 1
        self.stopped = True
        self.ready = False

    async def send_audio(self, pcm16: bytes) -> bool:
        self.sent.append(bytes(pcm16))
        return self.ready

    async def commit(self) -> bool:
        self.commits += 1
        return self.ready


class Collector:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.voice: list[dict[str, Any]] = []
        self.audio: list[dict[str, Any]] = []
        self.partials: list[str] = []
        self.finals: list[str] = []
        self.listening: list[bool] = []
        self.notices: list[str] = []
        self.timeline: list[tuple[str, Any]] = []
        self.final_events: list[threading.Event] = []

    def emit(self, event: dict[str, Any]) -> None:
        with self.lock:
            if event.get("type") == "voice":
                self.voice.append(dict(event))
            else:
                self.audio.append(dict(event))

    def on_partial(self, text: str) -> None:
        with self.lock:
            self.partials.append(text)
            self.timeline.append(("partial", text))

    def on_final(self, text: str) -> None:
        with self.lock:
            self.finals.append(text)
            self.timeline.append(("final", text))

    def on_listening(self, active: bool) -> None:
        with self.lock:
            self.listening.append(active)
            self.timeline.append(("listening", bool(active)))

    def on_notice(self, text: str) -> None:
        with self.lock:
            self.notices.append(text)
            self.timeline.append(("notice", text))

    def snapshot(self, name: str) -> list[Any]:
        with self.lock:
            return list(getattr(self, name))

    def last_voice(self) -> dict[str, Any]:
        with self.lock:
            return dict(self.voice[-1]) if self.voice else {}


def make_config_store(tmp: str | Path, voice: dict[str, Any] | None = None) -> Any:
    """Create a real ConfigStore rooted at ``tmp`` with an optional voice block."""
    from app.config import ConfigStore

    data = Path(tmp) / "data"
    data.mkdir(parents=True, exist_ok=True)
    store = ConfigStore(data)
    if voice is not None:
        store.update({"voice": dict(voice)})
    return store


class FakeConfig:
    """Minimal ConfigStore-compatible object for direct dict configurations."""

    def __init__(self, voice: dict[str, Any]) -> None:
        self._voice = dict(voice)

    def get(self, key: str | None = None) -> Any:
        if key is None:
            return {"voice": dict(self._voice)}
        if key == "voice":
            return dict(self._voice)
        return None


class LocalService(VoiceService):
    """VoiceService with injectable fakes for VAD/recognizer/HTTP/realtime."""

    def __init__(
        self,
        config: Any,
        *,
        vad: Any = None,
        recognizer: Any = None,
        vad_factory: Callable[[], Any] | None = None,
        recognizer_factory: Callable[[Path], Any] | None = None,
        http_factory: Callable[[str, str, str], Any] | None = None,
        realtime_factory: Callable[[Any, VoiceService], Any] | None = None,
        **callbacks: Any,
    ) -> None:
        super().__init__(config, **callbacks)
        self._fake_vad = vad
        self._fake_recognizer = recognizer
        self._vad_factory = vad_factory
        self._recognizer_factory = recognizer_factory
        self._http_factory = http_factory
        self._realtime_factory = realtime_factory

    def _build_vad(self) -> Any:
        if self._vad_factory is not None:
            return self._vad_factory()
        if self._fake_vad is not None:
            return self._fake_vad
        return super()._build_vad()

    def _build_recognizer(self, model_dir: Path) -> Any:
        if self._recognizer_factory is not None:
            return self._recognizer_factory(model_dir)
        if self._fake_recognizer is not None:
            return self._fake_recognizer
        return super()._build_recognizer(model_dir)

    def _build_http_client(self, endpoint: str, model: str, key: str) -> Any:
        if self._http_factory is not None:
            return self._http_factory(endpoint, model, key)
        if self._fake_recognizer is not None:
            return self._fake_recognizer
        return super()._build_http_client(endpoint, model, key)

    def _build_realtime_connection(self, cfg: Any) -> Any:
        if self._realtime_factory is not None:
            return self._realtime_factory(cfg, self)
        return super()._build_realtime_connection(cfg)


class ImplicitRealtimeRoutingTests(unittest.TestCase):
    def test_live_model_in_remote_mode_uses_realtime(self):
        from app.audio import resolve_voice_target

        self.assertEqual(
            resolve_voice_target({"asrMode": "remote", "asrModel": "gpt-live-1.2"}),
            ("remote", "openai-realtime"),
        )
        self.assertEqual(
            resolve_voice_target({"asrMode": "remote", "asrModel": "gemini-live-1"}),
            ("remote", "gemini-live"),
        )

    def test_ws_endpoint_uses_realtime_stream(self):
        from app.audio import resolve_voice_target

        self.assertEqual(
            resolve_voice_target({"asrMode": "remote", "asrEndpoint": "wss://example.test/stream"}),
            ("remote", "stream"),
        )

    def test_normal_http_asr_model_stays_http(self):
        from app.audio import resolve_voice_target

        self.assertEqual(
            resolve_voice_target(
                {"asrMode": "remote", "asrModel": "whisper-1", "asrEndpoint": "https://api.example/v1"}
            ),
            ("remote", "http"),
        )

    def test_explicit_realtime_flag_takes_precedence(self):
        from app.audio import resolve_voice_target

        self.assertEqual(
            resolve_voice_target({"realtimeEnabled": True, "realtimeProvider": "gemini", "asrMode": "local"}),
            ("remote", "gemini-live"),
        )
