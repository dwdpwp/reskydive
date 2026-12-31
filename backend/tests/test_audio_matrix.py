"""Parameterized tests for audio helpers, transcript extraction and VAD target resolution."""

from __future__ import annotations

import io
import wave

import numpy as np
import pytest

from app.audio import (
    AudioConfigError,
    _extract_transcript,
    float_samples_to_pcm16,
    pcm16_to_float_samples,
    pcm16_to_wav,
    resolve_voice_target,
    rms_level,
    samples_to_wav,
)
from app.realtime import clean_asr_text


@pytest.mark.parametrize(
    "samples,expected_rms,expected_level",
    [
        ([], 0.0, 0.0),
        ([0.0, 0.0], 0.0, 0.0),
        ([0.04, 0.04], 0.04, 0.5),
        ([0.08, 0.08], 0.08, 1.0),
        ([0.16, 0.16], 0.16, 1.0),
        ([-0.04, 0.04], 0.04, 0.5),
        ([1.0, -1.0], 1.0, 1.0),
    ],
)
def test_rms_level(samples, expected_rms, expected_level):
    rms, level = rms_level(np.asarray(samples, dtype=np.float32))
    assert rms == pytest.approx(expected_rms, abs=1e-6)
    assert level == pytest.approx(expected_level, abs=1e-6)


@pytest.mark.parametrize("value", [-1.5, -1.0, -0.5, 0.0, 0.5, 1.0, 1.5])
def test_float_pcm16_roundtrip_and_clipping(value):
    arr = np.asarray([value], dtype=np.float32)
    pcm = float_samples_to_pcm16(arr)
    assert len(pcm) == 2
    back = pcm16_to_float_samples(pcm)
    assert back[0] == pytest.approx(max(-1.0, min(1.0, value)), abs=2e-4)


def test_pcm16_helpers_on_empty():
    assert pcm16_to_float_samples(b"").size == 0
    assert float_samples_to_pcm16(np.zeros(0, dtype=np.float32)) == b""


@pytest.mark.parametrize("rate", [8000, 16000, 24000, 44100])
def test_samples_to_wav_header_and_payload(rate):
    samples = np.asarray([0.0, 0.25, -0.25, 1.0, -1.0], dtype=np.float32)
    data = samples_to_wav(samples, rate=rate)
    with wave.open(io.BytesIO(data), "rb") as wf:
        assert wf.getnchannels() == 1
        assert wf.getsampwidth() == 2
        assert wf.getframerate() == rate
        frames = wf.readframes(wf.getnframes())
    assert frames == float_samples_to_pcm16(samples)


@pytest.mark.parametrize("rate", [8000, 16000, 24000])
def test_pcm16_to_wav_is_lossless_and_drops_odd_tail(rate):
    pcm = bytes([1, 2, 3, 4, 5, 6])
    data = pcm16_to_wav(pcm, rate=rate)
    with wave.open(io.BytesIO(data), "rb") as wf:
        assert wf.getframerate() == rate
        assert wf.readframes(wf.getnframes()) == pcm
    odd = pcm16_to_wav(pcm + b"\x07", rate=rate)
    with wave.open(io.BytesIO(odd), "rb") as wf:
        assert wf.readframes(wf.getnframes()) == pcm


@pytest.mark.parametrize(
    "voice,expected",
    [
        ({"asrMode": "local"}, ("local", "local")),
        ({"asrMode": "LOCAL"}, ("local", "local")),
        ({"asrMode": "http"}, ("remote", "http")),
        ({"asrMode": "remote"}, ("remote", "http")),
        ({}, ("local", "local")),
        ({"asrMode": ""}, ("local", "local")),
        ({"realtimeEnabled": True, "realtimeProvider": "openai"}, ("remote", "openai-realtime")),
        ({"realtimeEnabled": True, "realtimeProvider": "gemini"}, ("remote", "gemini-live")),
        ({"realtimeEnabled": True, "realtimeProvider": "stream"}, ("remote", "stream")),
        ({"realtimeEnabled": False, "realtimeProvider": "openai", "asrMode": "local"}, ("local", "local")),
        ({"realtimeEnabled": False, "realtimeProvider": "openai", "asrMode": "remote"}, ("remote", "http")),
    ],
)
def test_resolve_voice_target(voice, expected):
    assert resolve_voice_target(voice) == expected


@pytest.mark.parametrize(
    "voice",
    [
        {"asrMode": "bogus"},
        {"asrMode": "whisper"},
        {"realtimeEnabled": True, "realtimeProvider": "off"},
        {"realtimeEnabled": True, "realtimeProvider": "bogus"},
    ],
)
def test_resolve_voice_target_errors(voice):
    with pytest.raises(AudioConfigError):
        resolve_voice_target(voice)


@pytest.mark.parametrize(
    "payload,expected",
    [
        ("hello", "hello"),
        ("  hello  ", "  hello  "),
        (None, ""),
        (42, ""),
        ([], ""),
        ({"text": "a"}, "a"),
        ({"result": "b"}, "b"),
        ({"transcript": "c"}, "c"),
        ({"text": "", "result": "d"}, "d"),
        ({"data": {"text": "e"}}, "e"),
        ({"data": {"result": "f"}}, "f"),
        ({"data": {"transcript": "g"}}, "g"),
        ({"choices": [{"message": {"content": "h"}}]}, "h"),
        ({"choices": [{"text": "i"}]}, "i"),
        ({"choices": [{"message": {"content": 123}}]}, "123"),
        ({"choices": [{"message": {"content": True}}]}, ""),
        ({"text": 7}, "7"),
        ({"text": 7.5}, "7.5"),
        ({"text": True}, ""),
        ({"data": "x"}, ""),
        ({}, ""),
    ],
)
def test_extract_transcript(payload, expected):
    assert _extract_transcript(payload) == expected


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("<|zh|> 你好 ", "你好"),
        ("a  b", "a b"),
        ("你好", "你好"),
        ("", ""),
        (None, ""),
    ],
)
def test_audio_clean_asr_text(raw, expected):
    assert clean_asr_text(raw) == expected
