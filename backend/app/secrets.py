"""OS-protected storage for local secrets (LLM / ASR / realtime / TTS keys).

The product is Windows-first.  On Windows this module uses the Win32 Data
Protection API (DPAPI, CurrentUser scope), which is the same primitive
Electron's ``safeStorage`` uses on Windows.  Encrypted blobs are bound to the
current Windows user account and stored with mode 0600 in
``<data_dir>/secrets.enc``.

On non-Windows hosts the module falls back to a 0600 permission file with
base64-only storage and logs a warning: there is no secure OS keychain
available without external dependencies.  That fallback is *not* equivalent to
DPAPI and is only meant for development/CI.  It never stores plaintext API
keys in config.json.
"""

from __future__ import annotations

import base64
import ctypes
import json
import logging
import os
import threading
from pathlib import Path
from typing import Any

log = logging.getLogger("reskydive.secrets")

SECRET_NAMES = (
    "llm.apiKey",
    "voice.asrKey",
    "voice.realtimeKey",
    "voice.ttsKey",
)


class SecretStoreError(RuntimeError):
    """Raised when the OS protection primitive is unavailable or fails."""


def _is_windows() -> bool:
    return os.name == "nt"


def _dpapi_protect(data: bytes) -> bytes:
    if not _is_windows():
        raise SecretStoreError("DPAPI is only available on Windows")
    from ctypes import wintypes

    class DATA_BLOB(ctypes.Structure):
        _fields_ = [
            ("cbData", wintypes.DWORD),
            ("pbData", ctypes.POINTER(ctypes.c_char)),
        ]

    crypt32 = ctypes.windll.crypt32
    kernel32 = ctypes.windll.kernel32
    crypt32.CryptProtectData.argtypes = [
        ctypes.POINTER(DATA_BLOB),
        wintypes.LPCWSTR,
        ctypes.POINTER(DATA_BLOB),
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(DATA_BLOB),
    ]
    crypt32.CryptProtectData.restype = wintypes.BOOL
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p

    buf = ctypes.create_string_buffer(data, len(data))
    blob_in = DATA_BLOB(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))
    blob_out = DATA_BLOB()
    # CRYPTPROTECT_UI_FORBIDDEN = 0x01
    ok = crypt32.CryptProtectData(
        ctypes.byref(blob_in), "Reskydive secret", None, None, None, 0x01, ctypes.byref(blob_out)
    )
    if not ok:
        raise SecretStoreError(f"CryptProtectData failed: {ctypes.WinError()}")
    try:
        return ctypes.string_at(blob_out.pbData, blob_out.cbData)
    finally:
        if blob_out.pbData:
            kernel32.LocalFree(blob_out.pbData)


def _dpapi_unprotect(data: bytes) -> bytes:
    if not _is_windows():
        raise SecretStoreError("DPAPI is only available on Windows")
    from ctypes import wintypes

    class DATA_BLOB(ctypes.Structure):
        _fields_ = [
            ("cbData", wintypes.DWORD),
            ("pbData", ctypes.POINTER(ctypes.c_char)),
        ]

    crypt32 = ctypes.windll.crypt32
    kernel32 = ctypes.windll.kernel32
    crypt32.CryptUnprotectData.argtypes = [
        ctypes.POINTER(DATA_BLOB),
        ctypes.POINTER(wintypes.LPWSTR),
        ctypes.POINTER(DATA_BLOB),
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(DATA_BLOB),
    ]
    crypt32.CryptUnprotectData.restype = wintypes.BOOL
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p

    buf = ctypes.create_string_buffer(data, len(data))
    blob_in = DATA_BLOB(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))
    blob_out = DATA_BLOB()
    description = ctypes.c_wchar_p()
    ok = crypt32.CryptUnprotectData(
        ctypes.byref(blob_in), ctypes.byref(description), None, None, None, 0x01, ctypes.byref(blob_out)
    )
    if not ok:
        raise SecretStoreError(f"CryptUnprotectData failed: {ctypes.WinError()}")
    try:
        return ctypes.string_at(blob_out.pbData, blob_out.cbData)
    finally:
        if blob_out.pbData:
            kernel32.LocalFree(blob_out.pbData)
        if description:
            kernel32.LocalFree(description)


def protect(value: str) -> dict[str, str]:
    """Return a JSON-safe protected envelope for a secret string."""
    raw = value.encode("utf-8")
    if _is_windows():
        try:
            return {
                "v": 1,
                "alg": "dpapi",
                "data": base64.b64encode(_dpapi_protect(raw)).decode("ascii"),
            }
        except Exception as exc:  # pragma: no cover - depends on host crypto
            raise SecretStoreError(f"无法使用系统密钥保护: {exc}") from exc
    log.warning("DPAPI 不可用（非 Windows），密钥仅以 0600 文件权限保存")
    return {"v": 1, "alg": "file", "data": base64.b64encode(raw).decode("ascii")}


def unprotect(envelope: Any) -> str | None:
    """Decode a protected envelope.  Returns None when it cannot be read."""
    if not isinstance(envelope, dict):
        return None
    data = envelope.get("data")
    if not isinstance(data, str) or (not data and envelope.get("alg") != "file"):
        return None
    try:
        raw = base64.b64decode(data)
        if envelope.get("alg") == "dpapi":
            if not _is_windows():
                return None
            return _dpapi_unprotect(raw).decode("utf-8")
        if envelope.get("alg") == "file":
            return raw.decode("utf-8")
    except Exception as exc:
        log.warning("无法解密已保存的密钥: %s", exc)
        return None
    return None


class SecretStore:
    """Thread-safe load/save store for the four secret fields."""

    def __init__(self, data_dir: Path | str) -> None:
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.path = self.data_dir / "secrets.enc"
        self._lock = threading.RLock()
        self._values: dict[str, str] = {}
        self._load()

    @property
    def backend(self) -> str:
        return "dpapi" if _is_windows() else "file"

    def _load(self) -> None:
        if not self.path.is_file():
            return
        try:
            payload = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            log.warning("无法读取密钥文件: %s", exc)
            return
        if not isinstance(payload, dict):
            return
        values = payload.get("secrets")
        if not isinstance(values, dict):
            return
        for name in SECRET_NAMES:
            value = unprotect(values.get(name))
            if value:
                self._values[name] = value

    def _save(self) -> None:
        payload = {
            "version": 1,
            "backend": self.backend,
            "secrets": {name: protect(self._values[name]) for name in SECRET_NAMES if self._values.get(name)},
        }
        tmp = self.path.with_suffix(".enc.tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        os.replace(tmp, self.path)
        try:
            os.chmod(self.path, 0o600)
        except OSError:
            pass

    def get(self, name: str) -> str:
        with self._lock:
            return self._values.get(name, "")

    def set(self, name: str, value: str) -> None:
        if name not in SECRET_NAMES:
            raise KeyError(name)
        with self._lock:
            if value:
                self._values[name] = value
            else:
                self._values.pop(name, None)
            self._save()

    def set_many(self, values: dict[str, str]) -> None:
        with self._lock:
            changed = False
            for name, value in values.items():
                if name not in SECRET_NAMES:
                    continue
                if value:
                    self._values[name] = value
                else:
                    self._values.pop(name, None)
                changed = True
            if changed:
                self._save()

    def has(self, name: str) -> bool:
        with self._lock:
            return bool(self._values.get(name))

    def snapshot(self) -> dict[str, str]:
        with self._lock:
            return {name: self._values.get(name, "") for name in SECRET_NAMES}
