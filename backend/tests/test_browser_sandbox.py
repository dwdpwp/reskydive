"""BrowserSandbox behaviour tests against a fake CDP connection.

Every async test swaps ``BrowserSandbox._launch`` for a fake that installs an
in-process ``FakeConn``/``FakePage``, so the dispatcher, action commands,
argument validation, navigation wait loop, screenshot writing, disconnect
handling, locking and close() cleanup are exercised deterministically without
launching a real browser.  The live Edge test lives in ``test_browser_live.py``.
"""

from __future__ import annotations

import asyncio
import base64
import json
import re
import shutil
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app import browser  # noqa: E402
from app.browser import (  # noqa: E402
    MAX_TEXT_CHARS,
    MAX_WAIT_MS,
    PNG_SIGNATURE,
    BrowserError,
    BrowserSandbox,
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


PNG_BYTES = PNG_SIGNATURE + b"\x00\x00\x00\rIHDR"
HOST = "http://example.test/"


def make_png_data():
    return {"data": base64.b64encode(PNG_BYTES).decode("ascii")}


class FakeConn:
    """Records CDP commands and answers them with a ``FakePage`` handler."""

    def __init__(self, handler):
        self.handler = handler
        self.sent: list[tuple[str, dict, str | None, float | None]] = []
        self.closed = False
        self.close_calls = 0
        self.close_error: Exception | None = None
        self.on_send = None

    async def send(self, method, params=None, *, session_id=None, timeout=None):
        self.sent.append((method, dict(params or {}), session_id, timeout))
        if self.on_send is not None:
            await self.on_send(self, method, params or {}, session_id)
        return self.handler(method, params or {}, session_id)

    async def close(self):
        self.close_calls += 1
        self.closed = True
        if self.close_error is not None:
            raise self.close_error

    def methods(self):
        return [m for m, _p, _s, _t in self.sent]

    def calls(self, method):
        return [(p, s) for m, p, s, _t in self.sent if m == method]

    def params_for(self, method):
        return [p for m, p, _s, _t in self.sent if m == method]


class FakePage:
    """Tiny synchronous model of the page side of the CDP commands we send."""

    def __init__(
        self,
        *,
        snapshot=None,
        navigate=None,
        poll=None,
        click=None,
        type_result=None,
        screenshot=None,
    ):
        self.snapshot = (
            snapshot
            if snapshot is not None
            else {
                "title": "Example",
                "url": HOST,
                "text": "Hello world",
                "interactive": [{"selector": "#go", "descriptor": "<button> Go"}],
            }
        )
        self.navigate = navigate if navigate is not None else {"loaderId": "L1", "frameId": "F1"}
        self.poll = poll
        self.click = click if click is not None else {"ok": True, "x": 10.5, "y": 20.25}
        self.type_result = type_result if type_result is not None else {"ok": True}
        self.screenshot = screenshot if screenshot is not None else make_png_data()
        self.poll_count = 0
        self.nav_token = None
        self.evaluate_hook = None

    def handle(self, method, params, session):
        if method == "Runtime.evaluate":
            if self.evaluate_hook is not None:
                override = self.evaluate_hook(method, params, session)
                if override is not None:
                    return override
            expression = params.get("expression", "")
            if "reskydive:snapshot" in expression:
                return _json_result(self.snapshot)
            if "reskydive:click" in expression:
                return _json_result(self.click)
            if "reskydive:type" in expression:
                return _json_result(self.type_result)
            if "reskydive:nav-marker" in expression:
                match = re.search(r'__reskydiveNavToken = ("(?:[^"\\]|\\.)*")', expression)
                if match:
                    self.nav_token = json.loads(match.group(1))
                return {"result": {"type": "boolean", "value": True}}
            if "reskydive:navigate-poll" in expression:
                self.poll_count += 1
                value = self.poll(self.poll_count) if callable(self.poll) else self.poll
                if value is None:
                    value = {"ready": "complete", "token": None, "url": HOST}
                return {"result": {"type": "object", "value": value}}
            if expression == "1+1":
                return {"result": {"type": "number", "value": 2}}
            return {"result": {"type": "undefined"}}
        if method == "Page.navigate":
            if callable(self.navigate):
                return self.navigate(params)
            if self.navigate is None:
                return {}
            return dict(self.navigate)
        if method == "Page.captureScreenshot":
            if isinstance(self.screenshot, BaseException):
                raise self.screenshot
            return dict(self.screenshot)
        if method == "Browser.close":
            return {}
        return {}


def _json_result(value):
    return {"result": {"type": "string", "value": json.dumps(value)}}


class SandboxHarness:
    def __init__(self, tmp_dir, page=None, **kwargs):
        self.page = page if page is not None else FakePage()
        self.launch_calls = 0
        self.conns: list[FakeConn] = []
        self.on_send = None
        self.sandbox = BrowserSandbox(tmp_dir, **kwargs)
        sandbox = self.sandbox

        async def fake_launch():
            self.launch_calls += 1
            conn = FakeConn(self.page.handle)
            conn.on_send = self.on_send
            self.conns.append(conn)
            sandbox._conn = conn
            sandbox._page_session = "PAGE"
            sandbox._target_id = "TARGET"

        sandbox._launch = fake_launch

    @property
    def conn(self) -> FakeConn:
        return self.conns[-1]


class BrowserSandboxTestCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.mkdtemp(prefix="reskydive-browser-test-")
        self.addCleanup(remove_tree, self.tmp)
        self.harness = SandboxHarness(self.tmp)
        self.sandbox = self.harness.sandbox

    async def asyncTearDown(self):
        await self.sandbox.close()


class ExecuteValidationTests(BrowserSandboxTestCase):
    async def test_execute_rejects_non_object_args(self):
        for bad in (None, [], "open", 42, True, b"open"):
            with self.assertRaises(BrowserError) as ctx:
                await self.sandbox.execute(bad)
            self.assertIn("expects an object argument", str(ctx.exception))
            self.assertIn("open, snapshot, click, type, press, screenshot, wait, close", str(ctx.exception))
        self.assertEqual(self.harness.launch_calls, 0)

    async def test_execute_requires_action_string(self):
        for bad in ({}, {"action": None}, {"action": ""}, {"action": "   "}, {"action": 7}, {"action": ["open"]}):
            with self.assertRaises(BrowserError) as ctx:
                await self.sandbox.execute(bad)
            self.assertIn("'action' is required", str(ctx.exception))
        self.assertEqual(self.harness.launch_calls, 0)

    async def test_execute_rejects_unknown_action(self):
        with self.assertRaises(BrowserError) as ctx:
            await self.sandbox.execute({"action": "navigate", "url": HOST})
        message = str(ctx.exception)
        self.assertIn("Unknown browser action 'navigate'", message)
        self.assertIn("open, snapshot, click, type, press, screenshot, wait, close", message)
        self.assertEqual(self.harness.launch_calls, 0)

    async def test_execute_rejects_unexpected_arguments(self):
        with self.assertRaises(BrowserError) as ctx:
            await self.sandbox.execute({"action": "snapshot", "url": HOST})
        message = str(ctx.exception)
        self.assertIn("Unexpected argument(s) for action 'snapshot': url", message)
        self.assertIn("Allowed: action", message)
        with self.assertRaises(BrowserError) as ctx2:
            await self.sandbox.execute({"action": "open", "url": HOST, "selector": "#x", "foo": 1})
        message2 = str(ctx2.exception)
        self.assertIn("foo, selector", message2)
        self.assertIn("Allowed: action, url", message2)
        self.assertEqual(self.harness.launch_calls, 0)

    async def test_execute_open_requires_url(self):
        with self.assertRaises(BrowserError) as ctx:
            await self.sandbox.execute({"action": "open"})
        self.assertEqual(str(ctx.exception), "Action 'open' requires 'url'.")
        for bad in (None, 7, ["http://example.test/"]):
            with self.assertRaises(BrowserError) as ctx2:
                await self.sandbox.execute({"action": "open", "url": bad})
            self.assertEqual(str(ctx2.exception), "'url' must be a string.")
        self.assertEqual(self.harness.launch_calls, 0)

    async def test_execute_click_requires_selector(self):
        with self.assertRaises(BrowserError) as ctx:
            await self.sandbox.execute({"action": "click"})
        self.assertEqual(str(ctx.exception), "Action 'click' requires 'selector'.")
        with self.assertRaises(BrowserError) as ctx2:
            await self.sandbox.execute({"action": "click", "selector": 5})
        self.assertEqual(str(ctx2.exception), "'selector' must be a string.")
        with self.assertRaises(BrowserError) as ctx3:
            await self.sandbox.execute({"action": "click", "selector": "   "})
        self.assertEqual(str(ctx3.exception), "'selector' must not be empty.")
        self.assertEqual(self.harness.launch_calls, 0)

    async def test_execute_type_requires_selector_and_text(self):
        with self.assertRaises(BrowserError) as ctx:
            await self.sandbox.execute({"action": "type"})
        self.assertEqual(str(ctx.exception), "Action 'type' requires 'selector', 'text'.")
        with self.assertRaises(BrowserError) as ctx2:
            await self.sandbox.execute({"action": "type", "selector": "#name"})
        self.assertEqual(str(ctx2.exception), "Action 'type' requires 'text'.")
        with self.assertRaises(BrowserError) as ctx3:
            await self.sandbox.execute({"action": "type", "selector": "#name", "text": 5})
        self.assertEqual(str(ctx3.exception), "'text' must be a string.")
        with self.assertRaises(BrowserError) as ctx4:
            await self.sandbox.execute({"action": "type", "selector": "#name", "text": ""})
        self.assertEqual(str(ctx4.exception), "'text' must not be empty.")
        self.assertEqual(self.harness.launch_calls, 0)

    async def test_execute_press_requires_key(self):
        with self.assertRaises(BrowserError) as ctx:
            await self.sandbox.execute({"action": "press"})
        self.assertEqual(str(ctx.exception), "Action 'press' requires 'key'.")
        with self.assertRaises(BrowserError) as ctx2:
            await self.sandbox.execute({"action": "press", "key": None})
        self.assertEqual(str(ctx2.exception), "'key' must be a string.")
        with self.assertRaises(BrowserError) as ctx3:
            await self.sandbox.execute({"action": "press", "key": "NotAKey"})
        self.assertIn("Unsupported key", str(ctx3.exception))
        self.assertEqual(self.harness.launch_calls, 0)

    async def test_execute_wait_requires_integer_ms(self):
        with self.assertRaises(BrowserError) as ctx:
            await self.sandbox.execute({"action": "wait"})
        self.assertEqual(str(ctx.exception), "Action 'wait' requires 'ms'.")
        for bad in (None, "10", 1.5, True):
            with self.assertRaises(BrowserError) as ctx2:
                await self.sandbox.execute({"action": "wait", "ms": bad})
            self.assertEqual(str(ctx2.exception), "'ms' must be an integer number of milliseconds.")
        self.assertEqual(self.harness.launch_calls, 0)

    async def test_execute_screenshot_rejects_non_string_path(self):
        with self.assertRaises(BrowserError) as ctx:
            await self.sandbox.execute({"action": "screenshot", "path": 123})
        self.assertEqual(str(ctx.exception), "'path' must be a string or null.")
        self.assertEqual(self.harness.launch_calls, 0)

    async def test_execute_rejects_unsafe_urls_before_launching(self):
        for url in (
            "file:///C:/Windows/win.ini",
            "javascript:alert(1)",
            "data:text/html,<h1>x</h1>",
            "chrome://settings",
            "view-source:https://example.test/",
            "about:blank",
            "https://user:pass@example.test/",
            "ftp://example.test/",
        ):
            with self.assertRaises(BrowserError):
                await self.sandbox.execute({"action": "open", "url": url})
        self.assertEqual(self.harness.launch_calls, 0)
        self.assertEqual(self.harness.conns, [])


class OpenAndSnapshotTests(BrowserSandboxTestCase):
    async def test_open_returns_snapshot_text(self):
        result = await self.sandbox.execute({"action": "open", "url": HOST})
        lines = result.splitlines()
        self.assertEqual(lines[0], "Title: Example")
        self.assertEqual(lines[1], f"URL: {HOST}")
        self.assertEqual(lines[2], "Interactive elements (1):")
        self.assertEqual(lines[3], "- #go | <button> Go")
        self.assertEqual(lines[4], "Visible text:")
        self.assertEqual(lines[5], "Hello world")

    async def test_open_issues_navigation_and_snapshot_cdp_calls(self):
        await self.sandbox.open(HOST)
        conn = self.harness.conn
        self.assertEqual(
            conn.methods(),
            ["Runtime.evaluate", "Page.navigate", "Runtime.evaluate", "Runtime.evaluate"],
        )
        self.assertEqual(conn.params_for("Page.navigate"), [{"url": HOST}])
        evaluate = conn.params_for("Runtime.evaluate")
        self.assertIn("reskydive:nav-marker", evaluate[0]["expression"])
        self.assertIn("reskydive:navigate-poll", evaluate[1]["expression"])
        self.assertIn("reskydive:snapshot", evaluate[2]["expression"])
        for _method, _params, session, _timeout in conn.sent:
            self.assertEqual(session, "PAGE")
        self.assertTrue(self.sandbox.is_running)
        self.assertEqual(self.harness.launch_calls, 1)

    async def test_open_strips_url_and_supports_action_case(self):
        await self.sandbox.execute({"action": "open", "url": f"  {HOST}path  "})
        self.assertEqual(self.harness.conn.params_for("Page.navigate"), [{"url": f"{HOST}path"}])
        result = await self.sandbox.execute({"action": " Snapshot "})
        self.assertIn("Title: Example", result)

    async def test_snapshot_reuses_running_browser(self):
        await self.sandbox.open(HOST)
        first = await self.sandbox.snapshot()
        second = await self.sandbox.execute({"action": "snapshot"})
        self.assertEqual(first, second)
        self.assertEqual(self.harness.launch_calls, 1)
        self.assertEqual(len(self.harness.conns), 1)

    async def test_snapshot_truncates_huge_visible_text(self):
        page = self.harness.page
        page.snapshot = {"title": "Big", "url": HOST, "text": "z" * 12000, "interactive": []}
        await self.sandbox.open(HOST)
        result = await self.sandbox.snapshot()
        self.assertIn("z" * MAX_TEXT_CHARS + "\n...[truncated]", result)
        self.assertNotIn("z" * (MAX_TEXT_CHARS + 1), result)

    async def test_snapshot_without_interactive_elements(self):
        self.harness.page.snapshot = {"title": "Plain", "url": HOST, "text": "just text"}
        result = await self.sandbox.snapshot()
        self.assertIn("Interactive elements: none", result)
        self.assertIn("Visible text:\njust text", result)

    async def test_snapshot_page_error_is_reported(self):
        self.harness.page.snapshot = {"error": "document unavailable"}
        with self.assertRaises(BrowserError) as ctx:
            await self.sandbox.snapshot()
        self.assertEqual(str(ctx.exception), "Could not read the page snapshot: document unavailable")

    async def test_snapshot_invalid_json_is_reported(self):
        self.harness.page.evaluate_hook = lambda method, params, session: {
            "result": {"type": "string", "value": "not-json"}
        }
        with self.assertRaises(BrowserError) as ctx:
            await self.sandbox.snapshot()
        self.assertIn("The page returned invalid data", str(ctx.exception))

    async def test_snapshot_non_string_result_is_reported(self):
        self.harness.page.evaluate_hook = lambda method, params, session: {"result": {"type": "string", "value": 123}}
        with self.assertRaises(BrowserError) as ctx:
            await self.sandbox.snapshot()
        self.assertEqual(str(ctx.exception), "The page returned unexpected data.")

    async def test_snapshot_script_exception_details(self):
        self.harness.page.evaluate_hook = lambda method, params, session: {
            "exceptionDetails": {
                "text": "Uncaught",
                "exception": {"description": "ReferenceError: missing is not defined"},
            }
        }
        with self.assertRaises(BrowserError) as ctx:
            await self.sandbox.snapshot()
        self.assertEqual(str(ctx.exception), "Page script failed: ReferenceError: missing is not defined")

    async def test_snapshot_remote_error_subtype(self):
        self.harness.page.evaluate_hook = lambda method, params, session: {
            "result": {"type": "object", "subtype": "error", "description": "Error: nope"}
        }
        with self.assertRaises(BrowserError) as ctx:
            await self.sandbox.snapshot()
        self.assertEqual(str(ctx.exception), "Page script failed: Error: nope")

    async def test_snapshot_non_dict_snapshot_is_invalid(self):
        self.harness.page.evaluate_hook = lambda method, params, session: {"result": {"type": "string", "value": "[]"}}
        with self.assertRaises(BrowserError) as ctx:
            await self.sandbox.snapshot()
        self.assertEqual(str(ctx.exception), "The page returned an invalid snapshot.")

    async def test_snapshot_missing_result_is_reported(self):
        self.harness.page.evaluate_hook = lambda method, params, session: {"result": {"type": "undefined"}}
        with self.assertRaises(BrowserError) as ctx:
            await self.sandbox.snapshot()
        self.assertEqual(str(ctx.exception), "The page returned unexpected data.")

    async def test_snapshot_exception_details_without_exception_dict(self):
        self.harness.page.evaluate_hook = lambda method, params, session: {
            "exceptionDetails": {"text": "SyntaxError: bad"}
        }
        with self.assertRaises(BrowserError) as ctx:
            await self.sandbox.snapshot()
        self.assertEqual(str(ctx.exception), "Page script failed: SyntaxError: bad")


class ClickTypePressTests(BrowserSandboxTestCase):
    async def test_click_dispatches_real_mouse_events(self):
        result = await self.sandbox.click("#go")
        self.assertEqual(result, "Clicked #go at (10.5, 20.2).")
        conn = self.harness.conn
        click_js = conn.params_for("Runtime.evaluate")[0]["expression"]
        self.assertIn("reskydive:click", click_js)
        self.assertIn(json.dumps("#go"), click_js)
        events = conn.params_for("Input.dispatchMouseEvent")
        self.assertEqual(len(events), 3)
        self.assertEqual(events[0], {"type": "mouseMoved", "x": 10.5, "y": 20.25, "button": "none"})
        self.assertEqual(
            events[1],
            {"type": "mousePressed", "x": 10.5, "y": 20.25, "button": "left", "buttons": 1, "clickCount": 1},
        )
        self.assertEqual(
            events[2],
            {"type": "mouseReleased", "x": 10.5, "y": 20.25, "button": "left", "buttons": 0, "clickCount": 1},
        )

    async def test_click_json_encodes_hostile_selector(self):
        selector = 'button[data-x="a\\"b"]'
        self.sandbox = self.harness.sandbox
        await self.sandbox.click(selector)
        expression = self.harness.conn.params_for("Runtime.evaluate")[0]["expression"]
        self.assertIn(json.dumps(selector), expression)
        self.assertEqual(expression.count(json.dumps(selector)), 1)

    async def test_click_element_not_found(self):
        self.harness.page.click = {"ok": False, "error": "Element not found."}
        with self.assertRaises(BrowserError) as ctx:
            await self.sandbox.click("#missing")
        self.assertEqual(str(ctx.exception), "Could not click selector '#missing': Element not found.")
        self.assertNotIn("Input.dispatchMouseEvent", self.harness.conn.methods())

    async def test_click_error_without_message_uses_unknown_error(self):
        self.harness.page.click = {"ok": False}
        with self.assertRaises(BrowserError) as ctx:
            await self.sandbox.click("#x")
        self.assertEqual(str(ctx.exception), "Could not click selector '#x': unknown error")

    async def test_click_invalid_position_detected(self):
        for bad in (
            {"ok": True},
            {"ok": True, "x": 1},
            {"ok": True, "x": "1", "y": 2},
            {"ok": True, "x": True, "y": 2},
            {"ok": True, "x": float("nan"), "y": 2},
            {"ok": True, "x": float("inf"), "y": 2},
            {"ok": True, "x": None, "y": None},
        ):
            self.harness.page.click = bad
            with self.assertRaises(BrowserError) as ctx:
                await self.sandbox.click("#x")
            self.assertEqual(str(ctx.exception), "The page returned an invalid element position.")
        self.assertNotIn("Input.dispatchMouseEvent", self.harness.conn.methods())

    async def test_click_non_dict_result(self):
        self.harness.page.evaluate_hook = lambda method, params, session: _json_result("oops")
        with self.assertRaises(BrowserError) as ctx:
            await self.sandbox.click("#x")
        self.assertEqual(str(ctx.exception), "The page returned an invalid click result.")

    async def test_click_non_string_evaluate_result(self):
        self.harness.page.evaluate_hook = lambda method, params, session: {"result": {"type": "string", "value": 5}}
        with self.assertRaises(BrowserError) as ctx:
            await self.sandbox.click("#x")
        self.assertEqual(str(ctx.exception), "The page returned unexpected data.")

    async def test_type_inserts_text_and_focuses_selector(self):
        result = await self.sandbox.type_text("#name", "hello")
        self.assertEqual(result, "Typed 5 character(s) into #name.")
        conn = self.harness.conn
        type_js = conn.params_for("Runtime.evaluate")[0]["expression"]
        self.assertIn("reskydive:type", type_js)
        self.assertIn(json.dumps("#name"), type_js)
        self.assertEqual(conn.params_for("Input.insertText"), [{"text": "hello"}])
        self.assertEqual(conn.methods(), ["Runtime.evaluate", "Input.insertText"])

    async def test_type_unicode_text(self):
        text = "héllo 世界"
        result = await self.sandbox.type_text("#name", text)
        self.assertEqual(result, "Typed 8 character(s) into #name.")
        self.assertEqual(self.harness.conn.params_for("Input.insertText"), [{"text": text}])

    async def test_type_uses_insert_text_not_key_events(self):
        await self.sandbox.type_text("textarea", "line1\nline2")
        methods = self.harness.conn.methods()
        self.assertIn("Input.insertText", methods)
        self.assertNotIn("Input.dispatchKeyEvent", methods)

    async def test_type_error_is_reported(self):
        self.harness.page.type_result = {"ok": False, "error": "Element is not a text field (div)."}
        with self.assertRaises(BrowserError) as ctx:
            await self.sandbox.type_text("#out", "x")
        self.assertEqual(str(ctx.exception), "Could not type into selector '#out': Element is not a text field (div).")
        self.assertNotIn("Input.insertText", self.harness.conn.methods())

    async def test_type_error_without_message_uses_unknown_error(self):
        self.harness.page.type_result = {"ok": False}
        with self.assertRaises(BrowserError) as ctx:
            await self.sandbox.type_text("#out", "x")
        self.assertEqual(str(ctx.exception), "Could not type into selector '#out': unknown error")

    async def test_type_non_dict_result(self):
        self.harness.page.evaluate_hook = lambda method, params, session: _json_result(["nope"])
        with self.assertRaises(BrowserError) as ctx:
            await self.sandbox.type_text("#name", "x")
        self.assertEqual(str(ctx.exception), "The page returned an invalid type result.")

    async def test_press_enter_sends_key_down_and_up(self):
        result = await self.sandbox.press("Enter")
        self.assertEqual(result, "Pressed Enter.")
        events = self.harness.conn.params_for("Input.dispatchKeyEvent")
        self.assertEqual(len(events), 2)
        self.assertEqual(events[0]["type"], "keyDown")
        self.assertEqual(events[0]["key"], "Enter")
        self.assertEqual(events[1]["type"], "keyUp")
        self.assertEqual(events[1]["key"], "Enter")

    async def test_press_control_a_sends_four_events(self):
        result = await self.sandbox.press("Control+A")
        self.assertEqual(result, "Pressed Control+A.")
        events = self.harness.conn.params_for("Input.dispatchKeyEvent")
        self.assertEqual([e["key"] for e in events], ["Control", "a", "a", "Control"])
        self.assertEqual([e["modifiers"] for e in events], [2, 2, 2, 0])
        self.assertNotIn("text", events[1])

    async def test_press_invalid_key_does_not_launch(self):
        with self.assertRaises(BrowserError):
            await self.sandbox.press("Bogus")
        self.assertEqual(self.harness.launch_calls, 0)
        self.assertNotIn("Input.dispatchKeyEvent", self.harness.conn.methods() if self.harness.conns else [])

    async def test_press_empty_key_does_not_launch(self):
        with self.assertRaises(BrowserError):
            await self.sandbox.execute({"action": "press", "key": ""})
        self.assertEqual(self.harness.launch_calls, 0)


class ScreenshotWaitTests(BrowserSandboxTestCase):
    async def test_screenshot_default_path_sequence(self):
        await self.sandbox.snapshot()
        first = await self.sandbox.screenshot()
        second = await self.sandbox.screenshot()
        expected_first = self.sandbox.session_dir / "shot-1.png"
        expected_second = self.sandbox.session_dir / "shot-2.png"
        self.assertEqual(Path(first), expected_first.resolve())
        self.assertEqual(Path(second), expected_second.resolve())
        self.assertEqual(expected_first.read_bytes(), PNG_BYTES)
        self.assertEqual(expected_second.read_bytes(), PNG_BYTES)
        self.assertEqual(self.harness.conn.params_for("Page.captureScreenshot"), [{"format": "png"}, {"format": "png"}])

    async def test_screenshot_custom_relative_path(self):
        path = await self.sandbox.screenshot("nested/dir/custom.png")
        destination = self.sandbox.session_dir / "nested" / "dir" / "custom.png"
        self.assertEqual(Path(path), destination.resolve())
        self.assertEqual(destination.read_bytes(), PNG_BYTES)

    async def test_screenshot_execute_dispatch(self):
        default = await self.sandbox.execute({"action": "screenshot"})
        custom = await self.sandbox.execute({"action": "screenshot", "path": "a/b.png"})
        self.assertTrue(default.endswith("shot-1.png"))
        self.assertTrue(custom.endswith("b.png"))
        self.assertTrue(Path(default).is_file())
        self.assertTrue(Path(custom).is_file())

    async def test_screenshot_escape_path_rejected_without_capture(self):
        for bad in ("../evil.png", "sub/../../evil.png", "/abs/evil.png", "C:\\evil.png", "profile-1/x.png"):
            with self.assertRaises(BrowserError):
                await self.sandbox.screenshot(bad)
        self.assertNotIn("Page.captureScreenshot", self.harness.conn.methods())
        self.assertFalse((self.sandbox.session_dir.parent / "evil.png").exists())

    async def test_screenshot_non_png_rejected_and_sequence_not_advanced(self):
        self.harness.page.screenshot = {"data": base64.b64encode(b"GIF89a-nope").decode("ascii")}
        with self.assertRaises(BrowserError) as ctx:
            await self.sandbox.screenshot()
        self.assertIn("not a PNG image", str(ctx.exception))
        self.assertEqual(list(self.sandbox.session_dir.glob("shot-*.png")), [])
        self.harness.page.screenshot = make_png_data()
        path = await self.sandbox.screenshot()
        self.assertTrue(path.endswith("shot-1.png"))

    async def test_screenshot_invalid_base64_rejected(self):
        self.harness.page.screenshot = {"data": "!!!not-base64!!!"}
        with self.assertRaises(BrowserError) as ctx:
            await self.sandbox.screenshot()
        self.assertIn("invalid screenshot data", str(ctx.exception))
        self.assertEqual(list(self.sandbox.session_dir.glob("shot-*.png")), [])

    async def test_screenshot_missing_data_rejected(self):
        self.harness.page.screenshot = {}
        with self.assertRaises(BrowserError) as ctx:
            await self.sandbox.screenshot()
        self.assertEqual(str(ctx.exception), "The browser did not return screenshot data.")

    async def test_screenshot_cdp_failure(self):
        self.harness.page.screenshot = BrowserError("CDP command Page.captureScreenshot failed: denied (code -1)")
        with self.assertRaises(BrowserError) as ctx:
            await self.sandbox.screenshot()
        self.assertIn("Page.captureScreenshot", str(ctx.exception))
        self.assertEqual(list(self.sandbox.session_dir.glob("shot-*.png")), [])

    async def test_wait_zero_and_small(self):
        self.assertEqual(await self.sandbox.wait(0), "Waited 0 ms.")
        self.assertEqual(await self.sandbox.execute({"action": "wait", "ms": 1}), "Waited 1 ms.")

    async def test_wait_sleeps_requested_ms(self):
        with mock.patch.object(browser.asyncio, "sleep", new=mock.AsyncMock()) as sleep:
            result = await self.sandbox.wait(250)
        self.assertEqual(result, "Waited 250 ms.")
        sleep.assert_awaited_once_with(0.25)

    async def test_wait_clamps_and_reports(self):
        with mock.patch.object(browser.asyncio, "sleep", new=mock.AsyncMock()) as sleep:
            result = await self.sandbox.wait(MAX_WAIT_MS + 5000)
        self.assertEqual(result, f"Waited {MAX_WAIT_MS} ms (clamped from {MAX_WAIT_MS + 5000}).")
        sleep.assert_awaited_once_with(MAX_WAIT_MS / 1000.0)

    async def test_wait_negative_rejected_before_launch(self):
        with self.assertRaises(BrowserError) as ctx:
            await self.sandbox.wait(-1)
        self.assertIn("must not be negative", str(ctx.exception))
        self.assertEqual(self.harness.launch_calls, 0)


class NavigationTests(BrowserSandboxTestCase):
    async def test_navigation_error_text_is_reported(self):
        self.harness.page.navigate = {"errorText": "net::ERR_NAME_NOT_RESOLVED"}
        with self.assertRaises(BrowserError) as ctx:
            await self.sandbox.open(HOST)
        self.assertEqual(str(ctx.exception), f"Navigation to {HOST} failed: net::ERR_NAME_NOT_RESOLVED")
        self.assertEqual(self.harness.page.poll_count, 0)

    async def test_navigation_timeout(self):
        self.sandbox = self.harness.sandbox
        self.sandbox.timeout_s = 0.2
        self.harness.page.poll = {"ready": "loading", "token": None, "url": ""}
        loop = asyncio.get_running_loop()
        started = loop.time()
        with self.assertRaises(BrowserError) as ctx:
            await self.sandbox.open(HOST)
        elapsed = loop.time() - started
        self.assertEqual(str(ctx.exception), "The page did not finish loading within 0.2s.")
        self.assertLess(elapsed, 2.0)
        self.assertGreaterEqual(self.harness.page.poll_count, 2)

    async def test_navigation_same_document_returns_on_ready(self):
        self.harness.page.navigate = None
        result = await self.sandbox.open(HOST)
        self.assertIn("Hello world", result)
        self.assertEqual(self.harness.page.poll_count, 1)

    async def test_navigation_waits_for_new_document_token(self):
        page = self.harness.page
        page.poll = lambda count: [
            {"ready": "complete", "token": page.nav_token, "url": HOST},
            {"ready": "loading", "token": None, "url": HOST},
            {"ready": "loading", "token": None, "url": HOST},
            {"ready": "complete", "token": None, "url": HOST},
        ][min(count - 1, 3)]
        result = await self.sandbox.open(HOST)
        self.assertIn("Hello world", result)
        self.assertEqual(page.poll_count, 4)
        self.assertIsNotNone(page.nav_token)

    async def test_navigation_ignores_malformed_poll_values(self):
        sandbox = self.sandbox
        sandbox.timeout_s = 1.0
        # A hook that alternates between garbage values and a final real completion.
        values = iter(
            [
                {"result": {"type": "object", "value": "not-a-dict"}},
                {"result": {"type": "object", "value": {"ready": "loading", "token": None, "url": ""}}},
                {"result": {"type": "object", "value": {"ready": "complete", "token": None, "url": HOST}}},
            ]
        )

        def hook(method, params, session):
            if "reskydive:navigate-poll" in params.get("expression", ""):
                return next(values, None)
            return None

        self.harness.page.evaluate_hook = hook
        result = await sandbox.open(HOST)
        self.assertIn("Hello world", result)

    async def test_open_rejects_dangerous_url_before_navigation(self):
        for url in ("file:///etc/passwd", "javascript:alert(1)", "chrome://settings", "data:text/html,x"):
            with self.assertRaises(BrowserError):
                await self.sandbox.open(url)
        self.assertEqual(self.harness.launch_calls, 0)
        self.assertEqual(self.harness.conns, [])

    async def test_reopen_navigates_each_time(self):
        await self.sandbox.open(HOST)
        await self.sandbox.open("https://other.example/page")
        self.assertEqual(
            self.harness.conn.params_for("Page.navigate"),
            [{"url": HOST}, {"url": "https://other.example/page"}],
        )
        self.assertEqual(self.harness.launch_calls, 1)


class CloseAndRecoveryTests(BrowserSandboxTestCase):
    async def test_close_via_execute(self):
        await self.sandbox.open(HOST)
        conn = self.harness.conn
        result = await self.sandbox.execute({"action": "close"})
        self.assertEqual(result, "Browser closed.")
        self.assertIn("Browser.close", conn.methods())
        self.assertEqual(conn.close_calls, 1)
        self.assertIsNone(self.sandbox._conn)
        self.assertIsNone(self.sandbox._page_session)
        self.assertIsNone(self.sandbox._target_id)
        self.assertFalse(self.sandbox.is_running)
        self.assertEqual(await self.sandbox.execute({"action": "close"}), "Browser closed.")
        self.assertEqual(conn.close_calls, 1)
        self.assertEqual(conn.methods().count("Browser.close"), 1)

    async def test_close_before_launch_is_noop(self):
        await self.sandbox.close()
        self.assertEqual(self.harness.launch_calls, 0)
        self.assertEqual(await self.sandbox.execute({"action": "close"}), "Browser closed.")
        self.assertEqual(self.harness.launch_calls, 0)

    async def test_close_is_idempotent(self):
        await self.sandbox.open(HOST)
        conn = self.harness.conn
        await self.sandbox.close()
        await self.sandbox.close()
        await self.sandbox.close()
        self.assertEqual(conn.close_calls, 1)
        self.assertEqual(conn.methods().count("Browser.close"), 1)

    async def test_browser_close_cdp_failure_still_cleans_up(self):
        await self.sandbox.open(HOST)
        conn = self.harness.conn
        original = conn.handler

        def failing(method, params, session):
            if method == "Browser.close":
                raise BrowserError("CDP command Browser.close failed: nope (code -1)")
            return original(method, params, session)

        conn.handler = failing
        await self.sandbox.close()
        self.assertEqual(conn.close_calls, 1)
        self.assertIsNone(self.sandbox._conn)

    async def test_connection_close_exception_is_suppressed(self):
        await self.sandbox.open(HOST)
        conn = self.harness.conn
        conn.close_error = RuntimeError("socket already broken")
        await self.sandbox.close()
        self.assertIsNone(self.sandbox._conn)
        self.assertIsNone(self.sandbox._process)
        self.assertIsNone(self.sandbox._profile_dir)

    async def test_sandbox_can_reopen_after_close(self):
        await self.sandbox.open(HOST)
        first_conn = self.harness.conn
        await self.sandbox.close()
        result = await self.sandbox.snapshot()
        self.assertIn("Title: Example", result)
        self.assertEqual(self.harness.launch_calls, 2)
        self.assertEqual(len(self.harness.conns), 2)
        self.assertIsNot(self.harness.conn, first_conn)
        self.assertTrue(self.sandbox.is_running)

    async def test_close_removes_profile_directories(self):
        await self.sandbox.open(HOST)
        session = self.sandbox.session_dir
        profile_one = session / "profile-1"
        profile_two = session / "profile-2"
        profile_one.mkdir(parents=True)
        profile_two.mkdir(parents=True)
        (profile_one / "Cookies").write_text("dummy", encoding="utf-8")
        (profile_two / "Preferences").write_text("{}", encoding="utf-8")
        self.sandbox._profile_dir = profile_one
        await self.sandbox.close()
        loop = asyncio.get_running_loop()
        deadline = loop.time() + 3.0
        while (profile_one.exists() or profile_two.exists()) and loop.time() < deadline:
            await asyncio.sleep(0.05)
        self.assertFalse(profile_one.exists())
        self.assertFalse(profile_two.exists())
        self.assertIsNone(self.sandbox._profile_dir)

    async def test_close_keeps_non_profile_files(self):
        await self.sandbox.open(HOST)
        screenshot = await self.sandbox.screenshot()
        keep = self.sandbox.session_dir / "keep.txt"
        keep.write_text("keep", encoding="utf-8")
        await self.sandbox.close()
        self.assertTrue(Path(screenshot).is_file())
        self.assertTrue(keep.is_file())

    async def test_stale_browser_state_triggers_reset_and_relaunch(self):
        stale = FakeConn(self.harness.page.handle)
        self.sandbox._conn = stale
        self.sandbox._page_session = None
        result = await self.sandbox.snapshot()
        self.assertIn("Title: Example", result)
        self.assertTrue(stale.closed)
        self.assertEqual(self.harness.launch_calls, 1)
        self.assertEqual(len(self.harness.conns), 1)

    async def test_disconnect_during_command_resets_and_next_command_relaunches(self):
        await self.sandbox.open(HOST)
        first_conn = self.harness.conn

        def hook(method, params, session):
            first_conn.closed = True
            raise BrowserError("Browser connection was lost.")

        self.harness.page.evaluate_hook = hook
        with self.assertRaises(BrowserError) as ctx:
            await self.sandbox.snapshot()
        self.assertEqual(
            str(ctx.exception),
            "The browser connection was lost; it will be restarted on the next browser command.",
        )
        self.assertIsNone(self.sandbox._conn)
        self.assertEqual(first_conn.close_calls, 1)
        self.harness.page.evaluate_hook = None
        result = await self.sandbox.snapshot()
        self.assertIn("Title: Example", result)
        self.assertEqual(self.harness.launch_calls, 2)
        self.assertIsNot(self.harness.conn, first_conn)

    async def test_command_failure_without_disconnect_keeps_browser(self):
        await self.sandbox.open(HOST)
        conn = self.harness.conn

        def hook(method, params, session):
            raise BrowserError("CDP command Runtime.evaluate failed: page error (code -32000)")

        self.harness.page.evaluate_hook = hook
        with self.assertRaises(BrowserError) as ctx:
            await self.sandbox.snapshot()
        self.assertEqual(str(ctx.exception), "CDP command Runtime.evaluate failed: page error (code -32000)")
        self.assertIs(self.sandbox._conn, conn)
        self.assertFalse(conn.closed)
        self.assertTrue(self.sandbox.is_running)
        self.assertEqual(self.harness.launch_calls, 1)

    async def test_launch_failure_without_browser_binary(self):
        tmp = Path(self.tmp) / "no-browser"
        sandbox = BrowserSandbox(tmp, executable=str(tmp / "missing-browser.exe"))
        with self.assertRaises(BrowserError) as ctx:
            await sandbox.snapshot()
        self.assertIn("The 'executable' argument", str(ctx.exception))
        self.assertIsNone(sandbox.resolved_executable)
        self.assertFalse(sandbox.is_running)
        await sandbox.close()


class ContextAndConcurrencyTests(BrowserSandboxTestCase):
    async def test_context_manager_returns_self_and_closes(self):
        async with self.sandbox as entered:
            self.assertIs(entered, self.sandbox)
            await entered.open(HOST)
            conn = self.harness.conn
        self.assertEqual(conn.methods().count("Browser.close"), 1)
        self.assertIsNone(self.sandbox._conn)

    async def test_context_manager_propagates_exceptions(self):
        with self.assertRaises(KeyError):
            async with self.sandbox as entered:
                await entered.open(HOST)
                raise KeyError("boom")
        self.assertIsNone(self.sandbox._conn)

    async def test_concurrent_commands_are_serialized(self):
        active = 0
        max_active = 0

        async def on_send(conn, method, params, session):
            nonlocal active, max_active
            if method == "Runtime.evaluate" and "reskydive:snapshot" in params.get("expression", ""):
                active += 1
                max_active = max(max_active, active)
                try:
                    await asyncio.sleep(0.02)
                finally:
                    active -= 1

        self.harness.on_send = on_send
        first, second = await asyncio.gather(self.sandbox.snapshot(), self.sandbox.snapshot())
        self.assertEqual(first, second)
        self.assertEqual(max_active, 1)
        self.assertEqual(self.harness.launch_calls, 1)

    async def test_execute_returns_strings_for_all_actions(self):
        results = [
            await self.sandbox.execute({"action": "open", "url": HOST}),
            await self.sandbox.execute({"action": "snapshot"}),
            await self.sandbox.execute({"action": "click", "selector": "#go"}),
            await self.sandbox.execute({"action": "type", "selector": "#name", "text": "abc"}),
            await self.sandbox.execute({"action": "press", "key": "Enter"}),
            await self.sandbox.execute({"action": "wait", "ms": 0}),
            await self.sandbox.execute({"action": "screenshot"}),
            await self.sandbox.execute({"action": "close"}),
        ]
        for result in results:
            self.assertIsInstance(result, str)
            self.assertTrue(result.strip())
        self.assertTrue(results[2].startswith("Clicked #go at ("))
        self.assertEqual(results[3], "Typed 3 character(s) into #name.")
        self.assertEqual(results[4], "Pressed Enter.")
        self.assertEqual(results[5], "Waited 0 ms.")
        self.assertTrue(Path(results[6]).is_file())
        self.assertEqual(results[7], "Browser closed.")


class TransportHelperTests(unittest.IsolatedAsyncioTestCase):
    async def test_remove_tree_removes_nested_directory(self):
        tmp = tempfile.mkdtemp(prefix="reskydive-browser-tree-")
        self.addCleanup(remove_tree, tmp)
        target = Path(tmp) / "profile-1"
        (target / "nested").mkdir(parents=True)
        (target / "nested" / "file.txt").write_text("x", encoding="utf-8")
        self.assertTrue(browser._remove_tree(target))
        self.assertFalse(target.exists())
        self.assertTrue(browser._remove_tree(target))

    async def test_read_devtools_active_port_missing_and_valid(self):
        tmp = tempfile.mkdtemp(prefix="reskydive-browser-port-")
        self.addCleanup(remove_tree, tmp)
        path = Path(tmp) / "DevToolsActivePort"
        self.assertIsNone(browser._read_devtools_active_port(path))
        path.write_text("9222\n/devtools/browser/abc\n", encoding="utf-8")
        self.assertEqual(browser._read_devtools_active_port(path), (9222, "/devtools/browser/abc"))

    async def test_read_devtools_active_port_partial_file(self):
        tmp = tempfile.mkdtemp(prefix="reskydive-browser-port-")
        self.addCleanup(remove_tree, tmp)
        path = Path(tmp) / "DevToolsActivePort"
        path.write_text("9222\n", encoding="utf-8")
        self.assertIsNone(browser._read_devtools_active_port(path))

    async def test_cleanup_leftover_tree_removes_directory(self):
        tmp = tempfile.mkdtemp(prefix="reskydive-browser-leftover-")
        self.addCleanup(remove_tree, tmp)
        target = Path(tmp) / "profile-9"
        target.mkdir()
        (target / "x").write_text("x", encoding="utf-8")
        await browser._cleanup_leftover_tree(target, timeout_s=1.0)
        self.assertFalse(target.exists())

    async def test_reap_process_quietly_handles_finished_process(self):
        class Finished:
            returncode = 0
            pid = 12345

            async def wait(self):  # pragma: no cover - must not be called
                raise AssertionError("finished process must not be awaited")

        await browser._reap_process_quietly(Finished())
        await browser._reap_process_quietly(None)

    async def test_reap_process_quietly_times_out_quietly(self):
        class Stuck:
            returncode = None
            pid = 999

            async def wait(self):
                await asyncio.sleep(10)

        await browser._reap_process_quietly(Stuck(), timeout_s=0.05)

    async def test_terminate_process_none_is_noop(self):
        await browser._terminate_process(None)

    async def test_terminate_process_returns_when_already_exited(self):
        class Exited:
            returncode = 0
            pid = 1

            async def wait(self):  # pragma: no cover - must not be called
                raise AssertionError("exited process must not be awaited")

        await browser._terminate_process(Exited(), graceful=True)

    async def test_terminate_process_waits_for_graceful_exit(self):
        class Graceful:
            dispose_calls = 0

            def __init__(self):
                self.returncode = None
                self.pid = 1

            async def wait(self):
                self.returncode = 0
                return 0

        proc = Graceful()
        await browser._terminate_process(proc, graceful=True)
        self.assertEqual(proc.returncode, 0)

    async def test_terminate_process_force_kills_stubborn_process(self):
        class Stubborn:
            def __init__(self):
                self.returncode = None
                self.pid = 424242
                self.killed = False

            async def wait(self):
                if self.returncode is not None:
                    return self.returncode
                await asyncio.sleep(10)

            def kill(self):
                self.killed = True

        proc = Stubborn()
        kill_calls = []

        async def fake_force_kill(p):
            kill_calls.append(p)
            p.returncode = -9

        with (
            mock.patch.object(browser, "_PROCESS_EXIT_GRACE_S", 0.01),
            mock.patch.object(browser, "_PROCESS_GRACEFUL_EXIT_WAIT_S", 0.01),
            mock.patch.object(browser, "_force_kill_process_tree", new=fake_force_kill),
        ):
            await browser._terminate_process(proc)
        self.assertEqual(kill_calls, [proc])
        self.assertEqual(proc.returncode, -9)

    async def test_build_taskkill_command(self):
        command = browser._build_taskkill_command(1234)
        self.assertEqual(command[1:], ["/T", "/F", "/PID", "1234"])
        self.assertTrue(command[0].lower().endswith("taskkill") or command[0].lower().endswith("taskkill.exe"))

    async def test_spawn_process_missing_executable_raises_os_error(self):
        tmp = tempfile.mkdtemp(prefix="reskydive-browser-spawn-")
        self.addCleanup(remove_tree, tmp)
        with self.assertRaises(OSError):
            await browser._spawn_process([str(Path(tmp) / "does-not-exist.exe")], Path(tmp) / "browser.log", Path(tmp))
