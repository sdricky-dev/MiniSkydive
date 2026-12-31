"""Failure taxonomy for routine replay (spec: failure-injection §4).

One canonical failure code per failed replay; the code is written into
``DivergenceRecord.failure.code`` and the ``routine.assert_failed`` /
``routine.failed`` events.

Helpers:

* :func:`classify_failure` — map a runner failure (``check`` / ``step_kind``) onto a
  :class:`FailureCode`;
* :func:`is_retryable` — whether a fresh frame may succeed without escalation;
* :func:`writes_divergence` — ``CANCELLED`` is not a failure and writes no record;
* :func:`allows_escalation` — ``POLICY_BLOCKED`` / ``CANCELLED`` must never fall back
  to the LLM (spec §4 "填写约束").
"""
from __future__ import annotations

from enum import Enum
from typing import Any


class FailureCode(str, Enum):
    """The 10 canonical failure codes of spec §4."""

    LOCATE_MISS = "LOCATE_MISS"
    ASSERT_TIMEOUT = "ASSERT_TIMEOUT"
    ASSERT_MISMATCH = "ASSERT_MISMATCH"
    ACTION_ERROR = "ACTION_ERROR"
    POSTCOND_MISSING = "POSTCOND_MISSING"
    BUDGET_EXCEEDED = "BUDGET_EXCEEDED"
    POLICY_BLOCKED = "POLICY_BLOCKED"
    ENV_CHANGED = "ENV_CHANGED"
    LLM_FALLBACK_FAILED = "LLM_FALLBACK_FAILED"
    CANCELLED = "CANCELLED"


#: All codes in spec order (useful for validation and docs/tests).
FAILURE_CODES: tuple[str, ...] = tuple(code.value for code in FailureCode)

#: Codes that may succeed on a fresh frame / retry (spec §4 "可重试").
_RETRYABLE: frozenset[FailureCode] = frozenset(
    {
        FailureCode.LOCATE_MISS,
        FailureCode.ASSERT_TIMEOUT,
        FailureCode.POSTCOND_MISSING,
        FailureCode.ENV_CHANGED,
    }
)

#: Codes that never escalate to the LLM (spec §4 "填写约束").
_NO_ESCALATION: frozenset[FailureCode] = frozenset(
    {FailureCode.POLICY_BLOCKED, FailureCode.CANCELLED}
)

#: Codes that do not produce a DivergenceRecord.
_NO_DIVERGENCE: frozenset[FailureCode] = frozenset({FailureCode.CANCELLED})

#: Legacy runner check names → canonical code.
_CHECK_ALIASES: dict[str, FailureCode] = {
    "locate_miss": FailureCode.LOCATE_MISS,
    "locator_miss": FailureCode.LOCATE_MISS,
    "assert_timeout": FailureCode.ASSERT_TIMEOUT,
    "timeout": FailureCode.ASSERT_TIMEOUT,
    "assert_mismatch": FailureCode.ASSERT_MISMATCH,
    "mismatch": FailureCode.ASSERT_MISMATCH,
    "action_error": FailureCode.ACTION_ERROR,
    "action_failed": FailureCode.ACTION_ERROR,
    "postcond_missing": FailureCode.POSTCOND_MISSING,
    "budget_exceeded": FailureCode.BUDGET_EXCEEDED,
    "policy_blocked": FailureCode.POLICY_BLOCKED,
    "destructive_blocked": FailureCode.POLICY_BLOCKED,
    "env_changed": FailureCode.ENV_CHANGED,
    "llm_fallback_failed": FailureCode.LLM_FALLBACK_FAILED,
    "cancelled": FailureCode.CANCELLED,
}

#: ``wait_for`` expectation kinds that mean "a target must be located on screen".
_LOCATOR_EXPECTS: frozenset[str] = frozenset(
    {"text_appears", "text_disappears", "image_appears"}
)


def normalize_code(value: Any) -> FailureCode:
    """Coerce a code name / legacy check name to :class:`FailureCode`.

    Unknown values fall back to ``ASSERT_MISMATCH`` (a non-retryable assertion failure)
    so a record always carries a valid enum value.
    """
    if isinstance(value, FailureCode):
        return value
    text = str(value or "").strip()
    if not text:
        return FailureCode.ASSERT_MISMATCH
    upper = text.upper()
    try:
        return FailureCode(upper)
    except ValueError:
        pass
    alias = _CHECK_ALIASES.get(text.lower())
    if alias is not None:
        return alias
    # ``steps_budget`` / ``wall_ms_budget`` / ``loop_max_iterations`` …
    lowered = text.lower()
    if "budget" in lowered or "max_iterations" in lowered:
        return FailureCode.BUDGET_EXCEEDED
    if "cancel" in lowered:
        return FailureCode.CANCELLED
    if "policy" in lowered or "destructive" in lowered:
        return FailureCode.POLICY_BLOCKED
    if "locat" in lowered:
        return FailureCode.LOCATE_MISS
    if "timeout" in lowered:
        return FailureCode.ASSERT_TIMEOUT
    if "action" in lowered:
        return FailureCode.ACTION_ERROR
    return FailureCode.ASSERT_MISMATCH


def classify_failure(
    check: Any,
    step_kind: str = "",
    *,
    locator_all_miss: bool = False,
    budget: bool = False,
    policy_blocked: bool = False,
    cancelled: bool = False,
) -> FailureCode:
    """Map a runner failure (``check`` + ``step_kind`` + hints) onto a failure code.

    Rules (spec §4):

    * explicit hints win (``cancelled`` / ``policy_blocked`` / ``budget``);
    * a ``wait_for`` timeout on a locator expectation whose funnel missed every tier is
      ``LOCATE_MISS``; other wait timeouts are ``ASSERT_TIMEOUT``;
    * an ``action`` failure is ``ACTION_ERROR``;
    * known aliases (``ASSERT_MISMATCH`` …) map directly.
    """
    if cancelled:
        return FailureCode.CANCELLED
    if policy_blocked:
        return FailureCode.POLICY_BLOCKED
    if budget:
        return FailureCode.BUDGET_EXCEEDED
    text = str(check or "").strip()
    lowered = text.lower()
    if lowered in _CHECK_ALIASES:
        return _CHECK_ALIASES[lowered]
    if lowered.startswith(("steps_budget", "wall_ms_budget", "loop_max_iterations")):
        return FailureCode.BUDGET_EXCEEDED
    kind = str(step_kind or "").strip().lower()
    if kind == "budget":
        return FailureCode.BUDGET_EXCEEDED
    if kind == "action":
        return FailureCode.ACTION_ERROR
    if kind == "wait_for":
        if locator_all_miss or text in _LOCATOR_EXPECTS:
            return FailureCode.LOCATE_MISS if locator_all_miss else FailureCode.ASSERT_TIMEOUT
        return FailureCode.ASSERT_TIMEOUT
    if kind == "assert":
        return FailureCode.ASSERT_MISMATCH
    if kind == "locator":
        return FailureCode.LOCATE_MISS
    if kind == "policy":
        return FailureCode.POLICY_BLOCKED
    return normalize_code(text)


def is_retryable(code: FailureCode | str) -> bool:
    return normalize_code(code) in _RETRYABLE


def writes_divergence(code: FailureCode | str) -> bool:
    return normalize_code(code) not in _NO_DIVERGENCE


def allows_escalation(code: FailureCode | str) -> bool:
    return normalize_code(code) not in _NO_ESCALATION
