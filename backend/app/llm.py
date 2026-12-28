"""LLM access for Reskydive Brain.

OpenAI-compatible chat/completions client with multimodal (image) content, SSE
streaming with graceful fallback, one retry, and a deterministic offline fake
mode (``RESKYDIVE_FAKE_LLM=1``) used by unit tests and e2e runs.

Fake mode script (optional): set ``RESKYDIVE_FAKE_SCRIPT`` to a JSON file::

    {
      "fast": ["say \\"hi\\"\\ndone \\"ok\\"", "done \\"ok\\""],
      "slow": ["{\\"task_completed\\": true, \\"should_continue\\": false, \\"next_action_plan\\": \\"\\"}"],
      "plan": ["{\\"tool_calls\\": []}"],
      "memory": ["[]"]
    }

or ``{"calls": [{"label": "fast", "content": "..."}, ...]}`` (unlabeled items
are consumed in call order).  Per-label lists are consumed in order and the
last item repeats.  Nothing in this module ever logs an API key.
"""

from __future__ import annotations

import uuid
import asyncio
import base64
import json
import logging
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, AsyncIterator, Callable

import httpx

log = logging.getLogger("reskydive.llm")

FAKE_ENV = "RESKYDIVE_FAKE_LLM"
FAKE_SCRIPT_ENV = "RESKYDIVE_FAKE_SCRIPT"

DEFAULT_FAKE_FAST = [
    'say "好的，我来帮你。"\nclick 640 360\ndone "完成"',
    'done "完成"',
]
DEFAULT_FAKE_SLOW = ['{"task_completed": true, "should_continue": false, "next_action_plan": ""}']
DEFAULT_FAKE_PLAN = ['{"tool_calls": []}']
DEFAULT_FAKE_MEMORY = ["[]"]
DEFAULT_FAKE_WATCH = ['{"notify": false, "say": ""}']


class LLMError(Exception):
    """Any failure talking to the LLM. ``status`` is the HTTP status if any."""

    def __init__(self, message: str, status: int | None = None, retryable: bool = False) -> None:
        super().__init__(message)
        self.status = status
        self.retryable = retryable


@dataclass
class LLMResponse:
    content: str = ""
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    streamed: bool = False


def env_flag(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in ("1", "true", "yes", "on")


def is_fake_mode() -> bool:
    return env_flag(FAKE_ENV)


def data_uri(jpeg: bytes) -> str:
    return "data:image/jpeg;base64," + base64.b64encode(jpeg).decode("ascii")


def image_part(jpeg: bytes) -> dict[str, Any]:
    return {"type": "image_url", "image_url": {"url": data_uri(jpeg), "detail": "auto"}}


def text_part(text: str) -> dict[str, Any]:
    return {"type": "text", "text": text}


def user_content(text: str, jpegs: list[bytes] | None = None) -> Any:
    """Build OpenAI multimodal content. Plain text unless images are present."""
    if not jpegs:
        return text
    parts: list[dict[str, Any]] = [text_part(text)]
    for jpeg in jpegs:
        try:
            parts.append(image_part(jpeg))
        except Exception:
            pass
    return parts


# ---------------------------------------------------------------------------
# SSE parsing
# ---------------------------------------------------------------------------


def _accumulate_tool_calls(acc: dict[int, dict[str, str]], deltas: list[dict[str, Any]]) -> None:
    for i, delta in enumerate(deltas):
        if not isinstance(delta, dict):
            continue
        idx = delta.get("index", i)
        try:
            idx = int(idx)
        except (TypeError, ValueError):
            idx = i
        slot = acc.setdefault(idx, {"name": "", "arguments": ""})
        fn = delta.get("function") or {}
        if isinstance(fn, dict):
            if fn.get("name"):
                slot["name"] = str(fn["name"])
            if fn.get("arguments"):
                args = fn["arguments"]
                if isinstance(args, str):
                    slot["arguments"] += args
                elif isinstance(args, dict):
                    slot["arguments"] += json.dumps(args, ensure_ascii=False)


def _finalize_tool_calls(acc: dict[int, dict[str, str]]) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []
    for idx in sorted(acc.keys()):
        slot = acc[idx]
        if not slot.get("name"):
            continue
        args_raw = slot.get("arguments", "")
        args: Any = args_raw
        try:
            args = json.loads(args_raw) if args_raw.strip() else {}
        except ValueError:
            args = args_raw
        calls.append({"name": slot["name"], "arguments": args})
    return calls


def parse_nonstream_body(body: Any) -> LLMResponse:
    if not isinstance(body, dict):
        raise LLMError("LLM 返回了非 JSON 对象")
    if body.get("error"):
        err = body["error"]
        msg = err.get("message") if isinstance(err, dict) else str(err)
        raise LLMError(f"LLM 返回错误：{msg}")
    choices = body.get("choices") or []
    if not choices:
        raise LLMError("LLM 返回空 choices")
    message = choices[0].get("message") or {}
    content = message.get("content")
    if isinstance(content, list):
        content = "".join(
            str(p.get("text", "")) for p in content if isinstance(p, dict) and p.get("type") == "text"
        )
    calls_raw = message.get("tool_calls") or []
    calls: list[dict[str, Any]] = []
    if isinstance(calls_raw, list):
        for i, c in enumerate(calls_raw):
            if not isinstance(c, dict):
                continue
            fn = c.get("function") or {}
            name = fn.get("name") if isinstance(fn, dict) else None
            if not name:
                continue
            args_raw = fn.get("arguments") if isinstance(fn, dict) else ""
            args: Any = args_raw
            try:
                args = json.loads(args_raw) if isinstance(args_raw, str) and args_raw.strip() else (args_raw or {})
            except ValueError:
                pass
            calls.append({"name": str(name), "arguments": args})
    return LLMResponse(content=str(content or ""), tool_calls=calls, streamed=False)


def _extract_sse_data(line: str) -> str | None:
    line = line.strip()
    if not line:
        return None
    if line.startswith(":"):
        return None
    if line.startswith("data:"):
        return line[5:].strip()
    if line.startswith("event:") or line.startswith("id:") or line.startswith("retry:"):
        return None
    return line  # some gateways emit bare JSON lines


# ---------------------------------------------------------------------------
# Fake backend
# ---------------------------------------------------------------------------


class FakeBackend:
    """Deterministic offline responses for tests/e2e (no network)."""

    def __init__(self, script_spec: Any = None) -> None:
        self._script_path: str = str(script_spec or os.environ.get(FAKE_SCRIPT_ENV, "") or "").strip()
        self._loaded_mtime: float | None = None
        self._label_items: dict[str, list[dict[str, Any]]] = {}
        self._unlabeled: list[dict[str, Any]] = []
        self._defaults_active = False
        self._default_items: dict[str, list[dict[str, Any]]] = self._build_defaults()
        self._counters: dict[str, int] = {}
        self._global_counter = 0
        self.calls: list[dict[str, Any]] = []
        self._load_script(reload_only_if_changed=True)

    # -- script handling ---------------------------------------------------

    def _parse_item(self, raw: Any) -> dict[str, Any] | None:
        if isinstance(raw, str):
            return {"label": None, "content": raw}
        if isinstance(raw, dict):
            label = raw.get("label")
            label = str(label).strip().lower() if label else None
            content = raw.get("content", raw.get("text", ""))
            item = {"label": label, "content": str(content) if content is not None else ""}
            if isinstance(raw.get("tool_calls"), list):
                item["tool_calls"] = raw["tool_calls"]
            return item
        return None

    def _load_script(self, reload_only_if_changed: bool = False) -> None:
        if not self._script_path:
            if self._label_items or self._unlabeled or self._defaults_active:
                return
            self._defaults()
            return
        path = Path(self._script_path)
        try:
            mtime = path.stat().st_mtime
        except OSError:
            if not self._defaults_active:
                self._defaults()
            return
        if reload_only_if_changed and self._loaded_mtime == mtime and (
            self._label_items or self._unlabeled or self._defaults_active
        ):
            return
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            log.warning("fake LLM script unreadable (%s); using defaults", exc)
            if not self._defaults_active:
                self._defaults()
            return
        label_items: dict[str, list[dict[str, Any]]] = {}
        unlabeled: list[dict[str, Any]] = []
        raw_items: list[Any] = []
        if isinstance(data, list):
            raw_items = data
        elif isinstance(data, dict):
            if isinstance(data.get("calls"), list):
                raw_items = data["calls"]
            else:
                for label in ("fast", "slow", "reflect", "plan", "memory", "watch"):
                    seq = data.get(label)
                    if isinstance(seq, str):
                        seq = [seq]
                    if isinstance(seq, list):
                        for entry in seq:
                            item = self._parse_item(entry)
                            if item is not None:
                                item["label"] = label
                                label_items.setdefault(label, []).append(item)
        for entry in raw_items:
            item = self._parse_item(entry)
            if item is None:
                continue
            if item["label"]:
                label_items.setdefault(item["label"], []).append(item)
            else:
                unlabeled.append(item)
        self._label_items = label_items
        self._unlabeled = unlabeled
        self._defaults_active = False
        self._counters = {}
        self._global_counter = 0
        self._loaded_mtime = mtime
        if not label_items and not unlabeled:
            self._defaults()

    def _build_defaults(self) -> dict[str, list[dict[str, Any]]]:
        return {
            "fast": [{"label": "fast", "content": s} for s in DEFAULT_FAKE_FAST],
            "slow": [{"label": "slow", "content": s} for s in DEFAULT_FAKE_SLOW],
            "reflect": [{"label": "reflect", "content": s} for s in DEFAULT_FAKE_SLOW],
            "plan": [{"label": "plan", "content": s} for s in DEFAULT_FAKE_PLAN],
            "memory": [{"label": "memory", "content": s} for s in DEFAULT_FAKE_MEMORY],
            "watch": [{"label": "watch", "content": s} for s in DEFAULT_FAKE_WATCH],
        }

    def _defaults(self) -> None:
        self._label_items = {}
        self._unlabeled = []
        self._defaults_active = True
        self._counters = {}
        self._global_counter = 0

    def _infer_label(self, messages: list[dict[str, Any]]) -> str:
        for m in messages:
            if m.get("role") != "system":
                continue
            content = m.get("content")
            if isinstance(content, list):
                content = " ".join(str(p.get("text", "")) for p in content if isinstance(p, dict))
            text = str(content or "")
            low = text.lower()
            if "task_completed" in low or "reflection" in low or "反思" in text:
                return "slow"
            if "available tools" in low or "tool_calls" in low or "计划工具" in text:
                return "plan"
            if "json array" in low and ("memor" in low or "记忆" in text):
                return "memory"
            if "watcher" in low or ('"notify"' in low and "condition" in low):
                return "watch"
            break
        return "fast"

    def _pick(self, label: str) -> dict[str, Any]:
        items = self._label_items.get(label)
        if items:
            n = self._counters.get("l:" + label, 0)
            self._counters["l:" + label] = n + 1
            return items[min(n, len(items) - 1)]
        if self._unlabeled:
            n = self._global_counter
            self._global_counter = n + 1
            return self._unlabeled[min(n, len(self._unlabeled) - 1)]
        defaults = self._default_items.get(label) or self._default_items.get("fast") or [{"label": label, "content": ""}]
        n = self._counters.get("d:" + label, 0)
        self._counters["d:" + label] = n + 1
        return defaults[min(n, len(defaults) - 1)]

    def next_response(self, messages: list[dict[str, Any]], label: str | None = None) -> LLMResponse:
        self._load_script(reload_only_if_changed=True)
        use_label = (label or "").strip().lower() or self._infer_label(messages)
        if use_label == "slow" and not self._label_items.get("slow") and self._label_items.get("reflect"):
            use_label = "reflect"
        elif use_label == "reflect" and not self._label_items.get("reflect") and self._label_items.get("slow"):
            use_label = "slow"
        item = self._pick(use_label)
        content = str(item.get("content", ""))
        calls = item.get("tool_calls") if isinstance(item.get("tool_calls"), list) else []
        self.calls.append({"label": use_label, "content": content})
        return LLMResponse(content=content, tool_calls=list(calls), streamed=False)


# ---------------------------------------------------------------------------
# Client
# ---------------------------------------------------------------------------


class LLMClient:
    """Thin async client around an OpenAI-compatible ``/chat/completions``."""

    MAX_RETRIES = 1  # one retry after the first failure

    def __init__(self, config: Any, fake_backend: FakeBackend | None = None) -> None:
        self.config = config
        self.fake = is_fake_mode()
        self.fake_backend = fake_backend or (FakeBackend() if self.fake else None)
        self._gateway_session = "ses_reskydive_" + uuid.uuid4().hex[:16]

    # -- request shape -----------------------------------------------------

    def _settings(self) -> dict[str, Any]:
        cfg = self.config.get() if hasattr(self.config, "get") else {}
        llm = cfg.get("llm", {}) if isinstance(cfg, dict) else {}
        return llm

    def _payload(
        self, messages: list[dict[str, Any]], max_tokens: int, stream: bool, label: str | None = None
    ) -> dict[str, Any]:
        llm = self._settings()
        # Thinking models (e.g. deepseek-v4.1-flash) spend their output budget on
        # reasoning_content before emitting content; with a small max_tokens the
        # content comes back empty.  Action loops and short JSON helpers therefore
        # disable thinking explicitly; only the reflection ("slow") call keeps
        # low-effort thinking and gets a generous token budget.
        effort = str(llm.get("reasoningEffort") or "").strip()
        if label == "fast":
            effort = "none"
        elif label == "slow":
            effort = effort or "low"
            max_tokens = max(int(max_tokens), 2048)
        elif not effort:
            effort = "none"
        payload: dict[str, Any] = {
            "model": llm.get("model") or "deepseek-v4.1-flash",
            "messages": messages,
            "max_tokens": int(max_tokens),
            "stream": bool(stream),
        }
        if effort and effort != "none":
            payload["reasoning_effort"] = effort
        else:
            payload["reasoning_effort"] = "none"
        return payload

    def _headers(self) -> dict[str, str]:
        llm = self._settings()
        key = str(llm.get("apiKey") or "").strip()
        if not key:
            raise LLMError("未配置 LLM API Key，请在设置中填写。")
        headers = {
            "Authorization": f"Bearer {key}",
            "Content-Type": "application/json",
            "Accept": "text/event-stream, application/json",
        }
        llm = self._settings()
        base = str(llm.get("baseUrl") or "").lower()
        if "opencode.ai" in base or key.startswith("oc_sk_"):
            # The opencode.ai inference gateway requires a stable session header.
            headers["x-opencode-session"] = self._gateway_session
            headers["X-SkyDive-Session-Id"] = self._gateway_session
        return headers

    def _endpoint(self) -> str:
        llm = self._settings()
        base = str(llm.get("baseUrl") or "").rstrip("/")
        if not base:
            raise LLMError("未配置 LLM Base URL。")
        if base.endswith("/chat/completions"):
            return base
        return base + "/chat/completions"

    def _timeout(self) -> httpx.Timeout:
        llm = self._settings()
        try:
            total = float(llm.get("timeoutS") or 120)
        except (TypeError, ValueError):
            total = 120.0
        return httpx.Timeout(total, connect=min(15.0, total))

    # -- public API --------------------------------------------------------

    async def complete(
        self,
        messages: list[dict[str, Any]],
        *,
        max_tokens: int = 768,
        label: str | None = None,
    ) -> LLMResponse:
        """Non-streaming completion (used for reflection, planning, memory)."""
        if self.fake and self.fake_backend is not None:
            return self.fake_backend.next_response(messages, label)
        headers = self._headers()
        url = self._endpoint()
        payload = self._payload(messages, max_tokens, stream=False, label=label)
        last_err: Exception | None = None
        for attempt in range(self.MAX_RETRIES + 1):
            try:
                async with httpx.AsyncClient(timeout=self._timeout()) as client:
                    resp = await client.post(url, headers=headers, json=payload)
                if resp.status_code != 200:
                    snippet = resp.text[:300].replace("\n", " ")
                    err = LLMError(
                        f"LLM 请求失败（HTTP {resp.status_code}）：{snippet}",
                        status=resp.status_code,
                        retryable=resp.status_code >= 500 or resp.status_code == 429,
                    )
                    if err.retryable and attempt < self.MAX_RETRIES:
                        last_err = err
                        await asyncio.sleep(0.6)
                        continue
                    raise err
                try:
                    body = resp.json()
                except ValueError as exc:
                    raise LLMError("LLM 返回内容不是合法 JSON") from exc
                result = parse_nonstream_body(body)
                log.info("LLM complete ok model=%s chars=%d", payload["model"], len(result.content))
                return result
            except LLMError:
                raise
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                last_err = exc
                if attempt < self.MAX_RETRIES:
                    await asyncio.sleep(0.6)
                    continue
                raise LLMError(f"LLM 网络错误：{type(exc).__name__}") from exc
        raise LLMError(f"LLM 请求失败：{last_err}")

    async def stream(
        self,
        messages: list[dict[str, Any]],
        *,
        max_tokens: int = 768,
        label: str | None = None,
        on_delta: Callable[[str], Any] | None = None,
    ) -> LLMResponse:
        """Streaming completion. Yields content via ``on_delta`` (may be async).

        Falls back to the non-streaming endpoint on HTTP or SSE problems, and
        retries once on transient failures.
        """
        if self.fake and self.fake_backend is not None:
            result = self.fake_backend.next_response(messages, label)
            text = result.content
            if on_delta is not None and text:
                # emit in a few pieces so partial transcript logic is exercised
                size = max(1, len(text) // 4)
                for i in range(0, len(text), size):
                    await _call_cb(on_delta, text[i : i + size])
                    await asyncio.sleep(0)
            return LLMResponse(content=text, tool_calls=result.tool_calls, streamed=True)

        headers = self._headers()
        url = self._endpoint()
        payload = self._payload(messages, max_tokens, stream=True, label=label)
        use_stream = True
        last_err: Exception | None = None
        for attempt in range(self.MAX_RETRIES + 1):
            content = ""
            tool_acc: dict[int, dict[str, str]] = {}
            try:
                async with httpx.AsyncClient(timeout=self._timeout()) as client:
                    if use_stream:
                        async with client.stream("POST", url, headers=headers, json=payload) as resp:
                            ctype = resp.headers.get("content-type", "").lower()
                            if resp.status_code != 200:
                                body = (await resp.aread())[:300].decode("utf-8", "replace").replace("\n", " ")
                                err = LLMError(
                                    f"LLM 请求失败（HTTP {resp.status_code}）：{body}",
                                    status=resp.status_code,
                                    retryable=resp.status_code >= 500 or resp.status_code == 429,
                                )
                                if resp.status_code in (400, 404, 405, 422):
                                    # gateway may not support stream=true: fall back once
                                    use_stream = False
                                    last_err = err
                                    continue
                                if err.retryable and attempt < self.MAX_RETRIES:
                                    last_err = err
                                    await asyncio.sleep(0.6)
                                    continue
                                raise err
                            if "text/event-stream" not in ctype:
                                # gateway ignored stream=true and returned plain JSON
                                raw = await resp.aread()
                                try:
                                    result = parse_nonstream_body(json.loads(raw.decode("utf-8", "replace")))
                                except LLMError:
                                    raise
                                except Exception as exc:
                                    raise LLMError("LLM 返回内容无法解析") from exc
                                if on_delta is not None and result.content:
                                    await _call_cb(on_delta, result.content)
                                result.streamed = False
                                return result
                            saw_payload = False
                            async for line in resp.aiter_lines():
                                data = _extract_sse_data(line)
                                if data is None:
                                    continue
                                if data == "[DONE]":
                                    break
                                try:
                                    obj = json.loads(data)
                                except ValueError:
                                    continue
                                saw_payload = True
                                if isinstance(obj, dict) and obj.get("error"):
                                    emsg = obj["error"].get("message") if isinstance(obj["error"], dict) else str(obj["error"])
                                    raise LLMError(f"LLM 流式返回错误：{emsg}")
                                choices = obj.get("choices") if isinstance(obj, dict) else None
                                if not choices:
                                    continue
                                first = choices[0] or {}
                                delta = first.get("delta") or first.get("message") or {}
                                if not isinstance(delta, dict):
                                    continue
                                piece = delta.get("content")
                                if isinstance(piece, list):
                                    piece = "".join(
                                        str(p.get("text", "")) for p in piece if isinstance(p, dict) and p.get("type") == "text"
                                    )
                                if piece:
                                    piece = str(piece)
                                    content += piece
                                    if on_delta is not None:
                                        await _call_cb(on_delta, piece)
                                if delta.get("tool_calls"):
                                    _accumulate_tool_calls(tool_acc, delta["tool_calls"])
                            if not saw_payload and not content:
                                # empty SSE stream — try non-stream endpoint (counts as retry)
                                if attempt < self.MAX_RETRIES or use_stream:
                                    use_stream = False
                                    last_err = LLMError("LLM 流式响应为空")
                                    continue
                            result = LLMResponse(content=content, tool_calls=_finalize_tool_calls(tool_acc), streamed=True)
                            log.info("LLM stream ok model=%s chars=%d", payload["model"], len(content))
                            return result
                    else:
                        resp = await client.post(url, headers=headers, json={**payload, "stream": False})
                        if resp.status_code != 200:
                            snippet = resp.text[:300].replace("\n", " ")
                            raise LLMError(
                                f"LLM 请求失败（HTTP {resp.status_code}）：{snippet}",
                                status=resp.status_code,
                                retryable=resp.status_code >= 500 or resp.status_code == 429,
                            )
                        try:
                            result = parse_nonstream_body(resp.json())
                        except LLMError:
                            raise
                        except Exception as exc:
                            raise LLMError("LLM 返回内容无法解析") from exc
                        if on_delta is not None and result.content:
                            await _call_cb(on_delta, result.content)
                        return result
            except LLMError as exc:
                if exc.retryable and attempt < self.MAX_RETRIES and exc.status is not None:
                    last_err = exc
                    await asyncio.sleep(0.6)
                    continue
                raise
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                last_err = exc
                if attempt < self.MAX_RETRIES:
                    await asyncio.sleep(0.6)
                    continue
                raise LLMError(f"LLM 网络错误：{type(exc).__name__}") from exc
            except httpx.HTTPError as exc:
                last_err = exc
                if attempt < self.MAX_RETRIES:
                    await asyncio.sleep(0.6)
                    continue
                raise LLMError(f"LLM 请求错误：{type(exc).__name__}") from exc
        raise LLMError(f"LLM 请求失败：{type(last_err).__name__ if last_err else 'unknown'}")


async def _call_cb(cb: Callable[[str], Any], text: str) -> None:
    try:
        res = cb(text)
        if asyncio.iscoroutine(res):
            await res
    except Exception:
        log.exception("LLM delta callback failed")


# ---------------------------------------------------------------------------
# Higher-level helpers shared by agent/server
# ---------------------------------------------------------------------------


def parse_json_loose(text: str) -> Any:
    """Parse JSON from a model reply, tolerating code fences / surrounding prose."""
    raw = (text or "").strip()
    if not raw:
        raise ValueError("empty")
    if raw.startswith("```"):
        lines = raw.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip().startswith("```"):
            lines = lines[:-1]
        raw = "\n".join(lines).strip()
    try:
        return json.loads(raw)
    except ValueError:
        pass
    # find first {...} or [...] block by bracket matching
    for opener, closer in (("{", "}"), ("[", "]")):
        start = raw.find(opener)
        if start < 0:
            continue
        depth = 0
        in_str = False
        esc = False
        for i in range(start, len(raw)):
            ch = raw[i]
            if in_str:
                if esc:
                    esc = False
                elif ch == "\\":
                    esc = True
                elif ch == '"':
                    in_str = False
                continue
            if ch == '"':
                in_str = True
            elif ch == opener:
                depth += 1
            elif ch == closer:
                depth -= 1
                if depth == 0:
                    try:
                        return json.loads(raw[start : i + 1])
                    except ValueError:
                        break
    raise ValueError("no json found")


def parse_tool_calls(response: LLMResponse) -> list[dict[str, Any]]:
    """Normalize tool calls from native ``tool_calls`` or JSON content."""
    calls: list[dict[str, Any]] = []
    for c in response.tool_calls or []:
        if isinstance(c, dict) and c.get("name"):
            calls.append({"name": str(c["name"]), "arguments": c.get("arguments", {})})
    if calls:
        return calls
    try:
        data = parse_json_loose(response.content)
    except ValueError:
        return []
    raw_calls: Any = None
    if isinstance(data, dict):
        raw_calls = data.get("tool_calls", data.get("tools", data.get("calls")))
    elif isinstance(data, list):
        raw_calls = data
    if not isinstance(raw_calls, list):
        return []
    for c in raw_calls:
        if not isinstance(c, dict):
            continue
        name = c.get("name") or c.get("tool") or (c.get("function") or {}).get("name")
        args = c.get("arguments", c.get("args", c.get("parameters", (c.get("function") or {}).get("arguments"))))
        if not name:
            continue
        if isinstance(args, str):
            try:
                args = json.loads(args)
            except ValueError:
                args = {}
        if not isinstance(args, dict):
            args = {}
        calls.append({"name": str(name), "arguments": args})
    return calls
