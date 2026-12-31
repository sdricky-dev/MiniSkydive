"""Routine script lint rules (spec v0.1 §9 / §14 T11-T12, PRD-00 FR-201).

Lint is the first gate of the promotion pipeline (spec v0.2 §7.5): a script may only
become ``verified`` when lint reports no errors.  Rules implemented here:

* **trigger hygiene** — reject 1–2 character triggers and overlapping triggers
  (spec v0.1 §14 T12: "lint 拒绝 1–2 字触发词");
* **credential rules** — reject plaintext values in ``secret: true`` slots; such slots
  must reference a secret store via ``secret_ref`` (spec v0.1 §14 T11);
* **budget ceilings** — ``loop.max_iterations`` is mandatory and ≤ 50, nesting depth
  ≤ 3 and no recursion into the same routine (spec v0.1 §9);
* **placeholder hygiene** — every ``{param}`` used in a step must be declared in
  ``params`` and every declared param must be used.

Every finding carries the three elements (where / why / how to fix) so the CLI can
render them like the rest of the maintenance surface.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from .schema import MAX_CALL_DEPTH, MAX_LOOP_ITERATIONS, RoutineScript, RoutineStep

#: Minimum trigger length (spec §14 T12).
MIN_TRIGGER_CHARS = 3

_PLACEHOLDER_RE = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*)\}")
#: Params that are always available to steps (the router supplies the matched goal).
BUILTIN_PARAMS: frozenset[str] = frozenset()


@dataclass
class LintFinding:
    """One lint finding (error or warning) with the three error elements."""

    code: str
    message: str
    field: str = ""
    hint: str = ""
    severity: str = "error"

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "message": self.message,
            "field": self.field,
            "hint": self.hint,
            "severity": self.severity,
        }


@dataclass
class LintReport:
    """The outcome of linting one script."""

    routine_id: str
    version: int
    errors: list[LintFinding] = field(default_factory=list)
    warnings: list[LintFinding] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        """True when the script may proceed to the next gate (spec v0.2 §7.5)."""
        return not self.errors

    def to_dict(self) -> dict[str, Any]:
        return {
            "routine_id": self.routine_id,
            "version": self.version,
            "ok": self.ok,
            "errors": [e.to_dict() for e in self.errors],
            "warnings": [w.to_dict() for w in self.warnings],
        }


def _normalize_trigger(text: str) -> str:
    """Normalize a trigger for overlap detection (case/whitespace insensitive)."""
    return re.sub(r"\s+", "", text or "").lower()


def _trigger_shape(text: str) -> str:
    """Normalize a trigger with placeholders stripped.

    ``"打开b站搜索{keyword}"`` → ``"打开b站搜索"``: two triggers whose skeletons are
    prefixes of each other would fire on the same utterance.
    """
    return re.sub(r"\{[^{}]*\}", "", _normalize_trigger(text))


def _depth(steps: list[RoutineStep], depth: int = 1) -> int:
    """Maximum nesting depth of the step tree."""
    deepest = depth
    for step in steps:
        for children in (step.steps, step.then, step.else_):
            if children:
                deepest = max(deepest, _depth(children, depth + 1))
    return deepest


def _lint_triggers(script: RoutineScript, report: LintReport) -> None:
    seen: dict[str, str] = {}
    for index, trigger in enumerate(script.triggers):
        field = f"triggers[{index}]"
        if len(trigger) < MIN_TRIGGER_CHARS:
            report.errors.append(
                LintFinding(
                    code="TRIGGER_TOO_SHORT",
                    message=f"触发词 {trigger!r} 少于 {MIN_TRIGGER_CHARS} 个字符",
                    field=field,
                    hint=f"触发词至少 {MIN_TRIGGER_CHARS} 个字符；太短的词会误命中日常对话，改成更具体的说法",
                )
            )
            continue
        normalized = _normalize_trigger(trigger)
        shape = _trigger_shape(trigger)
        for other_index, other in enumerate(script.triggers[:index]):
            other_norm = _normalize_trigger(other)
            other_shape = _trigger_shape(other)
            if normalized == other_norm or shape == other_shape:
                report.errors.append(
                    LintFinding(
                        code="TRIGGER_OVERLAP",
                        message=f"触发词 {trigger!r} 与 triggers[{other_index}] {other!r} 重复",
                        field=field,
                        hint="删除重复触发词，或把其中一个改写成不同的说法",
                    )
                )
                break
            if (shape and other_shape and (shape.startswith(other_shape) or other_shape.startswith(shape))):
                report.errors.append(
                    LintFinding(
                        code="TRIGGER_OVERLAP",
                        message=f"触发词 {trigger!r} 与 triggers[{other_index}] {other!r} 互相包含",
                        field=field,
                        hint="互相包含的触发词会同时命中，保留更具体的一条",
                    )
                )
                break
        seen[normalized] = trigger


def _lint_secrets(step: RoutineStep, path: str, report: LintReport) -> None:
    args = step.args or {}
    if args.get("secret") is True:
        if not args.get("secret_ref"):
            report.errors.append(
                LintFinding(
                    code="SECRET_PLAINTEXT",
                    message="`secret: true` 的参数必须用 `secret_ref` 引用凭据，不能写明文",
                    field=f"{path}.args.secret_ref",
                    hint="改成 `args: {text: \"***\", secret: true, secret_ref: \"keychain://bilibili/password\"}`",
                )
            )
    for key, value in args.items():
        if key in ("secret_ref",):
            continue
        if isinstance(value, str) and _looks_like_credential(value):
            report.errors.append(
                LintFinding(
                    code="SECRET_PLAINTEXT",
                    message=f"参数 `{key}` 看起来是明文凭据",
                    field=f"{path}.args.{key}",
                    hint="用 `secret: true` + `secret_ref: keychain://<service>/<account>` 引用，不要写明文",
                )
            )


_CREDENTIAL_HINTS = (
    "password",
    "passwd",
    "pwd",
    "token",
    "api_key",
    "apikey",
    "secret",
    "credential",
)


def _looks_like_credential(value: str) -> bool:
    lowered = (value or "").strip().lower()
    if len(lowered) < 6:
        return False
    if any(hint in lowered for hint in _CREDENTIAL_HINTS):
        return True
    return False


def _lint_budget(script: RoutineScript, report: LintReport) -> None:
    for index, step in enumerate(script.all_steps()):
        path = f"steps[{index}]"
        if step.kind.value == "loop":
            if step.max_iterations is None:
                report.errors.append(
                    LintFinding(
                        code="LOOP_MAX_ITERATIONS_MISSING",
                        message="loop 步骤必须声明 `max_iterations`",
                        field=f"{path}.max_iterations",
                        hint=f"加上 `max_iterations: 10`（硬上限 {MAX_LOOP_ITERATIONS}），避免无限循环",
                    )
                )
            elif step.max_iterations > MAX_LOOP_ITERATIONS:
                report.errors.append(
                    LintFinding(
                        code="LOOP_MAX_ITERATIONS_TOO_HIGH",
                        message=f"`max_iterations` {step.max_iterations} 超过硬上限 {MAX_LOOP_ITERATIONS}",
                        field=f"{path}.max_iterations",
                        hint=f"改成 ≤ {MAX_LOOP_ITERATIONS}，或把长循环拆成多个脚本",
                    )
                )
        if step.kind.value == "call" and step.routine == script.id:
            report.errors.append(
                LintFinding(
                    code="RECURSION",
                    message="call 步骤不能调用自身",
                    field=f"{path}.routine",
                    hint="拆成两个脚本，或用条件避免自调用",
                )
            )
    if _depth(script.steps) > MAX_CALL_DEPTH:
        report.errors.append(
            LintFinding(
                code="CALL_DEPTH_TOO_DEEP",
                message=f"步骤嵌套深度超过硬上限 {MAX_CALL_DEPTH}",
                field="steps",
                hint=f"把深层子步骤提成独立的 call 步骤（深度 ≤ {MAX_CALL_DEPTH}）",
            )
        )


def _lint_params(script: RoutineScript, report: LintReport) -> None:
    declared = script.param_names
    used: set[str] = set()
    for step in script.all_steps():
        used.update(step.placeholders())
    for index, step in enumerate(script.all_steps()):
        for placeholder in sorted(step.placeholders()):
            if placeholder in declared or placeholder in BUILTIN_PARAMS:
                continue
            report.errors.append(
                LintFinding(
                    code="UNKNOWN_PLACEHOLDER",
                    message=f"步骤引用了未声明的参数 `{{{placeholder}}}`",
                    field=f"steps[{index}].args",
                    hint=f"在 `params` 里声明 `{placeholder}: {{type: string}}`，或改用已声明的参数",
                )
            )
    for name in sorted(declared - used):
        report.warnings.append(
            LintFinding(
                code="UNUSED_PARAM",
                message=f"参数 `{name}` 已声明但没有任何步骤使用",
                field=f"params.{name}",
                hint="删除未使用的参数，或让某个步骤引用它",
                severity="warning",
            )
        )


def lint_script(script: RoutineScript) -> LintReport:
    """Lint one parsed script and return the report (spec §7.5 gate 1)."""
    report = LintReport(routine_id=script.id, version=script.version)
    _lint_triggers(script, report)
    for index, step in enumerate(script.all_steps()):
        _lint_secrets(step, f"steps[{index}]", report)
    _lint_budget(script, report)
    _lint_params(script, report)
    return report
