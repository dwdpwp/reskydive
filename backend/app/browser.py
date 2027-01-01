"""Isolated, headless Chromium-family browser sandbox for Reskydive Brain.

The sandbox launches its *own* browser process with a throw-away profile under
``<data_dir>/browser/<session-id>/`` and drives it over the Chrome DevTools
Protocol (CDP) on loopback.  It never touches the user's normal browser profile
and never reuses a profile between launches.

Public surface (consumed by the ``browser`` agent tool and the Guard)::

    sandbox = BrowserSandbox(data_dir)          # base data dir, not a nested one
    text = await sandbox.execute({"action": "open", "url": "https://example.com"})
    await sandbox.close()                       # idempotent; may be re-opened later

Actions accepted by :meth:`BrowserSandbox.execute`:
``open`` (url), ``snapshot``, ``click`` (selector), ``type`` (selector, text),
``press`` (key), ``screenshot`` (optional path), ``wait`` (ms), ``close``.

Isolation/security properties:
- dedicated browser process, ``--headless=new`` (fallback ``--headless``),
  ``--remote-debugging-port=0`` bound to 127.0.0.1, fresh ``--user-data-dir``;
- user-data dir and screenshots live under the sandbox session directory, the
  profile is removed on close/relaunch (best effort on Windows file locks);
- ``open`` only accepts absolute ``http``/``https`` URLs (no userinfo, no
  whitespace/backslash tricks, bounded length); every other scheme is rejected;
- downloads are denied via CDP (``Browser.setDownloadBehavior`` = ``deny``);
- all page JavaScript is constructed in this module; selectors are embedded as
  JSON-encoded strings and typed text travels through ``Input.insertText``, so
  untrusted arguments are never evaluated as code.

Renderer-sandbox note: some hosts run the backend inside a restricted process
job where Chromium's own renderer sandbox cannot start (pages would never
respond to CDP).  ``_launch`` therefore probes page responsiveness after each
launch and, when the host blocks the renderer sandbox, relaunches the isolated
browser with ``--no-sandbox`` (still a separate process, separate profile,
loopback-only CDP, http/https-only navigation and denied downloads).

Known limitations: popups/new tabs are not followed (the original tab stays the
target), iframes are not searched, and browser crashes surface as
:class:`BrowserError` (the next command relaunches a fresh, isolated browser).
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import contextlib
import json
import logging
import math
import os
import secrets
import shutil
import signal
import subprocess
import sys
import time
import urllib.parse
import uuid
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from websockets.asyncio.client import connect as _ws_connect

log = logging.getLogger("reskydive.browser")

#: Environment variable that can point at a Chromium-family executable.
BROWSER_ENV_VAR = "RESKYDIVE_BROWSER_PATH"

MAX_URL_LENGTH = 2048
MAX_TEXT_CHARS = 8000
MAX_INTERACTIVE_ELEMENTS = 40
MAX_SELECTOR_LENGTH = 1000
MAX_TYPE_TEXT = 10000
MAX_WAIT_MS = 10000
MAX_CDP_MESSAGE_BYTES = 64 * 1024 * 1024

#: Seconds to wait for ``DevToolsActivePort`` after spawning the browser.
DEVTOOLS_PORT_TIMEOUT_S = 10.0
DEVTOOLS_PORT_POLL_S = 0.05
#: Grace period for a browser to exit before force kill (no graceful close).
_PROCESS_EXIT_GRACE_S = 1.5
#: Wait after ``Browser.close`` for the browser to exit by itself before force kill.
_PROCESS_GRACEFUL_EXIT_WAIT_S = 3.0
#: Wait after force-killing the process tree before retrying TerminateProcess.
_PROCESS_KILL_WAIT_S = 6.0
#: Background reaping limit for a browser process that outlives :meth:`close`.
_PROCESS_REAP_TIMEOUT_S = 120.0
#: Seconds allowed for the renderer responsiveness probe at launch.
_RENDERER_PROBE_TIMEOUT_S = 3.0

PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"

ACTIONS = ("open", "snapshot", "click", "type", "press", "screenshot", "wait", "close")

_BASE_BROWSER_FLAGS: tuple[str, ...] = (
    "--no-first-run",
    "--no-default-browser-check",
    "--disable-extensions",
    "--disable-sync",
    "--disable-background-networking",
    "--disable-component-update",
    "--disable-default-apps",
    "--disable-features=Translate,MediaRouter,OptimizationHints",
    "--disable-file-system",
    "--disable-client-side-phishing-detection",
    "--disable-component-extensions-with-background-pages",
    "--disable-domain-reliability",
    "--disable-breakpad",
    "--disable-crash-reporter",
    "--disable-infobars",
    "--disable-notifications",
    "--deny-permission-prompts",
    "--metrics-recording-only",
    "--no-pings",
    "--no-service-autorun",
    "--password-store=basic",
    "--use-mock-keychain",
    "--disable-search-engine-choice-screen",
    "--disable-prompt-on-repost",
    "--disable-hang-monitor",
    "--disable-renderer-backgrounding",
    "--disable-backgrounding-occluded-windows",
    "--disable-ipc-flooding-protection",
    "--disable-dev-shm-usage",
    "--disable-gpu",
    "--mute-audio",
    "--force-color-profile=srgb",
    "--window-size=1280,800",
)

#: All flags (minus remote debugging/profile args) passed to the browser.
BASE_BROWSER_FLAGS: tuple[str, ...] = _BASE_BROWSER_FLAGS


class BrowserError(RuntimeError):
    """Raised for invalid browser arguments, navigation or browser failures."""


class _RendererUnavailable(BrowserError):
    """Internal: the page renderer did not respond after a launch attempt."""


# ---------------------------------------------------------------------------
# Argument validation / pure helpers
# ---------------------------------------------------------------------------


def validate_url(url: Any) -> str:
    """Validate a tool-supplied URL and return it stripped, else raise BrowserError."""
    if not isinstance(url, str):
        raise BrowserError("'url' must be a string.")
    raw = url.strip()
    if not raw:
        raise BrowserError("'url' must not be empty.")
    if len(raw) > MAX_URL_LENGTH:
        raise BrowserError(f"'url' is too long ({len(raw)} characters; maximum is {MAX_URL_LENGTH}).")
    if any(ch.isspace() for ch in raw) or any(ch in raw for ch in ("\x00", "\x01", "\x7f")):
        raise BrowserError("'url' must not contain whitespace or control characters.")
    if "\\" in raw:
        raise BrowserError("'url' must not contain backslashes.")
    try:
        parts = urllib.parse.urlsplit(raw)
    except ValueError as exc:
        raise BrowserError(f"Invalid URL: {exc}") from None
    scheme = parts.scheme.lower()
    if scheme not in ("http", "https"):
        shown = scheme or "(none)"
        raise BrowserError(f"Unsupported URL scheme {shown!r}; only http and https URLs may be opened.")
    if parts.username is not None or parts.password is not None or "@" in parts.netloc:
        raise BrowserError("URLs with embedded credentials (userinfo) are not allowed.")
    if not parts.hostname:
        raise BrowserError("URL must include a host.")
    try:
        port = parts.port
    except ValueError:
        raise BrowserError("URL contains an invalid port.") from None
    if port is not None and not 1 <= port <= 65535:
        raise BrowserError("URL port is out of range.")
    return raw


def validate_selector(selector: Any) -> str:
    """Validate a CSS selector tool argument."""
    if not isinstance(selector, str):
        raise BrowserError("'selector' must be a string.")
    value = selector.strip()
    if not value:
        raise BrowserError("'selector' must not be empty.")
    if len(value) > MAX_SELECTOR_LENGTH:
        raise BrowserError(f"'selector' is too long ({len(value)} characters; maximum is {MAX_SELECTOR_LENGTH}).")
    if "\x00" in value:
        raise BrowserError("'selector' must not contain NUL characters.")
    return value


def validate_typed_text(text: Any) -> str:
    """Validate text passed to ``type_text``."""
    if not isinstance(text, str):
        raise BrowserError("'text' must be a string.")
    if not text:
        raise BrowserError("'text' must not be empty.")
    if len(text) > MAX_TYPE_TEXT:
        raise BrowserError(f"'text' is too long ({len(text)} characters; maximum is {MAX_TYPE_TEXT}).")
    if "\x00" in text:
        raise BrowserError("'text' must not contain NUL characters.")
    return text


def coerce_wait_ms(ms: Any) -> tuple[int, bool]:
    """Return ``(capped_ms, was_clamped)`` for a wait argument, raising on bad input."""
    if isinstance(ms, bool) or not isinstance(ms, int):
        raise BrowserError("'ms' must be an integer number of milliseconds.")
    if ms < 0:
        raise BrowserError("'ms' must not be negative.")
    return (MAX_WAIT_MS if ms > MAX_WAIT_MS else ms), ms > MAX_WAIT_MS


def truncate_text(text: str, limit: int = MAX_TEXT_CHARS) -> tuple[str, bool]:
    """Return ``(shown_text, was_truncated)`` so that ``len(shown_text) <= limit``."""
    if limit <= 0:
        return "", bool(text)
    if len(text) <= limit:
        return text, False
    return text[:limit], True


def _one_line(value: Any, limit: int = 2000) -> str:
    return " ".join(str(value if value is not None else "").split())[:limit]


def format_snapshot(
    data: Mapping[str, Any],
    *,
    max_text: int = MAX_TEXT_CHARS,
    max_elements: int = MAX_INTERACTIVE_ELEMENTS,
) -> str:
    """Format the structured page snapshot returned by the snapshot script."""
    title = _one_line(data.get("title"), 300) or "(untitled)"
    url = _one_line(data.get("url"), MAX_URL_LENGTH) or "(unknown)"
    lines = [f"Title: {title}", f"URL: {url}"]

    elements_out: list[str] = []
    raw_elements = data.get("interactive")
    if isinstance(raw_elements, list):
        for item in raw_elements:
            if not isinstance(item, Mapping):
                continue
            selector = _one_line(item.get("selector"), 300)
            descriptor = _one_line(item.get("descriptor"), 400)
            if not selector and not descriptor:
                continue
            elements_out.append(f"- {selector} | {descriptor}".rstrip(" |"))
    total = len(elements_out)
    if total > max_elements:
        elements_out = elements_out[:max_elements] + [
            f"... and {total - max_elements} more interactive elements (truncated)"
        ]
    if elements_out:
        lines.append(f"Interactive elements ({min(total, max_elements)}):")
        lines.extend(elements_out)
    else:
        lines.append("Interactive elements: none")

    text = data.get("text")
    text = text if isinstance(text, str) else ""
    if text.strip():
        shown, cut = truncate_text(text, max_text)
        lines.append("Visible text:")
        lines.append(shown + ("\n...[truncated]" if cut else ""))
    else:
        lines.append("Visible text: (none)")
    return "\n".join(lines)


def decode_screenshot_data(data: Any) -> bytes:
    """Decode CDP base64 screenshot data and verify it is a PNG."""
    if not isinstance(data, str) or not data:
        raise BrowserError("The browser did not return screenshot data.")
    try:
        raw = base64.b64decode(data, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise BrowserError(f"The browser returned invalid screenshot data: {exc}") from None
    if not raw.startswith(PNG_SIGNATURE):
        raise BrowserError("The browser returned screenshot data that is not a PNG image.")
    return raw


def parse_devtools_active_port(text: str) -> tuple[int, str] | None:
    """Parse Chrome's ``DevToolsActivePort`` file content.

    Returns ``(port, ws_path)`` for a plausible file, or ``None`` while the file
    is empty/partial/invalid (callers keep polling).
    """
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if len(lines) < 2:
        return None
    try:
        port = int(lines[0])
    except ValueError:
        return None
    if not 1 <= port <= 65535:
        return None
    ws_path = lines[1]
    if not ws_path.startswith("/") or len(ws_path) > 512 or any(ch.isspace() for ch in ws_path):
        return None
    return port, ws_path


def browser_user_profile_markers(env: Mapping[str, str] | None = None) -> tuple[str, ...]:
    """Return well-known normal-user profile directory markers to avoid.

    Only used by tests/documentation: the sandbox never references these paths
    (it always passes its own ``--user-data-dir``), we just expose the list so
    tests can assert launch commands do not embed them.
    """
    env = os.environ if env is None else env
    markers: list[str] = []
    for key in ("LOCALAPPDATA", "APPDATA", "HOME", "USERPROFILE"):
        value = env.get(key)
        if value:
            markers.extend(
                [
                    str(Path(value) / "Google" / "Chrome"),
                    str(Path(value) / "Microsoft" / "Edge"),
                    str(Path(value) / "Chromium"),
                ]
            )
    return tuple(markers)


def resolve_screenshot_path(session_dir: str | Path, path: str | None, seq: int) -> Path:
    """Resolve a screenshot destination, confined to the sandbox session dir."""
    base = Path(session_dir).resolve()
    if path is None:
        return base / f"shot-{seq}.png"
    if not isinstance(path, str):
        raise BrowserError("'path' must be a string or null.")
    raw = path.strip()
    if not raw:
        raise BrowserError("'path' must not be empty.")
    if "\x00" in raw:
        raise BrowserError("'path' must not contain NUL characters.")
    if raw.startswith(("/", "\\", "~")) or Path(raw).is_absolute() or (len(raw) > 1 and raw[1] == ":"):
        raise BrowserError("Screenshot 'path' must be relative to the browser sandbox directory.")
    candidate = (base / raw).resolve()
    try:
        relative = candidate.relative_to(base)
    except ValueError:
        raise BrowserError("Screenshot 'path' must stay inside the browser sandbox directory.") from None
    if not relative.parts or relative == Path("."):
        raise BrowserError("Screenshot 'path' must name a file inside the browser sandbox directory.")
    first = relative.parts[0]
    if first.startswith("profile") or first.startswith("browser-") or first == "browser.log":
        raise BrowserError("Screenshot 'path' may not point into the browser profile or log files.")
    if candidate.suffix.lower() != ".png":
        raise BrowserError("Screenshot 'path' must end with '.png'.")
    return candidate


# ---------------------------------------------------------------------------
# Executable resolution
# ---------------------------------------------------------------------------

_LINUX_BROWSER_NAMES: tuple[str, ...] = (
    "google-chrome",
    "google-chrome-stable",
    "chromium",
    "chromium-browser",
    "microsoft-edge",
    "microsoft-edge-stable",
    "chrome",
)

_LINUX_BROWSER_PATHS: tuple[str, ...] = (
    "/usr/bin/google-chrome",
    "/usr/bin/google-chrome-stable",
    "/usr/bin/chromium",
    "/usr/bin/chromium-browser",
    "/usr/bin/microsoft-edge",
    "/usr/bin/microsoft-edge-stable",
    "/snap/bin/chromium",
    "/opt/google/chrome/chrome",
)


def _env_lookup(env: Mapping[str, str], key: str) -> str | None:
    value = env.get(key)
    if value is None:
        value = env.get(key.upper())
    return value


def _windows_browser_candidates(env: Mapping[str, str]) -> list[Path]:
    program_files = _env_lookup(env, "PROGRAMFILES")
    program_files_x86 = _env_lookup(env, "PROGRAMFILES(X86)")
    local_app_data = _env_lookup(env, "LOCALAPPDATA")
    entries: list[tuple[str | None, tuple[str, ...]]] = [
        (program_files_x86, ("Microsoft", "Edge", "Application", "msedge.exe")),
        (program_files, ("Microsoft", "Edge", "Application", "msedge.exe")),
        (local_app_data, ("Microsoft", "Edge", "Application", "msedge.exe")),
        (program_files, ("Google", "Chrome", "Application", "chrome.exe")),
        (program_files_x86, ("Google", "Chrome", "Application", "chrome.exe")),
        (local_app_data, ("Google", "Chrome", "Application", "chrome.exe")),
        (program_files, ("Chromium", "Application", "chrome.exe")),
        (local_app_data, ("Chromium", "Application", "chrome.exe")),
    ]
    candidates: list[Path] = []
    for root, parts in entries:
        if not root or not root.strip():
            continue
        # Keep Windows separators even when these candidates are resolved on a
        # non-Windows test host (the resolver is cross-platform unit-testable).
        root_text = str(root).rstrip("\\/")
        candidates.append(Path(root_text + "\\" + "\\".join(parts)))
    return candidates


def _macos_browser_candidates(env: Mapping[str, str]) -> list[Path]:
    apps = [
        ("Google Chrome.app", "Google Chrome"),
        ("Chromium.app", "Chromium"),
        ("Microsoft Edge.app", "Microsoft Edge"),
    ]
    roots: list[Path] = [Path("/Applications")]
    home = _env_lookup(env, "HOME")
    if home and home.strip():
        roots.append(Path(home, "Applications"))
    candidates: list[Path] = []
    for root in roots:
        for bundle, binary in apps:
            candidates.append(root / bundle / "Contents" / "MacOS" / binary)
    return candidates


def _linux_browser_candidates(
    which_fn: Callable[[str], str | None],
    exists_fn: Callable[[Path], bool],
) -> list[Path]:
    candidates: list[Path] = []
    for name in _LINUX_BROWSER_NAMES:
        found = which_fn(name)
        if found:
            candidates.append(Path(found))
    for raw in _LINUX_BROWSER_PATHS:
        candidate = Path(raw)
        if exists_fn(candidate) or candidate not in candidates:
            candidates.append(candidate)
    return candidates


def _default_exists(path: Path) -> bool:
    try:
        return path.is_file()
    except OSError:
        return False


def _default_which(name: str) -> str | None:
    return shutil.which(name)


def resolve_browser_executable(
    executable: str | os.PathLike[str] | None = None,
    *,
    environ: Mapping[str, str] | None = None,
    system: str | None = None,
    which: Callable[[str], str | None] | None = None,
    exists: Callable[[Path], bool] | None = None,
) -> Path:
    """Resolve the browser executable: explicit arg -> env -> platform paths.

    Raises :class:`BrowserError` with an actionable message when nothing is
    found or when an explicitly configured path does not exist.
    """
    env = os.environ if environ is None else environ
    sysname = sys.platform if system is None else system
    which_fn = _default_which if which is None else which
    exists_fn = _default_exists if exists is None else exists

    def _from_value(value: Any, source: str) -> Path:
        text = str(value).strip()
        if len(text) >= 2 and text[0] == text[-1] and text[0] in "\"'":
            text = text[1:-1].strip()
        if not text:
            raise BrowserError(f"{source} is empty; it must point to a Chromium-family browser executable.")
        candidate = Path(text).expanduser()
        if exists_fn(candidate):
            return candidate
        if not any(sep in text for sep in ("/", "\\", ":")):
            found = which_fn(text)
            if found:
                return Path(found)
        raise BrowserError(f"{source} does not point to an existing browser executable: {text!r}")

    if executable is not None:
        raw_exe = os.fspath(executable)
        if not isinstance(raw_exe, str):
            raise BrowserError("The 'executable' option must be a string path.")
        return _from_value(raw_exe, "The 'executable' argument")

    env_value = env.get(BROWSER_ENV_VAR)
    if env_value is not None and str(env_value).strip():
        return _from_value(env_value, BROWSER_ENV_VAR)

    candidates: list[Path] = []
    if sysname.startswith("win"):
        candidates = _windows_browser_candidates(env)
    elif sysname == "darwin":
        candidates = _macos_browser_candidates(env)
    else:
        candidates = _linux_browser_candidates(which_fn, exists_fn)
    for candidate in candidates:
        if exists_fn(candidate):
            return candidate

    checked = ""
    if candidates:
        shown = ", ".join(str(c) for c in candidates[:8])
        checked = f" Checked: {shown}."
    raise BrowserError(
        "No Chromium-family browser (Microsoft Edge, Google Chrome or Chromium) was found. "
        f"Set {BROWSER_ENV_VAR} or pass executable=... to point at a browser binary.{checked}"
    )


def build_launch_command(
    executable: str | os.PathLike[str],
    profile_dir: str | os.PathLike[str],
    *,
    headless: bool = True,
    headless_flag: str = "--headless=new",
    no_sandbox: bool = False,
) -> list[str]:
    """Build the full browser command line for one isolated launch.

    The command intentionally never references the user's normal browser
    profile and never includes ``--remote-allow-origins``.  ``no_sandbox`` is
    only passed by :meth:`BrowserSandbox._launch` as a fallback for hosts where
    Chromium's renderer sandbox cannot start; the default is sandboxed.
    """
    command: list[str] = [str(executable)]
    if headless:
        command.append(headless_flag)
    command.extend(
        [
            "--remote-debugging-port=0",
            "--remote-debugging-address=127.0.0.1",
            f"--user-data-dir={profile_dir}",
            *BASE_BROWSER_FLAGS,
        ]
    )
    if no_sandbox:
        command.append("--no-sandbox")
    command.append("about:blank")
    return command


# ---------------------------------------------------------------------------
# Key mapping
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _KeyDef:
    key: str
    code: str
    vk: int
    text: str | None = None


def _named_keys() -> dict[str, _KeyDef]:
    table: dict[str, _KeyDef] = {
        "enter": _KeyDef("Enter", "Enter", 13, "\r"),
        "return": _KeyDef("Enter", "Enter", 13, "\r"),
        "tab": _KeyDef("Tab", "Tab", 9),
        "escape": _KeyDef("Escape", "Escape", 27),
        "esc": _KeyDef("Escape", "Escape", 27),
        "backspace": _KeyDef("Backspace", "Backspace", 8),
        "delete": _KeyDef("Delete", "Delete", 46),
        "del": _KeyDef("Delete", "Delete", 46),
        "insert": _KeyDef("Insert", "Insert", 45),
        "arrowup": _KeyDef("ArrowUp", "ArrowUp", 38),
        "up": _KeyDef("ArrowUp", "ArrowUp", 38),
        "arrowdown": _KeyDef("ArrowDown", "ArrowDown", 40),
        "down": _KeyDef("ArrowDown", "ArrowDown", 40),
        "arrowleft": _KeyDef("ArrowLeft", "ArrowLeft", 37),
        "left": _KeyDef("ArrowLeft", "ArrowLeft", 37),
        "arrowright": _KeyDef("ArrowRight", "ArrowRight", 39),
        "right": _KeyDef("ArrowRight", "ArrowRight", 39),
        "home": _KeyDef("Home", "Home", 36),
        "end": _KeyDef("End", "End", 35),
        "pageup": _KeyDef("PageUp", "PageUp", 33),
        "pagedown": _KeyDef("PageDown", "PageDown", 34),
        "space": _KeyDef(" ", "Space", 32, " "),
        "spacebar": _KeyDef(" ", "Space", 32, " "),
        "contextmenu": _KeyDef("ContextMenu", "ContextMenu", 93),
    }
    for index in range(1, 13):
        table[f"f{index}"] = _KeyDef(f"F{index}", f"F{index}", 111 + index)
    return table


_NAMED_KEYS = _named_keys()

#: modifier name -> (DOM key, code, virtual key code, CDP modifier bit)
_MODIFIER_KEYS: dict[str, tuple[str, str, int, int]] = {
    "control": ("Control", "ControlLeft", 17, 2),
    "ctrl": ("Control", "ControlLeft", 17, 2),
    "shift": ("Shift", "ShiftLeft", 16, 8),
    "alt": ("Alt", "AltLeft", 18, 1),
    "option": ("Alt", "AltLeft", 18, 1),
    "meta": ("Meta", "MetaLeft", 91, 4),
    "cmd": ("Meta", "MetaLeft", 91, 4),
    "command": ("Meta", "MetaLeft", 91, 4),
    "win": ("Meta", "MetaLeft", 91, 4),
    "super": ("Meta", "MetaLeft", 91, 4),
}

_SHIFT_MAP: dict[str, str] = {
    "1": "!",
    "2": "@",
    "3": "#",
    "4": "$",
    "5": "%",
    "6": "^",
    "7": "&",
    "8": "*",
    "9": "(",
    "0": ")",
    "-": "_",
    "=": "+",
    "[": "{",
    "]": "}",
    "\\": "|",
    ";": ":",
    "'": '"',
    ",": "<",
    ".": ">",
    "/": "?",
    "`": "~",
}

_SUPPORTED_KEYS_HINT = (
    "single characters, Enter, Tab, Escape, Backspace, Delete, Insert, Home, End, "
    "PageUp, PageDown, ArrowUp, ArrowDown, ArrowLeft, ArrowRight, Space, F1-F12, "
    "and combinations like Control+A or Shift+Tab"
)


def _char_main_parts(char: str, shift_mod: bool, shortcut: bool = False) -> tuple[str, str | None, int | None, bool]:
    """Return ``(char, code, vk, implicit_shift)`` for a single-character key."""
    if shift_mod:
        if "a" <= char <= "z":
            char = char.upper()
        elif char in _SHIFT_MAP:
            char = _SHIFT_MAP[char]
    elif shortcut and "A" <= char <= "Z":
        # Shortcuts such as Control+A dispatch the unshifted letter (key "a",
        # code KeyA, modifiers 2); an explicit Shift+ modifier still uppercases.
        char = char.lower()
    if char == " ":
        return char, "Space", 32, False
    if "a" <= char.lower() <= "z" and char.isascii():
        upper = char.upper()
        return char, f"Key{upper}", ord(upper), char.isupper()
    if "0" <= char <= "9":
        return char, f"Digit{char}", ord(char), False
    implicit = char in (
        "!",
        "@",
        "#",
        "$",
        "%",
        "^",
        "&",
        "*",
        "(",
        ")",
        "_",
        "+",
        "{",
        "}",
        "|",
        ":",
        '"',
        "<",
        ">",
        "?",
        "~",
    )
    return char, None, None, implicit


def build_key_events(spec: str) -> list[dict[str, Any]]:
    """Translate a human key spec (``Enter``, ``a``, ``Control+A``) to CDP key events.

    Returns the ordered ``Input.dispatchKeyEvent`` parameter dictionaries.
    Raises :class:`BrowserError` for unsupported keys/modifiers.
    """
    if not isinstance(spec, str):
        raise BrowserError("'key' must be a string.")
    if not spec:
        raise BrowserError("'key' must not be empty.")
    if len(spec) == 1:
        parts = [spec]
    elif spec.endswith("++"):
        body = spec[:-2]
        parts = (body.split("+") if body else []) + ["+"]
    else:
        parts = spec.split("+")
    if any(part == "" for part in parts):
        raise BrowserError(f"Invalid key combination {spec!r}.")

    modifier_names = parts[:-1]
    main = parts[-1]
    modifiers: list[tuple[str, str, int, int]] = []
    seen_bits: set[int] = set()
    for name in modifier_names:
        mod = _MODIFIER_KEYS.get(name.strip().lower())
        if mod is None:
            raise BrowserError(
                f"Unknown modifier {name.strip()!r} in key combination {spec!r}. "
                "Supported modifiers: Control, Shift, Alt, Meta."
            )
        if mod[3] not in seen_bits:
            seen_bits.add(mod[3])
            modifiers.append(mod)
    mod_bits = sum(mod[3] for mod in modifiers)
    shortcut = bool(mod_bits & (1 | 2 | 4))  # Alt/Control/Meta combos are shortcuts, not text

    events: list[dict[str, Any]] = []
    held_bits = 0
    for key_name, code, vk, bit in modifiers:
        held_bits |= bit
        events.append(
            {
                "type": "rawKeyDown",
                "key": key_name,
                "code": code,
                "windowsVirtualKeyCode": vk,
                "modifiers": held_bits,
            }
        )

    shift_mod = bool(mod_bits & 8)
    if len(main) == 1:
        char, code, vk, implicit_shift = _char_main_parts(main, shift_mod, shortcut)
        main_mods = mod_bits | (8 if implicit_shift else 0)
        text: str | None = None if shortcut else char
        down: dict[str, Any] = {
            "type": "keyDown" if text is not None else "rawKeyDown",
            "key": char,
            "modifiers": main_mods,
        }
        if text is not None:
            down["text"] = text
            down["unmodifiedText"] = text
        if code is not None:
            down["code"] = code
        if vk is not None:
            down["windowsVirtualKeyCode"] = vk
        up: dict[str, Any] = {"type": "keyUp", "key": char, "modifiers": main_mods}
        if code is not None:
            up["code"] = code
        if vk is not None:
            up["windowsVirtualKeyCode"] = vk
    else:
        keydef = _NAMED_KEYS.get(main.strip().lower())
        if keydef is None:
            raise BrowserError(f"Unsupported key {main.strip()!r}. Supported: {_SUPPORTED_KEYS_HINT}.")
        main_mods = mod_bits
        text = None if shortcut else keydef.text
        down = {
            "type": "keyDown" if text is not None else "rawKeyDown",
            "key": keydef.key,
            "code": keydef.code,
            "windowsVirtualKeyCode": keydef.vk,
            "modifiers": main_mods,
        }
        if text is not None:
            down["text"] = text
            down["unmodifiedText"] = text
        up = {
            "type": "keyUp",
            "key": keydef.key,
            "code": keydef.code,
            "windowsVirtualKeyCode": keydef.vk,
            "modifiers": main_mods,
        }

    events.append(down)
    events.append(up)
    remaining = mod_bits
    for key_name, code, vk, bit in reversed(modifiers):
        remaining &= ~bit
        events.append(
            {
                "type": "keyUp",
                "key": key_name,
                "code": code,
                "windowsVirtualKeyCode": vk,
                "modifiers": remaining,
            }
        )
    return events


# ---------------------------------------------------------------------------
# Page scripts (constructed here; selectors are JSON-encoded, never raw)
# ---------------------------------------------------------------------------

_SELECTOR_TOKEN = "__RESKYDIVE_SELECTOR__"

_SNAPSHOT_JS = r"""
/* reskydive:snapshot */
(() => {
  try {
    const MAX_ELEMENTS = 40;
    const MAX_CANDIDATES = 300;
    const TEXT_LIMIT = 16000;
    const cssEscape = (value) => (window.CSS && CSS.escape) ? CSS.escape(value) : String(value).replace(/[^a-zA-Z0-9_-]/g, (c) => '\\' + c);
    const compact = (value, limit) => String(value == null ? '' : value).replace(/\s+/g, ' ').trim().slice(0, limit);
    const cssPath = (el) => {
      if (el.id) {
        const idSel = '#' + cssEscape(el.id);
        try {
          if (document.querySelectorAll(idSel).length === 1) return idSel;
        } catch (e) {}
      }
      const parts = [];
      let node = el;
      while (node && node.nodeType === 1) {
        let part = node.tagName.toLowerCase();
        const parent = node.parentElement;
        if (parent) {
          let index = 1;
          let sibling = node.previousElementSibling;
          while (sibling) {
            if (sibling.tagName === node.tagName) index += 1;
            sibling = sibling.previousElementSibling;
          }
          part += ':nth-of-type(' + index + ')';
        }
        parts.unshift(part);
        if (node === document.body || node === document.documentElement) break;
        node = parent;
      }
      return parts.join(' > ');
    };
    const describe = (el) => {
      const tag = el.tagName.toLowerCase();
      let role = tag;
      if (tag === 'input') role += '[type=' + (el.getAttribute('type') || 'text').toLowerCase() + ']';
      const bits = [];
      const aria = compact(el.getAttribute('aria-label'), 80);
      if (aria) bits.push('aria-label=' + JSON.stringify(aria));
      if (tag !== 'input' && tag !== 'textarea' && tag !== 'select') {
        const label = compact(el.innerText, 80);
        if (label) bits.push('text=' + JSON.stringify(label));
      }
      if (tag === 'input' || tag === 'textarea') {
        const kind = (el.getAttribute('type') || 'text').toLowerCase();
        if (kind !== 'password' && typeof el.value === 'string' && el.value) {
          bits.push('value=' + JSON.stringify(compact(el.value, 80)));
        }
      }
      const placeholder = compact(el.getAttribute('placeholder'), 80);
      if (placeholder) bits.push('placeholder=' + JSON.stringify(placeholder));
      const name = compact(el.getAttribute('name'), 60);
      if (name) bits.push('name=' + JSON.stringify(name));
      if (tag === 'a') {
        const href = compact(el.getAttribute('href'), 120);
        if (href) bits.push('href=' + JSON.stringify(href));
      }
      return role + (bits.length ? ' ' + bits.join(' ') : '');
    };
    const visible = (el) => {
      const style = window.getComputedStyle(el);
      if (!style || style.display === 'none' || style.visibility === 'hidden') return false;
      const rect = el.getBoundingClientRect();
      return rect.width > 0 && rect.height > 0;
    };
    const query = 'a[href], button, input:not([type=hidden]), select, textarea, [role=button], [role=link], [role=textbox], [role=checkbox], [role=radio], [role=combobox], [role=tab], [role=menuitem], [contenteditable=""], [contenteditable="true"], [onclick], [tabindex]:not([tabindex="-1"])';
    const interactive = [];
    const candidates = document.querySelectorAll(query);
    const examined = Math.min(candidates.length, MAX_CANDIDATES);
    for (let i = 0; i < examined && interactive.length < MAX_ELEMENTS; i += 1) {
      const el = candidates[i];
      if (!visible(el)) continue;
      interactive.push({selector: cssPath(el), descriptor: describe(el)});
    }
    const body = document.body || document.documentElement;
    let text = body ? (body.innerText || '') : '';
    text = text.replace(/[ \t]+\n/g, '\n').replace(/\n{3,}/g, '\n\n').trim();
    if (text.length > TEXT_LIMIT) text = text.slice(0, TEXT_LIMIT);
    return JSON.stringify({
      title: compact(document.title, 300),
      url: String(location.href || '').slice(0, 2048),
      text: text,
      interactive: interactive,
    });
  } catch (e) {
    return JSON.stringify({error: String((e && e.message) || e)});
  }
})()
"""

_CLICK_JS = r"""
/* reskydive:click */
(() => {
  try {
    const el = document.querySelector(__RESKYDIVE_SELECTOR__);
    if (!el) return JSON.stringify({ok: false, error: 'Element not found.'});
    try {
      el.scrollIntoView({block: 'center', inline: 'center', behavior: 'instant'});
    } catch (e) {
      el.scrollIntoView({block: 'center', inline: 'center'});
    }
    const rect = el.getBoundingClientRect();
    if (rect.width <= 0 || rect.height <= 0) return JSON.stringify({ok: false, error: 'Element is not visible.'});
    const x = rect.left + rect.width / 2;
    const y = rect.top + rect.height / 2;
    if (x < 0 || y < 0 || x >= window.innerWidth || y >= window.innerHeight) {
      return JSON.stringify({ok: false, error: 'Element is outside the viewport.'});
    }
    const hit = document.elementFromPoint(x, y);
    if (!hit || !(hit === el || el.contains(hit))) {
      const tag = hit ? hit.tagName.toLowerCase() : 'nothing';
      return JSON.stringify({ok: false, error: 'Element is covered by <' + tag + '> at its center.'});
    }
    return JSON.stringify({ok: true, x: x, y: y});
  } catch (e) {
    return JSON.stringify({ok: false, error: String((e && e.message) || e)});
  }
})()
"""

_TYPE_JS = r"""
/* reskydive:type */
(() => {
  try {
    const el = document.querySelector(__RESKYDIVE_SELECTOR__);
    if (!el) return JSON.stringify({ok: false, error: 'Element not found.'});
    const tag = el.tagName.toLowerCase();
    const kind = (el.getAttribute('type') || 'text').toLowerCase();
    const textInput = tag === 'input' && ['text', 'search', 'url', 'tel', 'email', 'password', 'number'].indexOf(kind) >= 0;
    const editable = textInput || tag === 'textarea' || el.isContentEditable === true;
    if (!editable) return JSON.stringify({ok: false, error: 'Element is not a text field (' + tag + ').'});
    if (el.disabled === true || el.readOnly === true) {
      return JSON.stringify({ok: false, error: 'Element is disabled or read-only.'});
    }
    if (typeof el.focus === 'function') el.focus();
    if (document.activeElement !== el) return JSON.stringify({ok: false, error: 'Element is not focusable.'});
    if (tag === 'input' || tag === 'textarea') {
      const length = (el.value || '').length;
      if (typeof el.setSelectionRange === 'function') {
        try { el.setSelectionRange(length, length); } catch (e) {}
      }
    } else if (el.isContentEditable === true) {
      const range = document.createRange();
      range.selectNodeContents(el);
      range.collapse(false);
      const sel = window.getSelection();
      if (sel) {
        sel.removeAllRanges();
        sel.addRange(range);
      }
    }
    return JSON.stringify({ok: true});
  } catch (e) {
    return JSON.stringify({ok: false, error: String((e && e.message) || e)});
  }
})()
"""

_NAV_MARKER_JS = "/* reskydive:nav-marker */ (() => { try { window.__reskydiveNavToken = __RESKYDIVE_TOKEN__; } catch (e) {} return true; })()"

_NAV_POLL_JS = (
    "/* reskydive:navigate-poll */ (() => { try { return {ready: document.readyState, "
    "token: window.__reskydiveNavToken || null, url: String(location.href || '')}; } "
    "catch (e) { return {ready: 'loading', token: null, url: ''}; } })()"
)


def click_expression(selector: str) -> str:
    """Build the click-probe JS for a selector (embedded as a JSON string)."""
    return _CLICK_JS.replace(_SELECTOR_TOKEN, json.dumps(selector))


def type_expression(selector: str) -> str:
    """Build the focus-probe JS for a selector (embedded as a JSON string)."""
    return _TYPE_JS.replace(_SELECTOR_TOKEN, json.dumps(selector))


def nav_marker_expression(token: str) -> str:
    """Build the JS that tags the *old* document before a navigation."""
    return _NAV_MARKER_JS.replace("__RESKYDIVE_TOKEN__", json.dumps(token))


def nav_poll_expression() -> str:
    """Build the JS that reports readyState and the navigation token."""
    return _NAV_POLL_JS


# ---------------------------------------------------------------------------
# CDP connection
# ---------------------------------------------------------------------------

CDPEventHandler = Callable[[str, dict[str, Any], str | None], None]


def _consume_future_exception(future: asyncio.Future[Any]) -> None:
    """Mark a future's exception as retrieved to avoid GC warning noise."""
    if not future.cancelled():
        future.exception()


class CDPConnection:
    """Minimal CDP client over one WebSocket (flattened sessions, id routing)."""

    def __init__(self, ws: Any, *, timeout_s: float = 20.0, on_event: CDPEventHandler | None = None) -> None:
        self._ws = ws
        self._timeout_s = float(timeout_s)
        self._on_event = on_event
        self._next_id = 0
        self._pending: dict[int, tuple[asyncio.Future[dict[str, Any]], str]] = {}
        self._reader_task: asyncio.Task[None] | None = None
        self._closed = False

    @property
    def closed(self) -> bool:
        return self._closed

    @classmethod
    async def connect(
        cls,
        ws_url: str,
        *,
        timeout_s: float = 20.0,
        on_event: CDPEventHandler | None = None,
    ) -> CDPConnection:
        try:
            ws = await _ws_connect(
                ws_url,
                open_timeout=timeout_s,
                close_timeout=1.0,
                max_size=MAX_CDP_MESSAGE_BYTES,
                ping_interval=None,
            )
        except Exception as exc:
            raise BrowserError(f"Could not connect to the browser DevTools socket: {exc}") from None
        conn = cls(ws, timeout_s=timeout_s, on_event=on_event)
        conn._start_reader()
        return conn

    def _start_reader(self) -> None:
        self._reader_task = asyncio.create_task(self._reader_loop(), name="reskydive-cdp-reader")

    async def _reader_loop(self) -> None:
        try:
            async for raw in self._ws:
                self._handle_raw(raw)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # pragma: no cover - depends on socket failure timing
            log.debug("CDP reader stopped with error: %s", exc)
        finally:
            self._closed = True
            self._fail_pending(BrowserError("Browser connection was lost."))

    def _handle_raw(self, raw: Any) -> None:
        if isinstance(raw, (bytes, bytearray)):
            try:
                text = raw.decode("utf-8")
            except UnicodeDecodeError:
                log.debug("Ignoring non-UTF-8 CDP frame")
                return
        else:
            text = raw
        if not isinstance(text, str):
            return
        try:
            message = json.loads(text)
        except (TypeError, ValueError):
            log.debug("Ignoring non-JSON CDP frame")
            return
        if not isinstance(message, dict):
            return
        msg_id = message.get("id")
        if msg_id is not None:
            if not isinstance(msg_id, int):
                return
            entry = self._pending.pop(msg_id, None)
            if entry is None:
                return
            future, method = entry
            if future.done():
                return
            error = message.get("error")
            if isinstance(error, dict):
                code = error.get("code")
                detail = str(error.get("message") or "unknown error")[:300]
                suffix = f" (code {code})" if code is not None else ""
                future.set_exception(BrowserError(f"CDP command {method} failed: {detail}{suffix}"))
            else:
                result = message.get("result")
                future.set_result(result if isinstance(result, dict) else {})
            return
        method = message.get("method")
        if isinstance(method, str) and self._on_event is not None:
            params = message.get("params")
            session_id = message.get("sessionId")
            try:
                self._on_event(
                    method,
                    params if isinstance(params, dict) else {},
                    session_id if isinstance(session_id, str) else None,
                )
            except Exception:
                log.exception("CDP event handler failed for %s", method)

    def _fail_pending(self, error: BrowserError) -> None:
        pending, self._pending = self._pending, {}
        for future, _method in pending.values():
            if not future.done():
                future.set_exception(error)

    def _abort(self, reason: str) -> None:
        self._closed = True
        self._fail_pending(BrowserError(reason))

    async def send(
        self,
        method: str,
        params: Mapping[str, Any] | None = None,
        *,
        session_id: str | None = None,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        """Send one CDP command and await its response (bounded by a timeout)."""
        if self._closed:
            raise BrowserError("Browser is not connected.")
        loop = asyncio.get_running_loop()
        self._next_id += 1
        msg_id = self._next_id
        payload: dict[str, Any] = {"id": msg_id, "method": method}
        if params:
            payload["params"] = dict(params)
        if session_id:
            payload["sessionId"] = session_id
        future: asyncio.Future[dict[str, Any]] = loop.create_future()
        future.add_done_callback(_consume_future_exception)
        self._pending[msg_id] = (future, method)
        try:
            await self._ws.send(json.dumps(payload, ensure_ascii=False))
        except Exception as exc:
            self._pending.pop(msg_id, None)
            self._abort(f"Browser connection was lost while sending {method}: {exc}")
            raise BrowserError(f"Failed to send CDP command {method}: {exc}") from None
        limit = self._timeout_s if timeout is None else float(timeout)
        try:
            return await asyncio.wait_for(future, timeout=limit)
        except asyncio.TimeoutError:
            self._pending.pop(msg_id, None)
            raise BrowserError(f"Browser command {method} timed out after {limit:g}s.") from None

    async def close(self) -> None:
        """Close the WebSocket and release the reader task (idempotent)."""
        if self._closed and self._reader_task is None:
            return
        self._closed = True
        self._fail_pending(BrowserError("Browser connection was closed."))
        reader, self._reader_task = self._reader_task, None
        if reader is not None and not reader.done():
            reader.cancel()
        with contextlib.suppress(Exception):
            await asyncio.wait_for(self._ws.close(), timeout=2.0)
        if reader is not None:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(asyncio.gather(reader, return_exceptions=True), timeout=2.0)


# ---------------------------------------------------------------------------
# Process helpers
# ---------------------------------------------------------------------------


def _taskkill_executable() -> str:
    """Locate ``taskkill.exe`` even when System32 is missing from PATH."""
    system_root = os.environ.get("SystemRoot") or os.environ.get("WINDIR")
    if system_root:
        candidate = Path(system_root) / "System32" / "taskkill.exe"
        try:
            if candidate.is_file():
                return str(candidate)
        except OSError:
            pass
    return shutil.which("taskkill") or "taskkill"


def _build_taskkill_command(pid: int) -> list[str]:
    return [_taskkill_executable(), "/T", "/F", "/PID", str(pid)]


async def _run_kill_command(command: list[str]) -> bool:
    try:
        killer = await asyncio.create_subprocess_exec(
            *command,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
    except OSError:
        return False
    try:
        return_code = await asyncio.wait_for(killer.wait(), timeout=5.0)
    except asyncio.TimeoutError:
        with contextlib.suppress(ProcessLookupError):
            killer.kill()
        with contextlib.suppress(Exception):
            await killer.wait()
        return False
    return return_code == 0


async def _force_kill_process_tree(proc: Any) -> None:
    """Force-kill the browser process and its descendants."""
    if os.name == "nt":
        if not await _run_kill_command(_build_taskkill_command(int(proc.pid))):
            with contextlib.suppress(ProcessLookupError):
                proc.kill()
        return
    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        with contextlib.suppress(ProcessLookupError):
            proc.kill()


async def _terminate_process(proc: Any, *, graceful: bool = False) -> None:
    """Wait for a graceful exit, then force-kill the process tree.

    ``graceful`` means ``Browser.close`` was delivered, so give Chromium time
    to shut its child processes down by itself; a forced kill in the middle of
    shutdown can leave children holding profile files on Windows.  If the
    process still has not fully exited, it is force-killed and reaped with
    bounded waits.
    """
    if proc is None:
        return
    if proc.returncode is None and graceful:
        with contextlib.suppress(asyncio.TimeoutError):
            await asyncio.wait_for(proc.wait(), timeout=_PROCESS_GRACEFUL_EXIT_WAIT_S)
    if proc.returncode is None:
        with contextlib.suppress(asyncio.TimeoutError):
            await asyncio.wait_for(proc.wait(), timeout=_PROCESS_EXIT_GRACE_S)
    if proc.returncode is None:
        with contextlib.suppress(Exception):
            await _force_kill_process_tree(proc)
        try:
            await asyncio.wait_for(proc.wait(), timeout=_PROCESS_KILL_WAIT_S)
        except asyncio.TimeoutError:
            with contextlib.suppress(ProcessLookupError):
                proc.kill()
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(proc.wait(), timeout=2.0)
            if proc.returncode is None:
                log.debug("Browser process %s has not exited yet after kill", getattr(proc, "pid", "?"))


def _remove_tree(path: Path) -> bool:
    """Best-effort rmtree with retries for Windows file-handle release races."""
    for _ in range(20):
        if not path.exists():
            return True
        try:
            shutil.rmtree(path)
            return True
        except OSError:
            time.sleep(0.15)
    shutil.rmtree(path, ignore_errors=True)
    return not path.exists()


#: Filesystem paths still held by a browser that is exiting in the background.
_LEFTOVER_CLEANUP: set[asyncio.Task[None]] = set()


async def _cleanup_leftover_tree(path: Path, *, timeout_s: float = 60.0) -> None:
    """Retry removing a profile dir while the exiting browser releases its locks."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_s
    while True:
        if await asyncio.to_thread(_remove_tree_quietly, path):
            return
        if loop.time() >= deadline:
            log.warning("Could not remove leftover browser profile directory %s", path)
            return
        await asyncio.sleep(0.5)


def _remove_tree_quietly(path: Path) -> bool:
    if not path.exists():
        return True
    try:
        shutil.rmtree(path)
    except OSError:
        return False
    return not path.exists()


async def _reap_process_quietly(proc: Any, *, timeout_s: float = _PROCESS_REAP_TIMEOUT_S) -> None:
    """Wait (in the background) for a browser process that outlived close()."""
    if proc is None or proc.returncode is not None:
        return
    try:
        await asyncio.wait_for(proc.wait(), timeout=timeout_s)
    except asyncio.TimeoutError:
        log.debug("Browser process %s is still running in the background", getattr(proc, "pid", "?"))
    except Exception:
        pass


def _schedule_background_task(coro: Any) -> None:
    """Run ``coro`` detached; skip when no event loop is running."""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        coro.close()
        return
    task = loop.create_task(coro)
    _LEFTOVER_CLEANUP.add(task)

    def _done(finished: asyncio.Task[None]) -> None:
        _LEFTOVER_CLEANUP.discard(finished)
        with contextlib.suppress(asyncio.CancelledError, Exception):
            finished.exception()

    task.add_done_callback(_done)


def _schedule_leftover_cleanup(path: Path) -> None:
    """Remove ``path`` in the background once the browser process lets go of it."""
    _schedule_background_task(_cleanup_leftover_tree(path))


def _schedule_process_reap(proc: Any) -> None:
    """Reap a browser process that is still exiting after close() returned."""
    _schedule_background_task(_reap_process_quietly(proc))


def _harden_dir(path: Path) -> None:
    if os.name == "nt":
        return
    with contextlib.suppress(OSError):
        os.chmod(path, 0o700)


async def _spawn_process(command: list[str], log_path: Path, cwd: Path) -> asyncio.subprocess.Process:
    """Spawn the browser detached from the backend console/process group."""
    log_file = open(log_path, "ab")
    try:
        kwargs: dict[str, Any] = {
            "stdin": asyncio.subprocess.DEVNULL,
            "stdout": asyncio.subprocess.DEVNULL,
            "stderr": log_file,
            "cwd": str(cwd),
        }
        if os.name == "nt":
            creationflags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            if creationflags:
                kwargs["creationflags"] = creationflags
        else:
            kwargs["start_new_session"] = True
        return await asyncio.create_subprocess_exec(*command, **kwargs)
    finally:
        log_file.close()


def _read_devtools_active_port(path: Path) -> tuple[int, str] | None:
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    return parse_devtools_active_port(text)


# ---------------------------------------------------------------------------
# Sandbox
# ---------------------------------------------------------------------------


class BrowserSandbox:
    """One isolated browser sandbox (unique session dir, fresh profile per launch).

    ``data_dir`` is the *base* directory (typically the backend data dir):
    sessions live in ``<data_dir>/browser/<session-id>/`` with screenshots in
    the session dir and throw-away browser profiles in ``profile-<n>/``.

    Constructing the sandbox does not launch a browser and does not resolve the
    executable; both happen lazily on the first browser action.  A missing
    browser therefore only surfaces as :class:`BrowserError` from that action
    (so constructing it never breaks backend startup).
    """

    def __init__(
        self,
        data_dir: str | Path,
        *,
        executable: str | None = None,
        headless: bool = True,
        timeout_s: float = 20.0,
    ) -> None:
        if data_dir is None or (isinstance(data_dir, str) and not data_dir.strip()):
            raise ValueError("data_dir must be a non-empty path.")
        if executable is not None and not isinstance(executable, (str, os.PathLike)):
            raise ValueError("executable must be a path string or None.")
        if (
            isinstance(timeout_s, bool)
            or not isinstance(timeout_s, (int, float))
            or not math.isfinite(float(timeout_s))
            or float(timeout_s) <= 0
        ):
            raise ValueError("timeout_s must be a positive number of seconds.")
        self.data_dir = Path(data_dir).expanduser().resolve()
        self._executable_arg = os.fspath(executable) if executable is not None else None
        self.headless = bool(headless)
        self.timeout_s = float(timeout_s)

        base = self.data_dir / "browser"
        session_dir: Path | None = None
        for _ in range(8):
            candidate = base / uuid.uuid4().hex[:16]
            if not candidate.exists():
                session_dir = candidate
                break
        if session_dir is None:  # pragma: no cover - astronomically unlikely
            raise BrowserError("Could not allocate a unique browser session directory.")
        self.session_dir = session_dir

        self._state_lock: tuple[asyncio.AbstractEventLoop, asyncio.Lock] | None = None
        self._executable: Path | None = None
        self._process: Any = None
        self._conn: CDPConnection | None = None
        self._page_session: str | None = None
        self._target_id: str | None = None
        self._profile_dir: Path | None = None
        self._profile_seq = 0
        self._no_sandbox = False
        self._log_path: Path | None = None
        self._ws_url: str | None = None
        self._shot_seq = 0

    # -- public read-only state -------------------------------------------------

    @property
    def session_id(self) -> str:
        return self.session_dir.name

    @property
    def profile_dir(self) -> Path | None:
        """The current (or last attempted) profile directory, if a launch ran."""
        return self._profile_dir

    @property
    def resolved_executable(self) -> Path | None:
        return self._executable

    @property
    def uses_no_sandbox(self) -> bool:
        """True when this host required the ``--no-sandbox`` launch fallback."""
        return self._no_sandbox

    @property
    def is_running(self) -> bool:
        conn = self._conn
        return conn is not None and not conn.closed and self._page_session is not None

    # -- context manager ---------------------------------------------------------

    async def __aenter__(self) -> BrowserSandbox:
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> bool:
        await self.close()
        return False

    # -- tool dispatcher ---------------------------------------------------------

    async def execute(self, args: dict[str, Any]) -> str:
        """Dispatch one ``browser`` tool call; raises BrowserError for bad args."""
        if not isinstance(args, Mapping):
            raise BrowserError(
                f"The browser tool expects an object argument with an 'action' field (one of: {', '.join(ACTIONS)})."
            )
        action = args.get("action")
        if not isinstance(action, str) or not action.strip():
            raise BrowserError(f"'action' is required and must be one of: {', '.join(ACTIONS)}.")
        name = action.strip().lower()
        if name not in ACTIONS:
            raise BrowserError(f"Unknown browser action {action!r}. Supported actions: {', '.join(ACTIONS)}.")
        _check_keys(args, name, required=(), optional=_OPTIONAL_KEYS[name])
        if name == "open":
            _require_keys(args, name, ("url",))
            return await self.open(_str_arg(args, "url"))
        if name == "snapshot":
            return await self.snapshot()
        if name == "click":
            _require_keys(args, name, ("selector",))
            return await self.click(_str_arg(args, "selector"))
        if name == "type":
            _require_keys(args, name, ("selector", "text"))
            return await self.type_text(_str_arg(args, "selector"), _str_arg(args, "text"))
        if name == "press":
            _require_keys(args, name, ("key",))
            return await self.press(_str_arg(args, "key"))
        if name == "screenshot":
            path = args.get("path")
            if path is not None and not isinstance(path, str):
                raise BrowserError("'path' must be a string or null.")
            return await self.screenshot(path)
        if name == "wait":
            _require_keys(args, name, ("ms",))
            return await self.wait(args.get("ms"))
        await self.close()
        return "Browser closed."

    # -- public commands ---------------------------------------------------------

    async def open(self, url: str) -> str:
        """Navigate the sandbox tab to an http/https URL and return a snapshot."""
        target = validate_url(url)
        async with self._lock():
            await self._ensure_browser()
            await self._navigate(target)
            return await self._snapshot_locked()

    async def snapshot(self) -> str:
        """Return title, URL, interactive element hints and bounded visible text."""
        async with self._lock():
            await self._ensure_browser()
            return await self._snapshot_locked()

    async def click(self, selector: str) -> str:
        """Scroll to and click the element matching ``selector`` with real mouse events."""
        sel = validate_selector(selector)
        async with self._lock():
            await self._ensure_browser()
            raw = await self._evaluate_json(click_expression(sel))
            info = _expect_object(raw, "click")
            if info.get("ok") is not True:
                raise BrowserError(
                    f"Could not click selector {sel!r}: {_one_line(info.get('error')) or 'unknown error'}"
                )
            x = _as_number(info.get("x"))
            y = _as_number(info.get("y"))
            await self._cdp("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": x, "y": y, "button": "none"})
            await self._cdp(
                "Input.dispatchMouseEvent",
                {"type": "mousePressed", "x": x, "y": y, "button": "left", "buttons": 1, "clickCount": 1},
            )
            await self._cdp(
                "Input.dispatchMouseEvent",
                {"type": "mouseReleased", "x": x, "y": y, "button": "left", "buttons": 0, "clickCount": 1},
            )
            return f"Clicked {sel} at ({x:.1f}, {y:.1f})."

    async def type_text(self, selector: str, text: str) -> str:
        """Focus the selector's text field (caret at end) and insert ``text``."""
        sel = validate_selector(selector)
        payload = validate_typed_text(text)
        async with self._lock():
            await self._ensure_browser()
            raw = await self._evaluate_json(type_expression(sel))
            info = _expect_object(raw, "type")
            if info.get("ok") is not True:
                raise BrowserError(
                    f"Could not type into selector {sel!r}: {_one_line(info.get('error')) or 'unknown error'}"
                )
            await self._cdp("Input.insertText", {"text": payload})
            return f"Typed {len(payload)} character(s) into {sel}."

    async def press(self, key: str) -> str:
        """Press a key or key combination (e.g. ``Enter``, ``Tab``, ``Control+A``)."""
        events = build_key_events(key)
        display = key.strip() or "Space"
        async with self._lock():
            await self._ensure_browser()
            for event in events:
                await self._cdp("Input.dispatchKeyEvent", event)
            return f"Pressed {display}."

    async def screenshot(self, path: str | None = None) -> str:
        """Capture a PNG screenshot into the sandbox dir and return its absolute path."""
        if path is not None and not isinstance(path, str):
            raise BrowserError("'path' must be a string or null.")
        async with self._lock():
            await self._ensure_browser()
            destination = resolve_screenshot_path(self.session_dir, path, self._shot_seq + 1)
            result = await self._cdp("Page.captureScreenshot", {"format": "png"})
            raw = decode_screenshot_data(result.get("data"))
            try:
                await asyncio.to_thread(_write_screenshot, destination, raw)
            except OSError as exc:
                raise BrowserError(f"Could not write screenshot to {str(destination)!r}: {exc}") from None
            self._shot_seq += 1
            return str(destination.resolve())

    async def wait(self, ms: int) -> str:
        """Sleep for ``ms`` milliseconds (clamped to 0..MAX_WAIT_MS)."""
        capped, clamped = coerce_wait_ms(ms)
        if capped > 0:
            await asyncio.sleep(capped / 1000.0)
        if clamped:
            return f"Waited {capped} ms (clamped from {ms})."
        return f"Waited {capped} ms."

    async def close(self) -> None:
        """Close the browser (if any), kill its process tree, remove its profile.

        Idempotent: safe to call repeatedly or before any browser was launched.
        The sandbox remains usable afterwards; the next action starts a fresh
        browser with a brand-new profile.
        """
        async with self._lock():
            await self._reset()

    # -- internals: locking ------------------------------------------------------

    def _lock(self) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        if self._state_lock is None or self._state_lock[0] is not loop:
            self._state_lock = (loop, asyncio.Lock())
        return self._state_lock[1]

    # -- internals: launch -------------------------------------------------------

    def _ensure_session_dir(self) -> None:
        self.session_dir.mkdir(parents=True, exist_ok=True)
        _harden_dir(self.session_dir.parent)
        _harden_dir(self.session_dir)

    def _next_profile_dir(self) -> Path:
        self._profile_seq += 1
        return self.session_dir / f"profile-{self._profile_seq}"

    def _remove_profile_dirs(self) -> list[Path]:
        """Quickly remove leftover profile dirs; return those still locked."""
        leftovers: list[Path] = []
        try:
            entries = list(self.session_dir.glob("profile-*"))
        except OSError:
            return leftovers
        for entry in entries:
            if entry.is_dir() and not _remove_tree_quietly(entry):
                leftovers.append(entry)
        return leftovers

    async def _spawn_browser(self, command: list[str], log_path: Path, cwd: Path) -> Any:
        return await _spawn_process(command, log_path, cwd)

    async def _ensure_browser(self) -> None:
        conn = self._conn
        if conn is not None and not conn.closed and self._page_session is not None:
            return
        if self._conn is not None or self._process is not None or self._profile_dir is not None:
            await self._reset()
        await self._launch()

    async def _launch(self) -> None:
        executable = resolve_browser_executable(self._executable_arg)
        self._executable = executable
        self._ensure_session_dir()
        for leftover in await asyncio.to_thread(self._remove_profile_dirs):
            _schedule_leftover_cleanup(leftover)
        modes: tuple[str | None, ...] = ("--headless=new", "--headless") if self.headless else (None,)
        # On hosts where Chromium's renderer sandbox cannot start, page commands
        # never answer; probe once and fall back to --no-sandbox for this sandbox.
        variants: tuple[bool, ...] = (True,) if self._no_sandbox else (False, True)
        failures: list[str] = []
        for no_sandbox in variants:
            renderer_failed = False
            for mode in modes:
                label = (mode or "headed") + (" +no-sandbox" if no_sandbox else "")
                profile = self._next_profile_dir()
                self._profile_dir = profile
                try:
                    await self._launch_once(executable, profile, mode, no_sandbox=no_sandbox)
                    self._no_sandbox = no_sandbox
                    log.debug(
                        "Browser sandbox %s launched (%s, profile=%s)",
                        self.session_id,
                        label,
                        profile.name,
                    )
                    return
                except _RendererUnavailable as exc:
                    failures.append(f"{label}: {exc}")
                    log.debug("Browser renderer probe failed for %s: %s", self.session_id, exc)
                    await self._reset()
                    renderer_failed = True
                    break
                except BrowserError as exc:
                    failures.append(f"{label}: {exc}")
                    log.debug("Browser launch attempt failed for %s: %s", self.session_id, exc)
                    await self._reset()
            if renderer_failed:
                continue
        raise BrowserError("Could not start the isolated browser. " + " | ".join(failures))

    async def _launch_once(
        self, executable: Path, profile: Path, mode: str | None, *, no_sandbox: bool = False
    ) -> None:
        try:
            await asyncio.to_thread(profile.mkdir, parents=True, exist_ok=False)
        except OSError as exc:
            raise BrowserError(f"Could not create the browser profile directory: {exc}") from None
        log_path = self.session_dir / f"browser-{self._profile_seq}.log"
        self._log_path = log_path
        command = build_launch_command(
            executable,
            profile,
            headless=mode is not None,
            headless_flag=mode or "--headless=new",
            no_sandbox=no_sandbox,
        )
        try:
            proc = await self._spawn_browser(command, log_path, self.session_dir)
        except BrowserError:
            raise
        except OSError as exc:
            raise BrowserError(f"Could not launch browser executable {str(executable)!r}: {exc}") from None
        self._process = proc
        port, ws_path = await self._wait_for_devtools_port(profile, proc)
        ws_url = f"ws://127.0.0.1:{port}{ws_path}"
        self._ws_url = ws_url
        conn = await CDPConnection.connect(ws_url, timeout_s=self.timeout_s)
        self._conn = conn
        await self._setup_page()
        await self._probe_renderer()
        await self._prepare_page()

    async def _probe_renderer(self) -> None:
        """Verify the page renderer answers CDP; raise _RendererUnavailable otherwise."""
        try:
            value = await self._evaluate("1+1", timeout=min(self.timeout_s, _RENDERER_PROBE_TIMEOUT_S))
        except BrowserError as exc:
            raise _RendererUnavailable(f"the page renderer did not respond ({exc})") from exc
        if isinstance(value, bool) or value != 2:
            raise _RendererUnavailable("the page renderer returned an unexpected probe result")

    async def _wait_for_devtools_port(self, profile: Path, proc: Any) -> tuple[int, str]:
        port_file = profile / "DevToolsActivePort"
        loop = asyncio.get_running_loop()
        deadline = loop.time() + DEVTOOLS_PORT_TIMEOUT_S
        while True:
            info = _read_devtools_active_port(port_file)
            if info is not None:
                return info
            if proc.returncode is not None:
                await asyncio.sleep(0.2)
                info = _read_devtools_active_port(port_file)
                if info is not None:
                    return info
                raise BrowserError(
                    f"The browser process exited during startup (exit code {proc.returncode}){self._log_tail()}"
                )
            if loop.time() >= deadline:
                raise BrowserError(
                    f"The browser did not expose a DevTools endpoint within {DEVTOOLS_PORT_TIMEOUT_S:g}s"
                    f"{self._log_tail()}"
                )
            await asyncio.sleep(DEVTOOLS_PORT_POLL_S)

    def _log_tail(self, limit: int = 400) -> str:
        path = self._log_path
        if path is None:
            return ""
        try:
            data = path.read_bytes()
        except OSError:
            return ""
        if not data:
            return ""
        text = data[-limit:].decode("utf-8", errors="replace")
        text = " | ".join(line.strip() for line in text.splitlines() if line.strip())
        return f" (browser log: {text})" if text else ""

    async def _setup_page(self) -> None:
        conn = self._require_conn()
        await self._best_effort(conn.send("Browser.setDownloadBehavior", {"behavior": "deny", "eventsEnabled": False}))
        created = await conn.send("Target.createTarget", {"url": "about:blank"})
        target_id = created.get("targetId")
        if not isinstance(target_id, str) or not target_id:
            raise BrowserError("The browser did not create a page target.")
        attached = await conn.send("Target.attachToTarget", {"targetId": target_id, "flatten": True})
        session_id = attached.get("sessionId")
        if not isinstance(session_id, str) or not session_id:
            raise BrowserError("The browser did not attach to the page target.")
        self._target_id = target_id
        self._page_session = session_id
        # Keep only our own tab: close any extra page targets (e.g. the startup
        # about:blank tab) so downloads/popups cannot pile up in the sandbox.
        try:
            targets = await conn.send("Target.getTargets")
            infos = targets.get("targetInfos")
            if isinstance(infos, list):
                for info in infos:
                    if (
                        isinstance(info, dict)
                        and info.get("type") == "page"
                        and isinstance(info.get("targetId"), str)
                        and info.get("targetId") != target_id
                    ):
                        await self._best_effort(conn.send("Target.closeTarget", {"targetId": info["targetId"]}))
        except BrowserError:
            if conn.closed:
                raise
            log.debug("Could not enumerate browser targets")

    async def _prepare_page(self) -> None:
        """Page-domain setup, sent only after the renderer answered the probe."""
        await self._best_effort(self._cdp("Page.enable"))
        await self._best_effort(self._cdp("Page.setDownloadBehavior", {"behavior": "deny"}))

    async def _best_effort(self, awaitable: Awaitable[Any]) -> None:
        try:
            await awaitable
        except BrowserError:
            conn = self._conn
            if conn is not None and conn.closed:
                raise

    # -- internals: shutdown -------------------------------------------------------

    async def _reset(self) -> None:
        conn, self._conn = self._conn, None
        proc, self._process = self._process, None
        profile, self._profile_dir = self._profile_dir, None
        self._page_session = None
        self._target_id = None
        self._ws_url = None
        self._log_path = None
        graceful = False
        if conn is not None:
            try:
                if not conn.closed:
                    with contextlib.suppress(BrowserError):
                        await conn.send("Browser.close", timeout=min(2.0, self.timeout_s))
                        graceful = True
            finally:
                with contextlib.suppress(Exception):
                    await conn.close()
        try:
            await _terminate_process(proc, graceful=graceful)
        finally:
            if proc is not None and proc.returncode is None:
                log.debug("Browser process %s is still exiting; reaping in the background", getattr(proc, "pid", "?"))
                _schedule_process_reap(proc)
            if profile is not None:
                removed = await asyncio.to_thread(_remove_tree, profile)
                if not removed:
                    log.debug("Browser profile directory %s is still locked; removing in the background", profile)
                    _schedule_leftover_cleanup(profile)
            with contextlib.suppress(OSError):
                leftovers = await asyncio.to_thread(self._remove_profile_dirs)
                for leftover in leftovers:
                    _schedule_leftover_cleanup(leftover)

    # -- internals: CDP / page -----------------------------------------------------

    def _require_conn(self) -> CDPConnection:
        conn = self._conn
        if conn is None or conn.closed:
            raise BrowserError("The browser is not connected.")
        return conn

    async def _cdp(
        self, method: str, params: Mapping[str, Any] | None = None, *, timeout: float | None = None
    ) -> dict[str, Any]:
        conn = self._conn
        if conn is None or self._page_session is None or conn.closed:
            raise BrowserError("The browser page is not available.")
        try:
            return await conn.send(method, params, session_id=self._page_session, timeout=timeout)
        except BrowserError as exc:
            if conn.closed:
                await self._reset()
                raise BrowserError(
                    "The browser connection was lost; it will be restarted on the next browser command."
                ) from exc
            raise

    async def _evaluate(self, expression: str, *, timeout: float | None = None) -> Any:
        result = await self._cdp(
            "Runtime.evaluate",
            {"expression": expression, "returnByValue": True, "awaitPromise": True},
            timeout=timeout,
        )
        if "exceptionDetails" in result:
            raise BrowserError(f"Page script failed: {_exception_text(result['exceptionDetails'])}")
        remote = result.get("result")
        if not isinstance(remote, dict):
            raise BrowserError("The browser returned an unexpected evaluation result.")
        if remote.get("subtype") == "error":
            raise BrowserError(f"Page script failed: {_one_line(remote.get('description'), 300) or 'error'}")
        return remote.get("value")

    async def _evaluate_json(self, expression: str) -> Any:
        raw = await self._evaluate(expression)
        if not isinstance(raw, str):
            raise BrowserError("The page returned unexpected data.")
        try:
            return json.loads(raw)
        except json.JSONDecodeError as exc:
            raise BrowserError(f"The page returned invalid data: {exc}") from None

    async def _navigate(self, url: str) -> None:
        token = secrets.token_hex(8)
        await self._evaluate(nav_marker_expression(token))
        result = await self._cdp("Page.navigate", {"url": url})
        error_text = result.get("errorText")
        if isinstance(error_text, str) and error_text:
            raise BrowserError(f"Navigation to {url} failed: {error_text}")
        same_document = "loaderId" not in result
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.timeout_s
        while True:
            info = await self._evaluate(nav_poll_expression())
            if isinstance(info, dict):
                ready = info.get("ready")
                if same_document:
                    if ready == "complete":
                        return
                elif ready == "complete" and info.get("token") != token:
                    return
            if loop.time() >= deadline:
                raise BrowserError(f"The page did not finish loading within {self.timeout_s:g}s.")
            await asyncio.sleep(0.05)

    async def _snapshot_locked(self) -> str:
        raw = await self._evaluate_json(_SNAPSHOT_JS)
        if not isinstance(raw, dict):
            raise BrowserError("The page returned an invalid snapshot.")
        if raw.get("error"):
            raise BrowserError(f"Could not read the page snapshot: {_one_line(raw.get('error'), 300)}")
        return format_snapshot(raw)


# ---------------------------------------------------------------------------
# Small helpers used by the dispatcher / commands
# ---------------------------------------------------------------------------

_OPTIONAL_KEYS: dict[str, tuple[str, ...]] = {
    "open": ("url",),
    "snapshot": (),
    "click": ("selector",),
    "type": ("selector", "text"),
    "press": ("key",),
    "screenshot": ("path",),
    "wait": ("ms",),
    "close": (),
}


def _check_keys(args: Mapping[str, Any], action: str, *, required: tuple[str, ...], optional: tuple[str, ...]) -> None:
    allowed = {"action", *required, *optional}
    unexpected = sorted(str(k) for k in args if k not in allowed)
    if unexpected:
        raise BrowserError(
            f"Unexpected argument(s) for action {action!r}: {', '.join(unexpected)}. "
            f"Allowed: {', '.join(sorted(allowed))}."
        )


def _require_keys(args: Mapping[str, Any], action: str, required: tuple[str, ...]) -> None:
    missing = [key for key in required if key not in args]
    if missing:
        raise BrowserError(f"Action {action!r} requires {', '.join(repr(k) for k in missing)}.")


def _str_arg(args: Mapping[str, Any], key: str) -> str:
    value = args.get(key)
    if not isinstance(value, str):
        raise BrowserError(f"'{key}' must be a string.")
    return value


def _expect_object(value: Any, what: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise BrowserError(f"The page returned an invalid {what} result.")
    return value


def _as_number(value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(float(value)):
        raise BrowserError("The page returned an invalid element position.")
    return float(value)


def _exception_text(details: Any) -> str:
    if not isinstance(details, dict):
        return "unknown error"
    exc = details.get("exception")
    if isinstance(exc, dict):
        description = exc.get("description") or exc.get("value")
    else:
        description = None
    text = description or details.get("text") or "unknown error"
    return _one_line(text, 300) or "unknown error"


def _write_screenshot(destination: Path, raw: bytes) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_bytes(raw)
