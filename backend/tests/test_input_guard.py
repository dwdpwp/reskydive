"""InputGuard 单元测试：全部使用注入的 MockWin32Api，不触碰真实前台窗口或真实键鼠。"""

from __future__ import annotations

import os
import sys
from dataclasses import dataclass, field
from typing import Any

import pytest

from app import input_guard as input_guard_module
from app.input_guard import (
    ForegroundWindow,
    InputGuard,
    InputGuardError,
    InputSnapshot,
    IntegrityBlocked,
    MockWin32Api,
    OwnWindowError,
    Point,
    Rect,
    TargetChanged,
    UnsupportedPlatformError,
    UserTookOver,
    Win32ApiBackend,
    action_kind,
    pointer_points,
)


@dataclass
class ParsedAction:
    """与 app.actions.ParsedAction 形状一致的测试替身。"""

    verb: str
    args: dict[str, Any] = field(default_factory=dict)


def _make_api() -> MockWin32Api:
    api = MockWin32Api(cursor=Point(100, 100), input_tick=10)
    api.add_window(
        0x100,
        400,
        "notepad.exe",
        "Secret Draft - Notepad",
        rect=Rect(100, 100, 800, 600),
        monitor=Rect(0, 0, 1920, 1080),
    )
    api.add_window(0x200, 500, "electron.exe", "Reskydive Approval Card for alice")
    api.add_window(0x300, 600, "explorer.exe", "Explorer")
    api.foreground = 0x100
    return api


def _setup() -> tuple[MockWin32Api, InputGuard]:
    api = _make_api()
    guard = InputGuard(api, sleep_fn=lambda _: None)
    return api, guard


# ---------------------------------------------------------------------------
# 快照与自身窗口识别
# ---------------------------------------------------------------------------


def test_capture_target_records_window_cursor_tick_and_desktop() -> None:
    api, guard = _setup()

    snap = guard.capture_target()

    assert snap.window == ForegroundWindow(0x100, 400, "notepad.exe", "Secret Draft - Notepad")
    assert snap.window.hwnd == 0x100
    assert snap.window.process_name == "notepad.exe"
    assert snap.foreground == snap.window
    assert snap.hwnd == 0x100
    assert snap.pid == 400
    assert snap.process_name == "notepad.exe"
    assert snap.title == "Secret Draft - Notepad"
    assert snap.cursor == Point(100, 100)
    assert snap.input_tick == 10
    assert snap.monitor_rect == Rect(0, 0, 1920, 1080)
    assert snap.virtual_screen_rect == Rect(0, 0, 1920, 1080)
    assert snap.target_integrity == 0x2000
    assert snap.current_integrity == 0x2000
    assert snap.raw == {}
    assert guard.is_supported is True
    assert guard.current_integrity == 0x2000


def test_capture_target_without_foreground_window_raises_readable_error() -> None:
    api = MockWin32Api()
    guard = InputGuard(api, sleep_fn=lambda _: None)

    with pytest.raises(TargetChanged, match="没有有效的前台窗口") as info:
        guard.capture_target()

    assert info.value.reason == "no_foreground_window"
    assert guard.is_supported is True


@pytest.mark.parametrize(
    "name",
    [
        "Reskydive.exe",
        "electron.exe",
        "reskydive-brain.exe",
        r"C:\Program Files\Reskydive\Reskydive.EXE",
        "RESKYDIVE.EXE",
    ],
)
def test_capture_target_ignores_own_windows(name: str) -> None:
    api = MockWin32Api()
    own_window = api.add_window(0x10, 800, name, title="Approval Card for alice@example.com")
    api.foreground = 0x10
    guard = InputGuard(api, sleep_fn=lambda _: None)

    with pytest.raises(OwnWindowError, match="自身") as info:
        guard.capture_target()

    caught = info.value.window
    assert caught is not None
    assert (caught.handle, caught.pid, caught.title) == (own_window.handle, own_window.pid, own_window.title)
    assert caught.name.endswith(".exe") or caught.name.endswith(".EXE")
    assert "alice@example.com" not in str(info.value)


def test_capture_target_ignores_current_process_pid_even_with_foreign_name() -> None:
    api = MockWin32Api()
    api.add_window(0x10, os.getpid(), "notepad.exe", "Draft")
    api.foreground = 0x10
    guard = InputGuard(api, sleep_fn=lambda _: None)

    with pytest.raises(OwnWindowError, match="自身"):
        guard.capture_target()


def test_own_process_configuration_and_predicate() -> None:
    api = MockWin32Api()
    api.add_window(0x10, 900, "mytool.exe", "My Document")
    api.foreground = 0x10

    by_name = InputGuard(api, sleep_fn=lambda _: None, own_process_names=["MyTool.exe"])
    with pytest.raises(OwnWindowError, match="自身"):
        by_name.capture_target()

    by_pid = InputGuard(api, sleep_fn=lambda _: None, own_process_names=[], own_pids=[900])
    with pytest.raises(OwnWindowError, match="自身"):
        by_pid.capture_target()

    by_predicate = InputGuard(
        api,
        sleep_fn=lambda _: None,
        own_process_names=[],
        own_pids=[],
        own_process_predicate=lambda window: window.pid == 900,
    )
    with pytest.raises(OwnWindowError, match="自身"):
        by_predicate.capture_target()

    def broken_predicate(_window: ForegroundWindow) -> bool:
        raise RuntimeError("cannot classify")

    broken = InputGuard(
        api,
        sleep_fn=lambda _: None,
        own_process_names=[],
        own_pids=[],
        own_process_predicate=broken_predicate,
    )
    with pytest.raises(OwnWindowError, match="判定函数执行失败") as info:
        broken.capture_target()
    assert "RuntimeError" in str(info.value)
    assert "My Document" not in str(info.value)


# ---------------------------------------------------------------------------
# 审批前目标变化检测
# ---------------------------------------------------------------------------


def test_verify_target_detects_authorization_card_focus_switch_and_target_loss() -> None:
    api, guard = _setup()
    snap = guard.capture_target()

    guard.verify_target(snap)
    guard.verify_target(snap, require_foreground=False)

    api.set_foreground(0x200)
    with pytest.raises(TargetChanged, match="前台窗口") as switched:
        guard.verify_target(snap)
    assert switched.value.reason == "foreground_changed"
    assert switched.value.expected == snap.window
    assert switched.value.actual is not None and switched.value.actual.handle == 0x200
    assert "Reskydive Approval Card for alice" not in str(switched.value)

    # 审批卡抢走焦点时应使用 require_foreground=False 只复核目标身份。
    guard.verify_target(snap, require_foreground=False)

    api.remove_window(0x100)
    with pytest.raises(TargetChanged, match="已关闭") as gone:
        guard.verify_target(snap, require_foreground=False)
    assert gone.value.reason == "target_gone"


def test_verify_target_detects_title_change_before_approval() -> None:
    api, guard = _setup()
    snap = guard.capture_target()
    api.add_window(
        0x100,
        400,
        "notepad.exe",
        "Another Document - Notepad",
        rect=Rect(100, 100, 800, 600),
        monitor=Rect(0, 0, 1920, 1080),
    )

    with pytest.raises(TargetChanged, match="标题") as info:
        guard.verify_target(snap, require_foreground=False)

    assert info.value.reason == "target_title_changed"
    assert info.value.actual is not None
    assert "Another Document" not in str(info.value)


# ---------------------------------------------------------------------------
# begin_batch：焦点恢复、身份复核、完整性检查
# ---------------------------------------------------------------------------


def test_begin_batch_restores_focus_from_approval_card() -> None:
    api, guard = _setup()
    snap = guard.capture_target()
    api.set_foreground(0x200)  # 审批卡/自身窗口占据前台
    action = ParsedAction("click", {"x": 200, "y": 200})

    guard.begin_batch(snap, [action])

    assert api.foreground == 0x100
    assert api.set_foreground_calls == [0x100]
    assert api.bring_to_top_calls == [0x100]
    assert api.show_window_calls == []
    assert api.attach_calls == [(1, 1512, True), (1, 1256, True), (1, 1256, False), (1, 1512, False)]
    assert guard.in_batch is True
    assert guard.active_snapshot == snap
    assert guard.remaining_actions == 1

    guard.before_action(action)
    api.advance_input_tick(2)  # 模拟本模块自己的 SendInput 推进输入 tick
    api.move_cursor(220, 200)
    guard.after_action(action)

    assert guard.is_user_active() is False
    assert guard.remaining_actions == 0
    with pytest.raises(InputGuardError, match="超过了"):
        guard.before_action(action)
    guard.end_batch()
    assert guard.in_batch is False


def test_begin_batch_rejects_user_switching_to_other_app_before_start() -> None:
    api, guard = _setup()
    snap = guard.capture_target()
    api.add_window(0x300, 700, "chrome.exe", "Other App")
    api.set_foreground(0x300)
    action = ParsedAction("click", {"x": 200, "y": 200})

    with pytest.raises(TargetChanged, match="已不是目标窗口") as info:
        guard.begin_batch(snap, [action])

    assert info.value.reason == "foreground_changed"
    assert info.value.actual is not None and info.value.actual.handle == 0x300
    assert api.foreground == 0x300
    assert api.set_foreground_calls == []
    assert api.bring_to_top_calls == []
    assert guard.in_batch is False


def test_begin_batch_already_foreground_skips_focus_writes() -> None:
    api, guard = _setup()
    snap = guard.capture_target()

    guard.begin_batch(snap)

    assert api.foreground == 0x100
    assert api.set_foreground_calls == []
    assert api.bring_to_top_calls == []
    assert api.show_window_calls == []
    assert api.attach_calls == []
    guard.end_batch()


def test_begin_batch_restores_minimized_target_with_show_window() -> None:
    api = MockWin32Api(cursor=Point(100, 100), input_tick=10)
    api.add_window(
        0x100,
        400,
        "notepad.exe",
        "Secret Draft - Notepad",
        rect=Rect(100, 100, 800, 600),
        visible=False,
        minimized=True,
    )
    api.add_window(0x200, 500, "electron.exe", "Reskydive Approval")
    api.foreground = 0x100
    guard = InputGuard(api, sleep_fn=lambda _: None)
    snap = guard.capture_target()
    api.set_foreground(0x200)

    guard.begin_batch(snap)

    assert api.show_window_calls == [(0x100, 9)]
    assert api.foreground == 0x100
    assert api.is_window_visible(0x100) is True
    assert api.is_minimized(0x100) is False
    guard.end_batch()


def test_begin_batch_focus_restore_failure_raises_target_changed() -> None:
    api, guard = _setup()
    snap = guard.capture_target()
    api.set_foreground(0x200)
    api.refuse_foreground = True
    guard2 = InputGuard(api, sleep_fn=lambda _: None, restore_attempts=2, restore_delay=0.0)

    with pytest.raises(TargetChanged, match="无法恢复目标窗口焦点") as info:
        guard2.begin_batch(snap)

    assert info.value.reason == "focus_restore_failed"
    assert info.value.expected == snap.window
    assert info.value.actual is not None and info.value.actual.handle == 0x200
    assert "Secret Draft" not in str(info.value)
    assert "不会发送任何输入" in str(info.value)
    assert api.set_foreground_calls == [0x100, 0x100]
    assert guard2.in_batch is False
    with pytest.raises(InputGuardError) as after_failure:
        guard2.before_action(ParsedAction("click", {"x": 200, "y": 200}))
    assert type(after_failure.value) is InputGuardError


def test_begin_batch_detects_closed_target() -> None:
    api, guard = _setup()
    snap = guard.capture_target()
    api.remove_window(0x100)

    with pytest.raises(TargetChanged, match="已关闭") as info:
        guard.begin_batch(snap)

    assert info.value.reason == "target_gone"
    assert guard.in_batch is False
    assert api.set_foreground_calls == []


def test_begin_batch_detects_replaced_window_handle() -> None:
    api, guard = _setup()
    snap = guard.capture_target()
    api.remove_window(0x100)
    api.add_window(0x100, 700, "explorer.exe", "Desktop", rect=Rect(0, 0, 100, 100))
    api.foreground = 0x100

    with pytest.raises(TargetChanged, match="进程身份") as info:
        guard.begin_batch(snap)

    assert info.value.reason == "target_identity_changed"
    assert info.value.expected.pid == 400
    assert api.set_foreground_calls == []
    assert guard.in_batch is False


def test_begin_batch_rejects_own_window_snapshot() -> None:
    api, guard = _setup()
    own_snap = InputSnapshot(
        window=ForegroundWindow(0x200, 500, "electron.exe", "Reskydive Approval"),
        cursor=Point(100, 100),
        input_tick=10,
    )

    with pytest.raises(OwnWindowError, match="自身窗口") as info:
        guard.begin_batch(own_snap)

    assert info.value.window is not None and info.value.window.handle == 0x200
    assert api.foreground == 0x100
    assert api.set_foreground_calls == []
    assert guard.in_batch is False


def test_begin_batch_rejects_nested_begin() -> None:
    api, guard = _setup()
    snap = guard.capture_target()
    guard.begin_batch(snap)

    with pytest.raises(InputGuardError, match="已有进行中的动作批次"):
        guard.begin_batch(snap)
    guard.end_batch()


def test_begin_batch_blocks_higher_integrity_target_without_restore() -> None:
    api, guard = _setup()
    api.set_integrity(os.getpid(), 0x2000)
    api.set_integrity(400, 0x3000)
    snap = guard.capture_target()

    assert snap.target_integrity == 0x3000
    assert snap.current_integrity == 0x2000
    assert guard.current_integrity == 0x2000
    api.set_foreground(0x200)  # 审批卡仍在给用户看

    with pytest.raises(IntegrityBlocked, match="UIPI") as info:
        guard.begin_batch(snap, [])

    assert info.value.target_integrity == 0x3000
    assert info.value.current_integrity == 0x2000
    assert "不会自动提权" in str(info.value)
    assert api.foreground == 0x200  # 没有尝试激活管理员窗口
    assert api.set_foreground_calls == []
    assert api.show_window_calls == []
    assert api.attach_calls == []
    assert guard.in_batch is False


def test_current_integrity_level_is_cached() -> None:
    api, guard = _setup()
    api.set_integrity(os.getpid(), 0x2000)
    snap = guard.capture_target()
    assert snap.current_integrity == 0x2000

    api.set_integrity(os.getpid(), 0x1000)
    assert guard.current_integrity == 0x2000
    assert guard.capture_target().current_integrity == 0x2000


# ---------------------------------------------------------------------------
# before_action：前台校验、指针坐标校验、用户接管
# ---------------------------------------------------------------------------


def test_before_action_keyboard_requires_target_foreground() -> None:
    api, guard = _setup()
    snap = guard.capture_target()
    action = ParsedAction("press", {"key": "enter"})
    guard.begin_batch(snap, [action])
    api.set_foreground(0x200)  # 用户把前台切到别的窗口

    with pytest.raises(TargetChanged, match="前台窗口") as info:
        guard.before_action(action)

    assert info.value.reason == "foreground_changed"
    assert info.value.action is action
    assert info.value.expected == snap.window
    assert info.value.actual is not None and info.value.actual.handle == 0x200
    assert "Secret Draft" not in str(info.value)
    assert guard.in_batch is False
    with pytest.raises(InputGuardError) as repeated:
        guard.before_action(action)
    assert type(repeated.value) is InputGuardError


def test_before_action_unknown_action_uses_strict_keyboard_rule() -> None:
    api, guard = _setup()
    snap = guard.capture_target()
    action = {"action": "solve-captcha"}
    guard.begin_batch(snap, [action])
    api.set_foreground(0x200)

    with pytest.raises(TargetChanged) as info:
        guard.before_action(action)
    assert info.value.reason == "foreground_changed"


def test_before_action_pointer_allows_other_foreground_when_point_stays_target() -> None:
    api, guard = _setup()
    snap = guard.capture_target()
    actions = [
        ParsedAction("click", {"x": 200, "y": 200}),
        ParsedAction("click", {"x": 210, "y": 200}),
    ]
    guard.begin_batch(snap, actions)
    assert api.foreground == 0x100
    api.set_foreground(0x200)

    guard.before_action(actions[0])
    assert api.window_from_point_calls == [(200, 200)]

    api.advance_input_tick(1)  # 本模块自己的点击输入
    api.move_cursor(205, 200)
    guard.after_action(actions[0])
    assert guard.is_user_active() is False

    guard.before_action(actions[1])
    guard.after_action(actions[1])
    assert guard.remaining_actions == 0
    guard.end_batch()


def test_before_action_pointer_accepts_child_window_whose_root_is_target() -> None:
    api, guard = _setup()
    snap = guard.capture_target()
    action = ParsedAction("click", {"x": 200, "y": 200})
    guard.begin_batch(snap, [action])
    api.set_foreground(0x200)
    api.set_window_at_point(200, 200, 0x150)
    api.set_root(0x150, 0x100)

    guard.before_action(action)

    assert api.window_from_point_calls == [(200, 200)]
    guard.end_batch()


def test_before_action_pointer_rejects_point_no_longer_on_target() -> None:
    api, guard = _setup()
    snap = guard.capture_target()
    action = ParsedAction("click", {"x": 1500, "y": 1000})
    guard.begin_batch(snap, [action])
    api.set_foreground(0x200)

    with pytest.raises(TargetChanged, match="指针动作的目标坐标") as info:
        guard.before_action(action)

    assert info.value.reason == "pointer_target_lost"
    assert info.value.action is action
    assert guard.in_batch is False


def test_before_action_pointer_maps_frame_coordinates_to_screen_for_point_check() -> None:
    api, guard = _setup()
    snap = guard.capture_target()
    action = ParsedAction("click", {"x": 50, "y": 50})
    guard.begin_batch(snap, [action])
    api.set_foreground(0x200)

    class _Frame:
        @staticmethod
        def to_screen(x: float, y: float) -> tuple[int, int]:
            return (int(x) * 4, int(y) * 4)

    guard.before_action(action, frame=_Frame())

    # ParsedAction 坐标是截图坐标；必须先用 frame.to_screen 映射到 (200, 200) 再校验。
    assert api.window_from_point_calls == [(200, 200)]
    guard.end_batch()


def test_before_action_pointer_requires_all_drag_points_on_target() -> None:
    api, guard = _setup()
    snap = guard.capture_target()
    action = ParsedAction("drag", {"x1": 200, "y1": 200, "x2": 1500, "y2": 1000})
    guard.begin_batch(snap, [action])
    api.set_foreground(0x200)

    with pytest.raises(TargetChanged, match="并非全部落在") as info:
        guard.before_action(action)

    assert info.value.reason == "pointer_target_lost"
    assert api.window_from_point_calls == [(200, 200), (1500, 1000)]
    assert guard.in_batch is False


def test_before_action_pointer_invalid_frame_fails_closed_and_ends_batch() -> None:
    api, guard = _setup()
    snap = guard.capture_target()
    action = ParsedAction("click", {"x": 50, "y": 50})
    guard.begin_batch(snap, [action])
    api.set_foreground(0x200)

    with pytest.raises(InputGuardError, match="to_screen"):
        guard.before_action(action, frame=object())

    assert guard.in_batch is False
    assert api.window_from_point_calls == []


def test_before_action_detects_user_cursor_movement_between_actions() -> None:
    api, guard = _setup()
    snap = guard.capture_target()
    actions = [
        ParsedAction("click", {"x": 200, "y": 200}),
        ParsedAction("click", {"x": 210, "y": 200}),
    ]
    guard.begin_batch(snap, actions)
    guard.before_action(actions[0])
    api.advance_input_tick(1)  # 本模块自己的点击
    guard.after_action(actions[0])
    assert guard.is_user_active() is False

    api.move_cursor(260, 300)  # 用户物理移动鼠标，tick 可能尚未变化
    with pytest.raises(UserTookOver, match="鼠标位置") as info:
        guard.before_action(actions[1])

    assert info.value.reason == "cursor_moved"
    assert info.value.action is actions[1]
    assert guard.in_batch is False
    assert guard.is_user_active() is True

    with pytest.raises(UserTookOver, match="已因用户接管") as again:
        guard.before_action(actions[1])
    assert again.value.reason == "cursor_moved"
    with pytest.raises(UserTookOver):
        guard.after_action(actions[1])
    guard.end_batch()


def test_before_action_detects_user_keyboard_input() -> None:
    api, guard = _setup()
    snap = guard.capture_target()
    actions = [
        ParsedAction("press", {"key": "enter"}),
        ParsedAction("press", {"key": "enter"}),
    ]
    guard.begin_batch(snap, actions)
    guard.before_action(actions[0])

    api.simulate_user_input(tick_delta=3)  # 用户按键，鼠标未动
    with pytest.raises(UserTookOver, match="GetLastInputInfo") as info:
        guard.before_action(actions[1])

    assert info.value.reason == "input_tick"
    assert info.value.action is actions[1]
    assert guard.in_batch is False


# ---------------------------------------------------------------------------
# after_action：重建基线、键盘光标检查、持续输入
# ---------------------------------------------------------------------------


def test_after_action_pointer_accepts_own_cursor_and_tick_as_new_baseline() -> None:
    api, guard = _setup()
    snap = guard.capture_target()
    action = ParsedAction("click", {"x": 200, "y": 200})
    guard.begin_batch(snap, [action])
    guard.before_action(action)

    api.advance_input_tick(2)  # 本模块自己的 SendInput
    api.move_cursor(210, 210)  # 本模块自己的点击移动了指针
    guard.after_action(action)

    assert guard.is_user_active() is False
    assert guard.remaining_actions == 0
    guard.end_batch()


def test_after_action_keyboard_detects_user_cursor_movement() -> None:
    api, guard = _setup()
    snap = guard.capture_target()
    action = ParsedAction("type", {"text": "hello"})
    guard.begin_batch(snap, [action])
    guard.before_action(action)
    api.move_cursor(261, 300)  # 用户在本模块打字期间移动鼠标

    with pytest.raises(UserTookOver, match="鼠标位置") as info:
        guard.after_action(action)

    assert info.value.reason == "cursor_moved"
    assert info.value.action is action
    assert guard.in_batch is False
    guard.end_batch()


def test_after_action_keyboard_accepts_own_tick_without_cursor_movement() -> None:
    api, guard = _setup()
    snap = guard.capture_target()
    action = ParsedAction("type", {"text": "hello"})
    guard.begin_batch(snap, [action])
    guard.before_action(action)
    api.advance_input_tick(2)  # 本模块自己的键盘 SendInput，不移动光标

    guard.after_action(action)

    assert guard.is_user_active() is False
    guard.end_batch()


def test_after_action_detects_continuous_input_as_takeover() -> None:
    api = _make_api()
    armed = [False]

    def sleep_fn(_seconds: float) -> None:
        if armed[0]:
            api.advance_input_tick(1)

    guard = InputGuard(api, sleep_fn=sleep_fn)
    snap = guard.capture_target()
    action = ParsedAction("click", {"x": 200, "y": 200})
    guard.begin_batch(snap, [action])
    guard.before_action(action)
    armed[0] = True  # 动作之后输入 tick 持续变化，无法稳定

    with pytest.raises(UserTookOver, match="持续变化") as info:
        guard.after_action(action)

    assert info.value.reason == "input_unstable"
    assert info.value.action is action
    assert guard.in_batch is False


# ---------------------------------------------------------------------------
# 只读 is_user_active / reset
# ---------------------------------------------------------------------------


def test_is_user_active_is_read_only_and_reset_rebaselines() -> None:
    api, guard = _setup()

    assert guard.is_user_active() is False
    api.simulate_user_input(tick_delta=1, cursor=Point(150, 150))
    assert guard.is_user_active() is True
    assert guard.is_user_active() is True  # 只读，不会悄悄清掉检测结果

    guard.reset()
    assert guard.is_user_active() is False
    api.move_cursor(160, 150)
    assert guard.is_user_active() is True  # 鼠标移动也能单独触发


def test_is_user_active_primes_baseline_lazily_when_disabled_at_init() -> None:
    api = _make_api()
    guard = InputGuard(api, sleep_fn=lambda _: None, init_baseline=False)

    assert guard.is_user_active() is False
    api.advance_input_tick(4)
    assert guard.is_user_active() is True


# ---------------------------------------------------------------------------
# 纯函数：动作归类与坐标提取
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("action", "expected"),
    [
        (ParsedAction("type", {}), "keyboard"),
        (ParsedAction("press", {}), "keyboard"),
        (ParsedAction("HOTKEY", {}), "keyboard"),
        (ParsedAction("click", {}), "pointer"),
        (ParsedAction("double_click", {}), "pointer"),
        (ParsedAction("right_click", {}), "pointer"),
        (ParsedAction("move", {}), "pointer"),
        (ParsedAction("drag", {}), "pointer"),
        (ParsedAction("scroll", {}), "pointer"),
        (ParsedAction("stroke", {}), "pointer"),
        (ParsedAction("wait", {}), "other"),
        ({"action": "click"}, "pointer"),
        ("type", "keyboard"),
        (None, "other"),
    ],
)
def test_action_kind(action: Any, expected: str) -> None:
    assert action_kind(action) == expected


def test_pointer_points_extracts_click_drag_scroll_and_stroke() -> None:
    assert pointer_points(ParsedAction("click", {"x": 1.6, "y": "2"})) == ((2, 2),)
    assert pointer_points(ParsedAction("drag", {"x1": 1, "y1": 2, "x2": 3, "y2": 4})) == ((1, 2), (3, 4))
    assert pointer_points({"action": "scroll", "args": {"x": 5, "y": 6}}) == ((5, 6),)
    assert pointer_points(ParsedAction("stroke", {"points": [[1, 2], [3, 4], ["bad", 5], [6], (7, 8)]})) == (
        (1, 2),
        (3, 4),
        (7, 8),
    )
    assert pointer_points(ParsedAction("click", {"x": None, "y": 2})) == ()
    assert pointer_points(ParsedAction("type", {"x": 1, "y": 2})) == ()


# ---------------------------------------------------------------------------
# 非 Windows 降级 / 后端初始化失败 / 协议完整性
# ---------------------------------------------------------------------------


def test_non_windows_import_and_graceful_degrade(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(input_guard_module.sys, "platform", "linux")

    with pytest.raises(UnsupportedPlatformError):
        Win32ApiBackend()

    guard = InputGuard(sleep_fn=lambda _: None)
    assert guard.is_supported is False
    assert guard.is_user_active() is False
    with pytest.raises(UnsupportedPlatformError, match="Windows"):
        guard.capture_target()
    with pytest.raises(UnsupportedPlatformError, match="Windows"):
        guard.begin_batch(InputSnapshot(ForegroundWindow(1, 123, "notepad.exe", ""), Point(0, 0), 0))
    guard.reset()
    guard.end_batch()


def test_windows_backend_init_failure_degrades(monkeypatch: pytest.MonkeyPatch) -> None:
    def broken_backend() -> Win32ApiBackend:
        raise OSError("no interactive desktop")

    monkeypatch.setattr(input_guard_module.sys, "platform", "win32")
    monkeypatch.setattr(input_guard_module, "Win32ApiBackend", broken_backend)

    guard = InputGuard(sleep_fn=lambda _: None)
    assert guard.is_supported is False
    assert guard.is_user_active() is False
    with pytest.raises(UnsupportedPlatformError, match="初始化失败"):
        guard.capture_target()


def test_mock_and_backend_expose_win32_api_protocol_methods() -> None:
    methods = (
        "get_foreground_window",
        "get_window_process",
        "get_process_name",
        "get_window_title",
        "get_cursor_pos",
        "get_last_input_tick",
        "get_integrity_level",
        "get_monitor_rect",
        "get_virtual_screen_rect",
        "window_from_point",
        "get_window_root",
        "is_window",
        "is_window_visible",
        "is_minimized",
        "set_foreground_window",
        "attach_thread_input",
        "show_window",
        "bring_window_to_top",
        "current_thread_id",
        "window_thread_id",
    )
    for method in methods:
        assert callable(getattr(MockWin32Api, method, None)), method
        assert callable(getattr(Win32ApiBackend, method, None)), method
    assert sys.platform  # 确保测试模块导入不依赖真实 Win32 调用
