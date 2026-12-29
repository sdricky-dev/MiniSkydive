"""RoutineCompiler: promotion candidate → lint → regression → human review → verified script.

Spec references:

* experience spec §8 / §12 row 12 — the promotion candidate
  (``routine.candidate/v1`` under ``<experience dir>/candidates/<id>.json``) is turned
  into a draft routine script and must pass the routine gates; it is **never**
  auto-verified;
* failure-injection revision §7.4 / §7.5 — the gate pipeline
  (schema+lint → dry-run → regression → human review → activate as ``verified``),
  the ``routines/<id>.revisions.jsonl`` audit trail and the ``.history/`` archive;
* PRD-00 FR-202 / FR-203 — ``draft → verified`` lifecycle.

The regression gate here is a **static** gate: it compares the compiled plan
(``dry_run_plan``) against each case's ``expect.actions``; the full fixture replay
needs ``RoutineRunner`` (not implemented yet), so non-``completed`` expectations are
reported as skipped.  Scripts and cases are written as JSON (``routines/<id>.json``
/ ``routines/tests/<id>/<case_id>.json``) because PyYAML is not a project dependency.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

from .lint import lint_script
from .schema import RoutineSchemaError, RoutineScript, parse_script
from .state import TaskKind

CANDIDATE_SCHEMA = "routine.candidate/v1"
REGRESSION_SCHEMA = "routine.regression/v1"
SCRIPT_SCHEMA = "routine.script/v1"

#: Gate order of spec §7.5 (the optional live trial is not part of the static pipeline).
GATE_ORDER: tuple[str, ...] = ("lint", "dry_run", "regression", "human_review")
RISK_LEVELS: tuple[str, ...] = ("low", "medium", "high")

_PLACEHOLDER_RE = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*)\}")
_INT_PARAM_NAMES: frozenset[str] = frozenset({"n"})

#: Summary prefixes emitted by `agent/experience_extractor._describe`.
_SUMMARY_PREFIXES: tuple[tuple[str, str, str], ...] = (
    ("打开应用 ", "open_app", "text"),
    ("打开链接 ", "open_url", "url"),
    ("快捷键 ", "hotkey", "key"),
    ("输入 ", "type", "text"),
    ("按键 ", "press", "key"),
    ("滚动 ", "scroll", "direction"),
    ("双击 ", "double_click", "anchor"),
    ("右键 ", "right_click", "anchor"),
    ("点击 ", "click", "anchor"),
    ("执行命令 ", "bash", "command"),
)
#: Summaries that describe overlay / pointer noise and are not replayable actions.
_NOISE_SUMMARIES: frozenset[str] = frozenset({"绘制标记", "按住界面元素"})
_GENERIC_ANCHORS: frozenset[str] = frozenset({"界面元素", "界面"})


class CompilerError(ValueError):
    """A compiler failure with the project's three error elements (where / why / how)."""

    def __init__(self, message: str, *, field: str = "", hint: str = "") -> None:
        super().__init__(message)
        self.message = message
        self.field = field
        self.hint = hint


@dataclass
class GateResult:
    """Outcome of one verification gate (§7.5)."""

    name: str
    status: str  # pass | fail | pending
    detail: str = ""
    findings: list[dict[str, Any]] = field(default_factory=list)

    @property
    def passed(self) -> bool:
        return self.status == "pass"

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "status": self.status,
            "detail": self.detail,
            "findings": list(self.findings),
        }


@dataclass
class CompilationResult:
    """The full result of compiling one promotion candidate."""

    routine_id: str
    version: int
    candidate_id: str
    script: dict[str, Any]
    gates: list[GateResult]
    regression_cases: list[dict[str, Any]]
    verified: bool = False
    risk: str = "low"
    reviewer: str | None = None
    skipped_steps: list[str] = field(default_factory=list)

    def gate(self, name: str) -> GateResult:
        for gate in self.gates:
            if gate.name == name:
                return gate
        raise KeyError(name)

    def to_dict(self) -> dict[str, Any]:
        return {
            "routine_id": self.routine_id,
            "version": self.version,
            "candidate_id": self.candidate_id,
            "verified": self.verified,
            "risk": self.risk,
            "reviewer": self.reviewer,
            "gates": [g.to_dict() for g in self.gates],
            "regression_cases": list(self.regression_cases),
            "skipped_steps": list(self.skipped_steps),
            "script": self.script,
        }


# ---------------------------------------------------------------------------
# candidate → script draft
# ---------------------------------------------------------------------------


def _placeholders(text: str) -> list[str]:
    return [m.group(1) for m in _PLACEHOLDER_RE.finditer(text or "")]


def summary_to_step(summary: str) -> dict[str, Any] | None:
    """Convert one experience step summary (``打开应用 Finder``) into a script step.

    Returns ``None`` for overlay / pointer noise and unknown summaries.
    """
    text = (summary or "").strip()
    if not text or text in _NOISE_SUMMARIES:
        return None
    for prefix, action, arg_name in _SUMMARY_PREFIXES:
        if not text.startswith(prefix):
            continue
        rest = text[len(prefix) :].strip()
        args: dict[str, Any] = {}
        if rest:
            if action in ("click", "double_click", "right_click", "scroll") and rest in _GENERIC_ANCHORS:
                args = {}
            else:
                args = {arg_name: rest}
        return {"kind": "action", "action": action, "args": args}
    if text in ("拖拽界面元素", "拖拽"):
        return {"kind": "action", "action": "drag", "args": {}}
    return None


def compile_steps(summaries: Iterable[str]) -> tuple[list[dict[str, Any]], list[str]]:
    """Convert candidate step summaries into script steps; returns ``(steps, skipped)``."""
    steps: list[dict[str, Any]] = []
    skipped: list[str] = []
    for summary in summaries or ():
        step = summary_to_step(summary)
        if step is None:
            skipped.append(str(summary))
        else:
            steps.append(step)
    return steps, skipped


def _derive_routine_id(candidate: Mapping[str, Any]) -> str:
    explicit = str(candidate.get("routine_id") or "").strip()
    if explicit:
        return explicit
    source = str(candidate.get("source_experience_id") or "").strip()
    if not source:
        raise CompilerError(
            "候选草稿缺少 source_experience_id（或 routine_id），无法生成流程 id",
            field="source_experience_id",
            hint="重新运行 promotion 生成候选（write_routine_candidate），或在候选 JSON 里补 routine_id",
        )
    slug = re.sub(r"[^a-z0-9-]+", "-", source.lower().replace("_", "-")).strip("-")
    return slug or "routine"


def candidate_to_script(candidate: Mapping[str, Any], *, routine_id: str | None = None) -> dict[str, Any]:
    """Compile a ``routine.candidate/v1`` mapping into a ``routine.script/v1`` draft."""
    if not isinstance(candidate, Mapping):
        raise CompilerError(
            f"候选草稿必须是 JSON 对象，实际为 {type(candidate).__name__}",
            field="candidate",
            hint="传入 write_routine_candidate() 生成的 routine.candidate/v1 JSON",
        )
    schema = candidate.get("schema")
    if schema != CANDIDATE_SCHEMA:
        raise CompilerError(
            f"候选草稿 schema {schema!r} 不受支持",
            field="schema",
            hint=f"需要 {CANDIDATE_SCHEMA}（经验记忆 promotion 生成的 candidates/<id>.json）",
        )
    goal_pattern = str(candidate.get("goal_pattern") or "").strip()
    if not goal_pattern:
        raise CompilerError(
            "候选草稿缺少 goal_pattern，无法生成触发词",
            field="goal_pattern",
            hint="goal_pattern 用作 routine 的 trigger；在经验卡片里补 goal_pattern 后重新 promotion",
        )
    steps, _skipped = compile_steps(candidate.get("steps") or [])
    params: dict[str, Any] = {}
    for name in _placeholders(goal_pattern):
        params[name] = {"type": "int" if name in _INT_PARAM_NAMES else "string", "from": "trigger"}
    for step in steps:
        for value in step.get("args", {}).values():
            if isinstance(value, str):
                for name in _placeholders(value):
                    params.setdefault(
                        name, {"type": "int" if name in _INT_PARAM_NAMES else "string", "from": "step"}
                    )
    return {
        "schema": SCRIPT_SCHEMA,
        "id": routine_id or _derive_routine_id(candidate),
        "version": 1,
        "status": "draft",
        "triggers": [goal_pattern],
        "params": params,
        "steps": steps,
        "on_failure": {"mode": "escalate"},
        "mode": "task",
        "origin": {
            "candidate_schema": CANDIDATE_SCHEMA,
            "source_experience_id": candidate.get("source_experience_id", ""),
            "confidence": candidate.get("confidence", 0.0),
            "success_streak": candidate.get("success_streak", 0),
        },
    }


# ---------------------------------------------------------------------------
# dry-run plan + static regression gate
# ---------------------------------------------------------------------------


def _expand_value(value: Any, params: Mapping[str, Any], unresolved: set[str]) -> Any:
    if not isinstance(value, str):
        return value

    def _sub(match: re.Match[str]) -> str:
        name = match.group(1)
        if name in params:
            return str(params[name])
        unresolved.add(name)
        return match.group(0)

    return _PLACEHOLDER_RE.sub(_sub, value)


def expand_args(args: Mapping[str, Any], params: Mapping[str, Any]) -> tuple[dict[str, Any], list[str]]:
    """Expand ``{placeholder}`` values in step args; returns ``(args, unresolved)``."""
    unresolved: set[str] = set()
    expanded = {key: _expand_value(value, params, unresolved) for key, value in (args or {}).items()}
    return expanded, sorted(unresolved)


def render_action(action: str, args: Mapping[str, Any]) -> str:
    """Render one planned action for regression comparison (deterministic JSON args)."""
    if not args:
        return action
    return f"{action} {json.dumps(dict(args), ensure_ascii=False, sort_keys=True)}"


def dry_run_plan(
    script: RoutineScript, params: Mapping[str, Any] | None = None
) -> tuple[list[str], list[str]]:
    """Expand the script into a static plan; returns ``(plan_lines, unresolved_placeholders)``.

    The plan expands params (defaults from ``script.params`` merged with ``params``) and
    renders every step — action steps as ``action {json args}``, control steps as
    ``wait_for ``…`` / ``loop xN`` / ``if …`` / ``call …``.  Any placeholder that can't
    be resolved is reported (gate 2 of §7.5 fails on undefined variables).
    """
    defaults: dict[str, Any] = {}
    for name, spec in (script.params or {}).items():
        if isinstance(spec, Mapping) and "default" in spec:
            defaults[name] = spec["default"]
    resolved = {**defaults, **dict(params or {})}
    lines: list[str] = []
    unresolved: list[str] = []

    def _note_unresolved(names: Iterable[str]) -> None:
        for name in names:
            if name not in unresolved:
                unresolved.append(name)

    for step in script.all_steps():
        if step.kind is TaskKind.ACTION:
            args, missing = expand_args(step.args, resolved)
            _note_unresolved(missing)
            lines.append(render_action(step.action, args))
        elif step.kind is TaskKind.WAIT_FOR:
            args, missing = expand_args(step.args, resolved)
            _note_unresolved(missing)
            lines.append(f"wait_for {step.expect} {json.dumps(args, ensure_ascii=False, sort_keys=True)}".strip())
        elif step.kind is TaskKind.EXTRACT:
            lines.append(f"extract {json.dumps(step.source, ensure_ascii=False, sort_keys=True)}")
        elif step.kind is TaskKind.IF:
            lines.append(f"if {json.dumps(step.condition, ensure_ascii=False, sort_keys=True)}")
        elif step.kind is TaskKind.LOOP:
            lines.append(f"loop x{step.max_iterations}")
        elif step.kind is TaskKind.CALL:
            lines.append(f"call {step.routine}")
    return lines, unresolved


def regression_case_from_script(
    script: RoutineScript, *, case_id: str | None = None, params: Mapping[str, Any] | None = None
) -> dict[str, Any]:
    """Build the default golden ``happy`` regression case from the compiled script."""
    plan, _unresolved = dry_run_plan(script, params)
    return {
        "schema": REGRESSION_SCHEMA,
        "id": case_id or f"{script.id}__happy",
        "routine_id": script.id,
        "applies_to": f"={script.version}",
        "kind": "golden_trace",
        "tags": ["happy"],
        "params": dict(params or {}),
        "expect": {
            "final_status": "completed",
            "llm_calls": 0,
            "divergences": 0,
            "actions": plan,
        },
    }


def _case_diff(plan: Sequence[str], expected: Sequence[str]) -> list[dict[str, Any]]:
    diff: list[dict[str, Any]] = []
    for index in range(max(len(plan), len(expected))):
        actual = plan[index] if index < len(plan) else None
        want = expected[index] if index < len(expected) else None
        if actual != want:
            diff.append({"path": f"actions[{index}]", "expected": want, "actual": actual})
    return diff


def run_regression(script: RoutineScript, cases: Sequence[Mapping[str, Any]]) -> GateResult:
    """Static regression gate: compare the dry-run plan with each case's expected actions."""
    if not cases:
        return GateResult(
            name="regression",
            status="fail",
            detail="没有回归用例（至少需要 1 个 happy 用例）",
            findings=[
                {
                    "code": "REGRESSION_NO_CASES",
                    "message": "没有提供任何回归用例",
                    "field": "regression_cases",
                    "hint": "提供一个 kind: golden_trace / fixture 的用例，tags 含 happy；缺省可由 compile_candidate 自动生成",
                    "severity": "error",
                }
            ],
        )
    has_happy = any("happy" in (case.get("tags") or []) for case in cases)
    if not has_happy:
        return GateResult(
            name="regression",
            status="fail",
            detail="缺少 happy 回归用例",
            findings=[
                {
                    "code": "REGRESSION_MISSING_HAPPY",
                    "message": "没有 tags 含 happy 的回归用例",
                    "field": "regression_cases",
                    "hint": "至少补一个 happy 用例（expect.final_status: completed），可用回归用例生成器",
                    "severity": "error",
                }
            ],
        )
    findings: list[dict[str, Any]] = []
    passed = 0
    evaluated = 0
    skipped = 0
    for index, case in enumerate(cases):
        case_id = str(case.get("id") or f"case_{index}")
        expect = case.get("expect") or {}
        final_status = str(expect.get("final_status") or "completed")
        if final_status != "completed":
            skipped += 1
            findings.append(
                {
                    "case": case_id,
                    "status": "skipped",
                    "diff": [],
                    "note": f"final_status={final_status} 需要 RoutineRunner（未实现）才能执行",
                }
            )
            continue
        evaluated += 1
        plan, _unresolved = dry_run_plan(script, case.get("params") or {})
        expected_actions = list(expect.get("actions") or [])
        diff = _case_diff(plan, expected_actions)
        if diff:
            findings.append({"case": case_id, "status": "fail", "diff": diff})
        else:
            passed += 1
            findings.append({"case": case_id, "status": "pass", "diff": []})
    ok = evaluated > 0 and passed == evaluated
    detail = f"{passed}/{evaluated} 用例通过"
    if skipped:
        detail += f"（{skipped} 个需 RoutineRunner，已跳过）"
    return GateResult(name="regression", status="pass" if ok else "fail", detail=detail, findings=findings)


# ---------------------------------------------------------------------------
# compile + gates + review
# ---------------------------------------------------------------------------


def _load_candidate(candidate: Mapping[str, Any] | str | Path) -> Mapping[str, Any]:
    if isinstance(candidate, (str, Path)):
        path = Path(candidate).expanduser()
        if not path.is_file():
            raise CompilerError(
                f"候选草稿文件不存在：{path}",
                field="candidate",
                hint="检查路径；候选由经验 promotion 写到 <experience dir>/candidates/<id>.json",
            )
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise CompilerError(
                f"候选草稿文件无法解析：{exc}",
                field="candidate",
                hint="候选文件应为 routine.candidate/v1 的 JSON",
            ) from exc
        if not isinstance(payload, Mapping):
            raise CompilerError(
                "候选草稿文件必须是 JSON 对象",
                field="candidate",
                hint="传入 write_routine_candidate() 生成的 routine.candidate/v1 JSON",
            )
        return payload
    return candidate


def _lint_gate(script_payload: Mapping[str, Any], skipped: list[str]) -> tuple[GateResult, RoutineScript | None]:
    if not script_payload.get("steps"):
        finding = {
            "code": "NO_COMPILABLE_STEPS",
            "message": "候选草稿的步骤摘要都无法编译成可回放动作",
            "field": "steps",
            "hint": "步骤摘要需形如「打开应用 Finder」「点击 搜索框」「输入 发票」「按键 enter」；被跳过的摘要：" + ("、".join(skipped) or "（无）"),
            "severity": "error",
        }
        return GateResult(name="lint", status="fail", detail="没有可编译的步骤", findings=[finding]), None
    try:
        script = parse_script(script_payload)
    except RoutineSchemaError as exc:
        finding = {
            "code": "SCHEMA_INVALID",
            "message": exc.message,
            "field": exc.field,
            "hint": exc.hint,
            "severity": "error",
        }
        return GateResult(name="lint", status="fail", detail=exc.message, findings=[finding]), None
    report = lint_script(script)
    if report.errors:
        return (
            GateResult(
                name="lint",
                status="fail",
                detail=f"{len(report.errors)} 个 lint 错误",
                findings=[e.to_dict() for e in report.errors],
            ),
            script,
        )
    return GateResult(name="lint", status="pass", detail="lint 通过（0 errors）"), script


def _dry_run_gate(script: RoutineScript | None, lint: GateResult) -> GateResult:
    if script is None or not lint.passed:
        return GateResult(name="dry_run", status="pending", detail="lint 未通过，未执行 dry-run")
    plan, unresolved = dry_run_plan(script)
    if unresolved:
        findings = [
            {
                "code": "UNDEFINED_PARAMETER",
                "message": f"步骤引用了未定义的参数 `{{{name}}}`",
                "field": "params",
                "hint": f"在 params 里声明 {name}（或给它默认值），或改写步骤参数",
                "severity": "error",
            }
            for name in unresolved
        ]
        return GateResult(
            name="dry_run",
            status="fail",
            detail=f"{len(unresolved)} 个未定义变量：{', '.join(unresolved)}",
            findings=findings,
        )
    return GateResult(name="dry_run", status="pass", detail=f"{len(plan)} 步可执行计划")


def _regression_gate(
    script: RoutineScript | None,
    dry_run: GateResult,
    cases: Sequence[Mapping[str, Any]] | None,
) -> tuple[GateResult, list[dict[str, Any]]]:
    if script is None or not dry_run.passed:
        return GateResult(name="regression", status="pending", detail="dry-run 未通过，未执行回归"), []
    if cases is None:
        cases = [regression_case_from_script(script)]
    case_list = [dict(case) for case in cases]
    return run_regression(script, case_list), case_list


def _human_review_gate(
    *,
    prerequisites_passed: bool,
    reviewer: str | None,
    risk: str,
    confirm_high_risk: bool,
) -> GateResult:
    if not prerequisites_passed:
        return GateResult(name="human_review", status="pending", detail="前置门禁未通过，等待修复")
    if risk == "high" and not confirm_high_risk:
        return GateResult(
            name="human_review",
            status="fail",
            detail="高风险变更需要 --confirm-high-risk",
            findings=[
                {
                    "code": "HIGH_RISK_UNCONFIRMED",
                    "message": "risk=high 的流程必须显式确认 --confirm-high-risk 后才能批准",
                    "field": "risk",
                    "hint": "确认已审阅改动后带上 --confirm-high-risk 重新审核",
                    "severity": "error",
                }
            ],
        )
    if not reviewer:
        return GateResult(name="human_review", status="pending", detail="等待人工审核批准（reviewer 为空）")
    return GateResult(name="human_review", status="pass", detail=f"审核人：{reviewer}")


def compile_candidate(
    candidate: Mapping[str, Any] | str | Path,
    *,
    routine_id: str | None = None,
    regression_cases: Sequence[Mapping[str, Any]] | None = None,
    reviewer: str | None = None,
    confirm_high_risk: bool = False,
    risk: str = "low",
    now: datetime | None = None,
) -> CompilationResult:
    """Compile one promotion candidate through the §7.5 gates.

    ``reviewer`` supplies the human review decision: without it the ``human_review``
    gate stays ``pending`` and the script stays ``draft`` (never auto-verified). When
    all gates pass and a reviewer is present the script status becomes ``verified``.
    ``regression_cases=None`` auto-generates one golden ``happy`` case from the
    compiled plan; pass a list (possibly empty) to control the suite explicitly.
    """
    if risk not in RISK_LEVELS:
        raise CompilerError(
            f"风险等级 {risk!r} 不受支持",
            field="risk",
            hint="允许值：" + " | ".join(RISK_LEVELS),
        )
    payload = _load_candidate(candidate)
    script_payload = candidate_to_script(payload, routine_id=routine_id)
    skipped = [s for s in (payload.get("steps") or []) if summary_to_step(str(s)) is None]

    lint, script_obj = _lint_gate(script_payload, skipped)
    dry_run = _dry_run_gate(script_obj, lint)
    regression, cases_used = _regression_gate(script_obj, dry_run, regression_cases)
    prereq = lint.passed and dry_run.passed and regression.passed
    human = _human_review_gate(
        prerequisites_passed=prereq,
        reviewer=reviewer,
        risk=risk,
        confirm_high_risk=confirm_high_risk,
    )
    gates = [lint, dry_run, regression, human]
    verified = all(g.passed for g in gates)
    script_payload["status"] = "verified" if verified else "draft"

    return CompilationResult(
        routine_id=script_payload["id"],
        version=int(script_payload["version"]),
        candidate_id=str(payload.get("source_experience_id") or payload.get("routine_id") or ""),
        script=script_payload,
        gates=gates,
        regression_cases=cases_used,
        verified=verified,
        risk=risk,
        reviewer=reviewer if human.passed else None,
        skipped_steps=skipped,
    )


# ---------------------------------------------------------------------------
# publish (§7.4 revisions audit + .history archive + regression cases)
# ---------------------------------------------------------------------------


def script_sha256(payload: Mapping[str, Any]) -> str:
    """Canonical fingerprint of a script payload (§7.4: sorted-key compact JSON → SHA-256)."""
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def publish_result(
    result: CompilationResult,
    *,
    out_dir: str | Path,
    actor: str | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Publish a fully verified compilation (spec §7.4 / §7.5 gate 6 "激活").

    Writes: ``<out_dir>/<id>.json`` (the verified script), the draft archive
    ``<out_dir>/.history/<id>/v<n>.draft.json``, every regression case under
    ``<out_dir>/tests/<id>/<case_id>.json`` and appends ``approve`` / ``apply``
    entries to ``<out_dir>/<id>.revisions.jsonl``.  Refuses unverified results.
    """
    if not result.verified:
        failed = [g.name for g in result.gates if not g.passed]
        raise CompilerError(
            "尚未通过全部门禁，不能发布为 verified 脚本",
            field="verified",
            hint="未通过/待审核的门禁：" + "、".join(failed) + "；补齐后带 reviewer 重新 compile 并 publish",
        )
    out = Path(out_dir).expanduser()
    stamp = (now or datetime.now()).strftime("%Y-%m-%d %H:%M:%S")
    actor_name = actor or result.reviewer or "compiler"
    rid = result.routine_id
    version = result.version

    script_text = json.dumps(result.script, ensure_ascii=False, indent=2) + "\n"
    script_path = out / f"{rid}.json"
    _atomic_write_text(script_path, script_text)

    draft_payload = {**result.script, "status": "draft"}
    history_path = out / ".history" / rid / f"v{version}.draft.json"
    _atomic_write_text(history_path, json.dumps(draft_payload, ensure_ascii=False, indent=2) + "\n")

    case_paths: list[str] = []
    for case in result.regression_cases:
        case_id = str(case.get("id") or f"{rid}__happy")
        case_path = out / "tests" / rid / f"{case_id}.json"
        _atomic_write_text(case_path, json.dumps(case, ensure_ascii=False, indent=2) + "\n")
        case_paths.append(str(case_path))

    sha = script_sha256(result.script)
    gate_results = {g.name: g.status for g in result.gates}
    revisions_path = out / f"{rid}.revisions.jsonl"
    revisions_path.parent.mkdir(parents=True, exist_ok=True)
    entries = [
        {
            "ts": stamp,
            "actor": result.reviewer or actor_name,
            "op": "approve",
            "routine_id": rid,
            "base_version": 0,
            "target_version": version,
            "candidate_id": result.candidate_id,
            "gate_results": gate_results,
        },
        {
            "ts": stamp,
            "actor": actor_name,
            "op": "apply",
            "routine_id": rid,
            "from_version": 0,
            "to_version": version,
            "proposal_id": f"candidate:{result.candidate_id}",
            "script_sha256": sha,
        },
    ]
    with revisions_path.open("a", encoding="utf-8") as fh:
        for entry in entries:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")

    return {
        "routine_id": rid,
        "version": version,
        "script_path": str(script_path),
        "history_path": str(history_path),
        "case_paths": case_paths,
        "revisions_path": str(revisions_path),
        "script_sha256": sha,
    }
