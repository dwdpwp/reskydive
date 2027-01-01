"""Opt-in proactive screen watcher.

When enabled (``brain.proactiveWatch``), the agent periodically captures the
primary screen while it is idle.  A trigger occurs only when a meaningful
fraction of pixels changed compared with the previous *idle* baseline; the
watcher then asks the agent to inspect the screen (the normal Guard still
requires approval for any side-effecting action).

This is an explicitly opt-in backend capability; it is not enabled by default.
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from typing import Any, Awaitable, Callable

from PIL import Image, ImageChops

log = logging.getLogger("reskydive.proactive")

_SIGNATURE_SIZE = (160, 96)
_PIXEL_DELTA = 24


def change_ratio(previous: Image.Image | None, current: Image.Image) -> float:
    """Rough fraction of changed pixels between two screenshots (0..1)."""
    if previous is None:
        return 0.0
    try:
        a = previous.convert("L").resize(_SIGNATURE_SIZE, Image.Resampling.BILINEAR)
        b = current.convert("L").resize(_SIGNATURE_SIZE, Image.Resampling.BILINEAR)
        diff = ImageChops.difference(a, b)
        hist = diff.histogram()
        total = _SIGNATURE_SIZE[0] * _SIGNATURE_SIZE[1]
        changed = sum(hist[_PIXEL_DELTA + 1 :])
        return changed / float(total or 1)
    except Exception:  # noqa: BLE001 - a bad frame must not kill the watcher
        log.debug("proactive frame diff failed", exc_info=True)
        return 0.0


@dataclass
class WatchTrigger:
    frame: Any
    ratio: float
    at: float


class ProactiveWatcher:
    """Loop-friendly periodic screen change watcher.

    ``capture`` returns a frame (object with ``.image``); ``on_change`` is
    awaited with a :class:`WatchTrigger`.  ``can_watch`` gates captures so the
    watcher never competes with active listening/turns.  While gated off the
    baseline is cleared, so a task that changed the screen does not immediately
    retrigger afterwards.
    """

    def __init__(
        self,
        capture: Callable[[], Awaitable[Any]],
        on_change: Callable[[WatchTrigger], Awaitable[None]],
        *,
        can_watch: Callable[[], bool] | None = None,
        interval_s: float = 5.0,
        min_change_ratio: float = 0.03,
        cooldown_s: float = 20.0,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self.capture = capture
        self.on_change = on_change
        self.can_watch = can_watch or (lambda: True)
        self.interval_s = max(0.2, float(interval_s))
        self.min_change_ratio = max(0.0, min(1.0, float(min_change_ratio)))
        self.cooldown_s = max(0.0, float(cooldown_s))
        self.clock = clock or time.monotonic
        self._previous: Image.Image | None = None
        self._last_trigger = float("-inf")
        self._task: asyncio.Task | None = None
        self._stop_event = asyncio.Event()
        self._trigger_count = 0

    @property
    def trigger_count(self) -> int:
        return self._trigger_count

    def reset_baseline(self) -> None:
        self._previous = None

    async def _one_tick(self) -> None:
        if not self.can_watch():
            self._previous = None
            return
        frame = await self.capture()
        image = getattr(frame, "image", None)
        if image is None:
            return
        ratio = change_ratio(self._previous, image)
        now = self.clock()
        self._previous = image.copy() if hasattr(image, "copy") else image
        if ratio >= self.min_change_ratio and (now - self._last_trigger) >= self.cooldown_s:
            self._last_trigger = now
            self._trigger_count += 1
            await self.on_change(WatchTrigger(frame=frame, ratio=ratio, at=now))

    async def _run(self) -> None:
        while not self._stop_event.is_set():
            try:
                await self._one_tick()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - keep watching after a bad frame
                log.exception("proactive screen watch tick failed")
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=self.interval_s)
            except asyncio.TimeoutError:
                pass

    def start(self) -> None:
        if self._task is None or self._task.done():
            self._stop_event = asyncio.Event()
            self._task = asyncio.create_task(self._run(), name="proactive-watch")

    async def stop(self) -> None:
        self._stop_event.set()
        task = self._task
        self._task = None
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        self._previous = None
