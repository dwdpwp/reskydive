from __future__ import annotations

import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path

from app.secrets import SECRET_NAMES, SecretStore, protect, unprotect


class SecretStoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="reskydive-sec-")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_protect_roundtrip(self):
        for value in ("", "sk-abc", "中文密钥", "x" * 5000):
            env = protect(value)
            self.assertEqual(unprotect(env), value)
            if value:
                self.assertNotIn(value, json.dumps(env, ensure_ascii=False))

    def test_protect_envelope_is_deterministic_shape(self):
        env = protect("sk-abc")
        self.assertEqual(env["v"], 1)
        self.assertEqual(env["alg"], "dpapi" if os.name == "nt" else "file")
        self.assertIsInstance(env["data"], str)
        self.assertNotIn("sk-abc", env["data"])

    def test_unprotect_bad_envelopes_return_none(self):
        for bad in (
            None,
            {},
            {"data": ""},
            {"data": "!!!", "alg": "dpapi"},
            {"alg": "file"},
            {"v": 2, "alg": "dpapi", "data": "AAAA"},
        ):
            self.assertIsNone(unprotect(bad))

    def test_store_roundtrip_and_persistence(self):
        store = SecretStore(self.tmp)
        self.assertEqual(store.backend, "dpapi" if os.name == "nt" else "file")
        store.set("llm.apiKey", "sk-one")
        store.set("voice.asrKey", "asr-one")
        store.set_many({"voice.realtimeKey": "rt-one", "voice.ttsKey": "tts-one"})
        self.assertTrue(store.has("llm.apiKey"))
        self.assertEqual(store.get("voice.ttsKey"), "tts-one")
        raw = (Path(self.tmp) / "secrets.enc").read_text(encoding="utf-8")
        for secret in ("sk-one", "asr-one", "rt-one", "tts-one"):
            self.assertNotIn(secret, raw)
        store2 = SecretStore(self.tmp)
        self.assertEqual(store2.snapshot()["llm.apiKey"], "sk-one")
        self.assertEqual(store2.snapshot()["voice.asrKey"], "asr-one")
        self.assertEqual(store2.snapshot()["voice.realtimeKey"], "rt-one")
        self.assertEqual(store2.snapshot()["voice.ttsKey"], "tts-one")

    def test_store_clear_and_unknown_name(self):
        store = SecretStore(self.tmp)
        store.set("llm.apiKey", "sk-one")
        store.set("llm.apiKey", "")
        self.assertFalse(store.has("llm.apiKey"))
        self.assertEqual(store.get("llm.apiKey"), "")
        with self.assertRaises(KeyError):
            store.set("nope", "x")
        store.set_many({"unknown": "x"})
        self.assertEqual(store.snapshot()["llm.apiKey"], "")

    def test_snapshot_covers_all_names(self):
        store = SecretStore(self.tmp)
        self.assertEqual(set(store.snapshot()), set(SECRET_NAMES))

    def test_corrupt_file_is_ignored(self):
        (Path(self.tmp) / "secrets.enc").write_text("{bad", encoding="utf-8")
        store = SecretStore(self.tmp)
        self.assertFalse(store.has("llm.apiKey"))
        store.set("llm.apiKey", "sk-new")
        self.assertEqual(SecretStore(self.tmp).get("llm.apiKey"), "sk-new")

    def test_file_has_strict_permissions_on_posix(self):
        if os.name == "nt":
            self.skipTest("chmod semantics differ on Windows")
        store = SecretStore(self.tmp)
        store.set("llm.apiKey", "sk-one")
        mode = (Path(self.tmp) / "secrets.enc").stat().st_mode & 0o777
        self.assertEqual(mode, 0o600)


if __name__ == "__main__":
    unittest.main()
