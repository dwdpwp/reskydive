"""桌面输入目标安全防护（Windows 优先，非 Windows 可导入/优雅降级）。

这个模块只做三件事：捕获“审批前的目标窗口”快照、在执行批次的输入前复核并恢复焦点、
检测用户是否在批次中途接管键鼠。它不发送任何真实输入；发送动作仍由现有执行器完成。

设计参考 Opensky 的输入防护思路：目标要在审批前绑定，审批后执行输入前必须复核目标
与焦点；目标变化应立即取消整批动作。与 Opensky 不同的地方是这里还提供 Windows 焦点
恢复、GetLastInputInfo / GetCursorPos 用户接管检测以及 UIPI 完整性级别拦截。

典型用法::

    ig = InputGuard()
    snap = ig.capture_target()            # 提案/审批卡出现之前捕获
    # ... 等待用户审批 ...
    ig.begin_batch(snap, actions)          # 审批通过后，恢复并复核目标焦点
    try:
        for action in actions:
            ig.before_action(action)       # 目标复核 + 用户接管检测
            # 由既有执行器发送真实输入（本模块不发送）
            ig.after_action(action)        # 等待稳定、重建输入基线
    finally:
        ig.end_batch()

安全约束：
- 焦点恢复只使用 SetForegroundWindow + 必要的 ShowWindow / AttachThreadInput /
  BringWindowToTop；不会调用 AllowSetForegroundWindow(ASFW_ANY)，不会自动提权。
- 错误消息只包含进程名、PID、HWND、动作类别等，不包含窗口标题或用户名。
- 非 Windows 且未注入 MockWin32Api 时，捕获/批次调用会抛出
  UnsupportedPlatformError；模块导入不受影响。测试可注入 MockWin32Api。
"""

from __future__ import annotations

import ctypes
import math
import os
import sys
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any, NoReturn, Protocol

# ---------------------------------------------------------------------------
# Win32 constants
# ---------------------------------------------------------------------------

_SW_SHOW = 5
_SW_RESTORE = 9
_GA_ROOT = 2
_MONITOR_DEFAULTTO_NEAREST = 2
_SM_XVIRTUALSCREEN = 76
_SM_YVIRTUALSCREEN = 77
_SM_CXVIRTUALSCREEN = 78
_SM_CYVIRTUALSCREEN = 79
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_TOKEN_QUERY = 0x0008
_TOKEN_INTEGRITY_LEVEL = 25
_MEDIUM_INTEGRITY = 0x2000

_OWN_PROCESS_DEFAULTS = ("Reskydive.exe", "reskydive-brain.exe", "electron.exe")
_KEYBOARD_ACTION_VERBS = frozenset({"type", "press", "hotkey"})
_POINTER_ACTION_VERBS = frozenset({"click", "doubleclick", "rightclick", "move", "drag", "scroll", "stroke"})
_MAX_STROKE_POINTS = 256

_TAKEOVER_CURSOR_MESSAGE = (
    "用户接管了输入：检测到鼠标位置较输入基线发生变化，说明有非本模块的指针移动。"
    "已取消该批次剩余动作，请让用户重新聚焦目标并重新发起操作。 "
    "(User took over: the cursor moved away from the guard baseline.)"
)
_TAKEOVER_TICK_MESSAGE = (
    "用户接管了输入：GetLastInputInfo 的输入 tick 较基线已推进，检测到键盘或鼠标活动。"
    "已取消该批次剩余动作，请让用户重新聚焦目标并重新发起操作。 "
    "(User took over: user input advanced the system input tick since the baseline.)"
)
_TAKEOVER_UNSTABLE_MESSAGE = (
    "用户接管了输入：动作执行后输入状态持续变化，无法建立稳定的输入基线。"
    "已取消该批次剩余动作。 (User took over: input did not settle after the action.)"
)
_TAKEOVER_ALREADY_MESSAGE = (
    "该批次已因用户接管而取消，不能继续执行剩余动作。 (User took over earlier; the remaining actions are cancelled.)"
)

# ---------------------------------------------------------------------------
# ctypes structures
# ---------------------------------------------------------------------------

_UINT = ctypes.c_uint
_DWORD = ctypes.c_uint32
_BOOL = ctypes.c_int
_LONG = ctypes.c_int32
_VOID_P = ctypes.c_void_p


class _POINT(ctypes.Structure):
    _fields_ = [("x", _LONG), ("y", _LONG)]


class _RECT(ctypes.Structure):
    _fields_ = [("left", _LONG), ("top", _LONG), ("right", _LONG), ("bottom", _LONG)]


class _MONITORINFO(ctypes.Structure):
    _fields_ = [("cbSize", _DWORD), ("rcMonitor", _RECT), ("rcWork", _RECT), ("dwFlags", _DWORD)]


class _LASTINPUTINFO(ctypes.Structure):
    _fields_ = [("cbSize", _UINT), ("dwTime", _DWORD)]


class _SID_AND_ATTRIBUTES(ctypes.Structure):
    _fields_ = [("Sid", _VOID_P), ("Attributes", _DWORD)]


# ---------------------------------------------------------------------------
# Errors (readable, no usernames / window titles in messages)
# ---------------------------------------------------------------------------


class InputGuardError(RuntimeError):
    """InputGuard 的基类错误；所有可预期的安全拒绝都应捕获此类型。"""


class UnsupportedPlatformError(InputGuardError):
    """当前平台没有可用的 Win32 后端（非 Windows 且未注入测试后端）。"""


class OwnWindowError(InputGuardError):
    """当前前台窗口属于 Reskydive 自身（Electron/后端），不能作为输入目标。"""

    def __init__(self, message: str, *, window: ForegroundWindow | None = None, reason: str = "own_window") -> None:
        super().__init__(message)
        self.reason = reason
        self.window = window


class TargetChanged(InputGuardError):
    """审批前捕获的目标窗口已经变化、消失，或焦点恢复失败。"""

    def __init__(
        self,
        message: str,
        *,
        reason: str = "target_changed",
        expected: ForegroundWindow | None = None,
        actual: ForegroundWindow | None = None,
        action: Any = None,
    ) -> None:
        super().__init__(message)
        self.reason = reason
        self.expected = expected
        self.actual = actual
        self.action = action


class UserTookOver(InputGuardError):
    """批次执行中检测到用户键鼠输入；剩余动作必须取消。"""

    def __init__(self, message: str, *, reason: str = "user_input", action: Any = None) -> None:
        super().__init__(message)
        self.reason = reason
        self.action = action


class IntegrityBlocked(InputGuardError):
    """目标进程完整性级别高于当前进程，Windows UIPI 会阻止输入；不会自动提权。"""

    def __init__(self, message: str, *, target_integrity: int, current_integrity: int) -> None:
        super().__init__(message)
        self.reason = "integrity_blocked"
        self.target_integrity = target_integrity
        self.current_integrity = current_integrity


# ---------------------------------------------------------------------------
# Pure data types
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Point:
    """屏幕坐标（像素，原点在虚拟桌面左上角）。"""

    x: int
    y: int


@dataclass(frozen=True)
class Rect:
    """矩形区域（left/top 为虚拟屏幕坐标，width/height 为尺寸）。"""

    left: int
    top: int
    width: int
    height: int

    def contains(self, x: int, y: int) -> bool:
        return self.left <= x < self.left + self.width and self.top <= y < self.top + self.height


@dataclass(frozen=True)
class ForegroundWindow:
    """一个前台/目标窗口的身份。

    handle: HWND；pid: 进程 PID；name: 进程可执行文件名（basename）；title: 窗口标题。
    标题可能包含用户的文档名等敏感信息，只用于快照比对/调试，不放进错误消息。
    """

    handle: int
    pid: int
    name: str
    title: str = ""

    @property
    def hwnd(self) -> int:
        """HWND 的别名。"""

        return self.handle

    @property
    def process_name(self) -> str:
        """进程可执行文件名的别名。"""

        return self.name


@dataclass(frozen=True)
class InputSnapshot:
    """审批前捕获的目标与输入基线快照。"""

    window: ForegroundWindow
    cursor: Point | None
    input_tick: int
    monitor_rect: Rect | None = None
    virtual_screen_rect: Rect | None = None
    target_integrity: int | None = None
    current_integrity: int | None = None
    captured_at: float = field(default_factory=time.monotonic)
    raw: Mapping[str, Any] = field(default_factory=dict, repr=False, compare=False)

    @property
    def foreground(self) -> ForegroundWindow:
        """window 的别名。"""

        return self.window

    @property
    def hwnd(self) -> int:
        return self.window.handle

    @property
    def pid(self) -> int:
        return self.window.pid

    @property
    def process_name(self) -> str:
        return self.window.name

    @property
    def title(self) -> str:
        return self.window.title


@dataclass(frozen=True)
class InputBaseline:
    """当前批次最近一次确认稳定的输入基线。"""

    input_tick: int
    cursor: Point | None
    foreground_handle: int = 0


# ---------------------------------------------------------------------------
# Pure helpers
# ---------------------------------------------------------------------------


def default_own_process_names() -> frozenset[str]:
    """返回默认视为 Reskydive 自身的进程可执行名集合。"""

    return frozenset(_OWN_PROCESS_DEFAULTS)


def _basename(value: str | None) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    return text.replace("\\", "/").rsplit("/", 1)[-1].strip()


def _process_key(value: str | None) -> str:
    """用于进程名匹配的规范化键：取 basename、小写、去掉 .exe。"""

    base = _basename(value).casefold()
    if base.endswith(".exe"):
        base = base[:-4]
    return base


def _as_handle(value: Any) -> int:
    if value is None or value is False:
        return 0
    if isinstance(value, int):
        return value
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _action_verb(action: Any) -> str:
    """从 ParsedAction / dict / 字符串中提取规范化动作动词。"""

    value: Any = None
    if isinstance(action, str):
        value = action
    elif isinstance(action, Mapping):
        value = action.get("verb") or action.get("action") or action.get("name")
    else:
        for attr in ("verb", "action", "name"):
            value = getattr(action, attr, None)
            if value:
                break
    if not isinstance(value, str):
        return ""
    return "".join(ch for ch in value.strip().lower() if ch.isalpha())


def action_kind(action: Any) -> str:
    """把动作归类为 ``keyboard`` / ``pointer`` / ``other``。

    键盘动作：type / press / hotkey；指针动作：click / double_click / right_click /
    move / drag / scroll / stroke。其它动作（包括无法识别的动作）按最严格的键盘规则
    处理（要求前台是目标窗口）。
    """

    verb = _action_verb(action)
    if verb in _KEYBOARD_ACTION_VERBS:
        return "keyboard"
    if verb in _POINTER_ACTION_VERBS:
        return "pointer"
    return "other"


def _action_args(action: Any) -> Mapping[str, Any]:
    if isinstance(action, Mapping):
        args = action.get("args")
    else:
        args = getattr(action, "args", None)
    return args if isinstance(args, Mapping) else {}


def _coordinate(value: Any) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number):
        return None
    return int(round(number))


def pointer_points(action: Any, *, frame: Any | None = None) -> tuple[tuple[int, int], ...]:
    """提取指针动作涉及的屏幕坐标点（拖拽取起终点，stroke 取折线点）。

    返回值是取整后的 ``(x, y)`` 列表；没有坐标时返回空元组，调用方应退回“前台必须是
    目标窗口”的判定。坐标只从 ``action.args`` 读取，不执行任何输入。

    ``action.args`` 默认视为屏幕物理像素。如果动作坐标来自截图（Reskydive 当前 UI
    执行器就是这种情况），传入对应的截图对象 ``frame``（需提供 ``to_screen(x, y)``，
    与 ``app.screen.Frame`` 一致）以先映射到屏幕像素，再用 ``WindowFromPoint`` 校验。
    """

    verb = _action_verb(action)
    if verb not in _POINTER_ACTION_VERBS:
        return ()
    args = _action_args(action)
    raw_points: list[tuple[int, int]] = []

    if verb == "stroke":
        points = args.get("points")
        if isinstance(points, (list, tuple)):
            for item in points[:_MAX_STROKE_POINTS]:
                if not isinstance(item, (list, tuple)) or len(item) < 2:
                    continue
                x = _coordinate(item[0])
                y = _coordinate(item[1])
                if x is not None and y is not None:
                    raw_points.append((x, y))
    else:
        pairs: tuple[tuple[str, str], ...]
        if verb == "drag":
            pairs = (("x1", "y1"), ("x2", "y2"))
        else:
            pairs = (("x", "y"),)
        for key_x, key_y in pairs:
            x = _coordinate(args.get(key_x))
            y = _coordinate(args.get(key_y))
            if x is not None and y is not None:
                raw_points.append((x, y))

    if frame is None:
        return tuple(raw_points)

    mapper = getattr(frame, "to_screen", None)
    if not callable(mapper):
        raise InputGuardError(
            "无法把指针动作坐标映射为屏幕坐标：传入的 frame 没有可调用的 to_screen(x, y) 方法。 "
            "(Cannot map pointer coordinates to screen space: frame.to_screen is missing.)"
        )
    mapped: list[tuple[int, int]] = []
    for x, y in raw_points:
        try:
            screen_x, screen_y = mapper(x, y)
        except Exception as exc:
            raise InputGuardError(f"无法把指针动作坐标 ({x}, {y}) 从截图坐标映射为屏幕坐标：{exc}") from exc
        ix = _coordinate(screen_x)
        iy = _coordinate(screen_y)
        if ix is None or iy is None:
            raise InputGuardError(f"截图坐标 ({x}, {y}) 映射后的屏幕坐标无效：({screen_x!r}, {screen_y!r})。")
        mapped.append((ix, iy))
    return tuple(mapped)


def _window_label(window: ForegroundWindow | None) -> str:
    if window is None:
        return "无前台窗口"
    return f"{window.name or '未知进程'} (pid={window.pid}, hwnd=0x{window.handle:X})"


# ---------------------------------------------------------------------------
# Injectable backend protocol
# ---------------------------------------------------------------------------


class Win32Api(Protocol):
    """InputGuard 依赖的最小 Win32 只读/焦点接口；MockWin32Api 在测试中实现它。"""

    def get_foreground_window(self) -> int: ...

    def get_window_process(self, handle: int) -> int: ...

    def get_process_name(self, pid: int) -> str: ...

    def get_window_title(self, handle: int) -> str: ...

    def get_cursor_pos(self) -> Point: ...

    def get_last_input_tick(self) -> int: ...

    def get_integrity_level(self, pid: int) -> int | None: ...

    def get_monitor_rect(self, handle: int) -> Rect | None: ...

    def get_virtual_screen_rect(self) -> Rect | None: ...

    def window_from_point(self, x: int, y: int) -> int: ...

    def get_window_root(self, handle: int) -> int: ...

    def is_window(self, handle: int) -> bool: ...

    def is_window_visible(self, handle: int) -> bool: ...

    def is_minimized(self, handle: int) -> bool: ...

    def set_foreground_window(self, handle: int) -> bool: ...

    def attach_thread_input(self, thread_from: int, thread_to: int, attach: bool) -> bool: ...

    def show_window(self, handle: int, command: int) -> bool: ...

    def bring_window_to_top(self, handle: int) -> bool: ...

    def current_thread_id(self) -> int: ...

    def window_thread_id(self, handle: int) -> int: ...


# ---------------------------------------------------------------------------
# Real Windows backend (ctypes only; no extra dependencies)
# ---------------------------------------------------------------------------


class Win32ApiBackend:
    """真实 Windows User32/Kernel32/Advapi32 实现。

    构造函数会加载 DLL，在非 Windows 上抛出 UnsupportedPlatformError；InputGuard 在
    非 Windows 上不会构造它。所有写操作只用于焦点恢复，不发送键鼠输入。
    """

    def __init__(self) -> None:
        if sys.platform != "win32":
            raise UnsupportedPlatformError(
                f"Win32ApiBackend 只能在 Windows 上构造（当前平台 {sys.platform!r}）。"
                " 非 Windows 测试请注入 MockWin32Api。"
            )
        self._user32: Any = ctypes.WinDLL("user32", use_last_error=True)
        self._kernel32: Any = ctypes.WinDLL("kernel32", use_last_error=True)
        self._advapi32: Any = ctypes.WinDLL("advapi32", use_last_error=True)
        self._configure()

    def _configure(self) -> None:
        u = self._user32
        k = self._kernel32
        a = self._advapi32

        u.GetForegroundWindow.argtypes = []
        u.GetForegroundWindow.restype = _VOID_P

        u.GetWindowThreadProcessId.argtypes = [_VOID_P, ctypes.POINTER(_DWORD)]
        u.GetWindowThreadProcessId.restype = _DWORD

        u.GetWindowTextW.argtypes = [_VOID_P, ctypes.c_wchar_p, ctypes.c_int]
        u.GetWindowTextW.restype = ctypes.c_int

        u.GetCursorPos.argtypes = [ctypes.POINTER(_POINT)]
        u.GetCursorPos.restype = _BOOL

        u.GetLastInputInfo.argtypes = [ctypes.POINTER(_LASTINPUTINFO)]
        u.GetLastInputInfo.restype = _BOOL

        u.IsWindow.argtypes = [_VOID_P]
        u.IsWindow.restype = _BOOL
        u.IsWindowVisible.argtypes = [_VOID_P]
        u.IsWindowVisible.restype = _BOOL
        u.IsIconic.argtypes = [_VOID_P]
        u.IsIconic.restype = _BOOL

        u.GetAncestor.argtypes = [_VOID_P, _UINT]
        u.GetAncestor.restype = _VOID_P

        u.MonitorFromWindow.argtypes = [_VOID_P, _DWORD]
        u.MonitorFromWindow.restype = _VOID_P
        u.GetMonitorInfoW.argtypes = [_VOID_P, ctypes.POINTER(_MONITORINFO)]
        u.GetMonitorInfoW.restype = _BOOL
        u.GetSystemMetrics.argtypes = [ctypes.c_int]
        u.GetSystemMetrics.restype = ctypes.c_int

        u.WindowFromPoint.argtypes = [_POINT]
        u.WindowFromPoint.restype = _VOID_P

        u.SetForegroundWindow.argtypes = [_VOID_P]
        u.SetForegroundWindow.restype = _BOOL
        u.ShowWindow.argtypes = [_VOID_P, ctypes.c_int]
        u.ShowWindow.restype = _BOOL
        u.BringWindowToTop.argtypes = [_VOID_P]
        u.BringWindowToTop.restype = _BOOL
        u.AttachThreadInput.argtypes = [_DWORD, _DWORD, _BOOL]
        u.AttachThreadInput.restype = _BOOL
        k.GetCurrentThreadId.argtypes = []
        k.GetCurrentThreadId.restype = _DWORD

        k.OpenProcess.argtypes = [_DWORD, _BOOL, _DWORD]
        k.OpenProcess.restype = _VOID_P
        k.QueryFullProcessImageNameW.argtypes = [
            _VOID_P,
            _DWORD,
            ctypes.c_wchar_p,
            ctypes.POINTER(_DWORD),
        ]
        k.QueryFullProcessImageNameW.restype = _BOOL
        k.CloseHandle.argtypes = [_VOID_P]
        k.CloseHandle.restype = _BOOL

        a.OpenProcessToken.argtypes = [_VOID_P, _DWORD, ctypes.POINTER(_VOID_P)]
        a.OpenProcessToken.restype = _BOOL
        a.GetTokenInformation.argtypes = [_VOID_P, ctypes.c_int, _VOID_P, _DWORD, ctypes.POINTER(_DWORD)]
        a.GetTokenInformation.restype = _BOOL
        a.GetSidSubAuthorityCount.argtypes = [_VOID_P]
        a.GetSidSubAuthorityCount.restype = ctypes.POINTER(ctypes.c_ubyte)
        a.GetSidSubAuthority.argtypes = [_VOID_P, _DWORD]
        a.GetSidSubAuthority.restype = ctypes.POINTER(_DWORD)

    # -- read-only window/input queries ------------------------------------

    def get_foreground_window(self) -> int:
        return _as_handle(self._user32.GetForegroundWindow())

    def enumerate_top_windows(self) -> list[int]:
        """Top-level windows in Z-order (topmost first), for own-window fallback."""
        result: list[int] = []
        try:
            callback_type = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)
        except AttributeError:
            return result

        def _callback(hwnd: Any, _lparam: Any) -> bool:
            handle = _as_handle(hwnd)
            if handle:
                result.append(handle)
            return True

        try:
            self._user32.EnumWindows(callback_type(_callback), 0)
        except (OSError, AttributeError, ctypes.ArgumentError):
            return []
        return result

    def get_window_process(self, handle: int) -> int:
        if not handle:
            return 0
        pid = _DWORD(0)
        self._user32.GetWindowThreadProcessId(handle, ctypes.byref(pid))
        return int(pid.value)

    def get_window_title(self, handle: int) -> str:
        if not handle:
            return ""
        buffer = ctypes.create_unicode_buffer(1024)
        length = int(self._user32.GetWindowTextW(handle, buffer, len(buffer)))
        if length <= 0:
            return ""
        return buffer.value[:length]

    def get_process_name(self, pid: int) -> str:
        if pid <= 0:
            return ""
        handle = self._kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, 0, pid)
        if not handle:
            return ""
        try:
            capacity = _DWORD(32768)
            buffer = ctypes.create_unicode_buffer(capacity.value)
            if self._kernel32.QueryFullProcessImageNameW(handle, 0, buffer, ctypes.byref(capacity)):
                return _basename(buffer.value)
            return ""
        finally:
            self._kernel32.CloseHandle(handle)

    def get_cursor_pos(self) -> Point:
        point = _POINT()
        if not self._user32.GetCursorPos(ctypes.byref(point)):
            raise OSError("GetCursorPos failed; 无法读取当前鼠标位置")
        return Point(int(point.x), int(point.y))

    def get_last_input_tick(self) -> int:
        info = _LASTINPUTINFO()
        info.cbSize = ctypes.sizeof(_LASTINPUTINFO)
        if not self._user32.GetLastInputInfo(ctypes.byref(info)):
            raise OSError("GetLastInputInfo failed; 无法读取最后输入时间")
        return int(info.dwTime)

    def get_integrity_level(self, pid: int) -> int | None:
        if pid <= 0:
            return None
        process = self._kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, 0, pid)
        if not process:
            return None
        try:
            token = _VOID_P()
            if not self._advapi32.OpenProcessToken(process, _TOKEN_QUERY, ctypes.byref(token)):
                return None
            try:
                size = _DWORD(0)
                self._advapi32.GetTokenInformation(token, _TOKEN_INTEGRITY_LEVEL, None, 0, ctypes.byref(size))
                if size.value == 0 or size.value > 1024 * 1024:
                    return None
                buffer = ctypes.create_string_buffer(size.value)
                if not self._advapi32.GetTokenInformation(
                    token,
                    _TOKEN_INTEGRITY_LEVEL,
                    ctypes.cast(buffer, _VOID_P),
                    size,
                    ctypes.byref(size),
                ):
                    return None
                label = ctypes.cast(buffer, ctypes.POINTER(_SID_AND_ATTRIBUTES)).contents
                if not label.Sid:
                    return None
                count_ptr = self._advapi32.GetSidSubAuthorityCount(label.Sid)
                if not count_ptr:
                    return None
                count = int(count_ptr.contents.value)
                if count <= 0:
                    return None
                rid_ptr = self._advapi32.GetSidSubAuthority(label.Sid, count - 1)
                if not rid_ptr:
                    return None
                return int(rid_ptr.contents.value)
            finally:
                self._kernel32.CloseHandle(token)
        except (OSError, ValueError):
            return None
        finally:
            self._kernel32.CloseHandle(process)

    def get_monitor_rect(self, handle: int) -> Rect | None:
        if not handle:
            return None
        monitor = self._user32.MonitorFromWindow(handle, _MONITOR_DEFAULTTO_NEAREST)
        if not monitor:
            return None
        info = _MONITORINFO()
        info.cbSize = ctypes.sizeof(_MONITORINFO)
        if not self._user32.GetMonitorInfoW(monitor, ctypes.byref(info)):
            return None
        return Rect(
            int(info.rcMonitor.left),
            int(info.rcMonitor.top),
            int(info.rcMonitor.right - info.rcMonitor.left),
            int(info.rcMonitor.bottom - info.rcMonitor.top),
        )

    def get_virtual_screen_rect(self) -> Rect | None:
        x = int(self._user32.GetSystemMetrics(_SM_XVIRTUALSCREEN))
        y = int(self._user32.GetSystemMetrics(_SM_YVIRTUALSCREEN))
        width = int(self._user32.GetSystemMetrics(_SM_CXVIRTUALSCREEN))
        height = int(self._user32.GetSystemMetrics(_SM_CYVIRTUALSCREEN))
        if width <= 0 or height <= 0:
            return None
        return Rect(x, y, width, height)

    def window_from_point(self, x: int, y: int) -> int:
        return _as_handle(self._user32.WindowFromPoint(_POINT(int(x), int(y))))

    def get_window_root(self, handle: int) -> int:
        if not handle:
            return 0
        return _as_handle(self._user32.GetAncestor(handle, _GA_ROOT)) or int(handle)

    def is_window(self, handle: int) -> bool:
        return bool(handle) and bool(self._user32.IsWindow(handle))

    def is_window_visible(self, handle: int) -> bool:
        return bool(handle) and bool(self._user32.IsWindowVisible(handle))

    def is_minimized(self, handle: int) -> bool:
        return bool(handle) and bool(self._user32.IsIconic(handle))

    def current_thread_id(self) -> int:
        return int(self._kernel32.GetCurrentThreadId())

    def window_thread_id(self, handle: int) -> int:
        if not handle:
            return 0
        pid = _DWORD(0)
        return int(self._user32.GetWindowThreadProcessId(handle, ctypes.byref(pid)))

    # -- focus restoration primitives (no input injection) -----------------

    def set_foreground_window(self, handle: int) -> bool:
        return bool(handle) and bool(self._user32.SetForegroundWindow(handle))

    def attach_thread_input(self, thread_from: int, thread_to: int, attach: bool) -> bool:
        return bool(self._user32.AttachThreadInput(int(thread_from), int(thread_to), 1 if attach else 0))

    def show_window(self, handle: int, command: int) -> bool:
        return bool(handle) and bool(self._user32.ShowWindow(handle, int(command)))

    def bring_window_to_top(self, handle: int) -> bool:
        return bool(handle) and bool(self._user32.BringWindowToTop(handle))


# ---------------------------------------------------------------------------
# In-memory test backend (no real foreground window, no real keyboard/mouse)
# ---------------------------------------------------------------------------


class MockWin32Api:
    """纯内存 Win32 测试替身。

    可注入 InputGuard，测试不触碰真实前台窗口或真实键鼠。常用可控项：

    - ``foreground``、``cursor``、``input_tick`` 可直接读写；
    - ``add_window(hwnd, pid, name, title, rect=..., monitor=..., visible=..., minimized=...)``；
    - ``set_foreground(hwnd)``、``remove_window(hwnd)``、``move_cursor(x, y)``、
      ``advance_input_tick(delta=1)``；
    - ``refuse_foreground``：模拟 SetForegroundWindow 始终失败；
    - ``integrity_levels`` / ``set_integrity(pid, level)`` 控制 UIPI 检查；
    - ``set_window_at_point(x, y, hwnd)``、``set_root(hwnd, root_hwnd)`` 控制
      WindowFromPoint 与根窗口归属。
    """

    def __init__(self, *, foreground: int = 0, cursor: Point | None = None, input_tick: int = 0) -> None:
        self.foreground = int(foreground)
        self.cursor = cursor if cursor is not None else Point(0, 0)
        self.input_tick = int(input_tick)
        self.virtual_screen_rect: Rect | None = Rect(0, 0, 1920, 1080)
        self.integrity_levels: dict[int, int | None] = {}
        self.refuse_foreground = False

        self._windows: dict[int, ForegroundWindow] = {}
        self._process_names: dict[int, str] = {}
        self._roots: dict[int, int] = {}
        self._rects: dict[int, Rect] = {}
        self._monitors: dict[int, Rect] = {}
        self._visible: dict[int, bool] = {}
        self._minimized: dict[int, bool] = {}
        self._point_windows: dict[tuple[int, int], int] = {}
        self._current_thread = 1

        self.set_foreground_calls: list[int] = []
        self.show_window_calls: list[tuple[int, int]] = []
        self.attach_calls: list[tuple[int, int, bool]] = []
        self.bring_to_top_calls: list[int] = []
        self.window_from_point_calls: list[tuple[int, int]] = []

    # -- test control ------------------------------------------------------

    def add_window(
        self,
        hwnd: int,
        pid: int,
        name: str,
        title: str = "",
        *,
        rect: Rect | None = None,
        monitor: Rect | None = None,
        visible: bool = True,
        minimized: bool = False,
    ) -> ForegroundWindow:
        window = ForegroundWindow(int(hwnd), int(pid), name, title)
        self._windows[int(hwnd)] = window
        self._process_names.setdefault(int(pid), name)
        self._visible[int(hwnd)] = visible
        self._minimized[int(hwnd)] = minimized
        if rect is not None:
            self._rects[int(hwnd)] = rect
        if monitor is not None:
            self._monitors[int(hwnd)] = monitor
        return window

    def remove_window(self, hwnd: int) -> None:
        handle = int(hwnd)
        self._windows.pop(handle, None)
        self._visible.pop(handle, None)
        self._minimized.pop(handle, None)
        self._rects.pop(handle, None)
        self._monitors.pop(handle, None)
        self._roots.pop(handle, None)
        for key, value in list(self._point_windows.items()):
            if value == handle:
                self._point_windows.pop(key, None)
        if self.foreground == handle:
            self.foreground = 0

    def set_foreground(self, hwnd: int) -> None:
        """测试直接摆放前台窗口（不经过 SetForegroundWindow 的拒绝逻辑）。"""

        self.foreground = int(hwnd)

    def set_integrity(self, pid: int, level: int | None) -> None:
        self.integrity_levels[int(pid)] = level

    def move_cursor(self, x: int, y: int) -> None:
        self.cursor = Point(int(x), int(y))

    def advance_input_tick(self, delta: int = 1) -> None:
        self.input_tick += int(delta)

    def simulate_user_input(self, *, tick_delta: int = 1, cursor: Point | None = None) -> None:
        if tick_delta:
            self.input_tick += int(tick_delta)
        if cursor is not None:
            self.cursor = cursor

    def set_window_at_point(self, x: int, y: int, hwnd: int) -> None:
        self._point_windows[(int(x), int(y))] = int(hwnd)

    def set_root(self, hwnd: int, root_hwnd: int) -> None:
        self._roots[int(hwnd)] = int(root_hwnd)

    # -- Win32Api protocol ------------------------------------------------

    def get_foreground_window(self) -> int:
        return int(self.foreground)

    def get_window_process(self, handle: int) -> int:
        window = self._windows.get(int(handle))
        return window.pid if window is not None else 0

    def get_process_name(self, pid: int) -> str:
        return self._process_names.get(int(pid), "")

    def get_window_title(self, handle: int) -> str:
        window = self._windows.get(int(handle))
        return window.title if window is not None else ""

    def get_cursor_pos(self) -> Point:
        return self.cursor

    def get_last_input_tick(self) -> int:
        return int(self.input_tick)

    def get_integrity_level(self, pid: int) -> int | None:
        return self.integrity_levels.get(int(pid), _MEDIUM_INTEGRITY)

    def get_monitor_rect(self, handle: int) -> Rect | None:
        return self._monitors.get(int(handle))

    def get_virtual_screen_rect(self) -> Rect | None:
        return self.virtual_screen_rect

    def window_from_point(self, x: int, y: int) -> int:
        key = (int(x), int(y))
        self.window_from_point_calls.append(key)
        if key in self._point_windows:
            return int(self._point_windows[key])
        for handle in reversed(list(self._windows)):
            rect = self._rects.get(handle)
            if rect is not None and rect.contains(key[0], key[1]):
                return handle
        return 0

    def get_window_root(self, handle: int) -> int:
        value = self._roots.get(int(handle), int(handle))
        return int(value) if value else int(handle)

    def is_window(self, handle: int) -> bool:
        return int(handle) in self._windows

    def is_window_visible(self, handle: int) -> bool:
        return bool(self._visible.get(int(handle), False))

    def is_minimized(self, handle: int) -> bool:
        return bool(self._minimized.get(int(handle), False))

    def set_foreground_window(self, handle: int) -> bool:
        handle = int(handle)
        self.set_foreground_calls.append(handle)
        if self.refuse_foreground or handle not in self._windows:
            return False
        self.foreground = handle
        return True

    def attach_thread_input(self, thread_from: int, thread_to: int, attach: bool) -> bool:
        self.attach_calls.append((int(thread_from), int(thread_to), bool(attach)))
        return True

    def show_window(self, handle: int, command: int) -> bool:
        handle = int(handle)
        self.show_window_calls.append((handle, int(command)))
        if handle not in self._windows:
            return False
        if int(command) in (_SW_RESTORE, _SW_SHOW):
            self._minimized[handle] = False
            self._visible[handle] = True
        return True

    def bring_window_to_top(self, handle: int) -> bool:
        self.bring_to_top_calls.append(int(handle))
        return int(handle) in self._windows

    def current_thread_id(self) -> int:
        return int(self._current_thread)

    def window_thread_id(self, handle: int) -> int:
        if int(handle) not in self._windows:
            return 0
        return 1000 + (int(handle) % 900)


# ---------------------------------------------------------------------------
# InputGuard
# ---------------------------------------------------------------------------


class InputGuard:
    """目标复核、焦点恢复与用户接管检测的高层 API。

    参数：
    - ``api``：注入 Win32Api 兼容后端（测试用 MockWin32Api）；为 None 时 Windows 上
      创建 Win32ApiBackend，非 Windows 上降级为不支持。
    - ``sleep_fn`` / ``clock``：可注入的时间函数，单测用 ``sleep_fn=lambda _: None``
      可避免真实等待。
    - ``own_process_names``：视为自身的进程可执行名；默认 Reskydive.exe /
      reskydive-brain.exe / electron.exe（大小写不敏感）。传入时替换默认集合；
      当前进程 PID 始终视为自身。
    - ``own_pids``：额外视为自身的 PID。
    - ``own_process_predicate``：可选回调 ``ForegroundWindow -> bool``；返回 True 的窗口
      视为 Reskydive 自身（例如审批卡/主界面），不可作为用户目标。
    - ``settle_seconds``：每次动作后等待输入稳定的时长（默认 0.05 秒）。
    - ``restore_attempts`` / ``restore_delay``：恢复焦点失败时的重试次数与间隔。

    生命周期：
    ``reset`` → ``capture_target``（审批前）→ 审批 → ``begin_batch`` →
    循环 ``before_action`` / 执行 / ``after_action`` → ``end_batch``。
    目标或输入变化时相应方法抛出 ``TargetChanged`` / ``UserTookOver``；批次的
    ``finally`` 中仍应调用 ``end_batch``。
    """

    def __init__(
        self,
        api: Win32Api | None = None,
        *,
        sleep_fn: Callable[[float], None] | None = None,
        clock: Callable[[], float] | None = None,
        own_process_names: Iterable[str] | None = None,
        own_pids: Iterable[int] | None = None,
        own_process_predicate: Callable[[ForegroundWindow], bool] | None = None,
        settle_seconds: float = 0.05,
        restore_attempts: int = 4,
        restore_delay: float = 0.03,
        init_baseline: bool = True,
        _stable_attempts: int = 6,
    ) -> None:
        self._clock = clock or time.monotonic
        self._sleep = sleep_fn or time.sleep
        self._settle_seconds = max(0.0, float(settle_seconds))
        self._restore_attempts = max(1, int(restore_attempts))
        self._restore_delay = max(0.0, float(restore_delay))
        self._stable_attempts = max(1, int(_stable_attempts))
        self._api_error: str | None = None

        if api is None:
            if sys.platform == "win32":
                try:
                    api = Win32ApiBackend()
                except (OSError, AttributeError) as exc:
                    self._api_error = str(exc)
                    api = None
        self._api: Win32Api | None = api

        if own_process_names is None:
            names = default_own_process_names()
        else:
            names = frozenset(str(name) for name in own_process_names if str(name).strip())
        self._own_process_keys = frozenset(key for key in (_process_key(name) for name in names) if key)
        own_pid_set = {os.getpid()}
        if own_pids is not None:
            own_pid_set.update(int(pid) for pid in own_pids)
        self._own_pids = frozenset(own_pid_set)
        self._own_process_predicate = own_process_predicate

        self._current_integrity: int | None = None
        self._baseline: InputBaseline | None = None
        self._batch_active = False
        self._taken_over = False
        self._takeover_reason = ""
        self._active_snapshot: InputSnapshot | None = None
        self._actions: tuple[Any, ...] = ()
        self._action_index = 0

        if self._api is not None and init_baseline:
            try:
                self._prime_baseline()
            except (InputGuardError, OSError, AttributeError, TypeError, ValueError):
                self._baseline = None

    # -- properties -------------------------------------------------------

    @property
    def is_supported(self) -> bool:
        """是否拥有可用的 Win32（或注入的测试）后端。"""

        return self._api is not None

    @property
    def current_integrity(self) -> int | None:
        """已缓存的当前进程完整性级别（未知时为 None）。"""

        return self._current_integrity

    @property
    def in_batch(self) -> bool:
        """当前是否有一个尚未结束且未被取消的批次。"""

        return self._batch_active

    @property
    def active_snapshot(self) -> InputSnapshot | None:
        """进行中批次绑定的快照；无活动批次时为 None。"""

        return self._active_snapshot if self._batch_active else None

    @property
    def remaining_actions(self) -> int:
        """按 begin_batch 注册的 actions 数量估算的剩余动作数（0 表示未限定）。"""

        if not self._batch_active:
            return 0
        if not self._actions:
            return 0
        return max(0, len(self._actions) - self._action_index)

    # -- backend / baseline helpers --------------------------------------

    def _require_api(self) -> Win32Api:
        if self._api is None:
            if sys.platform != "win32":
                raise UnsupportedPlatformError(
                    f"InputGuard 的窗口/输入防护需要 Windows 的 User32/Kernel32 API；"
                    f"当前平台 {sys.platform!r} 不支持真实桌面捕获、焦点恢复与输入检测，"
                    "接口可导入但相关调用不可用。非 Windows 测试请注入 MockWin32Api。 "
                    "(InputGuard desktop input is unavailable on this non-Windows platform.)"
                )
            detail = f"（Win32 后端初始化失败：{self._api_error}）" if self._api_error else ""
            raise UnsupportedPlatformError(
                "InputGuard 无法初始化 Windows Win32 后端，不能捕获目标或恢复焦点。"
                f"{detail} 请在具备桌面会话的 Windows 环境运行。"
            )
        return self._api

    def _read_input_state(self) -> tuple[int, Point]:
        api = self._require_api()
        try:
            cursor = api.get_cursor_pos()
            tick = int(api.get_last_input_tick())
        except (OSError, ValueError, TypeError) as exc:
            raise InputGuardError(f"无法读取系统输入状态（鼠标/最后输入时间）：{exc}") from exc
        if cursor is None:
            raise InputGuardError("无法读取当前鼠标位置：后端返回空值。")
        return tick, cursor

    def _prime_baseline(self) -> None:
        tick, cursor = self._read_input_state()
        self._baseline = InputBaseline(input_tick=tick, cursor=cursor, foreground_handle=0)

    def _read_integrity(self, pid: int) -> int | None:
        api = self._require_api()
        try:
            value = api.get_integrity_level(int(pid))
        except (OSError, AttributeError, ValueError):
            return None
        return int(value) if isinstance(value, int) and not isinstance(value, bool) else None

    def _current_integrity_level(self) -> int | None:
        if self._current_integrity is None:
            value = self._read_integrity(os.getpid())
            if value is not None:
                self._current_integrity = value
        return self._current_integrity

    # -- own process detection -------------------------------------------

    def _is_own(self, window: ForegroundWindow) -> bool:
        if window.pid in self._own_pids:
            return True
        if self._own_process_predicate is not None:
            try:
                if bool(self._own_process_predicate(window)):
                    return True
            except Exception as exc:  # 可注入判定失败时保守地当作“无法排除自身”，拒绝作为目标
                raise OwnWindowError(
                    "内置的自身窗口判定函数执行失败，无法确认目标不是 Reskydive 自身窗口，"
                    f"为安全起见拒绝将其作为桌面输入目标。原因：{type(exc).__name__}。 "
                    "(The injected own-process predicate failed; refusing for safety.)",
                    window=window,
                ) from exc
        if _process_key(window.name) in self._own_process_keys:
            return True
        return False

    # -- window helpers ---------------------------------------------------

    def _read_window(self, api: Win32Api, handle: int) -> ForegroundWindow:
        pid = int(api.get_window_process(handle) or 0)
        name = _basename(api.get_process_name(pid) or "")
        title = api.get_window_title(handle) or ""
        return ForegroundWindow(handle=int(handle), pid=pid, name=name, title=title)

    def _safe_window(self, handle: int) -> ForegroundWindow | None:
        if not handle:
            return None
        api = self._require_api()
        try:
            if not api.is_window(handle):
                return None
            return self._read_window(api, handle)
        except (OSError, AttributeError, ValueError, KeyError, LookupError):
            return None

    def _same_window(self, candidate: int, target: int) -> bool:
        if not candidate or not target:
            return False
        if int(candidate) == int(target):
            return True
        api = self._require_api()
        try:
            candidate_root = _as_handle(api.get_window_root(int(candidate))) or int(candidate)
            target_root = _as_handle(api.get_window_root(int(target))) or int(target)
        except (OSError, AttributeError):
            return False
        return candidate_root == target_root

    # -- snapshot / target verification ----------------------------------

    def _top_non_own_window(self) -> ForegroundWindow | None:
        """Best-effort fallback when the Reskydive bar is foreground: pick the
        topmost visible, non-minimized, named window that is not ours."""
        api = self._require_api()
        enumerate_windows = getattr(api, "enumerate_top_windows", None)
        if not callable(enumerate_windows):
            return None
        try:
            handles = enumerate_windows()
        except (OSError, AttributeError, ctypes.ArgumentError):
            return None
        for raw_handle in handles:
            handle = _as_handle(raw_handle)
            if not handle or not api.is_window(handle):
                continue
            try:
                if not api.is_window_visible(handle) or api.is_minimized(handle):
                    continue
            except (OSError, AttributeError, ctypes.ArgumentError):
                continue
            window = self._read_window(api, handle)
            if not window.title.strip() or self._is_own(window):
                continue
            return window
        return None

    def capture_target_with_fallback(self) -> InputSnapshot:
        """Capture the foreground target; if the Reskydive bar itself is in
        front, fall back to the topmost non-own window in Z-order."""
        try:
            return self.capture_target()
        except OwnWindowError as exc:
            window = self._top_non_own_window()
            if window is None:
                raise
            api = self._require_api()
            tick, cursor = self._read_input_state()

            def optional(read: Callable[[], Any]) -> Any:
                try:
                    return read()
                except (OSError, AttributeError, ValueError, ctypes.ArgumentError):
                    return None

            monitor = optional(lambda: api.get_monitor_rect(window.handle))
            virtual = optional(api.get_virtual_screen_rect)
            return InputSnapshot(
                window=window,
                cursor=cursor,
                input_tick=tick,
                monitor_rect=monitor if isinstance(monitor, Rect) else None,
                virtual_screen_rect=virtual if isinstance(virtual, Rect) else None,
                target_integrity=self._read_integrity(window.pid),
                current_integrity=self._current_integrity_level(),
                captured_at=self._clock(),
                raw={"fallback_from": exc.reason},
            )

    def capture_target(self) -> InputSnapshot:
        """捕获当前前台窗口快照（必须在审批卡/自身窗口进入前台之前调用）。

        当前前台为 Reskydive 自身窗口（按进程名或 PID 判定）时抛出 OwnWindowError，
        绝不把自身窗口当成用户目标。窗口标题会保存在快照中，但不会出现在错误消息里。
        """

        api = self._require_api()
        handle = _as_handle(api.get_foreground_window())
        if not handle or not api.is_window(handle):
            raise TargetChanged(
                "当前没有有效的前台窗口，无法捕获输入目标；请让用户先聚焦目标应用。"
                " (No valid foreground window is available to capture.)",
                reason="no_foreground_window",
            )
        window = self._read_window(api, handle)
        if self._is_own(window):
            raise OwnWindowError(
                f"当前前台窗口属于 Reskydive 自身：{_window_label(window)}。"
                "不能把它当作桌面输入目标；请在审批卡显示前捕获目标，或让用户先聚焦目标应用。"
                " (Refusing to target Reskydive's own window.)",
                window=window,
            )
        tick, cursor = self._read_input_state()

        def optional(read: Callable[[], Any]) -> Any:
            try:
                return read()
            except (OSError, AttributeError, ValueError):
                return None

        monitor = optional(lambda: api.get_monitor_rect(handle))
        virtual = optional(api.get_virtual_screen_rect)
        target_integrity = self._read_integrity(window.pid)
        current_integrity = self._current_integrity_level()
        return InputSnapshot(
            window=window,
            cursor=cursor,
            input_tick=tick,
            monitor_rect=monitor if isinstance(monitor, Rect) else None,
            virtual_screen_rect=virtual if isinstance(virtual, Rect) else None,
            target_integrity=target_integrity,
            current_integrity=current_integrity,
            captured_at=self._clock(),
        )

    def _assert_foreground(self, snapshot: InputSnapshot, *, action: Any, reason: str) -> None:
        api = self._require_api()
        current = _as_handle(api.get_foreground_window())
        if self._same_window(current, snapshot.window.handle):
            return
        actual = self._safe_window(current)
        raise TargetChanged(
            f"前台窗口已不是审批通过的目标窗口：期望 {_window_label(snapshot.window)}，"
            f"实际 {_window_label(actual)}。已取消该批次剩余动作；请重新发起操作。 "
            "(Target changed: the foreground window is no longer the approved target.)",
            reason=reason,
            expected=snapshot.window,
            actual=actual,
            action=action,
        )

    def _assert_snapshot_current(self, snapshot: InputSnapshot, *, require_foreground: bool) -> None:
        api = self._require_api()
        target = snapshot.window
        if self._is_own(target):
            raise OwnWindowError(
                f"目标快照指向 Reskydive 自身窗口：{_window_label(target)}。 不能把自身窗口作为桌面输入目标。",
                window=target,
            )
        if not target.handle or not api.is_window(target.handle):
            raise TargetChanged(
                f"目标窗口已关闭或不再存在：{_window_label(target)}。请重新捕获目标。 "
                "(The target window no longer exists.)",
                reason="target_gone",
                expected=target,
            )
        actual_pid = int(api.get_window_process(target.handle) or 0)
        actual_name = _basename(api.get_process_name(actual_pid) or "")
        if actual_pid == 0 or (target.pid and actual_pid != target.pid):
            raise TargetChanged(
                f"目标窗口的进程身份已经变化：期望 {_window_label(target)}，"
                f"实际 pid={actual_pid}。目标可能已被关闭或窗口句柄被复用，已拒绝执行。 "
                "(Target identity changed.)",
                reason="target_identity_changed",
                expected=target,
            )
        if target.name and actual_name and _process_key(target.name) != _process_key(actual_name):
            actual = ForegroundWindow(handle=target.handle, pid=actual_pid, name=actual_name, title="")
            raise TargetChanged(
                f"目标窗口的进程可执行名已经变化：期望 {_window_label(target)}，"
                f"实际 {_window_label(actual)}。目标可能已被替换，已拒绝执行。 "
                "(Target identity changed.)",
                reason="target_identity_changed",
                expected=target,
                actual=actual,
            )
        actual_title = api.get_window_title(target.handle) or ""
        if actual_title != target.title:
            actual = ForegroundWindow(handle=target.handle, pid=actual_pid, name=actual_name, title=actual_title)
            raise TargetChanged(
                f"目标窗口的标题在审批期间发生了变化：{_window_label(target)}。"
                "用户可能在同一窗口内切换了文档、标签页或目标内容；已拒绝执行，请重新发起操作。 "
                "(Target window title changed before execution; the target content may have changed.)",
                reason="target_title_changed",
                expected=target,
                actual=actual,
            )
        if require_foreground:
            self._assert_foreground(snapshot, action=None, reason="foreground_changed")

    def verify_target(self, snapshot: InputSnapshot, *, require_foreground: bool = True) -> None:
        """复核快照目标是否仍存在、仍属于同一进程；默认还要求它仍在前台。

        审批前若审批卡会改变前台，应调用 ``require_foreground=False`` 只检查目标身份；
        审批通过后 ``begin_batch`` 会恢复焦点并强制要求前台为目标。
        """

        self._require_api()
        if not isinstance(snapshot, InputSnapshot):
            raise TypeError("snapshot 必须是 InputSnapshot（请先调用 capture_target()）。")
        self._assert_snapshot_current(snapshot, require_foreground=require_foreground)

    # -- input baseline / takeover detection -----------------------------

    def _detect_user_activity(self) -> str | None:
        if self._baseline is None:
            return None
        api = self._require_api()
        try:
            cursor = api.get_cursor_pos()
            tick = int(api.get_last_input_tick())
        except (OSError, ValueError, TypeError) as exc:
            raise InputGuardError(f"无法读取系统输入状态（鼠标/最后输入时间）：{exc}") from exc
        if cursor != self._baseline.cursor:
            return "cursor_moved"
        if tick != self._baseline.input_tick:
            return "input_tick"
        return None

    def is_user_active(self) -> bool:
        """只读判断：自最近一次基线以来是否检测到用户输入（不改变批次或基线）。

        - 非 Windows 且无测试后端：返回 False。
        - 后端读取失败：保守返回 True（无法确认用户空闲）。
        - 尚无基线时会先建立被动基线并返回 False。
        """

        if self._api is None:
            return False
        if self._baseline is None:
            try:
                self._prime_baseline()
            except (InputGuardError, OSError, AttributeError, TypeError, ValueError):
                return True
            return False
        try:
            return self._detect_user_activity() is not None
        except InputGuardError:
            return True

    def _deactivate_batch(self, *, user_took_over: bool, reason: str = "") -> None:
        self._batch_active = False
        if user_took_over:
            self._taken_over = True
            self._takeover_reason = reason

    def _user_took_over(self, reason: str, action: Any, message: str) -> NoReturn:
        self._deactivate_batch(user_took_over=True, reason=reason)
        raise UserTookOver(message, reason=reason, action=action)

    def _stabilize_baseline(
        self,
        *,
        handle: int,
        action: Any,
        cursor_may_move: bool,
        expected_cursor: Point | None = None,
    ) -> InputBaseline:
        """等待输入稳定并创建新基线。

        每个窗口内先读一次、等待 settle_seconds、再读一次；只有 tick 与光标都不变才算
        稳定。键盘动作额外要求光标与上一个基线一致，借此发现用户在打字动作期间移动
        鼠标（我们的键盘注入不会移动光标）。本模块的 SendInput 会推进 tick，因此动作
        后必须等待稳定再重置基线；持续变化（用户一直操作）则按接管处理。
        """

        for _ in range(self._stable_attempts):
            tick_before, cursor_before = self._read_input_state()
            if not cursor_may_move and expected_cursor is not None and cursor_before != expected_cursor:
                self._user_took_over("cursor_moved", action, _TAKEOVER_CURSOR_MESSAGE)
            self._sleep(self._settle_seconds)
            tick_after, cursor_after = self._read_input_state()
            if not cursor_may_move and expected_cursor is not None and cursor_after != expected_cursor:
                self._user_took_over("cursor_moved", action, _TAKEOVER_CURSOR_MESSAGE)
            if tick_after == tick_before and cursor_after == cursor_before:
                return InputBaseline(input_tick=tick_after, cursor=cursor_after, foreground_handle=handle)
        self._user_took_over("input_unstable", action, _TAKEOVER_UNSTABLE_MESSAGE)

    # -- focus restoration ------------------------------------------------

    def _restore_focus(self, snapshot: InputSnapshot) -> None:
        api = self._require_api()
        target = snapshot.window.handle
        if not api.is_window(target):
            raise TargetChanged(
                f"目标窗口在恢复焦点前已关闭或消失：{_window_label(snapshot.window)}。",
                reason="target_gone",
                expected=snapshot.window,
            )

        for attempt in range(self._restore_attempts):
            current = _as_handle(api.get_foreground_window())
            if self._same_window(current, target):
                return

            current_window = self._safe_window(current) if current else None
            if current_window is None or not self._is_own(current_window):
                raise TargetChanged(
                    "审批通过后，前台窗口已不是目标窗口，也不是 Reskydive 的审批/自身窗口："
                    f"期望 {_window_label(snapshot.window)}，当前前台 {_window_label(current_window)}。"
                    "用户可能已切换到其他应用；本模块不会强行抢占焦点，也不会发送任何输入，请重新发起操作。 "
                    "(Target changed: the user switched to another application before focus was restored; "
                    "refusing to steal focus.)",
                    reason="foreground_changed",
                    expected=snapshot.window,
                    actual=current_window,
                )

            try:
                minimized = bool(api.is_minimized(target))
                visible = bool(api.is_window_visible(target))
            except (OSError, AttributeError):
                minimized, visible = False, True
            if minimized or not visible:
                command = _SW_RESTORE if minimized else _SW_SHOW
                try:
                    api.show_window(target, command)
                except (OSError, AttributeError, ctypes.ArgumentError, RuntimeError):
                    pass

            attached: list[int] = []
            me_thread = 0
            try:
                try:
                    me_thread = int(api.current_thread_id() or 0)
                except (OSError, AttributeError, ctypes.ArgumentError):
                    me_thread = 0
                if me_thread:
                    foreground_thread = 0
                    target_thread = 0
                    try:
                        foreground_thread = int(api.window_thread_id(current) or 0) if current else 0
                    except (OSError, AttributeError, ctypes.ArgumentError):
                        foreground_thread = 0
                    try:
                        target_thread = int(api.window_thread_id(target) or 0)
                    except (OSError, AttributeError, ctypes.ArgumentError):
                        target_thread = 0
                    for other_thread in (foreground_thread, target_thread):
                        if not other_thread or other_thread == me_thread or other_thread in attached:
                            continue
                        try:
                            if api.attach_thread_input(me_thread, other_thread, True):
                                attached.append(other_thread)
                        except (OSError, AttributeError, ctypes.ArgumentError, RuntimeError):
                            pass
                try:
                    api.bring_window_to_top(target)
                except (OSError, AttributeError, ctypes.ArgumentError, RuntimeError):
                    pass
                try:
                    api.set_foreground_window(target)
                except (OSError, AttributeError, ctypes.ArgumentError, RuntimeError):
                    pass
            finally:
                for other_thread in reversed(attached):
                    try:
                        api.attach_thread_input(me_thread, other_thread, False)
                    except (OSError, AttributeError, ctypes.ArgumentError, RuntimeError):
                        pass

            if self._same_window(_as_handle(api.get_foreground_window()), target):
                return
            if attempt + 1 < self._restore_attempts:
                self._sleep(self._restore_delay)

        actual = self._safe_window(_as_handle(api.get_foreground_window()))
        raise TargetChanged(
            f"无法恢复目标窗口焦点：期望 {_window_label(snapshot.window)}，"
            f"当前前台窗口为 {_window_label(actual)}。SetForegroundWindow 被系统拒绝、"
            "目标已最小化/隐藏或被其他窗口占用。已取消该批次动作；不会发送任何输入。 "
            "(Target changed: focus could not be restored to the approved target.)",
            reason="focus_restore_failed",
            expected=snapshot.window,
            actual=actual,
        )

    # -- batch lifecycle ---------------------------------------------------

    def reset(self) -> None:
        """取消当前批次/接管状态并重新建立被动输入基线（不影响目标窗口）。"""

        self._batch_active = False
        self._taken_over = False
        self._takeover_reason = ""
        self._active_snapshot = None
        self._actions = ()
        self._action_index = 0
        self._baseline = None
        if self._api is not None:
            try:
                self._prime_baseline()
            except (InputGuardError, OSError, AttributeError, TypeError, ValueError):
                self._baseline = None

    def begin_batch(self, snapshot: InputSnapshot, actions: Iterable[Any] | None = None) -> None:
        """审批通过后开始一个动作批次。

        依次执行：复核目标身份 → 检查目标/当前完整性与 UIPI → 恢复并验证焦点 →
        等待输入稳定并建立基线。任何一步失败都会取消批次并抛出对应错误，之后不会
        允许 before_action/after_action 继续执行。失败时不会进行焦点恢复之后的动作。
        """

        self._require_api()
        if not isinstance(snapshot, InputSnapshot):
            raise TypeError("snapshot 必须是 InputSnapshot（请先调用 capture_target()）。")
        if self._batch_active:
            raise InputGuardError("当前已有进行中的动作批次；请先调用 end_batch() 或 reset()。")
        self._taken_over = False
        self._takeover_reason = ""
        self._active_snapshot = snapshot
        self._actions = tuple(actions) if actions is not None else ()
        self._action_index = 0
        self._batch_active = False
        try:
            self._assert_snapshot_current(snapshot, require_foreground=False)
            self._check_integrity(snapshot)
            self._restore_focus(snapshot)
            self._assert_foreground(snapshot, action=None, reason="focus_restore_failed")
            baseline = self._stabilize_baseline(
                handle=snapshot.window.handle,
                action=None,
                cursor_may_move=True,
                expected_cursor=None,
            )
        except Exception:
            self._active_snapshot = None
            self._actions = ()
            self._action_index = 0
            self._batch_active = False
            self._taken_over = False
            self._takeover_reason = ""
            raise
        self._baseline = baseline
        self._batch_active = True

    def _check_integrity(self, snapshot: InputSnapshot) -> None:
        target_level = self._read_integrity(snapshot.window.pid)
        if target_level is None:
            target_level = snapshot.target_integrity
        current_level = self._current_integrity_level()
        if current_level is None:
            current_level = snapshot.current_integrity
        if target_level is not None and current_level is not None and target_level > current_level:
            raise IntegrityBlocked(
                f"目标进程完整性级别更高（目标 0x{target_level:X} > 当前 0x{current_level:X}），"
                "Windows UIPI 会阻止向该窗口注入输入；本模块不会自动提权，已取消该批次动作。 "
                "(Integrity blocked: the target runs at a higher integrity level than this process;"
                " UIPI would silently block input. Refusing without elevation.)",
                target_integrity=target_level,
                current_integrity=current_level,
            )

    def end_batch(self) -> None:
        """结束批次（可重复调用）。不会清除最近一次稳定的被动输入基线。"""

        self._batch_active = False
        self._taken_over = False
        self._takeover_reason = ""
        self._active_snapshot = None
        self._actions = ()
        self._action_index = 0

    # -- per-action checks -------------------------------------------------

    def _check_action_target(self, snapshot: InputSnapshot, action: Any, *, frame: Any | None = None) -> None:
        api = self._require_api()
        current = _as_handle(api.get_foreground_window())
        if self._same_window(current, snapshot.window.handle):
            return

        kind = action_kind(action)
        if kind == "pointer":
            points = pointer_points(action, frame=frame)
            all_on_target = bool(points)
            for x, y in points:
                try:
                    point_window = _as_handle(api.window_from_point(x, y))
                except (OSError, AttributeError, ctypes.ArgumentError, ValueError):
                    point_window = 0
                if not point_window or not self._same_window(point_window, snapshot.window.handle):
                    all_on_target = False
                    break
            if all_on_target:
                return
            actual = self._safe_window(current)
            raise TargetChanged(
                "前台窗口已不是目标窗口，且指针动作的目标坐标并非全部落在审批时的目标窗口内。"
                f"期望 {_window_label(snapshot.window)}，当前前台 {_window_label(actual)}。"
                "已取消该批次剩余动作；请重新发起操作。 "
                "(Target changed: pointer action coordinates are no longer over the approved target.)",
                reason="pointer_target_lost",
                expected=snapshot.window,
                actual=actual,
                action=action,
            )
        self._assert_foreground(snapshot, action=action, reason="foreground_changed")

    def before_action(self, action: Any = None, *, frame: Any | None = None) -> None:
        """在发送下一个动作之前调用：复核目标，并检测自基线以来的用户输入。

        键盘/未知动作要求前台就是目标窗口；指针动作还允许前台在其他窗口但动作的**所有**
        坐标点经 ``WindowFromPoint`` 得到的窗口（或根窗口）都属于目标。``frame`` 仅用于
        把截图坐标（Reskydive 当前 UI 执行器的 ``ParsedAction.args`` 坐标单位）映射为屏幕
        坐标，需提供 ``to_screen(x, y)``；不传则把坐标当作屏幕像素。检测到用户接管或目标
        变化都会取消批次并抛错。
        """

        self._require_api()
        if self._taken_over:
            self._deactivate_batch(user_took_over=True, reason=self._takeover_reason or "user_input")
            raise UserTookOver(
                _TAKEOVER_ALREADY_MESSAGE,
                reason=self._takeover_reason or "user_input",
                action=action,
            )
        if not self._batch_active or self._active_snapshot is None:
            raise InputGuardError("没有进行中的动作批次；请先调用 begin_batch(snapshot, actions)。")
        if self._actions and self._action_index >= len(self._actions):
            raise InputGuardError(
                "before_action 的调用次数超过了 begin_batch 注册的动作数量；该批次已完成，请重新 begin_batch。"
            )

        snapshot = self._active_snapshot
        try:
            self._check_action_target(snapshot, action, frame=frame)
        except InputGuardError:
            self._deactivate_batch(user_took_over=False)
            raise

        activity = self._detect_user_activity()
        if activity == "cursor_moved":
            self._user_took_over("cursor_moved", action, _TAKEOVER_CURSOR_MESSAGE)
        if activity == "input_tick":
            self._user_took_over("input_tick", action, _TAKEOVER_TICK_MESSAGE)

    def after_action(self, action: Any = None) -> None:
        """动作发送之后调用：等待输入稳定并重置基线。

        本模块自己的 SendInput 也会推进 GetLastInputInfo，因此不能简单地把 tick 变化当成
        用户输入；这里等待一个稳定窗口再接受新基线。键盘动作额外要求光标未动；如果在
        打字期间用户移动鼠标，会抛出 UserTookOver。持续不稳定的输入同样按接管处理。
        """

        self._require_api()
        if self._taken_over:
            self._deactivate_batch(user_took_over=True, reason=self._takeover_reason or "user_input")
            raise UserTookOver(
                _TAKEOVER_ALREADY_MESSAGE,
                reason=self._takeover_reason or "user_input",
                action=action,
            )
        if not self._batch_active or self._active_snapshot is None:
            raise InputGuardError("没有进行中的动作批次；请先调用 begin_batch(snapshot, actions)。")
        if self._actions and self._action_index >= len(self._actions):
            raise InputGuardError(
                "after_action 的调用次数超过了 begin_batch 注册的动作数量；该批次已完成，请重新 begin_batch。"
            )

        kind = action_kind(action)
        expected_cursor = self._baseline.cursor if self._baseline is not None else None
        baseline = self._stabilize_baseline(
            handle=self._active_snapshot.window.handle,
            action=action,
            cursor_may_move=kind != "keyboard",
            expected_cursor=expected_cursor,
        )
        self._baseline = baseline
        self._action_index += 1


__all__ = [
    "ForegroundWindow",
    "InputBaseline",
    "InputGuard",
    "InputGuardError",
    "InputSnapshot",
    "IntegrityBlocked",
    "MockWin32Api",
    "OwnWindowError",
    "Point",
    "Rect",
    "TargetChanged",
    "UnsupportedPlatformError",
    "UserTookOver",
    "Win32Api",
    "Win32ApiBackend",
    "action_kind",
    "default_own_process_names",
    "pointer_points",
]
