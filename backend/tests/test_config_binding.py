"""Config tests for guard.reviewMode and secret-to-connection bindings."""

from __future__ import annotations

import json
import os

import pytest

from app.config import SECRET_CLEAR, ConfigStore


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for key in list(os.environ):
        if key.startswith("RESKYDIVE_"):
            monkeypatch.delenv(key, raising=False)


def _store(tmp_path) -> ConfigStore:
    return ConfigStore(tmp_path)


def _secret(store: ConfigStore, name: str) -> str:
    if store._secret_store is None:
        return ""
    return store._secret_store.get(name)


def test_guard_review_mode_default_public_and_update(tmp_path):
    store = _store(tmp_path)
    assert store.get()["guard"] == {"reviewMode": "matters"}
    assert store.public()["guard"] == {"reviewMode": "matters"}
    for mode in ("all", "never", "matters"):
        changed = store.update({"guard": {"reviewMode": mode}})
        assert changed == ["guard.reviewMode"]
        assert store.get()["guard"]["reviewMode"] == mode
        assert store.public()["guard"]["reviewMode"] == mode
    changed = store.update({"guard": {"reviewMode": "sometimes"}})
    assert changed == []
    assert store.get()["guard"]["reviewMode"] == "matters"
    assert store.public()["guard"]["reviewMode"] == "matters"
    store.update({"guard": {"reviewMode": "all"}})
    assert ConfigStore(tmp_path).get()["guard"]["reviewMode"] == "all"


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("baseUrl", "https://new.example/v1"),
        ("provider", "openai"),
        ("protocol", "responses"),
    ],
)
def test_llm_connection_change_resets_review_mode_never(tmp_path, field, value):
    store = _store(tmp_path)
    store.update({"guard": {"reviewMode": "never"}})
    changed = store.update({"llm": {field: value}})
    assert store.get()["guard"]["reviewMode"] == "matters"
    assert store.public()["guard"]["reviewMode"] == "matters"
    assert "guard.reviewMode" in changed
    assert field in changed or f"llm.{field}" in changed


def test_non_connection_llm_and_voice_changes_keep_never(tmp_path):
    store = _store(tmp_path)
    store.update({"guard": {"reviewMode": "never"}})
    store.update({"llm": {"model": "another-model"}})
    assert store.get()["guard"]["reviewMode"] == "never"
    store.update({"voice": {"ttsMode": "remote", "ttsEndpoint": "https://tts.example"}})
    assert store.get()["guard"]["reviewMode"] == "never"


def test_never_with_same_patch_connection_change_becomes_matters(tmp_path):
    store = _store(tmp_path)
    changed = store.update({"guard": {"reviewMode": "never"}, "llm": {"baseUrl": "https://x.example/v1"}})
    assert store.get()["guard"]["reviewMode"] == "matters"
    assert "guard.reviewMode" in changed


def test_never_can_be_enabled_again_after_connection_change(tmp_path):
    store = _store(tmp_path)
    store.update({"guard": {"reviewMode": "never"}})
    store.update({"llm": {"baseUrl": "https://x.example/v1"}})
    assert store.get()["guard"]["reviewMode"] == "matters"
    assert store.update({"guard": {"reviewMode": "never"}}) == ["guard.reviewMode"]
    assert store.get()["guard"]["reviewMode"] == "never"


def test_llm_api_key_is_cleared_when_base_url_changes(tmp_path):
    store = _store(tmp_path)
    store.update({"llm": {"baseUrl": "https://a.example/v1", "apiKey": "sk-old"}})
    assert store.get()["llm"]["apiKey"] == "sk-old"
    assert store.public()["llm"]["apiKeySet"] is True
    changed = store.update({"llm": {"baseUrl": "https://b.example/v1"}})
    assert store.get()["llm"]["apiKey"] == ""
    assert store.public()["llm"]["apiKeySet"] is False
    assert "llm.apiKey" in changed
    assert _secret(store, "llm.apiKey") == ""
    reloaded = ConfigStore(tmp_path)
    assert reloaded.get()["llm"]["apiKey"] == ""
    assert reloaded.public()["llm"]["apiKeySet"] is False
    assert reloaded.get()["llm"]["baseUrl"] == "https://b.example/v1"


@pytest.mark.parametrize(
    ("field", "value"),
    [("provider", "openai"), ("protocol", "responses"), ("baseUrl", "https://b.example/v1")],
)
def test_llm_api_key_is_cleared_on_each_connection_field(tmp_path, field, value):
    store = _store(tmp_path)
    store.update(
        {"llm": {"provider": "custom", "protocol": "auto", "baseUrl": "https://a.example/v1", "apiKey": "sk-old"}}
    )
    store.update({"llm": {field: value}})
    assert store.get()["llm"]["apiKey"] == ""
    assert store.public()["llm"]["apiKeySet"] is False
    assert _secret(store, "llm.apiKey") == ""


def test_explicit_new_api_key_survives_connection_change(tmp_path):
    store = _store(tmp_path)
    store.update({"llm": {"baseUrl": "https://a.example/v1", "apiKey": "sk-old"}})
    changed = store.update({"llm": {"baseUrl": "https://b.example/v1", "provider": "openai", "apiKey": "sk-new"}})
    assert "llm.apiKey" in changed
    assert store.get()["llm"]["apiKey"] == "sk-new"
    assert store.public()["llm"]["apiKeySet"] is True
    assert _secret(store, "llm.apiKey") == "sk-new"
    assert ConfigStore(tmp_path).get()["llm"]["apiKey"] == "sk-new"


def test_empty_api_key_is_not_provided_and_does_not_keep_old_on_connection_change(tmp_path):
    store = _store(tmp_path)
    store.update({"llm": {"baseUrl": "https://a.example/v1", "apiKey": "sk-old"}})
    store.update({"llm": {"apiKey": "", "model": "m"}})
    assert store.get()["llm"]["apiKey"] == "sk-old"
    store.update({"llm": {"baseUrl": "https://b.example/v1", "apiKey": ""}})
    assert store.get()["llm"]["apiKey"] == ""
    assert store.public()["llm"]["apiKeySet"] is False


def test_clear_sentinel_still_clears_api_key_without_connection_change(tmp_path):
    store = _store(tmp_path)
    store.update({"llm": {"baseUrl": "https://a.example/v1", "apiKey": "sk-old"}})
    changed = store.update({"llm": {"apiKey": SECRET_CLEAR}})
    assert changed == ["llm.apiKey"]
    assert store.get()["llm"]["apiKey"] == ""
    assert _secret(store, "llm.apiKey") == ""


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("asrMode", "local"),
        ("asrEndpoint", "https://asr2.example/v1"),
        ("asrModel", "other-asr-model"),
    ],
)
def test_voice_asr_key_bound_to_connection(tmp_path, field, value):
    store = _store(tmp_path / f"asr-{field}")
    store.update(
        {
            "voice": {
                "asrMode": "remote",
                "asrEndpoint": "https://asr.example/v1",
                "asrModel": "base-asr-model",
                "asrKey": "asr-old",
            }
        }
    )
    assert store.public()["voice"]["asrKeySet"] is True
    changed = store.update({"voice": {field: value}})
    assert "voice.asrKey" in changed
    assert store.get()["voice"]["asrKey"] == ""
    assert store.public()["voice"]["asrKeySet"] is False
    assert _secret(store, "voice.asrKey") == ""


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("realtimeProvider", "gemini"),
        ("realtimeEndpoint", "wss://rt2.example"),
        ("realtimeModel", "rt-2"),
    ],
)
def test_voice_realtime_key_bound_to_connection(tmp_path, field, value):
    store = _store(tmp_path / f"rt-{field}")
    store.update(
        {
            "voice": {
                "realtimeProvider": "openai",
                "realtimeEndpoint": "wss://rt.example",
                "realtimeModel": "rt-1",
                "realtimeKey": "rt-old",
            }
        }
    )
    assert store.public()["voice"]["realtimeKeySet"] is True
    changed = store.update({"voice": {field: value}})
    assert "voice.realtimeKey" in changed
    assert store.get()["voice"]["realtimeKey"] == ""
    assert store.public()["voice"]["realtimeKeySet"] is False
    assert _secret(store, "voice.realtimeKey") == ""


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("ttsMode", "local"),
        ("ttsEndpoint", "https://tts2.example"),
        ("ttsModel", "tts-2"),
    ],
)
def test_voice_tts_key_bound_to_connection(tmp_path, field, value):
    store = _store(tmp_path / f"tts-{field}")
    store.update(
        {
            "voice": {
                "ttsMode": "remote",
                "ttsEndpoint": "https://tts.example",
                "ttsModel": "tts-1",
                "ttsKey": "tts-old",
            }
        }
    )
    assert store.public()["voice"]["ttsKeySet"] is True
    changed = store.update({"voice": {field: value}})
    assert "voice.ttsKey" in changed
    assert store.get()["voice"]["ttsKey"] == ""
    assert store.public()["voice"]["ttsKeySet"] is False
    assert _secret(store, "voice.ttsKey") == ""


def test_voice_key_explicit_replacement_and_isolation(tmp_path):
    store = _store(tmp_path)
    store.update(
        {
            "voice": {
                "realtimeProvider": "openai",
                "realtimeEndpoint": "wss://rt.example",
                "realtimeModel": "rt-1",
                "realtimeKey": "rt-old",
            }
        }
    )
    store.update(
        {
            "voice": {
                "realtimeEndpoint": "wss://rt2.example",
                "realtimeKey": "rt-new",
                "ttsMode": "remote",
                "ttsEndpoint": "https://tts.example",
                "ttsModel": "tts-1",
                "ttsKey": "tts-old",
            }
        }
    )
    assert store.get()["voice"]["realtimeKey"] == "rt-new"
    assert store.public()["voice"]["realtimeKeySet"] is True
    # Changing the realtime connection later clears only the realtime key.
    store.update({"voice": {"realtimeModel": "rt-2"}})
    assert store.get()["voice"]["realtimeKey"] == ""
    assert store.get()["voice"]["ttsKey"] == "tts-old"
    assert store.public()["voice"]["ttsKeySet"] is True
    # Changing the LLM connection does not touch voice secrets.
    store.update({"llm": {"baseUrl": "https://llm.example/v1", "apiKey": "sk"}})
    store.update({"llm": {"baseUrl": "https://llm2.example/v1"}})
    assert store.get()["llm"]["apiKey"] == ""
    assert store.get()["voice"]["ttsKey"] == "tts-old"


def test_public_config_file_never_contains_secrets(tmp_path):
    store = _store(tmp_path)
    store.update({"llm": {"baseUrl": "https://a.example/v1", "apiKey": "sk-secret"}})
    store.update({"llm": {"baseUrl": "https://b.example/v1"}})
    raw = json.loads(store.path.read_text(encoding="utf-8"))
    assert raw["llm"]["apiKey"] == ""
    assert "sk-secret" not in store.path.read_text(encoding="utf-8")
    assert store.public()["guard"] == {"reviewMode": "matters"}
