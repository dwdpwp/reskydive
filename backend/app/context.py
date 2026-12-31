"""Conversation context window for Reskydive's Agent.

The agent keeps a real OpenAI-style message list (user / assistant / tool) so
the model sees the actual conversation and native tool exchanges, instead of
only a fresh prompt per step.  The window is bounded by a token budget
(``brain.contextWindowTokens``, default 131072) with high-water compaction:
when usage crosses ~90% of the budget, older messages are replaced by a
compact summary and the most recent tail (starting at a user message, so
assistant ``tool_calls`` never get separated from their ``tool`` results) is
kept.  Images are accounted at a fixed estimate (900 tokens each), following
the same rough convention used by MiniSkydive.
"""

from __future__ import annotations

import base64
import math
from typing import Any, Iterable

IMAGE_TOKENS = 900
MESSAGE_OVERHEAD = 6
TOOL_CALL_OVERHEAD = 8


def _is_cjk(ch: str) -> bool:
    code = ord(ch)
    return (
        0x3400 <= code <= 0x4DBF
        or 0x4E00 <= code <= 0x9FFF
        or 0xF900 <= code <= 0xFAFF
        or 0x3000 <= code <= 0x303F
        or 0xFF00 <= code <= 0xFFEF
    )


def estimate_text_tokens(text: Any) -> int:
    """Cheap mixed CJK/Latin token estimate (no tokenizer dependency)."""
    if text is None:
        return 0
    s = str(text)
    if not s:
        return 0
    cjk = sum(1 for ch in s if _is_cjk(ch))
    other = len(s) - cjk
    # CJK chars are roughly one token each; Latin text roughly four chars per token.
    return max(1, int(math.ceil(cjk + other / 4.0)))


def estimate_content_tokens(content: Any) -> int:
    if content is None:
        return 0
    if isinstance(content, str):
        return estimate_text_tokens(content)
    if isinstance(content, list):
        total = 0
        for part in content:
            if isinstance(part, str):
                total += estimate_text_tokens(part)
            elif isinstance(part, dict):
                ptype = str(part.get("type") or "")
                if ptype in ("image_url", "input_image", "image"):
                    total += IMAGE_TOKENS
                elif ptype in ("text", "input_text", "output_text"):
                    total += estimate_text_tokens(part.get("text") or "")
                else:
                    total += estimate_text_tokens(part)
        return total
    if isinstance(content, dict):
        return estimate_text_tokens(content)
    return estimate_text_tokens(content)


def _estimate_tool_calls(tool_calls: Any) -> int:
    if not isinstance(tool_calls, list):
        return 0
    total = 0
    for call in tool_calls:
        if not isinstance(call, dict):
            continue
        fn = call.get("function") if isinstance(call.get("function"), dict) else {}
        total += TOOL_CALL_OVERHEAD
        total += estimate_text_tokens(fn.get("name") or "")
        args = fn.get("arguments")
        if isinstance(args, (dict, list)):
            args = str(args)
        total += estimate_text_tokens(args or "")
    return total


def estimate_message_tokens(message: Any) -> int:
    if not isinstance(message, dict):
        return 0
    total = MESSAGE_OVERHEAD
    total += estimate_content_tokens(message.get("content"))
    total += _estimate_tool_calls(message.get("tool_calls"))
    total += estimate_text_tokens(message.get("name") or "")
    total += estimate_text_tokens(message.get("tool_call_id") or "")
    return total


def _text_of(content: Any) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        bits: list[str] = []
        for part in content:
            if isinstance(part, str):
                bits.append(part)
            elif isinstance(part, dict):
                ptype = str(part.get("type") or "")
                if ptype in ("text", "input_text", "output_text"):
                    bits.append(str(part.get("text") or ""))
                elif ptype in ("image_url", "input_image", "image"):
                    bits.append("[截图]")
        return "\n".join(b for b in bits if b)
    if isinstance(content, dict):
        return _text_of(content.get("text") or "")
    return str(content)


def _truncate(text: str, limit: int) -> str:
    text = " ".join(str(text or "").split())
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 1)].rstrip() + "…"


def _image_part(jpeg: bytes) -> dict[str, Any]:
    return {
        "type": "image_url",
        "image_url": {"url": "data:image/jpeg;base64," + base64.b64encode(jpeg).decode("ascii")},
    }


class ContextWindow:
    """Bounded message list with deterministic high-water compaction."""

    def __init__(
        self,
        limit_tokens: int = 131072,
        *,
        reserve_tokens: int = 4096,
        high_water: float = 0.90,
        low_water: float = 0.50,
        max_summary_chars: int = 6000,
    ) -> None:
        self.limit_tokens = max(256, int(limit_tokens or 131072))
        self.reserve_tokens = max(0, int(reserve_tokens))
        self.high_water = min(0.99, max(0.5, float(high_water)))
        self.low_water = min(self.high_water - 0.05, max(0.1, float(low_water)))
        self.max_summary_chars = max(500, int(max_summary_chars))
        self._messages: list[dict[str, Any]] = []
        self._system = ""
        self.compactions = 0
        self.last_compacted_count = 0

    # -- configuration / stats -------------------------------------------

    @property
    def budget_tokens(self) -> int:
        return max(128, self.limit_tokens - self.reserve_tokens)

    @property
    def high_water_tokens(self) -> int:
        return max(1, int(self.budget_tokens * self.high_water))

    @property
    def target_tokens(self) -> int:
        return max(1, int(self.budget_tokens * self.low_water))

    def set_system(self, text: str) -> None:
        self._system = str(text or "")

    def reset(self) -> None:
        self._messages = []
        self.compactions = 0
        self.last_compacted_count = 0

    def clear(self) -> None:
        self.reset()

    def stats(self) -> dict[str, Any]:
        return {
            "messages": len(self._messages),
            "tokens": self.tokens(),
            "systemTokens": estimate_text_tokens(self._system),
            "limitTokens": self.limit_tokens,
            "reserveTokens": self.reserve_tokens,
            "highWaterTokens": self.high_water_tokens,
            "targetTokens": self.target_tokens,
            "compactions": self.compactions,
            "lastCompactedCount": self.last_compacted_count,
        }

    # -- message mutation -------------------------------------------------

    def add_message(self, message: dict[str, Any]) -> None:
        if isinstance(message, dict) and message.get("role"):
            self._messages.append(dict(message))

    def add_user(self, text: str, images: Iterable[bytes] | None = None) -> None:
        jpegs = [b for b in (images or []) if isinstance(b, (bytes, bytearray)) and b]
        if jpegs:
            parts: list[dict[str, Any]] = [{"type": "text", "text": str(text or "")}]
            parts.extend(_image_part(bytes(j)) for j in jpegs)
            content: Any = parts
        else:
            content = str(text or "")
        self._messages.append({"role": "user", "content": content})

    def add_assistant(
        self,
        content: Any = "",
        tool_calls: list[dict[str, Any]] | None = None,
    ) -> None:
        message: dict[str, Any] = {"role": "assistant", "content": content or ""}
        if tool_calls:
            message["tool_calls"] = [dict(call) for call in tool_calls]
        self._messages.append(message)

    def add_tool(self, tool_call_id: str, name: str, content: Any) -> None:
        self._messages.append(
            {
                "role": "tool",
                "tool_call_id": str(tool_call_id or ""),
                "name": str(name or ""),
                "content": content if isinstance(content, str) else str(content or ""),
            }
        )

    def remove_last(self) -> dict[str, Any] | None:
        if self._messages:
            return self._messages.pop()
        return None

    def messages(self) -> list[dict[str, Any]]:
        return list(self._messages)

    def snapshot(self, system_prompt: str | None = None) -> list[dict[str, Any]]:
        system = self._system if system_prompt is None else str(system_prompt or "")
        out: list[dict[str, Any]] = []
        if system:
            out.append({"role": "system", "content": system})
        out.extend(self._messages)
        return out

    # -- accounting -------------------------------------------------------

    def tokens(self, messages: list[dict[str, Any]] | None = None) -> int:
        msgs = self._messages if messages is None else messages
        return estimate_text_tokens(self._system) + sum(estimate_message_tokens(m) for m in msgs)

    def should_compact(self, system_prompt: str | None = None) -> bool:
        system = self._system if system_prompt is None else str(system_prompt or "")
        total = estimate_text_tokens(system) + sum(estimate_message_tokens(m) for m in self._messages)
        return total > self.high_water_tokens

    # -- compaction -------------------------------------------------------

    def _summarize(self, evicted: list[dict[str, Any]]) -> str:
        lines: list[str] = []
        for message in evicted:
            role = str(message.get("role") or "")
            content = _text_of(message.get("content"))
            if role == "user":
                if content.strip():
                    limit = 900 if not lines else 380
                    lines.append("[用户] " + _truncate(content, limit))
            elif role == "assistant":
                if content.strip():
                    lines.append("[助手] " + _truncate(content, 320))
                calls = message.get("tool_calls")
                if isinstance(calls, list):
                    for call in calls:
                        if not isinstance(call, dict):
                            continue
                        fn = call.get("function") if isinstance(call.get("function"), dict) else {}
                        name = str(fn.get("name") or call.get("name") or "tool")
                        raw_args = fn.get("arguments") if fn else call.get("arguments")
                        if isinstance(raw_args, dict):
                            raw_args = str(raw_args)
                        lines.append(f"[工具调用] {name} {_truncate(raw_args or '', 180)}")
            elif role in ("tool", "function"):
                name = str(message.get("name") or "tool")
                lines.append(f"[工具结果] {name}: {_truncate(content, 220)}")
        if not lines:
            return "（较早的对话没有可保留的文字内容。）"
        text = "\n".join(lines)
        if len(text) <= self.max_summary_chars:
            return text
        # Preserve the beginning (the original goal) and the newest old lines.
        head_budget = max(300, self.max_summary_chars // 3)
        tail_budget = max(300, self.max_summary_chars - head_budget - 64)
        head = text[:head_budget].rstrip()
        tail = text[-tail_budget:].lstrip()
        return f"{head}\n…（中间省略）…\n{tail}"

    def compact(self) -> bool:
        """Compress older messages if the window is above its high-water mark."""
        system_tokens = estimate_text_tokens(self._system)
        if system_tokens + sum(estimate_message_tokens(m) for m in self._messages) <= self.high_water_tokens:
            return False
        if len(self._messages) <= 2:
            return False
        msgs = self._messages
        target = max(256, self.target_tokens)
        # Find a safe tail start: always a user message, so assistant
        # tool_calls and their tool results are never separated.
        total = 0
        candidate: int | None = None
        i = len(msgs) - 1
        while i >= 0:
            message = msgs[i]
            cost = estimate_message_tokens(message)
            if total + cost > target and candidate is not None:
                break
            total += cost
            if message.get("role") == "user":
                candidate = i
            i -= 1
        if candidate is None:
            return False
        if candidate == 0:
            return False
        evicted = msgs[:candidate]
        tail = msgs[candidate:]
        if not evicted or not tail:
            return False
        summary_text = self._summarize(evicted)
        summary_message = {
            "role": "user",
            "content": (
                f"[较早对话的压缩摘要 · 已压缩 {len(evicted)} 条消息]\n{summary_text}\n[压缩摘要结束，以下是最近的对话]"
            ),
        }
        self._messages = [summary_message] + tail
        self.compactions += 1
        self.last_compacted_count = len(evicted)
        return True

    def compact_if_needed(self) -> bool:
        return self.should_compact() and self.compact()

    # -- diagnostics ------------------------------------------------------

    def describe(self) -> str:
        stats = self.stats()
        return (
            f"{stats['messages']} messages, ~{stats['tokens']} tokens "
            f"(budget {self.budget_tokens}, high {self.high_water_tokens}, target {self.target_tokens}); "
            f"compactions={stats['compactions']}"
        )
