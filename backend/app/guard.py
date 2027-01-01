"""Deterministic action-approval policy for Reskydive Brain.

The policy lives in code, not in a model prompt.  The model can describe what
it wants to do (and may ask for approval in its own words), but every side
-effecting action is classified here and must be approved by the user before
the executor is allowed to run it.  Unknown actions are denied by default.

``reviewMode`` controls how much of the policy asks for approval:

* ``matters`` (default): only actions with a side effect / risky ``effect``
  need approval; read-only actions run directly.
* ``all``: every executable action (ui/tool/overlay, ...) needs approval;
  pure text actions (``say``/``done``/``noop``/``escalate``/``ask``) do not.
* ``never``: known actions run without an approval prompt, but unknown
  actions, tools and illegal ``effect`` declarations are still denied
  (fail-closed).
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

REVIEW_MODES = frozenset({"matters", "all", "never"})
DEFAULT_REVIEW_MODE = "matters"

# Effect categories a model may declare on a desktop/browser tool call.
EFFECTS = ("none", "move", "send", "pay", "delete", "run", "agree")
UNKNOWN_EFFECT = "unknown"
# Severity ordering: a model-declared effect may only raise this, never lower
# the default derived from the action itself.
EFFECT_SEVERITY: dict[str, int] = {
    "none": 0,
    "move": 1,
    "send": 2,
    "agree": 3,
    "pay": 4,
    "delete": 5,
    "run": 6,
    UNKNOWN_EFFECT: 7,
}
RISKY_EFFECTS = frozenset(EFFECTS) - {"none"}

# Pure text actions never require approval by themselves (unless the model
# explicitly declares a risky effect for them).
TEXT_ONLY_VERBS = frozenset({"say", "done", "noop", "escalate", "ask"})


@dataclass(frozen=True)
class GuardItem:
    """One item extracted from a model step, ready for classification."""

    kind: str  # "ui" | "tool" | "overlay" | "text" | "question"
    verb: str
    args: Mapping[str, Any] = field(default_factory=dict)
    raw: str = ""
    tool_call_id: str | None = None
    effect: str | None = None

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
    effect: str = "none"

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

    def approval_detail(self, *, max_lines: int | None = None, max_chars: int | None = None) -> str:
        """Human-readable list shown on the approval card.

        By default every item is shown with its complete label and effect
        category (no per-item truncation and no silent omissions).  Explicit
        ``max_lines`` / ``max_chars`` caps remain available for callers that
        need them; when either cuts content off, an explicit marker is kept.
        """
        approvals = self.approvals
        if max_lines is not None:
            shown = approvals[:max_lines]
        else:
            shown = approvals
        lines: list[str] = []
        for index, decision in enumerate(shown, 1):
            label = str(decision.label).strip()
            effect = decision.effect or "none"
            lines.append(f"{index}. [{effect}] {label}")
        overflow_marker = ""
        if max_lines is not None and len(approvals) > max_lines:
            overflow_marker = f"… 另有 {len(approvals) - max_lines} 项"
            lines.append(overflow_marker)
        text = "\n".join(lines)
        if max_chars is not None and len(text) > max_chars:
            if overflow_marker and max_chars > len(overflow_marker) + 1:
                # Keep the explicit "另有 N 项" marker visible; only the item
                # body before it is shortened to fit the character budget.
                head = "\n".join(lines[:-1])
                budget = max_chars - len(overflow_marker) - 1
                if len(head) > budget:
                    head = head[: max(0, budget - 1)] + "…"
                text = head + "\n" + overflow_marker
            else:
                marker = "…"
                keep = max(0, max_chars - len(marker))
                text = text[:keep] + marker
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


def _browser_effect(args: Mapping[str, Any]) -> str:
    action = _browser_action(args or {})
    if action in BROWSER_SAFE_ACTIONS:
        return "none"
    if action in {"open", "click"}:
        return "move"
    if action in {"type", "press"}:
        return "send"
    return UNKNOWN_EFFECT


def default_effect(item: GuardItem) -> str:
    """Derive the default effect category for one item."""
    kind = item.kind
    verb = str(item.verb or "").strip().lower()
    if kind in {"text", "question"}:
        return "none"
    if kind == "overlay":
        return "none"
    if kind == "ui":
        if verb in SAFE_DESKTOP_VERBS or verb in TEXT_ONLY_VERBS:
            return "none"
        if verb in {
            "move",
            "click",
            "double_click",
            "right_click",
            "mouse_down",
            "mouse_up",
            "drag",
            "scroll",
            "stroke",
            "open_app",
            "open_url",
        }:
            return "move"
        if verb in {"type", "press", "hotkey"}:
            return "send"
        if verb == "remember":
            return "send"
        if verb == "run_bash":
            return "run"
        if verb == "browser":
            return "move"
        if verb in {"circle", "ellipse"}:
            return "move"
        if verb in OVERLAY_VERBS:
            return "none"
        return UNKNOWN_EFFECT
    if kind == "tool":
        if verb in SAFE_TOOL_NAMES:
            return "none"
        if verb == "remember":
            return "send"
        if verb == "run_bash":
            return "run"
        if verb == "browser":
            return _browser_effect(item.args or {})
        return UNKNOWN_EFFECT
    return UNKNOWN_EFFECT


def _declared_effect(item: GuardItem) -> tuple[str | None, bool]:
    """Return (normalized declared effect or None, illegal flag)."""
    raw = item.effect
    if raw is None:
        return None, False
    if not isinstance(raw, str):
        return None, True
    text = raw.strip().lower()
    if not text:
        return None, False
    if text not in EFFECTS:
        return None, True
    return text, False


def resolve_effect(item: GuardItem) -> tuple[str, bool]:
    """Resolve the effective category for an item.

    Returns ``(effect, illegal)``.  A model-declared effect can only raise the
    risk of the default effect; it can never lower it.
    """
    default = default_effect(item)
    declared, illegal = _declared_effect(item)
    if illegal:
        return UNKNOWN_EFFECT, True
    if declared is None:
        return default, False
    if default == UNKNOWN_EFFECT:
        return UNKNOWN_EFFECT, False
    if EFFECT_SEVERITY.get(declared, 7) >= EFFECT_SEVERITY.get(default, 7):
        return declared, False
    return default, False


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


def _base_classify(item: GuardItem) -> GuardDecision:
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
            if verb in TEXT_ONLY_VERBS:
                return GuardDecision(item, ALLOW, READ_ONLY, "文本/结束动作")
            return GuardDecision(item, DENY, UNKNOWN, "未知文本动作")
        return _desktop_decision(item)
    if item.kind == "tool":
        return _tool_decision(item)
    return GuardDecision(item, DENY, UNKNOWN, f"未知动作类型：{item.kind}")


def classify(item: GuardItem, review_mode: str = DEFAULT_REVIEW_MODE) -> GuardDecision:
    """Classify one item.  Unknown kinds are denied (fail closed)."""
    if not isinstance(item, GuardItem):
        raise TypeError("classify expects a GuardItem")
    mode = str(review_mode or "").strip().lower()
    if mode not in REVIEW_MODES:
        mode = DEFAULT_REVIEW_MODE

    base = _base_classify(item)
    effect, illegal = resolve_effect(item)

    if illegal:
        return GuardDecision(
            item,
            DENY,
            UNKNOWN,
            f"非法 effect 声明：{item.effect!r}，默认拒绝",
            UNKNOWN_EFFECT,
        )

    # Unknown items/tools are denied in every review mode.
    if base.outcome == DENY:
        return GuardDecision(item, base.outcome, base.category, base.reason, effect)
    if effect == UNKNOWN_EFFECT:
        return GuardDecision(item, DENY, base.category, base.reason, UNKNOWN_EFFECT)

    verb = str(item.verb or "").strip().lower()
    pure_text = base.category == READ_ONLY and (item.kind in {"text", "question"} or verb in TEXT_ONLY_VERBS)

    if mode == "never":
        # Never prompt, but only for known/allowed items (unknowns were denied
        # above).  Fail-closed remains for unknown actions and illegal effects.
        return GuardDecision(item, ALLOW, base.category, base.reason, effect)

    if mode == "all":
        if pure_text:
            if effect in RISKY_EFFECTS:
                return GuardDecision(
                    item,
                    APPROVAL,
                    SIDE_EFFECT,
                    f"声明的 effect（{effect}）需要确认",
                    effect,
                )
            return GuardDecision(item, ALLOW, base.category, base.reason, effect)
        if base.outcome == APPROVAL:
            return GuardDecision(item, APPROVAL, base.category, base.reason, effect)
        return GuardDecision(
            item,
            APPROVAL,
            SIDE_EFFECT,
            f"reviewMode=all：所有可执行动作都需要确认（effect: {effect}）",
            effect,
        )

    # Default "matters": only side-effecting / risky-effect actions need approval.
    if base.outcome == APPROVAL:
        return GuardDecision(item, APPROVAL, base.category, base.reason, effect)
    if effect in RISKY_EFFECTS:
        return GuardDecision(
            item,
            APPROVAL,
            SIDE_EFFECT,
            f"副作用或高风险 effect（{effect}）需要确认",
            effect,
        )
    return GuardDecision(item, ALLOW, base.category, base.reason, effect)


def evaluate(items: Iterable[GuardItem], review_mode: str = DEFAULT_REVIEW_MODE) -> GuardBatch:
    return GuardBatch(tuple(classify(item, review_mode=review_mode) for item in items))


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
