"""HistoryStore tests: sessions, messages, actions, screenshots, memory, cleanup."""

from __future__ import annotations

import os
import tempfile
import time
import unittest
from pathlib import Path

from PIL import Image

from app.history import HistoryStore
from tests.util import remove_tree


class HistoryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="reskydive-hist-")
        self.store = HistoryStore(self.tmp)

    def tearDown(self):
        try:
            self.store.close()
        finally:
            remove_tree(self.tmp)

    def test_session_lifecycle_and_listing(self):
        sid = self.store.create_session("打开记事本并输入你好")
        self.store.add_message(sid, "user", "打开记事本并输入你好")
        self.store.add_message(sid, "assistant", "好的，我来帮你。")
        self.store.add_action(sid, "click 640 360", "done", "ok")
        self.store.get_detail(sid)
        # running sessions are hidden from history list
        self.assertEqual(self.store.list_history(), [])
        self.store.finish_session(sid, "done")

        rows = self.store.list_history()
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["id"], sid)
        self.assertEqual(row["status"], "done")
        self.assertEqual(row["steps"], 1)
        self.assertIn("打开记事本", row["userText"])
        self.assertEqual(row["assistantText"], "好的，我来帮你。")
        self.assertTrue(row["title"])
        self.assertIsInstance(row["createdAt"], int)

        detail = self.store.get_detail(sid)
        self.assertIsNotNone(detail)
        self.assertEqual(detail["session"]["id"], sid)
        self.assertEqual([m["role"] for m in detail["messages"]], ["user", "assistant"])
        self.assertEqual(detail["messages"][1]["text"], "好的，我来帮你。")
        self.assertEqual(len(detail["actions"]), 1)
        self.assertEqual(detail["actions"][0]["command"], "click 640 360")
        self.assertEqual(detail["actions"][0]["status"], "done")
        self.assertIsNone(self.store.get_detail("nope"))

    def test_finish_session_only_from_running_and_status_filter(self):
        sid = self.store.create_session("x")
        self.store.finish_session(sid, "stopped")
        self.store.finish_session(sid, "failed")  # ignored: no longer running
        self.store.finish_session(sid, "weird")  # normalized before update; ignored anyway
        self.assertEqual(self.store.list_history()[0]["status"], "stopped")

    def test_screenshot_saved_resized_and_recorded(self):
        sid = self.store.create_session("shot")
        img = Image.new("RGB", (1920, 1080), (30, 60, 90))
        rel = self.store.add_screenshot(sid, 1, img)
        self.assertIsNotNone(rel)
        self.assertRegex(rel, r"^screenshots/\d{8}/" + sid + r"/001\.jpg$")
        abs_path = Path(self.tmp) / rel
        self.assertTrue(abs_path.is_file())
        saved = Image.open(abs_path)
        self.assertEqual(saved.width, 960)
        self.assertEqual(saved.height, 540)
        # non-RGB and odd sizes handled
        rel2 = self.store.add_screenshot(sid, 2, Image.new("RGBA", (641, 400), (0, 0, 0, 128)))
        self.assertIsNotNone(rel2)
        self.assertEqual(Image.open(Path(self.tmp) / rel2).width, 960)
        detail = self.store.get_detail(sid)
        self.assertEqual(detail["session"]["steps"], 0)  # screenshots don't count as action steps

    def test_clear_history_wipes_tables_and_files(self):
        sid = self.store.create_session("bye")
        self.store.add_message(sid, "user", "bye")
        self.store.add_action(sid, "noop", "skipped")
        self.store.add_screenshot(sid, 1, Image.new("RGB", (100, 100)))
        self.store.finish_session(sid, "done")
        self.store.add_memory("用户喜欢深色主题")
        self.store.clear_history()
        self.assertEqual(self.store.list_history(), [])
        self.assertIsNone(self.store.get_detail(sid))
        self.assertFalse((Path(self.tmp) / "screenshots").exists())
        # memory is independent of history clear
        self.assertEqual(len(self.store.list_memory()), 1)

    def test_memory_add_dedupe_search_delete(self):
        self.assertIsNone(self.store.add_memory("   "))  # blank ignored
        mid = self.store.add_memory("  用户喜欢  深色主题 ")
        self.assertIsNotNone(mid)
        self.assertIsNone(self.store.add_memory("用户喜欢 深色主题"))  # duplicate normalized
        mid2 = self.store.add_memory("用户常用 Chrome", kind="preference")
        self.assertIsNotNone(mid2)
        mem = self.store.list_memory()
        self.assertEqual(len(mem), 2)
        self.assertEqual(mem[0]["text"], "用户常用 Chrome")
        self.assertIn("createdAt", mem[0])
        # recent_memory newest first
        recent = self.store.recent_memory(12)
        self.assertEqual(recent[0], "用户常用 Chrome")
        # search
        hits = self.store.search_memory("Chrome")
        self.assertEqual([h["text"] for h in hits], ["用户常用 Chrome"])
        self.assertEqual(self.store.search_memory("不存在"), [])
        self.assertEqual(len(self.store.search_memory("")), 2)
        # delete
        self.assertTrue(self.store.delete_memory(mid))
        self.assertFalse(self.store.delete_memory(mid))
        self.assertFalse(self.store.delete_memory("abc"))
        self.assertEqual(len(self.store.list_memory()), 1)
        self.store.clear_memory()
        self.assertEqual(self.store.list_memory(), [])
        self.assertEqual(self.store.recent_memory(), [])

    def test_cleanup_screenshots_age_and_size(self):
        sid = self.store.create_session("clean")
        img = Image.new("RGB", (960, 540), (1, 2, 3))
        paths = []
        for seq in range(1, 5):
            rel = self.store.add_screenshot(sid, seq, img)
            paths.append(Path(self.tmp) / rel)
        # one old file (>7d)
        old = time.time() - 8 * 86400
        os.utime(paths[0], (old, old))
        result = self.store.cleanup_screenshots(max_age_days=7)
        self.assertEqual(result["deleted"], 1)
        self.assertGreater(result["freedBytes"], 0)
        self.assertFalse(paths[0].exists())
        self.assertTrue(all(p.exists() for p in paths[1:]))
        # size cap deletes oldest first
        result = self.store.cleanup_screenshots(max_age_days=7, max_total_bytes=1)
        self.assertEqual(result["deleted"], 3)
        self.assertFalse(any(p.exists() for p in paths[1:]))
        # nothing left -> no-op
        self.assertEqual(self.store.cleanup_screenshots(), {"deleted": 0, "freedBytes": 0})

    def test_recall_history_tool_text(self):
        sid = self.store.create_session("帮我整理桌面文件")
        self.store.add_message(sid, "user", "帮我整理桌面文件")
        self.store.add_message(sid, "assistant", "已整理完毕。")
        self.store.add_action(sid, "click 100 100", "done")
        self.store.finish_session(sid, "done")
        text = self.store.recall_history("整理桌面")
        self.assertIn("整理桌面", text)
        self.assertIn(sid, text)
        empty = self.store.recall_history("不存在的关键字")
        self.assertIn("没有找到", empty)
        self.assertIn("不存在的关键字", empty)
        latest = self.store.recall_history("")
        self.assertIn(sid, latest)


if __name__ == "__main__":
    unittest.main()
