"""Shared helpers for the Reskydive backend unit tests.

Tests never touch the network, the microphone, the clipboard or the real
mouse/keyboard: the LLM is the deterministic FakeBackend, screen captures come
from SyntheticScreen and input goes to DryRunInput.
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path
from typing import Any


def remove_tree(path: str | Path) -> None:
    """Best-effort rmtree with retries for Windows file-handle release races."""
    target = Path(path)
    for _ in range(15):
        if not target.exists():
            return
        try:
            shutil.rmtree(target)
            return
        except OSError:
            time.sleep(0.15)
    shutil.rmtree(target, ignore_errors=True)


BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.actions import DryRunInput, Executor  # noqa: E402
from app.agent import Agent  # noqa: E402
from app.config import ConfigStore  # noqa: E402
from app.history import HistoryStore  # noqa: E402
from app.llm import FakeBackend  # noqa: E402
from app.screen import SyntheticScreen  # noqa: E402

ENV_KEYS = (
    "RESKYDIVE_FAKE_LLM",
    "RESKYDIVE_FAKE_SCRIPT",
    "RESKYDIVE_FAKE_SCREEN",
    "RESKYDIVE_DRY_RUN",
    "RESKYDIVE_DISABLE_VOICE",
    "RESKYDIVE_DATA_DIR",
    "RESKYDIVE_LLM_API_KEY",
    "RESKYDIVE_LLM_BASE_URL",
    "RESKYDIVE_LLM_MODEL",
    "RESKYDIVE_IMPORT_SETTINGS",
    "RESKYDIVE_IMPORT_ENV_FILE",
    "RESKYDIVE_NO_EXIT",
    "RESKYDIVE_SENSEVOICE_DIR",
    "RESKYDIVE_SILERO_PATH",
    "LOCALAPPDATA",
    "APPDATA",
    "USERPROFILE",
)


class EnvGuard:
    """Snapshot/restore environment variables around a test."""

    def __init__(self) -> None:
        self._saved = {k: os.environ.get(k) for k in ENV_KEYS}

    def restore(self) -> None:
        for key, value in self._saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def isolated_env(data_dir: str, **extra: str) -> None:
    """Point every external data source at temp locations."""
    os.environ["RESKYDIVE_FAKE_LLM"] = "1"
    os.environ["RESKYDIVE_DISABLE_VOICE"] = "1"
    os.environ["RESKYDIVE_DATA_DIR"] = data_dir
    os.environ["RESKYDIVE_IMPORT_SETTINGS"] = str(Path(data_dir) / "no-such-settings.json")
    os.environ["RESKYDIVE_IMPORT_ENV_FILE"] = str(Path(data_dir) / "no-such.env")
    # Never touch the real user data folder during tests.
    os.environ["LOCALAPPDATA"] = str(Path(data_dir) / "_localappdata")
    os.environ["APPDATA"] = str(Path(data_dir) / "_appdata")
    os.environ["USERPROFILE"] = str(Path(data_dir) / "_home")
    for key, value in extra.items():
        os.environ[key] = value


def write_config(tmp: str, **sections: Any) -> None:
    """Pre-seed config.json with a dummy key and local endpoint."""
    base: dict[str, Any] = {
        "llm": {"apiKey": "sk-test-unit", "baseUrl": "http://127.0.0.1:9/v1", "model": "fake-model"}
    }
    for name, value in sections.items():
        if isinstance(value, dict) and isinstance(base.get(name), dict):
            base[name].update(value)
        else:
            base[name] = value
    (Path(tmp) / "config.json").write_text(json.dumps(base), encoding="utf-8")


def write_script(tmp: str, script: dict[str, Any], name: str = "script.json") -> str:
    path = Path(tmp) / name
    path.write_text(json.dumps(script, ensure_ascii=False), encoding="utf-8")
    return str(path)


class AgentHarness:
    """Builds a fake Agent + fake services in a temp data directory."""

    def __init__(self, tmp: str, env: EnvGuard) -> None:
        self.tmp = tmp
        self.env = env
        self.config: ConfigStore | None = None
        self.history: HistoryStore | None = None
        self.agent: Agent | None = None
        self.screen: SyntheticScreen | None = None
        self.input = DryRunInput()
        self.executor: Executor | None = None
        self.fake: FakeBackend | None = None
        self.events: list[dict[str, Any]] = []
        self.auto_approve = True

    def build(
        self,
        script: dict[str, Any] | None = None,
        *,
        brain: dict[str, Any] | None = None,
        screen: SyntheticScreen | None = None,
        config_sections: dict[str, Any] | None = None,
    ) -> Agent:
        sections: dict[str, Any] = {}
        if brain:
            sections["brain"] = dict(brain)
        if config_sections:
            for name, value in config_sections.items():
                if isinstance(value, dict) and isinstance(sections.get(name), dict):
                    sections[name].update(value)
                else:
                    sections[name] = value
        write_config(self.tmp, **sections)
        self.config = ConfigStore(self.tmp)
        self.history = HistoryStore(self.tmp)
        self.screen = screen if screen is not None else SyntheticScreen()
        self.executor = Executor(self.config, input_backend=self.input)
        script = script if script is not None else {}
        path = write_script(self.tmp, script)
        self.fake = FakeBackend(path)
        self.events = []

        def _emit(event: dict[str, Any]) -> None:
            self.events.append(event)
            if self.auto_approve and event.get("type") == "approval" and self.agent is not None:
                self.agent.handle_message({"type": "approval_response", "id": event.get("id"), "allow": True})

        self.agent = Agent(
            self.config,
            history=self.history,
            fake_llm=self.fake,
            screen=self.screen,
            executor=self.executor,
            emitter=_emit,
        )
        return self.agent

    def close(self) -> None:
        try:
            if self.history is not None:
                self.history.close()
        finally:
            remove_tree(self.tmp)


def new_tmp() -> str:
    return tempfile.mkdtemp(prefix="reskydive-test-")


def fast_script(*responses: str) -> dict[str, Any]:
    return {"fast": list(responses)}


DONE_SLOW = '{"task_completed": true, "should_continue": false, "next_action_plan": ""}'
