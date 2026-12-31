"""Tests for optional TTS (local SAPI / remote OpenAI-compatible WAV)."""

from __future__ import annotations

import asyncio
import io
import unittest
import wave
from types import SimpleNamespace
from unittest import mock

from app.tts import MAX_TTS_CHARS, TTSClient, TTSError, _clean_text, _find_powershell


def _wav_bytes(rate=16000, seconds=0.05, channels=1, width=2) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(width)
        wf.setframerate(rate)
        frames = int(rate * seconds) * channels * width
        wf.writeframes(b"\x00" * frames)
    return buf.getvalue()


class FakeConfig:
    def __init__(self, voice=None):
        self.voice = voice or {}

    def get(self):
        return {"voice": self.voice}


class TTSHelpersTests(unittest.TestCase):
    def test_clean_text_collapses_whitespace_and_truncates(self):
        self.assertEqual(_clean_text("  Hello\n\tworld  "), "Hello world")
        self.assertEqual(_clean_text(None), "")
        long = "x" * (MAX_TTS_CHARS + 50)
        out = _clean_text(long)
        self.assertEqual(len(out), MAX_TTS_CHARS)
        self.assertTrue(out.endswith("…"))

    def test_mode_defaults_and_validation(self):
        self.assertEqual(TTSClient(FakeConfig()).mode, "off")
        self.assertFalse(TTSClient(FakeConfig()).enabled)
        self.assertEqual(TTSClient(FakeConfig({"ttsMode": "LOCAL"})).mode, "local")
        self.assertEqual(TTSClient(FakeConfig({"ttsMode": "remote"})).mode, "remote")
        self.assertEqual(TTSClient(FakeConfig({"ttsMode": "bogus"})).mode, "off")
        self.assertEqual(TTSClient(FakeConfig({"ttsMode": "local"})).enabled, True)

    def test_find_powershell_does_not_crash(self):
        # Real lookup result depends on the host; just ensure a stable type.
        self.assertIn(type(_find_powershell()), (str, type(None)))


class LocalTTSCTests(unittest.IsolatedAsyncioTestCase):
    async def test_speak_noop_when_disabled(self):
        tts = TTSClient(FakeConfig({"ttsMode": "off", "ttsEndpoint": "https://example.invalid"}))
        await tts.speak("hello")  # must not call network or fail

    async def test_local_on_non_windows_is_rejected(self):
        tts = TTSClient(FakeConfig({"ttsMode": "local"}))
        with mock.patch("app.tts.sys.platform", "linux"):
            with self.assertRaises(TTSError):
                await tts.speak("hello")

    async def test_local_missing_powershell_is_rejected(self):
        tts = TTSClient(FakeConfig({"ttsMode": "local"}))
        with mock.patch("app.tts.sys.platform", "win32"), mock.patch("app.tts._find_powershell", return_value=None):
            with self.assertRaises(TTSError) as cm:
                await tts.speak("hello")
        self.assertIn("PowerShell", str(cm.exception))

    async def test_local_success_writes_text_to_child_stdin(self):
        tts = TTSClient(FakeConfig({"ttsMode": "local"}))
        proc = SimpleNamespace(returncode=0)
        calls = {}

        async def fake_communicate(data):
            calls["data"] = data
            return b"", b""

        proc.communicate = fake_communicate
        mock_exec = mock.AsyncMock(return_value=proc)
        with (
            mock.patch("app.tts.sys.platform", "win32"),
            mock.patch("app.tts._find_powershell", return_value="powershell.exe"),
            mock.patch("asyncio.create_subprocess_exec", mock_exec),
        ):
            await tts.speak("你好 世界")
        self.assertEqual(calls["data"], "你好 世界".encode("utf-8"))
        args = mock_exec.await_args.args
        self.assertEqual(args[0], "powershell.exe")
        self.assertIn("-NoProfile", args)

    async def test_local_failure_message_is_sanitized_and_bounded(self):
        tts = TTSClient(FakeConfig({"ttsMode": "local"}))
        proc = SimpleNamespace(returncode=1)

        async def fake_communicate(data):
            return b"", b"line one\n" + b"bad" * 500 + b"\nlast line secret-token"

        proc.communicate = fake_communicate
        with (
            mock.patch("app.tts.sys.platform", "win32"),
            mock.patch("app.tts._find_powershell", return_value="powershell.exe"),
            mock.patch("asyncio.create_subprocess_exec", mock.AsyncMock(return_value=proc)),
        ):
            with self.assertRaises(TTSError) as cm:
                await tts.speak("hello")
        message = str(cm.exception)
        self.assertIn("本地语音播报失败", message)
        self.assertLessEqual(len(message), 300)
        self.assertIn("last line", message)

    async def test_local_cancel_during_communicate_returns_quietly(self):
        tts = TTSClient(FakeConfig({"ttsMode": "local"}))

        class FakeProc:
            returncode = 0

            def terminate(self):
                pass

            async def communicate(self, data):
                await asyncio.sleep(10)

        with (
            mock.patch("app.tts.sys.platform", "win32"),
            mock.patch("app.tts._find_powershell", return_value="powershell.exe"),
            mock.patch("asyncio.create_subprocess_exec", mock.AsyncMock(return_value=FakeProc())),
        ):
            task = asyncio.create_task(tts.speak("hello"))
            await asyncio.sleep(0.05)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task


class RemoteTTSCTests(unittest.IsolatedAsyncioTestCase):
    def _client(self, **voice):
        return TTSClient(FakeConfig({"ttsMode": "remote", **voice}))

    async def test_missing_endpoint_is_rejected(self):
        with self.assertRaises(TTSError) as cm:
            await self._client().speak("hi")
        self.assertIn("接口地址", str(cm.exception))

    async def test_invalid_endpoint_is_rejected(self):
        with self.assertRaises(TTSError):
            await self._client(ttsEndpoint="file:///C:/x").speak("hi")
        with self.assertRaises(TTSError):
            await self._client(ttsEndpoint="ftp://example.com").speak("hi")

    async def test_remote_request_shape_and_url_append(self):
        tts = self._client(ttsEndpoint="https://tts.example.com/v1", ttsModel="tts-x", ttsVoice="alloy", ttsKey="k-123")
        captured = {}
        wav = _wav_bytes()

        class Resp:
            status_code = 200
            content = wav
            text = ""

        async def fake_post(self, url, headers=None, json=None, **kwargs):
            captured.update(url=url, headers=headers, json=json)
            return Resp()

        async def fake_play(self, data):
            captured["played"] = data

        with (
            mock.patch("httpx.AsyncClient.post", new=fake_post),
            mock.patch.object(TTSClient, "_play_wav", new=fake_play),
        ):
            await tts.speak("  hello \n world ")
        self.assertEqual(captured["url"], "https://tts.example.com/v1/audio/speech")
        self.assertEqual(captured["headers"]["Authorization"], "Bearer k-123")
        self.assertEqual(captured["json"]["input"], "hello world")
        self.assertEqual(captured["json"]["model"], "tts-x")
        self.assertEqual(captured["json"]["voice"], "alloy")
        self.assertEqual(captured["json"]["response_format"], "wav")
        self.assertEqual(captured["played"], wav)

    async def test_existing_audio_speech_suffix_not_duplicated(self):
        tts = self._client(ttsEndpoint="https://tts.example.com/v1/audio/speech")
        captured = {}

        class Resp:
            status_code = 200
            content = _wav_bytes()
            text = ""

        async def fake_post(self, url, headers=None, json=None, **kwargs):
            captured["url"] = url
            return Resp()

        async def fake_play(self, data):
            pass

        with (
            mock.patch("httpx.AsyncClient.post", new=fake_post),
            mock.patch.object(TTSClient, "_play_wav", new=fake_play),
        ):
            await tts.speak("hi")
        self.assertEqual(captured["url"], "https://tts.example.com/v1/audio/speech")

    async def test_http_error_is_reported_without_key(self):
        tts = self._client(ttsEndpoint="https://tts.example.com/v1", ttsKey="sk-secret-tts")

        class Resp:
            status_code = 401
            content = b""
            text = "invalid key sk-secret-tts"

        async def fake_post(self, *a, **k):
            return Resp()

        with mock.patch("httpx.AsyncClient.post", new=fake_post):
            with self.assertRaises(TTSError) as cm:
                await tts.speak("hi")
        self.assertIn("HTTP 401", str(cm.exception))

    async def test_non_wav_body_is_rejected(self):
        tts = self._client(ttsEndpoint="https://tts.example.com/v1")

        class Resp:
            status_code = 200
            content = b"ID3mp3-not-wav"
            text = ""

        async def fake_post(self, *a, **k):
            return Resp()

        with mock.patch("httpx.AsyncClient.post", new=fake_post):
            with self.assertRaises(TTSError) as cm:
                await tts.speak("hi")
        self.assertIn("WAV", str(cm.exception))

    async def test_play_wav_invalid_data_raises(self):
        tts = self._client(ttsEndpoint="https://tts.example.com/v1")
        with self.assertRaises(TTSError):
            await tts._play_wav(b"not-a-wav")

    async def test_play_wav_calls_thread_with_bytes(self):
        tts = self._client(ttsEndpoint="https://tts.example.com/v1")
        data = _wav_bytes()
        with mock.patch("asyncio.to_thread", new=mock.AsyncMock()) as to_thread:
            await tts._play_wav(data)
        to_thread.assert_awaited_once()
        self.assertEqual(to_thread.await_args.args[1], data)


class AgentTTSTests(unittest.IsolatedAsyncioTestCase):
    async def test_agent_speaks_final_reply_when_tts_enabled(self):
        from app.agent import Agent
        from tests import util
        from tests.util import DONE_SLOW, AgentHarness

        tmp = util.new_tmp()
        env = util.EnvGuard()
        util.isolated_env(tmp)
        harness = AgentHarness(tmp, env)
        agent = None
        try:
            script = {"fast": ['say "你好，这是语音回复。"\ndone "完成"'], "slow": [DONE_SLOW]}
            agent = harness.build(script, config_sections={"voice": {"ttsMode": "local"}})
            agent.fake_mode = False
            await agent.start()
            spoken: list[str] = []

            async def fake_speak(self, text):
                spoken.append(text)

            with mock.patch.object(Agent, "_speak_text", new=fake_speak):
                agent.enqueue_user_text("测试语音")
                self.assertTrue(await agent.wait_idle(10))
                await asyncio.sleep(0.05)
            self.assertEqual(spoken, ["你好，这是语音回复。"])
        finally:
            if agent is not None:
                await agent.shutdown()
            harness.close()
            env.restore()


if __name__ == "__main__":
    unittest.main()
