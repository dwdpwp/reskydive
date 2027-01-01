"""Multi-protocol LLM access for Reskydive Brain.

One async client covers three wire protocols:

* ``chat`` -- OpenAI-compatible ``/chat/completions`` (the historical default):
  SSE streaming with graceful non-stream fallback, retries on 429/5xx/network
  errors, multimodal (image) content, and native tool calling.
* ``openai-responses`` -- OpenAI Responses API (``POST <base>/responses``):
  system/developer messages become ``instructions``; user/assistant/tool
  messages are converted to ``input`` items; tools become flat function tools;
  SSE events ``response.output_text.delta`` / ``response.function_call_arguments.*``
  / ``response.completed`` are supported.
* ``gemini`` -- Google Gemini ``generateContent`` /
  ``streamGenerateContent?alt=sse`` with ``x-goog-api-key`` auth,
  ``systemInstruction``, ``inlineData`` images, ``functionDeclarations`` tools
  and ``functionCall`` parts.

Protocol selection (``config.llm.protocol``):

* explicit ``chat`` / ``responses`` / ``openai-responses`` / ``gemini`` wins;
* ``auto`` (also used when the field is missing) detects Gemini from a
  ``generativelanguage.googleapis.com`` host, a ``:generateContent`` /
  ``:streamGenerateContent`` path, or ``provider`` in ``google``/``gemini``;
  a base URL whose path ends in ``/responses`` selects the Responses API;
  everything else (including a bare ``https://api.openai.com/v1``) stays on
  ``chat`` -- api.openai.com is never silently routed to ``/responses``.

``config.llm.provider`` only supplies a default base URL when ``baseUrl`` is
empty (see ``PROVIDER_PRESETS``) and provider-specific headers; an explicit
``baseUrl`` always wins.  A configured API key is only ever sent to the
resolved base URL (with Gemini's key in ``x-goog-api-key`` instead of
``Authorization``).  Request bodies, headers and keys are never logged, and
error snippets are truncated and redacted.

Fake mode (``RESKYDIVE_FAKE_LLM=1`` or an injected ``FakeBackend``) never
touches the network.  Fake script (optional): set ``RESKYDIVE_FAKE_SCRIPT`` to
a JSON file::

    {
      "fast": ["say \\"hi\\"\\ndone \\"ok\\"", "done \\"ok\\""],
      "slow": ["{\\"task_completed\\": true, \\"should_continue\\": false, \\"next_action_plan\\": \\"\\"}"],
      "plan": ["{\\"tool_calls\\": []}"],
      "memory": ["[]"]
    }

or ``{"calls": [{"label": "fast", "content": "..."}, ...]}`` (unlabeled items
are consumed in call order).  Per-label lists are consumed in order and the
last item repeats.  Script items may carry ``tool_calls`` in either the flat
``{"name", "arguments"}`` shape or the OpenAI native shape; both are
normalized to the OpenAI chat shape on ``LLMResponse.tool_calls``.

Backwards compatible public helpers: ``LLMError``, ``LLMResponse``,
``FakeBackend``, ``is_fake_mode``, ``data_uri``, ``image_part``, ``text_part``,
``user_content``, ``parse_json_loose``, ``parse_tool_calls``, ``LLMClient``
(constructor ``LLMClient(config, fake_backend=None)`` with ``.fake``,
``.fake_backend``, ``_gateway_session``).
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import math
import os
import re
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable
from urllib.parse import unquote_to_bytes, urlsplit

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

#: Default base URLs used only when ``llm.baseUrl`` is empty.
PROVIDER_PRESETS: dict[str, str] = {
    "openai": "https://api.openai.com/v1",
    "google": "https://generativelanguage.googleapis.com/v1beta",
    "openrouter": "https://openrouter.ai/api/v1",
    "deepseek": "https://api.deepseek.com/v1",
    "ollama": "http://127.0.0.1:11434/v1",
    "lmstudio": "http://127.0.0.1:1234/v1",
    "vercel": "https://ai-gateway.vercel.sh/v1",
    # "trustedrouter" and "custom" intentionally have no preset: the user must
    # provide an explicit baseUrl so a key is never sent to a guessed host.
}

_KNOWN_PROVIDERS = {
    "custom",
    "openai",
    "google",
    "openrouter",
    "trustedrouter",
    "vercel",
    "deepseek",
    "ollama",
    "lmstudio",
}

_OPENROUTER_REFERER = "https://reskydive.app"
_OPENROUTER_TITLE = "Reskydive"

_TOOL_DECL_ERROR_RE = re.compile(
    r"(?i)\b(tools?|tool_choice|tool_calls?|functions?|function_call|function_declarations?|tool_config|toolconfig)\b"
)

#: Gemini finishReason values that mean the candidate produced nothing usable.
_GEMINI_BLOCK_FINISH = (
    "SAFETY",
    "RECITATION",
    "BLOCKLIST",
    "PROHIBITED_CONTENT",
    "SPII",
    "IMAGE_SAFETY",
    "IMAGE_PROHIBITED_CONTENT",
    "IMAGE_RECITATION",
)

_TIMEOUT_DEFAULT_S = 120.0
_TIMEOUT_MIN_S = 5.0
_TIMEOUT_MAX_S = 600.0


class LLMError(Exception):
    """Any failure talking to the LLM.

    ``status`` is the HTTP status code when there was one.  ``kind`` is a coarse
    category (``http``/``rate_limit``/``server``/``network``/``protocol``/
    ``config``) and ``tool_error`` marks 400/422 responses that complain about
    the tool declarations (so callers can distinguish them from generic errors
    and streaming never silently retries without tools).
    """

    def __init__(
        self,
        message: str,
        status: int | None = None,
        retryable: bool = False,
        *,
        kind: str | None = None,
        tool_error: bool = False,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.retryable = retryable
        self.kind = kind or ("http" if status is not None else None)
        self.tool_error = bool(tool_error)


@dataclass
class LLMResponse:
    """One LLM completion.

    ``tool_calls`` always uses the OpenAI chat shape
    ``{"id", "type": "function", "function": {"name", "arguments"(JSON string)}}``.
    """

    content: str = ""
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    streamed: bool = False


class _StreamUnsupported(Exception):
    """Internal: the streaming request failed in a way worth retrying non-stream."""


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
# Small shared helpers
# ---------------------------------------------------------------------------


def _new_call_id() -> str:
    return "call_" + uuid.uuid4().hex[:16]


def _as_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _redact(text: str, *secrets: str | None) -> str:
    """Remove known secret values (API keys) from a message before surfacing it."""
    out = str(text or "")
    for secret in secrets:
        if secret:
            out = out.replace(str(secret), "***")
    return out


def _snippet(text: Any, limit: int = 300) -> str:
    """Single-line, length-bounded excerpt of an error body."""
    raw = str(text or "")
    compact = " ".join(raw.replace("\r", " ").replace("\n", " ").split())
    if len(compact) > limit:
        compact = compact[:limit]
    return compact


def _error_text(err: Any) -> str:
    if isinstance(err, dict):
        msg = err.get("message")
        if msg not in (None, ""):
            return _snippet(str(msg), 300)
        try:
            return _snippet(json.dumps(err, ensure_ascii=False, default=str), 300)
        except (TypeError, ValueError):
            return "unknown error"
    return _snippet(str(err), 300)


def _looks_like_tool_declaration_error(text: str) -> bool:
    return bool(_TOOL_DECL_ERROR_RE.search(str(text or "")))


def _http_error(
    status_code: int,
    body_text: Any,
    *,
    key: str | None = None,
    prefix: str = "LLM 请求失败",
) -> LLMError:
    raw = str(body_text or "")
    snippet = _snippet(_redact(raw, key), 300)
    retryable = status_code >= 500 or status_code == 429
    tool_error = status_code in (400, 422) and _looks_like_tool_declaration_error(raw)
    if tool_error:
        kind = "tool_declaration"
    elif status_code == 429:
        kind = "rate_limit"
    elif status_code >= 500:
        kind = "server"
    else:
        kind = "http"
    return LLMError(
        f"{prefix}（HTTP {status_code}）：{snippet}",
        status=status_code,
        retryable=retryable,
        kind=kind,
        tool_error=tool_error,
    )


def _arguments_to_str(args: Any) -> str:
    """Normalize tool-call arguments to a JSON string."""
    if args is None:
        return "{}"
    if isinstance(args, str):
        return args if args.strip() else "{}"
    try:
        return json.dumps(args, ensure_ascii=False)
    except (TypeError, ValueError):
        return "{}"


def _arguments_to_dict(args: Any) -> dict[str, Any]:
    """Normalize tool-call arguments to a dict (best effort for flat helpers)."""
    if isinstance(args, dict):
        return args
    if isinstance(args, str) and args.strip():
        try:
            parsed = json.loads(args)
        except ValueError:
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return {}


def _normalize_tool_call(raw: Any) -> dict[str, Any] | None:
    """Normalize a tool call from any supported provider to the OpenAI shape.

    Accepts OpenAI chat native calls (``function.name/arguments``), flat
    ``{"name", "arguments"}`` dicts, Responses ``function_call`` items
    (``call_id``/``name``/``arguments``) and Gemini ``functionCall`` parts.
    Returns ``None`` when no name can be determined.  Missing ids are
    generated so callers can always correlate tool results.
    """
    if not isinstance(raw, dict):
        return None
    name = ""
    args_value: Any = None
    fn = raw.get("function")
    fc = raw.get("functionCall")
    if isinstance(fc, dict):
        name = str(fc.get("name") or "")
        args_value = fc.get("args", fc.get("arguments"))
    elif isinstance(fn, dict):
        name = str(fn.get("name") or "")
        args_value = fn.get("arguments", fn.get("args"))
    else:
        name = str(raw.get("name") or raw.get("tool") or "")
        args_value = raw.get("arguments", raw.get("args", raw.get("parameters")))
    if not name:
        return None
    call_id = raw.get("id") or raw.get("call_id") or raw.get("callId") or ""
    if not call_id:
        call_id = _new_call_id()
    return {
        "id": str(call_id),
        "type": "function",
        "function": {"name": name, "arguments": _arguments_to_str(args_value)},
    }


def _normalize_tool_calls(raw_calls: Any) -> list[dict[str, Any]]:
    if not isinstance(raw_calls, (list, tuple)):
        return []
    calls: list[dict[str, Any]] = []
    for raw in raw_calls:
        normalized = _normalize_tool_call(raw)
        if normalized is not None:
            calls.append(normalized)
    return calls


async def _call_cb(cb: Callable[[Any], Any], value: Any) -> None:
    try:
        res = cb(value)
        if asyncio.iscoroutine(res):
            await res
    except Exception:
        log.exception("LLM callback failed")


async def _emit_final_tool_calls(emit_tool: Callable[[dict[str, Any]], Any], calls: list[dict[str, Any]]) -> None:
    for i, call in enumerate(calls or []):
        fn = call.get("function") if isinstance(call, dict) else None
        if not isinstance(fn, dict):
            continue
        await emit_tool(
            {
                "index": i,
                "id": str(call.get("id") or ""),
                "name": str(fn.get("name") or ""),
                "arguments_delta": str(fn.get("arguments") or ""),
                "final": True,
            }
        )


# ---------------------------------------------------------------------------
# Chat completions: SSE helpers and non-stream parser
# ---------------------------------------------------------------------------


def _accumulate_tool_calls(
    acc: dict[int, dict[str, str]],
    deltas: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Merge OpenAI ``delta.tool_calls`` fragments into ``acc``.

    Returns one event per fragment for optional ``on_tool_delta`` reporting.
    """
    events: list[dict[str, Any]] = []
    for i, delta in enumerate(deltas):
        if not isinstance(delta, dict):
            continue
        idx = delta.get("index", i)
        try:
            idx = int(idx)
        except (TypeError, ValueError):
            idx = i
        slot = acc.setdefault(idx, {"id": "", "name": "", "arguments": ""})
        cid = delta.get("id")
        if cid and not slot["id"]:
            slot["id"] = str(cid)
        fn = delta.get("function") or {}
        name = ""
        args_piece = ""
        if isinstance(fn, dict):
            if fn.get("name"):
                name = str(fn["name"])
                slot["name"] = name
            raw_args = fn.get("arguments")
            if raw_args not in (None, ""):
                if isinstance(raw_args, str):
                    args_piece = raw_args
                elif isinstance(raw_args, dict):
                    args_piece = json.dumps(raw_args, ensure_ascii=False)
                slot["arguments"] += args_piece
        event = {
            "index": idx,
            "id": slot["id"],
            "name": name or slot["name"],
            "arguments_delta": args_piece,
        }
        events.append(event)
    return events


def _finalize_tool_calls(acc: dict[int, dict[str, str]]) -> list[dict[str, Any]]:
    """Turn accumulated OpenAI stream fragments into native tool calls."""
    calls: list[dict[str, Any]] = []
    for idx in sorted(acc.keys()):
        slot = acc[idx]
        if not slot.get("name"):
            continue
        args_raw = slot.get("arguments", "")
        args_str = args_raw if str(args_raw).strip() else "{}"
        calls.append(
            {
                "id": slot.get("id") or _new_call_id(),
                "type": "function",
                "function": {"name": str(slot["name"]), "arguments": args_str},
            }
        )
    return calls


def parse_nonstream_body(body: Any) -> LLMResponse:
    """Parse an OpenAI-compatible ``/chat/completions`` JSON body."""
    if not isinstance(body, dict):
        raise LLMError("LLM 返回了非 JSON 对象")
    if body.get("error"):
        raise LLMError(f"LLM 返回错误：{_error_text(body['error'])}")
    choices = body.get("choices") or []
    if not isinstance(choices, list) or not choices:
        raise LLMError("LLM 返回空 choices")
    first = choices[0] if isinstance(choices[0], dict) else {}
    message = first.get("message") or {}
    if not isinstance(message, dict):
        message = {}
    content = message.get("content")
    if isinstance(content, list):
        content = "".join(
            str(p.get("text", ""))
            for p in content
            if isinstance(p, dict) and p.get("type") in ("text", "output_text") and p.get("text") is not None
        )
    calls = _normalize_tool_calls(message.get("tool_calls") or [])
    if not calls and message.get("function_call"):
        # Legacy OpenAI function_call shape (single call, no type wrapper).
        calls = _normalize_tool_calls([message["function_call"]])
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


async def _alines_from_text(text: str):
    for line in (text or "").splitlines():
        yield line


def _looks_like_sse(text: str) -> bool:
    for line in (text or "").splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        return stripped.startswith(("data:", "event:", ":", "id:", "retry:"))
    return False


# ---------------------------------------------------------------------------
# OpenAI Responses API helpers
# ---------------------------------------------------------------------------


def _content_to_text(content: Any) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for p in content:
            if isinstance(p, str):
                if p != "":
                    parts.append(p)
            elif (
                isinstance(p, dict)
                and p.get("type") in ("text", "input_text", "output_text")
                and p.get("text") is not None
            ):
                parts.append(str(p["text"]))
        return "\n".join(parts)
    if isinstance(content, dict):
        return _content_to_text([content])
    return str(content)


def _image_url_of(part: dict[str, Any]) -> str | None:
    raw = part.get("image_url")
    if isinstance(raw, dict):
        raw = raw.get("url")
    if isinstance(raw, str) and raw.strip():
        return raw
    return None


def _image_detail_of(part: dict[str, Any]) -> str | None:
    raw = part.get("image_url")
    detail = part.get("detail")
    if isinstance(raw, dict) and raw.get("detail"):
        detail = raw.get("detail")
    if isinstance(detail, str) and detail.strip():
        return detail
    return None


def _responses_content_parts(content: Any, role: str) -> list[dict[str, Any]]:
    """Convert message content to Responses API content parts."""
    text_type = "output_text" if role == "assistant" else "input_text"
    parts: list[dict[str, Any]] = []
    if content is None:
        return parts
    if isinstance(content, str):
        parts.append({"type": text_type, "text": content})
        return parts
    if isinstance(content, dict):
        content = [content]
    if not isinstance(content, list):
        parts.append({"type": text_type, "text": str(content)})
        return parts
    for p in content:
        if isinstance(p, str):
            parts.append({"type": text_type, "text": p})
            continue
        if not isinstance(p, dict):
            continue
        ptype = p.get("type")
        if ptype in ("text", "input_text", "output_text"):
            parts.append({"type": text_type, "text": str(p.get("text") or "")})
        elif ptype in ("image_url", "input_image") and role != "assistant":
            url = _image_url_of(p)
            if not url:
                continue
            item: dict[str, Any] = {"type": "input_image", "image_url": url}
            detail = _image_detail_of(p)
            if detail:
                item["detail"] = detail
            parts.append(item)
    return parts


def _messages_to_responses_input(messages: Any) -> tuple[str, list[dict[str, Any]]]:
    """Return ``(instructions, input_items)`` for the Responses API."""
    if not isinstance(messages, (list, tuple)):
        raise LLMError("消息格式无效")
    instructions: list[str] = []
    items: list[dict[str, Any]] = []
    for idx, m in enumerate(messages):
        if not isinstance(m, dict):
            continue
        role = str(m.get("role") or "user").strip().lower()
        content = m.get("content")
        if role in ("system", "developer"):
            text = _content_to_text(content).strip()
            if text:
                instructions.append(text)
            continue
        if role == "assistant":
            parts = _responses_content_parts(content, "assistant")
            has_text = any(str(p.get("text") or "").strip() for p in parts)
            if has_text:
                items.append({"type": "message", "role": "assistant", "content": parts})
            for call in _normalize_tool_calls(m.get("tool_calls") or []):
                items.append(
                    {
                        "type": "function_call",
                        "call_id": call["id"],
                        "name": call["function"]["name"],
                        "arguments": call["function"]["arguments"],
                    }
                )
            continue
        if role in ("tool", "function"):
            call_id = str(m.get("tool_call_id") or m.get("call_id") or m.get("id") or m.get("name") or f"call_{idx}")
            items.append(
                {
                    "type": "function_call_output",
                    "call_id": call_id,
                    "output": _content_to_text(content),
                }
            )
            continue
        parts = _responses_content_parts(content, "user")
        if not parts:
            parts = [{"type": "input_text", "text": ""}]
        items.append({"type": "message", "role": "user", "content": parts})
    return "\n\n".join(instructions), items


def _to_responses_tools(tools: Any) -> list[dict[str, Any]]:
    if not isinstance(tools, (list, tuple)):
        return []
    out: list[dict[str, Any]] = []
    for tool in tools:
        if not isinstance(tool, dict):
            continue
        if tool.get("type") == "function" and isinstance(tool.get("function"), dict):
            fn = tool["function"]
        elif tool.get("name"):
            fn = tool
        else:
            continue
        name = str(fn.get("name") or "").strip()
        if not name:
            continue
        params = fn.get("parameters")
        if not isinstance(params, dict):
            params = {"type": "object", "properties": {}}
        entry: dict[str, Any] = {
            "type": "function",
            "name": name,
            "description": str(fn.get("description") or ""),
            "parameters": params,
        }
        if "strict" in fn and fn["strict"] is not None:
            entry["strict"] = fn["strict"]
        out.append(entry)
    return out


def _to_responses_tool_choice(tool_choice: Any) -> Any:
    if isinstance(tool_choice, str):
        return tool_choice
    if isinstance(tool_choice, dict):
        if tool_choice.get("type") == "function":
            fn = tool_choice.get("function")
            if isinstance(fn, dict) and fn.get("name"):
                return {"type": "function", "name": str(fn["name"])}
            if tool_choice.get("name"):
                return {"type": "function", "name": str(tool_choice["name"])}
        return tool_choice
    return tool_choice


def _to_responses_response_format(response_format: Any) -> Any:
    """Responses uses ``text.format``; unwrap the chat ``json_schema`` wrapper."""
    if not isinstance(response_format, dict):
        return response_format
    if response_format.get("type") == "json_schema" and isinstance(response_format.get("json_schema"), dict):
        schema = response_format["json_schema"]
        out: dict[str, Any] = {"type": "json_schema"}
        for key in ("name", "schema", "strict", "description"):
            if key in schema:
                out[key] = schema[key]
        return out
    return response_format


def _responses_error_text(body: dict[str, Any]) -> str:
    err = body.get("error")
    if err:
        return _error_text(err)
    details = body.get("incomplete_details")
    if isinstance(details, dict) and details.get("reason"):
        return str(details["reason"])
    return "响应未完成"


def parse_responses_body(body: Any) -> LLMResponse:
    """Parse an OpenAI Responses API object (non-stream or final SSE payload)."""
    if not isinstance(body, dict):
        raise LLMError("LLM 返回了非 JSON 对象")
    if body.get("error"):
        raise LLMError(f"LLM 返回错误：{_error_text(body['error'])}")
    status = body.get("status")
    if status == "failed":
        raise LLMError(f"LLM 返回错误：{_responses_error_text(body)}")
    output = body.get("output")
    has_output_text = isinstance(body.get("output_text"), str)
    if output is not None and not isinstance(output, list):
        raise LLMError("LLM 返回了无效的 output")
    texts: list[str] = []
    calls: list[dict[str, Any]] = []
    if isinstance(output, list):
        for item in output:
            if not isinstance(item, dict):
                continue
            itype = item.get("type")
            if itype == "function_call":
                normalized = _normalize_tool_call(
                    {
                        "id": item.get("call_id") or item.get("id"),
                        "type": "function_call",
                        "name": item.get("name"),
                        "arguments": item.get("arguments"),
                        "call_id": item.get("call_id"),
                    }
                )
                if normalized is not None:
                    calls.append(normalized)
            elif itype == "message" or (itype is None and "content" in item):
                content = item.get("content")
                if isinstance(content, str):
                    texts.append(content)
                elif isinstance(content, list):
                    for part in content:
                        if not isinstance(part, dict):
                            continue
                        ptype = part.get("type")
                        if ptype in ("output_text", "text", "input_text") and part.get("text") is not None:
                            texts.append(str(part["text"]))
                        elif ptype == "refusal" and part.get("refusal"):
                            texts.append(str(part["refusal"]))
    content = "".join(texts)
    if not content and has_output_text:
        content = body["output_text"]
    if output is None and not has_output_text:
        raise LLMError("LLM 返回缺少 output")
    if isinstance(output, list) and not output and not content:
        raise LLMError("LLM 返回空 output")
    return LLMResponse(content=content, tool_calls=calls, streamed=False)


def _try_parse_responses_final(body: Any) -> LLMResponse | None:
    if not isinstance(body, dict):
        return None
    if body.get("error"):
        raise LLMError(f"LLM 流式返回错误：{_error_text(body['error'])}")
    if body.get("status") == "failed":
        raise LLMError(f"LLM 流式返回错误：{_responses_error_text(body)}")
    try:
        return parse_responses_body(body)
    except LLMError:
        return None


def _finalize_responses_tool_acc(tool_acc: dict[str, dict[str, str]]) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []
    for slot in tool_acc.values():
        if not slot.get("name"):
            continue
        args_raw = slot.get("arguments") or ""
        args_str = args_raw if args_raw.strip() else "{}"
        calls.append(
            {
                "id": slot.get("id") or _new_call_id(),
                "type": "function",
                "function": {"name": slot["name"], "arguments": args_str},
            }
        )
    return calls


# ---------------------------------------------------------------------------
# Gemini helpers
# ---------------------------------------------------------------------------


def _data_url_to_inline(url: str) -> dict[str, Any] | None:
    """Convert a ``data:<mime>;base64,<data>`` URL to a Gemini ``inlineData``."""
    if not isinstance(url, str) or not url.startswith("data:"):
        return None
    try:
        head, data = url.split(",", 1)
    except ValueError:
        return None
    meta = head[5:]
    is_base64 = ";base64" in meta
    if is_base64:
        meta = meta.replace(";base64", "")
    mime = meta.strip() or "image/jpeg"
    if is_base64:
        payload = data.strip()
    else:
        try:
            payload = base64.b64encode(unquote_to_bytes(data)).decode("ascii")
        except Exception:
            return None
    if not payload:
        return None
    return {"mimeType": mime, "data": payload}


def _messages_to_gemini(messages: Any) -> tuple[str, list[dict[str, Any]]]:
    """Return ``(system_text, contents)`` for Gemini generateContent."""
    if not isinstance(messages, (list, tuple)):
        raise LLMError("消息格式无效")
    system_texts: list[str] = []
    contents: list[dict[str, Any]] = []
    tool_names: dict[str, str] = {}

    def _push(role: str, parts: list[dict[str, Any]]) -> None:
        if not parts:
            return
        if contents and contents[-1].get("role") == role:
            contents[-1]["parts"].extend(parts)
        else:
            contents.append({"role": role, "parts": parts})

    for m in messages:
        if not isinstance(m, dict):
            continue
        role = str(m.get("role") or "user").strip().lower()
        content = m.get("content")
        if role in ("system", "developer"):
            text = _content_to_text(content).strip()
            if text:
                system_texts.append(text)
            continue
        if role == "assistant":
            parts: list[dict[str, Any]] = []
            if isinstance(content, str):
                if content:
                    parts.append({"text": content})
            elif isinstance(content, list):
                for p in content:
                    if isinstance(p, str):
                        if p:
                            parts.append({"text": p})
                    elif isinstance(p, dict) and p.get("type") in ("text", "input_text", "output_text"):
                        if p.get("text"):
                            parts.append({"text": str(p["text"])})
            elif content not in (None, "") and not isinstance(content, dict):
                parts.append({"text": str(content)})
            for call in _normalize_tool_calls(m.get("tool_calls") or []):
                fn = call["function"]
                tool_names[call["id"]] = fn["name"]
                parts.append({"functionCall": {"name": fn["name"], "args": _arguments_to_dict(fn["arguments"])}})
            _push("model", parts)
            continue
        if role in ("tool", "function"):
            call_id = str(m.get("tool_call_id") or m.get("call_id") or m.get("id") or "")
            name = tool_names.get(call_id) or str(m.get("name") or "") or "tool"
            text = _content_to_text(content)
            parsed: Any = None
            try:
                parsed = json.loads(text)
            except (ValueError, TypeError):
                parsed = None
            if isinstance(parsed, dict):
                response_obj: Any = parsed
            elif parsed is not None:
                response_obj = {"result": parsed}
            else:
                response_obj = {"result": text}
            _push("user", [{"functionResponse": {"name": name, "response": response_obj}}])
            continue

        # user (and any unknown role)
        raw_content = [content] if isinstance(content, dict) else content
        parts = []
        if isinstance(raw_content, str):
            if raw_content:
                parts.append({"text": raw_content})
        elif isinstance(raw_content, list):
            for p in raw_content:
                if isinstance(p, str):
                    if p:
                        parts.append({"text": p})
                    continue
                if not isinstance(p, dict):
                    continue
                ptype = p.get("type")
                if ptype in ("text", "input_text", "output_text"):
                    if p.get("text") is not None:
                        parts.append({"text": str(p["text"])})
                elif ptype in ("image_url", "input_image"):
                    url = _image_url_of(p)
                    inline = _data_url_to_inline(url) if url else None
                    if inline:
                        parts.append({"inlineData": inline})
        elif raw_content not in (None, "") and not isinstance(raw_content, dict):
            parts.append({"text": str(raw_content)})
        _push("user", parts)
    return "\n\n".join(system_texts), contents


def _to_gemini_tools(tools: Any) -> list[dict[str, Any]]:
    if not isinstance(tools, (list, tuple)):
        return []
    declarations: list[dict[str, Any]] = []
    for tool in tools:
        if not isinstance(tool, dict):
            continue
        if tool.get("type") == "function" and isinstance(tool.get("function"), dict):
            fn = tool["function"]
        elif tool.get("name"):
            fn = tool
        else:
            continue
        name = str(fn.get("name") or "").strip()
        if not name:
            continue
        params = fn.get("parameters")
        if not isinstance(params, dict):
            params = {"type": "object", "properties": {}}
        declarations.append(
            {
                "name": name,
                "description": str(fn.get("description") or ""),
                "parameters": params,
            }
        )
    return [{"functionDeclarations": declarations}] if declarations else []


def _to_gemini_tool_choice(tool_choice: Any) -> dict[str, Any] | None:
    if tool_choice is None:
        return None
    if isinstance(tool_choice, str):
        mode = {
            "auto": "AUTO",
            "none": "NONE",
            "required": "ANY",
            "any": "ANY",
        }.get(tool_choice.strip().lower())
        return {"functionCallingConfig": {"mode": mode}} if mode else None
    if isinstance(tool_choice, dict):
        name = None
        if tool_choice.get("type") == "function":
            fn = tool_choice.get("function")
            if isinstance(fn, dict):
                name = fn.get("name")
            if not name:
                name = tool_choice.get("name")
        if name:
            return {"functionCallingConfig": {"mode": "ANY", "allowedFunctionNames": [str(name)]}}
        mode = tool_choice.get("mode")
        if isinstance(mode, str) and mode.upper() in ("AUTO", "NONE", "ANY", "VALIDATED"):
            return {"functionCallingConfig": {"mode": mode.upper()}}
    return None


def _extract_gemini_parts(candidate: Any) -> tuple[list[str], list[dict[str, Any]]]:
    """Extract text pieces and normalized function calls from a candidate."""
    texts: list[str] = []
    calls: list[dict[str, Any]] = []
    if not isinstance(candidate, dict):
        return texts, calls
    content = candidate.get("content")
    parts = content.get("parts") if isinstance(content, dict) else None
    if not isinstance(parts, list):
        return texts, calls
    for part in parts:
        if not isinstance(part, dict):
            continue
        if part.get("thought") is True:
            continue
        fc = part.get("functionCall")
        if isinstance(fc, dict):
            normalized = _normalize_tool_call(
                {"name": fc.get("name"), "arguments": fc.get("args", {}), "id": fc.get("id")}
            )
            if normalized is not None:
                calls.append(normalized)
            continue
        text = part.get("text")
        if text is not None:
            piece = str(text)
            if piece:
                texts.append(piece)
    return texts, calls


def _gemini_block_reason(body: Any) -> str:
    if not isinstance(body, dict):
        return ""
    pf = body.get("promptFeedback")
    if isinstance(pf, dict) and pf.get("blockReason"):
        return str(pf["blockReason"])
    return ""


def parse_gemini_body(body: Any) -> LLMResponse:
    """Parse a Gemini ``generateContent`` response."""
    if not isinstance(body, dict):
        raise LLMError("LLM 返回了非 JSON 对象")
    if body.get("error"):
        raise LLMError(f"LLM 返回错误：{_error_text(body['error'])}")
    candidates = body.get("candidates")
    if not isinstance(candidates, list) or not candidates:
        block = _gemini_block_reason(body)
        if block:
            raise LLMError(f"LLM 请求被拦截（{block}）", kind="protocol")
        raise LLMError("LLM 返回空 candidates")
    cand0 = candidates[0] if isinstance(candidates[0], dict) else {}
    texts, calls = _extract_gemini_parts(cand0)
    finish = str(cand0.get("finishReason") or "").upper()
    if not texts and not calls and finish in _GEMINI_BLOCK_FINISH:
        raise LLMError(f"LLM 响应被安全策略拦截（{finish}）", kind="protocol")
    return LLMResponse(content="".join(texts), tool_calls=calls, streamed=False)


def _merge_gemini_chunks(chunks: list[Any]) -> LLMResponse:
    """Merge non-SSE ``streamGenerateContent`` chunks (JSON array response)."""
    texts: list[str] = []
    calls: list[dict[str, Any]] = []
    saw_candidate = False
    block_reason = ""
    safety_reason = ""
    for chunk in chunks:
        if not isinstance(chunk, dict):
            continue
        if chunk.get("error"):
            raise LLMError(f"LLM 返回错误：{_error_text(chunk['error'])}")
        reason = _gemini_block_reason(chunk)
        if reason:
            block_reason = reason
        cands = chunk.get("candidates")
        if not isinstance(cands, list) or not cands:
            continue
        saw_candidate = True
        cand0 = cands[0] if isinstance(cands[0], dict) else {}
        pieces, new_calls = _extract_gemini_parts(cand0)
        texts.extend(pieces)
        calls.extend(new_calls)
        finish = str(cand0.get("finishReason") or "").upper()
        if finish in _GEMINI_BLOCK_FINISH and not pieces and not new_calls:
            safety_reason = finish
    if not saw_candidate:
        if block_reason:
            raise LLMError(f"LLM 请求被拦截（{block_reason}）", kind="protocol")
        raise LLMError("LLM 返回空 candidates")
    if safety_reason and not texts and not calls:
        raise LLMError(f"LLM 响应被安全策略拦截（{safety_reason}）", kind="protocol")
    return LLMResponse(content="".join(texts), tool_calls=calls, streamed=False)


# ---------------------------------------------------------------------------
# Protocol / URL / header helpers
# ---------------------------------------------------------------------------


def normalize_provider(value: Any) -> str:
    """Normalize ``llm.provider``; unknown values behave like ``custom``."""
    provider = str(value or "").strip().lower()
    if provider in ("", "custom"):
        return "custom"
    if provider == "gemini":
        return "google"
    if provider in _KNOWN_PROVIDERS:
        return provider
    return "custom"


def _normalize_protocol(value: Any) -> str:
    """Normalize ``llm.protocol`` to ``auto``/``chat``/``openai-responses``/``gemini``."""
    raw = str(value or "").strip().lower()
    if raw in ("", "auto"):
        return "auto"
    if raw in ("chat", "openai", "openai-chat", "chat_completions", "chat-completions", "completions"):
        return "chat"
    if raw in ("openai-responses", "responses", "response", "openai_responses", "openai-responses-api"):
        return "openai-responses"
    if raw in ("gemini", "google", "google-gemini", "generatecontent"):
        return "gemini"
    raise LLMError(f"不支持的 LLM 协议：{raw}", kind="protocol")


def _detect_protocol(base_url: Any, provider: Any = None) -> str:
    base = str(base_url or "").strip()
    prov = normalize_provider(provider)
    if prov == "google":
        return "gemini"
    try:
        parts = urlsplit(base)
    except ValueError:
        return "chat"
    host = (parts.hostname or "").lower()
    path = (parts.path or "").lower().rstrip("/")
    if "generativelanguage.googleapis.com" in host:
        return "gemini"
    if path.endswith(":generatecontent") or path.endswith(":streamgeneratecontent"):
        return "gemini"
    if path.endswith("/responses"):
        return "openai-responses"
    return "chat"


def resolve_protocol(base_url: Any, configured: Any = None, provider: Any = None) -> str:
    """Resolve the wire protocol from ``llm.protocol`` plus the base URL/provider."""
    normalized = _normalize_protocol(configured)
    if normalized != "auto":
        return normalized
    return _detect_protocol(base_url, provider)


def validate_base_url(raw: Any) -> tuple[bool, str]:
    """Validate a base URL; returns ``(ok, reason)``.  Reasons never echo the URL."""
    text = str(raw or "").strip()
    if not text:
        return False, "请填写 Base URL"
    if any(ord(ch) < 32 or ch in " \t\r\n\\" for ch in text):
        return False, "Base URL 含有非法字符"
    try:
        parts = urlsplit(text)
    except ValueError:
        return False, "Base URL 格式无效"
    scheme = (parts.scheme or "").lower()
    if scheme not in ("http", "https"):
        return False, "Base URL 仅支持 http/https"
    if parts.username is not None or parts.password is not None or "@" in (parts.netloc or ""):
        return False, "Base URL 不能包含用户名或密码"
    try:
        hostname = parts.hostname
        _ = parts.port
    except ValueError:
        return False, "Base URL 端口无效"
    if not hostname:
        return False, "Base URL 缺少主机名"
    if parts.fragment:
        return False, "Base URL 不能包含 # 片段"
    if parts.query:
        path = (parts.path or "").lower().rstrip("/")
        concrete = (
            path.endswith(":generatecontent")
            or path.endswith(":streamgeneratecontent")
            or path.endswith("/chat/completions")
            or path.endswith("/responses")
        )
        if not concrete:
            return False, "Base URL 不能包含查询参数"
    return True, ""


def _provider_base_url(provider: Any) -> str:
    return PROVIDER_PRESETS.get(normalize_provider(provider), "")


def _has_path_suffix(base: str, suffix: str) -> bool:
    path = base.lower().split("?", 1)[0].rstrip("/")
    return path.endswith(suffix)


def _chat_endpoint(base: str) -> str:
    b = str(base or "").strip().rstrip("/")
    if _has_path_suffix(b, "/chat/completions"):
        return b
    return b + "/chat/completions"


def _responses_endpoint(base: str) -> str:
    b = str(base or "").strip().rstrip("/")
    if _has_path_suffix(b, "/responses"):
        return b
    return b + "/responses"


def _gemini_endpoint(base: str, model: str, *, stream: bool = False) -> str:
    b = str(base or "").strip().rstrip("/")
    method = "streamGenerateContent" if stream else "generateContent"
    path, _, query = b.partition("?")
    low_path = path.lower()
    idx = max(low_path.rfind(":streamgeneratecontent"), low_path.rfind(":generatecontent"))
    if idx != -1:
        head = path[:idx]
        params = [p for p in query.split("&") if p and not p.lower().startswith("alt=")]
        if stream:
            params.append("alt=sse")
        return f"{head}:{method}" + ("?" + "&".join(params) if params else "")
    if not model:
        raise LLMError("未配置 LLM 模型，请在设置中填写。")
    try:
        parsed = urlsplit(path)
        host = (parsed.hostname or "").lower()
        url_path = parsed.path or ""
    except ValueError:
        host, url_path = "", path
    if host == "generativelanguage.googleapis.com" and not url_path.strip("/"):
        path = "https://generativelanguage.googleapis.com/v1beta"
    base_path = path.rstrip("/")
    model_name = str(model).strip().strip("/")
    if base_path.lower().endswith("/models"):
        stripped = model_name[7:] if model_name.startswith("models/") else model_name
        url = f"{base_path}/{stripped}:{method}"
    else:
        model_path = model_name if model_name.startswith(("models/", "tunedModels/")) else f"models/{model_name}"
        url = f"{base_path}/{model_path}:{method}"
    if stream:
        url += "?alt=sse"
    return url


def _local_provider_allows_no_key(base: str, provider: Any) -> bool:
    """Local model servers (Ollama / LM Studio / loopback OpenAI-compatible
    endpoints) usually have no API key.  Remote providers still require one."""
    prov = normalize_provider(provider)
    if prov in ("ollama", "lmstudio"):
        return True
    try:
        host = (urlsplit(str(base or "")).hostname or "").lower()
    except ValueError:
        return False
    return host in ("127.0.0.1", "localhost", "::1")


def _build_headers(
    protocol: str,
    *,
    base: str,
    key: str,
    session: str,
    extra: Any = None,
    provider: Any = None,
) -> dict[str, str]:
    headers: dict[str, str] = {}
    if isinstance(extra, dict):
        for name, value in extra.items():
            if not isinstance(name, str) or not name.strip():
                continue
            if isinstance(value, (str, int, float)):
                text = str(value)
                if "\r" in text or "\n" in text or "\x00" in text:
                    continue
                headers[name.strip()] = text
    headers["Content-Type"] = "application/json"
    headers["Accept"] = "text/event-stream, application/json"
    prov = normalize_provider(provider)
    base_low = str(base or "").lower()
    if protocol == "gemini":
        if key:
            headers["x-goog-api-key"] = key
    else:
        if key:
            headers["Authorization"] = f"Bearer {key}"
    if "opencode.ai" in base_low or (key and key.startswith("oc_sk_")):
        headers["x-opencode-session"] = session
        headers["X-SkyDive-Session-Id"] = session
    if prov == "openrouter" or "openrouter.ai" in base_low:
        headers["HTTP-Referer"] = _OPENROUTER_REFERER
        headers["X-Title"] = _OPENROUTER_TITLE
    return headers


def _connection_timeout(timeout_s: Any) -> httpx.Timeout:
    try:
        total = float(timeout_s)
    except (TypeError, ValueError):
        total = 30.0
    if not math.isfinite(total) or total <= 0:
        total = 30.0
    total = min(600.0, max(0.05, total))
    return httpx.Timeout(total, connect=min(15.0, total))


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
        if (
            reload_only_if_changed
            and self._loaded_mtime == mtime
            and (self._label_items or self._unlabeled or self._defaults_active)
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
        }

    def _defaults(self) -> None:
        self._label_items = {}
        self._unlabeled = []
        self._defaults_active = True
        self._counters = {}
        self._global_counter = 0

    def _infer_label(self, messages: list[dict[str, Any]]) -> str:
        for m in messages:
            if not isinstance(m, dict) or m.get("role") != "system":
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
        defaults = (
            self._default_items.get(label) or self._default_items.get("fast") or [{"label": label, "content": ""}]
        )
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
        calls = _normalize_tool_calls(item.get("tool_calls") or [])
        self.calls.append({"label": use_label, "content": content})
        return LLMResponse(content=content, tool_calls=calls, streamed=False)


# ---------------------------------------------------------------------------
# Streaming consumers
# ---------------------------------------------------------------------------


async def _consume_chat_sse(
    lines: Any, emit: Callable[[str], Any], emit_tool: Callable[[dict[str, Any]], Any]
) -> LLMResponse:
    content_parts: list[str] = []
    tool_acc: dict[int, dict[str, str]] = {}
    saw_payload = False
    async for line in lines:
        data = _extract_sse_data(str(line))
        if data is None:
            continue
        if data == "[DONE]":
            break
        try:
            obj = json.loads(data)
        except ValueError:
            continue
        if not isinstance(obj, dict):
            continue
        saw_payload = True
        if obj.get("error"):
            raise LLMError(f"LLM 流式返回错误：{_error_text(obj['error'])}")
        choices = obj.get("choices")
        if not isinstance(choices, list) or not choices:
            continue
        first = choices[0] if isinstance(choices[0], dict) else {}
        delta = first.get("delta") or first.get("message") or {}
        if not isinstance(delta, dict):
            continue
        piece = delta.get("content")
        if isinstance(piece, list):
            piece = "".join(
                str(p.get("text", ""))
                for p in piece
                if isinstance(p, dict) and p.get("type") in ("text", "output_text") and p.get("text") is not None
            )
        if piece:
            text = str(piece)
            content_parts.append(text)
            await emit(text)
        if delta.get("tool_calls"):
            for event in _accumulate_tool_calls(tool_acc, delta["tool_calls"]):
                await emit_tool(event)
    if not saw_payload:
        raise _StreamUnsupported("LLM 流式响应为空")
    return LLMResponse(content="".join(content_parts), tool_calls=_finalize_tool_calls(tool_acc), streamed=True)


async def _consume_responses_sse(
    lines: Any, emit: Callable[[str], Any], emit_tool: Callable[[dict[str, Any]], Any]
) -> LLMResponse:
    content_parts: list[str] = []
    tool_acc: dict[str, dict[str, str]] = {}
    items_done: list[dict[str, Any]] = []
    completed: dict[str, Any] | None = None
    saw_payload = False
    deltas_seen: set[str] = set()

    def _slot(key: str) -> dict[str, str]:
        return tool_acc.setdefault(key, {"id": "", "name": "", "arguments": ""})

    async for line in lines:
        data = _extract_sse_data(str(line))
        if data is None:
            continue
        if data == "[DONE]":
            break
        try:
            obj = json.loads(data)
        except ValueError:
            continue
        if not isinstance(obj, dict):
            continue
        saw_payload = True
        etype = str(obj.get("type") or "")
        if etype == "error":
            raise LLMError(f"LLM 流式返回错误：{_error_text(obj.get('error') or obj)}")
        if etype == "response.failed":
            resp_obj = obj.get("response") if isinstance(obj.get("response"), dict) else {}
            raise LLMError(
                f"LLM 流式返回错误：{_error_text(resp_obj.get('error') or obj.get('error') or {'message': 'response failed'})}"
            )
        if etype == "response.output_text.delta":
            piece = obj.get("delta")
            if piece:
                text = str(piece)
                content_parts.append(text)
                await emit(text)
        elif etype == "response.output_text.done":
            if not content_parts and obj.get("text"):
                text = str(obj["text"])
                content_parts.append(text)
                await emit(text)
        elif etype in ("response.function_call_arguments.delta", "response.function_call_arguments.done"):
            key = str(obj.get("item_id") or obj.get("output_index") or obj.get("call_id") or "0")
            slot = _slot(key)
            if obj.get("call_id"):
                slot["id"] = str(obj["call_id"])
            if etype.endswith(".done"):
                args = obj.get("arguments")
                if isinstance(args, str) and args:
                    slot["arguments"] = args
                if key not in deltas_seen:
                    deltas_seen.add(key)
                    await emit_tool(
                        {
                            "index": _as_int(obj.get("output_index")),
                            "id": slot["id"],
                            "name": slot["name"],
                            "arguments_delta": slot["arguments"],
                            "final": True,
                        }
                    )
            else:
                delta = obj.get("delta")
                if isinstance(delta, str) and delta:
                    deltas_seen.add(key)
                    slot["arguments"] += delta
                    await emit_tool(
                        {
                            "index": _as_int(obj.get("output_index")),
                            "id": slot["id"],
                            "name": slot["name"],
                            "arguments_delta": delta,
                        }
                    )
        elif etype == "response.output_item.added":
            item = obj.get("item")
            if isinstance(item, dict) and item.get("type") == "function_call":
                key = str(item.get("id") or obj.get("output_index") or "0")
                slot = _slot(key)
                if item.get("call_id") or item.get("id"):
                    slot["id"] = str(item.get("call_id") or item.get("id"))
                if item.get("name"):
                    slot["name"] = str(item["name"])
                args = item.get("arguments")
                if isinstance(args, str) and args:
                    slot["arguments"] = args
                await emit_tool(
                    {
                        "index": _as_int(obj.get("output_index")),
                        "id": slot["id"],
                        "name": slot["name"],
                        "arguments_delta": "",
                    }
                )
        elif etype == "response.output_item.done":
            item = obj.get("item")
            if isinstance(item, dict):
                items_done.append(item)
        elif etype in ("response.completed", "response.incomplete"):
            resp_obj = obj.get("response")
            if isinstance(resp_obj, dict):
                completed = resp_obj
        elif not etype and isinstance(obj.get("output"), list):
            completed = obj
    if not saw_payload:
        raise _StreamUnsupported("LLM 流式响应为空")
    streamed_content = "".join(content_parts)
    final: LLMResponse | None = None
    if completed is not None:
        final = _try_parse_responses_final(completed)
    if final is None and items_done:
        final = _try_parse_responses_final({"output": items_done})
    if final is not None:
        content = streamed_content if streamed_content else final.content
        calls = final.tool_calls or _finalize_responses_tool_acc(tool_acc)
    else:
        content = streamed_content
        calls = _finalize_responses_tool_acc(tool_acc)
    if not streamed_content and content:
        await emit(content)
    return LLMResponse(content=content, tool_calls=calls, streamed=True)


async def _consume_gemini_sse(
    lines: Any, emit: Callable[[str], Any], emit_tool: Callable[[dict[str, Any]], Any]
) -> LLMResponse:
    texts: list[str] = []
    calls: list[dict[str, Any]] = []
    saw_payload = False
    saw_candidate = False
    block_reason = ""
    safety_reason = ""
    async for line in lines:
        data = _extract_sse_data(str(line))
        if data is None:
            continue
        if data == "[DONE]":
            break
        try:
            obj = json.loads(data)
        except ValueError:
            continue
        chunks = obj if isinstance(obj, list) else [obj]
        for chunk in chunks:
            if not isinstance(chunk, dict):
                continue
            saw_payload = True
            if chunk.get("error"):
                raise LLMError(f"LLM 流式返回错误：{_error_text(chunk['error'])}")
            reason = _gemini_block_reason(chunk)
            if reason:
                block_reason = reason
            cands = chunk.get("candidates")
            if not isinstance(cands, list) or not cands:
                continue
            saw_candidate = True
            cand0 = cands[0] if isinstance(cands[0], dict) else {}
            pieces, new_calls = _extract_gemini_parts(cand0)
            for piece in pieces:
                texts.append(piece)
                await emit(piece)
            for call in new_calls:
                calls.append(call)
                fn = call["function"]
                await emit_tool(
                    {
                        "index": len(calls) - 1,
                        "id": call["id"],
                        "name": fn["name"],
                        "arguments_delta": fn["arguments"],
                        "final": True,
                    }
                )
            finish = str(cand0.get("finishReason") or "").upper()
            if finish in _GEMINI_BLOCK_FINISH and not pieces and not new_calls:
                safety_reason = finish
    if not saw_payload:
        raise _StreamUnsupported("LLM 流式响应为空")
    if not saw_candidate:
        if block_reason:
            raise LLMError(f"LLM 请求被拦截（{block_reason}）", kind="protocol")
        raise _StreamUnsupported("LLM 流式响应为空")
    if safety_reason and not texts and not calls:
        raise LLMError(f"LLM 响应被安全策略拦截（{safety_reason}）", kind="protocol")
    return LLMResponse(content="".join(texts), tool_calls=calls, streamed=True)


# ---------------------------------------------------------------------------
# Client
# ---------------------------------------------------------------------------


class LLMClient:
    """Async multi-protocol LLM client (chat / openai-responses / gemini)."""

    MAX_RETRIES = 1  # one retry after the first failure
    RETRY_DELAY_S = 0.6

    def __init__(self, config: Any, fake_backend: FakeBackend | None = None) -> None:
        self.config = config
        self.fake = is_fake_mode() or fake_backend is not None
        self.fake_backend = fake_backend or (FakeBackend() if self.fake else None)
        self._gateway_session = "ses_reskydive_" + uuid.uuid4().hex[:16]

    # -- config helpers ----------------------------------------------------

    def _settings(self) -> dict[str, Any]:
        """Return the ``llm`` config dict.

        Accepts a ConfigStore-like object (``.get()``), a plain config dict
        (either ``{"llm": {...}}`` or the llm section itself) or an object with
        an ``llm`` attribute, so tests and callers can pass simple stand-ins.
        """
        cfg = self.config
        data: Any = cfg
        if hasattr(cfg, "get"):
            try:
                data = cfg.get()
            except TypeError:
                data = cfg
        llm: Any = None
        if isinstance(data, dict):
            llm = data.get("llm")
            if llm is None and any(k in data for k in ("baseUrl", "protocol", "provider", "apiKey")):
                llm = data
        else:
            llm = getattr(data, "llm", None)
        return llm if isinstance(llm, dict) else {}

    def resolved_protocol(self) -> str:
        """Resolve the effective wire protocol (``chat``/``openai-responses``/``gemini``)."""
        llm = self._settings()
        configured = _normalize_protocol(llm.get("protocol"))
        if configured != "auto":
            return configured
        base = str(llm.get("baseUrl") or "").strip()
        if not base:
            base = _provider_base_url(llm.get("provider"))
        return _detect_protocol(base, llm.get("provider"))

    def protocol(self) -> str:
        """Alias of :meth:`resolved_protocol` for callers/tests."""
        return self.resolved_protocol()

    def _model(self) -> str:
        return str(self._settings().get("model") or "").strip()

    def _base_url(self) -> str:
        llm = self._settings()
        raw = str(llm.get("baseUrl") or "").strip().rstrip("/")
        if not raw:
            raw = _provider_base_url(llm.get("provider"))
        if not raw:
            raise LLMError("未配置 LLM Base URL。", kind="config")
        ok, why = validate_base_url(raw)
        if not ok:
            raise LLMError(why, kind="config")
        return raw

    def _headers(self, protocol: str) -> dict[str, str]:
        llm = self._settings()
        key = str(llm.get("apiKey") or "").strip()
        base = self._base_url()
        if not key and not _local_provider_allows_no_key(base, llm.get("provider")):
            raise LLMError("未配置 LLM API Key，请在设置中填写。", kind="config")
        return _build_headers(
            protocol,
            base=base,
            key=key,
            session=self._gateway_session,
            extra=llm.get("extraHeaders"),
            provider=llm.get("provider"),
        )

    def _timeout(self) -> httpx.Timeout:
        llm = self._settings()
        raw = llm.get("timeoutS", _TIMEOUT_DEFAULT_S)
        try:
            total = float(raw)
        except (TypeError, ValueError):
            total = _TIMEOUT_DEFAULT_S
        if not math.isfinite(total):
            total = _TIMEOUT_DEFAULT_S
        total = min(_TIMEOUT_MAX_S, max(_TIMEOUT_MIN_S, total))
        return httpx.Timeout(total, connect=min(15.0, total))

    def _budget_and_effort(self, label: str | None, max_tokens: Any) -> tuple[str, int]:
        llm = self._settings()
        effort = str(llm.get("reasoningEffort") or "").strip().lower()
        try:
            budget = int(max_tokens)
        except (TypeError, ValueError):
            budget = 768
        if budget <= 0:
            budget = 768
        lab = str(label or "").strip().lower()
        if lab == "fast":
            effort = "none"
        elif lab == "slow":
            effort = effort or "low"
            budget = max(budget, 2048)
        elif not effort:
            effort = "none"
        return effort, budget

    def _build_payload(
        self,
        protocol: str,
        messages: Any,
        *,
        max_tokens: Any,
        stream: bool,
        label: str | None = None,
        tools: Any = None,
        tool_choice: Any = None,
        response_format: Any = None,
    ) -> dict[str, Any]:
        if not isinstance(messages, (list, tuple)):
            raise LLMError("消息格式无效")
        msgs = list(messages)
        tools_list = [t for t in tools if t] if isinstance(tools, (list, tuple)) else []
        if protocol == "gemini":
            system_text, contents = _messages_to_gemini(msgs)
            _, budget = self._budget_and_effort(label, max_tokens)
            payload: dict[str, Any] = {
                "contents": contents,
                "generationConfig": {"maxOutputTokens": budget},
            }
            if system_text:
                payload["systemInstruction"] = {"parts": [{"text": system_text}]}
            declarations = _to_gemini_tools(tools_list)
            if declarations:
                payload["tools"] = declarations
                tool_config = _to_gemini_tool_choice(tool_choice)
                if tool_config:
                    payload["toolConfig"] = tool_config
            return payload
        model = self._model()
        if not model:
            raise LLMError("未配置 LLM 模型，请在设置中填写。", kind="config")
        effort, budget = self._budget_and_effort(label, max_tokens)
        if protocol == "openai-responses":
            instructions, items = _messages_to_responses_input(msgs)
            payload = {
                "model": model,
                "input": items,
                "max_output_tokens": max(16, budget),
                "stream": bool(stream),
            }
            if instructions:
                payload["instructions"] = instructions
            resp_tools = _to_responses_tools(tools_list)
            if resp_tools:
                payload["tools"] = resp_tools
                if tool_choice:
                    payload["tool_choice"] = _to_responses_tool_choice(tool_choice)
            if response_format:
                payload["text"] = {"format": _to_responses_response_format(response_format)}
            if effort and effort != "none":
                payload["reasoning"] = {"effort": effort}
            return payload
        # chat (OpenAI-compatible /chat/completions)
        payload = {
            "model": model,
            "messages": msgs,
            "max_tokens": budget,
            "stream": bool(stream),
            "reasoning_effort": effort or "none",
        }
        if tools_list:
            payload["tools"] = tools_list
            payload["tool_choice"] = tool_choice if tool_choice else "auto"
        if response_format:
            payload["response_format"] = response_format
        return payload

    def _endpoint_for(self, protocol: str, model: str, *, stream: bool = False) -> str:
        base = self._base_url()
        if protocol == "gemini":
            return _gemini_endpoint(base, model, stream=stream)
        if protocol == "openai-responses":
            return _responses_endpoint(base)
        return _chat_endpoint(base)

    # -- public API --------------------------------------------------------

    async def complete(
        self,
        messages: list[dict[str, Any]],
        *,
        max_tokens: int = 768,
        label: str | None = None,
        tools: Any = None,
        tool_choice: Any = None,
        response_format: Any = None,
    ) -> LLMResponse:
        """Non-streaming completion via the resolved protocol."""
        if self.fake and self.fake_backend is not None:
            return self.fake_backend.next_response(list(messages) if messages else [], label)
        protocol = self.resolved_protocol()
        model = self._model()
        headers = self._headers(protocol)
        payload = self._build_payload(
            protocol,
            messages,
            max_tokens=max_tokens,
            stream=False,
            label=label,
            tools=tools,
            tool_choice=tool_choice,
            response_format=response_format,
        )
        url = self._endpoint_for(protocol, model)
        key = str(self._settings().get("apiKey") or "").strip()
        if protocol == "gemini":
            parser: Callable[[Any], LLMResponse] = parse_gemini_body
        elif protocol == "openai-responses":
            parser = parse_responses_body
        else:
            parser = parse_nonstream_body
        last_err: Exception | None = None
        for attempt in range(self.MAX_RETRIES + 1):
            try:
                async with httpx.AsyncClient(timeout=self._timeout()) as client:
                    resp = await client.post(url, headers=headers, json=payload)
                if resp.status_code != 200:
                    err = _http_error(resp.status_code, resp.text, key=key)
                    if err.retryable and attempt < self.MAX_RETRIES:
                        last_err = err
                        await asyncio.sleep(self.RETRY_DELAY_S)
                        continue
                    raise err
                try:
                    body = resp.json()
                except ValueError as exc:
                    raise LLMError("LLM 返回内容不是合法 JSON", status=resp.status_code, kind="protocol") from exc
                result = parser(body)
                log.info(
                    "LLM complete ok protocol=%s model=%s chars=%d tool_calls=%d",
                    protocol,
                    model,
                    len(result.content),
                    len(result.tool_calls),
                )
                return result
            except LLMError:
                raise
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                last_err = exc
                if attempt < self.MAX_RETRIES:
                    await asyncio.sleep(self.RETRY_DELAY_S)
                    continue
                raise LLMError(f"LLM 网络错误：{type(exc).__name__}", kind="network") from exc
            except httpx.HTTPError as exc:
                last_err = exc
                if attempt < self.MAX_RETRIES:
                    await asyncio.sleep(self.RETRY_DELAY_S)
                    continue
                raise LLMError(f"LLM 请求错误：{type(exc).__name__}", kind="network") from exc
        raise LLMError(f"LLM 请求失败：{type(last_err).__name__ if last_err else 'unknown'}")

    async def stream(
        self,
        messages: list[dict[str, Any]],
        *,
        max_tokens: int = 768,
        label: str | None = None,
        on_delta: Callable[[str], Any] | None = None,
        on_tool_delta: Callable[[dict[str, Any]], Any] | None = None,
        tools: Any = None,
        tool_choice: Any = None,
    ) -> LLMResponse:
        """Streaming completion with SSE and graceful non-stream fallback.

        ``on_delta`` receives text pieces.  ``on_tool_delta`` (optional) receives
        incremental tool-call notifications shaped
        ``{"index", "id", "name", "arguments_delta"}``; the authoritative result
        is always ``LLMResponse.tool_calls``.
        """
        if self.fake and self.fake_backend is not None:
            result = self.fake_backend.next_response(list(messages) if messages else [], label)
            text = result.content
            if on_delta is not None and text:
                size = max(1, len(text) // 4)
                for i in range(0, len(text), size):
                    await _call_cb(on_delta, text[i : i + size])
                    await asyncio.sleep(0)
            if on_tool_delta is not None and result.tool_calls:

                async def _emit(payload: dict[str, Any]) -> None:
                    await _call_cb(on_tool_delta, payload)

                await _emit_final_tool_calls(_emit, result.tool_calls)
            return LLMResponse(content=text, tool_calls=list(result.tool_calls), streamed=True)
        protocol = self.resolved_protocol()
        model = self._model()
        headers = self._headers(protocol)
        payload = self._build_payload(
            protocol,
            messages,
            max_tokens=max_tokens,
            stream=True,
            label=label,
            tools=tools,
            tool_choice=tool_choice,
        )
        key = str(self._settings().get("apiKey") or "").strip()
        state = {"emitted": False, "tool_emitted": False}

        async def emit(piece: str) -> None:
            if not piece or on_delta is None:
                return
            state["emitted"] = True
            await _call_cb(on_delta, piece)

        async def emit_tool(payload_dict: dict[str, Any]) -> None:
            if on_tool_delta is None:
                return
            state["tool_emitted"] = True
            await _call_cb(on_tool_delta, payload_dict)

        use_stream = True
        fallback_used = False
        transient_failures = 0
        while True:
            try:
                if use_stream:
                    result = await self._stream_once(protocol, model, headers, payload, key, emit, emit_tool)
                else:
                    result = await self._nonstream_once(protocol, model, headers, payload, key, emit)
                if on_tool_delta is not None and result.tool_calls and not state["tool_emitted"]:
                    await _emit_final_tool_calls(emit_tool, result.tool_calls)
                log.info(
                    "LLM stream ok protocol=%s model=%s chars=%d tool_calls=%d streamed=%s",
                    protocol,
                    model,
                    len(result.content),
                    len(result.tool_calls),
                    result.streamed,
                )
                return result
            except _StreamUnsupported as exc:
                if fallback_used or state["emitted"]:
                    raise LLMError(str(exc), kind="protocol") from exc
                fallback_used = True
                use_stream = False
                continue
            except LLMError as exc:
                if exc.retryable and transient_failures < self.MAX_RETRIES and not state["emitted"]:
                    transient_failures += 1
                    await asyncio.sleep(self.RETRY_DELAY_S)
                    continue
                raise
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                if transient_failures < self.MAX_RETRIES and not state["emitted"]:
                    transient_failures += 1
                    await asyncio.sleep(self.RETRY_DELAY_S)
                    continue
                raise LLMError(f"LLM 网络错误：{type(exc).__name__}", kind="network") from exc
            except httpx.HTTPError as exc:
                if transient_failures < self.MAX_RETRIES and not state["emitted"]:
                    transient_failures += 1
                    await asyncio.sleep(self.RETRY_DELAY_S)
                    continue
                raise LLMError(f"LLM 请求错误：{type(exc).__name__}", kind="network") from exc

    async def test_connection(
        self,
        *,
        base_url: str,
        model: str,
        api_key: str,
        timeout_s: float = 30.0,
        protocol: str = "auto",
        provider: str = "custom",
    ) -> tuple[bool, str]:
        """Probe an explicitly provided endpoint/model/key (never saved secrets).

        Only the arguments above are used; saved ``baseUrl``/``model``/``apiKey``
        from config are never read.  ``protocol``/``provider`` default to
        ``auto``/``custom``.  The returned message is short and never contains
        the API key.  In fake mode no network request is made.
        """
        if self.fake or is_fake_mode():
            return True, "连接成功（模拟模式，0 ms）"
        base = str(base_url or "").strip()
        model_s = str(model or "").strip()
        key = str(api_key or "").strip()
        if not base:
            return False, "请填写 Base URL"
        ok, why = validate_base_url(base)
        if not ok:
            return False, why
        if not model_s:
            return False, "请填写模型名称"
        if any(ch in key for ch in ("\r", "\n", "\x00")):
            return False, "API Key 含有非法字符"
        try:
            resolved = resolve_protocol(base, protocol, provider)
        except LLMError as exc:
            return False, str(exc)
        timeout = _connection_timeout(timeout_s)
        started = time.perf_counter()
        try:
            if resolved == "gemini":
                url = _gemini_endpoint(base, model_s, stream=False)
                payload: dict[str, Any] = {
                    "contents": [{"role": "user", "parts": [{"text": "ping"}]}],
                    "generationConfig": {"maxOutputTokens": 16},
                }
            elif resolved == "openai-responses":
                url = _responses_endpoint(base)
                payload = {"model": model_s, "input": "ping", "max_output_tokens": 16, "stream": False}
            else:
                url = _chat_endpoint(base)
                payload = {
                    "model": model_s,
                    "messages": [{"role": "user", "content": "ping"}],
                    "max_tokens": 8,
                    "stream": False,
                }
            headers = _build_headers(
                resolved,
                base=base.rstrip("/"),
                key=key,
                session=self._gateway_session,
                extra=None,
                provider=provider,
            )
            headers["Accept"] = "application/json"
            async with httpx.AsyncClient(timeout=timeout) as client:
                resp = await client.post(url, headers=headers, json=payload)
        except Exception as exc:  # noqa: BLE001 - a probe must never crash the caller
            detail = _snippet(_redact(str(exc), key), 120)
            message = f"连接失败（{type(exc).__name__}）：{detail}" if detail else f"连接失败（{type(exc).__name__}）"
            return False, _redact(message, key)[:300]
        elapsed = int(round((time.perf_counter() - started) * 1000))
        if resp.status_code == 200:
            try:
                body = resp.json()
            except ValueError:
                return False, "连接失败：响应不是合法 JSON"
            if isinstance(body, dict) and body.get("error"):
                message = _redact(f"连接失败：{_error_text(body['error'])}", key)
                return False, message[:300]
            return True, f"连接成功（{elapsed} ms）"
        snippet = _snippet(_redact(resp.text, key), 180)
        if resp.status_code in (401, 403):
            head = f"连接失败（HTTP {resp.status_code}，认证失败，请检查 API Key）"
        elif resp.status_code == 404:
            head = f"连接失败（HTTP {resp.status_code}，接口不存在，请检查 Base URL 与协议）"
        elif resp.status_code == 429:
            head = f"连接失败（HTTP {resp.status_code}，请求过于频繁或额度不足）"
        else:
            head = f"连接失败（HTTP {resp.status_code}）"
        message = f"{head}：{snippet}" if snippet else head
        return False, _redact(message, key)[:300]

    # -- transport helpers -------------------------------------------------

    async def _stream_once(
        self,
        protocol: str,
        model: str,
        headers: dict[str, str],
        payload: dict[str, Any],
        key: str,
        emit: Callable[[str], Any],
        emit_tool: Callable[[dict[str, Any]], Any],
    ) -> LLMResponse:
        url = self._endpoint_for(protocol, model, stream=True)
        if protocol == "gemini":
            return await self._stream_gemini(url, headers, payload, key, emit, emit_tool)
        if protocol == "openai-responses":
            return await self._stream_responses(url, headers, payload, key, emit, emit_tool)
        return await self._stream_chat(url, headers, payload, key, emit, emit_tool)

    async def _nonstream_once(
        self,
        protocol: str,
        model: str,
        headers: dict[str, str],
        payload: dict[str, Any],
        key: str,
        emit: Callable[[str], Any],
    ) -> LLMResponse:
        url = self._endpoint_for(protocol, model, stream=False)
        body_payload = dict(payload)
        if protocol != "gemini":
            body_payload["stream"] = False
        async with httpx.AsyncClient(timeout=self._timeout()) as client:
            resp = await client.post(url, headers=headers, json=body_payload)
        if resp.status_code != 200:
            raise _http_error(resp.status_code, resp.text, key=key)
        try:
            body = resp.json()
        except ValueError as exc:
            raise LLMError("LLM 返回内容不是合法 JSON", status=resp.status_code, kind="protocol") from exc
        if protocol == "gemini":
            result = parse_gemini_body(body)
        elif protocol == "openai-responses":
            result = parse_responses_body(body)
        else:
            result = parse_nonstream_body(body)
        result.streamed = False
        await emit(result.content)
        return result

    async def _stream_chat(self, url, headers, payload, key, emit, emit_tool) -> LLMResponse:
        async with httpx.AsyncClient(timeout=self._timeout()) as client:
            async with client.stream("POST", url, headers=headers, json=payload) as resp:
                if resp.status_code != 200:
                    raw = (await resp.aread()).decode("utf-8", "replace")
                    err = _http_error(resp.status_code, raw, key=key)
                    if resp.status_code in (400, 404, 405, 422) and not err.tool_error:
                        raise _StreamUnsupported(str(err))
                    raise err
                ctype = resp.headers.get("content-type", "").lower()
                if "text/event-stream" not in ctype:
                    raw = (await resp.aread()).decode("utf-8", "replace")
                    try:
                        body = json.loads(raw)
                    except ValueError:
                        if _looks_like_sse(raw):
                            return await _consume_chat_sse(_alines_from_text(raw), emit, emit_tool)
                        raise LLMError("LLM 返回内容无法解析", status=resp.status_code, kind="protocol") from None
                    result = parse_nonstream_body(body)
                    result.streamed = False
                    await emit(result.content)
                    return result
                return await _consume_chat_sse(resp.aiter_lines(), emit, emit_tool)

    async def _stream_responses(self, url, headers, payload, key, emit, emit_tool) -> LLMResponse:
        async with httpx.AsyncClient(timeout=self._timeout()) as client:
            async with client.stream("POST", url, headers=headers, json=payload) as resp:
                if resp.status_code != 200:
                    raw = (await resp.aread()).decode("utf-8", "replace")
                    err = _http_error(resp.status_code, raw, key=key)
                    if resp.status_code in (400, 404, 405, 422) and not err.tool_error:
                        raise _StreamUnsupported(str(err))
                    raise err
                ctype = resp.headers.get("content-type", "").lower()
                if "text/event-stream" not in ctype:
                    raw = (await resp.aread()).decode("utf-8", "replace")
                    try:
                        body = json.loads(raw)
                    except ValueError:
                        if _looks_like_sse(raw):
                            return await _consume_responses_sse(_alines_from_text(raw), emit, emit_tool)
                        raise LLMError("LLM 返回内容无法解析", status=resp.status_code, kind="protocol") from None
                    if isinstance(body, dict) and body.get("error"):
                        raise LLMError(f"LLM 返回错误：{_error_text(body['error'])}")
                    result = parse_responses_body(body)
                    result.streamed = False
                    await emit(result.content)
                    return result
                return await _consume_responses_sse(resp.aiter_lines(), emit, emit_tool)

    async def _stream_gemini(self, url, headers, payload, key, emit, emit_tool) -> LLMResponse:
        async with httpx.AsyncClient(timeout=self._timeout()) as client:
            async with client.stream("POST", url, headers=headers, json=payload) as resp:
                if resp.status_code != 200:
                    raw = (await resp.aread()).decode("utf-8", "replace")
                    err = _http_error(resp.status_code, raw, key=key)
                    if resp.status_code in (400, 404, 405, 422) and not err.tool_error:
                        raise _StreamUnsupported(str(err))
                    raise err
                ctype = resp.headers.get("content-type", "").lower()
                if "text/event-stream" not in ctype:
                    raw = (await resp.aread()).decode("utf-8", "replace")
                    try:
                        obj = json.loads(raw)
                    except ValueError:
                        if _looks_like_sse(raw):
                            return await _consume_gemini_sse(_alines_from_text(raw), emit, emit_tool)
                        raise LLMError("LLM 返回内容无法解析", status=resp.status_code, kind="protocol") from None
                    if isinstance(obj, list):
                        result = _merge_gemini_chunks(obj)
                    elif isinstance(obj, dict) and isinstance(obj.get("candidates"), list):
                        result = parse_gemini_body(obj)
                    elif isinstance(obj, dict) and obj.get("error"):
                        raise LLMError(f"LLM 返回错误：{_error_text(obj['error'])}")
                    elif isinstance(obj, dict):
                        result = _merge_gemini_chunks([obj])
                    else:
                        raise LLMError("LLM 返回了非 JSON 对象", kind="protocol")
                    result.streamed = False
                    await emit(result.content)
                    return result
                return await _consume_gemini_sse(resp.aiter_lines(), emit, emit_tool)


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
    """Normalize tool calls as a flat list ``[{"name", "arguments": dict, "id"?}]``.

    Native ``response.tool_calls`` (OpenAI chat shape, accepted from any
    protocol after client normalization) win; otherwise JSON embedded in the
    text content is inspected (``tool_calls``/``tools``/``calls`` or a list).
    """
    calls: list[dict[str, Any]] = []
    for raw in _normalize_tool_calls(response.tool_calls or []):
        entry: dict[str, Any] = {
            "name": raw["function"]["name"],
            "arguments": _arguments_to_dict(raw["function"]["arguments"]),
        }
        if raw.get("id"):
            entry["id"] = raw["id"]
        calls.append(entry)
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
        fn = c.get("function") if isinstance(c.get("function"), dict) else {}
        name = c.get("name") or c.get("tool") or fn.get("name")
        args = c.get(
            "arguments",
            c.get("args", c.get("parameters", fn.get("arguments"))),
        )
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
