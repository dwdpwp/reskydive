"""Config store tests: defaults, redaction, env overrides."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path

from app.config import DEFAULT_LLM_MODEL, SECRET_CLEAR, ConfigStore
from tests import util


class ConfigTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="reskydive-cfg-")
        self.env = util.EnvGuard()
        util.isolated_env(self.tmp)

    def tearDown(self):
        self.env.restore()
        util.remove_tree(self.tmp)

    def make(self) -> ConfigStore:
        return ConfigStore(self.tmp)

    def test_defaults_when_nothing_configured(self):
        store = self.make()
        cfg = store.get()
        self.assertEqual(cfg["llm"]["baseUrl"], "")
        self.assertEqual(cfg["llm"]["model"], "")
        self.assertEqual(cfg["llm"]["apiKey"], "")
        self.assertEqual(cfg["brain"]["maxSteps"], 20)
        self.assertEqual(cfg["brain"]["inactivityLockS"], 600)
        self.assertEqual(cfg["overlay"]["ttl"], 60000)
        self.assertTrue(store.path.is_file(), "config.json should be persisted on first run")

    def test_public_redacts_secrets(self):
        store = self.make()
        store.update(
            {
                "llm": {"apiKey": "sk-super-secret", "baseUrl": "https://x.test/v1/", "model": "m"},
                "voice": {"asrKey": "asr-secret"},
            }
        )
        pub = store.public()
        text = json.dumps(pub)
        self.assertNotIn("sk-super-secret", text)
        self.assertNotIn("asr-secret", text)
        self.assertNotIn('"apiKey":', text)
        self.assertNotIn('"asrKey":', text)
        self.assertTrue(pub["llm"]["apiKeySet"])
        self.assertTrue(pub["voice"]["asrKeySet"])
        self.assertNotIn(":secret", json.dumps(store.get()))
        # config.json never keeps secrets; reload restores them from secrets.enc
        raw = json.loads(store.path.read_text(encoding="utf-8"))
        self.assertEqual(raw["llm"]["apiKey"], "")
        self.assertEqual(raw["voice"]["asrKey"], "")
        self.assertTrue(store.secrets_path.is_file())
        self.assertNotIn("sk-super-secret", store.secrets_path.read_text(encoding="utf-8"))
        self.assertEqual(store.secrets_path.read_text(encoding="utf-8").count("sk-super-secret"), 0)
        reloaded = ConfigStore(self.tmp)
        self.assertEqual(reloaded.get()["llm"]["apiKey"], "sk-super-secret")
        self.assertEqual(reloaded.get()["voice"]["asrKey"], "asr-secret")
        self.assertTrue(reloaded.public()["llm"]["apiKeySet"])
        self.assertEqual(pub["llm"]["baseUrl"], "https://x.test/v1")

    def test_update_merges_nested_and_ignores_bad_types(self):
        store = self.make()
        changed = store.update({"brain": {"maxSteps": 7, "reflection": False}, "llm": {"timeoutS": "not-a-number"}})
        self.assertIn("brain.maxSteps", changed)
        self.assertIn("brain.reflection", changed)
        self.assertNotIn("llm.timeoutS", changed)
        cfg = store.get()
        self.assertEqual(cfg["brain"]["maxSteps"], 7)
        self.assertFalse(cfg["brain"]["reflection"])
        # ranges are clamped
        store.update({"brain": {"maxSteps": 9999}, "overlay": {"ttl": 1}})
        self.assertEqual(store.get()["brain"]["maxSteps"], 20)
        self.assertEqual(store.get()["overlay"]["ttl"], 500)

    def test_clear_secret_and_empty_means_no_change(self):
        store = self.make()
        store.update({"llm": {"apiKey": "sk-abc"}})
        store.update({"llm": {"apiKey": ""}})
        self.assertEqual(store.get()["llm"]["apiKey"], "sk-abc")
        store.update({"llm": {"apiKey": SECRET_CLEAR}})
        self.assertEqual(store.get()["llm"]["apiKey"], "")
        self.assertFalse(store.public()["llm"]["apiKeySet"])

    def test_env_overrides(self):
        self.make()
        os.environ["RESKYDIVE_LLM_API_KEY"] = "sk-env"
        os.environ["RESKYDIVE_LLM_BASE_URL"] = "https://env.test/v1/"
        os.environ["RESKYDIVE_LLM_MODEL"] = "env-model"
        store2 = self.make()
        pub = store2.public()
        self.assertEqual(pub["llm"]["baseUrl"], "https://env.test/v1")
        self.assertEqual(pub["llm"]["model"], "env-model")
        self.assertTrue(pub["llm"]["apiKeySet"])
        self.assertNotIn("sk-env", json.dumps(pub))
        # RESKYDIVE_DISABLE_VOICE=1 is already active in isolated_env
        self.assertFalse(pub["voice"]["enabled"])
        store2.update({"voice": {"enabled": True}})
        self.assertFalse(store2.get()["voice"]["enabled"], "env disable must win over set_config")

    def test_new_defaults_and_limits(self):
        store = self.make()
        cfg = store.get()
        self.assertEqual(cfg["llm"]["provider"], "custom")
        self.assertEqual(cfg["llm"]["protocol"], "auto")
        self.assertEqual(cfg["brain"]["contextWindowTokens"], 131072)
        self.assertEqual(cfg["brain"]["approvalTimeoutS"], 120)
        self.assertEqual(cfg["browser"], {"enabled": True, "timeoutS": 20, "maxPages": 1})
        self.assertFalse(cfg["voice"]["realtimeEnabled"])
        self.assertEqual(cfg["voice"]["realtimeProvider"], "openai")
        self.assertEqual(cfg["voice"]["ttsMode"], "off")
        store.update(
            {
                "brain": {"maxSteps": 999, "contextWindowTokens": 10, "approvalTimeoutS": 9999},
                "llm": {"provider": "bogus", "protocol": "bogus"},
                "browser": {"timeoutS": 999, "maxPages": 99},
            }
        )
        cfg = store.get()
        self.assertEqual(cfg["brain"]["maxSteps"], 20)
        self.assertEqual(cfg["brain"]["contextWindowTokens"], 4096)
        self.assertEqual(cfg["brain"]["approvalTimeoutS"], 600)
        self.assertEqual(cfg["llm"]["provider"], "custom")
        self.assertEqual(cfg["llm"]["protocol"], "auto")
        self.assertEqual(cfg["browser"]["timeoutS"], 120)
        self.assertEqual(cfg["browser"]["maxPages"], 4)

    def test_asr_mode_remote_alias_and_realtime_settings(self):
        store = self.make()
        store.update(
            {
                "voice": {
                    "asrMode": "http",
                    "realtimeEnabled": True,
                    "realtimeProvider": "gemini",
                    "realtimeEndpoint": "wss://x.test/live",
                    "realtimeModel": "gemini-live",
                    "realtimeKey": "rt-secret",
                    "ttsMode": "remote",
                    "ttsEndpoint": "https://tts.test/v1",
                    "ttsModel": "tts-1",
                    "ttsVoice": "alloy",
                    "ttsKey": "tts-secret",
                }
            }
        )
        pub = store.public()
        self.assertEqual(pub["voice"]["asrMode"], "remote")
        self.assertEqual(pub["voice"]["realtimeProvider"], "gemini")
        self.assertTrue(pub["voice"]["realtimeKeySet"])
        self.assertTrue(pub["voice"]["ttsKeySet"])
        self.assertEqual(pub["voice"]["ttsMode"], "remote")
        self.assertNotIn("rt-secret", json.dumps(pub))
        self.assertNotIn("tts-secret", json.dumps(pub))
        raw = json.loads(store.path.read_text(encoding="utf-8"))
        self.assertEqual(raw["voice"]["realtimeKey"], "")
        self.assertEqual(raw["voice"]["ttsKey"], "")
        self.assertEqual(store.get()["voice"]["realtimeKey"], "rt-secret")
        store.update({"voice": {"realtimeKey": SECRET_CLEAR, "ttsKey": ""}})
        self.assertFalse(store.public()["voice"]["realtimeKeySet"])
        self.assertTrue(store.public()["voice"]["ttsKeySet"])
        self.assertEqual(ConfigStore(self.tmp).get()["voice"]["ttsKey"], "tts-secret")
        self.assertEqual(ConfigStore(self.tmp).get()["voice"]["realtimeKey"], "")

    def test_legacy_plaintext_secrets_are_migrated(self):
        (Path(self.tmp) / "config.json").write_text(
            json.dumps(
                {
                    "llm": {"apiKey": "sk-legacy", "baseUrl": "https://x.test/v1", "model": "m"},
                    "voice": {"asrKey": "asr-legacy"},
                }
            ),
            encoding="utf-8",
        )
        store = self.make()
        self.assertEqual(store.get()["llm"]["apiKey"], "sk-legacy")
        self.assertEqual(store.get()["voice"]["asrKey"], "asr-legacy")
        raw = json.loads(store.path.read_text(encoding="utf-8"))
        self.assertEqual(raw["llm"]["apiKey"], "")
        self.assertEqual(raw["voice"]["asrKey"], "")
        self.assertNotIn("sk-legacy", store.path.read_text(encoding="utf-8"))
        self.assertNotIn("asr-legacy", store.path.read_text(encoding="utf-8"))
        self.assertTrue(store.secrets_path.is_file())
        reloaded = self.make()
        self.assertEqual(reloaded.get()["llm"]["apiKey"], "sk-legacy")
        self.assertEqual(reloaded.get()["voice"]["asrKey"], "asr-legacy")
        self.assertFalse(reloaded.path.read_text(encoding="utf-8").count("sk-legacy"))

    def test_language_normalization(self):
        store = self.make()
        store.update({"voice": {"language": "auto"}})
        self.assertEqual(store.get()["voice"]["language"], "")
        store.update({"voice": {"language": "zh"}})
        self.assertEqual(store.get()["voice"]["language"], "zh")
        store.update({"voice": {"language": "klingon"}})
        self.assertEqual(store.get()["voice"]["language"], "")

    def test_external_settings_are_never_imported(self):
        settings = Path(self.tmp) / "mini-settings.json"
        settings.write_text(
            json.dumps(
                {
                    "url": "https://imported.test/v1",
                    "model": "imported-model",
                    "asr_mode": "http",
                    "asr_endpoint": "https://asr.test/v1/audio/transcriptions",
                    "asr_model": "asr-model",
                }
            ),
            encoding="utf-8",
        )
        envfile = Path(self.tmp) / "mini.env.local"
        envfile.write_text("SKYDIVE_API_TOKEN=sk-imported\nSKYDIVE_ASR_KEY=asr-imported\n", encoding="utf-8")
        os.environ["RESKYDIVE_IMPORT_SETTINGS"] = str(settings)
        os.environ["RESKYDIVE_IMPORT_ENV_FILE"] = str(envfile)
        store = self.make()
        cfg = store.get()
        self.assertEqual(cfg["llm"]["apiKey"], "")
        self.assertEqual(cfg["llm"]["baseUrl"], "")
        self.assertEqual(cfg["llm"]["model"], "")
        self.assertEqual(cfg["voice"]["asrKey"], "")
        self.assertEqual(cfg["voice"]["asrEndpoint"], "")
        self.assertFalse(hasattr(store, "import_external"))

    def test_removed_watch_fields_are_dropped_from_old_config(self):
        (Path(self.tmp) / "config.json").write_text(
            json.dumps(
                {
                    "llm": {"apiKey": "sk-old", "baseUrl": "https://x.test/v1", "model": "m"},
                    "brain": {"maxSteps": 12, "proactiveWatch": True, "watchIntervalS": 5},
                }
            ),
            encoding="utf-8",
        )
        store = self.make()
        cfg = store.get()
        self.assertEqual(cfg["brain"]["maxSteps"], 12)
        # Legacy proactive-watch settings are dropped; the new opt-in field is
        # a different name and defaults off.
        self.assertNotIn("proactiveWatch", cfg["brain"])
        self.assertFalse(cfg["brain"]["proactiveScreenWatch"])
        self.assertNotIn("watchIntervalS", cfg["brain"])
        changed = store.update({"brain": {"proactiveWatch": True, "watchIntervalS": 5}})
        self.assertEqual(changed, [])

    def test_corrupt_config_file_falls_back_to_defaults(self):
        (Path(self.tmp) / "config.json").write_text("{not json", encoding="utf-8")
        store = self.make()
        self.assertEqual(store.get()["llm"]["model"], DEFAULT_LLM_MODEL)

    def test_data_dir_env_override(self):
        other = Path(self.tmp) / "custom-data"
        os.environ["RESKYDIVE_DATA_DIR"] = str(other)
        store = ConfigStore()
        self.assertEqual(Path(store.data_dir), other)
        self.assertTrue((other / "config.json").is_file())

    def test_data_dir_fallback_when_first_candidates_unwritable(self):
        from unittest import mock

        import app.config as cfgmod

        temp_root = Path(self.tmp) / "fallback-temp"
        temp_root.mkdir()
        expected = temp_root / "reskydive-data"

        def fake_probe(path):
            # Only the %TEMP% fallback is writable in this scenario.
            return Path(path) == expected

        env = {
            "RESKYDIVE_DATA_DIR": str(Path(self.tmp) / "unwritable"),
            "TEMP": str(temp_root),
            "TMP": str(temp_root),
        }
        # Patch, don't mutate: leaving a deleted TEMP behind breaks later
        # tempfile users (and subprocess tests) in the same pytest process.
        with mock.patch.dict(os.environ, env):
            with mock.patch.object(cfgmod, "_probe_writable_dir", side_effect=fake_probe):
                with self.assertLogs("reskydive.config", level="WARNING") as caught:
                    chosen = cfgmod.default_data_dir()
        self.assertEqual(Path(chosen), expected)
        self.assertTrue(any("falling back" in line or "not writable" in line for line in caught.output), caught.output)

    def test_data_dir_probe_rejects_file_path(self):
        from app.config import _probe_writable_dir

        blocker = Path(self.tmp) / "plain-file"
        blocker.write_text("x", encoding="utf-8")
        self.assertFalse(_probe_writable_dir(blocker / "child"))
        self.assertTrue(_probe_writable_dir(Path(self.tmp) / "probe-ok"))


if __name__ == "__main__":
    unittest.main()
