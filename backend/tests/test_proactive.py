"""Tests for the opt-in proactive screen watcher."""

from __future__ import annotations

import unittest

from PIL import Image, ImageDraw

from app.proactive import ProactiveWatcher, WatchTrigger, change_ratio


class FakeFrame:
    def __init__(self, image: Image.Image, tick: int = 0):
        self.image = image
        self.tick = tick


class ChangeRatioTests(unittest.TestCase):
    def test_identical_images_have_zero_ratio(self):
        img = Image.new("RGB", (320, 240), "black")
        self.assertEqual(change_ratio(img, img.copy()), 0.0)

    def test_black_and_white_images_are_fully_changed(self):
        a = Image.new("RGB", (320, 240), "black")
        b = Image.new("RGB", (320, 240), "white")
        self.assertEqual(change_ratio(a, b), 1.0)

    def test_small_dot_is_below_default_threshold(self):
        a = Image.new("RGB", (320, 240), "black")
        b = a.copy()
        ImageDraw.Draw(b).rectangle((10, 10, 14, 14), fill="white")
        self.assertLess(change_ratio(a, b), 0.03)

    def test_none_previous_returns_zero(self):
        self.assertEqual(change_ratio(None, Image.new("RGB", (320, 240), "white")), 0.0)


class ProactiveWatcherTests(unittest.IsolatedAsyncioTestCase):
    async def test_triggers_on_big_change_and_respects_cooldown(self):
        frames = [
            FakeFrame(Image.new("RGB", (320, 240), "black")),
            FakeFrame(Image.new("RGB", (320, 240), "white")),
            FakeFrame(Image.new("RGB", (320, 240), "black")),
        ]
        index = {"i": 0}
        now = {"t": 100.0}
        triggers: list[WatchTrigger] = []

        async def capture():
            i = min(index["i"], len(frames) - 1)
            return frames[i]

        async def on_change(trigger):
            triggers.append(trigger)

        watcher = ProactiveWatcher(
            capture,
            on_change,
            interval_s=0.2,
            cooldown_s=10.0,
            min_change_ratio=0.03,
            clock=lambda: now["t"],
        )
        await watcher._one_tick()  # baseline (black)
        self.assertEqual(watcher.trigger_count, 0)
        index["i"] = 1
        await watcher._one_tick()  # white -> trigger
        self.assertEqual(watcher.trigger_count, 1)
        self.assertAlmostEqual(triggers[0].ratio, 1.0)
        await watcher._one_tick()  # stable white, same clock -> no trigger
        self.assertEqual(watcher.trigger_count, 1)
        now["t"] += 20.0
        index["i"] = 2
        await watcher._one_tick()  # black again after cooldown -> trigger
        self.assertEqual(watcher.trigger_count, 2)

    async def test_does_not_trigger_when_gated_off_and_resets_baseline(self):
        b = Image.new("RGB", (320, 240), "white")
        state = {"i": 0, "can": False, "current": b}

        async def capture():
            state["i"] += 1
            return FakeFrame(state["current"])

        async def on_change(trigger):
            raise AssertionError("should not trigger while gated")

        watcher = ProactiveWatcher(capture, on_change, can_watch=lambda: state["can"], interval_s=0.2, cooldown_s=0.0)
        watcher.start()
        try:
            await __import__("asyncio").sleep(0.5)
            self.assertEqual(watcher.trigger_count, 0)
            # Enabling later starts from a fresh baseline, not the old frame.
            state["can"] = True
            await __import__("asyncio").sleep(0.35)
            self.assertEqual(watcher.trigger_count, 0)
        finally:
            await watcher.stop()

    async def test_trigger_respects_slow_capture_gate(self):
        a = Image.new("RGB", (320, 240), "black")
        b = Image.new("RGB", (320, 240), "white")
        state = {"i": 0, "can": True}

        async def capture():
            state["i"] += 1
            return FakeFrame(a if state["i"] == 1 else b)

        async def on_change(trigger):
            pass

        watcher = ProactiveWatcher(capture, on_change, can_watch=lambda: state["can"], interval_s=0.2, cooldown_s=0.0)
        watcher.start()
        try:
            await __import__("asyncio").sleep(0.5)
            self.assertGreaterEqual(watcher.trigger_count, 1)
        finally:
            await watcher.stop()


if __name__ == "__main__":
    unittest.main()
