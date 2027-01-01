"""Tests for v0.5.1 runtime integration: TTS gate, early partial, prefill,
proactive turn, clear_conversation, wake word, and InputGuard wiring."""

from __future__ import annotations

import asyncio
import unittest
from types import SimpleNamespace

from app.agent import Agent
from app.input_guard import TargetChanged
from app.proactive import WatchTrigger
from app.screen import SyntheticScreen
from app.server import apply_wake_word
from tests import util
from tests.util import DONE_SLOW, AgentHarness


class _FakeVoice:
    def __init__(self) -> None:
        self.events: list[tuple[bool, str]] = []

    def set_external_playback(self, active: bool, *, reason: str = "tts") -> None:
        self.events.append((bool(active), reason))


class _FakeTTS:
    def __init__(self) -> None:
        self.stop_calls = 0
        self.spoke: list[str] = []

    async def stop(self) -> None:
        self.stop_calls += 1

    async def speak(self, text: str) -> None:
        self.spoke.append(text)


class _StubLLM:
    def __init__(self) -> None:
        self.complete_calls: list[tuple[list[dict], dict]] = []
        self.fake = False

    async def complete(self, messages, **kwargs):
        self.complete_calls.append((list(messages), dict(kwargs)))
        return SimpleNamespace(content="", tool_calls=[])


class _FakeInputGuard:
    def __init__(self, *, fail_before: bool = False) -> None:
        self.is_supported = True
        self.fail_before = fail_before
        self.begun = 0
        self.ended = 0
        self.before_calls = 0

    def capture_target(self):
        return {"target": "demo"}

    def begin_batch(self, snapshot, actions=None):
        self.begun += 1

    def before_action(self, action=None, *, frame=None):
        self.before_calls += 1
        if self.fail_before:
            raise TargetChanged("target changed (test)")

    def after_action(self, action=None):
        pass

    def end_batch(self):
        self.ended += 1


class RuntimeIntegrationTests(unittest.IsolatedAsyncioTestCase):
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

    async def boot(self, script=None, *, brain=None, config_sections=None, screen=None) -> Agent:
        agent = self.h.build(
            script or {}, brain=brain, screen=screen or SyntheticScreen(), config_sections=config_sections
        )
        self.agent = agent
        await agent.start()
        self._started = True
        return agent

    async def test_tts_gate_mutes_for_the_duration_of_speech(self):
        agent = await self.boot()
        voice = _FakeVoice()
        tts = _FakeTTS()
        agent._voice = voice
        agent._tts = tts
        await agent._speak_text("hello")
        self.assertEqual(tts.spoke, ["hello"])
        self.assertEqual(voice.events, [(True, "tts"), (False, "tts")])

        # Nested gates only flip the actual voice state once.
        voice.events.clear()
        agent._voice_playback_gate(True)
        agent._voice_playback_gate(True)
        agent._voice_playback_gate(False)
        agent._voice_playback_gate(False)
        self.assertEqual(voice.events, [(True, "tts"), (False, "tts")])

    async def test_stop_tts_awaits_client_stop_and_cancels_task(self):
        agent = await self.boot()
        tts = _FakeTTS()
        agent._tts = tts
        agent._tts_task = asyncio.create_task(asyncio.sleep(30))
        task = agent._tts_task
        await agent._stop_tts()
        self.assertEqual(tts.stop_calls, 1)
        self.assertTrue(task.cancelled() or task.done())
        self.assertIsNone(agent._tts_task)

    async def test_prefill_uses_stable_context_system_and_tools(self):
        agent = await self.boot()
        agent.fake_mode = False
        stub = _StubLLM()
        agent.llm = stub
        agent.context.add_user("hello")
        agent.context.needs_prefill = True
        await agent._prefill_context()
        self.assertEqual(len(stub.complete_calls), 1)
        messages, kwargs = stub.complete_calls[0]
        self.assertEqual(messages[0]["role"], "system")
        self.assertTrue(messages[0]["content"])
        self.assertIn("tools", kwargs)
        self.assertEqual(kwargs.get("label"), "fast")
        self.assertFalse(agent.context.needs_prefill)
        self.assertEqual(agent.context.prefill_count, 1)

    async def test_clear_conversation_resets_context_and_steering(self):
        agent = await self.boot()
        agent.context.add_user("old task")
        agent.session_id = "s-old"
        agent._pending_steers.append("late steer")
        agent.clear_conversation()
        self.assertEqual(agent.context.messages(), [])
        self.assertIsNone(agent.session_id)
        self.assertEqual(agent._pending_steers, [])
        self.assertEqual(agent.context.snapshot()[0]["role"], "system")

    async def test_early_partial_starts_turn_only_when_enabled(self):
        disabled = await self.boot(script={"fast": ['done "ok"'], "slow": [DONE_SLOW]})
        disabled.publish_user_partial("帮我打开记事本应用程序")
        await asyncio.sleep(0.15)
        self.assertIsNone(disabled.session_id)
        await disabled.shutdown()
        self._started = False
        self.h.close()
        # rebuild a fresh harness for the enabled case
        self.tmp = util.new_tmp()
        self.env = util.EnvGuard()
        util.isolated_env(self.tmp)
        self.h = AgentHarness(self.tmp, self.env)
        agent = await self.boot(
            script={"fast": ['done "ok"'], "slow": [DONE_SLOW]},
            config_sections={"voice": {"earlyPartial": True}},
        )
        agent.publish_user_partial("帮我打开记事本应用程序")
        self.assertEqual(agent._early_partial_started, True)
        self.assertTrue(await agent.wait_idle(8.0))
        self.assertIsNotNone(agent.session_id)

    async def test_proactive_trigger_starts_hidden_turn_when_idle(self):
        agent = await self.boot(script={"fast": ['done "ok"'], "slow": [DONE_SLOW]})
        agent.config.update({"brain": {"proactiveScreenWatch": True}})
        self.assertTrue(agent._can_proactive_watch())
        frame = await agent.screen.capture()
        await agent._on_proactive_change(WatchTrigger(frame=frame, ratio=0.42, at=0.0))
        self.assertTrue(await agent.wait_idle(8.0))
        self.assertIsNotNone(agent.session_id)
        # No user-facing final transcript was emitted for the hidden request.
        self.assertFalse(
            any(
                e.get("type") == "transcript" and e.get("role") == "user" and not e.get("partial")
                for e in self.h.events
            )
        )

    async def test_input_guard_blocks_ui_action_and_ends_batch(self):
        agent = await self.boot(script={"fast": ["click 10 10", 'done "ok"'], "slow": [DONE_SLOW]})
        guard = _FakeInputGuard(fail_before=True)
        agent.input_guard = guard
        agent._input_guard_injected = True
        agent.handle_message({"type": "user_text", "text": "click the button"})
        self.assertTrue(await agent.wait_idle(10.0))
        self.assertEqual(self.h.input.calls, [], "blocked UI action must not reach the executor")
        self.assertEqual(guard.begun, 1)
        self.assertEqual(guard.ended, 1)
        self.assertTrue(any(e.get("type") == "notice" and "输入安全" in str(e.get("message")) for e in self.h.events))

    async def test_input_guard_allows_ui_action_when_target_holds(self):
        agent = await self.boot(script={"fast": ["click 10 10", 'done "ok"'], "slow": [DONE_SLOW]})
        guard = _FakeInputGuard(fail_before=False)
        agent.input_guard = guard
        agent._input_guard_injected = True
        agent.handle_message({"type": "user_text", "text": "click the button"})
        self.assertTrue(await agent.wait_idle(10.0))
        self.assertTrue(guard.begun >= 1)
        self.assertTrue(self.h.input.calls, "UI action should execute when the input guard allows it")
        self.assertEqual(guard.ended, 1)


class WakeWordTests(unittest.TestCase):
    def test_empty_wake_word_passes_through(self):
        self.assertEqual(apply_wake_word("  open notepad ", ""), "open notepad")

    def test_wake_word_strips_punctuation_and_case(self):
        self.assertEqual(apply_wake_word("Hey, Reskydive! open notepad", "hey reskydive"), "open notepad")
        self.assertEqual(apply_wake_word("你好，Reskydive，打开记事本", "你好Reskydive"), "打开记事本")

    def test_non_matching_or_only_wake_word_is_ignored(self):
        self.assertEqual(apply_wake_word("open notepad", "hey reskydive"), "")
        self.assertEqual(apply_wake_word("hey reskydive", "hey reskydive"), "")
        self.assertEqual(apply_wake_word("", "hey reskydive"), "")


if __name__ == "__main__":
    unittest.main()
