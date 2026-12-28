"""Screen capture (primary monitor) with DPI awareness and frame<->screen mapping."""

from __future__ import annotations

import asyncio
import ctypes
import io
import threading
from dataclasses import dataclass
from typing import Any

from PIL import Image, ImageDraw

_DPI_LOCK = threading.Lock()
_DPI_DONE = False


def ensure_dpi_awareness() -> None:
    """Opt the process into per-monitor DPI awareness (v2 when available).

    Must run before the first capture / input injection so mss and Win32 coordinates
    are physical pixels. Safe to call repeatedly.
    """
    global _DPI_DONE
    if _DPI_DONE:
        return
    with _DPI_LOCK:
        if _DPI_DONE:
            return
        _DPI_DONE = True
        try:
            user32 = ctypes.windll.user32
        except Exception:
            return
        try:
            # DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = -4
            fn = getattr(user32, "SetProcessDpiAwarenessContext", None)
            if fn is not None:
                fn.argtypes = [ctypes.c_void_p]
                fn.restype = ctypes.c_int
                if fn(ctypes.c_void_p(-4)):
                    return
        except Exception:
            pass
        try:
            shcore = getattr(ctypes.windll, "shcore", None)
            if shcore is not None:
                shcore.SetProcessDpiAwareness.argtypes = [ctypes.c_int]
                if shcore.SetProcessDpiAwareness(2) == 0:  # PROCESS_PER_MONITOR_DPI_AWARE
                    return
        except Exception:
            pass
        try:
            user32.SetProcessDPIAware()
        except Exception:
            pass


@dataclass
class Frame:
    """One captured screenshot of the primary monitor.

    ``width``/``height`` are the frame's pixel size (possibly downscaled) and
    ``screen_width``/``screen_height``/``origin`` describe the primary monitor in physical
    screen pixels.
    """

    width: int
    height: int
    scale: float
    origin: tuple[int, int]
    screen_width: int
    screen_height: int
    image: Any
    jpeg: bytes

    def to_screen(self, x: float, y: float) -> tuple[int, int]:
        return frame_to_screen(x, y, self)


def frame_to_screen(x: float, y: float, frame: Frame) -> tuple[int, int]:
    """Map a frame pixel coordinate to a physical primary-screen pixel coordinate."""
    sx = frame.width / float(frame.screen_width) if frame.screen_width > 0 else 1.0
    sy = frame.height / float(frame.screen_height) if frame.screen_height > 0 else 1.0
    left, top = frame.origin
    px = int(round(float(x) / sx)) + left if sx > 0 else int(round(float(x))) + left
    py = int(round(float(y) / sy)) + top if sy > 0 else int(round(float(y))) + top
    px = max(left, min(left + frame.screen_width - 1, px))
    py = max(top, min(top + frame.screen_height - 1, py))
    return px, py


def frame_point_to_screen(x: float, y: float, frame: Frame) -> tuple[int, int]:
    return frame_to_screen(x, y, frame)


def _encode_jpeg(image: Image.Image, quality: int) -> bytes:
    buf = io.BytesIO()
    image.save(buf, format="JPEG", quality=int(quality))
    return buf.getvalue()


def capture_primary(max_edge: int = 1280, jpeg_quality: int = 72) -> Frame:
    """Capture the primary monitor, downscale so the longest edge <= max_edge, encode JPEG."""
    ensure_dpi_awareness()
    import mss  # imported lazily so tests / dry-run environments never require a display

    with mss.mss() as sct:
        monitors = sct.monitors
        if not monitors or len(monitors) < 2:
            raise RuntimeError("未找到可用的显示器")
        mon = monitors[1]
        raw = sct.grab(mon)
    image = Image.frombytes("RGB", raw.size, raw.bgra, "raw", "BGRX")
    screen_w, screen_h = image.size
    left = int(mon.get("left", 0))
    top = int(mon.get("top", 0))
    max_edge = int(max_edge) if max_edge else 0
    if max_edge and max(screen_w, screen_h) > max_edge:
        scale = max_edge / float(max(screen_w, screen_h))
        new_w = max(2, int(round(screen_w * scale)))
        new_h = max(2, int(round(screen_h * scale)))
        image = image.resize((new_w, new_h), Image.Resampling.BILINEAR)
    else:
        scale = 1.0
    jpeg = _encode_jpeg(image, jpeg_quality)
    return Frame(
        width=image.width,
        height=image.height,
        scale=(image.width / float(screen_w)) if screen_w else 1.0,
        origin=(left, top),
        screen_width=screen_w,
        screen_height=screen_h,
        image=image,
        jpeg=jpeg,
    )


class ScreenProvider:
    """Async wrapper around :func:`capture_primary` reading live config defaults."""

    def __init__(self, config: Any = None) -> None:
        self.config = config

    def _brain(self) -> dict[str, Any]:
        if self.config is not None:
            try:
                return self.config.get().get("brain", {})
            except Exception:
                pass
        return {}

    async def capture(self, *, max_edge: int | None = None, jpeg_quality: int | None = None) -> Frame:
        brain = self._brain()
        edge = int(max_edge if max_edge is not None else brain.get("screenMaxEdge", 1280))
        quality = int(jpeg_quality if jpeg_quality is not None else brain.get("jpegQuality", 72))
        return await asyncio.to_thread(capture_primary, edge, quality)

    async def preview(self, width: int = 320) -> Image.Image:
        frame = await self.capture(max_edge=max(64, int(width)), jpeg_quality=70)
        return frame.image


class SyntheticScreen:
    """Deterministic in-memory screen for tests and ``RESKYDIVE_FAKE_SCREEN=1``.

    The image changes slightly on every capture (a moving dot + frame counter) so watch
    change detection can be exercised.
    """

    def __init__(
        self,
        width: int = 1280,
        height: int = 720,
        scale: float = 1.0,
        origin: tuple[int, int] = (0, 0),
        screen_width: int | None = None,
        screen_height: int | None = None,
        frame_size: tuple[int, int] | None = None,
    ) -> None:
        self.screen_width = int(screen_width if screen_width is not None else width)
        self.screen_height = int(screen_height if screen_height is not None else height)
        self.width = int(frame_size[0]) if frame_size else int(width)
        self.height = int(frame_size[1]) if frame_size else int(height)
        self.scale = scale
        self.origin = origin
        self.capture_count = 0
        self.preview_count = 0
        self.fail_capture = False
        # Tests may set this to 1 to make previews differ dramatically (watch trigger).
        self.watch_variant = 0
        # When True, previews alternate between two very different images every call.
        self.watch_alternate = False

    def _make_image(self, width: int, height: int, tick: int, variant: int = 0) -> Image.Image:
        img = Image.new("RGB", (width, height), (18, 22, 30))
        draw = ImageDraw.Draw(img)
        # static grid-ish backdrop
        for i in range(0, width, 80):
            draw.line([(i, 0), (i, height)], fill=(30, 36, 48), width=1)
        for j in range(0, height, 80):
            draw.line([(0, j), (width, j)], fill=(30, 36, 48), width=1)
        # moving marker so successive frames differ
        x = int((tick * 53 + variant * 137) % max(1, width - 60))
        y = int((tick * 31 + variant * 71) % max(1, height - 60))
        draw.rectangle([x, y, x + 56, y + 36], fill=(240, 128, 96))
        if variant:
            # big change mode: repaint most of the frame
            draw.rectangle([0, 0, width, height], fill=(220, 230, 240))
            draw.rectangle([width // 4, height // 4, width // 2, height // 2], fill=(40, 120, 220))
        return img

    def _frame_for(self, max_edge: int | None, quality: int, tick: int, variant: int = 0) -> Frame:
        img = self._make_image(self.screen_width, self.screen_height, tick, variant)
        sw, sh = img.size
        edge = int(max_edge) if max_edge else 0
        if edge and max(sw, sh) > edge:
            sc = edge / float(max(sw, sh))
            img = img.resize((max(2, int(round(sw * sc))), max(2, int(round(sh * sc)))), Image.Resampling.BILINEAR)
        jpeg = _encode_jpeg(img, quality)
        return Frame(
            width=img.width,
            height=img.height,
            scale=img.width / float(sw) if sw else 1.0,
            origin=self.origin,
            screen_width=self.screen_width,
            screen_height=self.screen_height,
            image=img,
            jpeg=jpeg,
        )

    async def capture(self, *, max_edge: int | None = None, jpeg_quality: int | None = None) -> Frame:
        if self.fail_capture:
            raise RuntimeError("synthetic capture failure")
        self.capture_count += 1
        return self._frame_for(max_edge, int(jpeg_quality or 72), self.capture_count)

    async def preview(self, width: int = 320) -> Image.Image:
        if self.fail_capture:
            raise RuntimeError("synthetic capture failure")
        self.preview_count += 1
        variant = self.watch_variant
        if self.watch_alternate:
            variant = 1 if self.preview_count % 2 == 0 else 0
        frame = self._frame_for(max(64, int(width)), 70, 0 if variant else self.preview_count, variant=variant)
        return frame.image
