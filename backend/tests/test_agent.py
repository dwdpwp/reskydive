"""Agent loop tests (fake LLM, synthetic screen, dry-run input; no network/mic)."""

from __future__ import annotations

import asyncio
import time
import unittest
from pathlib import Path
from unittest import mock

from app.agent import Agent
from app.screen import SyntheticScreen
from tests import util
from tests.util import DONE_SLOW, AgentHarness


def _event_texts(events):
    out = []
    for e in events:
        if e.get("type") == "transcript":
            content = e.get("text", "")
        elif e.get("type") == "notice":
            content = e.get("message", "")
        else:
            continue
        out.append((e["type"], e.get("role"), e.get("partial"), content))
    return out


class AgentTests(unittest.IsolatedAsyncioTestCase):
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

    def spy_messages(self):
        seen = []
        orig = self.h.fake.next_response

        def spy(messages, label=None):
            seen.append((label, [dict(m) for m in messages]))
            return orig(messages, label)

        self.h.fake.next_response = spy
        return seen

    @staticmethod
    def _prompt_text(messages) -> str:
        parts = []
        for m in messages:
            content = m.get("content")
            if isinstance(content, str):
                parts.append(content)
            elif isinstance(content, list):
                for p in content:
                    if isinstance(p, dict) and p.get("type") == "text":
                        parts.append(str(p.get("text", "")))
        return "\n".join(parts)

    async def _wait_for(self, predicate, timeout: float = 5.0) -> bool:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while loop.time() < deadline:
            if predicate():
                return True
            await asyncio.sleep(0.01)
        return predicate()

    # ------------------------------------------------------------------ tests

    async def test_normal_turn_say_click_done_reflect_history(self):
        script = {
            "fast": ['say "好的，我来帮你。"\nclick 640 360', 'done "完成"'],
            "slow": [DONE_SLOW],
        }
        agent = await self.boot(script)
        agent.enqueue_user_text("打开记事本")
        self.assertTrue(await agent.wait_idle(10), "turn did not finish")
        await asyncio.sleep(0.05)

        events = self.h.events
        # voice/assistant transcripts
        user_final = [e for e in events if e["type"] == "transcript" and e["role"] == "user" and not e["partial"]]
        asst_final = [e for e in events if e["type"] == "transcript" and e["role"] == "assistant" and not e["partial"]]
        self.assertEqual([e["text"] for e in user_final], ["打开记事本"])
        self.assertEqual([e["text"] for e in asst_final], ["好的，我来帮你。"])
        self.assertRegex(user_final[0]["id"], r"^u\d+$")
        self.assertRegex(asst_final[0]["id"], r"^a\d+$")

        # action events: click running -> done
        click_events = [e for e in events if e["type"] == "action" and e.get("verb") == "click"]
        self.assertGreaterEqual(len(click_events), 2)
        self.assertEqual(click_events[0]["status"], "running")
        self.assertEqual(click_events[-1]["status"], "done")
        self.assertEqual(click_events[-1]["command"], "click 640 360")
        self.assertRegex(click_events[-1]["id"], r"^act\d+$")

        # cursor overlay emitted before the click, in physical pixels
        cursors = [e for e in events if e["type"] == "overlay" and e["op"].get("op") == "cursor"]
        self.assertTrue(any(c["op"]["x"] == 640 and c["op"]["y"] == 360 and c["op"]["kind"] == "click" for c in cursors))

        # the dry-run input saw the click
        self.assertEqual(self.h.input.calls, [("click", 640, 360, "left")])

        # slow reflect was called once
        slow_calls = [c for c in self.h.fake.calls if c["label"] == "slow"]
        self.assertEqual(len(slow_calls), 1)

        # final state idle, state events saw working then idle
        self.assertEqual(agent.state, "idle")
        self.assertEqual(agent.state_event()["state"], "idle")
        states = [e["state"] for e in events if e["type"] == "state"]
        self.assertIn("working", states)
        self.assertEqual(states[-1], "idle")

        # history: one finished session with messages, actions and screenshots
        rows = self.h.history.list_history()
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["status"], "done")
        self.assertEqual(row["steps"], 1)
        self.assertEqual(row["userText"], "打开记事本")
        self.assertEqual(row["assistantText"], "好的，我来帮你。")
        self.assertIn("打开记事本", row["title"])
        detail = self.h.history.get_detail(row["id"])
        self.assertEqual([m["role"] for m in detail["messages"]], ["user", "assistant"])
        self.assertEqual([a["command"] for a in detail["actions"]], ["click 640 360"])
        self.assertEqual(detail["actions"][0]["status"], "done")
        # screenshots written: 2 steps -> 2 jpgs
        shots = list((Path(self.tmp) / "screenshots").rglob("*.jpg"))
        self.assertEqual(len(shots), 2)

    async def test_default_fake_script_without_script_file(self):
        # harness always writes a script file; an empty script falls back to builtin defaults
        agent = await self.boot()
        agent.enqueue_user_text("随便做点什么")
        self.assertTrue(await agent.wait_idle(10))
        await asyncio.sleep(0.05)
        # default first response: say + click + done
        self.assertEqual(self.h.input.calls, [("click", 640, 360, "left")])
        asst = [e["text"] for e in self.h.events if e["type"] == "transcript" and e["role"] == "assistant" and not e["partial"]]
        self.assertEqual(asst, ["好的，我来帮你。"])
        self.assertEqual(agent.state, "idle")
        self.assertEqual(self.h.history.list_history()[0]["status"], "done")

    async def test_reflection_disabled_done_speaks_without_slow(self):
        script = {"fast": ['done "完成"'], "slow": [DONE_SLOW]}
        agent = await self.boot(script, brain={"reflection": False})
        agent.enqueue_user_text("整理桌面")
        self.assertTrue(await agent.wait_idle(10))
        await asyncio.sleep(0.05)
        self.assertEqual([c for c in self.h.fake.calls if c["label"] == "slow"], [])
        asst = [e["text"] for e in self.h.events if e["type"] == "transcript" and e["role"] == "assistant" and not e["partial"]]
        self.assertEqual(asst, ["完成"])
        self.assertEqual(self.h.history.list_history()[0]["status"], "done")
        self.assertEqual(self.h.history.list_history()[0]["assistantText"], "完成")
        self.assertEqual(self.h.input.calls, [])

    async def test_done_plan_continue_then_complete(self):
        script = {
            "fast": ['done "阶段一"', "click 100 100", 'done "完成"'],
            "slow": [
                '{"task_completed": false, "should_continue": true, "next_action_plan": "Click the button at 100 100."}',
                DONE_SLOW,
            ],
        }
        agent = await self.boot(script)
        agent.enqueue_user_text("继续任务")
        self.assertTrue(await agent.wait_idle(10))
        await asyncio.sleep(0.05)
        self.assertEqual(len([c for c in self.h.fake.calls if c["label"] == "fast"]), 3)
        self.assertEqual(len([c for c in self.h.fake.calls if c["label"] == "slow"]), 2)
        self.assertEqual(self.h.input.calls, [("click", 100, 100, "left")])
        asst = [e["text"] for e in self.h.events if e["type"] == "transcript" and e["role"] == "assistant" and not e["partial"]]
        self.assertEqual(asst, ["完成"])
        row = self.h.history.list_history()[0]
        self.assertEqual(row["status"], "done")
        self.assertEqual(row["steps"], 1)

    async def test_escalate_directly_reflects(self):
        script = {
            "fast": ['escalate "卡住了"', 'done "完成"'],
            "slow": [
                '{"task_completed": false, "should_continue": true, "next_action_plan": "Try another approach."}',
                DONE_SLOW,
            ],
        }
        agent = await self.boot(script)
        agent.enqueue_user_text("完成任务")
        self.assertTrue(await agent.wait_idle(10))
        await asyncio.sleep(0.05)
        self.assertEqual(len([c for c in self.h.fake.calls if c["label"] == "slow"]), 2)
        self.assertEqual(len([c for c in self.h.fake.calls if c["label"] == "fast"]), 2)
        self.assertEqual(self.h.history.list_history()[0]["status"], "done")
        asst = [e["text"] for e in self.h.events if e["type"] == "transcript" and e["role"] == "assistant" and not e["partial"]]
        self.assertEqual(asst, ["完成"])

    async def test_overlay_events(self):
        script = {
            "fast": ['pen 100 100 200 200 color=sky\ncaption "你好" 1000\ndone "完成"'],
            "slow": [DONE_SLOW],
        }
        agent = await self.boot(script)
        agent.enqueue_user_text("标注一下")
        self.assertTrue(await agent.wait_idle(10))
        await asyncio.sleep(0.05)
        overlays = [e for e in self.h.events if e["type"] == "overlay"]
        ops = [e["op"] for e in overlays]
        pen = next(o for o in ops if o["op"] == "pen")
        self.assertEqual(pen["points"], [[100, 100], [200, 200]])
        self.assertEqual(pen["color"], "sky")
        self.assertEqual(pen["width"], 6)
        self.assertEqual(pen["ttl"], 60000)
        cap = next(o for o in ops if o["op"] == "caption")
        self.assertEqual(cap["text"], "你好")
        self.assertEqual(cap["ttl"], 1000)
        # overlay-only steps never touch the input backend
        self.assertEqual(self.h.input.calls, [])
        row = self.h.history.list_history()[0]
        self.assertEqual(row["status"], "done")
        self.assertEqual(row["steps"], 0)
        asst = [e["text"] for e in self.h.events if e["type"] == "transcript" and e["role"] == "assistant" and not e["partial"]]
        self.assertEqual(asst, ["完成"])

    async def test_ask_allow_executes_gated_action(self):
        script = {
            "fast": ['ask "允许我点击吗？"\nclick 640 360', 'done "完成"'],
            "slow": [DONE_SLOW],
        }
        agent = await self.boot(script)
        agent.enqueue_user_text("点击按钮")
        self.assertTrue(await self._wait_for(lambda: any(e["type"] == "approval" for e in self.h.events)))
        event = next(e for e in self.h.events if e["type"] == "approval")
        self.assertTrue(event["id"].startswith("ap"))
        self.assertEqual(event["title"], "需要你确认")
        self.assertEqual(event["message"], "允许我点击吗？")
        self.assertEqual(event["detail"], "click 640 360")
        self.assertEqual(agent.state, "approval")
        # nothing was clicked while waiting
        self.assertEqual(self.h.input.calls, [])
        agent.handle_message({"type": "approval_response", "id": event["id"], "allow": True})
        self.assertTrue(await agent.wait_idle(10))
        await asyncio.sleep(0.05)
        self.assertEqual(self.h.input.calls, [("click", 640, 360, "left")])
        self.assertEqual(agent.state, "idle")
        detail = self.h.history.get_detail(agent.session_id)
        self.assertEqual([a["command"] for a in detail["actions"]], ['ask "允许我点击吗？"', "click 640 360"])
        self.assertEqual(detail["actions"][0]["status"], "done")
        self.assertEqual(detail["actions"][1]["status"], "done")
        self.assertEqual(detail["session"]["status"], "done")
        asst = [e["text"] for e in self.h.events if e["type"] == "transcript" and e["role"] == "assistant" and not e["partial"]]
        self.assertEqual(asst, ["完成"])

    async def test_ask_deny_skips_action_and_injects_declined(self):
        script = {
            "fast": ['ask "允许我点击吗？"\nclick 640 360', 'done "好的，已取消"'],
            "slow": [DONE_SLOW],
        }
        agent = await self.boot(script)
        seen = self.spy_messages()
        agent.enqueue_user_text("点击按钮")
        self.assertTrue(await self._wait_for(lambda: any(e["type"] == "approval" for e in self.h.events)))
        event = next(e for e in self.h.events if e["type"] == "approval")
        agent.handle_message({"type": "approval_response", "id": event["id"], "allow": False})
        self.assertTrue(await agent.wait_idle(10))
        await asyncio.sleep(0.05)
        self.assertEqual(self.h.input.calls, [])
        click_events = [e for e in self.h.events if e["type"] == "action" and e.get("verb") == "click"]
        self.assertEqual(len(click_events), 1)
        self.assertEqual(click_events[0]["status"], "skipped")
        self.assertEqual(click_events[0]["detail"], "用户拒绝了操作")
        asst = [e["text"] for e in self.h.events if e["type"] == "transcript" and e["role"] == "assistant" and not e["partial"]]
        self.assertEqual(asst, ["好的，已取消"])
        # the next fast prompt contained the declined injection
        fast_prompts = [self._prompt_text(m) for label, m in seen if label == "fast"]
        self.assertTrue(any("User declined the action." in p for p in fast_prompts), fast_prompts)
        detail = self.h.history.get_detail(agent.session_id)
        self.assertEqual(detail["actions"][0]["status"], "failed")
        self.assertEqual(detail["session"]["status"], "done")

    async def test_ask_timeout_auto_denies(self):
        script = {
            "fast": ['ask "允许吗？"\nclick 640 360', 'done "超时了"'],
            "slow": [DONE_SLOW],
        }
        agent = await self.boot(script)
        with mock.patch("app.agent.APPROVAL_TIMEOUT_S", 0.15):
            agent.enqueue_user_text("点击按钮")
            self.assertTrue(await agent.wait_idle(10))
        await asyncio.sleep(0.05)
        self.assertEqual(self.h.input.calls, [])
        notices = [e for e in self.h.events if e["type"] == "notice"]
        self.assertTrue(any("确认超时，已自动拒绝。" in n["message"] for n in notices))
        click_events = [e for e in self.h.events if e["type"] == "action" and e.get("verb") == "click"]
        self.assertEqual(click_events[0]["status"], "skipped")
        asst = [e["text"] for e in self.h.events if e["type"] == "transcript" and e["role"] == "assistant" and not e["partial"]]
        self.assertEqual(asst, ["超时了"])
        self.assertEqual(self.h.history.list_history()[0]["status"], "done")

    async def test_stop_during_approval_clears_pending_and_returns_idle(self):
        script = {
            "fast": ['ask "允许我点击吗？"\nclick 640 360', 'done "完成"'],
            "slow": [DONE_SLOW],
        }
        agent = await self.boot(script)
        agent.enqueue_user_text("点击按钮")
        self.assertTrue(await self._wait_for(lambda: any(e["type"] == "approval" for e in self.h.events)))
        agent.handle_message({"type": "stop"})
        self.assertTrue(await agent.wait_idle(5))
        await asyncio.sleep(0.05)
        self.assertEqual(agent.state, "idle")
        self.assertIsNone(agent._pending_approval)
        self.assertEqual(self.h.input.calls, [])
        rows = self.h.history.list_history()
        self.assertEqual(rows[0]["status"], "stopped")
        # no click followed the stop
        click_events = [e for e in self.h.events if e["type"] == "action" and e.get("verb") == "click"]
        self.assertEqual(click_events, [])

    async def test_stop_cancels_running_wait_action(self):
        script = {"fast": ["wait 5000"], "slow": [DONE_SLOW]}
        agent = await self.boot(script)
        agent.enqueue_user_text("等一会儿")
        self.assertTrue(
            await self._wait_for(
                lambda: any(
                    e["type"] == "action" and e.get("verb") == "wait" and e.get("status") == "running"
                    for e in self.h.events
                )
            )
        )
        started = asyncio.get_running_loop().time()
        agent.handle_message({"type": "stop"})
        self.assertTrue(await agent.wait_idle(5))
        elapsed = asyncio.get_running_loop().time() - started
        self.assertLess(elapsed, 2.0)
        self.assertEqual(agent.state, "idle")
        self.assertEqual(self.h.history.list_history()[0]["status"], "stopped")

    async def test_steer_injects_into_next_step(self):
        script = {"fast": ["wait 600", 'say "收到调整"\ndone "完成"'], "slow": [DONE_SLOW]}
        agent = await self.boot(script)
        seen = self.spy_messages()
        agent.enqueue_user_text("原任务")
        self.assertTrue(
            await self._wait_for(
                lambda: any(
                    e["type"] == "action" and e.get("verb") == "wait" and e.get("status") == "running"
                    for e in self.h.events
                )
            )
        )
        agent.enqueue_user_text("改成打开计算器")
        self.assertTrue(
            await self._wait_for(
                lambda: any(
                    e["type"] == "transcript"
                    and e["role"] == "user"
                    and not e["partial"]
                    and e["text"] == "改成打开计算器"
                    for e in self.h.events
                )
            )
        )
        self.assertTrue(await agent.wait_idle(10))
        await asyncio.sleep(0.05)
        self.assertEqual(agent.state, "idle")
        users = [
            e["text"]
            for e in self.h.events
            if e["type"] == "transcript" and e["role"] == "user" and not e["partial"]
        ]
        self.assertEqual(users, ["原任务", "改成打开计算器"])
        fast_prompts = [self._prompt_text(m) for label, m in seen if label == "fast"]
        self.assertEqual(len(fast_prompts), 2)
        self.assertIn("改成打开计算器", fast_prompts[1])
        self.assertNotIn("改成打开计算器", fast_prompts[0])
        asst = [e["text"] for e in self.h.events if e["type"] == "transcript" and e["role"] == "assistant" and not e["partial"]]
        self.assertEqual(asst, ["收到调整"])
        detail = self.h.history.get_detail(agent.session_id)
        self.assertEqual([m["role"] for m in detail["messages"]], ["user", "user", "assistant"])
        self.assertEqual(detail["session"]["status"], "done")
        # the wait action ran to completion (steering does not kill actions)
        wait_events = [e for e in self.h.events if e["type"] == "action" and e.get("verb") == "wait"]
        self.assertEqual(wait_events[-1]["status"], "done")

    async def test_max_steps_notice_and_failed(self):
        script = {"fast": ["wait 5", "wait 5", "wait 5", "wait 5"], "slow": [DONE_SLOW]}
        agent = await self.boot(script, brain={"maxSteps": 2, "reflection": False})
        agent.enqueue_user_text("永远做不完")
        self.assertTrue(await agent.wait_idle(10))
        await asyncio.sleep(0.05)
        notices = [e["message"] for e in self.h.events if e["type"] == "notice"]
        self.assertTrue(any("已达到最大步数限制（2）" in n for n in notices), notices)
        self.assertEqual(len([c for c in self.h.fake.calls if c["label"] == "fast"]), 2)
        self.assertEqual(self.h.history.list_history()[0]["status"], "failed")
        self.assertEqual(agent.state, "idle")

    async def test_consecutive_failures_pause(self):
        script = {"fast": ["click 5000 5000"] * 6, "slow": [DONE_SLOW]}
        agent = await self.boot(script, brain={"reflection": False})
        agent.enqueue_user_text("点不存在的按钮")
        self.assertTrue(await agent.wait_idle(10))
        await asyncio.sleep(0.05)
        notices = [e["message"] for e in self.h.events if e["type"] == "notice"]
        self.assertTrue(any("连续 5 次操作失败，已暂停。" in n for n in notices), notices)
        self.assertEqual(len([e for e in self.h.events if e["type"] == "action" and e.get("status") == "failed"]), 5)
        self.assertEqual(len([c for c in self.h.fake.calls if c["label"] == "fast"]), 5)
        self.assertEqual(self.h.history.list_history()[0]["status"], "failed")
        self.assertEqual(self.h.input.calls, [])

    async def test_watch_and_unwatch_tool_commands(self):
        script = {
            "fast": ['watch "桌面出现错误弹窗"', 'done "已开启监控"', "unwatch", 'done "已取消"'],
            "slow": [DONE_SLOW, DONE_SLOW],
        }
        agent = await self.boot(script)
        prompts: list[tuple[str, list[dict]]] = []
        orig = self.h.fake.next_response

        def spy(messages, label):
            prompts.append((label, [dict(m) for m in messages]))
            return orig(messages, label)

        self.h.fake.next_response = spy  # type: ignore[method-assign]
        agent.enqueue_user_text("盯着屏幕")
        self.assertTrue(await agent.wait_idle(10))
        await asyncio.sleep(0.05)
        self.assertEqual(agent.watch_condition, "桌面出现错误弹窗")
        fast_prompts = [p for label, p in prompts if label == "fast"]
        self.assertGreaterEqual(len(fast_prompts), 2)
        step2_text = "\n".join(str(m.get("content", "")) for m in fast_prompts[1])
        self.assertIn("Watch condition set: 桌面出现错误弹窗", step2_text)
        self.assertIn("proactive monitoring is currently disabled", step2_text)
        asst = [e["text"] for e in self.h.events if e["type"] == "transcript" and e["role"] == "assistant" and not e["partial"]]
        self.assertEqual(asst, ["已开启监控"])

        agent.enqueue_user_text("取消监控")
        self.assertTrue(await agent.wait_idle(10))
        await asyncio.sleep(0.05)
        self.assertEqual(agent.watch_condition, "")
        fast_prompts = [p for label, p in prompts if label == "fast"]
        self.assertGreaterEqual(len(fast_prompts), 4)
        turn2_step2_text = "\n".join(str(m.get("content", "")) for m in fast_prompts[3])
        self.assertIn("Watch condition cleared.", turn2_step2_text)
        asst = [e["text"] for e in self.h.events if e["type"] == "transcript" and e["role"] == "assistant" and not e["partial"]]
        self.assertEqual(asst, ["已开启监控", "已取消"])
        self.assertEqual(len(self.h.history.list_history()), 2)

    async def test_locked_state_locks_and_auto_unlocks_on_user_text(self):
        script = {"fast": ['done "完成"'], "slow": [DONE_SLOW]}
        agent = await self.boot(script)
        agent._last_activity = time.time() - 601
        agent._check_inactivity()
        self.assertEqual(agent.state, "locked")
        self.assertTrue(
            await self._wait_for(
                lambda: any(
                    e["type"] == "notice" and "已闲置 10 分钟，已锁定" in e["message"] for e in self.h.events
                )
            )
        )
        # a user task auto-unlocks and runs
        agent.enqueue_user_text("打开记事本")
        self.assertTrue(await agent.wait_idle(10))
        await asyncio.sleep(0.05)
        notices = [e["message"] for e in self.h.events if e["type"] == "notice"]
        self.assertTrue(any("已从闲置锁定恢复" in n for n in notices), notices)
        self.assertEqual(agent.state, "idle")
        self.assertEqual(self.h.history.list_history()[0]["status"], "done")
        users = [e["text"] for e in self.h.events if e["type"] == "transcript" and e["role"] == "user" and not e["partial"]]
        self.assertEqual(users, ["打开记事本"])

    async def test_unlock_message_returns_to_idle(self):
        script = {"fast": ['done "完成"'], "slow": [DONE_SLOW]}
        agent = await self.boot(script)
        agent._last_activity = time.time() - 601
        agent._check_inactivity()
        self.assertEqual(agent.state, "locked")
        agent.handle_message({"type": "unlock"})
        self.assertTrue(await self._wait_for(lambda: agent.state == "idle"))
        await asyncio.sleep(0.05)
        notices = [e["message"] for e in self.h.events if e["type"] == "notice"]
        self.assertFalse(any("已从闲置锁定恢复" in n for n in notices))
        self.assertEqual(self.h.history.list_history(), [])
        # a later task still works normally
        agent.enqueue_user_text("正常任务")
        self.assertTrue(await agent.wait_idle(10))
        self.assertEqual(self.h.history.list_history()[0]["status"], "done")

    async def test_proactive_watch_notifies_and_clears_condition(self):
        script = {
            "fast": ['done "完成"'],
            "slow": [DONE_SLOW],
            "watch": ['{"notify": true, "say": "弹窗出现了"}'],
        }
        screen = SyntheticScreen()
        agent = await self.boot(script, brain={"proactiveWatch": True, "watchIntervalS": 1}, screen=screen)
        await agent._handle_tool("watch", {"condition": "屏幕出现错误弹窗"})
        self.assertEqual(agent.watch_condition, "屏幕出现错误弹窗")
        # first tick only records the baseline
        await agent._proactive_tick(force=True)
        self.assertEqual(agent.watch_condition, "屏幕出现错误弹窗")
        self.assertEqual(screen.preview_count, 1)
        # big change between successive previews -> single-shot notify
        screen.watch_alternate = True
        await agent._proactive_tick(force=True)
        await asyncio.sleep(0.05)
        self.assertTrue(any(c["label"] == "watch" for c in self.h.fake.calls), self.h.fake.calls)
        asst = [e["text"] for e in self.h.events if e["type"] == "transcript" and e["role"] == "assistant" and not e["partial"]]
        self.assertIn("弹窗出现了", asst)
        notices = [e["message"] for e in self.h.events if e["type"] == "notice"]
        self.assertTrue(any("监控条件已触发：屏幕出现错误弹窗" in n for n in notices), notices)
        self.assertEqual(agent.watch_condition, "")
        self.assertEqual(agent.state, "idle")

    async def test_proactive_watch_disabled_does_not_check(self):
        screen = SyntheticScreen()
        agent = await self.boot({"fast": [], "slow": [], "watch": []}, screen=screen)
        await agent._handle_tool("watch", {"condition": "出现弹窗"})
        await agent._proactive_tick(force=True)
        self.assertEqual(screen.preview_count, 0)

    async def test_screen_capture_failure_fails_turn(self):
        screen = SyntheticScreen()
        screen.fail_capture = True
        script = {"fast": ['done "完成"'], "slow": [DONE_SLOW]}
        agent = await self.boot(script, screen=screen)
        agent.enqueue_user_text("截个图")
        self.assertTrue(await agent.wait_idle(10))
        await asyncio.sleep(0.05)
        self.assertEqual(self.h.history.list_history()[0]["status"], "failed")
        notices = [e["message"] for e in self.h.events if e["type"] == "notice"]
        self.assertTrue(any("屏幕采集失败" in n for n in notices), notices)
        errors = [e for e in self.h.events if e["type"] == "error"]
        self.assertTrue(any("屏幕采集失败" in e["message"] for e in errors))
        self.assertEqual(agent.state, "idle")


if __name__ == "__main__":
    unittest.main()
