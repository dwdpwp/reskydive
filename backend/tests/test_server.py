"""End-to-end protocol tests against a real ``python -m app.server`` process.

Every test uses a temp data directory, fake LLM script, synthetic screen,
dry-run input and disabled voice, so nothing touches the network, the real
desktop, the clipboard or the microphone.
"""

from __future__ import annotations

import asyncio
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

import httpx
import websockets

from app import VERSION as BRAIN_VERSION
from app.secrets import SecretStore
from tests import util
from tests.util import DONE_SLOW

BACKEND_DIR = Path(__file__).resolve().parents[1]
DEFAULT_FAST = 'say "好的，我来帮你。"\nclick 640 360\ndone "完成"'


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class ServerProcess:
    """Owns one brain subprocess plus its temp data directory."""

    def __init__(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="reskydive-srv-")
        self.env = util.EnvGuard()
        self.proc: subprocess.Popen | None = None
        self.port = 0
        self.token = "reskydive-test-token"
        self.log_path = Path(self.tmp) / "server.log"

    async def start(self, script: dict | None = None, extra_env: dict[str, str] | None = None) -> None:
        util.isolated_env(
            self.tmp,
            RESKYDIVE_FAKE_SCREEN="1",
            RESKYDIVE_DRY_RUN="1",
        )
        if script is not None:
            os.environ["RESKYDIVE_FAKE_SCRIPT"] = util.write_script(self.tmp, script)
        os.environ["RESKYDIVE_WS_TOKEN"] = self.token
        for key, value in (extra_env or {}).items():
            os.environ[key] = value
        self.port = _free_port()
        env = os.environ.copy()
        log_file = open(self.log_path, "ab")
        self.proc = subprocess.Popen(
            [sys.executable, "-m", "app.server", "--port", str(self.port), "--parent-pid", "0"],
            cwd=str(BACKEND_DIR),
            env=env,
            stdout=log_file,
            stderr=subprocess.STDOUT,
        )
        log_file.close()
        deadline = time.monotonic() + 30.0
        url = f"http://127.0.0.1:{self.port}/health"
        async with httpx.AsyncClient(timeout=1.0) as hc:
            while time.monotonic() < deadline:
                if self.proc.poll() is not None:
                    raise AssertionError(f"server exited early rc={self.proc.returncode}\n{self.log_tail()}")
                try:
                    resp = await hc.get(url, headers={"X-Reskydive-Token": self.token})
                    if resp.status_code == 200:
                        return
                except Exception:
                    pass
                await asyncio.sleep(0.1)
        raise AssertionError(f"server did not become healthy in time\n{self.log_tail()}")

    def log_tail(self, limit: int = 4000) -> str:
        try:
            data = self.log_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return "(no log)"
        return data[-limit:]

    def close(self) -> None:
        if self.proc is not None and self.proc.poll() is None:
            try:
                self.proc.terminate()
                self.proc.wait(timeout=5)
            except Exception:
                try:
                    self.proc.kill()
                except Exception:
                    pass
        self.proc = None
        self.env.restore()
        util.remove_tree(self.tmp)


class ServerProtocolTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.srv = ServerProcess()
        self.ws = None
        self.auto_approve = True

    async def asyncTearDown(self):
        if self.ws is not None:
            try:
                await self.ws.close()
            except Exception:
                pass
            self.ws = None
        self.srv.close()

    async def connect(self, path: str = "/v1/session"):
        sep = "&" if "?" in path else "?"
        ws = await websockets.connect(
            f"ws://127.0.0.1:{self.srv.port}{path}{sep}token={self.srv.token}", open_timeout=5, close_timeout=2
        )
        self.ws = ws
        return ws

    async def recv_until(self, ws, predicate, timeout: float = 15.0, raw_log: list[str] | None = None) -> dict:
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise AssertionError(f"timed out waiting for ws message; log={self.srv.log_tail(1000)}")
            raw = await asyncio.wait_for(ws.recv(), timeout=remaining)
            if raw_log is not None:
                raw_log.append(raw)
            msg = json.loads(raw)
            if msg.get("type") == "approval" and getattr(self, "auto_approve", False):
                await self.send(ws, {"type": "approval_response", "id": msg.get("id"), "allow": True})
            if predicate(msg):
                return msg

    async def send(self, ws, payload: dict) -> None:
        await ws.send(json.dumps(payload, ensure_ascii=False))

    # -- tests -----------------------------------------------------------------

    async def test_health_and_initial_ws_snapshot(self):
        script = {"fast": [DEFAULT_FAST, 'done "完成"'], "slow": [DONE_SLOW]}
        await self.srv.start(script)
        async with httpx.AsyncClient(timeout=5.0) as hc:
            r = await hc.get(f"http://127.0.0.1:{self.srv.port}/health", headers={"X-Reskydive-Token": self.srv.token})
        self.assertEqual(r.status_code, 200)
        health = r.json()
        self.assertEqual(health["status"], "ok")
        self.assertEqual(health["service"], "reskydive-brain")
        self.assertEqual(health["version"], BRAIN_VERSION)
        self.assertIsInstance(health["pid"], int)
        self.assertGreaterEqual(health["uptimeMs"], 0)

        ws = await self.connect()
        hello = json.loads(await asyncio.wait_for(ws.recv(), 5))
        msg = json.loads(await asyncio.wait_for(ws.recv(), 5))
        cfg = json.loads(await asyncio.wait_for(ws.recv(), 5))
        state = json.loads(await asyncio.wait_for(ws.recv(), 5))
        self.assertEqual(hello["type"], "hello")
        self.assertEqual(hello["service"], "reskydive-brain")
        self.assertEqual(hello["version"], BRAIN_VERSION)
        self.assertIn("config", hello)
        self.assertIn("voice", hello)
        self.assertEqual(hello["state"], "idle")
        self.assertIn("shortcut", hello)
        self.assertEqual(msg["type"], "config")
        self.assertIn("config", msg)
        self.assertEqual(cfg["type"], "voice")
        self.assertFalse(cfg["enabled"])  # RESKYDIVE_DISABLE_VOICE=1
        self.assertEqual(state["type"], "state")
        self.assertEqual(state["state"], "idle")
        self.assertIsInstance(state["since"], int)
        self.assertNotIn("sk-", json.dumps(hello))
        self.assertNotIn('"apiKey"', json.dumps(hello))

        await self.send(ws, {"type": "ping", "t": 12345})
        pong = await self.recv_until(ws, lambda m: m["type"] == "pong")
        self.assertEqual(pong["t"], 12345)

        await self.send(ws, {"type": "definitely_unknown", "x": 1})
        err = await self.recv_until(ws, lambda m: m["type"] == "error")
        self.assertIn("未知消息类型", err["message"])
        self.assertFalse(err["fatal"])

        # /ws alias still works and sends the same snapshot
        ws2 = await websockets.connect(f"ws://127.0.0.1:{self.srv.port}/ws?token={self.srv.token}", open_timeout=5)
        try:
            hello2 = json.loads(await asyncio.wait_for(ws2.recv(), 5))
            self.assertEqual(hello2["type"], "hello")
        finally:
            await ws2.close()

    async def test_fake_turn_history_and_shutdown(self):
        script = {"fast": [DEFAULT_FAST, 'done "完成"'], "slow": [DONE_SLOW]}
        await self.srv.start(script)
        ws = await self.connect()
        # drain snapshot
        for _ in range(4):
            await asyncio.wait_for(ws.recv(), 5)
        raw_log: list[str] = []
        await self.send(ws, {"type": "user_text", "text": "打开记事本"})

        final = await self.recv_until(
            ws,
            lambda m: (
                m["type"] == "transcript"
                and m["role"] == "assistant"
                and not m.get("partial")
                and m.get("text") == "好的，我来帮你。"
            ),
            timeout=20,
            raw_log=raw_log,
        )
        self.assertEqual(final["role"], "assistant")

        idle = await self.recv_until(
            ws,
            lambda m: m["type"] == "state" and m["state"] == "idle",
            timeout=20,
            raw_log=raw_log,
        )
        self.assertEqual(idle["state"], "idle")
        # make sure the log we searched includes the working state transition
        all_msgs = [json.loads(r) for r in raw_log]
        self.assertTrue(any(m["type"] == "state" and m["state"] == "working" for m in all_msgs), all_msgs)
        self.assertTrue(any(m["type"] == "action" and m.get("status") == "done" for m in all_msgs))
        self.assertTrue(
            any(m["type"] == "transcript" and m["role"] == "user" and not m.get("partial") for m in all_msgs)
        )

        await self.send(ws, {"type": "get_history", "limit": 10})
        hist = await self.recv_until(ws, lambda m: m["type"] == "history")
        self.assertEqual(len(hist["items"]), 1)
        item = hist["items"][0]
        self.assertEqual(item["status"], "done")
        self.assertEqual(item["steps"], 1)
        self.assertIn("打开记事本", item["userText"])
        self.assertEqual(item["assistantText"], "好的，我来帮你。")

        await self.send(ws, {"type": "get_history_detail", "id": item["id"]})
        detail = await self.recv_until(ws, lambda m: m["type"] == "history_detail")
        self.assertEqual(detail["session"]["id"], item["id"])
        self.assertEqual([m["role"] for m in detail["messages"]], ["user", "assistant"])
        self.assertEqual(detail["actions"][0]["command"], "click 640 360")
        self.assertEqual(detail["actions"][0]["status"], "done")

        shots = list((Path(self.srv.tmp) / "screenshots").rglob("*.jpg"))
        self.assertGreaterEqual(len(shots), 2)

        await self.send(ws, {"type": "get_history_detail", "id": "does-not-exist"})
        err = await self.recv_until(ws, lambda m: m["type"] == "error")
        self.assertIn("未找到", err["message"])

        # shutdown handshake: notice then process exits by itself
        await self.send(ws, {"type": "shutdown"})
        notice = await self.recv_until(ws, lambda m: m["type"] == "notice" and "关闭" in m["message"])
        self.assertIn("关闭", notice["message"])
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and self.srv.proc.poll() is None:
            await asyncio.sleep(0.05)
        self.assertIsNotNone(self.srv.proc.poll(), f"server did not exit after shutdown\n{self.srv.log_tail()}")
        self.assertEqual(self.srv.proc.returncode, 0)

    async def test_set_config_memory_import_test_llm(self):
        script = {
            "fast": [DEFAULT_FAST, 'done "完成"', 'remember "用户喜欢深色模式"\ndone "记住了"', 'done "记住了"'],
            "slow": [DONE_SLOW, DONE_SLOW],
        }
        await self.srv.start(script)
        ws = await self.connect()
        raw_log: list[str] = []
        for _ in range(4):
            await asyncio.wait_for(ws.recv(), 5)

        await self.send(
            ws, {"type": "set_config", "patch": {"llm": {"apiKey": "sk-ws-secret"}, "brain": {"maxSteps": 12}}}
        )
        cfg = await self.recv_until(
            ws, lambda m: m["type"] == "config" and m["config"]["brain"]["maxSteps"] == 12, raw_log=raw_log
        )
        self.assertTrue(cfg["config"]["llm"]["apiKeySet"])
        self.assertNotIn("sk-ws-secret", json.dumps(cfg))
        await self.send(ws, {"type": "get_config"})
        cfg2 = await self.recv_until(ws, lambda m: m["type"] == "config", raw_log=raw_log)
        self.assertTrue(cfg2["config"]["llm"]["apiKeySet"])
        self.assertNotIn("sk-ws-secret", "\n".join(raw_log))
        persisted = json.loads((Path(self.srv.tmp) / "config.json").read_text(encoding="utf-8"))
        self.assertEqual(persisted["llm"]["apiKey"], "")
        self.assertEqual(SecretStore(self.srv.tmp).get("llm.apiKey"), "sk-ws-secret")
        raw_secrets = (Path(self.srv.tmp) / "secrets.enc").read_bytes()
        self.assertNotIn(b"sk-ws-secret", raw_secrets)

        # set_config without a patch object -> error
        await self.send(ws, {"type": "set_config", "patch": "nope"})
        err = await self.recv_until(ws, lambda m: m["type"] == "error", raw_log=raw_log)
        self.assertIn("patch", err["message"])

        # turn 1 to create history
        await self.send(ws, {"type": "user_text", "text": "打开记事本"})
        await self.recv_until(ws, lambda m: m["type"] == "state" and m["state"] == "idle", timeout=20, raw_log=raw_log)
        await asyncio.sleep(0.3)

        # turn 2: remember tool -> memory stored and broadcast
        await self.send(ws, {"type": "user_text", "text": "记住我喜欢深色模式"})
        await self.recv_until(ws, lambda m: m["type"] == "state" and m["state"] == "idle", timeout=20, raw_log=raw_log)
        await asyncio.sleep(0.4)
        await self.send(ws, {"type": "get_memory"})
        mem = await self.recv_until(ws, lambda m: m["type"] == "memory")
        self.assertTrue(any("用户喜欢深色模式" in it["text"] for it in mem["items"]), mem)
        mid = next(it["id"] for it in mem["items"] if "用户喜欢深色模式" in it["text"])

        await self.send(ws, {"type": "delete_memory", "id": mid})
        mem2 = await self.recv_until(ws, lambda m: m["type"] == "memory")
        self.assertFalse(any(it["id"] == mid for it in mem2["items"]))
        await self.send(ws, {"type": "clear_memory"})
        mem3 = await self.recv_until(ws, lambda m: m["type"] == "memory" and m["items"] == [])
        self.assertEqual(mem3["items"], [])

        # test_llm in fake mode returns success without network
        await self.send(ws, {"type": "test_llm"})
        result = await self.recv_until(ws, lambda m: m["type"] == "test_result", timeout=10, raw_log=raw_log)
        self.assertTrue(result["ok"], result)
        self.assertIn("模拟", result["message"])

        # clear_history wipes sessions and broadcasts history
        await self.send(ws, {"type": "clear_history"})
        hist = await self.recv_until(ws, lambda m: m["type"] == "history" and m["items"] == [], raw_log=raw_log)
        self.assertEqual(hist["items"], [])
        await self.send(ws, {"type": "get_history"})
        hist2 = await self.recv_until(ws, lambda m: m["type"] == "history", raw_log=raw_log)
        self.assertEqual(hist2["items"], [])

        # unknown/malformed inputs never kill the connection
        await ws.send("not json at all")
        err = await self.recv_until(ws, lambda m: m["type"] == "error", raw_log=raw_log)
        self.assertIn("JSON", err["message"])
        await self.send(ws, {"no_type": True})
        err = await self.recv_until(ws, lambda m: m["type"] == "error", raw_log=raw_log)
        self.assertIn("type", err["message"])
        self.assertNotIn("sk-ws-secret", "\n".join(raw_log))

    async def test_startup_does_not_import_external_settings(self):
        settings = Path(self.srv.tmp) / "mini-settings.json"
        settings.write_text(
            json.dumps(
                {
                    "url": "https://imported.invalid/v1",
                    "model": "imported-model",
                    "asr_mode": "local",
                    "asr_endpoint": "https://asr.invalid/v1/audio/transcriptions",
                }
            ),
            encoding="utf-8",
        )
        envfile = Path(self.srv.tmp) / "mini.env.local"
        envfile.write_text(
            "SKYDIVE_API_TOKEN=sk-imported-secret\nSKYDIVE_ASR_KEY=asr-imported-secret\n", encoding="utf-8"
        )
        await self.srv.start(
            {"fast": [DEFAULT_FAST, 'done "完成"'], "slow": [DONE_SLOW]},
            extra_env={
                "RESKYDIVE_IMPORT_SETTINGS": str(settings),
                "RESKYDIVE_IMPORT_ENV_FILE": str(envfile),
            },
        )
        ws = await self.connect()
        raw_log: list[str] = []
        hello = json.loads(await asyncio.wait_for(ws.recv(), 5))
        raw_log.append(json.dumps(hello))
        self.assertEqual(hello["type"], "hello")
        cfg = hello["config"]
        self.assertFalse(cfg["llm"]["apiKeySet"])
        self.assertEqual(cfg["llm"]["baseUrl"], "")
        self.assertEqual(cfg["llm"]["model"], "")
        self.assertEqual(cfg["voice"]["asrEndpoint"], "")
        self.assertEqual(cfg["voice"]["asrKeySet"], False)
        self.assertNotIn("sk-imported-secret", json.dumps(hello))
        persisted = json.loads((Path(self.srv.tmp) / "config.json").read_text(encoding="utf-8"))
        self.assertEqual(persisted["llm"]["apiKey"], "")
        await asyncio.sleep(0.1)
        self.assertNotIn("sk-imported-secret", self.srv.log_tail(20000))


class ServerSecurityTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.srv = ServerProcess()
        self.ws = None

    async def asyncTearDown(self):
        if self.ws is not None:
            try:
                await self.ws.close()
            except Exception:
                pass
            self.ws = None
        self.srv.close()

    async def _connect(self, **kwargs):
        url = f"ws://127.0.0.1:{self.srv.port}/v1/session?token={self.srv.token}"
        return await websockets.connect(url, open_timeout=5, close_timeout=2, **kwargs)

    async def send(self, ws, payload: dict) -> None:
        await ws.send(json.dumps(payload, ensure_ascii=False))

    async def recv_until(self, ws, predicate, timeout: float = 10.0) -> dict:
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise AssertionError("timed out waiting for ws message")
            msg = json.loads(await asyncio.wait_for(ws.recv(), timeout=remaining))
            if predicate(msg):
                return msg

    async def test_health_and_ws_require_valid_token(self):
        await self.srv.start({"fast": [DEFAULT_FAST, 'done "完成"'], "slow": [DONE_SLOW]})
        base = f"http://127.0.0.1:{self.srv.port}"
        async with httpx.AsyncClient(timeout=5.0) as hc:
            self.assertEqual((await hc.get(base + "/health")).status_code, 401)
            self.assertEqual((await hc.get(base + "/health", headers={"X-Reskydive-Token": "wrong"})).status_code, 401)
            self.assertEqual(
                (
                    await hc.get(
                        base + "/health", headers={"Host": "evil.example", "X-Reskydive-Token": self.srv.token}
                    )
                ).status_code,
                401,
            )
            self.assertEqual(
                (await hc.get(base + f"/health?token={self.srv.token}")).status_code,
                200,
            )
            self.assertEqual(
                (await hc.get(base + "/health", headers={"Authorization": f"Bearer {self.srv.token}"})).status_code,
                200,
            )
        # WebSocket without a token is rejected before accept.
        with self.assertRaises(Exception):
            await websockets.connect(f"ws://127.0.0.1:{self.srv.port}/v1/session", open_timeout=5)
        with self.assertRaises(Exception):
            await websockets.connect(f"ws://127.0.0.1:{self.srv.port}/v1/session?token=wrong", open_timeout=5)
        # Wrong Origin is rejected even with a valid token.
        with self.assertRaises(Exception):
            await self._connect(origin="http://evil.example")
        # Loopback Origin + token works and yields the normal snapshot.
        ws = await self._connect(origin="http://127.0.0.1")
        try:
            hello = json.loads(await asyncio.wait_for(ws.recv(), 5))
            self.assertEqual(hello["type"], "hello")
        finally:
            await ws.close()
        # The /ws alias enforces the same checks.
        with self.assertRaises(Exception):
            await websockets.connect(f"ws://127.0.0.1:{self.srv.port}/ws", open_timeout=5)

    async def test_test_llm_never_sends_saved_key_to_another_base(self):
        await self.srv.start({"fast": [DONE_SLOW], "slow": [DONE_SLOW]}, extra_env={"RESKYDIVE_FAKE_LLM": ""})
        ws = await self._connect()
        self.ws = ws
        for _ in range(4):
            await asyncio.wait_for(ws.recv(), 5)
        await self.send(
            ws,
            {
                "type": "set_config",
                "patch": {
                    "llm": {
                        "baseUrl": "https://api.example.invalid/v1",
                        "model": "m-saved",
                        "apiKey": "sk-saved-should-not-leave-this-host",
                    }
                },
            },
        )
        await self.recv_until(ws, lambda m: m["type"] == "config", timeout=10)
        # Same base without an explicit key is allowed only when it matches the saved base;
        # any other base must carry its own explicit key.
        await self.send(ws, {"type": "test_llm", "baseUrl": "http://127.0.0.1:9/v1", "model": "m-attacker"})
        res = await self.recv_until(ws, lambda m: m["type"] == "test_result", timeout=10)
        self.assertFalse(res["ok"])
        self.assertIn("显式填写 API Key", res["message"])
        self.assertNotIn("sk-saved-should-not-leave-this-host", res["message"])
        # Invalid schemes are rejected before any probe.
        await self.send(ws, {"type": "test_llm", "baseUrl": "file:///C:/Windows/win.ini", "model": "m", "apiKey": "x"})
        res2 = await self.recv_until(
            ws, lambda m: m["type"] == "test_result" and "接口地址" in m.get("message", ""), timeout=10
        )
        self.assertFalse(res2["ok"])
        # The saved key is still present and not echoed by public config.
        await self.send(ws, {"type": "get_config"})
        cfg = await self.recv_until(ws, lambda m: m["type"] == "config", timeout=10)
        self.assertTrue(cfg["config"]["llm"]["apiKeySet"])
        self.assertNotIn("sk-saved-should-not-leave-this-host", json.dumps(cfg))


if __name__ == "__main__":
    unittest.main()
