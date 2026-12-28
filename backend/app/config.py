"""Configuration store for Reskydive Brain.

Data directory: ``%LOCALAPPDATA%\\Reskydive`` (override with ``RESKYDIVE_DATA_DIR``).
User settings live in ``<data_dir>/config.json``. API keys are stored there only and are
never returned by :meth:`ConfigStore.public` or written to logs.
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

log = logging.getLogger("reskydive.config")

DEFAULT_LLM_BASE_URL = "https://opencode.ai/inference/go/openai/v1"
DEFAULT_LLM_MODEL = "deepseek-v4.1-flash"
DEFAULT_ASR_MODEL = "FunAudioLLM/SenseVoiceSmall"

SECRET_CLEAR = "__clear__"

DEFAULT_CONFIG: dict[str, Any] = {
    "llm": {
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
    },
    "brain": {
        "screenMaxEdge": 1280,
        "jpegQuality": 72,
        "maxSteps": 50,
        "reflection": True,
        "proactiveWatch": False,
        "watchIntervalS": 6,
        "inactivityLockS": 600,
    },
    "appearance": {"theme": "auto", "position": "top"},
    "shortcut": {"toggle": "Alt+Space"},
    "overlay": {"ttl": 60000},
}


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
# external import sources
# ---------------------------------------------------------------------------


def _app_root() -> Path:
    """Directory that contains bundled resources / neighbouring portable installs."""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parents[1]


def _external_settings_paths() -> list[Path]:
    override = os.environ.get("RESKYDIVE_IMPORT_SETTINGS", "").strip()
    if override:
        return [Path(override)]
    paths: list[Path] = []
    local = os.environ.get("LOCALAPPDATA", "")
    if local:
        paths.append(Path(local) / "MiniSkydive" / "settings.json")
    appdata = os.environ.get("APPDATA", "")
    if appdata:
        paths.append(Path(appdata) / "MiniSkydive" / "settings.json")
    root = _app_root()
    for base in (root, root.parent):
        paths.append(base / "MiniSkydive-Windows" / "settings.json")
    return paths


def _external_env_paths() -> list[Path]:
    override = os.environ.get("RESKYDIVE_IMPORT_ENV_FILE", "").strip()
    if override:
        return [Path(override)]
    paths: list[Path] = [Path("D:/MiniSkydive-Windows/.env.local")]
    root = _app_root()
    for base in (root, root.parent):
        paths.append(base / "MiniSkydive-Windows" / ".env.local")
    local = os.environ.get("LOCALAPPDATA", "")
    if local:
        paths.append(Path(local) / "MiniSkydive" / ".env.local")
    home = os.environ.get("USERPROFILE", "")
    if home:
        paths.append(Path(home) / "MiniSkydive-Windows" / ".env.local")
    return paths


def _flatten_settings(data: dict[str, Any]) -> dict[str, Any]:
    """Flatten one level of nested MiniSkydive-style settings (e.g. ``llm: {url, model}``)."""
    out: dict[str, Any] = {}
    for key, value in data.items():
        if isinstance(value, dict):
            for sub_key, sub_value in value.items():
                if isinstance(sub_value, (str, int, float)):
                    out.setdefault(f"{key}.{sub_key}", sub_value)
                    out.setdefault(sub_key, sub_value)
        elif isinstance(value, (str, int, float)):
            out[key] = value
    return out


def _first_value(mapping: dict[str, Any], keys: list[str]) -> str:
    for key in keys:
        value = mapping.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _read_env_file(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return values
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        if key.lower().startswith("export "):
            key = key[7:].strip()
        value = value.strip().strip('"').strip("'")
        if key and value and key not in values:
            values[key] = value
    return values


def _collect_import_candidates() -> dict[str, str]:
    settings: dict[str, Any] = {}
    for path in _external_settings_paths():
        try:
            if not path.is_file():
                continue
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(data, dict):
            for key, value in _flatten_settings(data).items():
                settings.setdefault(key, value)

    env_values: dict[str, str] = {}
    for path in _external_env_paths():
        for key, value in _read_env_file(path).items():
            env_values.setdefault(key, value)

    base_url = _first_value(settings, ["url", "base_url", "baseUrl", "llm.url", "llm.base_url", "llm.baseUrl"])
    model = _first_value(settings, ["model", "llm.model"])
    api_key = _first_value(env_values, ["SKYDIVE_API_TOKEN", "SKYDIVE_API_KEY", "SKYDIVE_LLM_API_KEY", "LLM_API_KEY", "OPENAI_API_KEY"])
    if not api_key:
        api_key = _first_value(settings, ["apiKey", "api_key", "llm_api_key", "llm.apiKey", "skydive_api_token", "token"])
    asr_mode = _first_value(settings, ["asr_mode", "asrMode", "asr.mode"]).lower()
    asr_endpoint = _first_value(settings, ["asr_endpoint", "asrEndpoint", "asr.endpoint", "asr_url"])
    asr_model = _first_value(settings, ["asr_model", "asrModel", "asr.model"])
    asr_key = _first_value(env_values, ["SKYDIVE_ASR_KEY", "ASR_API_KEY", "SILICONFLOW_API_KEY"])
    if not asr_key:
        asr_key = _first_value(settings, ["asrKey", "asr_key", "asr_api_key", "asr.apiKey"])
    return {
        "baseUrl": base_url,
        "model": model,
        "apiKey": api_key,
        "asrMode": asr_mode,
        "asrEndpoint": asr_endpoint,
        "asrModel": asr_model,
        "asrKey": asr_key,
    }


# ---------------------------------------------------------------------------
# ConfigStore
# ---------------------------------------------------------------------------


class ConfigStore:
    """Thread-safe config store with env overrides and public (redacted) projection."""

    def __init__(self, data_dir: Path | str | None = None) -> None:
        self.data_dir = Path(data_dir) if data_dir else default_data_dir()
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.path = self.data_dir / "config.json"
        self._lock = threading.RLock()
        self._cfg: dict[str, Any] = copy.deepcopy(DEFAULT_CONFIG)
        self.voice_env_disabled = _env_flag("RESKYDIVE_DISABLE_VOICE")
        self._load()

    # -- loading / saving --------------------------------------------------

    def _load(self) -> None:
        loaded: Any = None
        if self.path.is_file():
            try:
                loaded = json.loads(self.path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                loaded = None
        if isinstance(loaded, dict):
            self._apply_loaded(loaded)
        self._apply_env()
        imported: list[str] = []
        if not self._cfg["llm"]["apiKey"]:
            imported = self._apply_import()
        if loaded is None or imported:
            self._save()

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
        if self.voice_env_disabled:
            self._cfg["voice"]["enabled"] = False
        self._normalize()

    def _normalize(self) -> None:
        c = self._cfg
        c["llm"]["baseUrl"] = _str(c["llm"]["baseUrl"]).rstrip("/") or DEFAULT_LLM_BASE_URL
        c["llm"]["model"] = _str(c["llm"]["model"]) or DEFAULT_LLM_MODEL
        c["llm"]["timeoutS"] = int(_clamp(int(c["llm"]["timeoutS"]), 5, 600))
        c["llm"]["maxTokensFast"] = int(_clamp(int(c["llm"]["maxTokensFast"]), 64, 8192))
        c["llm"]["maxTokensSlow"] = int(_clamp(int(c["llm"]["maxTokensSlow"]), 64, 16384))
        c["llm"]["reasoningEffort"] = _str(c["llm"].get("reasoningEffort", ""))
        voice = c["voice"]
        if voice.get("asrMode") not in ("local", "http"):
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
        brain = c["brain"]
        brain["screenMaxEdge"] = int(_clamp(int(brain["screenMaxEdge"]), 320, 3840))
        brain["jpegQuality"] = int(_clamp(int(brain["jpegQuality"]), 30, 95))
        brain["maxSteps"] = int(_clamp(int(brain["maxSteps"]), 1, 100))
        brain["watchIntervalS"] = float(_clamp(float(brain["watchIntervalS"]), 1, 120))
        brain["inactivityLockS"] = int(_clamp(int(brain["inactivityLockS"]), 0, 86400))
        if c["appearance"].get("theme") not in ("auto", "dark", "light"):
            c["appearance"]["theme"] = "auto"
        if c["appearance"].get("position") not in ("top", "bottom"):
            c["appearance"]["position"] = "top"
        if not _str(c["shortcut"].get("toggle", "")):
            c["shortcut"]["toggle"] = "Alt+Space"
        c["overlay"]["ttl"] = int(_clamp(int(c["overlay"]["ttl"]), 500, 600000))

    def _save(self) -> None:
        tmp = self.path.with_suffix(".json.tmp")
        try:
            tmp.write_text(json.dumps(self._cfg, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, self.path)
        except OSError:
            pass

    # -- public API ---------------------------------------------------------

    def get(self) -> dict[str, Any]:
        with self._lock:
            return copy.deepcopy(self._cfg)

    def voice_enabled(self) -> bool:
        with self._lock:
            return bool(self._cfg["voice"]["enabled"]) and not self.voice_env_disabled

    def public(self) -> dict[str, Any]:
        with self._lock:
            c = self._cfg
            return {
                "llm": {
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
                },
                "brain": dict(c["brain"]),
                "appearance": dict(c["appearance"]),
                "shortcut": dict(c["shortcut"]),
                "overlay": dict(c["overlay"]),
            }

    def update(self, patch: dict[str, Any]) -> list[str]:
        """Merge a partial UI patch; returns the changed leaf paths."""
        if not isinstance(patch, dict):
            return []
        changed: list[str] = []
        with self._lock:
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
                    if key in ("apiKey", "asrKey"):
                        if value is None:
                            continue
                        if not isinstance(value, str):
                            continue
                        if value == "":
                            continue  # empty means "do not change"
                        new = "" if value == SECRET_CLEAR else value.strip()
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
                # normalization may fold changes away; recompute changed set conservatively
                self._save()
        return changed

    # -- external import ----------------------------------------------------

    def _apply_import(self) -> list[str]:
        candidates = _collect_import_candidates()
        imported: list[str] = []
        llm = self._cfg["llm"]
        voice = self._cfg["voice"]
        if candidates["apiKey"] and not llm["apiKey"]:
            llm["apiKey"] = candidates["apiKey"]
            imported.append("llm.apiKey")
        if candidates["baseUrl"] and candidates["baseUrl"].rstrip("/") != llm["baseUrl"]:
            if llm["baseUrl"] in ("", DEFAULT_LLM_BASE_URL):
                llm["baseUrl"] = candidates["baseUrl"].rstrip("/")
                imported.append("llm.baseUrl")
        if candidates["model"] and candidates["model"] != llm["model"]:
            if llm["model"] in ("", DEFAULT_LLM_MODEL):
                llm["model"] = candidates["model"]
                imported.append("llm.model")
        if candidates["asrEndpoint"] and not voice["asrEndpoint"]:
            voice["asrEndpoint"] = candidates["asrEndpoint"]
            imported.append("voice.asrEndpoint")
        if candidates["asrModel"] and candidates["asrModel"] != voice["asrModel"]:
            if voice["asrModel"] in ("", DEFAULT_ASR_MODEL):
                voice["asrModel"] = candidates["asrModel"]
                imported.append("voice.asrModel")
        if candidates["asrKey"] and not voice["asrKey"]:
            voice["asrKey"] = candidates["asrKey"]
            imported.append("voice.asrKey")
        if candidates["asrMode"] == "http" and voice["asrMode"] == "local" and voice["asrEndpoint"]:
            if voice["asrKey"] or not candidates["asrKey"]:
                # Only auto-switch to remote ASR when a key is available for it.
                if voice["asrKey"]:
                    voice["asrMode"] = "http"
                    imported.append("voice.asrMode")
        self._normalize()
        return imported

    def import_external(self) -> dict[str, Any]:
        with self._lock:
            imported = self._apply_import()
            if imported:
                self._save()
        ok = bool(imported)
        return {
            "ok": ok,
            "message": "已从 MiniSkydive 导入配置" if ok else "未找到可导入的配置（或当前配置已完整）",
            "config": self.public(),
            "imported": imported,
        }
