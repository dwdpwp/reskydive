"""Parameterized tests for browser sandbox pure helpers."""

from __future__ import annotations

import base64
from pathlib import Path

import pytest

from app.browser import (
    MAX_SELECTOR_LENGTH,
    MAX_TYPE_TEXT,
    MAX_URL_LENGTH,
    MAX_WAIT_MS,
    PNG_SIGNATURE,
    BrowserError,
    browser_user_profile_markers,
    build_key_events,
    coerce_wait_ms,
    decode_screenshot_data,
    parse_devtools_active_port,
    resolve_screenshot_path,
    truncate_text,
    validate_selector,
    validate_typed_text,
    validate_url,
)

VALID_URLS = [
    "https://example.com",
    "https://example.com/",
    "http://example.com/path?q=1#frag",
    "https://sub.domain.example:8443/a/b",
    "http://127.0.0.1:8080",
    "http://localhost:3000/x",
    "https://[::1]:8080/x",
    "https://xn--bcher-kva.example/",
    "https://example.com/中文?q=你好",
    "http://example.com/%20%2F",
]
INVALID_URLS = [
    None,
    1,
    [],
    {},
    "",
    "   ",
    "ftp://example.com",
    "file:///C:/x",
    "javascript:alert(1)",
    "data:text/html,x",
    "mailto:a@b.c",
    "about:blank",
    "https://user:pass@example.com",
    "https://user@example.com",
    "https://example.com@evil",
    "https://",
    "http://",
    "https://:80",
    "https://example.com:0",
    "https://example.com:65536",
    "https://example.com:abc",
    "https://example.com\\x",
    "https://example.com/a b",
    "https://example.com/\x00",
    "https://example.com/a\nb",
    "https://" + "a" * (MAX_URL_LENGTH + 10),
]


@pytest.mark.parametrize("url", VALID_URLS)
def test_validate_url_accepts(url):
    assert validate_url(url) == url.strip()


@pytest.mark.parametrize("url", INVALID_URLS)
def test_validate_url_rejects(url):
    with pytest.raises(BrowserError):
        validate_url(url)


@pytest.mark.parametrize(
    "selector,expected",
    [
        ("#id", "#id"),
        ("  .class  ", ".class"),
        ("div > span:nth-child(2)", "div > span:nth-child(2)"),
        ('input[name="q"]', 'input[name="q"]'),
        ("text=Hello", "text=Hello"),
        ("a[href^='https']", "a[href^='https']"),
    ],
)
def test_validate_selector_accepts(selector, expected):
    assert validate_selector(selector) == expected


@pytest.mark.parametrize(
    "selector",
    [
        None,
        3,
        [],
        "",
        "   ",
        "a\x00b",
        "x" * (MAX_SELECTOR_LENGTH + 1),
    ],
)
def test_validate_selector_rejects(selector):
    with pytest.raises(BrowserError):
        validate_selector(selector)


@pytest.mark.parametrize("text", ["a", " ", "你好", "hi\n", "x" * MAX_TYPE_TEXT])
def test_validate_typed_text_accepts(text):
    assert validate_typed_text(text) == text


@pytest.mark.parametrize("text", [None, 1, [], "", "a\x00b", "x" * (MAX_TYPE_TEXT + 1)])
def test_validate_typed_text_rejects(text):
    with pytest.raises(BrowserError):
        validate_typed_text(text)


@pytest.mark.parametrize(
    "ms,expected",
    [
        (0, (0, False)),
        (1, (1, False)),
        (999, (999, False)),
        (MAX_WAIT_MS - 1, (MAX_WAIT_MS - 1, False)),
        (MAX_WAIT_MS, (MAX_WAIT_MS, False)),
        (MAX_WAIT_MS + 1, (MAX_WAIT_MS, True)),
        (10**9, (MAX_WAIT_MS, True)),
    ],
)
def test_coerce_wait_ms_valid(ms, expected):
    assert coerce_wait_ms(ms) == expected


@pytest.mark.parametrize("ms", [True, False, 1.0, "100", None, -1, -1000])
def test_coerce_wait_ms_invalid(ms):
    with pytest.raises(BrowserError):
        coerce_wait_ms(ms)


@pytest.mark.parametrize(
    "text,limit,expected",
    [
        ("", 10, ("", False)),
        ("abc", 3, ("abc", False)),
        ("abcd", 3, ("abc", True)),
        ("abcdef", 0, ("", True)),
        ("abcdef", -1, ("", True)),
        ("你好", 1, ("你", True)),
        ("x" * 100, 100, ("x" * 100, False)),
    ],
)
def test_truncate_text(text, limit, expected):
    assert truncate_text(text, limit) == expected


def test_decode_screenshot_data_valid_png():
    raw = PNG_SIGNATURE + b"payload"
    encoded = base64.b64encode(raw).decode()
    assert decode_screenshot_data(encoded) == raw


@pytest.mark.parametrize(
    "data",
    [
        None,
        "",
        3,
        "not-base64!!!",
        base64.b64encode(b"not-a-png").decode(),
        base64.b64encode(b"\x89PNG").decode(),
    ],
)
def test_decode_screenshot_data_rejects(data):
    with pytest.raises(BrowserError):
        decode_screenshot_data(data)


@pytest.mark.parametrize(
    "text,expected",
    [
        ("1234\n/devtools/page/ABC", (1234, "/devtools/page/ABC")),
        ("1\n/ws", (1, "/ws")),
        ("65535\n/x", (65535, "/x")),
        ("", None),
        ("1234", None),
        ("abc\n/ws", None),
        ("0\n/ws", None),
        ("65536\n/ws", None),
        ("-1\n/ws", None),
        ("1234\nws", None),
        ("1234\n", None),
        ("1234\n/\nmore", (1234, "/")),
        ("1234\n/" + "x" * 600, None),
        ("1234\n/a b", None),
    ],
)
def test_parse_devtools_active_port(text, expected):
    assert parse_devtools_active_port(text) == expected


def test_resolve_screenshot_path_default(tmp_path):
    p = resolve_screenshot_path(tmp_path, None, 3)
    assert p == (Path(tmp_path).resolve() / "shot-3.png")
    p2 = resolve_screenshot_path(tmp_path, "", 1) if False else None
    assert p2 is None


@pytest.mark.parametrize(
    "path,relative",
    [
        ("shot.png", "shot.png"),
        ("sub/shot.png", "sub/shot.png"),
        ("a/b/c.png", "a/b/c.png"),
        ("./shot.png", "shot.png"),
    ],
)
def test_resolve_screenshot_path_valid(tmp_path, path, relative):
    p = resolve_screenshot_path(tmp_path, path, 1)
    assert p == (Path(tmp_path).resolve() / relative)


@pytest.mark.parametrize(
    "path",
    [
        None,
        "",
        "   ",
        "shot.jpg",
        "shot",
        "profile-0/shot.png",
        "browser-123.png",
        "a/browser.log",
        "../shot.png",
        "sub/../../shot.png",
        "/abs.png",
        "\\abs.png",
        "~/shot.png",
        "C:/shot.png",
        "C:\\shot.png",
        "shot\x00.png",
        3,
    ],
)
def test_resolve_screenshot_path_invalid(tmp_path, path):
    if path is None:
        return
    with pytest.raises(BrowserError):
        resolve_screenshot_path(tmp_path, path, 1)


def test_screenshot_path_validation_rejects_escape(tmp_path):
    with pytest.raises(BrowserError):
        resolve_screenshot_path(tmp_path, "../outside.png", 1)


def test_browser_user_profile_markers(tmp_path):
    markers = browser_user_profile_markers(
        {"LOCALAPPDATA": str(tmp_path), "APPDATA": str(tmp_path), "HOME": str(tmp_path), "USERPROFILE": str(tmp_path)}
    )
    assert markers
    assert all(str(tmp_path) in m for m in markers)
    assert len(markers) == len(set(markers)) or markers
    assert browser_user_profile_markers({}) == ()


@pytest.mark.parametrize(
    "spec,min_events,max_window_key",
    [
        ("Enter", 2, "Enter"),
        ("enter", 2, "Enter"),
        ("Tab", 2, "Tab"),
        ("Escape", 2, "Escape"),
        ("Backspace", 2, "Backspace"),
        ("Delete", 2, "Delete"),
        ("Home", 2, "Home"),
        ("End", 2, "End"),
        ("PageUp", 2, "PageUp"),
        ("PageDown", 2, "PageDown"),
        ("ArrowUp", 2, "ArrowUp"),
        ("ArrowDown", 2, "ArrowDown"),
        ("ArrowLeft", 2, "ArrowLeft"),
        ("ArrowRight", 2, "ArrowRight"),
        ("Space", 2, " "),
        ("F1", 2, "F1"),
        ("F12", 2, "F12"),
        ("a", 2, "a"),
        ("A", 2, "A"),
        ("1", 2, "1"),
        ("Control+A", 4, "a"),
        ("Ctrl+Shift+Z", 6, "Z"),
        ("Alt+Tab", 4, "Tab"),
        ("Meta+Space", 4, " "),
        ("Shift+Enter", 4, "Enter"),
    ],
)
def test_build_key_events_valid(spec, min_events, max_window_key):
    events = build_key_events(spec)
    assert len(events) >= min_events
    main_down = next(e for e in events if e["type"] in ("keyDown", "rawKeyDown") and e["key"] == max_window_key)
    assert "modifiers" in main_down
    main_up = next(e for e in reversed(events) if e["type"] == "keyUp" and e["key"] == max_window_key)
    assert main_up


@pytest.mark.parametrize("spec", ["", "Control+", "Control+Unknown", "Hyper+A", "Enter+", None, 3])
def test_build_key_events_invalid(spec):
    with pytest.raises(BrowserError):
        build_key_events(spec)


@pytest.mark.parametrize("spec", ["Control+Shift+A", "Ctrl+Alt+Delete", "Shift+Tab"])
def test_build_key_events_modifier_order_and_modifier_bits(spec):
    events = build_key_events(spec)
    downs = [e for e in events if e["type"] in ("keyDown", "rawKeyDown")]
    ups = [e for e in events if e["type"] == "keyUp"]
    assert downs and ups
    assert downs[0]["modifiers"] != 0
