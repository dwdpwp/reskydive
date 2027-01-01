"""Configuration store for Reskydive Brain.

Data directory: ``%LOCALAPPDATA%\\Reskydive`` (override with ``RESKYDIVE_DATA_DIR``).
User settings live in ``<data_dir>/config.json``.  API keys and other secrets
are stored separately in ``<data_dir>/secrets.enc`` protected by the OS secret
store (:mod:`app.secrets`); they are never returned by :meth:`ConfigStore.public`
or written to logs.  Older config files that still contain plaintext keys are
migrated on load and rewritten without secrets.
"""

from __future__ import annotations

import copy
import json
import logging
import os
import sys
import tempfile
import threading
from pathlib import Path
from typing import Any

from .secrets import SecretStore, SecretStoreError

log = logging.getLogger("reskydive.config")

DEFAULT_LLM_BASE_URL = ""
DEFAULT_LLM_MODEL = ""
DEFAULT_ASR_MODEL = "FunAudioLLM/SenseVoiceSmall"

SECRET_CLEAR = "__clear__"

SECRET_FIELDS: dict[str, tuple[str, ...]] = {
    "llm": ("apiKey",),
    "voice": ("asrKey", "realtimeKey", "ttsKey"),
}
SECRET_KEYS: dict[tuple[str, str], str] = {
    ("llm", "apiKey"): "llm.apiKey",
    ("voice", "asrKey"): "voice.asrKey",
    ("voice", "realtimeKey"): "voice.realtimeKey",
    ("voice", "ttsKey"): "voice.ttsKey",
}

# Secrets are bound to the connection parameters they authenticate.  When any
# of these parameters changes, the old secret must not be silently reused for
# a different endpoint/provider: it is cleared unless the same update carries
# an explicit non-empty replacement.
SECRET_BINDINGS: dict[tuple[str, str], tuple[str, ...]] = {
    ("llm", "apiKey"): ("provider", "protocol", "baseUrl"),
    ("voice", "asrKey"): ("asrMode", "asrEndpoint", "asrModel"),
    ("voice", "realtimeKey"): ("realtimeProvider", "realtimeEndpoint", "realtimeModel"),
    ("voice", "ttsKey"): ("ttsMode", "ttsEndpoint", "ttsModel"),
}
LLM_CONNECTION_FIELDS: tuple[str, ...] = ("provider", "protocol", "baseUrl")

REVIEW_MODES = frozenset({"matters", "all", "never"})
DEFAULT_REVIEW_MODE = "matters"

DEFAULT_CONFIG: dict[str, Any] = {
    "llm": {
        "provider": "custom",
        "protocol": "auto",
        "baseUrl": DEFAULT_LLM_BASE_URL,
        "model": DEFAULT_LLM_MODEL,
        "apiKey": "",
        "timeoutS": 120,
        "maxTokensFast": 768,
        "maxTokensSlow": 4096,
        "reasoningEffort": "",
    },
    "voice": {
        "enabled": True,
        "asrMode": "local",
        "language": "",
        "asrEndpoint": "",
        "asrModel": DEFAULT_ASR_MODEL,
        "asrKey": "",
        "realtimeEnabled": False,
        "realtimeProvider": "openai",
        "realtimeEndpoint": "",
        "realtimeModel": "",
        "realtimeKey": "",
        "ttsMode": "off",
        "ttsEndpoint": "",
        "ttsModel": "",
        "ttsVoice": "",
        "ttsKey": "",
        "earlyPartial": False,
        "wakeWord": "",
    },
    "brain": {
        "screenMaxEdge": 1280,
        "jpegQuality": 72,
        "maxSteps": 20,
        "reflection": True,
        "inactivityLockS": 600,
        "contextWindowTokens": 131072,
        "contextRolloverPct": 85,
        "prefillOnRollover": True,
        "approvalTimeoutS": 120,
        "proactiveScreenWatch": False,
        "proactiveIntervalS": 5,
        "proactiveChangeRatioPct": 3,
        "proactiveCooldownS": 30,
    },
    "browser": {
        "enabled": True,
        "timeoutS": 20,
        "maxPages": 1,
    },
    "guard": {"reviewMode": "matters"},
    "appearance": {"theme": "auto", "position": "top"},
    "shortcut": {"toggle": "Alt+Space"},
    "overlay": {"ttl": 60000},
}

LLM_PROVIDERS = frozenset(
    {"custom", "openai", "google", "openrouter", "trustedrouter", "vercel", "deepseek", "ollama", "lmstudio"}
)
LLM_PROTOCOLS = frozenset({"auto", "chat", "responses", "gemini"})
REALTIME_PROVIDERS = frozenset({"off", "openai", "gemini", "stream"})
TTS_MODES = frozenset({"off", "local", "remote"})
ASR_MODES = frozenset({"local", "remote"})


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def _env_flag(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in ("1", "true", "yes", "on")


def _probe_writable_dir(path: Path) -> bool:
    """Return True when ``path`` can be created and written to."""
    try:
        path.mkdir(parents=True, exist_ok=True)
        probe = path / f".write-test-{os.getpid()}.tmp"
        probe.write_bytes(b"ok")
        try:
            probe.unlink()
        except OSError:
            pass
        return True
    except OSError:
        return False


def default_data_dir() -> Path:
    """Pick the best writable data directory.

    Order: ``RESKYDIVE_DATA_DIR`` -> ``%LOCALAPPDATA%\\Reskydive`` ->
    ``<repo>/backend/.data`` -> ``%TEMP%\\reskydive-data``.

    The fallbacks exist because a low-integrity dev process (e.g. a backend
    launched from a workspace that carries a Low integrity label) cannot
    create files under a Medium-integrity ``%LOCALAPPDATA%`` (WinError 5).
    The packaged app runs at Medium integrity and keeps using
    ``%LOCALAPPDATA%\\Reskydive``. Each fallback logs a warning.
    """
    candidates: list[tuple[Path, str]] = []
    env = os.environ.get("RESKYDIVE_DATA_DIR", "").strip()
    if env:
        candidates.append((Path(env).expanduser(), "RESKYDIVE_DATA_DIR"))
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        candidates.append((Path(base) / "Reskydive", "%LOCALAPPDATA%"))
    else:
        candidates.append((Path.home() / ".local" / "share" / "reskydive", "~/.local/share"))

    if getattr(sys, "frozen", False):
        project_root = Path(sys.executable).resolve().parent
        repo_fallback = project_root / ".data"
    else:
        project_root = Path(__file__).resolve().parents[2]
        repo_fallback = project_root / "backend" / ".data"
    candidates.append((repo_fallback, "repo .data"))
    temp_base = os.environ.get("TEMP") or os.environ.get("TMP") or tempfile.gettempdir()
    candidates.append((Path(temp_base) / "reskydive-data", "%TEMP%"))

    seen: set[str] = set()
    for index, (candidate, label) in enumerate(candidates):
        key = str(candidate).lower()
        if key in seen:
            continue
        seen.add(key)
        if _probe_writable_dir(candidate):
            if index > 0:
                log.warning(
                    "data dir %s (%s) is not writable; falling back to %s",
                    candidates[0][0],
                    candidates[0][1],
                    candidate,
                )
            return candidate
        if index == 0:
            log.warning("data dir %s (%s) is not writable; trying fallbacks", candidate, label)
    # Nothing writable: still return the final candidate so callers fail loudly
    # at the actual write instead of silently misbehaving.
    return candidates[-1][0]


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _clamp(value: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, value))


def _str(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


# ---------------------------------------------------------------------------
# ConfigStore
# ---------------------------------------------------------------------------


class ConfigStore:
    """Thread-safe config store with env overrides and public (redacted) projection."""

    def __init__(self, data_dir: Path | str | None = None) -> None:
        self.data_dir = Path(data_dir) if data_dir else default_data_dir()
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.path = self.data_dir / "config.json"
        self.secrets_path = self.data_dir / "secrets.enc"
        self._lock = threading.RLock()
        self._cfg: dict[str, Any] = copy.deepcopy(DEFAULT_CONFIG)
        self.voice_env_disabled = _env_flag("RESKYDIVE_DISABLE_VOICE")
        self._secret_store: SecretStore | None = None
        try:
            self._secret_store = SecretStore(self.data_dir)
        except Exception as exc:  # keep the app usable if OS crypto is unavailable
            log.warning("无法初始化密钥存储: %s", exc)
            self._secret_store = None
        self._load()

    # -- loading / saving --------------------------------------------------

    def _load(self) -> None:
        loaded: Any = None
        if self.path.is_file():
            try:
                loaded = json.loads(self.path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                loaded = None
        dirty = loaded is None
        if isinstance(loaded, dict):
            self._apply_loaded(loaded)
            dirty = self._load_secrets(loaded) or dirty
        self._apply_env()
        if dirty:
            self._save()

    def _load_secrets(self, raw: dict[str, Any]) -> bool:
        """Move any legacy plaintext secrets into the protected store.

        Returns True when config.json should be rewritten without secrets.
        """
        migrated = False
        for section, keys in SECRET_FIELDS.items():
            raw_section = raw.get(section) if isinstance(raw.get(section), dict) else {}
            for key in keys:
                name = SECRET_KEYS[(section, key)]
                plain = self._cfg[section].get(key, "")
                stored = ""
                if self._secret_store is not None:
                    try:
                        stored = self._secret_store.get(name)
                    except Exception as exc:
                        log.warning("读取密钥 %s 失败: %s", name, exc)
                if stored:
                    self._cfg[section][key] = stored
                elif plain:
                    if self._secret_store is not None:
                        try:
                            self._secret_store.set(name, plain)
                        except (SecretStoreError, OSError) as exc:
                            log.error("无法加密保存密钥 %s: %s", name, exc)
                    self._cfg[section][key] = plain
                else:
                    self._cfg[section][key] = ""
                if isinstance(raw_section, dict) and raw_section.get(key):
                    migrated = True
        return migrated

    def _apply_loaded(self, data: dict[str, Any]) -> None:
        for section, defaults in DEFAULT_CONFIG.items():
            incoming = data.get(section)
            if not isinstance(incoming, dict):
                continue
            for key, default in defaults.items():
                if key not in incoming:
                    continue
                value = incoming[key]
                if isinstance(default, bool):
                    if isinstance(value, bool):
                        self._cfg[section][key] = value
                elif isinstance(default, int) and not isinstance(default, bool):
                    if _is_number(value):
                        self._cfg[section][key] = int(round(value))
                elif isinstance(default, str):
                    if isinstance(value, str):
                        self._cfg[section][key] = value
        self._normalize()

    def _apply_env(self) -> None:
        env = os.environ
        llm = self._cfg["llm"]
        if env.get("RESKYDIVE_LLM_API_KEY", "").strip():
            llm["apiKey"] = env["RESKYDIVE_LLM_API_KEY"].strip()
        if env.get("RESKYDIVE_LLM_BASE_URL", "").strip():
            llm["baseUrl"] = env["RESKYDIVE_LLM_BASE_URL"].strip().rstrip("/")
        if env.get("RESKYDIVE_LLM_MODEL", "").strip():
            llm["model"] = env["RESKYDIVE_LLM_MODEL"].strip()
        if env.get("RESKYDIVE_LLM_PROVIDER", "").strip():
            llm["provider"] = env["RESKYDIVE_LLM_PROVIDER"].strip()
        if env.get("RESKYDIVE_LLM_PROTOCOL", "").strip():
            llm["protocol"] = env["RESKYDIVE_LLM_PROTOCOL"].strip()
        if self.voice_env_disabled:
            self._cfg["voice"]["enabled"] = False
        self._normalize()

    def _normalize(self) -> None:
        c = self._cfg
        llm = c["llm"]
        if llm.get("provider") not in LLM_PROVIDERS:
            llm["provider"] = "custom"
        if llm.get("protocol") not in LLM_PROTOCOLS:
            llm["protocol"] = "auto"
        llm["baseUrl"] = _str(llm["baseUrl"]).rstrip("/")
        llm["model"] = _str(llm["model"])
        llm["timeoutS"] = int(_clamp(int(llm["timeoutS"]), 5, 600))
        llm["maxTokensFast"] = int(_clamp(int(llm["maxTokensFast"]), 64, 8192))
        llm["maxTokensSlow"] = int(_clamp(int(llm["maxTokensSlow"]), 64, 16384))
        llm["reasoningEffort"] = _str(llm.get("reasoningEffort", ""))
        voice = c["voice"]
        if voice.get("asrMode") == "http":
            voice["asrMode"] = "remote"
        if voice.get("asrMode") not in ASR_MODES:
            voice["asrMode"] = "local"
        lang = _str(voice.get("language", "")).lower()
        if lang == "auto":
            lang = ""
        if lang not in ("", "zh", "en", "ja", "ko", "yue"):
            lang = ""
        voice["language"] = lang
        voice["enabled"] = bool(voice.get("enabled", True)) and not self.voice_env_disabled
        voice["asrEndpoint"] = _str(voice.get("asrEndpoint", ""))
        voice["asrModel"] = _str(voice.get("asrModel", "")) or DEFAULT_ASR_MODEL
        voice["realtimeEnabled"] = bool(voice.get("realtimeEnabled", False))
        if voice.get("realtimeProvider") not in REALTIME_PROVIDERS:
            voice["realtimeProvider"] = "openai"
        voice["realtimeEndpoint"] = _str(voice.get("realtimeEndpoint", ""))
        voice["realtimeModel"] = _str(voice.get("realtimeModel", ""))
        if voice.get("ttsMode") not in TTS_MODES:
            voice["ttsMode"] = "off"
        for key in ("ttsEndpoint", "ttsModel", "ttsVoice"):
            voice[key] = _str(voice.get(key, ""))
        brain = c["brain"]
        brain["screenMaxEdge"] = int(_clamp(int(brain["screenMaxEdge"]), 320, 3840))
        brain["jpegQuality"] = int(_clamp(int(brain["jpegQuality"]), 30, 95))
        # Hard product safety limit: no turn may execute more than 20 steps.
        brain["maxSteps"] = int(_clamp(int(brain["maxSteps"]), 1, 20))
        brain["inactivityLockS"] = int(_clamp(int(brain["inactivityLockS"]), 0, 86400))
        brain["contextWindowTokens"] = int(_clamp(int(brain.get("contextWindowTokens", 131072)), 4096, 2000000))
        brain["contextRolloverPct"] = int(_clamp(int(brain.get("contextRolloverPct", 85)), 50, 90))
        brain["prefillOnRollover"] = bool(brain.get("prefillOnRollover", True))
        brain["approvalTimeoutS"] = int(_clamp(int(brain.get("approvalTimeoutS", 120)), 1, 600))
        brain["proactiveScreenWatch"] = bool(brain.get("proactiveScreenWatch", False))
        brain["proactiveIntervalS"] = int(_clamp(int(brain.get("proactiveIntervalS", 5)), 1, 300))
        brain["proactiveChangeRatioPct"] = int(_clamp(int(brain.get("proactiveChangeRatioPct", 3)), 1, 100))
        brain["proactiveCooldownS"] = int(_clamp(int(brain.get("proactiveCooldownS", 30)), 0, 3600))
        voice["earlyPartial"] = bool(voice.get("earlyPartial", False))
        voice["wakeWord"] = _str(voice.get("wakeWord", ""))[:80]
        browser = c["browser"]
        browser["enabled"] = bool(browser.get("enabled", True))
        browser["timeoutS"] = int(_clamp(int(browser.get("timeoutS", 20)), 1, 120))
        browser["maxPages"] = int(_clamp(int(browser.get("maxPages", 1)), 1, 4))
        guard = c.setdefault("guard", {})
        if not isinstance(guard, dict):
            guard = {}
            c["guard"] = guard
        if guard.get("reviewMode") not in REVIEW_MODES:
            guard["reviewMode"] = DEFAULT_REVIEW_MODE
        if c["appearance"].get("theme") not in ("auto", "dark", "light"):
            c["appearance"]["theme"] = "auto"
        if c["appearance"].get("position") not in ("top", "bottom"):
            c["appearance"]["position"] = "top"
        if not _str(c["shortcut"].get("toggle", "")):
            c["shortcut"]["toggle"] = "Alt+Space"
        c["overlay"]["ttl"] = int(_clamp(int(c["overlay"]["ttl"]), 500, 600000))

    def _public_config(self) -> dict[str, Any]:
        clean = copy.deepcopy(self._cfg)
        for section, keys in SECRET_FIELDS.items():
            for key in keys:
                clean[section][key] = ""
        return clean

    def _save(self) -> None:
        tmp = self.path.with_suffix(".json.tmp")
        try:
            tmp.write_text(json.dumps(self._public_config(), ensure_ascii=False, indent=2), encoding="utf-8")
            try:
                os.chmod(tmp, 0o600)
            except OSError:
                pass
            os.replace(tmp, self.path)
            try:
                os.chmod(self.path, 0o600)
            except OSError:
                pass
        except OSError:
            log.exception("无法写入配置 %s", self.path)

    # -- public API ---------------------------------------------------------

    def get(self) -> dict[str, Any]:
        with self._lock:
            return copy.deepcopy(self._cfg)

    def voice_enabled(self) -> bool:
        with self._lock:
            return bool(self._cfg["voice"]["enabled"]) and not self.voice_env_disabled

    def secrets_backend(self) -> str:
        if self._secret_store is None:
            return "unavailable"
        return self._secret_store.backend

    def public(self) -> dict[str, Any]:
        with self._lock:
            c = self._cfg
            return {
                "llm": {
                    "provider": c["llm"]["provider"],
                    "protocol": c["llm"]["protocol"],
                    "baseUrl": c["llm"]["baseUrl"],
                    "model": c["llm"]["model"],
                    "apiKeySet": bool(c["llm"]["apiKey"]),
                    "timeoutS": c["llm"]["timeoutS"],
                },
                "voice": {
                    "enabled": bool(c["voice"]["enabled"]) and not self.voice_env_disabled,
                    "asrMode": c["voice"]["asrMode"],
                    "language": c["voice"]["language"],
                    "asrEndpoint": c["voice"]["asrEndpoint"],
                    "asrModel": c["voice"]["asrModel"],
                    "asrKeySet": bool(c["voice"]["asrKey"]),
                    "realtimeEnabled": bool(c["voice"]["realtimeEnabled"]),
                    "realtimeProvider": c["voice"]["realtimeProvider"],
                    "realtimeEndpoint": c["voice"]["realtimeEndpoint"],
                    "realtimeModel": c["voice"]["realtimeModel"],
                    "realtimeKeySet": bool(c["voice"]["realtimeKey"]),
                    "ttsMode": c["voice"]["ttsMode"],
                    "ttsEndpoint": c["voice"]["ttsEndpoint"],
                    "ttsModel": c["voice"]["ttsModel"],
                    "ttsVoice": c["voice"]["ttsVoice"],
                    "ttsKeySet": bool(c["voice"]["ttsKey"]),
                    "earlyPartial": bool(c["voice"]["earlyPartial"]),
                    "wakeWord": c["voice"]["wakeWord"],
                },
                "brain": dict(c["brain"]),
                "browser": dict(c["browser"]),
                "guard": {"reviewMode": c["guard"]["reviewMode"]},
                "appearance": dict(c["appearance"]),
                "shortcut": dict(c["shortcut"]),
                "overlay": dict(c["overlay"]),
            }

    def update(self, patch: dict[str, Any]) -> list[str]:
        """Merge a partial UI patch; returns the changed leaf paths."""
        if not isinstance(patch, dict):
            return []
        changed: list[str] = []
        secret_updates: dict[str, str] = {}
        explicit_secrets: set[tuple[str, str]] = set()
        with self._lock:
            connections_before = {
                (section, secret_key): tuple(self._cfg[section].get(field) for field in fields)
                for (section, secret_key), fields in SECRET_BINDINGS.items()
            }
            llm_before = tuple(self._cfg["llm"].get(field) for field in LLM_CONNECTION_FIELDS)
            for section, defaults in DEFAULT_CONFIG.items():
                incoming = patch.get(section)
                if not isinstance(incoming, dict):
                    continue
                target = self._cfg[section]
                for key, default in defaults.items():
                    if key not in incoming:
                        continue
                    value = incoming[key]
                    old = target.get(key)
                    new = old
                    if key in SECRET_FIELDS.get(section, ()):
                        if value is None:
                            continue
                        if not isinstance(value, str):
                            continue
                        text = value.strip()
                        if text == "":
                            continue  # empty (or blank) means "do not change"
                        new = "" if text == SECRET_CLEAR else text
                        if new != old:
                            name = SECRET_KEYS[(section, key)]
                            if self._secret_store is not None:
                                try:
                                    self._secret_store.set(name, new)
                                except (SecretStoreError, OSError) as exc:
                                    log.error("无法保存密钥 %s: %s", name, exc)
                                    continue
                            secret_updates[name] = new
                        explicit_secrets.add((section, key))
                    elif section == "guard" and key == "reviewMode":
                        if isinstance(value, str) and value in REVIEW_MODES:
                            new = value
                    elif key == "enabled" and section == "voice":
                        if isinstance(value, bool):
                            if value and self.voice_env_disabled:
                                new = False
                            else:
                                new = value
                    elif isinstance(default, bool):
                        if isinstance(value, bool):
                            new = value
                    elif isinstance(default, int) and not isinstance(default, bool):
                        if _is_number(value):
                            new = int(round(value))
                    elif isinstance(default, str):
                        if isinstance(value, str):
                            new = value.strip()
                            if section == "llm" and key == "baseUrl":
                                new = new.rstrip("/")
                    if new != old:
                        target[key] = new
                        changed.append(f"{section}.{key}")
            if changed:
                self._normalize()
            # A secret is bound to the connection parameters it authenticates:
            # when those change and no explicit replacement was provided in the
            # same patch, clear the old secret from both memory and SecretStore.
            for (section, key), fields in SECRET_BINDINGS.items():
                if (section, key) in explicit_secrets:
                    continue
                before = connections_before[(section, key)]
                after = tuple(self._cfg[section].get(field) for field in fields)
                if after == before:
                    continue
                if not self._cfg[section].get(key):
                    continue
                name = SECRET_KEYS[(section, key)]
                if self._secret_store is not None:
                    try:
                        self._secret_store.set(name, "")
                    except (SecretStoreError, OSError) as exc:
                        log.error("无法清除绑定密钥 %s: %s", name, exc)
                self._cfg[section][key] = ""
                path = f"{section}.{key}"
                if path not in changed:
                    changed.append(path)
            # Opensky semantics: changing the LLM connection while reviewMode
            # is "never" must not silently carry that mode to another backend.
            llm_after = tuple(self._cfg["llm"].get(field) for field in LLM_CONNECTION_FIELDS)
            if self._cfg["guard"]["reviewMode"] == "never" and llm_after != llm_before:
                self._cfg["guard"]["reviewMode"] = DEFAULT_REVIEW_MODE
                if "guard.reviewMode" not in changed:
                    changed.append("guard.reviewMode")
            if changed:
                self._save()
        return changed
