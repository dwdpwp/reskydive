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
        rollover_ratio: float = 0.85,
        low_water: float = 0.50,
        max_summary_chars: int = 6000,
    ) -> None:
        self.limit_tokens = max(256, int(limit_tokens or 131072))
        self.reserve_tokens = max(0, int(reserve_tokens))
        self.high_water = min(0.99, max(0.5, float(high_water)))
        self.rollover_ratio = min(self.high_water, max(0.5, float(rollover_ratio)))
        self.low_water = min(self.high_water - 0.05, max(0.1, float(low_water)))
        self.max_summary_chars = max(500, int(max_summary_chars))
        self._messages: list[dict[str, Any]] = []
        self._system = ""
        self.compactions = 0
        self.last_compacted_count = 0
        # Prefix-cache bookkeeping: the system + kept messages form a stable
        # prefix until a compaction changes it.  ``needs_prefill`` tells the
        # agent that the inference provider should be warmed again (best effort;
        # actual KV-cache reuse depends on the provider).
        self.prefix_epoch = 0
        self.needs_prefill = False
        self.prefill_count = 0
        self.evicted_images = 0
        self.evicted_tool_results = 0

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
        self.prefix_epoch = 0
        self.needs_prefill = False
        self.prefill_count = 0
        self.evicted_images = 0
        self.evicted_tool_results = 0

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
            "rolloverRatio": self.rollover_ratio,
            "prefixEpoch": self.prefix_epoch,
            "needsPrefill": self.needs_prefill,
            "prefillCount": self.prefill_count,
            "evictedImages": self.evicted_images,
            "evictedToolResults": self.evicted_tool_results,
            "usageRatio": round(self.usage_ratio(), 4),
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

    def _total_tokens(self, system_prompt: str | None = None) -> int:
        system = self._system if system_prompt is None else str(system_prompt or "")
        return estimate_text_tokens(system) + sum(estimate_message_tokens(m) for m in self._messages)

    def usage_ratio(self, system_prompt: str | None = None) -> float:
        return self._total_tokens(system_prompt) / max(1, self.budget_tokens)

    def should_compact(self, system_prompt: str | None = None) -> bool:
        return self._total_tokens(system_prompt) > self.high_water_tokens

    def should_rollover(self, system_prompt: str | None = None) -> bool:
        """Whether an idle rollover should compact to the low-water target."""
        return self._total_tokens(system_prompt) >= int(self.budget_tokens * self.rollover_ratio)

    def mark_prefilled(self) -> None:
        self.needs_prefill = False
        self.prefill_count += 1

    def set_rollover_ratio(self, ratio: float) -> None:
        value = float(ratio)
        if 0.5 <= value <= self.high_water:
            self.rollover_ratio = value

    # -- compaction -------------------------------------------------------

    @staticmethod
    def _image_count(message: dict[str, Any]) -> int:
        content = message.get("content")
        if not isinstance(content, list):
            return 0
        return sum(
            1
            for part in content
            if isinstance(part, dict) and str(part.get("type") or "") in ("image_url", "input_image", "image")
        )

    def _summarize(self, evicted: list[dict[str, Any]], *, max_chars: int | None = None) -> str:
        limit_total = max(120, int(max_chars or self.max_summary_chars))
        lines: list[str] = []
        image_total = 0
        tool_total = 0
        for message in evicted:
            role = str(message.get("role") or "")
            content = _text_of(message.get("content"))
            images = self._image_count(message)
            image_total += images
            if role == "user":
                if content.strip() or images:
                    limit = 1200 if not lines else 500
                    suffix = f"（含截图 ×{images}；截图保存在历史目录，可用 recall_history 查询）" if images else ""
                    lines.append("[用户] " + _truncate(content, limit) + suffix)
            elif role == "assistant":
                if content.strip():
                    lines.append("[助手] " + _truncate(content, 480))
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
                        lines.append(f"[工具调用] {name} {_truncate(raw_args or '', 320)}")
            elif role in ("tool", "function"):
                name = str(message.get("name") or "tool")
                tool_total += 1
                lines.append(f"[工具结果] {name}: {_truncate(content, 700)}")
        self._last_evicted_images = image_total
        self._last_evicted_tools = tool_total
        if not lines:
            return "（较早的对话没有可保留的文字内容。）"
        text = "\n".join(lines)
        if len(text) <= limit_total:
            return text
        marker = "\n…（中间省略）…\n"
        # Preserve the beginning (the original goal) and the newest old lines.
        head_budget = max(40, min(limit_total // 3, 300 if limit_total >= 900 else limit_total // 3))
        tail_budget = max(40, limit_total - head_budget - len(marker))
        head = text[:head_budget].rstrip()
        tail = text[-tail_budget:].lstrip() if tail_budget > 0 else ""
        out = f"{head}{marker}{tail}" if tail else head
        return out[:limit_total]

    def compact(self, *, force: bool = False) -> bool:
        """Compress older messages.

        Normal high-water compaction keeps the recent tail (starting at a user
        message, so tool calls and results stay paired).  ``force=True`` is used
        by idle rollover to compact at 85% even though the 90% high-water mark
        has not been crossed yet; it never creates an empty tail.
        """
        total_tokens = self._total_tokens()
        if not force and total_tokens <= self.high_water_tokens:
            return False
        if force and total_tokens <= int(self.budget_tokens * self.rollover_ratio):
            return False
        if len(self._messages) <= 2:
            return False
        msgs = self._messages
        target = max(256, self.target_tokens)
        # Reserve room for the summary itself, then choose a safe tail start:
        # always a user message, so assistant tool_calls and tool results are
        # never separated.
        summary_budget = min(self.max_summary_chars, max(160, target // 3))
        tail_target = max(128, target - summary_budget - MESSAGE_OVERHEAD)
        total = 0
        candidate: int | None = None
        i = len(msgs) - 1
        while i >= 0:
            message = msgs[i]
            cost = estimate_message_tokens(message)
            if total + cost > tail_target and candidate is not None:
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
        summary_text = self._summarize(evicted, max_chars=max(200, summary_budget - 40))
        summary_message = {
            "role": "user",
            "content": (
                f"[较早对话的压缩摘要 · 已压缩 {len(evicted)} 条消息]\n{summary_text}\n[压缩摘要结束，以下是最近的对话]"
            ),
        }
        self._messages = [summary_message] + tail
        self.compactions += 1
        self.last_compacted_count = len(evicted)
        self.evicted_images += getattr(self, "_last_evicted_images", 0)
        self.evicted_tool_results += getattr(self, "_last_evicted_tools", 0)
        self.prefix_epoch += 1
        self.needs_prefill = True
        return True

    def compact_if_needed(self) -> bool:
        return self.should_compact() and self.compact()

    def rollover(self) -> bool:
        """Idle rollover: compact at 85% to the low-water target and mark the
        prefix dirty so the caller can re-prefill the provider cache."""
        return self.should_rollover() and self.compact(force=True)

    # -- diagnostics ------------------------------------------------------

    def describe(self) -> str:
        stats = self.stats()
        return (
            f"{stats['messages']} messages, ~{stats['tokens']} tokens "
            f"(budget {self.budget_tokens}, high {self.high_water_tokens}, target {self.target_tokens}); "
            f"compactions={stats['compactions']}"
        )
