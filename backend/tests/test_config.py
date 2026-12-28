"""Config store tests: defaults, redaction, env overrides, external import."""

from __future__ import annotations

import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path

from tests import util
from app.config import ConfigStore, DEFAULT_LLM_BASE_URL, DEFAULT_LLM_MODEL, SECRET_CLEAR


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
        self.assertEqual(cfg["llm"]["baseUrl"], DEFAULT_LLM_BASE_URL)
        self.assertEqual(cfg["llm"]["model"], DEFAULT_LLM_MODEL)
        self.assertEqual(cfg["llm"]["apiKey"], "")
        self.assertEqual(cfg["brain"]["maxSteps"], 50)
        self.assertEqual(cfg["brain"]["inactivityLockS"], 600)
        self.assertFalse(cfg["brain"]["proactiveWatch"])
        self.assertEqual(cfg["overlay"]["ttl"], 60000)
        self.assertTrue(store.path.is_file(), "config.json should be persisted on first run")

    def test_public_redacts_secrets(self):
        store = self.make()
        store.update({"llm": {"apiKey": "sk-super-secret", "baseUrl": "https://x.test/v1/", "model": "m"},
                      "voice": {"asrKey": "asr-secret"}})
        pub = store.public()
        text = json.dumps(pub)
        self.assertNotIn("sk-super-secret", text)
        self.assertNotIn("asr-secret", text)
        self.assertNotIn('"apiKey":', text)
        self.assertNotIn('"asrKey":', text)
        self.assertTrue(pub["llm"]["apiKeySet"])
        self.assertTrue(pub["voice"]["asrKeySet"])
        self.assertNotIn(":secret", json.dumps(store.get()))
        # persisted file keeps the real values, the public view never does
        raw = json.loads(store.path.read_text(encoding="utf-8"))
        self.assertEqual(raw["llm"]["apiKey"], "sk-super-secret")
        self.assertEqual(pub["llm"]["baseUrl"], "https://x.test/v1")

    def test_update_merges_nested_and_ignores_bad_types(self):
        store = self.make()
        changed = store.update({"brain": {"maxSteps": 7, "proactiveWatch": True},
                                "llm": {"timeoutS": "not-a-number"}})
        self.assertIn("brain.maxSteps", changed)
        self.assertIn("brain.proactiveWatch", changed)
        self.assertNotIn("llm.timeoutS", changed)
        cfg = store.get()
        self.assertEqual(cfg["brain"]["maxSteps"], 7)
        self.assertTrue(cfg["brain"]["proactiveWatch"])
        # ranges are clamped
        store.update({"brain": {"maxSteps": 9999}, "overlay": {"ttl": 1}})
        self.assertEqual(store.get()["brain"]["maxSteps"], 100)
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
        store = self.make()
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

    def test_language_normalization(self):
        store = self.make()
        store.update({"voice": {"language": "auto"}})
        self.assertEqual(store.get()["voice"]["language"], "")
        store.update({"voice": {"language": "zh"}})
        self.assertEqual(store.get()["voice"]["language"], "zh")
        store.update({"voice": {"language": "klingon"}})
        self.assertEqual(store.get()["voice"]["language"], "")

    def test_import_external_from_settings_and_env_file(self):
        settings = Path(self.tmp) / "mini-settings.json"
        settings.write_text(json.dumps({
            "url": "https://imported.test/v1",
            "model": "imported-model",
            "asr_mode": "http",
            "asr_endpoint": "https://asr.test/v1/audio/transcriptions",
            "asr_model": "asr-model",
        }), encoding="utf-8")
        envfile = Path(self.tmp) / "mini.env.local"
        envfile.write_text("SKYDIVE_API_TOKEN=sk-imported\nSKYDIVE_ASR_KEY=asr-imported\n", encoding="utf-8")
        os.environ["RESKYDIVE_IMPORT_SETTINGS"] = str(settings)
        os.environ["RESKYDIVE_IMPORT_ENV_FILE"] = str(envfile)
        # no config.json yet, no apiKey -> auto import on load
        store = self.make()
        cfg = store.get()
        self.assertEqual(cfg["llm"]["apiKey"], "sk-imported")
        self.assertEqual(cfg["llm"]["baseUrl"], "https://imported.test/v1")
        self.assertEqual(cfg["llm"]["model"], "imported-model")
        self.assertEqual(cfg["voice"]["asrEndpoint"], "https://asr.test/v1/audio/transcriptions")
        self.assertEqual(cfg["voice"]["asrModel"], "asr-model")
        self.assertEqual(cfg["voice"]["asrKey"], "asr-imported")
        self.assertEqual(cfg["voice"]["asrMode"], "http")
        pub_text = json.dumps(store.public())
        self.assertNotIn("sk-imported", pub_text)
        self.assertNotIn("asr-imported", pub_text)
        self.assertTrue(store.public()["llm"]["apiKeySet"])
        self.assertTrue(store.public()["voice"]["asrKeySet"])
        # second explicit import finds nothing new to change
        res = store.import_external()
        self.assertIn("ok", res)
        self.assertIn("config", res)
        self.assertFalse(res["ok"])
        self.assertNotIn("sk-imported", json.dumps(res))

    def test_import_does_not_override_existing_user_config(self):
        util.write_config(self.tmp)  # already has apiKey + baseUrl + model
        settings = Path(self.tmp) / "mini-settings.json"
        settings.write_text(json.dumps({"url": "https://other.test/v1", "model": "other"}), encoding="utf-8")
        envfile = Path(self.tmp) / "mini.env.local"
        envfile.write_text("SKYDIVE_API_TOKEN=sk-other\n", encoding="utf-8")
        os.environ["RESKYDIVE_IMPORT_SETTINGS"] = str(settings)
        os.environ["RESKYDIVE_IMPORT_ENV_FILE"] = str(envfile)
        store = self.make()
        cfg = store.get()
        self.assertEqual(cfg["llm"]["apiKey"], "sk-test-unit")
        self.assertEqual(cfg["llm"]["baseUrl"], "http://127.0.0.1:9/v1")
        self.assertEqual(cfg["llm"]["model"], "fake-model")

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
        os.environ["RESKYDIVE_DATA_DIR"] = str(Path(self.tmp) / "unwritable")
        os.environ["TEMP"] = str(temp_root)
        os.environ["TMP"] = str(temp_root)
        expected = temp_root / "reskydive-data"

        def fake_probe(path):
            # Only the %TEMP% fallback is writable in this scenario.
            return Path(path) == expected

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
