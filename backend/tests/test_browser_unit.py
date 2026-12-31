"""Unit tests for the pure helpers and CDP transport of the browser sandbox.

No real browser is launched here: URL/selector/text validation, executable
resolution, launch flags, key mapping, snapshot formatting, screenshot path
confinement, DevTools port parsing and CDP id/event routing are exercised with
a fake in-process WebSocket.  The optional live Edge test lives in
``test_browser_live.py``.
"""

from __future__ import annotations

import asyncio
import base64
import json
import sys
import unittest
from pathlib import Path
from unittest import mock

import pytest

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app import browser  # noqa: E402
from app.browser import (  # noqa: E402
    ACTIONS,
    BASE_BROWSER_FLAGS,
    BROWSER_ENV_VAR,
    MAX_INTERACTIVE_ELEMENTS,
    MAX_SELECTOR_LENGTH,
    MAX_TEXT_CHARS,
    MAX_TYPE_TEXT,
    MAX_URL_LENGTH,
    MAX_WAIT_MS,
    BrowserError,
    BrowserSandbox,
    CDPConnection,
    browser_user_profile_markers,
    build_key_events,
    build_launch_command,
    click_expression,
    coerce_wait_ms,
    decode_screenshot_data,
    format_snapshot,
    nav_marker_expression,
    nav_poll_expression,
    parse_devtools_active_port,
    resolve_browser_executable,
    resolve_screenshot_path,
    truncate_text,
    type_expression,
    validate_selector,
    validate_typed_text,
    validate_url,
)

PNG_BYTES = browser.PNG_SIGNATURE + b"\x00\x00\x00\rIHDR"


# ---------------------------------------------------------------------------
# URL validation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "url",
    [
        "http://example.com",
        "https://example.com",
        "https://example.com/path/to/page?q=1&x=2#section",
        "http://127.0.0.1:8000/health",
        "http://localhost:3000/",
        "http://[::1]:8080/ipv6",
        "HTTP://Example.COM/Path",
        "https://example.com:443/",
        "https://xn--bcher-kva.example/",
        "  https://example.com/trimmed  ",
        "https://example.com/\n",
        "\thttps://example.com/",
    ],
)
def test_validate_url_accepts_http_and_https(url):
    assert validate_url(url) == url.strip()


@pytest.mark.parametrize(
    "url",
    [
        "",
        "   ",
        "\n\t",
        None,
        123,
        b"http://example.com",
        ["http://example.com"],
        {"url": "http://example.com"},
    ],
)
def test_validate_url_rejects_non_strings_and_empty(url):
    with pytest.raises(BrowserError):
        validate_url(url)


@pytest.mark.parametrize(
    "url",
    [
        "file:///C:/Windows/win.ini",
        "file://localhost/etc/passwd",
        "javascript:alert(1)",
        "data:text/html,<h1>hi</h1>",
        "chrome://settings/",
        "chrome-extension://abcdef/page.html",
        "edge://settings/",
        "devtools://devtools/bundled/inspector.html",
        "view-source:https://example.com/",
        "about:blank",
        "about:srcdoc",
        "ftp://example.com/file",
        "ws://example.com/socket",
        "wss://example.com/socket",
        "blob:https://example.com/1234",
        "mailto:someone@example.com",
        "example.com",
        "//example.com/protocol-relative",
        "http:example.com",
        "https:///no-host",
        "http://",
        "http://:80/",
    ],
)
def test_validate_url_rejects_unsupported_schemes_and_hostless_urls(url):
    with pytest.raises(BrowserError):
        validate_url(url)


@pytest.mark.parametrize(
    "url",
    [
        "https://user:password@example.com/",
        "https://user@example.com/",
        "http://user@127.0.0.1/",
        "https://@example.com/",
        "https://example.com@evil.example/",
        "https://user:p@ss@example.com/",
    ],
)
def test_validate_url_rejects_userinfo(url):
    with pytest.raises(BrowserError) as ctx:
        validate_url(url)
    assert "credentials" in str(ctx.value) or "userinfo" in str(ctx.value)


@pytest.mark.parametrize(
    "url",
    [
        "https://exa mple.com/",
        "https://example.com/path with space",
        "https://example.com/\x00",
        "https://example.com/\x01",
        "https://example.com/\x7f",
    ],
)
def test_validate_url_rejects_whitespace_and_control_characters(url):
    with pytest.raises(BrowserError):
        validate_url(url)


def test_validate_url_rejects_backslashes():
    with pytest.raises(BrowserError) as ctx:
        validate_url("https://example.com\\@evil.example/")
    assert "backslash" in str(ctx.value)


def test_validate_url_rejects_overlong_url():
    url = "https://example.com/" + "a" * MAX_URL_LENGTH
    assert len(url) > MAX_URL_LENGTH
    with pytest.raises(BrowserError) as ctx:
        validate_url(url)
    assert "too long" in str(ctx.value)


def test_validate_url_accepts_url_at_maximum_length():
    url = "https://example.com/" + "a" * (MAX_URL_LENGTH - len("https://example.com/"))
    assert len(url) == MAX_URL_LENGTH
    assert validate_url(url) == url


@pytest.mark.parametrize(
    "url",
    [
        "http://example.com:0/",
        "http://example.com:65536/",
        "http://example.com:99999/",
        "http://example.com:abc/",
        "http://example.com:-1/",
    ],
)
def test_validate_url_rejects_bad_ports(url):
    with pytest.raises(BrowserError):
        validate_url(url)


def test_validate_url_error_for_rejected_scheme_names_it():
    with pytest.raises(BrowserError) as ctx:
        validate_url("file:///etc/passwd")
    assert "file" in str(ctx.value)
    with pytest.raises(BrowserError) as ctx:
        validate_url("javascript:alert(1)")
    assert "javascript" in str(ctx.value)


# ---------------------------------------------------------------------------
# Selector / typed text / wait coercion
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "selector",
    [
        "#login",
        "button.submit",
        "input[name='q']",
        "div > ul li:nth-child(2)",
        "a[href^='https://']",
        "  #padded  ",
        "div.按钮",
        "x" * MAX_SELECTOR_LENGTH,
    ],
)
def test_validate_selector_accepts(selector):
    assert validate_selector(selector) == selector.strip()


@pytest.mark.parametrize(
    "selector",
    [
        "",
        "   ",
        None,
        42,
        b"#id",
        ["#id"],
        "#id\x00",
        "x" * (MAX_SELECTOR_LENGTH + 1),
    ],
)
def test_validate_selector_rejects(selector):
    with pytest.raises(BrowserError):
        validate_selector(selector)


@pytest.mark.parametrize(
    "text",
    [
        "hello",
        "  padded  ",
        "line1\nline2\ttabbed",
        "héllo 世界 🚀",
        "x" * MAX_TYPE_TEXT,
    ],
)
def test_validate_typed_text_accepts(text):
    assert validate_typed_text(text) == text


@pytest.mark.parametrize(
    "text",
    [
        "",
        None,
        7,
        ["hello"],
        b"hello",
        "bad\x00text",
        "x" * (MAX_TYPE_TEXT + 1),
    ],
)
def test_validate_typed_text_rejects(text):
    with pytest.raises(BrowserError):
        validate_typed_text(text)


@pytest.mark.parametrize(
    ("ms", "expected"),
    [
        (0, (0, False)),
        (1, (1, False)),
        (500, (500, False)),
        (MAX_WAIT_MS, (MAX_WAIT_MS, False)),
        (MAX_WAIT_MS + 1, (MAX_WAIT_MS, True)),
        (10**9, (MAX_WAIT_MS, True)),
    ],
)
def test_coerce_wait_ms_caps(ms, expected):
    assert coerce_wait_ms(ms) == expected


@pytest.mark.parametrize("ms", [None, "10", 1.5, True, False, -1, -100, [10], {}])
def test_coerce_wait_ms_rejects(ms):
    with pytest.raises(BrowserError):
        coerce_wait_ms(ms)


# ---------------------------------------------------------------------------
# Text truncation
# ---------------------------------------------------------------------------


def test_truncate_text_short_and_exact():
    assert truncate_text("hello", 10) == ("hello", False)
    assert truncate_text("hello", 5) == ("hello", False)
    assert truncate_text("", 5) == ("", False)


def test_truncate_text_over_limit():
    assert truncate_text("hello world", 5) == ("hello", True)
    assert truncate_text("x" * 9000)[1] is True
    assert len(truncate_text("x" * 9000)[0]) == MAX_TEXT_CHARS


def test_truncate_text_counts_unicode_characters():
    text = "世界世界世界"
    assert truncate_text(text, 3) == ("世界世", True)


def test_truncate_text_zero_and_negative_limit():
    assert truncate_text("abc", 0) == ("", True)
    assert truncate_text("", 0) == ("", False)
    assert truncate_text("abc", -1) == ("", True)


# ---------------------------------------------------------------------------
# Snapshot formatting
# ---------------------------------------------------------------------------


def test_format_snapshot_minimal():
    out = format_snapshot({})
    assert out.splitlines() == [
        "Title: (untitled)",
        "URL: (unknown)",
        "Interactive elements: none",
        "Visible text: (none)",
    ]


def test_format_snapshot_full():
    data = {
        "title": "Example Domain",
        "url": "https://example.com/",
        "interactive": [
            {"selector": "#go", "descriptor": "<button> Go"},
            {"selector": "input[name=q]", "descriptor": "<input> search"},
        ],
        "text": "Hello from the page!",
    }
    out = format_snapshot(data)
    assert out.splitlines() == [
        "Title: Example Domain",
        "URL: https://example.com/",
        "Interactive elements (2):",
        "- #go | <button> Go",
        "- input[name=q] | <input> search",
        "Visible text:",
        "Hello from the page!",
    ]


def test_format_snapshot_collapses_whitespace_in_title_url_and_elements():
    data = {
        "title": "  Hello\n\tWorld  ",
        "url": "https://example.com/a\nb",
        "interactive": [{"selector": "#a\nb", "descriptor": "<button>\n\tDo  it"}],
        "text": " body ",
    }
    out = format_snapshot(data)
    lines = out.splitlines()
    assert lines[0] == "Title: Hello World"
    assert lines[1] == "URL: https://example.com/a b"
    assert lines[3] == "- #a b | <button> Do it"


def test_format_snapshot_bounds_title_and_url_lengths():
    out = format_snapshot({"title": "T" * 500, "url": "https://e.com/" + "u" * 5000})
    lines = out.splitlines()
    assert lines[0] == "Title: " + "T" * 300
    assert len(lines[1]) == len("URL: ") + MAX_URL_LENGTH


def test_format_snapshot_ignores_malformed_interactive_data():
    out = format_snapshot(
        {
            "interactive": [
                "junk",
                42,
                {"selector": "", "descriptor": ""},
                {"selector": None, "descriptor": None},
                {"selector": "#ok", "descriptor": "fine"},
            ]
        }
    )
    assert "Interactive elements (1):" in out
    assert "- #ok | fine" in out
    assert out.count("\n- ") == 1


@pytest.mark.parametrize("interactive", [None, "not-a-list", 42, {"a": 1}])
def test_format_snapshot_accepts_non_list_interactive(interactive):
    out = format_snapshot({"interactive": interactive})
    assert "Interactive elements: none" in out


def test_format_snapshot_truncates_interactive_elements():
    items = [{"selector": f"#e{i}", "descriptor": f"<button> {i}"} for i in range(5)]
    out = format_snapshot({"interactive": items}, max_elements=2)
    lines = out.splitlines()
    assert lines[2] == "Interactive elements (2):"
    assert lines[3] == "- #e0 | <button> 0"
    assert lines[4] == "- #e1 | <button> 1"
    assert lines[5] == "... and 3 more interactive elements (truncated)"


def test_format_snapshot_default_interactive_element_limit():
    items = [{"selector": f"#e{i}", "descriptor": "x"} for i in range(MAX_INTERACTIVE_ELEMENTS + 3)]
    out = format_snapshot({"interactive": items})
    assert "... and 3 more interactive elements (truncated)" in out


def test_format_snapshot_truncates_text_to_limit():
    text = "a" * (MAX_TEXT_CHARS + 100)
    out = format_snapshot({"text": text})
    lines = out.splitlines()
    assert lines[-2] == "a" * MAX_TEXT_CHARS
    assert lines[-1] == "...[truncated]"
    assert out.endswith("a" * MAX_TEXT_CHARS + "\n...[truncated]")
    assert "a" * (MAX_TEXT_CHARS + 1) not in out


def test_format_snapshot_custom_text_limit_marks_truncation():
    out = format_snapshot({"text": "abcdefghij"}, max_text=4)
    assert out.endswith("Visible text:\nabcd\n...[truncated]")


def test_format_snapshot_text_exactly_at_limit_not_marked_truncated():
    out = format_snapshot({"text": "abcd"}, max_text=4)
    assert out.endswith("Visible text:\nabcd")
    assert "truncated" not in out


def test_format_snapshot_blank_text_is_none():
    assert "Visible text: (none)" in format_snapshot({"text": "  \n\t "})
    assert "Visible text: (none)" in format_snapshot({"text": None})
    assert "Visible text: (none)" in format_snapshot({"text": 123})


def test_format_snapshot_never_includes_raw_html_markup_wrapper():
    data = {"title": "t", "url": "http://e/", "text": "plain text 中文"}
    out = format_snapshot(data)
    assert "plain text 中文" in out
    assert "<html" not in out


# ---------------------------------------------------------------------------
# Screenshot decoding
# ---------------------------------------------------------------------------


def test_decode_screenshot_data_roundtrip():
    encoded = base64.b64encode(PNG_BYTES).decode("ascii")
    assert decode_screenshot_data(encoded) == PNG_BYTES


@pytest.mark.parametrize("data", [None, "", 123, b"abc", "not base64!!", "data:image/png;base64,AAAA"])
def test_decode_screenshot_data_rejects_bad_input(data):
    with pytest.raises(BrowserError):
        decode_screenshot_data(data)


def test_decode_screenshot_data_rejects_non_png():
    encoded = base64.b64encode(b"GIF89a-not-a-png").decode("ascii")
    with pytest.raises(BrowserError) as ctx:
        decode_screenshot_data(encoded)
    assert "not a PNG" in str(ctx.value)


def test_decode_screenshot_data_signature_only_is_accepted():
    encoded = base64.b64encode(browser.PNG_SIGNATURE).decode("ascii")
    assert decode_screenshot_data(encoded) == browser.PNG_SIGNATURE


# ---------------------------------------------------------------------------
# DevToolsActivePort parsing
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("9222\n/devtools/browser/abc", (9222, "/devtools/browser/abc")),
        ("\n  9223  \r\n  /devtools/browser/def  \r\n", (9223, "/devtools/browser/def")),
        ("1\n/\n", (1, "/")),
        ("65535\n/devtools/browser/" + "a" * 100, (65535, "/devtools/browser/" + "a" * 100)),
        ("9224\n/devtools/browser/x\nextra-line\n", (9224, "/devtools/browser/x")),
    ],
)
def test_parse_devtools_active_port_valid(text, expected):
    assert parse_devtools_active_port(text) == expected


@pytest.mark.parametrize(
    "text",
    [
        "",
        "\n\n",
        "9225",
        "9225\n",
        "abc\n/devtools/browser/x",
        "0\n/devtools/browser/x",
        "65536\n/devtools/browser/x",
        "-1\n/devtools/browser/x",
        "9225\nno-leading-slash",
        "9225\n/devtools/browser/a b",
        "9225\n/" + "a" * 513,
    ],
)
def test_parse_devtools_active_port_invalid(text):
    assert parse_devtools_active_port(text) is None


# ---------------------------------------------------------------------------
# Profile markers / screenshot path confinement
# ---------------------------------------------------------------------------


def test_browser_user_profile_markers_lists_standard_paths():
    env = {
        "LOCALAPPDATA": r"C:\Users\u\AppData\Local",
        "USERPROFILE": r"C:\Users\u",
        "HOME": "/home/u",
    }
    markers = browser_user_profile_markers(env)
    expected = set()
    for key in ("LOCALAPPDATA", "USERPROFILE", "HOME"):
        root = Path(env[key])
        for vendor, product in (("Google", "Chrome"), ("Microsoft", "Edge"), (None, "Chromium")):
            parts = ((vendor,) if vendor else ()) + (product,)
            expected.add(str(root.joinpath(*parts)))
    assert set(markers) == expected
    assert len(markers) == 9
    assert len(set(markers)) == 9


def test_browser_user_profile_markers_empty_env():
    assert browser_user_profile_markers({}) == ()


def test_resolve_screenshot_path_default(tmp_path):
    base = tmp_path / "session"
    base.mkdir()
    assert resolve_screenshot_path(base, None, 1) == base.resolve() / "shot-1.png"
    assert resolve_screenshot_path(base, None, 7) == base.resolve() / "shot-7.png"


@pytest.mark.parametrize(
    ("given", "expected_parts"),
    [
        ("shot.png", ("shot.png",)),
        ("nested/dir/shot.png", ("nested", "dir", "shot.png")),
        ("nested/./shot.png", ("nested", "shot.png")),
        ("sub/../shot.png", ("shot.png",)),
        ("SHOT.PNG", ("SHOT.PNG",)),
        ("browserly/shot.png", ("browserly", "shot.png")),
    ],
)
def test_resolve_screenshot_path_accepts_relative_pngs(tmp_path, given, expected_parts):
    base = tmp_path / "session"
    base.mkdir()
    got = resolve_screenshot_path(base, given, 1)
    assert got == base.resolve().joinpath(*expected_parts)


@pytest.mark.parametrize(
    "given",
    [
        "../outside.png",
        "sub/../../outside.png",
        "/absolute.png",
        "\\absolute.png",
        "C:\\abs.png",
        "C:/abs.png",
        "~/home.png",
        "profile-1/shot.png",
        "profile-2/shot.png",
        "profileish/shot.png",
        "browser-3/shot.png",
        "browser.log",
        "shot.jpg",
        "shot",
        "",
        "   ",
        ".",
        "./",
        "shot\x00.png",
        123,
        ["shot.png"],
    ],
)
def test_resolve_screenshot_path_rejects_escape_and_non_png(tmp_path, given):
    base = tmp_path / "session"
    base.mkdir()
    with pytest.raises(BrowserError):
        resolve_screenshot_path(base, given, 1)


# ---------------------------------------------------------------------------
# Executable resolution
# ---------------------------------------------------------------------------


def test_resolve_executable_explicit_wins_over_env(tmp_path):
    explicit = tmp_path / "explicit.exe"
    env_exe = tmp_path / "env.exe"
    resolved = resolve_browser_executable(
        str(explicit),
        environ={BROWSER_ENV_VAR: str(env_exe)},
        system="win",
        exists=lambda p: p in {explicit, env_exe},
        which=lambda name: None,
    )
    assert resolved == explicit


def test_resolve_executable_accepts_quoted_explicit_path(tmp_path):
    explicit = tmp_path / "browser.exe"
    resolved = resolve_browser_executable(
        f'"{explicit}"',
        environ={},
        system="win",
        exists=lambda p: p == explicit,
        which=lambda name: None,
    )
    assert resolved == explicit


def test_resolve_executable_accepts_pathlike(tmp_path):
    explicit = tmp_path / "browser.exe"
    resolved = resolve_browser_executable(
        explicit,
        environ={},
        system="win",
        exists=lambda p: p == explicit,
        which=lambda name: None,
    )
    assert resolved == explicit


def test_resolve_executable_env_used_when_no_argument(tmp_path):
    env_exe = tmp_path / "env-browser.exe"
    resolved = resolve_browser_executable(
        None,
        environ={BROWSER_ENV_VAR: str(env_exe)},
        system="win",
        exists=lambda p: p == env_exe,
        which=lambda name: None,
    )
    assert resolved == env_exe


def test_resolve_executable_env_accepts_quotes(tmp_path):
    env_exe = tmp_path / "quoted.exe"
    resolved = resolve_browser_executable(
        None,
        environ={BROWSER_ENV_VAR: f'"{env_exe}"'},
        system="win",
        exists=lambda p: p == env_exe,
        which=lambda name: None,
    )
    assert resolved == env_exe


def test_resolve_executable_env_bare_name_uses_which():
    resolved = resolve_browser_executable(
        None,
        environ={BROWSER_ENV_VAR: "msedge"},
        system="win",
        exists=lambda p: False,
        which=lambda name: "/opt/msedge" if name == "msedge" else None,
    )
    assert resolved == Path("/opt/msedge")


def test_resolve_executable_explicit_bare_name_uses_which():
    resolved = resolve_browser_executable(
        "chrome",
        environ={},
        system="win",
        exists=lambda p: False,
        which=lambda name: "/usr/bin/chrome" if name == "chrome" else None,
    )
    assert resolved == Path("/usr/bin/chrome")


def test_resolve_executable_missing_explicit_raises(tmp_path):
    missing = tmp_path / "nope.exe"
    with pytest.raises(BrowserError) as ctx:
        resolve_browser_executable(
            str(missing),
            environ={},
            system="win",
            exists=lambda p: False,
            which=lambda name: None,
        )
    assert "The 'executable' argument" in str(ctx.value)
    assert repr(str(missing)) in str(ctx.value)


def test_resolve_executable_missing_env_value_raises(tmp_path):
    missing = tmp_path / "nope.exe"
    with pytest.raises(BrowserError) as ctx:
        resolve_browser_executable(
            None,
            environ={BROWSER_ENV_VAR: str(missing)},
            system="win",
            exists=lambda p: False,
            which=lambda name: None,
        )
    assert BROWSER_ENV_VAR in str(ctx.value)
    assert repr(str(missing)) in str(ctx.value)


def test_resolve_executable_empty_explicit_raises():
    with pytest.raises(BrowserError) as ctx:
        resolve_browser_executable("", environ={}, system="win", exists=lambda p: False, which=lambda name: None)
    assert "is empty" in str(ctx.value)


@pytest.mark.parametrize("value", ["", "   ", "\t"])
def test_resolve_executable_blank_env_falls_back_to_platform(value):
    found = r"C:\PF\Google\Chrome\Application\chrome.exe"
    resolved = resolve_browser_executable(
        None,
        environ={BROWSER_ENV_VAR: value, "PROGRAMFILES": r"C:\PF"},
        system="win",
        exists=lambda p: str(p) == found,
        which=lambda name: None,
    )
    assert resolved == Path(found)


def test_resolve_executable_windows_edge_x86_first():
    edge = r"C:\PF86\Microsoft\Edge\Application\msedge.exe"
    env = {
        "PROGRAMFILES(X86)": r"C:\PF86",
        "PROGRAMFILES": r"C:\PF",
        "LOCALAPPDATA": r"C:\Users\u\AppData\Local",
    }
    resolved = resolve_browser_executable(
        None,
        environ=env,
        system="win32",
        exists=lambda p: str(p) == edge,
        which=lambda name: None,
    )
    assert resolved == Path(edge)


def test_resolve_executable_windows_chrome_when_no_edge():
    chrome = r"C:\Users\u\AppData\Local\Google\Chrome\Application\chrome.exe"
    env = {
        "PROGRAMFILES(X86)": r"C:\PF86",
        "PROGRAMFILES": r"C:\PF",
        "LOCALAPPDATA": r"C:\Users\u\AppData\Local",
    }
    resolved = resolve_browser_executable(
        None,
        environ=env,
        system="win32",
        exists=lambda p: str(p) == chrome,
        which=lambda name: None,
    )
    assert resolved == Path(chrome)


def test_resolve_executable_windows_none_found_message():
    env = {"PROGRAMFILES": r"C:\PF", "PROGRAMFILES(X86)": r"C:\PF86"}
    with pytest.raises(BrowserError) as ctx:
        resolve_browser_executable(
            None,
            environ=env,
            system="win32",
            exists=lambda p: False,
            which=lambda name: None,
        )
    message = str(ctx.value)
    assert "No Chromium-family browser" in message
    assert BROWSER_ENV_VAR in message
    assert "Checked:" in message
    assert r"C:\PF86\Microsoft\Edge\Application\msedge.exe" in message


def test_resolve_executable_macos_applications():
    chrome = Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")
    resolved = resolve_browser_executable(
        None,
        environ={"HOME": "/Users/me"},
        system="darwin",
        exists=lambda p: p == chrome,
        which=lambda name: None,
    )
    assert resolved == chrome


def test_resolve_executable_macos_home_applications():
    edge = Path("/Users/me/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge")
    resolved = resolve_browser_executable(
        None,
        environ={"HOME": "/Users/me"},
        system="darwin",
        exists=lambda p: p == edge,
        which=lambda name: None,
    )
    assert resolved == edge


def test_resolve_executable_linux_which():
    chromium = Path("/usr/bin/chromium")
    resolved = resolve_browser_executable(
        None,
        environ={},
        system="linux",
        exists=lambda p: p == chromium,
        which=lambda name: "/usr/bin/chromium" if name == "chromium" else None,
    )
    assert resolved == chromium


def test_resolve_executable_linux_fixed_path():
    chrome = Path("/opt/google/chrome/chrome")
    resolved = resolve_browser_executable(
        None,
        environ={},
        system="linux",
        exists=lambda p: p == chrome,
        which=lambda name: None,
    )
    assert resolved == chrome


def test_resolve_executable_defaults_to_current_platform():
    # On this host we only assert that the resolver returns an existing file or
    # raises the documented error; both are valid platform outcomes.
    try:
        found = resolve_browser_executable()
    except BrowserError as exc:
        assert "No Chromium-family browser" in str(exc)
    else:
        assert found.is_file()


# ---------------------------------------------------------------------------
# Launch flags and isolation
# ---------------------------------------------------------------------------


def test_base_browser_flags_include_required_privacy_flags():
    flags = set(BASE_BROWSER_FLAGS)
    for required in (
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-extensions",
        "--disable-sync",
        "--disable-background-networking",
        "--disable-component-update",
        "--disable-default-apps",
        "--disable-features=Translate,MediaRouter,OptimizationHints",
        "--disable-file-system",
        "--disable-notifications",
        "--deny-permission-prompts",
        "--mute-audio",
        "--window-size=1280,800",
    ):
        assert required in flags
    assert not any(flag.startswith("--remote-allow-origins") for flag in flags)
    assert not any(flag.startswith("--user-data-dir") for flag in flags)


def test_build_launch_command_default():
    command = build_launch_command("C:/browsers/msedge.exe", "C:/data/browser/sess/profile-1")
    assert command[0] == "C:/browsers/msedge.exe"
    assert command[1] == "--headless=new"
    assert "--remote-debugging-port=0" in command
    assert "--remote-debugging-address=127.0.0.1" in command
    assert "--user-data-dir=C:/data/browser/sess/profile-1" in command
    assert command[-1] == "about:blank"
    assert "--no-sandbox" not in command
    assert sum(1 for c in command if c.startswith("--user-data-dir=")) == 1
    for flag in BASE_BROWSER_FLAGS:
        assert flag in command


def test_build_launch_command_headless_false_has_no_headless_flag():
    command = build_launch_command("chrome", "profile", headless=False)
    assert not any(c.startswith("--headless") for c in command)
    assert command[0] == "chrome"
    assert command[-1] == "about:blank"


def test_build_launch_command_custom_headless_flag():
    command = build_launch_command("chrome", "profile", headless_flag="--headless")
    assert command[1] == "--headless"


def test_build_launch_command_no_sandbox_flag_is_opt_in():
    with_flag = build_launch_command("chrome", "profile", no_sandbox=True)
    without_flag = build_launch_command("chrome", "profile", no_sandbox=False)
    assert with_flag.count("--no-sandbox") == 1
    assert "--no-sandbox" not in without_flag
    assert with_flag[-2] == "--no-sandbox"
    assert with_flag[-1] == "about:blank"


def test_build_launch_command_accepts_path_objects(tmp_path):
    exe = tmp_path / "msedge.exe"
    profile = tmp_path / "profile-1"
    command = build_launch_command(exe, profile)
    assert command[0] == str(exe)
    assert f"--user-data-dir={profile}" in command


def test_build_launch_command_never_references_user_profiles():
    env = {
        "LOCALAPPDATA": r"C:\Users\u\AppData\Local",
        "APPDATA": r"C:\Users\u\AppData\Roaming",
        "USERPROFILE": r"C:\Users\u",
        "HOME": "/home/u",
    }
    markers = browser_user_profile_markers(env)
    assert markers
    command = build_launch_command("chrome", "C:/sandbox/browser/sess/profile-1")
    joined = "\n".join(command)
    for marker in markers:
        assert marker not in joined
    for forbidden in (
        "AppData/Local/Google/Chrome/User Data",
        "AppData\\Local\\Google\\Chrome\\User Data",
        "AppData/Local/Microsoft/Edge/User Data",
        "AppData\\Local\\Microsoft\\Edge\\User Data",
        "/home/u/.config/google-chrome",
        "/home/u/.config/chromium",
    ):
        assert forbidden not in joined


def test_build_launch_command_has_no_remote_allow_origins():
    command = build_launch_command("chrome", "profile")
    assert not any("remote-allow-origins" in c for c in command)


# ---------------------------------------------------------------------------
# Key mapping
# ---------------------------------------------------------------------------


def _key_events(spec: str):
    return build_key_events(spec)


@pytest.mark.parametrize(
    ("spec", "key", "code", "vk"),
    [
        ("enter", "Enter", "Enter", 13),
        ("Return", "Enter", "Enter", 13),
        ("tab", "Tab", "Tab", 9),
        ("escape", "Escape", "Escape", 27),
        ("esc", "Escape", "Escape", 27),
        ("backspace", "Backspace", "Backspace", 8),
        ("delete", "Delete", "Delete", 46),
        ("del", "Delete", "Delete", 46),
        ("insert", "Insert", "Insert", 45),
        ("arrowup", "ArrowUp", "ArrowUp", 38),
        ("up", "ArrowUp", "ArrowUp", 38),
        ("arrowdown", "ArrowDown", "ArrowDown", 40),
        ("down", "ArrowDown", "ArrowDown", 40),
        ("arrowleft", "ArrowLeft", "ArrowLeft", 37),
        ("left", "ArrowLeft", "ArrowLeft", 37),
        ("arrowright", "ArrowRight", "ArrowRight", 39),
        ("right", "ArrowRight", "ArrowRight", 39),
        ("home", "Home", "Home", 36),
        ("end", "End", "End", 35),
        ("pageup", "PageUp", "PageUp", 33),
        ("pagedown", "PageDown", "PageDown", 34),
        ("contextmenu", "ContextMenu", "ContextMenu", 93),
    ],
)
def test_build_key_events_named_keys(spec, key, code, vk):
    events = _key_events(spec)
    assert len(events) == 2
    down, up = events
    assert down["type"] in ("keyDown", "rawKeyDown")
    assert down["key"] == key
    assert down["code"] == code
    assert down["windowsVirtualKeyCode"] == vk
    assert down["modifiers"] == 0
    assert up["type"] == "keyUp"
    assert up["key"] == key
    assert up["code"] == code
    assert up["windowsVirtualKeyCode"] == vk
    assert up["modifiers"] == 0


@pytest.mark.parametrize("index", range(1, 13))
def test_build_key_events_function_keys(index):
    events = _key_events(f"F{index}")
    down, up = events
    assert down["key"] == f"F{index}"
    assert down["code"] == f"F{index}"
    assert down["windowsVirtualKeyCode"] == 111 + index
    assert down["type"] == "rawKeyDown"
    assert "text" not in down
    assert up["key"] == f"F{index}"
    assert up["type"] == "keyUp"


def test_build_key_events_enter_has_carriage_return_text():
    down, up = _key_events("Enter")
    assert down["type"] == "keyDown"
    assert down["text"] == "\r"
    assert down["unmodifiedText"] == "\r"
    assert "text" not in up


def test_build_key_events_tab_is_raw_key_down():
    down, _up = _key_events("Tab")
    assert down["type"] == "rawKeyDown"
    assert "text" not in down


def test_build_key_events_space_char():
    down, up = _key_events(" ")
    assert down == {
        "type": "keyDown",
        "key": " ",
        "code": "Space",
        "windowsVirtualKeyCode": 32,
        "modifiers": 0,
        "text": " ",
        "unmodifiedText": " ",
    }
    assert up == {"type": "keyUp", "key": " ", "code": "Space", "windowsVirtualKeyCode": 32, "modifiers": 0}


def test_build_key_events_named_space():
    down, up = _key_events("Space")
    assert down["key"] == " "
    assert down["code"] == "Space"
    assert down["windowsVirtualKeyCode"] == 32
    assert down["text"] == " "


def test_build_key_events_lowercase_letter():
    down, up = _key_events("a")
    assert down["type"] == "keyDown"
    assert down["key"] == "a"
    assert down["code"] == "KeyA"
    assert down["windowsVirtualKeyCode"] == 65
    assert down["text"] == "a"
    assert down["modifiers"] == 0
    assert up == {"type": "keyUp", "key": "a", "code": "KeyA", "windowsVirtualKeyCode": 65, "modifiers": 0}


def test_build_key_events_uppercase_letter_implicit_shift():
    down, up = _key_events("A")
    assert down["key"] == "A"
    assert down["code"] == "KeyA"
    assert down["windowsVirtualKeyCode"] == 65
    assert down["text"] == "A"
    assert down["modifiers"] == 8
    assert up["modifiers"] == 8
    assert up["key"] == "A"


def test_build_key_events_digit():
    down, up = _key_events("7")
    assert down["key"] == "7"
    assert down["code"] == "Digit7"
    assert down["windowsVirtualKeyCode"] == 55
    assert down["text"] == "7"
    assert down["modifiers"] == 0
    assert up["code"] == "Digit7"


def test_build_key_events_shifted_symbol_has_implicit_shift():
    down, up = _key_events("!")
    assert down["type"] == "keyDown"
    assert down["key"] == "!"
    assert down["text"] == "!"
    assert down["modifiers"] == 8
    assert "code" not in down
    assert "windowsVirtualKeyCode" not in down
    assert up["modifiers"] == 8
    assert "code" not in up


def test_build_key_events_unicode_char_has_text_only():
    down, up = _key_events("é")
    assert down["key"] == "é"
    assert down["text"] == "é"
    assert "code" not in down
    assert "windowsVirtualKeyCode" not in down
    assert up["type"] == "keyUp"
    assert up["key"] == "é"


def test_build_key_events_control_a_combo():
    events = _key_events("Control+A")
    assert [e["type"] for e in events] == ["rawKeyDown", "rawKeyDown", "keyUp", "keyUp"]
    control_down, a_down, a_up, control_up = events
    assert control_down == {
        "type": "rawKeyDown",
        "key": "Control",
        "code": "ControlLeft",
        "windowsVirtualKeyCode": 17,
        "modifiers": 2,
    }
    assert a_down["key"] == "a"
    assert a_down["code"] == "KeyA"
    assert a_down["windowsVirtualKeyCode"] == 65
    assert a_down["modifiers"] == 2
    assert "text" not in a_down
    assert a_up["key"] == "a"
    assert a_up["code"] == "KeyA"
    assert a_up["modifiers"] == 2
    assert control_up["key"] == "Control"
    assert control_up["modifiers"] == 0


def test_build_key_events_control_uppercase_letter_is_unshifted():
    events = _key_events("Control+Z")
    assert [e["key"] for e in events] == ["Control", "z", "z", "Control"]
    assert [e["modifiers"] for e in events] == [2, 2, 2, 0]
    assert events[1]["code"] == "KeyZ"
    assert events[1]["windowsVirtualKeyCode"] == 90
    assert "text" not in events[1]


def test_build_key_events_ctrl_lowercase_alias():
    events = _key_events("ctrl+a")
    assert len(events) == 4
    assert events[0]["key"] == "Control"
    assert events[1]["modifiers"] == 2
    assert "text" not in events[1]


def test_build_key_events_shift_tab():
    events = _key_events("Shift+Tab")
    assert [e["type"] for e in events] == ["rawKeyDown", "rawKeyDown", "keyUp", "keyUp"]
    shift_down, tab_down, tab_up, shift_up = events
    assert shift_down["key"] == "Shift"
    assert shift_down["code"] == "ShiftLeft"
    assert shift_down["windowsVirtualKeyCode"] == 16
    assert shift_down["modifiers"] == 8
    assert tab_down["key"] == "Tab"
    assert tab_down["modifiers"] == 8
    assert "text" not in tab_down
    assert tab_up["modifiers"] == 8
    assert shift_up["modifiers"] == 0


def test_build_key_events_control_shift_letter():
    events = _key_events("Control+Shift+z")
    assert [e["key"] for e in events] == ["Control", "Shift", "Z", "Z", "Shift", "Control"]
    assert [e["modifiers"] for e in events] == [2, 10, 10, 10, 2, 0]
    main_down = events[2]
    assert main_down["type"] == "rawKeyDown"
    assert main_down["code"] == "KeyZ"
    assert main_down["windowsVirtualKeyCode"] == 90
    assert "text" not in main_down


def test_build_key_events_alt_arrow_left():
    events = _key_events("Alt+ArrowLeft")
    assert [e["key"] for e in events] == ["Alt", "ArrowLeft", "ArrowLeft", "Alt"]
    assert events[0]["code"] == "AltLeft"
    assert events[0]["windowsVirtualKeyCode"] == 18
    assert events[0]["modifiers"] == 1
    assert events[1]["modifiers"] == 1
    assert events[1]["type"] == "rawKeyDown"
    assert "text" not in events[1]
    assert events[3]["modifiers"] == 0


def test_build_key_events_meta_c():
    events = _key_events("Meta+C")
    assert events[0]["key"] == "Meta"
    assert events[0]["code"] == "MetaLeft"
    assert events[0]["windowsVirtualKeyCode"] == 91
    assert events[0]["modifiers"] == 4
    assert events[1]["key"] == "c"
    assert events[1]["modifiers"] == 4
    assert "text" not in events[1]


def test_build_key_events_control_enter_is_shortcut_without_text():
    events = _key_events("Control+Enter")
    assert [e["key"] for e in events] == ["Control", "Enter", "Enter", "Control"]
    assert events[1]["type"] == "rawKeyDown"
    assert "text" not in events[1]
    assert events[1]["modifiers"] == 2


def test_build_key_events_control_plus_symbol():
    events = _key_events("Control++")
    assert [e["key"] for e in events] == ["Control", "+", "+", "Control"]
    assert events[1]["modifiers"] == 10
    assert "text" not in events[1]
    assert events[2]["key"] == "+"


def test_build_key_events_duplicate_modifier_deduped():
    events = _key_events("Control+Control+A")
    assert [e["key"] for e in events] == ["Control", "a", "a", "Control"]
    assert len(events) == 4


def test_build_key_events_shift_plus_shifted_symbol():
    events = _key_events("Shift+!")
    assert events[1]["key"] == "!"
    assert events[1]["modifiers"] == 8
    assert events[1]["text"] == "!"


def test_build_key_events_modifier_only_raises():
    with pytest.raises(BrowserError):
        _key_events("Control")


def test_build_key_events_unknown_modifier_message():
    with pytest.raises(BrowserError) as ctx:
        _key_events("Hyper+A")
    assert "Unknown modifier" in str(ctx.value)
    assert "Hyper" in str(ctx.value)


def test_build_key_events_unsupported_key_message():
    with pytest.raises(BrowserError) as ctx:
        _key_events("Bogus")
    assert "Unsupported key" in str(ctx.value)


@pytest.mark.parametrize(
    "spec",
    [
        None,
        123,
        1.5,
        b"a",
        [],
        {},
        "",
        "Foo",
        "ab",
        "F13",
        "Hyper+A",
        "Control+",
        "+A",
        "Control+Shift+",
        "Control+Alt+Foo",
        "Control+Shift",
    ],
)
def test_build_key_events_rejects_invalid_specs(spec):
    with pytest.raises(BrowserError):
        _key_events(spec)


# ---------------------------------------------------------------------------
# Constructed page scripts
# ---------------------------------------------------------------------------


def test_click_expression_json_encodes_selector():
    selector = "x'); alert(1); //\"</script>"
    expression = click_expression(selector)
    assert json.dumps(selector) in expression
    assert browser._SELECTOR_TOKEN not in expression
    assert "document.querySelector(" in expression
    assert "getBoundingClientRect" in expression
    assert expression.count(json.dumps(selector)) == 1


def test_type_expression_json_encodes_selector():
    selector = 'input[name="q"]'
    expression = type_expression(selector)
    assert json.dumps(selector) in expression
    assert browser._SELECTOR_TOKEN not in expression
    assert "isContentEditable" in expression
    assert "setSelectionRange" in expression


def test_nav_marker_expression_embeds_token_as_json():
    expression = nav_marker_expression("abc123")
    assert '"abc123"' in expression
    assert "__RESKYDIVE_TOKEN__" not in expression
    assert "window.__reskydiveNavToken" in expression


def test_nav_marker_expression_escapes_quotes():
    token = 'a"b\\c'
    expression = nav_marker_expression(token)
    assert json.dumps(token) in expression


def test_nav_poll_expression_reports_ready_state():
    expression = nav_poll_expression()
    assert "document.readyState" in expression
    assert "__reskydiveNavToken" in expression


def test_snapshot_script_has_expected_markers():
    assert "reskydive:snapshot" in browser._SNAPSHOT_JS
    assert "MAX_ELEMENTS" in browser._SNAPSHOT_JS
    assert "TEXT_LIMIT" in browser._SNAPSHOT_JS
    assert "document.body" in browser._SNAPSHOT_JS


# ---------------------------------------------------------------------------
# BrowserSandbox construction (no browser process)
# ---------------------------------------------------------------------------


def test_constants():
    assert ACTIONS == ("open", "snapshot", "click", "type", "press", "screenshot", "wait", "close")
    assert BROWSER_ENV_VAR == "RESKYDIVE_BROWSER_PATH"
    assert MAX_URL_LENGTH == 2048
    assert MAX_TEXT_CHARS == 8000
    assert MAX_INTERACTIVE_ELEMENTS == 40
    assert MAX_SELECTOR_LENGTH == 1000
    assert MAX_TYPE_TEXT == 10000
    assert MAX_WAIT_MS == 10000
    assert browser.PNG_SIGNATURE == b"\x89PNG\r\n\x1a\n"


def test_sandbox_constructor_allocates_unique_session_dirs(tmp_path):
    first = BrowserSandbox(tmp_path)
    second = BrowserSandbox(str(tmp_path))
    assert first.session_id != second.session_id
    assert len(first.session_id) == 16
    int(first.session_id, 16)
    assert first.session_dir == (tmp_path / "browser" / first.session_id).resolve()
    assert second.session_dir.parent == (tmp_path / "browser").resolve()
    assert first.profile_dir is None
    assert first.resolved_executable is None
    assert first.uses_no_sandbox is False
    assert first.is_running is False
    assert first.headless is True
    assert first.timeout_s == 20.0


def test_sandbox_constructor_is_lazy(tmp_path):
    sandbox = BrowserSandbox(tmp_path)
    assert not (tmp_path / "browser").exists()
    assert not sandbox.session_dir.exists()


def test_sandbox_constructor_accepts_options(tmp_path):
    sandbox = BrowserSandbox(tmp_path, executable="C:/browser.exe", headless=False, timeout_s=5)
    assert sandbox.headless is False
    assert sandbox.timeout_s == 5.0
    assert not (tmp_path / "browser").exists()


@pytest.mark.parametrize("data_dir", [None, "", "   ", "\t\n"])
def test_sandbox_constructor_rejects_bad_data_dir(data_dir):
    with pytest.raises(ValueError) as ctx:
        BrowserSandbox(data_dir)
    assert "data_dir" in str(ctx.value)


@pytest.mark.parametrize(
    "timeout", [0, -1, -0.5, float("nan"), float("inf"), float("-inf"), True, False, "5", None, []]
)
def test_sandbox_constructor_rejects_bad_timeout(tmp_path, timeout):
    with pytest.raises(ValueError) as ctx:
        BrowserSandbox(tmp_path, timeout_s=timeout)
    assert "timeout_s" in str(ctx.value)


@pytest.mark.parametrize("executable", [123, 4.5, ["chrome"], {"a": 1}, True])
def test_sandbox_constructor_rejects_bad_executable_type(tmp_path, executable):
    with pytest.raises(ValueError) as ctx:
        BrowserSandbox(tmp_path, executable=executable)
    assert "executable" in str(ctx.value)


def test_sandbox_constructor_accepts_path_executable(tmp_path):
    sandbox = BrowserSandbox(tmp_path, executable=Path("C:/browser.exe"))
    assert isinstance(sandbox, BrowserSandbox)


def test_sandbox_session_dir_is_under_data_dir_browser(tmp_path):
    sandbox = BrowserSandbox(tmp_path)
    sandbox._ensure_session_dir()
    assert sandbox.session_dir.is_dir()
    assert sandbox.session_dir.parent == (tmp_path / "browser").resolve()


def test_sandbox_profile_dir_sequence(tmp_path):
    sandbox = BrowserSandbox(tmp_path)
    first = sandbox._next_profile_dir()
    second = sandbox._next_profile_dir()
    assert first == sandbox.session_dir / "profile-1"
    assert second == sandbox.session_dir / "profile-2"


# ---------------------------------------------------------------------------
# CDP connection with an in-process fake WebSocket
# ---------------------------------------------------------------------------


class FakeWS:
    """Minimal stand-in for a websockets client connection."""

    def __init__(self):
        self._queue: asyncio.Queue[object] = asyncio.Queue()
        self.sent: list[str] = []
        self.closed = False
        self.close_calls = 0
        self.send_error: Exception | None = None

    async def send(self, data):
        if self.send_error is not None:
            raise self.send_error
        self.sent.append(data)

    def feed(self, payload):
        if not isinstance(payload, (str, bytes)):
            payload = json.dumps(payload)
        self._queue.put_nowait(payload)

    def end(self):
        self._queue.put_nowait(None)

    def fail_with(self, error):
        self._queue.put_nowait(error)

    async def close(self):
        self.closed = True
        self.close_calls += 1
        self._queue.put_nowait(None)

    def __aiter__(self):
        return self

    async def __anext__(self):
        item = await self._queue.get()
        if item is None:
            raise StopAsyncIteration
        if isinstance(item, BaseException):
            raise item
        return item


async def _wait_for(predicate, timeout=2.0):
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not predicate():
        if loop.time() > deadline:
            raise AssertionError("condition was not satisfied in time")
        await asyncio.sleep(0.005)


class CDPConnectionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.ws = FakeWS()
        self.conn = CDPConnection(self.ws, timeout_s=1.0)
        self.conn._start_reader()

    async def asyncTearDown(self):
        await self.conn.close()

    async def test_send_roundtrip_and_wire_format(self):
        task = asyncio.create_task(
            self.conn.send("Runtime.evaluate", {"expression": "1+1"}, session_id="S1", timeout=0.5)
        )
        await _wait_for(lambda: self.ws.sent)
        assert json.loads(self.ws.sent[0]) == {
            "id": 1,
            "method": "Runtime.evaluate",
            "params": {"expression": "1+1"},
            "sessionId": "S1",
        }
        self.ws.feed({"id": 1, "result": {"result": {"value": 2}}})
        self.assertEqual(await task, {"result": {"value": 2}})
        self.assertEqual(self.conn._pending, {})

    async def test_send_without_params_or_session_omits_them(self):
        task = asyncio.create_task(self.conn.send("Browser.getVersion"))
        await _wait_for(lambda: self.ws.sent)
        assert json.loads(self.ws.sent[0]) == {"id": 1, "method": "Browser.getVersion"}
        self.ws.feed({"id": 1, "result": {"product": "Chrome"}})
        self.assertEqual(await task, {"product": "Chrome"})

    async def test_sequential_ids_increment(self):
        first = asyncio.create_task(self.conn.send("A.one"))
        await _wait_for(lambda: self.ws.sent)
        second = asyncio.create_task(self.conn.send("B.two"))
        await _wait_for(lambda: len(self.ws.sent) == 2)
        assert [json.loads(s)["id"] for s in self.ws.sent] == [1, 2]
        self.ws.feed({"id": 1, "result": {"a": 1}})
        self.ws.feed({"id": 2, "result": {"b": 2}})
        self.assertEqual(await first, {"a": 1})
        self.assertEqual(await second, {"b": 2})

    async def test_out_of_order_responses_route_by_id(self):
        first = asyncio.create_task(self.conn.send("A.one"))
        second = asyncio.create_task(self.conn.send("B.two"))
        await _wait_for(lambda: len(self.ws.sent) == 2)
        self.ws.feed({"id": 2, "result": {"two": True}})
        self.ws.feed({"id": 1, "result": {"one": True}})
        self.assertEqual(await first, {"one": True})
        self.assertEqual(await second, {"two": True})

    async def test_error_response_becomes_browser_error(self):
        task = asyncio.create_task(self.conn.send("Page.navigate", {"url": "http://x/"}))
        await _wait_for(lambda: self.ws.sent)
        self.ws.feed({"id": 1, "error": {"code": -32000, "message": "No frame with given id"}})
        with self.assertRaises(BrowserError) as ctx:
            await task
        self.assertEqual(str(ctx.exception), "CDP command Page.navigate failed: No frame with given id (code -32000)")

    async def test_error_response_without_code(self):
        task = asyncio.create_task(self.conn.send("X.y"))
        await _wait_for(lambda: self.ws.sent)
        self.ws.feed({"id": 1, "error": {"message": "boom"}})
        with self.assertRaises(BrowserError) as ctx:
            await task
        self.assertEqual(str(ctx.exception), "CDP command X.y failed: boom")

    async def test_error_message_defaults_and_is_bounded(self):
        task = asyncio.create_task(self.conn.send("X.y"))
        await _wait_for(lambda: self.ws.sent)
        self.ws.feed({"id": 1, "error": {"message": "e" * 500}})
        with self.assertRaises(BrowserError) as ctx:
            await task
        self.assertIn("e" * 300, str(ctx.exception))
        self.assertNotIn("e" * 301, str(ctx.exception))

    async def test_result_not_dict_becomes_empty_dict(self):
        task = asyncio.create_task(self.conn.send("X.y"))
        await _wait_for(lambda: self.ws.sent)
        self.ws.feed({"id": 1, "result": "oops"})
        self.assertEqual(await task, {})

    async def test_missing_result_becomes_empty_dict(self):
        task = asyncio.create_task(self.conn.send("X.y"))
        await _wait_for(lambda: self.ws.sent)
        self.ws.feed({"id": 1})
        self.assertEqual(await task, {})

    async def test_events_are_dispatched_with_params_and_session(self):
        events = []
        conn = CDPConnection(FakeWS(), timeout_s=1.0, on_event=lambda m, p, s: events.append((m, p, s)))
        conn._ws.feed({"method": "Runtime.consoleAPICalled", "params": {"type": "log"}, "sessionId": "S9"})
        conn._ws.feed({"method": "Page.loadEventFired"})
        conn._ws.feed({"method": "X.y", "params": "not-a-dict", "sessionId": 7})
        conn._start_reader()
        try:
            await _wait_for(lambda: len(events) == 3)
        finally:
            await conn.close()
        self.assertEqual(events[0], ("Runtime.consoleAPICalled", {"type": "log"}, "S9"))
        self.assertEqual(events[1], ("Page.loadEventFired", {}, None))
        self.assertEqual(events[2], ("X.y", {}, None))

    async def test_event_handler_exception_does_not_break_reader(self):
        calls = []

        def handler(method, params, session):
            calls.append(method)
            if method == "Boom":
                raise RuntimeError("handler failed")

        conn = CDPConnection(FakeWS(), timeout_s=1.0, on_event=handler)
        conn._start_reader()
        try:
            task = asyncio.create_task(conn.send("X.y"))
            await _wait_for(lambda: conn._ws.sent)
            conn._ws.feed({"method": "Boom"})
            conn._ws.feed({"method": "After"})
            conn._ws.feed({"id": 1, "result": {"ok": True}})
            self.assertEqual(await task, {"ok": True})
            await _wait_for(lambda: calls == ["Boom", "After"])
            self.assertFalse(conn.closed)
        finally:
            await conn.close()

    async def test_garbage_frames_are_ignored(self):
        for index, garbage in enumerate(
            ["not json", "[]", "42", '"text"', "null", '{"id": "not-int", "result": {}}'], start=1
        ):
            task = asyncio.create_task(self.conn.send("X.y"))
            await _wait_for(lambda: len(self.ws.sent) >= index)
            msg_id = json.loads(self.ws.sent[-1])["id"]
            self.ws.feed(garbage)
            self.ws.feed({"id": msg_id, "result": {"ok": True}})
            self.assertEqual(await task, {"ok": True})

    async def test_non_utf8_bytes_frame_is_ignored(self):
        task = asyncio.create_task(self.conn.send("X.y"))
        await _wait_for(lambda: self.ws.sent)
        self.ws.feed(b"\xff\xfe\x00")
        self.ws.feed({"id": 1, "result": {"ok": True}})
        self.assertEqual(await task, {"ok": True})

    async def test_utf8_bytes_response_is_accepted(self):
        task = asyncio.create_task(self.conn.send("X.y"))
        await _wait_for(lambda: self.ws.sent)
        self.ws.feed(json.dumps({"id": 1, "result": {"text": "中文"}}).encode("utf-8"))
        self.assertEqual(await task, {"text": "中文"})

    async def test_unknown_response_id_is_ignored(self):
        task = asyncio.create_task(self.conn.send("X.y"))
        await _wait_for(lambda: self.ws.sent)
        self.ws.feed({"id": 99, "result": {"stale": True}})
        self.ws.feed({"result": {"no-id": True}})
        self.ws.feed({"id": 1, "result": {"ok": True}})
        self.assertEqual(await task, {"ok": True})

    async def test_reader_end_fails_pending_requests(self):
        task = asyncio.create_task(self.conn.send("X.y"))
        await _wait_for(lambda: self.ws.sent)
        self.ws.end()
        with self.assertRaises(BrowserError) as ctx:
            await task
        self.assertEqual(str(ctx.exception), "Browser connection was lost.")
        await _wait_for(lambda: self.conn.closed)
        with self.assertRaises(BrowserError) as ctx2:
            await self.conn.send("X.y")
        self.assertEqual(str(ctx2.exception), "Browser is not connected.")

    async def test_reader_exception_fails_pending_requests(self):
        task = asyncio.create_task(self.conn.send("X.y"))
        await _wait_for(lambda: self.ws.sent)
        self.ws.fail_with(RuntimeError("socket exploded"))
        with self.assertRaises(BrowserError) as ctx:
            await task
        self.assertEqual(str(ctx.exception), "Browser connection was lost.")
        await _wait_for(lambda: self.conn.closed)

    async def test_send_timeout_message_and_pending_cleanup(self):
        conn = CDPConnection(FakeWS(), timeout_s=0.05)
        conn._start_reader()
        try:
            with self.assertRaises(BrowserError) as ctx:
                await conn.send("Slow.command")
            self.assertEqual(str(ctx.exception), "Browser command Slow.command timed out after 0.05s.")
            self.assertEqual(conn._pending, {})
            task = asyncio.create_task(conn.send("Next.command"))
            await _wait_for(lambda: conn._ws.sent)
            conn._ws.feed({"id": 2, "result": {"ok": True}})
            self.assertEqual(await task, {"ok": True})
        finally:
            await conn.close()

    async def test_explicit_timeout_overrides_connection_timeout(self):
        conn = CDPConnection(FakeWS(), timeout_s=10.0)
        conn._start_reader()
        try:
            with self.assertRaises(BrowserError) as ctx:
                await conn.send("Slow.command", timeout=0.05)
            self.assertEqual(str(ctx.exception), "Browser command Slow.command timed out after 0.05s.")
        finally:
            await conn.close()

    async def test_send_failure_aborts_connection(self):
        self.ws.send_error = OSError("broken pipe")
        with self.assertRaises(BrowserError) as ctx:
            await self.conn.send("X.y")
        self.assertEqual(str(ctx.exception), "Failed to send CDP command X.y: broken pipe")
        self.assertTrue(self.conn.closed)
        self.assertEqual(self.conn._pending, {})
        with self.assertRaises(BrowserError) as ctx2:
            await self.conn.send("X.z")
        self.assertEqual(str(ctx2.exception), "Browser is not connected.")

    async def test_close_fails_pending_and_is_idempotent(self):
        task = asyncio.create_task(self.conn.send("X.y"))
        await _wait_for(lambda: self.ws.sent)
        await self.conn.close()
        with self.assertRaises(BrowserError) as ctx:
            await task
        self.assertEqual(str(ctx.exception), "Browser connection was closed.")
        self.assertTrue(self.ws.closed)
        calls = self.ws.close_calls
        await self.conn.close()
        self.assertEqual(self.ws.close_calls, calls)
        self.assertTrue(self.conn.closed)

    async def test_close_before_any_request(self):
        conn = CDPConnection(FakeWS(), timeout_s=1.0)
        await conn.close()
        await conn.close()
        self.assertTrue(conn.closed)

    async def test_connect_failure_message(self):
        with mock.patch.object(browser, "_ws_connect", new=mock.AsyncMock(side_effect=OSError("connection refused"))):
            with self.assertRaises(BrowserError) as ctx:
                await CDPConnection.connect("ws://127.0.0.1:9/devtools/browser/x", timeout_s=1.0)
        self.assertEqual(str(ctx.exception), "Could not connect to the browser DevTools socket: connection refused")

    async def test_connect_passes_bounded_websocket_options(self):
        ws = FakeWS()
        calls = []

        async def fake_connect(url, **kwargs):
            calls.append((url, kwargs))
            return ws

        with mock.patch.object(browser, "_ws_connect", new=fake_connect):
            conn = await CDPConnection.connect("ws://127.0.0.1:9222/devtools/browser/x", timeout_s=2.5)
        try:
            self.assertEqual(calls[0][0], "ws://127.0.0.1:9222/devtools/browser/x")
            self.assertEqual(
                calls[0][1],
                {
                    "open_timeout": 2.5,
                    "close_timeout": 1.0,
                    "max_size": browser.MAX_CDP_MESSAGE_BYTES,
                    "ping_interval": None,
                },
            )
            self.assertFalse(conn.closed)
            task = asyncio.create_task(conn.send("X.y"))
            await _wait_for(lambda: ws.sent)
            ws.feed({"id": 1, "result": {"ok": True}})
            self.assertEqual(await task, {"ok": True})
        finally:
            await conn.close()


class CDPLoopbackTests(unittest.IsolatedAsyncioTestCase):
    async def test_real_loopback_websocket_roundtrip(self):
        from websockets.asyncio.server import serve

        received = []

        async def handler(websocket):
            raw = await websocket.recv()
            message = json.loads(raw)
            received.append(message)
            await websocket.send(json.dumps({"id": message["id"], "result": {"product": "FakeChrome"}}))

        server = await serve(handler, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        conn = None
        try:
            conn = await CDPConnection.connect(f"ws://127.0.0.1:{port}/devtools/browser/test", timeout_s=2.0)
            result = await conn.send("Browser.getVersion", {"x": 1}, session_id="S1")
            self.assertEqual(result, {"product": "FakeChrome"})
            self.assertEqual(
                received,
                [{"id": 1, "method": "Browser.getVersion", "params": {"x": 1}, "sessionId": "S1"}],
            )
        finally:
            if conn is not None:
                await conn.close()
            server.close()
            await server.wait_closed()
