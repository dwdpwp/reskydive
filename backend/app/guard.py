"""Deterministic action-approval policy for Reskydive Brain.

The policy lives in code, not in a model prompt.  The model can describe what
it wants to do (and may ask for approval in its own words), but every side
-effecting action is classified here and must be approved by the user before
the executor is allowed to run it.  Unknown actions are denied by default.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping

POLICY_VERSION = "2026-12-31.1"

# Desktop verbs that are read-only or purely presentational.
SAFE_DESKTOP_VERBS = frozenset({"say", "done", "noop", "escalate", "wait", "ask"})
OVERLAY_VERBS = frozenset({"pen", "marker", "circle", "ellipse", "label", "caption", "clear"})
SAFE_TOOL_NAMES = frozenset({"plan", "update_plan", "recall", "recall_history"})

# Browser actions that only read the sandbox state.  Everything that can
# navigate, click, type or press keys is gated separately.
BROWSER_SAFE_ACTIONS = frozenset({"snapshot", "screenshot", "wait", "close"})
BROWSER_RISKY_ACTIONS = frozenset({"open", "click", "type", "press"})

ALLOW = "allow"
APPROVAL = "approval"
DENY = "deny"

READ_ONLY = "read_only"
SIDE_EFFECT = "side_effect"
UNKNOWN = "unknown"


@dataclass(frozen=True)
class GuardItem:
    """One item extracted from a model step, ready for classification."""

    kind: str  # "ui" | "tool" | "overlay" | "text" | "question"
    verb: str
    args: Mapping[str, Any] = field(default_factory=dict)
    raw: str = ""
    tool_call_id: str | None = None

    def label(self) -> str:
        if self.raw:
            return self.raw
        if self.kind == "tool":
            return f"{self.verb}({self.args})"
        return self.verb


@dataclass(frozen=True)
class GuardDecision:
    item: GuardItem
    outcome: str  # allow | approval | deny
    category: str  # read_only | side_effect | unknown
    reason: str

    @property
    def requires_approval(self) -> bool:
        return self.outcome == APPROVAL

    @property
    def denied(self) -> bool:
        return self.outcome == DENY

    @property
    def allowed(self) -> bool:
        return self.outcome == ALLOW

    @property
    def label(self) -> str:
        return self.item.label()


@dataclass(frozen=True)
class GuardBatch:
    decisions: tuple[GuardDecision, ...]

    @property
    def approvals(self) -> tuple[GuardDecision, ...]:
        return tuple(d for d in self.decisions if d.requires_approval)

    @property
    def allowed(self) -> tuple[GuardDecision, ...]:
        return tuple(d for d in self.decisions if d.allowed)

    @property
    def denied(self) -> tuple[GuardDecision, ...]:
        return tuple(d for d in self.decisions if d.denied)

    @property
    def needs_approval(self) -> bool:
        return bool(self.approvals)

    def approval_detail(self, *, max_lines: int = 40, max_chars: int = 4000) -> str:
        """Human-readable list shown on the approval card."""
        lines: list[str] = []
        for index, decision in enumerate(self.approvals[:max_lines], 1):
            label = " ".join(decision.label.split())
            if len(label) > 120:
                label = label[:119] + "…"
            lines.append(f"{index}. {label}")
        if len(self.approvals) > max_lines:
            lines.append(f"… 另有 {len(self.approvals) - max_lines} 项")
        text = "\n".join(lines)
        if len(text) > max_chars:
            text = text[: max_chars - 1] + "…"
        return text


def _short(value: Any, limit: int = 240) -> str:
    try:
        text = value if isinstance(value, str) else repr(value)
    except Exception:
        text = "<unprintable>"
    text = " ".join(str(text).split())
    return text if len(text) <= limit else text[:limit] + "…"


def _browser_action(args: Mapping[str, Any]) -> str:
    return str(args.get("action") or args.get("op") or args.get("cmd") or "").strip().lower()


def _desktop_decision(item: GuardItem) -> GuardDecision:
    verb = item.verb.strip().lower()
    if verb in SAFE_DESKTOP_VERBS or verb in (OVERLAY_VERBS - {"circle", "ellipse"}):
        return GuardDecision(item, ALLOW, READ_ONLY, "不改变系统状态的桌面动作")
    if verb == "remember":
        return GuardDecision(item, APPROVAL, SIDE_EFFECT, "写入长期记忆需要确认")
    if verb in {"run_bash", "browser"}:
        return GuardDecision(item, APPROVAL, SIDE_EFFECT, "外部命令/浏览器操作需要确认")
    if verb in {
        "click",
        "double_click",
        "right_click",
        "move",
        "drag",
        "stroke",
        "scroll",
        "mouse_down",
        "mouse_up",
        "type",
        "press",
        "hotkey",
        "open_app",
        "open_url",
    }:
        return GuardDecision(item, APPROVAL, SIDE_EFFECT, "键鼠输入或打开应用会改变系统状态")
    if verb in {"circle", "ellipse"}:
        # These are GUI-drag shapes only when no colour/draw mode is given;
        # the parser marks colour-bearing ones as overlays.  Without that
        # metadata we fail closed.
        return GuardDecision(item, APPROVAL, SIDE_EFFECT, "未明确为叠加层的图形动作")
    return GuardDecision(item, DENY, UNKNOWN, "未知桌面动作，默认拒绝")


def _tool_decision(item: GuardItem) -> GuardDecision:
    name = item.verb.strip().lower()
    if name in SAFE_TOOL_NAMES:
        return GuardDecision(item, ALLOW, READ_ONLY, "只读/规划工具")
    if name == "remember":
        return GuardDecision(item, APPROVAL, SIDE_EFFECT, "写入长期记忆需要确认")
    if name == "run_bash":
        return GuardDecision(item, APPROVAL, SIDE_EFFECT, "执行 shell 命令需要确认")
    if name == "browser":
        action = _browser_action(item.args or {})
        if action in BROWSER_SAFE_ACTIONS:
            return GuardDecision(item, ALLOW, READ_ONLY, "浏览器只读操作")
        if action in BROWSER_RISKY_ACTIONS:
            return GuardDecision(item, APPROVAL, SIDE_EFFECT, "浏览器操作需要确认")
        return GuardDecision(item, DENY, UNKNOWN, "未知浏览器动作，默认拒绝")
    return GuardDecision(item, DENY, UNKNOWN, "未知工具，默认拒绝")


def classify(item: GuardItem) -> GuardDecision:
    """Classify one item.  Unknown kinds are denied (fail closed)."""
    if not isinstance(item, GuardItem):
        raise TypeError("classify expects a GuardItem")
    verb = str(item.verb or "").strip().lower()
    if item.kind in {"ui", "overlay", "text", "question"}:
        if item.kind == "question":
            # A model question is not an action; it is allowed as text and
            # never substitutes for an approval of an actual side effect.
            return GuardDecision(item, ALLOW, READ_ONLY, "模型提问不是可执行动作")
        if item.kind == "overlay":
            if verb in OVERLAY_VERBS:
                return GuardDecision(item, ALLOW, READ_ONLY, "叠加层仅绘制用户可见标记")
            return GuardDecision(item, DENY, UNKNOWN, "未知叠加层动作")
        if item.kind == "text":
            if verb in {"say", "done", "noop", "escalate", "ask"}:
                return GuardDecision(item, ALLOW, READ_ONLY, "文本/结束动作")
            return GuardDecision(item, DENY, UNKNOWN, "未知文本动作")
        return _desktop_decision(item)
    if item.kind == "tool":
        return _tool_decision(item)
    return GuardDecision(item, DENY, UNKNOWN, f"未知动作类型：{item.kind}")


def evaluate(items: Iterable[GuardItem]) -> GuardBatch:
    return GuardBatch(tuple(classify(item) for item in items))


def policy_fingerprint() -> str:
    """Stable identifier used by tests and audit logs."""
    return f"reskydive-guard/{POLICY_VERSION}/fail-closed"


def approval_message(batch: GuardBatch, *, ask_text: str = "") -> str:
    """Short message that precedes the numbered detail on the approval card."""
    ask = str(ask_text or "").strip()
    if ask:
        return ask[:240]
    count = len(batch.approvals)
    if count <= 1:
        return "Reskydive 想执行下面的操作，请确认是否允许。"
    return f"Reskydive 想执行下面 {count} 项操作，请确认是否全部允许。"


def describe_denials(batch: GuardBatch) -> str:
    parts = [f"{d.label}: {d.reason}" for d in batch.denied]
    return "\n".join(parts[:20])
