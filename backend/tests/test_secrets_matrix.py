"""Parameterized tests for OS-protected secret envelopes and SecretStore."""

from __future__ import annotations

import base64
import json
import os
from pathlib import Path

import pytest

from app.secrets import SECRET_NAMES, SecretStore, protect, unprotect

ROUNDTRIP = [
    "sk-123",
    "a",
    "hello world",
    "中文密钥",
    "pässwörd",
    "line1\nline2",
    "sk-" + "x" * 200,
    "  spaces  ",
    "symbols !@#$%^&*()_+-=[]{}|;:'\",.<>/?",
    "oc_sk_example_token",
    "0",
    "null",
    "undefined",
    "NaN",
]


@pytest.mark.parametrize("value", ROUNDTRIP)
def test_protect_unprotect_roundtrip(value):
    env = protect(value)
    assert isinstance(env, dict)
    assert env["v"] == 1
    assert env["alg"] in ("dpapi", "file")
    assert isinstance(env["data"], str) and env["data"]
    if len(value) >= 6:
        assert value not in env["data"]  # base64 at minimum is not the plaintext
    assert unprotect(env) == value


@pytest.mark.parametrize("value", ROUNDTRIP[:6])
def test_envelope_is_json_safe_and_hides_plaintext(value):
    dumped = json.dumps(protect(value))
    if len(value) >= 4:
        assert value not in dumped
    assert json.loads(dumped)["v"] == 1


@pytest.mark.parametrize(
    "env",
    [
        None,
        "x",
        [],
        {},
        {"data": ""},
        {"data": 3},
        {"data": "not-base64!"},
        {"alg": "bogus", "data": base64.b64encode(b"x").decode()},
        {"alg": "file", "data": base64.b64encode(b"\xff\xfe").decode()},
    ],
)
def test_invalid_envelopes_return_none(env):
    assert unprotect(env) is None


def test_tampered_dpapi_envelope_returns_none():
    if os.name != "nt":
        pytest.skip("DPAPI only on Windows")
    env = protect("secret-value")
    raw = base64.b64decode(env["data"])
    tampered = dict(env)
    tampered["data"] = base64.b64encode(raw[:-1] + bytes([raw[-1] ^ 0xFF])).decode()
    assert unprotect(tampered) is None


def test_secret_store_roundtrip_all_names(tmp_path):
    store = SecretStore(tmp_path)
    for name in SECRET_NAMES:
        assert store.get(name) == ""
        assert not store.has(name)
    values = {name: f"value-{i}" for i, name in enumerate(SECRET_NAMES)}
    for name, value in values.items():
        store.set(name, value)
    for name, value in values.items():
        assert store.get(name) == value
        assert store.has(name)
    reopened = SecretStore(tmp_path)
    for name, value in values.items():
        assert reopened.get(name) == value
    assert store.backend in ("dpapi", "file")
    raw = (Path(tmp_path) / "secrets.enc").read_text(encoding="utf-8")
    for value in values.values():
        assert value not in raw


def test_secret_store_remove_with_empty_string(tmp_path):
    store = SecretStore(tmp_path)
    store.set("llm.apiKey", "sk-x")
    assert store.has("llm.apiKey")
    store.set("llm.apiKey", "")
    assert store.get("llm.apiKey") == ""
    assert not store.has("llm.apiKey")
    assert SecretStore(tmp_path).get("llm.apiKey") == ""


def test_secret_store_rejects_unknown_name(tmp_path):
    store = SecretStore(tmp_path)
    with pytest.raises(KeyError):
        store.set("llm.apiKey.extra", "x")


def test_secret_store_set_many(tmp_path):
    store = SecretStore(tmp_path)
    store.set_many({"llm.apiKey": "a", "voice.ttsKey": "b", "unknown": "c"})
    assert store.get("llm.apiKey") == "a"
    assert store.get("voice.ttsKey") == "b"
    assert store.get("voice.asrKey") == ""
    snapshot = store.snapshot()
    assert snapshot["llm.apiKey"] == "a"
    assert snapshot["voice.ttsKey"] == "b"


def test_secret_store_corrupt_file_is_ignored(tmp_path):
    (Path(tmp_path) / "secrets.enc").write_text("{not-json", encoding="utf-8")
    store = SecretStore(tmp_path)
    assert store.snapshot() == {name: "" for name in SECRET_NAMES}


def test_secret_store_plaintext_file_is_never_written(tmp_path):
    store = SecretStore(tmp_path)
    store.set("llm.apiKey", "super-secret-value")
    text = (Path(tmp_path) / "secrets.enc").read_text(encoding="utf-8")
    payload = json.loads(text)
    assert payload["version"] == 1
    assert "super-secret-value" not in text
    assert payload["secrets"]["llm.apiKey"]["alg"] in ("dpapi", "file")


def test_secret_store_empty_file_not_created_until_set(tmp_path):
    store = SecretStore(tmp_path)
    assert not (Path(tmp_path) / "secrets.enc").exists()
    store.set("voice.asrKey", "k")
    assert (Path(tmp_path) / "secrets.enc").exists()
