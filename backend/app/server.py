"""Reskydive local brain service (v0.2 voice/vision computer-use backend).

Loopback-only HTTP + WebSocket service managed by the Electron shell.

Routes:
    GET  /health          liveness probe (status/service/version/pid/uptimeMs)
    WS   /v1/session      session protocol (``/ws`` is kept as an alias)
    WS   /ws

Design:
    * One shared :class:`app.agent.Agent` instance, one shared
      :class:`app.audio.VoiceService`, many WebSocket clients.
    * Every connected client owns a bounded send queue fed by
      :meth:`Server.broadcast`; a slow client that fills its queue is dropped
      without ever blocking the agent or the other clients.
    * On connect the client immediately receives ``hello``, ``config``,
      ``voice`` and ``state``.  Disconnecting never kills the running session;
      reconnecting returns the current state/config.
    * ``shutdown`` (or Ctrl+C) stops the agent + voice pipeline, lets uvicorn
      exit and finally hard-exits if the process did not terminate in time.
    * ``--parent-pid`` arms a watchdog so the brain never outlives the shell
      as an orphan.
"""

from __future__ import annotations

import argparse
import asyncio
import hmac
import json
import logging
import os
import secrets as pysecrets
import sys
import threading
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import uvicorn
from fastapi import FastAPI, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse

from . import SERVICE_NAME, VERSION
from .agent import Agent
from .audio import VoiceService
from .config import ConfigStore
from .history import HistoryStore
from .llm import is_fake_mode

log = logging.getLogger("reskydive.server")

PLATFORM = sys.platform
DEFAULT_PORT = 8765  # `python -m app.server` without --port
CLIENT_QUEUE_MAXSIZE = 256
INACTIVITY_NOTICE = "已闲置 10 分钟，已锁定。点击浮条或按麦克风解锁。"

logging.basicConfig(
    level=logging.INFO,
    format="[brain] %(asctime)s %(levelname)s %(name)s: %(message)s",
    datefmt="%H:%M:%S",
)
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)


def _env_flag(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in ("1", "true", "yes", "on")


def _ensure_ws_token(data_dir: Any) -> str:
    """Return the per-launch WebSocket token.

    Electron generates a random token, passes it to the brain through
    ``RESKYDIVE_WS_TOKEN`` and connects with it.  When the brain is launched
    standalone (tests / debugging) and no env token is provided, a random token
    is generated and kept in a 0600 file next to the config so only the current
    user can read it.
    """
    env_token = os.environ.get("RESKYDIVE_WS_TOKEN", "").strip()
    if env_token:
        return env_token
    path = Path(data_dir) / "ws-token"
    try:
        existing = path.read_text(encoding="utf-8").strip()
        if len(existing) >= 32:
            return existing
    except OSError:
        pass
    token = pysecrets.token_urlsafe(48)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(token + "\n", encoding="utf-8")
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
        log.info("WS auth token file created at %s", path)
    except OSError as exc:
        log.error("无法写入 WS auth token 文件 %s: %s", path, exc)
    return token


def _host_ok(value: str) -> bool:
    """Accept only loopback Host headers (blocks DNS-rebinding)."""
    host = (value or "").strip().lower()
    if not host:
        return False
    if host.startswith("["):
        host = host[1:].split("]", 1)[0]
    elif host == "::1":
        return True
    elif ":" in host:
        host = host.rsplit(":", 1)[0]
    return host in ("127.0.0.1", "localhost", "::1")


def _origin_ok(value: str | None) -> bool:
    """Allow only loopback origins; Node's ws client (Electron) sends none."""
    if value is None or not value.strip():
        return True
    try:
        parsed = urlsplit(value.strip())
    except ValueError:
        return False
    return parsed.scheme in ("http", "https") and parsed.hostname in ("127.0.0.1", "localhost", "::1")


def _valid_llm_url(base: str) -> bool:
    """Validate a user-provided OpenAI-compatible base URL.

    Only http(s) is allowed; credentials in the URL are rejected; plain http
    is limited to loopback hosts (local models) while remote hosts need https.
    """
    try:
        parsed = urlsplit(base.strip())
    except ValueError:
        return False
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return False
    if parsed.username or parsed.password:
        return False
    if parsed.scheme == "http" and parsed.hostname.lower() not in ("127.0.0.1", "localhost", "::1"):
        return False
    return True


# ---------------------------------------------------------------------------
# Wake word (backend text-level gate; opt-in via voice.wakeWord)
# ---------------------------------------------------------------------------


def _wake_norm(text: str) -> str:
    return "".join(ch.lower() for ch in str(text or "") if ch.isalnum())


def apply_wake_word(text: str, wake_word: str) -> str:
    """Return the command text if it starts with the configured wake phrase.

    An empty ``wake_word`` disables gating (the input is returned unchanged).
    Returns an empty string when the utterance does not contain the wake
    phrase (or contains only the wake phrase with no command).
    """
    wake = str(wake_word or "").strip()
    if not wake:
        return str(text or "").strip()
    original = str(text or "").strip()
    wake_n = _wake_norm(wake)
    if not wake_n:
        return original
    norm = _wake_norm(original)
    if not norm.startswith(wake_n):
        return ""
    seen = 0
    for index, ch in enumerate(original):
        if ch.isalnum():
            seen += 1
        if seen >= len(wake_n):
            remainder = original[index + 1 :].lstrip(" \t,，.。!！?？:：;；-—")
            return remainder.strip()
    return ""


# ---------------------------------------------------------------------------
# Parent-process watchdog (kept from the Phase 1 skeleton)
# ---------------------------------------------------------------------------


def _watch_parent_windows(parent_pid: int) -> None:
    import ctypes

    SYNCHRONIZE = 0x00100000
    WAIT_OBJECT_0 = 0
    kernel32 = ctypes.windll.kernel32
    handle = kernel32.OpenProcess(SYNCHRONIZE, False, parent_pid)
    if not handle:
        # Parent already gone (or pid invalid): do not linger as an orphan.
        os._exit(0)
    while True:
        if kernel32.WaitForSingleObject(handle, 2000) == WAIT_OBJECT_0:
            os._exit(0)


def _watch_parent_posix(parent_pid: int) -> None:
    while True:
        try:
            os.kill(parent_pid, 0)
        except OSError:
            os._exit(0)
        time.sleep(2)


def start_parent_watchdog(parent_pid: int) -> None:
    if parent_pid <= 0 or parent_pid == os.getpid():
        return
    target = _watch_parent_windows if os.name == "nt" else _watch_parent_posix
    thread = threading.Thread(target=target, args=(parent_pid,), daemon=True, name="parent-watchdog")
    thread.start()
    log.info("parent watchdog armed pid=%s", parent_pid)


# ---------------------------------------------------------------------------
# WebSocket client wrapper
# ---------------------------------------------------------------------------


class Client:
    """One connected UI with its own bounded outbound queue."""

    def __init__(self, ws: WebSocket) -> None:
        self.ws = ws
        self.queue: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue(maxsize=CLIENT_QUEUE_MAXSIZE)
        self.sender: asyncio.Task | None = None
        self.closed = False
        self.connected_at = time.time()

    def start(self) -> None:
        self.sender = asyncio.create_task(self._sender_loop(), name="ws-sender")

    async def _sender_loop(self) -> None:
        try:
            while True:
                event = await self.queue.get()
                if event is None:
                    break
                await self.ws.send_json(event)
        except (WebSocketDisconnect, RuntimeError, ConnectionError, OSError):
            pass
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - a broken socket only affects this client
            log.debug("ws sender stopped unexpectedly", exc_info=True)
        finally:
            self.closed = True
            server = getattr(self, "owner", None)
            if server is not None:
                server.clients.discard(self)

    def enqueue(self, event: dict[str, Any]) -> bool:
        if self.closed:
            return False
        try:
            self.queue.put_nowait(event)
            return True
        except asyncio.QueueFull:
            # Slow client: drop it (never block the broadcaster).
            self.closed = True
            return False


# ---------------------------------------------------------------------------
# Server
# ---------------------------------------------------------------------------


class Server:
    """Owns the shared agent/voice services and the WebSocket fan-out."""

    def __init__(
        self,
        *,
        config: ConfigStore | None = None,
        history: HistoryStore | None = None,
        agent: Agent | None = None,
        voice: VoiceService | None = None,
        auto_voice: bool = True,
        auth_token: str | None = None,
    ) -> None:
        self.config = config
        self.history = history
        self.agent = agent
        self.voice = voice
        self.auto_voice = auto_voice
        self.auth_token = (auth_token or os.environ.get("RESKYDIVE_WS_TOKEN") or "").strip()
        self.auth_required = True
        self.clients: set[Client] = set()
        self.started_at = time.time()
        self.started = False
        self.shutdown_requested = False
        self._shutting_down = False
        self._exit_event: asyncio.Event | None = None
        self._uvicorn: Any = None
        self._cleanup_task: asyncio.Task | None = None
        self._bg_tasks: set[asyncio.Task] = set()
        self._started_flag = False

    # -- lifecycle -----------------------------------------------------------

    @property
    def data_dir(self) -> Any:
        return self.config.data_dir if self.config is not None else None

    async def startup(self) -> None:
        if self._started_flag:
            return
        self._started_flag = True
        self.started_at = time.time()
        if self._exit_event is None:
            try:
                self._exit_event = asyncio.Event()
            except Exception:
                self._exit_event = None
        if self.config is None:
            self.config = ConfigStore()
        if not self.auth_token:
            self.auth_token = _ensure_ws_token(self.config.data_dir)
        if self.history is None:
            self.history = HistoryStore(self.config.data_dir)
        if self.agent is None:
            self.agent = Agent(self.config, history=self.history, emitter=self.broadcast)
        self.agent.broadcast = self.broadcast
        await self.agent.start()

        # Screenshot retention: on startup and then once per hour.
        try:
            res = self.history.cleanup_screenshots()
            log.info("screenshot cleanup at startup: %s", res)
        except Exception:
            log.exception("startup screenshot cleanup failed")
        if self._cleanup_task is None or self._cleanup_task.done():
            self._cleanup_task = asyncio.create_task(self._cleanup_loop(), name="screenshot-cleanup")

        if self.voice is None and self.auto_voice:
            self.voice = VoiceService(
                self.config,
                emit=self._on_voice_event,
                on_partial=self._on_voice_partial,
                on_final=self._on_voice_final,
                on_listening=self._on_voice_listening,
                on_notice=self._on_voice_notice,
            )
        if self.voice is not None:
            await self.voice.start()
        if self.agent is not None:
            try:
                self.agent.attach_voice(self.voice)
            except Exception:
                log.exception("failed to attach voice to agent")
        self.started = True
        log.info(
            "brain %s started pid=%d data_dir=%s fake_llm=%s",
            VERSION,
            os.getpid(),
            self.config.data_dir,
            is_fake_mode(),
        )

    async def shutdown(self) -> None:
        if self._shutting_down:
            return
        self._shutting_down = True
        task, self._cleanup_task = self._cleanup_task, None
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
        for t in list(self._bg_tasks):
            if not t.done():
                t.cancel()
        for client in list(self.clients):
            await self._safe_close(client.ws)
        self.clients.clear()
        if self.voice is not None:
            try:
                await self.voice.shutdown()
            except Exception:
                log.exception("voice shutdown failed")
        if self.agent is not None:
            try:
                await self.agent.shutdown()
            except Exception:
                log.exception("agent shutdown failed")
        self._started_flag = False
        self.started = False
        log.info("brain stopped")

    async def _cleanup_loop(self) -> None:
        try:
            while True:
                await asyncio.sleep(3600)
                try:
                    res = self.history.cleanup_screenshots() if self.history is not None else None
                    log.info("hourly screenshot cleanup: %s", res)
                except Exception:
                    log.exception("hourly screenshot cleanup failed")
        except asyncio.CancelledError:
            raise

    # -- exit control ----------------------------------------------------------

    def attach_uvicorn(self, server: Any) -> None:
        self._uvicorn = server

    async def wait_exit_request(self) -> None:
        if self._exit_event is None:
            self._exit_event = asyncio.Event()
        await self._exit_event.wait()

    def request_exit(self, delay: float = 0.15) -> None:
        """Schedule a graceful exit (used by the ``shutdown`` command)."""
        self.shutdown_requested = True
        loop = asyncio.get_running_loop()

        async def _do() -> None:
            await asyncio.sleep(delay)
            if self._exit_event is not None:
                self._exit_event.set()
            if self._uvicorn is not None and not _env_flag("RESKYDIVE_NO_EXIT"):
                # Belt and braces: if uvicorn does not exit in time, hard-exit.
                loop.call_later(5.0, os._exit, 0)

        try:
            t = asyncio.create_task(_do(), name="server-exit")
            self._bg_tasks.add(t)
            t.add_done_callback(self._bg_tasks.discard)
        except Exception:
            log.exception("failed to schedule exit")

    # -- broadcast -------------------------------------------------------------

    def _spawn(self, coro: Any) -> asyncio.Task:
        task = asyncio.create_task(coro)
        self._bg_tasks.add(task)

        def _done(t: asyncio.Task) -> None:
            self._bg_tasks.discard(t)
            if not t.cancelled():
                try:
                    t.exception()
                except Exception:
                    pass

        task.add_done_callback(_done)
        return task

    def _send(self, client: Client, event: dict[str, Any]) -> bool:
        ok = client.enqueue(event)
        if not ok:
            self._drop_client(client)
        return ok

    def broadcast(self, event: dict[str, Any]) -> None:
        """Enqueue ``event`` for every connected client (non-blocking)."""
        if not isinstance(event, dict):
            return
        dead: list[Client] = []
        for client in list(self.clients):
            if not client.enqueue(event):
                dead.append(client)
        for client in dead:
            self._drop_client(client)

    def _drop_client(self, client: Client) -> None:
        client.closed = True
        self.clients.discard(client)
        sender = client.sender
        try:
            current = asyncio.current_task()
        except RuntimeError:
            current = None
        if sender is not None and sender is not current and not sender.done():
            sender.cancel()
        try:
            loop = asyncio.get_running_loop()
            loop.create_task(self._safe_close(client.ws))
        except RuntimeError:
            pass

    @staticmethod
    async def _safe_close(ws: WebSocket) -> None:
        try:
            await ws.close(code=1000)
        except Exception:
            pass

    # -- voice callbacks ---------------------------------------------------------

    def _on_voice_event(self, event: dict[str, Any]) -> None:
        if not isinstance(event, dict):
            return
        if event.get("type") == "audio":
            # Protocol keeps only level/speaking on the audio event.
            self.broadcast(
                {
                    "type": "audio",
                    "level": float(event.get("level", 0.0)),
                    "speaking": bool(event.get("speaking", False)),
                }
            )
            return
        self.broadcast(event)

    def _voice_wake_word(self) -> str:
        try:
            cfg = self.config.get() if self.config is not None else {}
            voice = cfg.get("voice") if isinstance(cfg, dict) else {}
            return str((voice or {}).get("wakeWord") or "").strip()
        except Exception:
            return ""

    def _on_voice_partial(self, text: str) -> None:
        if self.agent is None:
            return
        clean = apply_wake_word(text, self._voice_wake_word())
        if clean:
            self.agent.publish_user_partial(clean)

    def _on_voice_listening(self, active: bool) -> None:
        if self.agent is not None:
            self.agent.set_listening(bool(active))

    def _on_voice_final(self, text: str) -> None:
        clean = apply_wake_word(text, self._voice_wake_word())
        if self.agent is not None and clean:
            self.agent.handle_message({"type": "user_text", "text": clean, "source": "voice"})

    def _on_voice_notice(self, text: str) -> None:
        self.broadcast({"type": "notice", "level": "warn", "message": str(text)})

    # -- protocol helpers ------------------------------------------------------------

    def _hello(self) -> dict[str, Any]:
        cfg = self.config.get() if self.config is not None else {}
        voice_state = (
            self.voice.voice_info()
            if self.voice is not None
            else {
                "enabled": False,
                "asrReady": False,
                "mode": "local",
                "downloading": None,
                "error": None,
            }
        )
        shortcut = ""
        try:
            shortcut = str((cfg.get("shortcut") or {}).get("toggle") or "Alt+Space")
        except Exception:
            shortcut = "Alt+Space"
        return {
            "type": "hello",
            "service": SERVICE_NAME,
            "version": VERSION,
            "pid": os.getpid(),
            "time": int(time.time() * 1000),
            "state": self.agent.state if self.agent is not None else "idle",
            "config": self.config.public() if self.config is not None else {},
            "voice": voice_state,
            "platform": PLATFORM,
            "shortcut": shortcut,
        }

    def _config_event(self) -> dict[str, Any]:
        return {"type": "config", "config": self.config.public() if self.config is not None else {}}

    def _voice_event(self) -> dict[str, Any]:
        if self.voice is not None:
            return self.voice.voice_event()
        return {
            "type": "voice",
            "enabled": False,
            "asrReady": False,
            "mode": "local",
            "provider": "local",
            "downloading": None,
            "error": None,
        }

    def _state_event(self) -> dict[str, Any]:
        if self.agent is not None:
            return self.agent.state_event()
        return {"type": "state", "state": "idle", "detail": "", "since": int(time.time() * 1000)}

    @staticmethod
    def _error_event(message: str, fatal: bool = False) -> dict[str, Any]:
        return {"type": "error", "message": str(message), "fatal": bool(fatal)}

    # -- authentication ---------------------------------------------------------------

    def _token_from(self, headers: Any, query_token: str = "") -> str:
        headers = {str(k).lower(): str(v) for k, v in headers.items()}
        header_token = headers.get("x-reskydive-token", "").strip()
        if header_token:
            return header_token
        auth = headers.get("authorization", "").strip()
        if auth.lower().startswith("bearer "):
            return auth[7:].strip()
        return str(query_token or "").strip()

    def _authorized(self, headers: Any, query_token: str = "") -> bool:
        if not self.auth_required:
            return True
        presented = self._token_from(headers, query_token)
        expected = self.auth_token or ""
        if not expected or not presented:
            return False
        return hmac.compare_digest(presented.encode("utf-8"), expected.encode("utf-8"))

    def http_authorized(self, headers: Any, query_params: Any = None) -> bool:
        try:
            host = headers.get("host", "")
        except Exception:
            host = ""
        if not _host_ok(str(host or "")):
            return False
        token = ""
        if query_params is not None:
            token = str(query_params.get("token") or "")
        return self._authorized(headers, token)

    # -- WebSocket endpoint -----------------------------------------------------------

    async def handle_websocket(self, ws: WebSocket) -> None:
        headers = {str(k).lower(): v for k, v in ws.headers.items()}
        try:
            host = headers.get("host", "")
            origin = headers.get("origin")
            query_token = str(ws.query_params.get("token") or "")
            if not _host_ok(str(host or "")) or not _origin_ok(origin):
                log.warning("rejected websocket due to host/origin")
                await ws.close(code=1008)
                return
            if not self._authorized(headers, query_token):
                log.warning("rejected websocket due to missing/invalid token")
                await ws.close(code=1008)
                return
        except Exception:
            log.exception("websocket auth failed")
            await ws.close(code=1011)
            return
        await ws.accept()
        client = Client(ws)
        client.owner = self  # type: ignore[attr-defined]
        self.clients.add(client)
        client.start()
        try:
            # Initial snapshot: hello, config, voice, state (in this order).
            self._send(client, self._hello())
            self._send(client, self._config_event())
            self._send(client, self._voice_event())
            self._send(client, self._state_event())

            while not client.closed:
                try:
                    raw = await ws.receive()
                except WebSocketDisconnect:
                    break
                mtype = raw.get("type")
                if mtype == "websocket.disconnect":
                    break
                if mtype != "websocket.receive":
                    continue
                text = raw.get("text")
                data = raw.get("bytes")
                if text is None and data is None:
                    continue
                if text is None:
                    try:
                        text = data.decode("utf-8")  # type: ignore[union-attr]
                    except Exception:
                        self._send(client, self._error_event("消息解码失败"))
                        continue
                try:
                    message = json.loads(text)
                except (ValueError, TypeError):
                    self._send(client, self._error_event("消息不是合法 JSON"))
                    continue
                if not isinstance(message, dict) or not message.get("type"):
                    self._send(client, self._error_event("消息缺少 type"))
                    continue
                try:
                    await self._handle_client_message(client, message)
                except Exception as exc:  # noqa: BLE001 - never kill the connection on handler bugs
                    log.exception("client message handler failed type=%s", message.get("type"))
                    self._send(client, self._error_event(f"处理消息失败：{exc}"))
        except WebSocketDisconnect:
            pass
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("websocket session error")
        finally:
            self._drop_client(client)

    async def _handle_client_message(self, client: Client, msg: dict[str, Any]) -> None:
        mtype = str(msg.get("type") or "")
        agent = self.agent

        if mtype == "ping":
            self._send(client, {"type": "pong", "t": msg.get("t")})
            return

        if mtype == "user_text":
            text = str(msg.get("text") or "").strip()
            if text and agent is not None:
                agent.handle_message({"type": "user_text", "text": text})
            return

        if mtype == "stop":
            if agent is not None:
                agent.handle_message({"type": "stop"})
            return

        if mtype == "unlock":
            if agent is not None:
                agent.handle_message({"type": "unlock"})
            return

        if mtype == "approval_response":
            if agent is not None:
                agent.handle_message(
                    {
                        "type": "approval_response",
                        "id": msg.get("id"),
                        "allow": msg.get("allow"),
                    }
                )
            return

        if mtype == "set_config":
            await self._apply_set_config(client, msg)
            return

        if mtype == "get_config":
            self._send(client, self._config_event())
            return

        if mtype == "get_history":
            limit = self._safe_int(msg.get("limit"), 30)
            items = self.history.list_history(limit) if self.history is not None else []
            self._send(client, {"type": "history", "items": items})
            return

        if mtype == "get_history_detail":
            sid = msg.get("id")
            if sid is None:
                sid = msg.get("sessionId")
            detail = self.history.get_detail(str(sid or "")) if self.history is not None else None
            if detail is None:
                self._send(client, self._error_event("未找到该会话"))
                return
            payload = {"type": "history_detail"}
            payload.update(detail)
            self._send(client, payload)
            return

        if mtype == "clear_history":
            # Stop the running turn and clear its in-memory context first, so
            # the model cannot keep using history that the user just deleted
            # and the live turn cannot recreate orphan rows after the clear.
            if self.agent is not None:
                try:
                    await self.agent.cancel_current("clear_history")
                except Exception:
                    log.exception("failed to cancel turn for clear_history")
                try:
                    self.agent.clear_conversation()
                except Exception:
                    log.exception("failed to clear agent conversation")
            if self.history is not None:
                self.history.clear_history()
            self.broadcast({"type": "history", "items": []})
            self.broadcast({"type": "state", **self.agent.state_event()}) if self.agent is not None else None
            return

        if mtype == "get_memory":
            limit = self._safe_int(msg.get("limit"), 100)
            items = self.history.list_memory(limit) if self.history is not None else []
            self._send(client, {"type": "memory", "items": items})
            return

        if mtype == "clear_memory":
            if self.history is not None:
                self.history.clear_memory()
            self.broadcast({"type": "memory", "items": []})
            return

        if mtype == "delete_memory":
            mid = msg.get("id")
            if self.history is not None:
                self.history.delete_memory(mid)  # type: ignore[arg-type]
            items = self.history.list_memory(100) if self.history is not None else []
            self._send(client, {"type": "memory", "items": items})
            return

        if mtype == "test_llm":
            self._spawn(self._test_llm_task(client, msg))
            return

        if mtype == "shutdown":
            log.info("shutdown requested by client")
            self.broadcast({"type": "notice", "level": "info", "message": "服务正在关闭。"})
            self.request_exit()
            return

        self._send(client, self._error_event(f"未知消息类型：{mtype}"))
        log.info("ignored unknown client message type=%s", mtype)

    # -- set_config ---------------------------------------------------------------

    async def _apply_set_config(self, client: Client, msg: dict[str, Any]) -> None:
        patch = msg.get("patch")
        if not isinstance(patch, dict):
            self._send(client, self._error_event("set_config 缺少 patch 对象"))
            return
        try:
            changed = self.config.update(patch)
        except Exception as exc:  # noqa: BLE001
            log.exception("config update failed")
            self._send(client, self._error_event(f"配置保存失败：{exc}"))
            return
        log.info("config updated keys=%s", ",".join(changed) if changed else "(none)")
        self.broadcast(self._config_event())
        # Docs: after set_config reply with config + voice. VoiceService.reload
        # restart only when its own signature changed (otherwise it just
        # republishes the current voice state).
        if self.voice is not None:
            try:
                await self.voice.reload()
            except Exception:
                log.exception("voice reload failed")
                self.broadcast(self._voice_event())

    # -- test_llm -------------------------------------------------------------------

    async def _test_llm_task(self, client: Client, msg: dict[str, Any]) -> None:
        ok, message = await self.test_llm(msg)
        self._send(client, {"type": "test_result", "ok": ok, "message": message})

    async def test_llm(self, msg: dict[str, Any]) -> tuple[bool, str]:
        """Test an LLM endpoint without ever exfiltrating the saved key.

        The saved API key is only reused when the tested base URL is identical
        to the saved base URL.  Any other address must be supplied with its own
        explicit key by the caller.
        """
        if is_fake_mode():
            return True, "连接成功（模拟模式，0 ms）"
        cfg = self.config.get() if self.config is not None else {}
        llm = cfg.get("llm") or {}
        stored_base = str(llm.get("baseUrl") or "").strip().rstrip("/")
        stored_key = str(llm.get("apiKey") or "")
        explicit_base = str(msg.get("baseUrl") or "").strip().rstrip("/")
        base = explicit_base or stored_base
        model = str(msg.get("model") or llm.get("model") or "").strip()
        explicit_key = msg.get("apiKey")
        explicit_key = explicit_key.strip() if isinstance(explicit_key, str) else ""
        if explicit_key == "__clear__":
            explicit_key = ""
        if not base or not model:
            return False, "请先配置 Base URL 和模型名称"
        if not _valid_llm_url(base):
            return False, "接口地址必须是有效的 http(s) URL，且不能包含用户名或密码（本机地址可用 http）"
        if explicit_base and explicit_base != stored_base:
            if not explicit_key:
                return False, "测试其他接口地址时必须显式填写 API Key"
            key = explicit_key
        else:
            key = explicit_key or stored_key
        return await _probe_llm(base, model, key, llm)

    @staticmethod
    def _safe_int(value: Any, default: int) -> int:
        try:
            return int(value)
        except (TypeError, ValueError):
            return default

    # -- health ---------------------------------------------------------------------

    def health(self) -> dict[str, Any]:
        return {
            "status": "ok",
            "service": SERVICE_NAME,
            "version": VERSION,
            "pid": os.getpid(),
            "uptimeMs": int((time.time() - self.started_at) * 1000),
        }


# ---------------------------------------------------------------------------
# FastAPI app
# ---------------------------------------------------------------------------


async def _probe_llm(base: str, model: str, key: str, llm_cfg: dict[str, Any]) -> tuple[bool, str]:
    """Probe an LLM endpoint with explicit credentials (never reads saved keys)."""
    provider = str(llm_cfg.get("provider") or "custom")
    protocol = str(llm_cfg.get("protocol") or "auto")
    try:
        from .llm import LLMClient

        client = LLMClient(
            {
                **llm_cfg,
                "baseUrl": base,
                "model": model,
                "apiKey": key,
                "provider": provider,
                "protocol": protocol,
            }
        )
        test_fn = getattr(client, "test_connection", None)
        if callable(test_fn):
            return await test_fn(base_url=base, model=model, api_key=key, protocol=protocol, provider=provider)
    except Exception:
        log.exception("llm test_connection failed; falling back to raw probe")
    import httpx

    url = base + "/chat/completions"
    headers = {"Content-Type": "application/json"}
    if key:
        headers["Authorization"] = f"Bearer {key}"
    if "opencode.ai" in base.lower() or key.startswith("oc_sk_"):
        sid = "ses_reskydive_" + uuid.uuid4().hex[:16]
        headers["x-opencode-session"] = sid
        headers["X-SkyDive-Session-Id"] = sid
    payload = {"model": model, "messages": [{"role": "user", "content": "ping"}], "max_tokens": 8, "stream": False}
    started = time.perf_counter()
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(30.0, connect=10.0)) as hc:
            resp = await hc.post(url, headers=headers, json=payload)
    except Exception as exc:  # noqa: BLE001
        return False, f"连接失败：{type(exc).__name__}: {exc}"[:300]
    elapsed = int((time.perf_counter() - started) * 1000)
    if resp.status_code == 200:
        try:
            body = resp.json()
            if isinstance(body, dict) and body.get("error"):
                err = body["error"]
                detail = err.get("message") if isinstance(err, dict) else str(err)
                return False, f"连接失败：{detail}"[:300]
        except ValueError:
            pass
        return True, f"连接成功（{elapsed} ms）"
    snippet = resp.text[:200].replace("\n", " ")
    return False, f"连接失败（HTTP {resp.status_code}）：{snippet}"


def create_app(server: Server | None = None) -> FastAPI:
    srv = server if server is not None else Server()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        await srv.startup()
        try:
            yield
        finally:
            await srv.shutdown()

    application = FastAPI(
        title="Reskydive Brain",
        version=VERSION,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=lifespan,
    )
    application.state.server = srv

    @application.get("/health")
    async def health(request: Request) -> Any:
        if not srv.http_authorized(request.headers, request.query_params):
            return JSONResponse({"detail": "unauthorized"}, status_code=401)
        return srv.health()

    @application.websocket("/v1/session")
    async def ws_session(ws: WebSocket) -> None:
        await srv.handle_websocket(ws)

    @application.websocket("/ws")
    async def ws_alias(ws: WebSocket) -> None:
        await srv.handle_websocket(ws)

    return application


# Default app for ``uvicorn app.server:app`` style launches.
app = create_app()


# ---------------------------------------------------------------------------
# Entrypoint
# ---------------------------------------------------------------------------


async def _serve(srv: Server, args: argparse.Namespace) -> None:
    application = create_app(srv)
    config = uvicorn.Config(
        application,
        host=args.host,
        port=args.port,
        log_level="warning",
        access_log=False,
        lifespan="on",
    )
    uv = uvicorn.Server(config)
    srv.attach_uvicorn(uv)
    serve_task = asyncio.create_task(uv.serve(), name="uvicorn-serve")
    exit_task = asyncio.create_task(srv.wait_exit_request(), name="wait-exit")
    try:
        done, _pending = await asyncio.wait({serve_task, exit_task}, return_when=asyncio.FIRST_COMPLETED)
        if exit_task in done and not serve_task.done():
            uv.should_exit = True
            try:
                await asyncio.wait_for(serve_task, timeout=4.0)
            except asyncio.TimeoutError:
                log.warning("uvicorn did not exit in time; hard exit")
                serve_task.cancel()
        elif serve_task in done:
            exit_task.cancel()
            try:
                await serve_task
            except asyncio.CancelledError:
                pass
            except Exception:
                log.exception("uvicorn server failed")
    finally:
        for t in (exit_task,):
            if not t.done():
                t.cancel()
        try:
            await asyncio.gather(exit_task, return_exceptions=True)
        except Exception:
            pass
        await srv.shutdown()


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog=SERVICE_NAME)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--parent-pid", type=int, default=0, dest="parent_pid")
    args = parser.parse_args(argv)

    if args.host not in ("127.0.0.1", "localhost"):
        parser.error("reskydive-brain only binds to loopback")

    start_parent_watchdog(args.parent_pid)
    log.info(
        "%s %s listening on http://%s:%d pid=%d (fake_llm=%s)",
        SERVICE_NAME,
        VERSION,
        args.host,
        args.port,
        os.getpid(),
        is_fake_mode(),
    )
    srv = Server()
    try:
        asyncio.run(_serve(srv, args))
    except KeyboardInterrupt:
        pass
    # Hard-exit guard in case some non-daemon thread (sounddevice / sherpa)
    # keeps the interpreter alive after the graceful shutdown.
    if not _env_flag("RESKYDIVE_NO_EXIT"):
        time.sleep(0.05)
        os._exit(0)


if __name__ == "__main__":
    main()
