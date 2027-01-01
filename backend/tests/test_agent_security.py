"""Agent integration tests for reviewMode, effect, batch limits and approval detail."""

from __future__ import annotations

import asyncio
import json
import unittest
from types import SimpleNamespace
from unittest import mock

from app.agent import MAX_ACTIONS_PER_STEP, Agent
from tests import util
from tests.util import DONE_SLOW, AgentHarness


def tool_call(call_id: str, name: str, args: dict) -> dict:
    return {
        "id": call_id,
        "type": "function",
        "function": {"name": name, "arguments": json.dumps(args, ensure_ascii=False)},
    }


def native(*calls: dict, content: str = "") -> dict:
    return {"content": content, "tool_calls": list(calls)}


class SecurityAgentTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = util.new_tmp()
        self.env = util.EnvGuard()
        util.isolated_env(self.tmp)
        self.h = AgentHarness(self.tmp, self.env)
        self.agent: Agent | None = None
        self._started = False

    async def asyncTearDown(self):
        try:
            if self.agent is not None and self._started:
                await asyncio.wait_for(self.agent.shutdown(), timeout=5)
        finally:
            self.h.close()
            self.env.restore()

    async def boot(self, script=None, *, brain=None, screen=None, config_sections=None) -> Agent:
        agent = self.h.build(script or {}, brain=brain, screen=screen, config_sections=config_sections)
        self.agent = agent
        await agent.start()
        self._started = True
        return agent

    async def _wait_for(self, predicate, timeout: float = 5.0) -> bool:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while loop.time() < deadline:
            if predicate():
                return True
            await asyncio.sleep(0.01)
        return predicate()

    @staticmethod
    def _text_parts(messages) -> str:
        bits = []
        for m in messages:
            content = m.get("content")
            if isinstance(content, str):
                bits.append(content)
            elif isinstance(content, list):
                for p in content:
                    if isinstance(p, dict) and p.get("type") == "text":
                        bits.append(str(p.get("text", "")))
        return "\n".join(bits)

    def spy_stream(self):
        calls: list[list[dict]] = []
        orig = self.agent.llm.stream

        async def spy(messages, **kwargs):
            calls.append([dict(m) for m in messages])
            return await orig(messages, **kwargs)

        self.agent.llm.stream = spy
        return calls

    @staticmethod
    def _tool_messages(calls: list[list[dict]]) -> list[dict]:
        out: list[dict] = []
        for messages in calls:
            for m in messages:
                if m.get("role") == "tool":
                    out.append(m)
        return out

    async def test_native_batch_over_limit_rejects_the_whole_step(self):
        calls = [tool_call(f"c{i}", "desktop", {"action": "click", "x": i, "y": i}) for i in range(9)]
        script = {
            "fast": [
                native(*calls),
                native(tool_call("d1", "desktop", {"action": "done", "text": "完成"})),
            ],
            "slow": [DONE_SLOW],
        }
        agent = await self.boot(script)
        seen = self.spy_stream()
        agent.enqueue_user_text("批量点击")
        self.assertTrue(await agent.wait_idle(15), "turn did not finish")
        await asyncio.sleep(0.05)

        self.assertEqual(self.h.input.calls, [])
        self.assertEqual([e for e in self.h.events if e["type"] == "approval"], [])
        notices = [str(e.get("message", "")) for e in self.h.events if e["type"] == "notice"]
        self.assertTrue(
            any("超过每步上限" in n and str(MAX_ACTIONS_PER_STEP) in n and "9" in n for n in notices),
            notices,
        )
        step2 = self._text_parts(seen[1])
        self.assertIn(f"per-step limit of {MAX_ACTIONS_PER_STEP}", step2)
        self.assertIn("Nothing was executed", step2)
        results = [m for m in seen[1] if m.get("role") == "tool"]
        for i in range(9):
            self.assertTrue(
                any(
                    m.get("tool_call_id") == f"c{i}"
                    and f"per-step limit of {MAX_ACTIONS_PER_STEP}" in str(m.get("content"))
                    for m in results
                ),
                f"missing rejection tool result for c{i}",
            )

    async def test_eight_actions_is_allowed_and_executed(self):
        calls = [tool_call(f"c{i}", "desktop", {"action": "click", "x": i, "y": 10}) for i in range(8)]
        script = {
            "fast": [
                native(*calls),
                native(tool_call("d1", "desktop", {"action": "done", "text": "完成"})),
            ],
            "slow": [DONE_SLOW],
        }
        agent = await self.boot(script)
        agent.enqueue_user_text("批量点击")
        self.assertTrue(await agent.wait_idle(15), "turn did not finish")
        await asyncio.sleep(0.05)
        self.assertEqual(len(self.h.input.calls), 8)
        notices = [str(e.get("message", "")) for e in self.h.events if e["type"] == "notice"]
        self.assertFalse(any("超过每步上限" in n for n in notices), notices)

    async def test_dsl_batch_over_limit_rejects_the_whole_step(self):
        over_limit = "\n".join(f"click {i} 10" for i in range(9))
        script = {"fast": [over_limit, 'done "完成"'], "slow": [DONE_SLOW]}
        agent = await self.boot(script)
        seen = self.spy_stream()
        agent.enqueue_user_text("批量点击")
        self.assertTrue(await agent.wait_idle(15), "turn did not finish")
        await asyncio.sleep(0.05)

        self.assertEqual(self.h.input.calls, [])
        self.assertEqual([e for e in self.h.events if e["type"] == "approval"], [])
        notices = [str(e.get("message", "")) for e in self.h.events if e["type"] == "notice"]
        self.assertTrue(any("超过每步上限" in n for n in notices), notices)
        step2 = self._text_parts(seen[1])
        self.assertIn(f"per-step limit of {MAX_ACTIONS_PER_STEP}", step2)
        self.assertIn("Nothing was executed", step2)

    async def test_long_run_bash_command_is_shown_fully_in_approval_detail(self):
        long_command = "echo " + "a" * 600
        script = {
            "fast": [
                native(tool_call("rb", "run_bash", {"command": long_command})),
                native(tool_call("d1", "desktop", {"action": "done", "text": "完成"})),
            ],
            "slow": [DONE_SLOW],
        }
        self.h.auto_approve = False
        agent = await self.boot(script)
        fake_result = SimpleNamespace(exit_code=0, timed_out=False, formatted=lambda: "ok-output")
        self.h.executor.run_bash = mock.AsyncMock(return_value=fake_result)  # type: ignore[method-assign]
        agent.enqueue_user_text("运行命令")
        self.assertTrue(await self._wait_for(lambda: any(e["type"] == "approval" for e in self.h.events)))
        event = next(e for e in self.h.events if e["type"] == "approval")
        self.assertTrue(event["detail"].startswith("1. [run] run_bash "))
        self.assertIn(long_command, event["detail"])
        self.assertGreater(len(event["detail"]), 600)
        self.assertNotIn("…", event["detail"])
        agent.handle_message({"type": "approval_response", "id": event["id"], "allow": True})
        self.assertTrue(await agent.wait_idle(15), "turn did not finish")
        self.h.executor.run_bash.assert_awaited_once()

    async def test_browser_type_text_is_shown_fully_in_approval_detail(self):
        typed_text = "hello secret 世界 " + "x" * 300
        script = {
            "fast": [
                native(tool_call("b1", "browser", {"action": "type", "selector": "#notes", "text": typed_text})),
                native(tool_call("d1", "desktop", {"action": "done", "text": "完成"})),
            ],
            "slow": [DONE_SLOW],
        }
        self.h.auto_approve = False
        agent = await self.boot(script)
        browser_calls: list[dict] = []

        async def fake_browser(args):
            browser_calls.append(dict(args))
            return "typed"

        agent._tool_browser = fake_browser  # type: ignore[method-assign]
        agent.enqueue_user_text("在网页输入文字")
        self.assertTrue(await self._wait_for(lambda: any(e["type"] == "approval" for e in self.h.events)))
        event = next(e for e in self.h.events if e["type"] == "approval")
        self.assertTrue(event["detail"].startswith("1. [send] browser type "))
        self.assertIn("#notes", event["detail"])
        self.assertIn('text="hello secret 世界 ', event["detail"])
        self.assertIn(typed_text, event["detail"])
        agent.handle_message({"type": "approval_response", "id": event["id"], "allow": True})
        self.assertTrue(await agent.wait_idle(15), "turn did not finish")
        self.assertEqual(browser_calls[0]["action"], "type")
        self.assertEqual(browser_calls[0]["text"], typed_text)
        self.assertNotIn("effect", browser_calls[0])

    async def test_declared_effect_elevates_safe_action_and_is_shown(self):
        script = {
            "fast": [
                native(tool_call("w1", "desktop", {"action": "wait", "ms": 10, "effect": "delete"})),
                native(tool_call("d1", "desktop", {"action": "done", "text": "完成"})),
            ],
            "slow": [DONE_SLOW],
        }
        self.h.auto_approve = False
        agent = await self.boot(script)
        agent.enqueue_user_text("等待")
        self.assertTrue(await self._wait_for(lambda: any(e["type"] == "approval" for e in self.h.events)))
        event = next(e for e in self.h.events if e["type"] == "approval")
        self.assertTrue(event["detail"].startswith("1. [delete] "))
        self.assertIn("wait", event["detail"])
        agent.handle_message({"type": "approval_response", "id": event["id"], "allow": True})
        self.assertTrue(await agent.wait_idle(15), "turn did not finish")

    async def test_declared_none_effect_cannot_lower_click_risk(self):
        script = {
            "fast": [
                native(tool_call("c1", "desktop", {"action": "click", "x": 5, "y": 6, "effect": "none"})),
                native(tool_call("d1", "desktop", {"action": "done", "text": "完成"})),
            ],
            "slow": [DONE_SLOW],
        }
        self.h.auto_approve = False
        agent = await self.boot(script)
        agent.enqueue_user_text("点击")
        self.assertTrue(await self._wait_for(lambda: any(e["type"] == "approval" for e in self.h.events)))
        event = next(e for e in self.h.events if e["type"] == "approval")
        self.assertEqual(event["detail"], "1. [move] click 5 6")
        self.assertEqual(self.h.input.calls, [])
        agent.handle_message({"type": "approval_response", "id": event["id"], "allow": True})
        self.assertTrue(await agent.wait_idle(15), "turn did not finish")
        self.assertEqual(self.h.input.calls, [("click", 5, 6, "left")])

    async def test_illegal_effect_is_denied_without_approval(self):
        script = {
            "fast": [
                native(tool_call("b1", "desktop", {"action": "click", "x": 10, "y": 20, "effect": "delete_all"})),
                native(tool_call("d1", "desktop", {"action": "done", "text": "完成"})),
            ],
            "slow": [DONE_SLOW],
        }
        agent = await self.boot(script)
        seen = self.spy_stream()
        agent.enqueue_user_text("点击")
        self.assertTrue(await agent.wait_idle(15), "turn did not finish")
        await asyncio.sleep(0.05)
        self.assertEqual(self.h.input.calls, [])
        self.assertEqual([e for e in self.h.events if e["type"] == "approval"], [])
        blocked = [str(m.get("content", "")) for m in self._tool_messages(seen) if m.get("tool_call_id") == "b1"]
        self.assertTrue(blocked)
        self.assertIn("Blocked by Reskydive guard", blocked[-1])
        self.assertIn("非法 effect", blocked[-1])

    async def test_review_mode_all_requires_approval_for_safe_action(self):
        script = {
            "fast": [
                native(tool_call("w1", "desktop", {"action": "wait", "ms": 10})),
                native(tool_call("d1", "desktop", {"action": "done", "text": "完成"})),
            ],
            "slow": [DONE_SLOW],
        }
        self.h.auto_approve = False
        agent = await self.boot(script, config_sections={"guard": {"reviewMode": "all"}})
        agent.enqueue_user_text("等待")
        self.assertTrue(await self._wait_for(lambda: any(e["type"] == "approval" for e in self.h.events)))
        event = next(e for e in self.h.events if e["type"] == "approval")
        self.assertTrue(event["detail"].startswith("1. [none] "))
        self.assertIn("wait", event["detail"])
        agent.handle_message({"type": "approval_response", "id": event["id"], "allow": True})
        self.assertTrue(await agent.wait_idle(15), "turn did not finish")

    async def test_review_mode_all_does_not_gate_pure_text(self):
        script = {
            "fast": [
                native(tool_call("s1", "desktop", {"action": "say", "text": "你好"})),
                native(tool_call("d1", "desktop", {"action": "done", "text": "完成"})),
            ],
            "slow": [DONE_SLOW],
        }
        self.h.auto_approve = False
        agent = await self.boot(script, config_sections={"guard": {"reviewMode": "all"}})
        agent.enqueue_user_text("打个招呼")
        self.assertTrue(await agent.wait_idle(15), "turn did not finish")
        await asyncio.sleep(0.05)
        self.assertEqual([e for e in self.h.events if e["type"] == "approval"], [])

    async def test_review_mode_never_runs_known_click_without_approval(self):
        script = {
            "fast": [
                native(tool_call("c1", "desktop", {"action": "click", "x": 3, "y": 4})),
                native(tool_call("d1", "desktop", {"action": "done", "text": "完成"})),
            ],
            "slow": [DONE_SLOW],
        }
        self.h.auto_approve = False
        agent = await self.boot(script, config_sections={"guard": {"reviewMode": "never"}})
        agent.enqueue_user_text("点击")
        self.assertTrue(await agent.wait_idle(15), "turn did not finish")
        await asyncio.sleep(0.05)
        self.assertEqual(self.h.input.calls, [("click", 3, 4, "left")])
        self.assertEqual([e for e in self.h.events if e["type"] == "approval"], [])

    async def test_review_mode_never_still_denies_unknown_and_illegal_effect(self):
        script = {
            "fast": [
                native(tool_call("x1", "evil_tool", {"x": 1})),
                native(tool_call("c1", "desktop", {"action": "click", "x": 5, "y": 6, "effect": "bogus"})),
                native(tool_call("d1", "desktop", {"action": "done", "text": "完成"})),
            ],
            "slow": [DONE_SLOW],
        }
        agent = await self.boot(script, config_sections={"guard": {"reviewMode": "never"}})
        seen = self.spy_stream()
        agent.enqueue_user_text("试一下")
        self.assertTrue(await agent.wait_idle(15), "turn did not finish")
        await asyncio.sleep(0.05)
        self.assertEqual(self.h.input.calls, [])
        self.assertEqual([e for e in self.h.events if e["type"] == "approval"], [])
        blocked = [str(m.get("content", "")) for m in self._tool_messages(seen) if m.get("role") == "tool"]
        blocked_text = "\n".join(blocked)
        self.assertIn("未知工具", blocked_text)
        self.assertIn("非法 effect", blocked_text)
