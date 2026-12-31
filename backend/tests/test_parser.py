"""Action DSL parser + overlay op coordinate mapping tests."""

from __future__ import annotations

import unittest

from PIL import Image

from app.actions import (
    build_overlay_ops,
    is_overlay_action,
    is_ui_action,
    normalize_color,
    normalize_key_name,
    parse_line,
    parse_script,
    resolve_key_vk,
    scroll_notches,
)
from app.screen import Frame, frame_to_screen
from tests import util  # noqa: F401 - puts backend/ on sys.path

ALL_COLORS = {"coral", "rose", "amber", "gold", "sky", "mint", "violet", "white", "ink"}


def make_frame() -> Frame:
    # 2560x1440 physical primary screen captured downscaled to 1280x720.
    return Frame(
        width=1280,
        height=720,
        scale=0.5,
        origin=(0, 0),
        screen_width=2560,
        screen_height=1440,
        image=Image.new("RGB", (1280, 720), (0, 0, 0)),
        jpeg=b"",
    )


class ParserTests(unittest.TestCase):
    def parse(self, line: str):
        action = parse_line(line)
        self.assertIsNotNone(action, f"expected a parsed action for {line!r}")
        return action

    def test_basic_ui_verbs(self):
        a = self.parse("click 640 360")
        self.assertEqual(a.verb, "click")
        self.assertEqual((a.args["x"], a.args["y"]), (640.0, 360.0))
        self.assertEqual(a.args["button"], "left")

        a = self.parse("click 10 20 right")
        self.assertEqual(a.args["button"], "right")

        a = self.parse("double_click 5 6")
        self.assertEqual((a.verb, a.args["x"], a.args["y"]), ("double_click", 5.0, 6.0))

        a = self.parse("right_click 7 8")
        self.assertEqual((a.verb, a.args["x"], a.args["y"]), ("right_click", 7.0, 8.0))

        a = self.parse("move 11 22")
        self.assertEqual((a.verb, a.args["x"], a.args["y"]), ("move", 11.0, 22.0))

        a = self.parse("drag 1 2 3 4")
        self.assertEqual((a.args["x1"], a.args["y1"], a.args["x2"], a.args["y2"]), (1.0, 2.0, 3.0, 4.0))

        a = self.parse("scroll 100 200 -120 240")
        self.assertEqual((a.args["x"], a.args["y"], a.args["dx"], a.args["dy"]), (100.0, 200.0, -120.0, 240.0))

    def test_type_quotes_and_escapes(self):
        a = self.parse('type "hello world"')
        self.assertEqual(a.args["text"], "hello world")
        a = self.parse('type "she said \\"hi\\" ok"')
        self.assertEqual(a.args["text"], 'she said "hi" ok')
        a = self.parse('type "a \\\\ b"')
        self.assertEqual(a.args["text"], "a \\ b")
        a = self.parse("type 中文输入")
        self.assertEqual(a.args["text"], "中文输入")

    def test_hotkey_and_press(self):
        a = self.parse("hotkey ctrl+shift+s")
        self.assertEqual(a.verb, "hotkey")
        self.assertEqual(a.args["keys"], ["ctrl", "shift", "s"])
        a = self.parse("hotkey ctrl+c")
        self.assertEqual(a.args["keys"], ["ctrl", "c"])
        a = self.parse("hotkey Ctrl + Alt + Delete")
        self.assertEqual(a.args["keys"], ["ctrl", "alt", "delete"])
        a = self.parse("press enter")
        self.assertEqual((a.verb, a.args["key"]), ("press", "enter"))
        for key in (
            "esc",
            "tab",
            "space",
            "backspace",
            "delete",
            "up",
            "down",
            "left",
            "right",
            "home",
            "end",
            "pageup",
            "pagedown",
            "f1",
            "f12",
            "f24",
            "a",
            "z",
            "0",
            "9",
        ):
            a = self.parse(f"press {key}")
            self.assertEqual(a.args["key"], key)

    def test_wait_open_app_url_bash(self):
        a = self.parse("wait 1500")
        self.assertEqual(a.args["ms"], 1500)
        a = self.parse("open_app notepad")
        self.assertEqual((a.verb, a.args["text"]), ("open_app", "notepad"))
        a = self.parse('open_url "https://example.com/a b"')
        self.assertEqual(a.args["text"], "https://example.com/a b")
        a = self.parse("run_bash echo hello world")
        self.assertEqual((a.verb, a.args["text"]), ("run_bash", "echo hello world"))

    def test_overlay_verbs_and_defaults(self):
        a = self.parse("pen 10 20 30 40 color=rose width=7 ttl=3000")
        self.assertTrue(is_overlay_action(a))
        self.assertFalse(is_ui_action(a))
        self.assertEqual(a.args["points"], [[10.0, 20.0], [30.0, 40.0]])
        self.assertEqual(a.args["color"], "rose")
        self.assertEqual(a.args["width"], 7)
        self.assertEqual(a.args["ttl"], 3000)

        a = self.parse("marker 1 2 3 4")
        self.assertEqual(a.args["color"], "amber")
        self.assertEqual(a.args["width"], 18)
        self.assertFalse(a.args["ttl_explicit"])

        # circle with color= is an overlay; without color= it is a mouse drag gesture.
        a = self.parse("circle 100 200 50 color=sky")
        self.assertTrue(is_overlay_action(a))
        self.assertFalse(is_ui_action(a))
        self.assertEqual((a.args["cx"], a.args["cy"], a.args["r"]), (100.0, 200.0, 50.0))

        b = self.parse("circle 100 200 50")
        self.assertTrue(is_ui_action(b))
        self.assertFalse(is_overlay_action(b))
        self.assertEqual(b.args["segments"], 36)

        a = self.parse("ellipse 100 200 60 30 angle=15 color=gold")
        self.assertTrue(is_overlay_action(a))
        self.assertEqual((a.args["rx"], a.args["ry"], a.args["angle"]), (60.0, 30.0, 15.0))

        b = self.parse("ellipse 100 200 60 30")
        self.assertTrue(is_ui_action(b))

        a = self.parse('label 50 60 "Step 1" color=mint bg=on ttl=5000')
        self.assertTrue(is_overlay_action(a))
        self.assertEqual((a.args["x"], a.args["y"], a.args["text"]), (50.0, 60.0, "Step 1"))
        self.assertTrue(a.args["bg"])
        self.assertEqual(a.args["color"], "mint")

        a = self.parse('caption "Watching the download" 1500')
        self.assertEqual((a.args["text"], a.args["ttl"]), ("Watching the download", 1500))
        self.assertTrue(is_overlay_action(a))

        a = self.parse("clear")
        self.assertEqual((a.verb, a.args), ("clear", {}))

        a = self.parse("stroke 1 2 3 4 5 6")
        self.assertEqual(a.items if hasattr(a, "items") else a.verb, "stroke")
        self.assertEqual(a.args["points"], [[1.0, 2.0], [3.0, 4.0], [5.0, 6.0]])
        self.assertTrue(is_ui_action(a))

    def test_color_validation(self):
        for name in ALL_COLORS:
            self.assertEqual(normalize_color(name), name)
        self.assertEqual(normalize_color("not-a-color"), "coral")
        a = self.parse("pen 1 2 3 4 color=neon")
        self.assertEqual(a.args["color"], "coral")

    def test_script_tolerance(self):
        text = "\n".join(
            [
                "",
                "```",
                "  # indented comment",
                '  say "你好"   # trailing comment',
                "click 10 20",
                "totally unknown verb here",
                "```",
                "   ",
                'done "ok"',
            ]
        )
        script = parse_script(text)
        verbs = [a.verb for a in script.actions]
        self.assertEqual(verbs, ["say", "click", "done"])
        self.assertEqual(script.actions[0].args["text"], "你好")
        self.assertEqual(len(script.skipped), 1)
        self.assertIn("totally unknown verb here", script.skipped[0])

    def test_case_insensitive_verbs(self):
        script = parse_script('CLICK 1 2\nSay "Hi"\nDONE "ok"')
        self.assertEqual([a.verb for a in script.actions], ["click", "say", "done"])
        self.assertEqual(script.actions[1].args["text"], "Hi")

    def test_malformed_lines_are_skipped_not_fatal(self):
        script = parse_script("click\npen 1 2\nsay\nclick 3 4")
        verbs = [a.verb for a in script.actions]
        self.assertEqual(verbs, ["click"])
        self.assertGreaterEqual(len(script.skipped), 2)
        self.assertEqual(script.actions[0].args["x"], 3.0)

    def test_control_verbs(self):
        for line, verb in [
            ("noop", "noop"),
            ('escalate "needs planning"', "escalate"),
            ('ask "Really delete?"', "ask"),
            ('remember "user prefers dark mode"', "remember"),
            ('recall "theme"', "recall"),
            ('recall_history "clicked"', "recall_history"),
        ]:
            a = self.parse(line)
            self.assertEqual(a.verb, verb, line)

    def test_key_helpers(self):
        self.assertIsNotNone(resolve_key_vk("enter"))
        self.assertIsNotNone(resolve_key_vk("f5"))
        self.assertIsNotNone(resolve_key_vk("a", in_combo=True))
        self.assertIsNone(resolve_key_vk("definitely-not-a-key"))
        self.assertEqual(normalize_key_name("ESC"), "esc")
        self.assertEqual(normalize_key_name("Escape"), "esc")
        self.assertEqual(normalize_key_name("return"), "enter")

    def test_scroll_notches(self):
        self.assertEqual(scroll_notches(120), 1)
        self.assertEqual(scroll_notches(-240), -2)
        self.assertEqual(scroll_notches(360), 3)
        # Non-multiples convert by pixel amount with a minimum of one notch.
        self.assertNotEqual(scroll_notches(60), 0)


class CoordinateTests(unittest.TestCase):
    def test_frame_to_screen_scaling_and_clamping(self):
        frame = make_frame()
        self.assertEqual(frame_to_screen(0, 0, frame), (0, 0))
        self.assertEqual(frame_to_screen(100, 200, frame), (200, 400))
        self.assertEqual(frame_to_screen(640, 360, frame), (1280, 720))
        # Out-of-frame coordinates clamp to the primary screen.
        self.assertEqual(frame_to_screen(5000, 5000, frame), (2559, 1439))
        self.assertEqual(frame_to_screen(-50, -50, frame), (0, 0))

    def test_frame_to_screen_with_origin_offset(self):
        frame = make_frame()
        frame.origin = (100, 50)
        self.assertEqual(frame_to_screen(100, 200, frame), (300, 450))

    def test_full_size_frame_is_identity(self):
        frame = make_frame()
        frame.width, frame.height = 2560, 1440
        self.assertEqual(frame_to_screen(123, 456, frame), (123, 456))

    def test_overlay_ops_physical_coordinates(self):
        frame = make_frame()
        pen = parse_line("pen 100 200 300 400 color=rose width=7 ttl=3000")
        ops = build_overlay_ops(pen, frame)
        self.assertEqual(len(ops), 1)
        op = ops[0]
        self.assertEqual(op["op"], "pen")
        self.assertEqual(op["points"], [[200, 400], [600, 800]])
        self.assertEqual(op["color"], "rose")
        self.assertEqual(op["width"], 7)
        self.assertEqual(op["ttl"], 3000)

        circ = parse_line("circle 100 200 50 color=sky")
        op = build_overlay_ops(circ, frame)[0]
        self.assertEqual((op["op"], op["cx"], op["cy"], op["r"]), ("circle", 200, 400, 100))
        self.assertEqual(op["color"], "sky")
        self.assertEqual(op["ttl"], 60000)

        ell = parse_line("ellipse 100 200 60 30 color=gold")
        op = build_overlay_ops(ell, frame)[0]
        self.assertEqual((op["cx"], op["cy"], op["rx"], op["ry"]), (200, 400, 120, 60))

        label = parse_line('label 50 60 "Hi" color=mint bg=on ttl=5000')
        op = build_overlay_ops(label, frame)[0]
        self.assertEqual(
            (op["op"], op["x"], op["y"], op["text"], op["color"], op["bg"], op["ttl"]),
            ("label", 100, 120, "Hi", "mint", True, 5000),
        )

        cap = parse_line('caption "Watching" 1500')
        op = build_overlay_ops(cap, frame)[0]
        self.assertEqual((op["op"], op["text"], op["ttl"]), ("caption", "Watching", 1500))
        cap_default = build_overlay_ops(parse_line('caption "Watching"'), frame)[0]
        self.assertEqual(cap_default["ttl"], 6000)

        clear = build_overlay_ops(parse_line("clear"), frame)
        self.assertEqual(clear, [{"op": "clear"}])

        marker = parse_line("marker 10 10 20 20")
        op = build_overlay_ops(marker, frame)[0]
        self.assertEqual(op["op"], "marker")
        self.assertEqual(op["color"], "amber")
        self.assertEqual(op["width"], 18)


if __name__ == "__main__":
    unittest.main()
