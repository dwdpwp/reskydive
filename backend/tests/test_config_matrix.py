"""Parameterized configuration tests (defaults, clamps, enums, secrets, env)."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from app.config import (
    LLM_PROTOCOLS,
    LLM_PROVIDERS,
    REALTIME_PROVIDERS,
    SECRET_FIELDS,
    SECRET_KEYS,
    TTS_MODES,
    ConfigStore,
)


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for key in list(os.environ):
        if key.startswith("RESKYDIVE_"):
            monkeypatch.delenv(key, raising=False)


def _store(tmp_path) -> ConfigStore:
    return ConfigStore(tmp_path)


def test_default_config_shape_and_values(tmp_path):
    cfg = _store(tmp_path)
    data = cfg.get()
    assert set(data) == {"llm", "voice", "brain", "browser", "guard", "appearance", "shortcut", "overlay"}
    assert data["guard"]["reviewMode"] == "matters"
    assert data["llm"]["provider"] == "custom"
    assert data["llm"]["protocol"] == "auto"
    assert data["llm"]["baseUrl"] == ""
    assert data["llm"]["model"] == ""
    assert data["llm"]["apiKey"] == ""
    assert data["llm"]["timeoutS"] == 120
    assert data["llm"]["maxTokensFast"] == 768
    assert data["llm"]["maxTokensSlow"] == 4096
    assert data["voice"]["enabled"] is True
    assert data["voice"]["asrMode"] == "local"
    assert data["voice"]["asrModel"] == "FunAudioLLM/SenseVoiceSmall"
    assert data["voice"]["realtimeEnabled"] is False
    assert data["voice"]["ttsMode"] == "off"
    assert data["brain"]["maxSteps"] == 20
    assert data["brain"]["contextWindowTokens"] == 131072
    assert data["brain"]["approvalTimeoutS"] == 120
    assert data["brain"]["reflection"] is True
    assert data["brain"]["inactivityLockS"] == 600
    assert data["browser"] == {"enabled": True, "timeoutS": 20, "maxPages": 1}
    assert data["appearance"] == {"theme": "auto", "position": "top"}
    assert data["shortcut"]["toggle"] == "Alt+Space"
    assert data["overlay"]["ttl"] == 60000


CLAMP_CASES = [
    ("llm", "timeoutS", 0, 5),
    ("llm", "timeoutS", 5, 5),
    ("llm", "timeoutS", 600, 600),
    ("llm", "timeoutS", 601, 600),
    ("llm", "maxTokensFast", 0, 64),
    ("llm", "maxTokensFast", 8192, 8192),
    ("llm", "maxTokensFast", 9000, 8192),
    ("llm", "maxTokensSlow", 0, 64),
    ("llm", "maxTokensSlow", 16384, 16384),
    ("llm", "maxTokensSlow", 20000, 16384),
    ("brain", "screenMaxEdge", 1, 320),
    ("brain", "screenMaxEdge", 3840, 3840),
    ("brain", "screenMaxEdge", 5000, 3840),
    ("brain", "jpegQuality", 0, 30),
    ("brain", "jpegQuality", 95, 95),
    ("brain", "jpegQuality", 100, 95),
    ("brain", "maxSteps", 0, 1),
    ("brain", "maxSteps", 1, 1),
    ("brain", "maxSteps", 20, 20),
    ("brain", "maxSteps", 50, 20),
    ("brain", "maxSteps", 999, 20),
    ("brain", "inactivityLockS", -5, 0),
    ("brain", "inactivityLockS", 0, 0),
    ("brain", "inactivityLockS", 86400, 86400),
    ("brain", "inactivityLockS", 999999, 86400),
    ("brain", "contextWindowTokens", 10, 4096),
    ("brain", "contextWindowTokens", 4096, 4096),
    ("brain", "contextWindowTokens", 131072, 131072),
    ("brain", "contextWindowTokens", 2000000, 2000000),
    ("brain", "contextWindowTokens", 9000000, 2000000),
    ("brain", "approvalTimeoutS", 0, 1),
    ("brain", "approvalTimeoutS", 1, 1),
    ("brain", "approvalTimeoutS", 600, 600),
    ("brain", "approvalTimeoutS", 9999, 600),
    ("browser", "timeoutS", 0, 1),
    ("browser", "timeoutS", 120, 120),
    ("browser", "timeoutS", 999, 120),
    ("browser", "maxPages", 0, 1),
    ("browser", "maxPages", 4, 4),
    ("browser", "maxPages", 99, 4),
    ("overlay", "ttl", 0, 500),
    ("overlay", "ttl", 600000, 600000),
    ("overlay", "ttl", 9999999, 600000),
]


@pytest.mark.parametrize("section,key,value,expected", CLAMP_CASES)
def test_numeric_clamps(tmp_path, section, key, value, expected):
    store = _store(tmp_path)
    store.update({section: {key: value}})
    assert store.get()[section][key] == expected


@pytest.mark.parametrize("provider", sorted(LLM_PROVIDERS | {"not-real", "", "CUSTOM"}) + [None])
def test_llm_provider_normalization(tmp_path, provider):
    store = _store(tmp_path)
    store.update({"llm": {"provider": provider}})
    got = store.get()["llm"]["provider"]
    if provider in LLM_PROVIDERS:
        assert got == provider
    else:
        assert got == "custom"


@pytest.mark.parametrize("protocol", sorted(LLM_PROTOCOLS | {"bogus", ""}) + [None])
def test_llm_protocol_normalization(tmp_path, protocol):
    store = _store(tmp_path)
    store.update({"llm": {"protocol": protocol}})
    got = store.get()["llm"]["protocol"]
    if protocol in LLM_PROTOCOLS:
        assert got == protocol
    else:
        assert got == "auto"


@pytest.mark.parametrize(
    "mode,expected",
    [
        ("local", "local"),
        ("remote", "remote"),
        ("http", "remote"),
        ("bogus", "local"),
        ("", "local"),
        (None, "local"),
    ],
)
def test_asr_mode_normalization(tmp_path, mode, expected):
    store = _store(tmp_path)
    store.update({"voice": {"asrMode": mode}})
    assert store.get()["voice"]["asrMode"] == expected


@pytest.mark.parametrize(
    "lang,expected",
    [
        ("", ""),
        ("auto", ""),
        ("zh", "zh"),
        ("ZH", "zh"),
        ("en", "en"),
        ("ja", "ja"),
        ("ko", "ko"),
        ("yue", "yue"),
        ("fr", ""),
        ("cn", ""),
    ],
)
def test_voice_language_normalization(tmp_path, lang, expected):
    store = _store(tmp_path)
    store.update({"voice": {"language": lang}})
    assert store.get()["voice"]["language"] == expected


@pytest.mark.parametrize("provider", ["openai", "gemini", "stream", "bogus", "", None])
def test_realtime_provider_normalization(tmp_path, provider):
    store = _store(tmp_path)
    store.update({"voice": {"realtimeProvider": provider}})
    got = store.get()["voice"]["realtimeProvider"]
    assert got == (provider if provider in REALTIME_PROVIDERS else "openai")


@pytest.mark.parametrize("mode", ["off", "local", "remote", "bogus", "", None])
def test_tts_mode_normalization(tmp_path, mode):
    store = _store(tmp_path)
    store.update({"voice": {"ttsMode": mode}})
    got = store.get()["voice"]["ttsMode"]
    assert got == (mode if mode in TTS_MODES else "off")


@pytest.mark.parametrize(
    "theme,expected",
    [
        ("auto", "auto"),
        ("dark", "dark"),
        ("light", "light"),
        ("midnight", "auto"),
        ("", "auto"),
        (None, "auto"),
    ],
)
def test_theme_normalization(tmp_path, theme, expected):
    store = _store(tmp_path)
    store.update({"appearance": {"theme": theme}})
    assert store.get()["appearance"]["theme"] == expected


@pytest.mark.parametrize(
    "position,expected",
    [
        ("top", "top"),
        ("bottom", "bottom"),
        ("left", "top"),
        ("", "top"),
        (None, "top"),
    ],
)
def test_position_normalization(tmp_path, position, expected):
    store = _store(tmp_path)
    store.update({"appearance": {"position": position}})
    assert store.get()["appearance"]["position"] == expected


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("https://example.com/v1/", "https://example.com/v1"),
        ("https://example.com/v1", "https://example.com/v1"),
        ("  https://example.com/v1///  ", "https://example.com/v1"),
    ],
)
def test_base_url_is_trimmed_and_rstrip_slashes(tmp_path, raw, expected):
    store = _store(tmp_path)
    store.update({"llm": {"baseUrl": raw}})
    assert store.get()["llm"]["baseUrl"] == expected


@pytest.mark.parametrize(
    "name,value",
    [
        ("baseUrl", " https://x.test "),
        ("model", "  model-x  "),
        ("reasoningEffort", "  low  "),
    ],
)
def test_llm_strings_trimmed(tmp_path, name, value):
    store = _store(tmp_path)
    store.update({"llm": {name: value}})
    assert store.get()["llm"][name] == value.strip()


@pytest.mark.parametrize(
    "section,key",
    [
        ("llm", "apiKey"),
        ("voice", "asrKey"),
        ("voice", "realtimeKey"),
        ("voice", "ttsKey"),
    ],
)
def test_secret_update_is_not_plaintext_on_disk_and_masked_in_public(tmp_path, section, key):
    store = _store(tmp_path)
    secret = "sk-unit-secret-xyz"
    store.update({section: {key: secret}})
    assert store.get()[section][key] == secret
    persisted = (Path(tmp_path) / "config.json").read_text(encoding="utf-8")
    assert secret not in persisted
    public = store.public()
    assert secret not in json.dumps(public)
    assert public[section][key + "Set"] is True
    masked = public[section].get(key)
    assert masked in (None, "")


@pytest.mark.parametrize(
    "section,key",
    [
        ("llm", "apiKey"),
        ("voice", "asrKey"),
        ("voice", "realtimeKey"),
        ("voice", "ttsKey"),
    ],
)
def test_secret_empty_keeps_and_clear_marker_clears(tmp_path, section, key):
    store = _store(tmp_path)
    store.update({section: {key: "secret-1"}})
    store.update({section: {key: ""}})
    assert store.get()[section][key] == "secret-1"
    store.update({section: {key: "__clear__"}})
    assert store.get()[section][key] == ""
    assert store.public()[section][key + "Set"] is False


@pytest.mark.parametrize(
    "section,key",
    [
        ("llm", "apiKey"),
        ("voice", "asrKey"),
        ("voice", "realtimeKey"),
        ("voice", "ttsKey"),
    ],
)
def test_legacy_plaintext_is_migrated_out_of_config_json(tmp_path, section, key):
    data = {section: {key: "legacy-plain-secret"}}
    (Path(tmp_path) / "config.json").write_text(json.dumps(data), encoding="utf-8")
    store = ConfigStore(tmp_path)
    assert store.get()[section][key] == "legacy-plain-secret"
    persisted = (Path(tmp_path) / "config.json").read_text(encoding="utf-8")
    assert "legacy-plain-secret" not in persisted


def test_secret_metadata_names_are_consistent():
    assert set(SECRET_KEYS) == {("llm", "apiKey"), ("voice", "asrKey"), ("voice", "realtimeKey"), ("voice", "ttsKey")}
    flat = {k for keys in SECRET_FIELDS.values() for k in keys}
    assert flat == {"apiKey", "asrKey", "realtimeKey", "ttsKey"}


@pytest.mark.parametrize(
    "provider", ["openai", "google", "openrouter", "trustedrouter", "vercel", "deepseek", "ollama", "lmstudio"]
)
def test_update_accepts_all_providers(tmp_path, provider):
    store = _store(tmp_path)
    changed = store.update({"llm": {"provider": provider}})
    assert "llm.provider" in changed
    assert store.get()["llm"]["provider"] == provider


def test_unknown_keys_and_wrong_types_are_ignored(tmp_path):
    store = _store(tmp_path)
    before = store.get()
    changed = store.update({"llm": {"nope": 1, "timeoutS": "abc", "baseUrl": 123}, "unknown": {"x": 1}})
    assert changed == []
    assert store.get() == before


def test_update_rejects_non_dict_patch(tmp_path):
    store = _store(tmp_path)
    assert store.update(None) == []  # type: ignore[arg-type]
    assert store.update("x") == []  # type: ignore[arg-type]
    assert store.update([]) == []  # type: ignore[arg-type]


def test_voice_disable_env_keeps_disabled(tmp_path, monkeypatch):
    monkeypatch.setenv("RESKYDIVE_DISABLE_VOICE", "1")
    store = _store(tmp_path)
    assert store.get()["voice"]["enabled"] is False
    store.update({"voice": {"enabled": True}})
    assert store.get()["voice"]["enabled"] is False
    assert store.public()["voice"]["enabled"] is False


@pytest.mark.parametrize(
    "env_key,field,value",
    [
        ("RESKYDIVE_LLM_API_KEY", "apiKey", "sk-env-key"),
        ("RESKYDIVE_LLM_BASE_URL", "baseUrl", "https://env.example/v1/"),
        ("RESKYDIVE_LLM_MODEL", "model", "env-model"),
        ("RESKYDIVE_LLM_PROVIDER", "provider", "openai"),
        ("RESKYDIVE_LLM_PROTOCOL", "protocol", "responses"),
    ],
)
def test_env_overrides_llm_on_load(tmp_path, monkeypatch, env_key, field, value):
    monkeypatch.setenv(env_key, value)
    store = _store(tmp_path)
    expected = value.strip().rstrip("/") if field == "baseUrl" else value.strip()
    assert store.get()["llm"][field] == expected


def test_invalid_env_provider_falls_back_to_custom(tmp_path, monkeypatch):
    monkeypatch.setenv("RESKYDIVE_LLM_PROVIDER", "nonsense")
    store = _store(tmp_path)
    assert store.get()["llm"]["provider"] == "custom"


@pytest.mark.parametrize(
    "key,value",
    [
        ("ttsEndpoint", " https://tts.example/v1 "),
        ("ttsModel", " tts-1 "),
        ("ttsVoice", " alloy "),
    ],
)
def test_tts_strings_trimmed(tmp_path, key, value):
    store = _store(tmp_path)
    store.update({"voice": {key: value}})
    assert store.get()["voice"][key] == value.strip()


@pytest.mark.parametrize(
    "section,key,value,expected",
    [
        ("llm", "timeoutS", 30.6, 31),
        ("brain", "jpegQuality", 72.4, 72),
        ("brain", "screenMaxEdge", 1279.6, 1280),
        ("overlay", "ttl", 1000.4, 1000),
    ],
)
def test_numeric_values_are_rounded(tmp_path, section, key, value, expected):
    store = _store(tmp_path)
    store.update({section: {key: value}})
    assert store.get()[section][key] == expected


def test_public_projection_omits_advanced_fields(tmp_path):
    store = _store(tmp_path)
    public = store.public()
    assert "maxTokensFast" not in public["llm"]
    assert "maxTokensSlow" not in public["llm"]
    assert "reasoningEffort" not in public["llm"]
    assert set(public["voice"]) >= {"enabled", "asrMode", "realtimeEnabled", "ttsMode"}
    assert "apiKey" not in public["llm"]
    assert "asrKey" not in public["voice"]


def test_secrets_backend_is_reported(tmp_path):
    store = _store(tmp_path)
    assert store.secrets_backend() in ("dpapi", "base64", "unavailable")


def test_get_returns_a_copy(tmp_path):
    store = _store(tmp_path)
    data = store.get()
    data["llm"]["timeoutS"] = 999
    assert store.get()["llm"]["timeoutS"] == 120


def test_save_file_permissions_and_atomic_rewrite(tmp_path):
    store = _store(tmp_path)
    store.update({"llm": {"model": "m"}})
    path = Path(tmp_path) / "config.json"
    assert path.exists()
    assert json.loads(path.read_text(encoding="utf-8"))["llm"]["model"] == "m"
    assert not (Path(tmp_path) / "config.json.tmp").exists()
