"""Tests for native tool calling, guard enforcement, context and reflection."""

from __future__ import annotations

import asyncio
import json
import unittest
from types import SimpleNamespace
from unittest import mock

from app.agent import Agent
from app.prompts import TOOL_DEFINITIONS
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


class NativeAgentTests(unittest.IsolatedAsyncioTestCase):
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

    @staticmethod
    def _has_image(messages) -> bool:
        for m in messages:
            content = m.get("content")
            if isinstance(content, list) and any(isinstance(p, dict) and p.get("type") == "image_url" for p in content):
                return True
        return False

    async def test_native_tools_context_history_and_reflection_screenshot(self):
        script = {
            "fast": [
                native(
                    tool_call("c1", "plan", {"plan": "先点击按钮，再完成"}),
                    tool_call("c2", "desktop", {"action": "say", "text": "你好"}),
                ),
                native(tool_call("c3", "desktop", {"action": "click", "x": 120, "y": 240})),
                native(tool_call("c4", "desktop", {"action": "done", "text": "完成"})),
            ],
            "slow": [DONE_SLOW],
        }
        agent = await self.boot(script)
        # Spy on the fast stream to verify native tools are declared.
        stream_calls: list[tuple[list, dict]] = []
        orig_stream = agent.llm.stream

        async def spy_stream(messages, **kwargs):
            stream_calls.append(([dict(m) for m in messages], dict(kwargs)))
            return await orig_stream(messages, **kwargs)

        agent.llm.stream = spy_stream
        # Spy on the slow (reflection) messages.
        slow_messages: list[list] = []
        orig_next = self.h.fake.next_response

        def spy_next(messages, label=None):
            if label == "slow":
                slow_messages.append([dict(m) for m in messages])
            return orig_next(messages, label)

        self.h.fake.next_response = spy_next

        agent.enqueue_user_text("打开按钮")
        self.assertTrue(await agent.wait_idle(15), "turn did not finish")
        await asyncio.sleep(0.05)

        # The native click ran exactly once and required a guard approval.
        self.assertEqual(self.h.input.calls, [("click", 120, 240, "left")])
        approvals = [e for e in self.h.events if e["type"] == "approval"]
        self.assertEqual(len(approvals), 1)
        self.assertIn("click 120 240", approvals[0]["detail"])
        # Default message (there was no ask) and a numbered detail line.
        self.assertEqual(approvals[0]["detail"], "1. [move] click 120 240")
        self.assertTrue(any("reskydive" in str(e.get("message", "")).lower() for e in approvals))

        # Say transcript is the visible assistant reply.
        asst = [
            e["text"]
            for e in self.h.events
            if e["type"] == "transcript" and e["role"] == "assistant" and not e["partial"]
        ]
        self.assertEqual(asst, ["你好"])
        self.assertEqual(agent.state, "idle")

        # API request declares the native tools and sends the real context.
        self.assertEqual(len(stream_calls), 3)
        names = {t["function"]["name"] for t in stream_calls[0][1]["tools"]}
        self.assertTrue({"desktop", "plan", "run_bash", "browser"} <= names)
        self.assertEqual(stream_calls[0][0][0]["role"], "system")
        self.assertEqual(names, {t["function"]["name"] for t in TOOL_DEFINITIONS})

        step2_messages = stream_calls[1][0]
        step2_text = self._text_parts(step2_messages)
        self.assertIn("打开按钮", step2_text)
        self.assertIn("Current plan: 先点击按钮，再完成", step2_text)
        roles2 = [m.get("role") for m in step2_messages]
        self.assertIn("tool", roles2)
        # Plan and say tool results are real `tool` messages tied to call ids.
        tool_names = [m.get("name") for m in step2_messages if m.get("role") == "tool"]
        self.assertIn("plan", tool_names)
        self.assertEqual(
            [m.get("tool_call_id") for m in step2_messages if m.get("role") == "tool"][:2],
            ["c1", "c2"],
        )
        # Step 3 must contain the click tool result before the final done.
        step3_messages = stream_calls[2][0]
        self.assertTrue(
            any(
                m.get("role") == "tool" and m.get("tool_call_id") == "c3" and "done" in str(m.get("content", ""))
                for m in step3_messages
            )
        )
        self.assertTrue(
            any(
                m.get("role") == "assistant" and m.get("tool_calls") and m["tool_calls"][0]["id"] == "c3"
                for m in step3_messages
            )
        )

        # Reflection uses the strict verifier prompt and a screenshot.
        self.assertEqual(len(slow_messages), 1)
        self.assertIn("independent verifier", slow_messages[0][0]["content"])
        self.assertIn("task_completed", slow_messages[0][0]["content"])
        self.assertTrue(self._has_image(slow_messages[0]), "reflection did not include the screenshot")
        self.assertIn("打开按钮", self._text_parts(slow_messages[0]))
        self.assertEqual(agent.context.messages()[0]["role"], "user")

        # History row and actions.
        rows = self.h.history.list_history()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["status"], "done")
        detail = self.h.history.get_detail(rows[0]["id"])
        self.assertEqual([a["command"] for a in detail["actions"]], ["click 120 240"])
        self.assertEqual(detail["actions"][0]["status"], "done")

    async def test_click_without_ask_requires_approval(self):
        self.h.auto_approve = False
        script = {
            "fast": ["click 100 100", 'done "完成"'],
            "slow": [DONE_SLOW],
        }
        agent = await self.boot(script)
        agent.enqueue_user_text("点一下")
        self.assertTrue(await self._wait_for(lambda: any(e["type"] == "approval" for e in self.h.events)))
        event = next(e for e in self.h.events if e["type"] == "approval")
        self.assertEqual(event["message"], "Reskydive 想执行下面的操作，请确认是否允许。")
        self.assertEqual(event["detail"], "1. [move] click 100 100")
        self.assertEqual(agent.state, "approval")
        self.assertEqual(self.h.input.calls, [])
        agent.handle_message({"type": "approval_response", "id": event["id"], "allow": True})
        self.assertTrue(await agent.wait_idle(10))
        await asyncio.sleep(0.05)
        self.assertEqual(self.h.input.calls, [("click", 100, 100, "left")])
        detail = self.h.history.get_detail(agent.session_id)
        self.assertEqual([a["command"] for a in detail["actions"]], ["click 100 100"])
        self.assertEqual(detail["actions"][0]["status"], "done")

    async def test_run_bash_native_is_guarded_and_result_goes_to_tool_message(self):
        script = {
            "fast": [
                native(tool_call("rb", "run_bash", {"command": "echo hi"})),
                native(tool_call("d1", "desktop", {"action": "done", "text": "完成"})),
            ],
            "slow": [DONE_SLOW],
        }
        agent = await self.boot(script)
        fake_result = SimpleNamespace(exit_code=0, timed_out=False, formatted=lambda: "ok-output")
        self.h.executor.run_bash = mock.AsyncMock(return_value=fake_result)  # type: ignore[method-assign]
        stream_calls: list[list] = []
        orig_stream = agent.llm.stream

        async def spy_stream(messages, **kwargs):
            stream_calls.append([dict(m) for m in messages])
            return await orig_stream(messages, **kwargs)

        agent.llm.stream = spy_stream
        agent.enqueue_user_text("运行一条命令")
        self.assertTrue(await agent.wait_idle(15), "turn did not finish")
        await asyncio.sleep(0.05)

        approvals = [e for e in self.h.events if e["type"] == "approval"]
        self.assertEqual(len(approvals), 1)
        self.assertIn("run_bash", approvals[0]["detail"])
        self.h.executor.run_bash.assert_awaited_once()
        args, kwargs = self.h.executor.run_bash.await_args
        self.assertEqual(args[0], "echo hi")
        self.assertTrue(kwargs.get("cwd"))
        step2 = self._text_parts(stream_calls[1])
        self.assertIn("ok-output", step2)
        self.assertTrue(
            any(
                m.get("role") == "tool" and m.get("name") == "run_bash" and m.get("tool_call_id") == "rb"
                for m in stream_calls[1]
            )
        )
        rows = self.h.history.list_history()
        self.assertEqual(rows[0]["status"], "done")
        detail = self.h.history.get_detail(rows[0]["id"])
        self.assertTrue(any(a["command"] == "run_bash echo hi" and a["status"] == "done" for a in detail["actions"]))

    async def test_browser_open_requires_approval_and_snapshot_does_not(self):
        # Snapshot is read-only; open is side-effecting and must be approved.
        script = {
            "fast": [
                native(tool_call("b1", "browser", {"action": "snapshot"})),
                native(tool_call("b2", "browser", {"action": "open", "url": "https://example.com"})),
                native(tool_call("d1", "desktop", {"action": "done", "text": "完成"})),
            ],
            "slow": [DONE_SLOW],
        }
        agent = await self.boot(script)
        calls: list[dict] = []

        async def fake_browser(args):
            calls.append(dict(args))
            return "Snapshot: Example Domain"

        agent._tool_browser = fake_browser  # type: ignore[method-assign]
        agent.enqueue_user_text("看看网页")
        self.assertTrue(await agent.wait_idle(15), "turn did not finish")
        await asyncio.sleep(0.05)
        approvals = [e for e in self.h.events if e["type"] == "approval"]
        self.assertEqual(len(approvals), 1)
        self.assertIn("browser open", approvals[0]["detail"])
        self.assertEqual([c["action"] for c in calls], ["snapshot", "open"])
        self.assertEqual(agent.state, "idle")

    async def test_unknown_native_tool_is_denied_by_guard(self):
        script = {
            "fast": [
                native(tool_call("x1", "evil_tool", {"x": 1})),
                native(tool_call("d1", "desktop", {"action": "done", "text": "完成"})),
            ],
            "slow": [DONE_SLOW],
        }
        agent = await self.boot(script)
        seen: list[list] = []
        orig_stream = agent.llm.stream

        async def spy_stream(messages, **kwargs):
            seen.append([dict(m) for m in messages])
            return await orig_stream(messages, **kwargs)

        agent.llm.stream = spy_stream
        agent.enqueue_user_text("做件事")
        self.assertTrue(await agent.wait_idle(15))
        await asyncio.sleep(0.05)
        self.assertFalse(any(e["type"] == "approval" for e in self.h.events))
        self.assertTrue(
            any(m.get("role") == "tool" and "Blocked by Reskydive guard" in str(m.get("content", "")) for m in seen[1])
        )
        self.assertEqual(agent.state, "idle")
        self.assertEqual(self.h.history.list_history()[0]["status"], "done")

    async def test_context_persists_across_turns(self):
        script = {
            "fast": [
                native(tool_call("d1", "desktop", {"action": "done", "text": "第一轮完成"})),
                native(tool_call("d2", "desktop", {"action": "done", "text": "第二轮完成"})),
            ],
            "slow": [DONE_SLOW, DONE_SLOW],
        }
        agent = await self.boot(script)
        calls: list[list] = []
        orig_stream = agent.llm.stream

        async def spy_stream(messages, **kwargs):
            calls.append([dict(m) for m in messages])
            return await orig_stream(messages, **kwargs)

        agent.llm.stream = spy_stream
        agent.enqueue_user_text("第一轮任务")
        self.assertTrue(await agent.wait_idle(15))
        await asyncio.sleep(0.03)
        agent.enqueue_user_text("第二轮任务")
        self.assertTrue(await agent.wait_idle(15))
        await asyncio.sleep(0.05)
        self.assertEqual(len(calls), 2)
        second_text = self._text_parts(calls[1])
        self.assertIn("第一轮任务", second_text)
        self.assertIn("第二轮任务", second_text)
        rows = self.h.history.list_history()
        self.assertEqual(len(rows), 2)
        self.assertTrue(all(r["status"] == "done" for r in rows))

    async def test_reflection_invalid_json_is_retried_once(self):
        script = {
            "fast": [native(tool_call("d1", "desktop", {"action": "done", "text": "完成"}))],
            "slow": ["not valid json", DONE_SLOW],
        }
        agent = await self.boot(script)
        slow_calls: list[list] = []
        orig_next = self.h.fake.next_response

        def spy_next(messages, label=None):
            if label == "slow":
                slow_calls.append([dict(m) for m in messages])
            return orig_next(messages, label)

        self.h.fake.next_response = spy_next
        agent.enqueue_user_text("做个任务")
        self.assertTrue(await agent.wait_idle(15))
        await asyncio.sleep(0.05)
        self.assertEqual(len(slow_calls), 2)
        self.assertEqual(agent.state, "idle")
        self.assertEqual(self.h.history.list_history()[0]["status"], "done")
        asst = [
            e["text"]
            for e in self.h.events
            if e["type"] == "transcript" and e["role"] == "assistant" and not e["partial"]
        ]
        self.assertEqual(asst, ["完成"])


if __name__ == "__main__":
    unittest.main()
