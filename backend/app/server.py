"""Reskydive local brain service.

Loopback-only HTTP + WebSocket service managed by the Electron shell.

Routes:
    GET  /health   liveness probe
    WS   /ws       heartbeat and task channel

Phase 1 scope:
    * heartbeat (ping / pong) used by the shell latency indicator
    * task.create acknowledgement (execution engine lands in Phase 2)
    * orderly shutdown and a parent-process watchdog so the service never
      outlives the desktop shell as an orphan.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import threading
import time
import uuid

import uvicorn
from fastapi import FastAPI, WebSocket, WebSocketDisconnect

SERVICE_NAME = "reskydive-brain"
VERSION = "0.1.0"
STARTED_AT = time.time()

logging.basicConfig(
    level=logging.INFO,
    format="[brain] %(asctime)s %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger(SERVICE_NAME)


# ---------------------------------------------------------------------------
# Parent-process watchdog
# ---------------------------------------------------------------------------


def _watch_parent_windows(parent_pid: int) -> None:
    import ctypes

    SYNCHRONIZE = 0x00100000
    WAIT_OBJECT_0 = 0
    kernel32 = ctypes.windll.kernel32
    handle = kernel32.OpenProcess(SYNCHRONIZE, False, parent_pid)
    if not handle:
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
    thread = threading.Thread(
        target=target, args=(parent_pid,), daemon=True, name="parent-watchdog"
    )
    thread.start()
    logger.info("parent watchdog armed pid=%s", parent_pid)


# ---------------------------------------------------------------------------
# Application
# ---------------------------------------------------------------------------

app = FastAPI(
    title="Reskydive Brain",
    version=VERSION,
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
)


@app.get("/health")
async def health() -> dict:
    return {
        "status": "ok",
        "service": SERVICE_NAME,
        "version": VERSION,
        "pid": os.getpid(),
        "uptimeMs": int((time.time() - STARTED_AT) * 1000),
    }


@app.websocket("/ws")
async def websocket_channel(ws: WebSocket) -> None:
    await ws.accept()
    await ws.send_json(
        {
            "type": "hello",
            "service": SERVICE_NAME,
            "version": VERSION,
            "pid": os.getpid(),
            "time": int(time.time() * 1000),
        }
    )
    try:
        while True:
            raw = await ws.receive_text()
            try:
                message = json.loads(raw)
            except (ValueError, TypeError):
                await ws.send_json({"type": "error", "error": "invalid_json"})
                continue
            if not isinstance(message, dict):
                await ws.send_json({"type": "error", "error": "invalid_message"})
                continue

            kind = message.get("type")
            now_ms = int(time.time() * 1000)

            if kind == "ping":
                await ws.send_json(
                    {"type": "pong", "t": message.get("t"), "serverTime": now_ms}
                )
            elif kind == "task.create":
                raw_id = message.get("id")
                task_id = raw_id if isinstance(raw_id, str) and raw_id else uuid.uuid4().hex
                text = message.get("text") if isinstance(message.get("text"), str) else ""
                logger.info("task queued id=%s chars=%d", task_id, len(text))
                await ws.send_json(
                    {
                        "type": "task.ack",
                        "id": task_id,
                        "epoch": message.get("epoch"),
                        "status": "queued",
                        "text": text,
                        "receivedAt": now_ms,
                    }
                )
            elif kind == "shutdown":
                await ws.send_json({"type": "bye", "time": now_ms})
                await ws.close(code=1000)
                return
            else:
                await ws.send_json(
                    {"type": "error", "error": "unknown_type", "requestType": kind}
                )
    except WebSocketDisconnect:
        logger.info("shell disconnected")
    except Exception as exc:  # noqa: BLE001 - keep serving other clients
        logger.warning("websocket error: %s", exc)


def main() -> None:
    parser = argparse.ArgumentParser(prog=SERVICE_NAME)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--parent-pid", type=int, default=0, dest="parent_pid")
    args = parser.parse_args()

    if args.host not in ("127.0.0.1", "localhost"):
        parser.error("reskydive-brain only binds to loopback")

    start_parent_watchdog(args.parent_pid)
    logger.info(
        "%s %s listening on http://%s:%d pid=%d",
        SERVICE_NAME,
        VERSION,
        args.host,
        args.port,
        os.getpid(),
    )
    uvicorn.run(
        app,
        host=args.host,
        port=args.port,
        log_level="warning",
        access_log=False,
    )


if __name__ == "__main__":
    main()
