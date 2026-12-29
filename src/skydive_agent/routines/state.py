"""Routine replay state machine primitives (spec v0.1 §5, §10.2).

* ``RunPhase``   — the run-level phases of ``RoutineRunner`` (§5.1);
* ``RunResult``  — the terminal statuses of one replay (§5.1);
* ``TaskKind``   — the step kinds a script may declare (§5.2);
* ``RoutineEscalation`` — the ``seed_context`` payload handed to ``_run_goal`` when a
  replay escalates to the LLM fallback (§10.2).

No I/O happens here: the runner, the store and the compiler build on these types.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any


class RunPhase(str, Enum):
    """Run-level phases of the routine replay state machine (spec §5.1)."""

    MATCHED = "matched"
    PREPARED = "prepared"
    STEPPING = "stepping"
    ESCALATING = "escalating"
    HANDED_OFF = "handed_off"
    COMPLETED = "completed"
    CANCELLED = "cancelled"
    FAILED = "failed"


class RunResult(str, Enum):
    """Terminal status of one replay (spec §5.1)."""

    COMPLETED = "completed"
    ESCALATED = "escalated"
    CANCELLED = "cancelled"
    FAILED = "failed"


class TaskKind(str, Enum):
    """Step kinds a routine script may declare (spec §5.2)."""

    ACTION = "action"
    WAIT_FOR = "wait_for"
    EXTRACT = "extract"
    IF = "if"
    LOOP = "loop"
    CALL = "call"


#: Placeholder written instead of a secret value (spec §10.3).
REDACTED = "***"

#: Parameter names whose values are treated as credentials even without a ``secret`` flag.
_SECRET_KEY_HINTS: tuple[str, ...] = ("password", "passwd", "pwd", "token", "secret", "api_key", "apikey", "credential")


def _is_secret_key(key: str) -> bool:
    lowered = (key or "").strip().lower()
    return any(hint in lowered for hint in _SECRET_KEY_HINTS)


@dataclass
class RoutineEscalation:
    """The ``seed_context`` payload for ``_run_goal(source="routine_fallback")``.

    Mirrors the JSON shape of spec §10.2.  ``params`` / ``vars`` are redacted on
    construction: values of secret slots become ``***`` so the fallback prompt never
    carries a credential (§10.3).
    """

    routine_id: str
    routine_version: int
    goal: str
    params: dict[str, Any] = field(default_factory=dict)
    completed_steps: list[str] = field(default_factory=list)
    divergence: dict[str, Any] = field(default_factory=dict)
    vars: dict[str, Any] = field(default_factory=dict)
    frame_seq: int | None = None
    fallback_index: int = 0
    divergence_id: str | None = None
    experience_hints: list[str] = field(default_factory=list)
    secret_params: tuple[str, ...] = ()

    def _redacted(self, values: dict[str, Any]) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for key, value in (values or {}).items():
            out[key] = REDACTED if (key in self.secret_params or _is_secret_key(key)) else value
        return out

    def to_seed_context(self) -> dict[str, Any]:
        """Render the ``seed_context`` dictionary handed to ``_run_goal`` (§10.2)."""
        payload: dict[str, Any] = {
            "kind": "routine_escalation",
            "routine_id": self.routine_id,
            "routine_version": int(self.routine_version),
            "goal": self.goal,
            "params": self._redacted(self.params),
            "completed_steps": list(self.completed_steps),
            "divergence": dict(self.divergence),
            "vars": self._redacted(self.vars),
            "frame_seq": self.frame_seq,
            "fallback_index": int(self.fallback_index),
            "divergence_id": self.divergence_id,
        }
        if self.experience_hints:
            payload["experience_hints"] = list(self.experience_hints)
        return payload
