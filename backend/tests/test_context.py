"""Tests for the bounded conversation context window."""

from __future__ import annotations

import unittest

from app.context import (
    ContextWindow,
    estimate_content_tokens,
    estimate_message_tokens,
    estimate_text_tokens,
)


class ContextEstimateTests(unittest.TestCase):
    def test_cjk_is_estimated_higher_than_latin(self):
        self.assertGreater(estimate_text_tokens("你好世界"), estimate_text_tokens("abcd"))

    def test_image_part_costs_image_tokens(self):
        content = [
            {"type": "text", "text": "screen"},
            {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,AAA"}},
        ]
        self.assertGreaterEqual(estimate_content_tokens(content), 900)

    def test_message_estimates_include_tool_calls(self):
        message = {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": "c1",
                    "type": "function",
                    "function": {"name": "desktop", "arguments": '{"action":"click","x":1,"y":2}'},
                }
            ],
        }
        self.assertGreaterEqual(estimate_message_tokens(message), 8)


class ContextWindowTests(unittest.TestCase):
    def _context(self, *, limit=1200, reserve=100):
        ctx = ContextWindow(limit, reserve_tokens=reserve, high_water=0.80, low_water=0.50)
        ctx.set_system("SYSTEM")
        return ctx

    def test_snapshot_keeps_system_separate_and_messages_ordered(self):
        ctx = self._context()
        ctx.add_user("hello")
        ctx.add_assistant("world")
        snap = ctx.snapshot()
        self.assertEqual(snap[0], {"role": "system", "content": "SYSTEM"})
        self.assertEqual([m["role"] for m in snap[1:]], ["user", "assistant"])
        self.assertEqual(ctx.snapshot("OTHER")[0]["content"], "OTHER")
        self.assertEqual(ctx.messages()[0]["role"], "user")

    def test_no_compaction_below_high_water(self):
        ctx = self._context(limit=4000)
        ctx.add_user("a short task")
        ctx.add_assistant("short answer")
        self.assertFalse(ctx.should_compact())
        self.assertFalse(ctx.compact_if_needed())
        self.assertEqual(ctx.compactions, 0)

    def test_compaction_replaces_old_messages_with_summary(self):
        ctx = self._context(limit=1200, reserve=100)
        ctx.add_user("原始任务：整理桌面上的文件")
        for i in range(12):
            ctx.add_user(f"第 {i} 步：继续操作 " + "细节" * 20)
            ctx.add_assistant(f"第 {i} 步完成 " + "说明" * 20)
        ctx.add_user("最新指令：打开记事本")
        total_before = ctx.tokens()
        self.assertGreater(total_before, ctx.high_water_tokens)
        self.assertTrue(ctx.compact_if_needed())
        self.assertEqual(ctx.compactions, 1)
        msgs = ctx.messages()
        self.assertEqual(msgs[0]["role"], "user")
        self.assertIn("压缩摘要", msgs[0]["content"])
        self.assertIn("原始任务", msgs[0]["content"])
        self.assertEqual(msgs[-1]["role"], "user")
        self.assertIn("最新指令", msgs[-1]["content"])
        self.assertLess(ctx.tokens(), total_before)
        # System remains available via snapshot.
        self.assertEqual(ctx.snapshot()[0]["role"], "system")

    def test_compaction_never_splits_tool_call_and_tool_result(self):
        ctx = self._context(limit=1000, reserve=100)
        ctx.add_user("先做第一件事 " + "任务" * 60)
        for i in range(6):
            ctx.add_user(f"阶段 {i} 的用户请求 " + "内容" * 30)
            call_id = f"call_{i}"
            ctx.add_assistant(
                "",
                [
                    {
                        "id": call_id,
                        "type": "function",
                        "function": {"name": "desktop", "arguments": '{"action":"click","x":10,"y":20}'},
                    }
                ],
            )
            ctx.add_tool(call_id, "desktop", "done: clicked " + "结果" * 30)
            ctx.add_assistant("阶段完成 " + "说明" * 20)
        self.assertTrue(ctx.compact_if_needed())
        msgs = ctx.messages()
        self.assertGreater(len(msgs), 2)
        # For each tool result in the retained tail, its assistant tool_call is present.
        for idx, msg in enumerate(msgs):
            if msg.get("role") == "tool":
                call_id = msg.get("tool_call_id")
                found = any(c.get("id") == call_id for earlier in msgs[:idx] for c in (earlier.get("tool_calls") or []))
                self.assertTrue(found, f"orphan tool result {call_id} at {idx}")
        # Tail (after summary) must start with a user message.
        if len(msgs) > 1:
            self.assertEqual(msgs[1].get("role"), "user")

    def test_compaction_preserves_recent_user_and_assistant(self):
        ctx = self._context(limit=1200, reserve=100)
        for i in range(10):
            ctx.add_user(f"旧消息 {i} " + "很长" * 40)
            ctx.add_assistant(f"旧回答 {i} " + "很长" * 40)
        ctx.add_user("最近的问题")
        ctx.add_assistant("最近的回答")
        self.assertTrue(ctx.compact_if_needed())
        msgs = ctx.messages()
        self.assertEqual(msgs[-2]["role"], "user")
        self.assertEqual(msgs[-2]["content"], "最近的问题")
        self.assertEqual(msgs[-1]["role"], "assistant")
        self.assertEqual(msgs[-1]["content"], "最近的回答")

    def test_reset_clears_messages_and_counters(self):
        ctx = self._context(limit=800)
        ctx.add_user("x" * 1000)
        self.assertFalse(ctx.compact_if_needed())  # a single huge message cannot be compacted safely
        ctx.reset()
        self.assertEqual(ctx.messages(), [])
        self.assertEqual(ctx.compactions, 0)
        self.assertIsInstance(ctx.describe(), str)

    def test_usage_accounts_for_system(self):
        ctx = self._context(limit=4000)
        ctx.add_user("hi")
        tokens = ctx.tokens()
        self.assertGreaterEqual(
            tokens, estimate_text_tokens("SYSTEM") + estimate_message_tokens({"role": "user", "content": "hi"}) - 2
        )

    def test_rollover_compacts_before_high_water_and_marks_prefix_dirty(self):
        ctx = self._context(limit=1200, reserve=100)
        ctx.set_system("SYSTEM")
        # Fill to between the 85% rollover threshold and the 80% high-water
        # (constructor clamps rollover to high_water); use a separate context
        # with default high water for realistic numbers.
        ctx = ContextWindow(1200, reserve_tokens=100, high_water=0.90, rollover_ratio=0.85, low_water=0.50)
        ctx.set_system("SYSTEM")
        ctx.add_user("开始")
        for i in range(8):
            ctx.add_user(f"步骤 {i} " + "细节" * 28)
            ctx.add_assistant("已完成 " + "说明" * 22)
        self.assertGreaterEqual(ctx.usage_ratio(), 0.85)
        self.assertLessEqual(ctx.usage_ratio(), 0.90)
        self.assertTrue(ctx.should_rollover())
        self.assertFalse(ctx.should_compact())
        self.assertTrue(ctx.needs_prefill is False)
        self.assertTrue(ctx.rollover())
        self.assertEqual(ctx.compactions, 1)
        self.assertTrue(ctx.needs_prefill)
        self.assertGreaterEqual(ctx.prefix_epoch, 1)
        self.assertLessEqual(ctx.usage_ratio(), 0.60)  # approximate low-water target
        ctx.mark_prefilled()
        self.assertFalse(ctx.needs_prefill)
        self.assertEqual(ctx.prefill_count, 1)

    def test_rollover_does_not_run_below_threshold(self):
        ctx = self._context(limit=4000)
        ctx.add_user("hello")
        ctx.add_assistant("world")
        self.assertFalse(ctx.should_rollover())
        self.assertFalse(ctx.rollover())
        self.assertEqual(ctx.compactions, 0)

    def test_summary_keeps_more_tool_evidence_and_counts_images(self):
        ctx = self._context(limit=1000, reserve=100)
        ctx.add_user("旧任务 " + "内容" * 20, images=[b"\xff\xd8fakejpeg"])
        call_id = "call_x"
        ctx.add_assistant(
            "",
            [
                {
                    "id": call_id,
                    "type": "function",
                    "function": {"name": "browser", "arguments": '{"action":"type","text":"hello"}'},
                }
            ],
        )
        ctx.add_tool(call_id, "browser", "done: " + "A" * 1500)
        for i in range(8):
            ctx.add_user(f"新消息 {i} " + "较新" * 40)
            ctx.add_assistant(f"新回答 {i} " + "说明" * 40)
        full_summary = ctx._summarize(ctx.messages(), max_chars=6000)
        self.assertIn("工具调用", full_summary)
        self.assertIn("browser", full_summary)
        self.assertIn("含截图", full_summary)
        self.assertIn("done: ", full_summary)
        self.assertTrue(ctx.compact_if_needed())
        summary = ctx.messages()[0]["content"]
        self.assertIn("含截图", summary)
        self.assertGreaterEqual(ctx.evicted_images, 1)
        self.assertGreaterEqual(ctx.evicted_tool_results, 1)


if __name__ == "__main__":
    unittest.main()
