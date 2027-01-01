"""Local providers (Ollama / LM Studio / loopback) need no API key."""

from __future__ import annotations

import unittest

from app.llm import LLMClient, LLMError


class _Cfg:
    def __init__(self, llm):
        self._llm = llm

    def get(self):
        return {"llm": dict(self._llm)}


def _llm(**overrides):
    data = {
        "provider": "ollama",
        "protocol": "auto",
        "baseUrl": "",
        "model": "qwen3.5:4b",
        "apiKey": "",
        "timeoutS": 120,
        "maxTokensFast": 64,
        "maxTokensSlow": 256,
        "reasoningEffort": "",
    }
    data.update(overrides)
    return data


class LocalModelKeyTests(unittest.TestCase):
    def test_ollama_allows_empty_key_and_sends_no_authorization(self):
        client = LLMClient(_Cfg(_llm()))
        headers = client._headers("chat")
        self.assertNotIn("Authorization", headers)
        self.assertEqual(client._base_url(), "http://127.0.0.1:11434/v1")

    def test_lmstudio_allows_empty_key(self):
        client = LLMClient(_Cfg(_llm(provider="lmstudio")))
        headers = client._headers("chat")
        self.assertNotIn("Authorization", headers)
        self.assertEqual(client._base_url(), "http://127.0.0.1:1234/v1")

    def test_loopback_custom_endpoint_allows_empty_key(self):
        client = LLMClient(_Cfg(_llm(provider="custom", baseUrl="http://127.0.0.1:8080/v1")))
        self.assertNotIn("Authorization", client._headers("chat"))

    def test_remote_provider_still_requires_key(self):
        client = LLMClient(
            _Cfg(_llm(provider="deepseek", baseUrl="https://api.deepseek.com/v1", model="deepseek-chat"))
        )
        with self.assertRaises(LLMError) as ctx:
            client._headers("chat")
        self.assertIn("API Key", str(ctx.exception))

    def test_remote_custom_with_key_sends_bearer(self):
        client = LLMClient(_Cfg(_llm(provider="custom", baseUrl="https://example.com/v1", apiKey="sk-test")))
        self.assertEqual(client._headers("chat")["Authorization"], "Bearer sk-test")


if __name__ == "__main__":
    unittest.main()
