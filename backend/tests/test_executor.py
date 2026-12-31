"""Executor dry-run tests: coordinate mapping, key names, action outcomes.

No real mouse/keyboard/clipboard is touched: ``DryRunInput`` records calls.
"""

from __future__ import annotations

import asyncio
import unittest

from PIL import Image

from app.actions import DryRunInput, Executor, parse_line
from app.screen import Frame
from tests import util  # noqa: F401


def make_frame() -> Frame:
    # 2560x1440 physical primary screen captured downscaled to 1280x720 (origin offset too).
    return Frame(
        width=1280,
        height=720,
        scale=0.5,
        origin=(100, 50),
        screen_width=2560,
        screen_height=1440,
        image=Image.new("RGB", (1280, 720), (0, 0, 0)),
        jpeg=b"",
    )


class ExecutorTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.input = DryRunInput()
        self.executor = Executor(None, input_backend=self.input)
        self.frame = make_frame()
        self.ops: list[dict] = []

        async def emit(event):
            self.ops.append(event)

        self.emit = emit

    async def run_line(self, line: str):
        action = parse_line(line)
        self.assertIsNotNone(action, line)
        return await self.executor.execute(action, frame=self.frame, emit=self.emit)

    async def test_click_mapping_and_cursor(self):
        res = await self.run_line("click 640 360")
        self.assertTrue(res.ok, res.detail)
        self.assertEqual(self.input.calls[-1], ("click", 1380, 770, "left"))
        cursor = self.ops[-1]
        self.assertEqual(cursor["type"], "overlay")
        self.assertEqual(cursor["op"], {"op": "cursor", "x": 1380, "y": 770, "kind": "click", "down": False})

    async def test_double_right_move_drag_scroll_stroke(self):
        res = await self.run_line("double_click 10 20")
        self.assertTrue(res.ok)
        self.assertEqual(self.input.calls[-1], ("double_click", 120, 90))
        self.assertEqual(self.ops[-1]["op"]["kind"], "double")

        res = await self.run_line("right_click 10 20")
        self.assertTrue(res.ok)
        self.assertEqual(self.input.calls[-1], ("click", 120, 90, "right"))

        res = await self.run_line("move 0 0")
        self.assertTrue(res.ok)
        self.assertEqual(self.input.calls[-1], ("move", 100, 50))

        res = await self.run_line("drag 0 0 640 360")
        self.assertTrue(res.ok)
        call = self.input.calls[-1]
        self.assertEqual(call[:5], ("drag", 100, 50, 1380, 770))
        kinds = [e["op"] for e in self.ops if e.get("op", {}).get("op") == "cursor" and e["op"].get("kind") == "drag"]
        self.assertEqual(kinds[0]["down"], True)
        self.assertEqual(kinds[-1]["down"], False)
        self.assertEqual((kinds[-1]["x"], kinds[-1]["y"]), (1380, 770))

        res = await self.run_line("scroll 10 20 0 240")
        self.assertTrue(res.ok)
        self.assertEqual(self.input.calls[-1], ("scroll", 120, 90, 0.0, 240.0))

        res = await self.run_line("stroke 0 0 10 10 20 20")
        self.assertTrue(res.ok)
        self.assertEqual(self.input.calls[-1], ("stroke", [(100, 50), (120, 70), (140, 90)]))

    async def test_circle_without_color_is_drag_gesture(self):
        res = await self.run_line("circle 640 360 100")
        self.assertTrue(res.ok, res.detail)
        call = self.input.calls[-1]
        self.assertEqual(call[0], "stroke")
        pts = call[1]
        self.assertGreaterEqual(len(pts), 10)
        # circle centred at (640,360) frame -> (1380,770) physical, radius 100 frame -> 200 physical.
        xs = [p[0] for p in pts]
        ys = [p[1] for p in pts]
        self.assertAlmostEqual((min(xs) + max(xs)) / 2, 1380, delta=2)
        self.assertAlmostEqual((min(ys) + max(ys)) / 2, 770, delta=2)
        self.assertAlmostEqual((max(xs) - min(xs)) / 2, 200, delta=3)

    async def test_circle_ellipse_with_color_rejected_by_executor(self):
        res = await self.run_line("circle 100 100 50 color=sky")
        self.assertFalse(res.ok)
        self.assertFalse(self.input.calls)

    async def test_type_paste(self):
        res = await self.run_line('type "你好 world"')
        self.assertTrue(res.ok)
        self.assertEqual(self.input.calls[-1], ("type", "你好 world"))

    async def test_hotkey_and_press(self):
        res = await self.run_line("hotkey ctrl+shift+s")
        self.assertTrue(res.ok)
        self.assertEqual(self.input.calls[-1], ("hotkey", ["ctrl", "shift", "s"]))
        res = await self.run_line("press enter")
        self.assertTrue(res.ok)
        self.assertEqual(self.input.calls[-1][0:2], ("press", "enter"))
        res = await self.run_line("press totally_unknown_key")
        self.assertFalse(res.ok)
        self.assertIn("未知按键", res.detail)

    async def test_open_app_known_and_unknown(self):
        res = await self.run_line("open_app notepad")
        self.assertTrue(res.ok, res.detail)
        self.assertEqual(self.input.calls[-1][0:2], ("open_app", "notepad"))
        res = await self.run_line("open_app zzz_definitely_no_such_app_12345")
        self.assertFalse(res.ok)
        self.assertIn("未找到应用", res.detail)

    async def test_open_url_validation(self):
        res = await self.run_line("open_url https://example.com/x")
        self.assertTrue(res.ok)
        self.assertEqual(self.input.calls[-1], ("open_url", "https://example.com/x"))
        res = await self.run_line("open_url javascript:alert(1)")
        self.assertFalse(res.ok)

    async def test_wait_ok_and_cancellable(self):
        res = await self.run_line("wait 30")
        self.assertTrue(res.ok)
        task = asyncio.create_task(self.run_line("wait 5000"))
        await asyncio.sleep(0.08)
        task.cancel()
        started = asyncio.get_running_loop().time()
        with self.assertRaises(asyncio.CancelledError):
            await task
        elapsed = asyncio.get_running_loop().time() - started
        self.assertLess(elapsed, 0.5)

    async def test_run_bash_uses_real_cmd(self):
        cwd = self._tmp_cwd()
        try:
            res = await self.executor.run_bash("echo hello_bash_test", cwd=cwd)
        finally:
            util.remove_tree(cwd)
        self.assertEqual(res.exit_code, 0)
        self.assertIn("hello_bash_test", res.stdout)

    def _tmp_cwd(self) -> str:
        import tempfile

        return tempfile.mkdtemp(prefix="reskydive-bash-")

    async def test_bad_coordinates_fail_cleanly(self):
        from app.actions import parse_line

        self.assertIsNone(parse_line("click not-a-number 10"))
        self.assertIsNone(parse_line("click 10"))
        self.assertIsNone(parse_line("scroll 1 2 3"))
        self.assertIsNone(parse_line("drag 1 2 3 nope"))
        self.assertEqual(self.input.calls, [])

    async def test_click_button_options(self):
        res = await self.run_line("click 100 200 right")
        self.assertTrue(res.ok, res.detail)
        self.assertEqual(self.input.calls, [("click", 300, 450, "right")])

    async def test_out_of_screen_click_fails(self):
        # frame 1280x720 -> physical 2560x1440, origin (100,50); x=5000 maps far beyond screen
        res = await self.run_line("click 5000 5000")
        self.assertFalse(res.ok)
        self.assertEqual(self.input.calls, [])


if __name__ == "__main__":
    unittest.main()
