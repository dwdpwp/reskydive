"""Protocol tests for realtime ASR against real local WebSocket servers.

Each test starts a tiny ``websockets`` server on an ephemeral localhost port
(in its own event-loop thread) and drives :class:`app.realtime.RealtimeConnection`
or :class:`app.audio.VoiceService` against it.  No external network, API keys or
microphones are needed: the mock servers speak the ``stream``,
``openai-realtime`` and ``gemini-live`` wire protocols.
"""

from __future__ import annotations

import asyncio
import base64
import json
import socket
import threading
import time
import unittest
from typing import Any, Awaitable, Callable

from websockets.asyncio.server import serve
from websockets.exceptions import ConnectionClosed

from app.audio import VoiceService
from app.realtime import (
    GEMINI_LIVE_DEFAULT_MODEL,
    OPENAI_REALTIME_DEFAULT_MODEL,
    RealtimeConfig,
    RealtimeConnection,
    RealtimeHandshakeError,
    resolve_realtime_config,
)
from tests.test_audio import (
    FRAME_BYTES,
    StreamFactory,
    ThresholdVad,
    silence_bytes,
    speech_bytes,
    wait_until,
)
from tests.test_audio_service import _AsyncVoiceTest

# One PCM16 window (512 samples at 16 kHz) is 1024 bytes; the VoiceService
# realtime sender batches 3 windows (3072 bytes) per WebSocket audio message.
RT_CHUNK_BYTES = 3 * FRAME_BYTES
END_SILENCE_FRAMES = 13


def _frames(pcm: bytes) -> list[bytes]:
    """Split concatenated PCM into stream-sized frames (as capture would)."""
    return [pcm[i : i + FRAME_BYTES] for i in range(0, len(pcm), FRAME_BYTES)]


class MockWsServer:
    """A real websockets server running its own asyncio loop in a daemon thread."""

    def __init__(self, handler: Callable[[Any], Awaitable[None]]) -> None:
        self._handler = handler
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._stop_event: asyncio.Event | None = None
        self._ready = threading.Event()
        self.port = 0
        self.errors: list[BaseException] = []

    @property
    def url(self) -> str:
        return f"ws://127.0.0.1:{self.port}"

    def start(self) -> "MockWsServer":
        self._thread = threading.Thread(target=self._thread_main, name="mock-ws-server", daemon=True)
        self._thread.start()
        if not self._ready.wait(timeout=5.0):
            raise RuntimeError("mock websocket server did not start in time")
        if self.errors:
            raise RuntimeError(f"mock websocket server failed to start: {self.errors[0]!r}")
        return self

    def _thread_main(self) -> None:
        loop = asyncio.new_event_loop()
        self._loop = loop
        asyncio.set_event_loop(loop)
        try:
            loop.run_until_complete(self._serve())
        except BaseException as exc:  # noqa: BLE001 - surfaced via errors
            self.errors.append(exc)
            self._ready.set()
        finally:
            try:
                pending = [t for t in asyncio.all_tasks(loop) if not t.done()]
                for task in pending:
                    task.cancel()
                if pending:
                    loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
            finally:
                loop.close()

    async def _serve(self) -> None:
        self._stop_event = asyncio.Event()

        async def wrapped(ws: Any) -> None:
            try:
                await self._handler(ws)
            except ConnectionClosed:
                pass
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - surfaced via errors
                self.errors.append(exc)

        server = await serve(wrapped, "127.0.0.1", 0)
        sockets = server.sockets or ()
        self.port = int(sockets[0].getsockname()[1])
        self._ready.set()
        try:
            await self._stop_event.wait()
        finally:
            server.close()
            await server.wait_closed()

    def stop(self) -> None:
        loop, thread = self._loop, self._thread
        if loop is None or thread is None:
            return
        if loop.is_running() and self._stop_event is not None:
            loop.call_soon_threadsafe(self._stop_event.set)
        thread.join(timeout=5.0)
        self._thread = None


class ServerLog:
    """Callable connection handler that records requests and client messages.

    Pass an instance to :class:`MockWsServer`; ``connections`` is incremented
    before the wrapped handler runs so multi-connection handlers can branch on
    the current connection number.
    """

    def __init__(self, handler: Callable[[Any], Awaitable[None]]) -> None:
        self._handler = handler
        self.paths: list[str] = []
        self.auth_headers: list[str | None] = []
        self.messages: list[dict[str, Any]] = []
        self.connections = 0
        self.closed = 0

    async def __call__(self, ws: Any) -> None:
        self.connections += 1
        self.paths.append(ws.request.path)
        self.auth_headers.append(ws.request.headers.get("Authorization"))
        try:
            await self._handler(ws)
        finally:
            self.closed += 1

    def add(self, message: dict[str, Any]) -> None:
        self.messages.append(message)

    def snapshot(self) -> list[dict[str, Any]]:
        return list(self.messages)


def _collect() -> tuple[list[str], list[str], list[tuple[bool, str | None]], list[str]]:
    """Return callback sinks for partials, finals, states and errors."""
    return [], [], [], []


def _sized_audio(messages: list[dict[str, Any]]) -> list[int]:
    """Decoded byte lengths of stream-protocol ``audio`` messages."""
    out: list[int] = []
    for msg in messages:
        if msg.get("type") == "audio":
            out.append(len(base64.b64decode(msg.get("data") or "")))
    return out


class RealtimeConnectionWsTests(unittest.IsolatedAsyncioTestCase):
    """Drive :class:`RealtimeConnection` against local mock WebSocket servers."""

    # -- stream provider ---------------------------------------------------

    async def test_stream_connect_auth_audio_eof_and_events(self) -> None:
        pcm = b"\x10\x00" * 32
        seen: dict[str, bool] = {"partial": False}

        async def handler(ws: Any) -> None:
            async for raw in ws:
                msg = json.loads(raw)
                log.add(msg)
                if msg.get("type") == "audio" and not seen["partial"]:
                    seen["partial"] = True
                    await ws.send(json.dumps({"type": "partial", "text": "你 好"}))
                elif msg.get("type") == "eof":
                    await ws.send(json.dumps({"final": "你好 世界"}))

        log = ServerLog(handler)
        server = MockWsServer(log).start()
        self.addCleanup(server.stop)
        cfg = RealtimeConfig(
            provider="stream",
            endpoint=f"{server.url}/asr?lang=zh",
            model="ignored",
            key="stream-secret-0001",
            language="zh",
        )
        sinks = _collect()
        conn = RealtimeConnection(
            cfg,
            connect_timeout=2.0,
            handshake_timeout=2.0,
            backoff_initial=0.05,
            backoff_max=0.1,
            on_partial=sinks[0].append,
            on_final=sinks[1].append,
            on_state=lambda ready, error: sinks[2].append((ready, error)),
            on_error=sinks[3].append,
        )
        self.addAsyncCleanup(conn.stop)
        await conn.start()
        self.assertTrue(conn.ready)
        self.assertTrue(await conn.send_audio(pcm))
        self.assertTrue(await conn.commit())
        self.assertTrue(await wait_until(lambda: len(sinks[1]) == 1, timeout=3.0))
        self.assertTrue(await wait_until(lambda: len(sinks[0]) == 1, timeout=3.0))
        self.assertEqual(sinks[0], ["你好"])
        self.assertEqual(sinks[1], ["你好世界"])
        self.assertEqual(sinks[2], [])  # no state events on the first connect
        self.assertEqual(sinks[3], [])
        self.assertEqual(log.paths[0], "/asr?lang=zh")
        self.assertEqual(log.auth_headers[0], "Bearer stream-secret-0001")
        self.assertTrue(await wait_until(lambda: len(log.messages) >= 2, timeout=3.0))
        audio = [m for m in log.messages if m.get("type") == "audio"]
        self.assertEqual(len(audio), 1)
        self.assertEqual(base64.b64decode(audio[0]["data"]), pcm)
        self.assertEqual(log.messages[-1], {"type": "eof"})
        await conn.stop()
        await conn.stop()
        self.assertFalse(conn.ready)
        self.assertIsNone(conn.task)
        self.assertTrue(await wait_until(lambda: log.closed == 1, timeout=3.0))
        self.assertEqual(server.errors, [])

    async def test_stream_shorthand_event_variants_and_multiple_utterances(self) -> None:
        pcm = b"\x00\x01" * 16
        counts = {"audio": 0, "eof": 0}

        async def handler(ws: Any) -> None:
            async for raw in ws:
                msg = json.loads(raw)
                log.add(msg)
                if msg.get("type") == "audio":
                    counts["audio"] += 1
                    if counts["audio"] == 1:
                        await ws.send(json.dumps({"partial": "片段"}))
                elif msg.get("type") == "eof":
                    counts["eof"] += 1
                    if counts["eof"] == 1:
                        await ws.send(json.dumps({"final": "最终一"}))
                    else:
                        await ws.send(json.dumps({"text": "最终二", "final": True}))

        log = ServerLog(handler)
        server = MockWsServer(log).start()
        self.addCleanup(server.stop)
        cfg = RealtimeConfig(
            provider="stream",
            endpoint=f"{server.url}/asr",
            key="",
        )
        sinks = _collect()
        conn = RealtimeConnection(
            cfg,
            connect_timeout=2.0,
            handshake_timeout=2.0,
            backoff_initial=0.05,
            backoff_max=0.1,
            on_partial=sinks[0].append,
            on_final=sinks[1].append,
            on_state=lambda ready, error: sinks[2].append((ready, error)),
            on_error=sinks[3].append,
        )
        self.addAsyncCleanup(conn.stop)
        await conn.start()
        self.assertTrue(await conn.send_audio(pcm))
        await conn.commit()
        self.assertTrue(await wait_until(lambda: sinks[1] == ["最终一"], timeout=3.0))
        self.assertTrue(await conn.send_audio(pcm))
        await conn.commit()
        self.assertTrue(await wait_until(lambda: sinks[1] == ["最终一", "最终二"], timeout=3.0))
        self.assertEqual(sinks[0], ["片段"])
        self.assertEqual(sinks[2], [])
        self.assertEqual(sinks[3], [])
        self.assertEqual(log.auth_headers[0], None)  # no key -> no Authorization header
        self.assertEqual(len([m for m in log.messages if m.get("type") == "audio"]), 2)
        self.assertEqual(len([m for m in log.messages if m.get("type") == "eof"]), 2)
        await conn.stop()
        self.assertTrue(await wait_until(lambda: log.closed == 1, timeout=3.0))
        self.assertEqual(server.errors, [])

    # -- openai-realtime provider -----------------------------------------

    async def test_openai_session_update_auth_resample_and_transcripts(self) -> None:
        seen = {"partial": False}

        async def handler(ws: Any) -> None:
            async for raw in ws:
                msg = json.loads(raw)
                log.add(msg)
                etype = msg.get("type")
                if etype == "session.update":
                    await ws.send(json.dumps({"type": "session.updated"}))
                elif etype == "input_audio_buffer.append" and not seen["partial"]:
                    seen["partial"] = True
                    await ws.send(
                        json.dumps(
                            {
                                "type": "conversation.item.input_audio_transcription.delta",
                                "item_id": "item-1",
                                "delta": "你",
                            }
                        )
                    )
                    await ws.send(
                        json.dumps(
                            {
                                "type": "conversation.item.input_audio_transcription.delta",
                                "item_id": "item-1",
                                "delta": "好",
                            }
                        )
                    )
                elif etype == "input_audio_buffer.commit":
                    await ws.send(
                        json.dumps(
                            {
                                "type": "conversation.item.input_audio_transcription.completed",
                                "item_id": "item-1",
                                "transcript": "你好",
                            }
                        )
                    )

        log = ServerLog(handler)
        server = MockWsServer(log).start()
        self.addCleanup(server.stop)
        cfg = resolve_realtime_config(
            {
                "realtimeProvider": "openai-realtime",
                "realtimeEndpoint": f"{server.url}/v1/realtime?intent=transcription",
                "realtimeKey": "sk-test-secret-123456",
                "language": "zh",
            }
        )
        self.assertEqual(cfg.model, OPENAI_REALTIME_DEFAULT_MODEL)
        sinks = _collect()
        conn = RealtimeConnection(
            cfg,
            connect_timeout=2.0,
            handshake_timeout=2.0,
            backoff_initial=0.05,
            backoff_max=0.1,
            on_partial=sinks[0].append,
            on_final=sinks[1].append,
            on_state=lambda ready, error: sinks[2].append((ready, error)),
            on_error=sinks[3].append,
        )
        self.addAsyncCleanup(conn.stop)
        await conn.start()
        self.assertTrue(conn.ready)
        # 800 samples at 16 kHz -> 1200 samples at 24 kHz -> 2400 bytes.
        self.assertTrue(await conn.send_audio(b"\x00\x00" * 800))
        self.assertTrue(await conn.commit())
        self.assertTrue(await wait_until(lambda: sinks[1] == ["你好"], timeout=3.0))
        self.assertEqual(sinks[0], ["你", "你好"])
        self.assertEqual(sinks[2], [])
        self.assertEqual(sinks[3], [])
        self.assertEqual(log.paths[0], "/v1/realtime?intent=transcription")
        self.assertEqual(log.auth_headers[0], "Bearer sk-test-secret-123456")
        messages = log.snapshot()
        self.assertEqual(messages[0]["type"], "session.update")
        session = messages[0]["session"]
        self.assertEqual(session["type"], "transcription")
        audio_in = session["audio"]["input"]
        self.assertEqual(audio_in["format"], {"type": "audio/pcm", "rate": 24000})
        self.assertEqual(audio_in["transcription"]["model"], OPENAI_REALTIME_DEFAULT_MODEL)
        self.assertEqual(audio_in["transcription"]["language"], "zh")
        self.assertIsNone(audio_in["turn_detection"])
        appends = [m for m in messages if m.get("type") == "input_audio_buffer.append"]
        self.assertEqual(len(appends), 1)
        self.assertEqual(len(base64.b64decode(appends[0]["audio"])), 2400)
        self.assertEqual(messages[-1], {"type": "input_audio_buffer.commit"})
        await conn.stop()
        self.assertTrue(await wait_until(lambda: log.closed == 1, timeout=3.0))
        self.assertEqual(server.errors, [])

    async def test_openai_response_audio_transcript_channel(self) -> None:
        seen = {"partial": False}

        async def handler(ws: Any) -> None:
            async for raw in ws:
                msg = json.loads(raw)
                log.add(msg)
                etype = msg.get("type")
                if etype == "session.update":
                    # ``session.created`` is accepted as a handshake ack too.
                    await ws.send(json.dumps({"type": "session.created", "session": {"id": "s1"}}))
                elif etype == "input_audio_buffer.append" and not seen["partial"]:
                    seen["partial"] = True
                    await ws.send(
                        json.dumps(
                            {
                                "type": "response.audio_transcript.delta",
                                "response_id": "resp-1",
                                "delta": "世",
                            }
                        )
                    )
                    await ws.send(
                        json.dumps(
                            {
                                "type": "response.audio_transcript.delta",
                                "response_id": "resp-1",
                                "delta": "界",
                            }
                        )
                    )
                elif etype == "input_audio_buffer.commit":
                    await ws.send(
                        json.dumps(
                            {
                                "type": "response.audio_transcript.done",
                                "response_id": "resp-1",
                                "transcript": "世界",
                            }
                        )
                    )

        log = ServerLog(handler)
        server = MockWsServer(log).start()
        self.addCleanup(server.stop)
        cfg = RealtimeConfig(
            provider="openai-realtime",
            endpoint=f"{server.url}/rt",
            key="sk-resp-secret-1",
            model="",
            language="",
        )
        sinks = _collect()
        conn = RealtimeConnection(
            cfg,
            connect_timeout=2.0,
            handshake_timeout=2.0,
            on_partial=sinks[0].append,
            on_final=sinks[1].append,
            on_state=lambda ready, error: sinks[2].append((ready, error)),
            on_error=sinks[3].append,
        )
        self.addAsyncCleanup(conn.stop)
        await conn.start()
        self.assertTrue(conn.ready)
        await conn.send_audio(b"\x00\x00" * 16)
        await conn.commit()
        self.assertTrue(await wait_until(lambda: sinks[1] == ["世界"], timeout=3.0))
        self.assertEqual(sinks[0], ["世", "世界"])
        self.assertEqual(sinks[2], [])
        self.assertEqual(sinks[3], [])
        await conn.stop()

    async def test_openai_handshake_error_is_sanitized(self) -> None:
        secret = "sk-leak-secret-123456"

        async def handler(ws: Any) -> None:
            async for raw in ws:
                msg = json.loads(raw)
                log.add(msg)
                if msg.get("type") == "session.update":
                    await ws.send(json.dumps({"type": "error", "error": {"message": f"Invalid API key {secret}"}}))

        log = ServerLog(handler)
        server = MockWsServer(log).start()
        self.addCleanup(server.stop)
        cfg = RealtimeConfig(
            provider="openai-realtime",
            endpoint=f"{server.url}/rt",
            key=secret,
        )
        conn = RealtimeConnection(cfg, connect_timeout=2.0, handshake_timeout=2.0)
        self.addAsyncCleanup(conn.stop)
        with self.assertRaises(RealtimeHandshakeError) as ctx:
            await conn.start()
        message = str(ctx.exception)
        self.assertIn("实时语音握手失败", message)
        self.assertNotIn(secret, message)
        self.assertIn("***", message)
        self.assertFalse(conn.ready)
        self.assertIsNone(conn.task)
        await conn.stop()
        await conn.stop()
        self.assertTrue(await wait_until(lambda: log.closed == 1, timeout=3.0))
        self.assertEqual(server.errors, [])

    async def test_openai_runtime_error_event_reported_and_sanitized(self) -> None:
        secret = "sk-rt-secret-987654"
        sent = {"error": False}

        async def handler(ws: Any) -> None:
            async for raw in ws:
                msg = json.loads(raw)
                log.add(msg)
                etype = msg.get("type")
                if etype == "session.update":
                    await ws.send(json.dumps({"type": "session.updated"}))
                elif etype == "input_audio_buffer.append" and not sent["error"]:
                    sent["error"] = True
                    await ws.send(json.dumps({"type": "error", "error": {"message": f"quota exceeded for {secret}"}}))
                elif etype == "input_audio_buffer.commit":
                    await ws.send(
                        json.dumps(
                            {
                                "type": "conversation.item.input_audio_transcription.completed",
                                "item_id": "it-err",
                                "transcript": "仍然可用",
                            }
                        )
                    )

        log = ServerLog(handler)
        server = MockWsServer(log).start()
        self.addCleanup(server.stop)
        cfg = RealtimeConfig(
            provider="openai-realtime",
            endpoint=f"{server.url}/rt",
            key=secret,
        )
        sinks = _collect()
        conn = RealtimeConnection(
            cfg,
            connect_timeout=2.0,
            handshake_timeout=2.0,
            on_partial=sinks[0].append,
            on_final=sinks[1].append,
            on_state=lambda ready, error: sinks[2].append((ready, error)),
            on_error=sinks[3].append,
        )
        self.addAsyncCleanup(conn.stop)
        await conn.start()
        await conn.send_audio(b"\x00\x00" * 16)
        self.assertTrue(await wait_until(lambda: len(sinks[3]) == 1, timeout=3.0))
        error = sinks[3][0]
        self.assertIn("quota exceeded", error)
        self.assertNotIn(secret, error)
        self.assertIn("***", error)
        self.assertTrue(conn.ready)  # a protocol error event does not kill the link
        self.assertEqual(sinks[2], [])
        await conn.commit()
        self.assertTrue(await wait_until(lambda: sinks[1] == ["仍然可用"], timeout=3.0))
        self.assertEqual(sinks[0], [])
        await conn.stop()

    # -- gemini-live provider ---------------------------------------------

    async def test_gemini_setup_key_query_audio_and_transcription(self) -> None:
        pcm = b"\x01\x02" * 24
        chunks = {"count": 0}

        async def handler(ws: Any) -> None:
            async for raw in ws:
                msg = json.loads(raw)
                log.add(msg)
                if "setup" in msg:
                    await ws.send(json.dumps({"setupComplete": {}}))
                elif "realtimeInput" in msg:
                    chunks["count"] += 1
                    n = chunks["count"]
                    if n == 1:
                        await ws.send(json.dumps({"serverContent": {"inputTranscription": {"text": "你"}}}))
                    elif n == 2:
                        await ws.send(json.dumps({"serverContent": {"inputTranscription": {"text": "好"}}}))
                    elif n == 3:
                        await ws.send(json.dumps({"serverContent": {"inputTranscription": {"finished": True}}}))

        log = ServerLog(handler)
        server = MockWsServer(log).start()
        self.addCleanup(server.stop)
        cfg = resolve_realtime_config(
            {
                "realtimeProvider": "gemini-live",
                "realtimeEndpoint": f"{server.url}/ws",
                "realtimeKey": "gem-secret-0001",
                "language": "zh",
            }
        )
        self.assertEqual(cfg.endpoint, f"{server.url}/ws?key=gem-secret-0001")
        sinks = _collect()
        conn = RealtimeConnection(
            cfg,
            connect_timeout=2.0,
            handshake_timeout=2.0,
            on_partial=sinks[0].append,
            on_final=sinks[1].append,
            on_state=lambda ready, error: sinks[2].append((ready, error)),
            on_error=sinks[3].append,
        )
        self.addAsyncCleanup(conn.stop)
        await conn.start()
        self.assertTrue(conn.ready)
        # Three audio chunks drive the mock server: partial "你", partial "你好",
        # then transcription.finished -> final "你好".
        self.assertTrue(await conn.send_audio(pcm))
        self.assertTrue(await conn.send_audio(pcm))
        self.assertTrue(await conn.send_audio(pcm))
        self.assertTrue(await conn.commit())  # no-op: True without a message
        self.assertTrue(await wait_until(lambda: sinks[1] == ["你好"], timeout=3.0))
        self.assertEqual(sinks[0], ["你", "你好"])
        self.assertEqual(sinks[2], [])
        self.assertEqual(sinks[3], [])
        self.assertEqual(log.paths[0], "/ws?key=gem-secret-0001")
        self.assertIsNone(log.auth_headers[0])
        messages = log.snapshot()
        setup = messages[0]["setup"]
        self.assertEqual(setup["model"], f"models/{GEMINI_LIVE_DEFAULT_MODEL}")
        self.assertEqual(setup["generationConfig"], {"responseModalities": ["TEXT"]})
        self.assertEqual(setup["inputAudioTranscription"], {})
        audio = [m for m in messages if "realtimeInput" in m]
        self.assertEqual(len(audio), 3)
        self.assertEqual(audio[0]["realtimeInput"]["audio"]["mimeType"], "audio/pcm;rate=16000")
        self.assertEqual(base64.b64decode(audio[0]["realtimeInput"]["audio"]["data"]), pcm)
        await conn.stop()
        self.assertTrue(await wait_until(lambda: log.closed == 1, timeout=3.0))
        self.assertEqual(server.errors, [])

    async def test_gemini_turn_complete_emits_final_and_empty_turn_is_ignored(self) -> None:
        chunks = {"count": 0}

        async def handler(ws: Any) -> None:
            async for raw in ws:
                msg = json.loads(raw)
                log.add(msg)
                if "setup" in msg:
                    await ws.send(json.dumps({"setupComplete": {}}))
                elif "realtimeInput" in msg:
                    chunks["count"] += 1
                    if chunks["count"] == 1:
                        await ws.send(
                            json.dumps(
                                {
                                    "serverContent": {
                                        "inputTranscription": {"text": "测试"},
                                        "turnComplete": True,
                                    }
                                }
                            )
                        )
                    else:
                        # Empty buffer: a second turnComplete must not create a final.
                        await ws.send(json.dumps({"serverContent": {"turnComplete": True}}))

        log = ServerLog(handler)
        server = MockWsServer(log).start()
        self.addCleanup(server.stop)
        cfg = resolve_realtime_config(
            {
                "realtimeProvider": "gemini-live",
                "realtimeEndpoint": f"{server.url}/ws",
                "realtimeKey": "gem-key-2",
            }
        )
        sinks = _collect()
        conn = RealtimeConnection(
            cfg,
            connect_timeout=2.0,
            handshake_timeout=2.0,
            on_partial=sinks[0].append,
            on_final=sinks[1].append,
            on_state=lambda ready, error: sinks[2].append((ready, error)),
            on_error=sinks[3].append,
        )
        self.addAsyncCleanup(conn.stop)
        await conn.start()
        await conn.send_audio(b"\x00\x00" * 16)
        await conn.send_audio(b"\x00\x00" * 16)
        self.assertTrue(await wait_until(lambda: sinks[1] == ["测试"], timeout=3.0))
        await asyncio.sleep(0.1)
        self.assertEqual(sinks[0], ["测试"])
        self.assertEqual(sinks[1], ["测试"])
        await conn.stop()

    async def test_gemini_placeholder_key_is_substituted_and_hidden(self) -> None:
        async def handler(ws: Any) -> None:
            async for raw in ws:
                msg = json.loads(raw)
                log.add(msg)
                if "setup" in msg:
                    await ws.send(json.dumps({"setupComplete": {}}))

        log = ServerLog(handler)
        server = MockWsServer(log).start()
        self.addCleanup(server.stop)
        cfg = resolve_realtime_config(
            {
                "realtimeProvider": "gemini-live",
                "realtimeEndpoint": f"{server.url}/ws?key={{key}}&alt=1",
                "realtimeKey": "ph-secret-777",
            }
        )
        self.assertEqual(cfg.endpoint, f"{server.url}/ws?key=ph-secret-777&alt=1")
        self.assertNotIn("ph-secret-777", cfg.safe_url())
        conn = RealtimeConnection(cfg, connect_timeout=2.0, handshake_timeout=2.0)
        self.addAsyncCleanup(conn.stop)
        await conn.start()
        self.assertTrue(conn.ready)
        self.assertEqual(log.paths[0], "/ws?key=ph-secret-777&alt=1")
        await conn.stop()
        self.assertTrue(await wait_until(lambda: log.closed == 1, timeout=3.0))

    # -- reconnect / error paths ------------------------------------------

    async def test_server_disconnect_reports_state_and_reconnects(self) -> None:
        async def handler(ws: Any) -> None:
            if log.connections == 1:
                async for raw in ws:
                    msg = json.loads(raw)
                    log.add(msg)
                    if msg.get("type") == "audio":
                        await ws.close(code=1011, reason="boom")
                        return
            else:
                async for raw in ws:
                    msg = json.loads(raw)
                    log.add(msg)
                    if msg.get("type") == "audio":
                        await ws.send(json.dumps({"type": "partial", "text": "重连"}))
                    elif msg.get("type") == "eof":
                        await ws.send(json.dumps({"type": "final", "text": "重连成功"}))

        log = ServerLog(handler)
        server = MockWsServer(log).start()
        self.addCleanup(server.stop)
        cfg = RealtimeConfig(
            provider="stream",
            endpoint=f"{server.url}/asr",
            key="rt-reconnect-key",
        )
        sinks = _collect()
        conn = RealtimeConnection(
            cfg,
            connect_timeout=2.0,
            handshake_timeout=2.0,
            backoff_initial=0.03,
            backoff_max=0.06,
            on_partial=sinks[0].append,
            on_final=sinks[1].append,
            on_state=lambda ready, error: sinks[2].append((ready, error)),
            on_error=sinks[3].append,
        )
        self.addAsyncCleanup(conn.stop)
        await conn.start()
        self.assertTrue(conn.ready)
        await conn.send_audio(b"\x00\x00" * 16)
        await conn.commit()
        self.assertTrue(await wait_until(lambda: len(sinks[2]) >= 1, timeout=3.0))
        self.assertIs(sinks[2][0][0], False)
        self.assertIn("断开", sinks[2][0][1] or "")
        self.assertTrue(await wait_until(lambda: (True, None) in sinks[2], timeout=3.0))
        self.assertTrue(await wait_until(lambda: conn.ready, timeout=3.0))
        self.assertEqual(sinks[3], [])
        self.assertTrue(await conn.send_audio(b"\x00\x00" * 16))
        self.assertTrue(await conn.commit())
        self.assertTrue(await wait_until(lambda: sinks[1] == ["重连成功"], timeout=3.0))
        self.assertEqual(sinks[0], ["重连"])
        self.assertGreaterEqual(log.connections, 2)
        await conn.stop()
        self.assertTrue(await wait_until(lambda: log.closed == log.connections, timeout=3.0))
        self.assertEqual(server.errors, [])

    async def test_initial_connection_refused_raises_sanitized(self) -> None:
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        port = int(sock.getsockname()[1])
        sock.close()
        secret = "sk-unreachable-secret-424242"
        cfg = resolve_realtime_config(
            {
                "realtimeProvider": "stream",
                "realtimeEndpoint": f"ws://127.0.0.1:{port}/asr",
                "realtimeKey": secret,
            }
        )
        conn = RealtimeConnection(cfg, connect_timeout=0.5, handshake_timeout=0.5)
        with self.assertRaises(RuntimeError) as ctx:
            await conn.start()
        message = str(ctx.exception)
        self.assertIn("无法连接实时语音服务", message)
        self.assertIn("127.0.0.1", message)
        self.assertNotIn(secret, message)
        self.assertFalse(conn.ready)
        self.assertIsNone(conn.task)
        await conn.stop()
        await conn.stop()
        self.assertFalse(await conn.send_audio(b"\x00\x00"))
        self.assertFalse(await conn.commit())

    async def test_handshake_timeout_raises_and_closes_socket(self) -> None:
        async def handler(ws: Any) -> None:
            async for _ in ws:  # consume session.update, never acknowledge
                pass

        log = ServerLog(handler)
        server = MockWsServer(log).start()
        self.addCleanup(server.stop)
        cfg = resolve_realtime_config(
            {
                "realtimeProvider": "openai-realtime",
                "realtimeEndpoint": f"{server.url}/rt",
                "realtimeKey": "sk-timeout-secret-555",
            }
        )
        conn = RealtimeConnection(
            cfg,
            connect_timeout=1.0,
            handshake_timeout=0.15,
            backoff_initial=0.05,
        )
        started = time.monotonic()
        with self.assertRaises(RealtimeHandshakeError) as ctx:
            await conn.start()
        elapsed = time.monotonic() - started
        self.assertIn("实时语音握手超时", str(ctx.exception))
        self.assertLess(elapsed, 2.0)
        self.assertFalse(conn.ready)
        self.assertIsNone(conn.task)
        await conn.stop()
        self.assertTrue(await wait_until(lambda: log.closed == 1, timeout=3.0))
        self.assertEqual(server.errors, [])

    async def test_initial_handshake_error_then_restart_succeeds(self) -> None:
        state = {"fail": True}
        secret = "sk-restart-secret-111"

        async def handler(ws: Any) -> None:
            async for raw in ws:
                msg = json.loads(raw)
                log.add(msg)
                etype = msg.get("type")
                if etype == "session.update":
                    if state["fail"]:
                        await ws.send(json.dumps({"type": "error", "error": {"message": f"invalid key {secret}"}}))
                    else:
                        await ws.send(json.dumps({"type": "session.updated"}))
                elif etype == "input_audio_buffer.commit":
                    await ws.send(
                        json.dumps(
                            {
                                "type": "conversation.item.input_audio_transcription.completed",
                                "item_id": "it1",
                                "transcript": "恢复了",
                            }
                        )
                    )

        log = ServerLog(handler)
        server = MockWsServer(log).start()
        self.addCleanup(server.stop)
        cfg = resolve_realtime_config(
            {
                "realtimeProvider": "openai-realtime",
                "realtimeEndpoint": f"{server.url}/rt",
                "realtimeKey": secret,
            }
        )
        sinks = _collect()
        conn = RealtimeConnection(
            cfg,
            connect_timeout=2.0,
            handshake_timeout=2.0,
            backoff_initial=0.05,
            on_partial=sinks[0].append,
            on_final=sinks[1].append,
            on_state=lambda ready, error: sinks[2].append((ready, error)),
            on_error=sinks[3].append,
        )
        self.addAsyncCleanup(conn.stop)
        with self.assertRaises(RealtimeHandshakeError) as ctx:
            await conn.start()
        message = str(ctx.exception)
        self.assertIn("实时语音握手失败", message)
        self.assertNotIn(secret, message)
        self.assertIn("***", message)
        self.assertFalse(conn.ready)
        self.assertTrue(await wait_until(lambda: log.closed == 1, timeout=3.0))
        self.assertEqual(sinks[2], [])
        self.assertEqual(sinks[3], [])
        state["fail"] = False
        await conn.start()
        self.assertTrue(conn.ready)
        await conn.send_audio(b"\x00\x00" * 16)
        await conn.commit()
        self.assertTrue(await wait_until(lambda: sinks[1] == ["恢复了"], timeout=3.0))
        self.assertEqual(log.connections, 2)
        await conn.stop()
        self.assertTrue(await wait_until(lambda: log.closed == 2, timeout=3.0))
        self.assertEqual(server.errors, [])

    async def test_reconnect_handshake_failures_reported_then_recovers(self) -> None:
        state = {"mode": "ok"}
        secret = "sk-retry-secret-222"

        async def handler(ws: Any) -> None:
            mode = state["mode"]
            if mode == "drop":
                # Accept TCP/WS then close before the handshake ack.
                await ws.close()
                return
            raw = await ws.recv()
            msg = json.loads(raw)
            log.add(msg)
            if msg.get("type") == "session.update":
                await ws.send(json.dumps({"type": "session.updated"}))
            async for raw in ws:
                msg = json.loads(raw)
                log.add(msg)
                if state["mode"] != "ok":
                    await ws.close()
                    return
                if msg.get("type") == "input_audio_buffer.commit":
                    await ws.send(
                        json.dumps(
                            {
                                "type": "conversation.item.input_audio_transcription.completed",
                                "item_id": "it-2",
                                "transcript": "恢复",
                            }
                        )
                    )

        log = ServerLog(handler)
        server = MockWsServer(log).start()
        self.addCleanup(server.stop)
        cfg = resolve_realtime_config(
            {
                "realtimeProvider": "openai-realtime",
                "realtimeEndpoint": f"{server.url}/rt",
                "realtimeKey": secret,
            }
        )
        sinks = _collect()
        conn = RealtimeConnection(
            cfg,
            connect_timeout=2.0,
            handshake_timeout=2.0,
            backoff_initial=0.02,
            backoff_max=0.04,
            on_partial=sinks[0].append,
            on_final=sinks[1].append,
            on_state=lambda ready, error: sinks[2].append((ready, error)),
            on_error=sinks[3].append,
        )
        self.addAsyncCleanup(conn.stop)
        await conn.start()
        self.assertTrue(conn.ready)
        state["mode"] = "drop"
        await conn.send_audio(b"\x00\x00" * 16)  # triggers handler close
        self.assertTrue(await wait_until(lambda: len(sinks[2]) >= 1, timeout=3.0))
        self.assertIs(sinks[2][0][0], False)
        self.assertIn("断开", sinks[2][0][1] or "")
        self.assertTrue(await wait_until(lambda: len(sinks[3]) >= 1 and log.connections >= 3, timeout=3.0))
        self.assertTrue(all("握手完成前断开连接" in e for e in sinks[3]))
        self.assertTrue(all(secret not in e for e in sinks[3]))
        self.assertFalse(conn.ready)
        state["mode"] = "ok"
        self.assertTrue(await wait_until(lambda: (True, None) in sinks[2], timeout=3.0))
        self.assertTrue(await wait_until(lambda: conn.ready, timeout=3.0))
        self.assertTrue(await conn.send_audio(b"\x00\x00" * 16))
        self.assertTrue(await conn.commit())
        self.assertTrue(await wait_until(lambda: sinks[1] == ["恢复"], timeout=3.0))
        await conn.stop()
        self.assertTrue(await wait_until(lambda: log.closed == log.connections, timeout=3.0))
        self.assertEqual(server.errors, [])

    async def test_malformed_messages_reported_once_and_connection_survives(self) -> None:
        seen = {"sent": False}

        async def handler(ws: Any) -> None:
            async for raw in ws:
                msg = json.loads(raw)
                log.add(msg)
                etype = msg.get("type")
                if etype == "session.update":
                    await ws.send(json.dumps({"type": "session.updated"}))
                elif etype == "input_audio_buffer.append" and not seen["sent"]:
                    seen["sent"] = True
                    await ws.send("not json at all")
                    await ws.send("{also broken")
                elif etype == "input_audio_buffer.commit":
                    await ws.send(
                        json.dumps(
                            {
                                "type": "conversation.item.input_audio_transcription.completed",
                                "item_id": "m1",
                                "transcript": "仍可用",
                            }
                        )
                    )

        log = ServerLog(handler)
        server = MockWsServer(log).start()
        self.addCleanup(server.stop)
        cfg = RealtimeConfig(
            provider="openai-realtime",
            endpoint=f"{server.url}/rt",
            key="sk-malformed-1",
        )
        sinks = _collect()
        conn = RealtimeConnection(
            cfg,
            connect_timeout=2.0,
            handshake_timeout=2.0,
            on_partial=sinks[0].append,
            on_final=sinks[1].append,
            on_state=lambda ready, error: sinks[2].append((ready, error)),
            on_error=sinks[3].append,
        )
        self.addAsyncCleanup(conn.stop)
        await conn.start()
        await conn.send_audio(b"\x00\x00" * 16)
        self.assertTrue(await wait_until(lambda: len(sinks[3]) >= 1, timeout=3.0))
        await asyncio.sleep(0.1)
        self.assertEqual(sinks[3], ["实时语音服务返回了无法解析的消息"])
        self.assertTrue(conn.ready)
        await conn.commit()
        self.assertTrue(await wait_until(lambda: sinks[1] == ["仍可用"], timeout=3.0))
        self.assertEqual(sinks[0], [])
        await conn.stop()

    async def test_stop_cancels_reconnect_backoff_quickly(self) -> None:
        async def handler(ws: Any) -> None:
            await ws.close()

        log = ServerLog(handler)
        server = MockWsServer(log).start()
        self.addCleanup(server.stop)
        cfg = RealtimeConfig(provider="stream", endpoint=f"{server.url}/asr")
        sinks = _collect()
        conn = RealtimeConnection(
            cfg,
            connect_timeout=2.0,
            handshake_timeout=2.0,
            backoff_initial=5.0,
            backoff_max=5.0,
            on_partial=sinks[0].append,
            on_final=sinks[1].append,
            on_state=lambda ready, error: sinks[2].append((ready, error)),
            on_error=sinks[3].append,
        )
        self.addAsyncCleanup(conn.stop)
        await conn.start()
        self.assertTrue(await wait_until(lambda: len(sinks[2]) >= 1, timeout=3.0))
        self.assertIs(sinks[2][0][0], False)
        started = time.monotonic()
        await conn.stop()
        elapsed = time.monotonic() - started
        self.assertLess(elapsed, 1.5)
        self.assertFalse(conn.ready)
        self.assertIsNone(conn.task)
        self.assertTrue(await wait_until(lambda: log.closed == 1, timeout=3.0))
        await asyncio.sleep(0.15)
        self.assertEqual(log.connections, 1)  # no reconnect after stop
        self.assertEqual(server.errors, [])

    async def test_send_and_commit_before_start_return_false(self) -> None:
        cfg = RealtimeConfig(provider="stream", endpoint="ws://127.0.0.1:1/never")
        conn = RealtimeConnection(cfg)
        self.assertFalse(conn.ready)
        self.assertFalse(await conn.send_audio(b"\x00\x00"))
        self.assertFalse(await conn.commit())
        await conn.stop()
        await conn.stop()
        self.assertFalse(conn.ready)


class RealtimeVoiceServiceIntegrationTests(_AsyncVoiceTest):
    """End-to-end local mock WebSocket servers driven by :class:`VoiceService`."""

    async def _start_service(
        self,
        voice: dict[str, Any],
        factory: StreamFactory,
        timeout: float = 6.0,
    ) -> tuple[VoiceService, Any]:
        svc, collector = self.make_service(voice, vad=ThresholdVad(), stream_factory=factory)
        await svc.start()
        ok = await wait_until(
            lambda: svc.asr_ready and bool(factory.created) and factory.created[0].started,
            timeout=timeout,
        )
        self.assertTrue(ok, f"service did not start; voice={collector.last_voice()}")
        return svc, collector

    @staticmethod
    def _feed_utterance(stream: Any, speech_frames: int = 12) -> None:
        stream.feed(*_frames(speech_bytes(speech_frames)))
        stream.feed(*_frames(silence_bytes(END_SILENCE_FRAMES)))

    async def test_stream_provider_end_to_end(self) -> None:
        async def handler(ws: Any) -> None:
            async for raw in ws:
                msg = json.loads(raw)
                log.add(msg)
                if msg.get("type") == "audio":
                    n = len([m for m in log.messages if m.get("type") == "audio"])
                    if n == 1:
                        await ws.send(json.dumps({"type": "partial", "text": "今天"}))
                    elif n == 2:
                        await ws.send(json.dumps({"type": "partial", "text": "今天天气"}))
                elif msg.get("type") == "eof":
                    await ws.send(json.dumps({"type": "final", "text": "今天天气很好"}))

        log = ServerLog(handler)
        server = MockWsServer(log).start()
        self.addCleanup(server.stop)
        factory = StreamFactory()
        svc, c = await self._start_service(
            {
                "realtimeProvider": "stream",
                "realtimeEndpoint": f"{server.url}/asr",
                "realtimeKey": "rt-stream-key",
                "language": "zh",
            },
            factory,
        )
        voice = c.last_voice()
        self.assertEqual(voice["type"], "voice")
        self.assertEqual(voice["provider"], "stream")
        self.assertEqual(voice["mode"], "remote")
        self.assertTrue(voice["enabled"])
        self.assertTrue(voice["asrReady"])
        self.assertIsNone(voice["error"])
        stream = factory.created[0]
        self._feed_utterance(stream)
        self.assertTrue(
            await wait_until(lambda: c.snapshot("finals") == ["今天天气很好"], timeout=5.0),
            f"finals={c.snapshot('finals')} voice={c.last_voice()} notices={c.snapshot('notices')}",
        )
        self.assertEqual(c.snapshot("partials"), ["今天", "今天天气"])
        self.assertEqual(c.snapshot("listening"), [True, False])
        await wait_until(lambda: len([m for m in log.messages if m.get("type") == "eof"]) == 1, timeout=3.0)
        audio = [m for m in log.messages if m.get("type") == "audio"]
        self.assertEqual(_sized_audio(audio), [RT_CHUNK_BYTES] * 8 + [FRAME_BYTES])
        eof_index = next(i for i, m in enumerate(log.messages) if m.get("type") == "eof")
        self.assertEqual(eof_index, len(log.messages) - 1)
        self.assertEqual(log.auth_headers[0], "Bearer rt-stream-key")
        self.assertEqual(log.paths[0], "/asr")
        await svc.stop()
        self.assertFalse(svc.asr_ready)
        self.assertIsNone(svc._capture_thread)
        await svc.stop()
        self.assertTrue(await wait_until(lambda: log.closed == 1, timeout=3.0))
        self.assertEqual(server.errors, [])

    async def test_openai_realtime_provider_end_to_end(self) -> None:
        seen = {"partial": False, "bytes": 0}

        async def handler(ws: Any) -> None:
            async for raw in ws:
                msg = json.loads(raw)
                log.add(msg)
                etype = msg.get("type")
                if etype == "session.update":
                    await ws.send(json.dumps({"type": "session.updated"}))
                elif etype == "input_audio_buffer.append":
                    seen["bytes"] += len(base64.b64decode(msg.get("audio") or ""))
                    if not seen["partial"]:
                        seen["partial"] = True
                        await ws.send(
                            json.dumps(
                                {
                                    "type": "conversation.item.input_audio_transcription.delta",
                                    "item_id": "svc-item-1",
                                    "delta": "你好",
                                }
                            )
                        )
                elif etype == "input_audio_buffer.commit":
                    await ws.send(
                        json.dumps(
                            {
                                "type": "conversation.item.input_audio_transcription.completed",
                                "item_id": "svc-item-1",
                                "transcript": "你好世界",
                            }
                        )
                    )

        log = ServerLog(handler)
        server = MockWsServer(log).start()
        self.addCleanup(server.stop)
        factory = StreamFactory()
        svc, c = await self._start_service(
            {
                "realtimeProvider": "openai-realtime",
                "realtimeEndpoint": f"{server.url}/v1/realtime?intent=transcription",
                "realtimeKey": "oa-svc-secret-1",
                "language": "zh",
            },
            factory,
        )
        voice = c.last_voice()
        self.assertEqual(voice["provider"], "openai-realtime")
        self.assertEqual(voice["mode"], "remote")
        self.assertTrue(voice["asrReady"])
        self.assertIsNone(voice["error"])
        self._feed_utterance(factory.created[0])
        self.assertTrue(
            await wait_until(lambda: c.snapshot("finals") == ["你好世界"], timeout=5.0),
            f"finals={c.snapshot('finals')} voice={c.last_voice()} notices={c.snapshot('notices')}",
        )
        self.assertEqual(c.snapshot("partials"), ["你好"])
        self.assertEqual(c.snapshot("listening"), [True, False])
        await wait_until(
            lambda: any(m.get("type") == "input_audio_buffer.commit" for m in log.messages),
            timeout=3.0,
        )
        messages = log.snapshot()
        self.assertEqual(messages[0]["type"], "session.update")
        session = messages[0]["session"]
        self.assertEqual(session["type"], "transcription")
        self.assertEqual(session["audio"]["input"]["transcription"]["model"], OPENAI_REALTIME_DEFAULT_MODEL)
        self.assertEqual(session["audio"]["input"]["transcription"]["language"], "zh")
        self.assertEqual(seen["bytes"], 38400)  # 25600 bytes @16k -> 38400 bytes @24k
        appends = [m for m in messages if m.get("type") == "input_audio_buffer.append"]
        self.assertEqual(len(appends), 9)
        self.assertEqual(messages[-1]["type"], "input_audio_buffer.commit")
        self.assertEqual(log.auth_headers[0], "Bearer oa-svc-secret-1")
        self.assertEqual(log.paths[0], "/v1/realtime?intent=transcription")
        await svc.stop()
        self.assertIsNone(svc._capture_thread)
        self.assertTrue(await wait_until(lambda: log.closed == 1, timeout=3.0))
        self.assertEqual(server.errors, [])

    async def test_gemini_live_provider_end_to_end(self) -> None:
        chunks = {"count": 0}

        async def handler(ws: Any) -> None:
            async for raw in ws:
                msg = json.loads(raw)
                log.add(msg)
                if "setup" in msg:
                    await ws.send(json.dumps({"setupComplete": {}}))
                elif "realtimeInput" in msg:
                    chunks["count"] += 1
                    n = chunks["count"]
                    if n == 1:
                        await ws.send(json.dumps({"serverContent": {"inputTranscription": {"text": "你"}}}))
                    elif n == 2:
                        await ws.send(json.dumps({"serverContent": {"inputTranscription": {"text": "好"}}}))
                    elif n == 6:
                        await ws.send(json.dumps({"serverContent": {"turnComplete": True}}))

        log = ServerLog(handler)
        server = MockWsServer(log).start()
        self.addCleanup(server.stop)
        factory = StreamFactory()
        svc, c = await self._start_service(
            {
                "realtimeProvider": "gemini-live",
                "realtimeEndpoint": f"{server.url}/ws/gemini",
                "realtimeKey": "gem-svc-secret-2",
            },
            factory,
        )
        voice = c.last_voice()
        self.assertEqual(voice["provider"], "gemini-live")
        self.assertEqual(voice["mode"], "remote")
        self.assertTrue(voice["asrReady"])
        self.assertIsNone(voice["error"])
        self._feed_utterance(factory.created[0])
        self.assertTrue(
            await wait_until(lambda: c.snapshot("finals") == ["你好"], timeout=5.0),
            f"finals={c.snapshot('finals')} voice={c.last_voice()} notices={c.snapshot('notices')}",
        )
        self.assertEqual(c.snapshot("partials"), ["你", "你好"])
        self.assertEqual(c.snapshot("listening"), [True, False])
        await wait_until(lambda: chunks["count"] == 9, timeout=3.0)
        messages = log.snapshot()
        self.assertEqual(log.paths[0], "/ws/gemini?key=gem-svc-secret-2")
        self.assertIsNone(log.auth_headers[0])
        self.assertEqual(messages[0]["setup"]["model"], f"models/{GEMINI_LIVE_DEFAULT_MODEL}")
        audio = [m for m in messages if "realtimeInput" in m]
        self.assertEqual(len(audio), 9)
        decoded = [len(base64.b64decode(m["realtimeInput"]["audio"]["data"])) for m in audio]
        self.assertEqual(decoded, [RT_CHUNK_BYTES] * 8 + [FRAME_BYTES])
        self.assertEqual(audio[0]["realtimeInput"]["audio"]["mimeType"], "audio/pcm;rate=16000")
        await svc.stop()
        self.assertIsNone(svc._capture_thread)
        self.assertTrue(await wait_until(lambda: log.closed == 1, timeout=3.0))
        self.assertEqual(server.errors, [])

    async def test_service_reports_disconnect_and_recovers_after_reconnect(self) -> None:
        async def handler(ws: Any) -> None:
            if log.connections == 1:
                async for raw in ws:
                    msg = json.loads(raw)
                    log.add(msg)
                    if msg.get("type") == "audio":
                        await ws.close(code=1011, reason="drop")
                        return
            else:
                async for raw in ws:
                    msg = json.loads(raw)
                    log.add(msg)
                    if msg.get("type") == "audio":
                        await ws.send(json.dumps({"type": "partial", "text": "重连"}))
                    elif msg.get("type") == "eof":
                        await ws.send(json.dumps({"type": "final", "text": "重连成功"}))

        log = ServerLog(handler)
        server = MockWsServer(log).start()
        self.addCleanup(server.stop)
        factory = StreamFactory()
        svc, c = await self._start_service(
            {
                "realtimeProvider": "stream",
                "realtimeEndpoint": f"{server.url}/asr",
                "realtimeKey": "rt-reconnect-key",
            },
            factory,
        )
        stream = factory.created[0]
        stream.feed(*_frames(speech_bytes(6)))  # triggers an audio chunk -> server closes
        self.assertTrue(
            await wait_until(
                lambda: any((not e["asrReady"]) and "断开" in (e["error"] or "") for e in c.snapshot("voice")),
                timeout=5.0,
            ),
            f"voice={c.snapshot('voice')} conns={log.connections}",
        )
        self.assertTrue(await wait_until(lambda: log.connections >= 2, timeout=5.0))
        self.assertTrue(
            await wait_until(
                lambda: c.last_voice()["asrReady"] and c.last_voice()["error"] is None,
                timeout=5.0,
            ),
            f"voice={c.snapshot('voice')}",
        )
        self.assertTrue(c.last_voice()["provider"] == "stream")
        self.assertTrue(c.last_voice()["mode"] == "remote")
        # Remaining speech frames + trailing silence end the VAD utterance on the
        # reconnected socket; the server answers with a partial and the final.
        stream.feed(*_frames(speech_bytes(6)))
        stream.feed(*_frames(silence_bytes(END_SILENCE_FRAMES)))
        self.assertTrue(
            await wait_until(lambda: c.snapshot("finals") == ["重连成功"], timeout=5.0),
            f"finals={c.snapshot('finals')} partials={c.snapshot('partials')} "
            f"voice={c.last_voice()} notices={c.snapshot('notices')}",
        )
        self.assertEqual(c.snapshot("partials"), ["重连"])
        self.assertEqual(c.snapshot("listening"), [True, False])
        self.assertEqual(c.last_voice()["asrReady"], True)
        self.assertIsNone(c.last_voice()["error"])
        await svc.stop()
        self.assertFalse(svc.asr_ready)
        self.assertIsNone(svc._capture_thread)
        self.assertTrue(await wait_until(lambda: log.closed == log.connections, timeout=3.0))
        self.assertEqual(server.errors, [])

    async def test_service_stop_during_reconnect_backoff_is_fast_and_clean(self) -> None:
        async def handler(ws: Any) -> None:
            await ws.close()  # drop every connection immediately after accept

        log = ServerLog(handler)
        server = MockWsServer(log).start()
        self.addCleanup(server.stop)
        factory = StreamFactory()
        # The handler drops every connection immediately, so waiting for an
        # ``asrReady`` state here would race with the intentional reconnect.
        # Start the service directly and wait for the reconnect error instead.
        svc, c = self.make_service(
            {
                "realtimeProvider": "stream",
                "realtimeEndpoint": f"{server.url}/asr",
                "realtimeKey": "rt-stop-key",
            },
            vad=ThresholdVad(),
            stream_factory=factory,
        )
        await svc.start()
        self.assertTrue(
            await wait_until(
                lambda: any((not e["asrReady"]) and "断开" in (e["error"] or "") for e in c.snapshot("voice")),
                timeout=5.0,
            ),
            f"voice={c.snapshot('voice')} conns={log.connections}",
        )
        self.assertFalse(svc.asr_ready)
        started = time.monotonic()
        await svc.stop()
        elapsed = time.monotonic() - started
        self.assertLess(elapsed, 2.0)
        conns_after_stop = log.connections
        self.assertFalse(svc.asr_ready)
        self.assertIsNone(svc._capture_thread)
        self.assertIsNone(svc._rt_connection)
        await asyncio.sleep(0.4)
        self.assertEqual(log.connections, conns_after_stop)  # no reconnect after stop
        await svc.stop()
        await wait_until(lambda: log.closed == log.connections, timeout=3.0)
        self.assertEqual(server.errors, [])


if __name__ == "__main__":
    unittest.main()
