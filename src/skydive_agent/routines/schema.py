"""Routine script schema `routine.script/v1` (spec v0.1 §5.2 / §13, PRD-00 FR-201).

Parses and validates a declarative routine script:

```yaml
schema: routine.script/v1
id: bilibili-search-play
version: 1
status: verified            # draft | verified | quarantined | retired
triggers: ["打开b站搜索{keyword}"]
params:
  keyword: {type: string, required: true}
steps:
  - {kind: action, action: open_url, args: {url: "https://www.bilibili.com"}}
  - {kind: wait_for, expect: text_appears, args: {text: "搜索"}, timeout_ms: 8000}
  - {kind: action, action: type, args: {text: "{keyword}"}}
  - {kind: if, condition: {kind: text_appears, text: "登录"}, then: [...], else: [...]}
  - {kind: loop, max_iterations: 10, steps: [...]}
  - {kind: call, routine: other-routine, args: {}}
on_failure: {mode: escalate}  # escalate | abort | fail
mode: task                  # task | watch
```

Validation errors carry the project's three elements (where / why / how to fix) via
:class:`RoutineSchemaError`.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from .state import TaskKind

SCRIPT_SCHEMA = "routine.script/v1"

#: Script lifecycle (spec v0.2 §7.4): only ``verified`` participates in auto routing.
SCRIPT_STATUSES: tuple[str, ...] = ("draft", "verified", "quarantined", "retired")

#: Failure handling modes (spec v0.1 §5.1 / §9).
FAILURE_MODES: tuple[str, ...] = ("escalate", "abort", "fail")

#: Execution modes (PRD-10 §UC-B3 / spec §7.7).
SCRIPT_MODES: tuple[str, ...] = ("task", "watch")

#: ``wait_for`` expectation kinds.
WAIT_EXPECTS: tuple[str, ...] = (
    "text_appears",
    "text_disappears",
    "image_appears",
    "window_title",
    "app_frontmost",
)

_PLACEHOLDER_RE = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*)\}")
#: A step may not nest deeper than this (spec v0.1 §9 "call 嵌套深度").
MAX_CALL_DEPTH = 3
#: ``loop.max_iterations`` hard cap (spec v0.1 §9).
MAX_LOOP_ITERATIONS = 50


class RoutineSchemaError(ValueError):
    """A routine script violates the schema; carries the three error elements."""

    def __init__(self, message: str, *, field: str = "", hint: str = "") -> None:
        super().__init__(message)
        self.message = message
        self.field = field
        self.hint = hint

    def __str__(self) -> str:  # pragma: no cover - trivial
        return self.message


@dataclass
class RoutineStep:
    """One step of a routine script."""

    kind: TaskKind
    action: str = ""
    args: dict[str, Any] = field(default_factory=dict)
    expect: str = ""
    timeout_ms: int | None = None
    condition: dict[str, Any] = field(default_factory=dict)
    then: list["RoutineStep"] = field(default_factory=list)
    else_: list["RoutineStep"] = field(default_factory=list)
    steps: list["RoutineStep"] = field(default_factory=list)
    max_iterations: int | None = None
    routine: str = ""
    source: dict[str, Any] = field(default_factory=dict)

    def placeholders(self) -> set[str]:
        """Parameter placeholders referenced by this step (``{keyword}`` → ``keyword``)."""
        found: set[str] = set()
        for value in self.args.values():
            if isinstance(value, str):
                found.update(_PLACEHOLDER_RE.findall(value))
        return found


@dataclass
class RoutineScript:
    """A parsed and schema-valid routine script."""

    id: str
    version: int
    status: str
    triggers: list[str]
    steps: list[RoutineStep]
    params: dict[str, Any] = field(default_factory=dict)
    on_failure: dict[str, Any] = field(default_factory=dict)
    mode: str = "task"
    schema: str = SCRIPT_SCHEMA
    raw: dict[str, Any] = field(default_factory=dict)

    @property
    def param_names(self) -> set[str]:
        return set(self.params)

    def all_steps(self) -> list[RoutineStep]:
        """Every step including nested ones (loops / if branches)."""

        out: list[RoutineStep] = []

        def _walk(steps: list[RoutineStep]) -> None:
            for step in steps:
                out.append(step)
                _walk(step.steps)
                _walk(step.then)
                _walk(step.else_)

        _walk(self.steps)
        return out


def _require(payload: dict[str, Any], key: str, *, hint: str) -> Any:
    if key not in payload or payload[key] is None:
        raise RoutineSchemaError(f"缺少必填字段 `{key}`", field=key, hint=hint)
    return payload[key]


def _parse_step(raw: Any, path: str) -> RoutineStep:
    if not isinstance(raw, dict):
        raise RoutineSchemaError(
            f"步骤必须是对象，实际为 {type(raw).__name__}",
            field=path,
            hint="每个步骤写成 `- {kind: action, action: click, args: {...}}`",
        )
    raw_kind = raw.get("kind")
    kind_value = str(raw_kind or "").strip()
    if kind_value not in {k.value for k in TaskKind}:
        raise RoutineSchemaError(
            f"步骤类型 {raw_kind!r} 不受支持",
            field=f"{path}.kind",
            hint="允许值：" + " | ".join(k.value for k in TaskKind),
        )
    kind = TaskKind(kind_value)
    args = raw.get("args") or {}
    if not isinstance(args, dict):
        raise RoutineSchemaError(
            f"步骤参数 `args` 必须是对象，实际为 {type(args).__name__}",
            field=f"{path}.args",
            hint="写成 `args: {url: \"https://…\"}` 这样的键值对",
        )

    step = RoutineStep(
        kind=kind,
        action=str(raw.get("action") or "").strip(),
        args=dict(args),
        expect=str(raw.get("expect") or "").strip(),
        timeout_ms=raw.get("timeout_ms"),
        condition=dict(raw.get("condition") or {}),
        routine=str(raw.get("routine") or "").strip(),
        source=dict(raw.get("source") or {}),
    )

    if kind is TaskKind.ACTION and not step.action:
        raise RoutineSchemaError(
            "action 步骤必须声明 `action`",
            field=f"{path}.action",
            hint="例如 `- {kind: action, action: open_app, args: {text: \"Finder\"}}`",
        )
    if kind is TaskKind.WAIT_FOR:
        if not step.expect:
            raise RoutineSchemaError(
                "wait_for 步骤必须声明 `expect`",
                field=f"{path}.expect",
                hint="允许值：" + " | ".join(WAIT_EXPECTS),
            )
        if step.expect not in WAIT_EXPECTS:
            raise RoutineSchemaError(
                f"wait_for 的 `expect` {step.expect!r} 不受支持",
                field=f"{path}.expect",
                hint="允许值：" + " | ".join(WAIT_EXPECTS),
            )
        if step.timeout_ms is not None and (
            not isinstance(step.timeout_ms, int) or isinstance(step.timeout_ms, bool) or step.timeout_ms <= 0
        ):
            raise RoutineSchemaError(
                f"`timeout_ms` 必须是正整数，实际为 {step.timeout_ms!r}",
                field=f"{path}.timeout_ms",
                hint="示例：`timeout_ms: 8000`（缺省 3000 ms）",
            )
    if kind is TaskKind.IF:
        if not step.condition:
            raise RoutineSchemaError(
                "if 步骤必须声明 `condition`",
                field=f"{path}.condition",
                hint="例如 `- {kind: if, condition: {kind: text_appears, text: \"登录\"}, then: [...]}`",
            )
    if kind is TaskKind.LOOP:
        step.max_iterations = raw.get("max_iterations")
        step.steps = _parse_steps(raw.get("steps"), f"{path}.steps")
        if not step.steps:
            raise RoutineSchemaError(
                "loop 步骤必须包含子步骤 `steps`",
                field=f"{path}.steps",
                hint="例如 `- {kind: loop, max_iterations: 10, steps: [...]}`",
            )
    if kind is TaskKind.CALL:
        if not step.routine:
            raise RoutineSchemaError(
                "call 步骤必须声明 `routine`",
                field=f"{path}.routine",
                hint="例如 `- {kind: call, routine: other-routine, args: {}}`",
            )
    if kind is TaskKind.IF:
        step.then = _parse_steps(raw.get("then"), f"{path}.then")
        step.else_ = _parse_steps(raw.get("else"), f"{path}.else")
    if kind is TaskKind.EXTRACT and not raw.get("source"):
        raise RoutineSchemaError(
            "extract 步骤必须声明 `source`",
            field=f"{path}.source",
            hint="例如 `- {kind: extract, source: {kind: ocr, region: \"...\"}}`",
        )
    return step


def _parse_steps(raw: Any, path: str) -> list[RoutineStep]:
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise RoutineSchemaError(
            f"步骤列表必须是数组，实际为 {type(raw).__name__}",
            field=path,
            hint="写成列表：`- {kind: action, ...}`",
        )
    return [_parse_step(item, f"{path}[{index}]") for index, item in enumerate(raw)]


def parse_script(payload: Any) -> RoutineScript:
    """Validate a raw script mapping and return a :class:`RoutineScript`."""
    if not isinstance(payload, dict):
        raise RoutineSchemaError(
            f"流程脚本必须是对象，实际为 {type(payload).__name__}",
            field="script",
            hint="用 `yaml.safe_load` 读入后传入一个 dict",
        )
    schema = payload.get("schema") or SCRIPT_SCHEMA
    if schema != SCRIPT_SCHEMA:
        raise RoutineSchemaError(
            f"schema {schema!r} 不受支持",
            field="schema",
            hint=f"当前只支持 {SCRIPT_SCHEMA}",
        )

    routine_id = str(_require(payload, "id", hint="例：`id: bilibili-search-play`")).strip()
    if not routine_id:
        raise RoutineSchemaError("`id` 不能为空", field="id", hint="用小写字母与连字符，例如 `bilibili-search-play`")

    version = _require(payload, "version", hint="例：`version: 1`（从 1 开始单调递增）")
    if isinstance(version, bool) or not isinstance(version, int):
        raise RoutineSchemaError(
            f"`version` 必须是整数，实际为 {version!r}",
            field="version",
            hint="例：`version: 1`",
        )
    if version < 1:
        raise RoutineSchemaError(
            f"`version` 必须 ≥ 1，实际为 {version}",
            field="version",
            hint="版本号从 1 开始单调递增",
        )

    status = str(payload.get("status") or "draft").strip()
    if status not in SCRIPT_STATUSES:
        raise RoutineSchemaError(
            f"状态 {status!r} 不受支持",
            field="status",
            hint="允许值：" + " | ".join(SCRIPT_STATUSES),
        )

    triggers_raw = _require(payload, "triggers", hint="例：`triggers: [\"打开b站搜索{keyword}\"]`")
    if not isinstance(triggers_raw, list) or not triggers_raw:
        raise RoutineSchemaError(
            "`triggers` 必须是非空数组",
            field="triggers",
            hint="例：`triggers: [\"打开b站搜索{keyword}\"]`",
        )
    triggers = [str(t).strip() for t in triggers_raw]
    if any(not t for t in triggers):
        raise RoutineSchemaError(
            "`triggers` 中存在空字符串",
            field="triggers",
            hint="删除空项，或写入实际的触发短语",
        )

    params = payload.get("params") or {}
    if not isinstance(params, dict):
        raise RoutineSchemaError(
            f"`params` 必须是对象，实际为 {type(params).__name__}",
            field="params",
            hint="例：`params: {keyword: {type: string, required: true}}`",
        )

    steps = _parse_steps(_require(payload, "steps", hint="例：`steps: [{kind: action, ...}]`"), "steps")
    if not steps:
        raise RoutineSchemaError(
            "`steps` 不能为空",
            field="steps",
            hint="至少写一个动作步骤，例如 `- {kind: action, action: open_app, args: {text: \"Finder\"}}`",
        )

    on_failure = payload.get("on_failure") or {}
    if not isinstance(on_failure, dict):
        raise RoutineSchemaError(
            f"`on_failure` 必须是对象，实际为 {type(on_failure).__name__}",
            field="on_failure",
            hint="例：`on_failure: {mode: escalate}`",
        )
    mode = str(on_failure.get("mode") or "escalate").strip()
    if mode not in FAILURE_MODES:
        raise RoutineSchemaError(
            f"`on_failure.mode` {mode!r} 不受支持",
            field="on_failure.mode",
            hint="允许值：" + " | ".join(FAILURE_MODES),
        )
    on_failure = {**on_failure, "mode": mode}

    script_mode = str(payload.get("mode") or "task").strip()
    if script_mode not in SCRIPT_MODES:
        raise RoutineSchemaError(
            f"`mode` {script_mode!r} 不受支持",
            field="mode",
            hint="允许值：" + " | ".join(SCRIPT_MODES),
        )

    return RoutineScript(
        id=routine_id,
        version=version,
        status=status,
        triggers=triggers,
        steps=steps,
        params=params,
        on_failure=on_failure,
        mode=script_mode,
        schema=schema,
        raw=dict(payload),
    )
