"""Optional live integration test for the browser sandbox.

Skipped automatically when no Chromium-family browser is installed (or when
``RESKYDIVE_BROWSER_LIVE_TEST=0``).  The test serves a small page from a
loopback-only ``ThreadingHTTPServer`` and exercises open, snapshot, click,
type, press, screenshot, wait, close and reopen against a real headless
browser.  No external network is used.
"""

from __future__ import annotations

import asyncio
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app import browser  # noqa: E402
from app.browser import (  # noqa: E402
    PNG_SIGNATURE,
    BrowserError,
    BrowserSandbox,
    resolve_browser_executable,
)


def remove_tree(path):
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


PAGE = """<!doctype html>
<html>
<head><meta charset="utf-8"><title>Reskydive Browser Test</title></head>
<body>
<h1>Browser sandbox live test</h1>
<p id="intro">Visible intro text with unique marker ZEBRA-42.</p>
<button id="btn" onclick="document.getElementById('status').textContent='clicked-ok'">Click me</button>
<p id="status">idle</p>
<input id="name" type="text" placeholder="name">
<button id="echo" onclick="document.getElementById('out').textContent='echo:' + document.getElementById('name').value">Echo</button>
<p id="out">no-output</p>
</body>
</html>
"""


class _Handler(BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802 - stdlib naming
        if self.path != "/":
            self.send_response(404)
            self.end_headers()
            return
        body = PAGE.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format, *args):  # noqa: A002 - stdlib signature
        pass


def _browser_available() -> bool:
    if os.environ.get("RESKYDIVE_BROWSER_LIVE_TEST", "1").strip().lower() in ("0", "false", "no", "off"):
        return False
    try:
        resolve_browser_executable()
    except BrowserError:
        return False
    return True


@unittest.skipUnless(_browser_available(), "no Chromium-family browser available (or live test disabled)")
class LiveBrowserSandboxTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.tmp = tempfile.mkdtemp(prefix="reskydive-browser-live-")
        self.addCleanup(remove_tree, self.tmp)
        self.url = f"http://127.0.0.1:{self.port}/"
        self.sandbox = BrowserSandbox(self.tmp, headless=True, timeout_s=30.0)

    async def asyncTearDown(self):
        await self.sandbox.close()
        # On Windows a just-closed browser can keep profile files locked for a
        # few seconds; retry the session-dir removal so temp dirs do not pile up.
        loop = asyncio.get_running_loop()
        deadline = loop.time() + 45.0
        while self.sandbox.session_dir.exists() and loop.time() < deadline:
            if await asyncio.to_thread(browser._remove_tree, self.sandbox.session_dir):
                break
            await asyncio.sleep(0.25)

    async def test_live_sandbox_flow(self):
        async def flow():
            page = await self.sandbox.open(self.url)
            self.assertIn("Title: Reskydive Browser Test", page)
            self.assertIn(f"URL: {self.url}", page)
            self.assertIn("ZEBRA-42", page)
            self.assertIn("#btn", page)
            self.assertTrue(self.sandbox.is_running)
            self.assertIsNotNone(self.sandbox.profile_dir)
            self.assertEqual(self.sandbox.profile_dir.parent, self.sandbox.session_dir)
            self.assertNotIn("User Data", str(self.sandbox.profile_dir))

            clicked = await self.sandbox.click("#btn")
            self.assertIn("Clicked #btn", clicked)
            after_click = await self.sandbox.snapshot()
            self.assertIn("clicked-ok", after_click)
            self.assertNotIn("idle", after_click)

            typed = await self.sandbox.type_text("#name", "hello 世界")
            self.assertEqual(typed, "Typed 8 character(s) into #name.")
            self.assertEqual(await self.sandbox.press("Enter"), "Pressed Enter.")
            await self.sandbox.click("#echo")
            after_echo = await self.sandbox.snapshot()
            self.assertIn("echo:hello 世界", after_echo)

            shot = await self.sandbox.screenshot()
            path = Path(shot)
            self.assertTrue(path.is_file())
            raw = path.read_bytes()
            self.assertTrue(raw.startswith(PNG_SIGNATURE))
            self.assertGreater(len(raw), 100)
            self.assertTrue(str(path).startswith(str(self.sandbox.session_dir)))
            self.assertTrue(path.name.startswith("shot-"))

            self.assertEqual(await self.sandbox.execute({"action": "wait", "ms": 10}), "Waited 10 ms.")
            self.assertEqual(await self.sandbox.execute({"action": "close"}), "Browser closed.")
            self.assertFalse(self.sandbox.is_running)

            again = await self.sandbox.open(self.url)
            self.assertIn("ZEBRA-42", again)
            self.assertTrue(self.sandbox.is_running)

            with self.assertRaises(BrowserError):
                await self.sandbox.open("file:///C:/Windows/win.ini")
            with self.assertRaises(BrowserError):
                await self.sandbox.open("javascript:alert(1)")
            self.assertTrue(self.sandbox.is_running)

        await asyncio.wait_for(flow(), timeout=180.0)


if __name__ == "__main__":
    unittest.main()
