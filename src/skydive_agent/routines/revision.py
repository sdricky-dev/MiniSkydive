"""Revision proposals, version gates, rollback and quarantine (spec: failure-injection §7).

Lifecycle::

    open ──approve──▶ approved ──apply──▶ applied
      │                   │
      ├──reject──▶ rejected
      └──superseded (newer proposal for the same base)

Storage (spec §7.1 / §7.2 / §7.4):

* proposals: ``routines/<id>.proposals/<proposal_id>.yaml`` (``routine.revision/v1``);
* active script: ``routines/<id>.yaml`` (written atomically by :class:`RoutineStore`);
* audit: ``routines/<id>.revisions.jsonl`` (approve / apply / rollback / quarantine);
* rollback: copies an archived version into a **new** version number (never reuses old
  numbers) and re-runs lint; only ``verified`` scripts are auto-routable.

Safety rules (spec §7.3 / §7.5):

* proposals only contain whitelisted diff operations; behavioural changes always bump
  ``version`` by one; high-risk changes (action steps / on_failure / secret slots) are
  never auto-generated and require ``--confirm-high-risk``;
* applying checks the current script's ``script_sha256`` equals ``proposal.base_sha256``
  (otherwise ``conflict``);
* every gate (lint → dry_run → regression → human approval; live trial optional) must
  pass before a proposal becomes ``applied`` / the script becomes ``verified``.
"""
from __future__ import annotations

import json
import re
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Mapping, Sequence

from .compiler import dry_run_plan
from .lint import lint_script
from .schema import RoutineSchemaError, RoutineScript, parse_script
from .state import TaskKind
from .store import (
    RoutineStore,
    RoutineStoreError,
    dump_yaml,
    load_mapping_file,
    script_sha256,
    script_to_payload,
    validate_routine_id,
)

PROPOSAL_SCHEMA = "routine.revision/v1"
PROPOSAL_STATUSES: tuple[str, ...] = ("open", "approved", "rejected", "applied", "superseded")
PROPOSAL_SOURCES: tuple[str, ...] = ("divergence", "regression", "manual", "feedback", "experience")
PROPOSED_BY: tuple[str, ...] = ("offline_llm", "human", "rule")
RISK_LEVELS: tuple[str, ...] = ("none", "low", "medium", "high")
ALLOWED_OPS: tuple[str, ...] = ("replace", "add", "remove")
GATE_NAMES: tuple[str, ...] = ("lint", "dry_run", "regression", "human_review", "live_trial")

_APPEND = "__append__"
_PATH_SEGMENT_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)(?:\[(\d*)\])?$")

#: Fields/paths that can never be weakened by a proposal (spec §7.3 "禁止提案规则").
_HIGH_RISK_PREFIXES: tuple[str, ...] = ("on_failure", "secret", "secret_ref")
_ANCHOR_HINTS: tuple[str, ...] = (".target.rel", ".target.patch", ".roi_pad", ".fallback_anchors", ".target.nth")
_TIMEOUT_HINTS: tuple[str, ...] = ("timeout_ms", "every_ms", ".wait_for")


class RevisionError(ValueError):
    """Revision failure carrying a stable code + three error elements."""

    EXIT_CODES = {
        "VALIDATION_ERROR": 2,
        "FORBIDDEN": 2,
        "NOT_FOUND": 1,
        "CONFLICT": 3,
        "NEEDS_CONFIRM": 3,
        "APPROVAL_REQUIRED": 4,
        "GATE_FAILED": 1,
        "QUARANTINED": 3,
    }

    def __init__(
        self,
        message: str,
        *,
        code: str = "VALIDATION_ERROR",
        field: str = "",
        hint: str = "",
    ) -> None:
        super().__init__(message)
        self.message = message
        self.code = code
        self.field = field
        self.hint = hint

    @property
    def exit_code(self) -> int:
        return self.EXIT_CODES.get(self.code, 1)

    def to_dict(self) -> dict[str, Any]:
        return {"code": self.code, "message": self.message, "field": self.field, "hint": self.hint}

    def __str__(self) -> str:  # pragma: no cover - trivial
        return self.message


# ---------------------------------------------------------------------------
# path helpers
# ---------------------------------------------------------------------------


def _tokenize(path: str) -> list[Any]:
    text = str(path or "").strip()
    if not text:
        raise RevisionError("改动路径 `path` 不能为空", field="changes[].path", hint="例如 `steps[0].timeout_ms`")
    tokens: list[Any] = []
    for segment in text.split("."):
        segment = segment.strip()
        if not segment:
            raise RevisionError(
                f"改动路径 {path!r} 含有空段",
                field="changes[].path",
                hint="使用点号分隔，例如 `steps[0].timeout_ms` 或 `params.keyword.default`",
            )
        match = _PATH_SEGMENT_RE.match(segment)
        if not match:
            raise RevisionError(
                f"无法解析改动路径 {path!r}（段 {segment!r}）",
                field="changes[].path",
                hint="只允许字母/数字/下划线字段名与 `[i]` 索引，例如 `steps[0].timeout_ms`、`triggers[]`",
            )
        name, index = match.group(1), match.group(2)
        tokens.append(name)
        if index is not None:
            tokens.append(_APPEND if index == "" else int(index))
    return tokens


def _walk(payload: Any, tokens: Sequence[Any], *, path: str) -> Any:
    current = payload
    for token in tokens:
        if token == _APPEND:
            if not isinstance(current, list):
                raise RevisionError(
                    f"路径 {path!r} 的 `[]` 只能用于数组",
                    field="changes[].path",
                    hint="例如 `triggers[]`（数组追加）",
                )
            current = current
            continue
        if isinstance(token, int):
            if not isinstance(current, list) or token >= len(current):
                raise RevisionError(
                    f"路径 {path!r} 的索引 [{token}] 越界",
                    field="changes[].path",
                    hint="检查步骤序号（从 0 开始）与当前脚本步骤数",
                )
            current = current[token]
            continue
        if not isinstance(current, dict):
            raise RevisionError(
                f"路径 {path!r} 在 {token!r} 处不是对象",
                field="changes[].path",
                hint="确认路径层级与脚本结构一致",
            )
        # `steps[i].wait_for.timeout_ms` / `steps[i].wait_for`：兼容把 wait_for 步骤
        # 自身当作 `wait_for` 子对象的写法。
        if token == "wait_for" and "wait_for" not in current and str(current.get("kind")) == "wait_for":
            continue
        if token not in current:
            raise RevisionError(
                f"路径 {path!r} 指向不存在的字段 `{token}`",
                field="changes[].path",
                hint=f"可用字段：{', '.join(sorted(current)) or '（空）'}",
            )
        current = current[token]
    return current


def apply_change(payload: dict[str, Any], change: Mapping[str, Any]) -> None:
    """Apply one whitelisted diff change to a script payload (in place)."""
    path = str(change.get("path") or "")
    op = str(change.get("op") or "").strip().lower()
    if op not in ALLOWED_OPS:
        raise RevisionError(
            f"改动 {path!r} 的 op {op!r} 不受支持",
            field="changes[].op",
            hint="允许值：" + " | ".join(ALLOWED_OPS),
        )
    tokens = _tokenize(path)
    if tokens and tokens[-1] == _APPEND:
        parent = _walk(payload, tokens[:-1], path=path)
        if not isinstance(parent, list):
            raise RevisionError(
                f"路径 {path!r} 的父级不是数组",
                field="changes[].path",
                hint="`[]` 追加仅用于 `triggers[]` 这类数组字段",
            )
        if op == "add":
            after = change.get("after")
            parent.extend(after if isinstance(after, list) else [after])
            return
        if op == "replace":
            after = change.get("after")
            if not isinstance(after, list):
                raise RevisionError(
                    f"路径 {path!r} 的 replace 需要数组值",
                    field="changes[].after",
                    hint="例如 `after: [\"打开计算器\"]`",
                )
            parent[:] = after
            return
        raise RevisionError(
            f"路径 {path!r} 不支持 op {op!r}",
            field="changes[].op",
            hint="数组路径支持 add / replace",
        )

    if not tokens:
        raise RevisionError("改动路径为空", field="changes[].path", hint="例如 `steps[0].timeout_ms`")

    # resolve parent
    parent_tokens = tokens[:-1]
    parent: Any
    if not parent_tokens:
        parent = payload
    else:
        parent = _walk(payload, parent_tokens, path=path)
        # `steps[i].wait_for` / `.wait_for.timeout_ms` alias
    last = tokens[-1]
    if isinstance(last, int):
        if not isinstance(parent, list) or last >= len(parent):
            raise RevisionError(
                f"路径 {path!r} 的索引 [{last}] 越界",
                field="changes[].path",
                hint="检查索引是否从 0 开始且不超过数组长度",
            )
        if op == "remove":
            del parent[last]
        else:
            parent[last] = change.get("after")
        return
    if not isinstance(parent, dict):
        raise RevisionError(
            f"路径 {path!r} 的父级不是对象",
            field="changes[].path",
            hint="确认路径层级正确",
        )
    # alias: replacing the wait_for step object itself
    if last == "wait_for" and "wait_for" not in parent and str(parent.get("kind")) == "wait_for":
        if op == "replace":
            after = change.get("after")
            if not isinstance(after, Mapping):
                raise RevisionError(
                    f"路径 {path!r} 的 replace 需要 wait_for 对象",
                    field="changes[].after",
                    hint='例如 `after: {kind: wait_for, expect: text_appears, args: {...}, timeout_ms: 12000}`',
                )
            parent.clear()
            parent.update(dict(after))
            return
        raise RevisionError(
            f"路径 {path!r} 不支持 op {op!r}",
            field="changes[].op",
            hint="对 wait_for 步骤使用 replace / add / remove 子字段",
        )
    if op == "remove":
        if last not in parent:
            raise RevisionError(
                f"路径 {path!r} 指向不存在的字段 `{last}`",
                field="changes[].path",
                hint="只能删除已存在的字段",
            )
        del parent[last]
        return
    if op == "add" and isinstance(parent.get(last), list) and isinstance(change.get("after"), list):
        parent[last].extend(change["after"])
        return
    parent[last] = change.get("after")


def apply_changes_to_payload(payload: Mapping[str, Any], changes: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Deep-copy ``payload`` and apply every change (returns the new payload)."""
    result = json.loads(json.dumps(dict(payload)))
    for change in changes:
        apply_change(result, change)
    return result


# ---------------------------------------------------------------------------
# risk + forbidden rules
# ---------------------------------------------------------------------------


def classify_change_risk(change: Mapping[str, Any]) -> str:
    """Classify one change into ``none | low | medium | high`` (spec §7.3)."""
    path = str(change.get("path") or "")
    op = str(change.get("op") or "").strip().lower()
    after = change.get("after")
    if path.startswith("params.") and path.endswith(".default"):
        return "medium"
    if path.startswith("triggers") or path.endswith(".target.nth") or path.endswith(".nth"):
        return "medium"
    if path in _HIGH_RISK_PREFIXES or any(path == p or path.startswith(p + ".") for p in _HIGH_RISK_PREFIXES):
        return "high"
    if "secret" in path:
        return "high"
    if path in ("steps", "steps[]") or re.match(r"^steps\[\d+\]$", path):
        if op == "add":
            items = after if isinstance(after, list) else [after]
            if items and all(
                isinstance(item, Mapping) and str(item.get("kind")) == "wait_for"
                for item in items
            ):
                return "low"
        return "high"
    if any(hint in path for hint in _ANCHOR_HINTS):
        return "low"
    if any(hint in path for hint in _TIMEOUT_HINTS):
        return "low"
    if path.endswith(".expect") or path.endswith(".condition") or "expect_text" in path:
        return "low"
    if path.startswith("on_failure"):
        return "high"
    return "high"


def overall_risk(changes: Sequence[Mapping[str, Any]]) -> str:
    rank = {"none": 0, "low": 1, "medium": 2, "high": 3}
    worst = "none"
    for change in changes:
        risk = classify_change_risk(change)
        if rank[risk] > rank[worst]:
            worst = risk
    return worst


def _has_assertions(payload: Mapping[str, Any]) -> bool:
    def _walk(steps: Any) -> bool:
        if not isinstance(steps, list):
            return False
        for step in steps:
            if not isinstance(step, Mapping):
                continue
            if str(step.get("kind")) in ("wait_for", "if"):
                return True
            if _walk(step.get("steps")) or _walk(step.get("then")) or _walk(step.get("else")):
                return True
        return False

    return _walk(payload.get("steps"))


def forbidden_findings(
    changes: Sequence[Mapping[str, Any]],
    *,
    original: Mapping[str, Any] | None = None,
    proposed: Mapping[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Return forbidden-rule findings (spec §7.3 "禁止提案规则")."""
    findings: list[dict[str, Any]] = []
    for change in changes:
        path = str(change.get("path") or "")
        head = path.split(".", 1)[0].split("[", 1)[0]
        if head in ("id", "schema", "version", "status"):
            findings.append(
                {
                    "code": "FORBIDDEN_META_FIELD",
                    "field": path,
                    "message": f"禁止通过修订提案修改 `{head}` 字段（由系统自动维护）",
                    "hint": "version 由 apply 自动 +1；id / schema / status 不允许在提案中改动",
                }
            )
    if original is not None and proposed is not None:
        if _has_assertions(original) and not _has_assertions(proposed):
            findings.append(
                {
                    "code": "FORBIDDEN_REMOVE_ALL_ASSERTIONS",
                    "field": "steps",
                    "message": "禁止删除全部断言（wait_for / if），流程会“裸奔”",
                    "hint": "至少保留一个 wait_for / if 断言步骤",
                }
            )
        on_failure = proposed.get("on_failure")
        if isinstance(on_failure, Mapping):
            raw_max = on_failure.get("max_llm_fallbacks")
            if isinstance(raw_max, int) and not isinstance(raw_max, bool) and raw_max > 1:
                findings.append(
                    {
                        "code": "FORBIDDEN_FALLBACK_LIMIT",
                        "field": "on_failure.max_llm_fallbacks",
                        "message": f"禁止把 max_llm_fallbacks 调到超过 1（当前 {raw_max}）",
                        "hint": "最多 1 次 LLM 兜底（规格 §7.3）",
                    }
                )
        triggers = proposed.get("triggers")
        if isinstance(triggers, list):
            for trigger in triggers:
                text = str(trigger or "").strip()
                if 0 < len(text) <= 2:
                    findings.append(
                        {
                            "code": "FORBIDDEN_SHORT_TRIGGER",
                            "field": "triggers",
                            "message": f"触发词 {text!r} 过短（1–2 字），禁止放宽到通用词",
                            "hint": "触发词至少 3 个字符，且避免与其他流程重叠",
                        }
                    )
        for step in proposed.get("steps") or []:
            if not isinstance(step, Mapping):
                continue
            if str(step.get("kind")) == "loop":
                raw_iter = step.get("max_iterations")
                if isinstance(raw_iter, int) and raw_iter > 50:
                    findings.append(
                        {
                            "code": "FORBIDDEN_LOOP_LIMIT",
                            "field": "steps[].max_iterations",
                            "message": f"loop.max_iterations={raw_iter} 超过硬上限 50",
                            "hint": "把 max_iterations 调到 ≤ 50",
                        }
                    )
    return findings


def validate_proposal_payload(proposal: Mapping[str, Any]) -> None:
    """Validate a proposal mapping (schema, enums, changes, forbidden rules)."""
    if not isinstance(proposal, Mapping):
        raise RevisionError("修订提案必须是对象", field="proposal", hint="传入 routine.revision/v1 映射")
    if proposal.get("schema") != PROPOSAL_SCHEMA:
        raise RevisionError(
            f"schema 必须为 {PROPOSAL_SCHEMA!r}，实际为 {proposal.get('schema')!r}",
            field="schema",
            hint=f"写成 `schema: {PROPOSAL_SCHEMA}`",
        )
    for key in ("proposal_id", "routine_id", "base_version", "base_sha256", "target_version", "source", "status", "changes"):
        if key not in proposal or proposal[key] in (None, ""):
            raise RevisionError(f"修订提案缺少必填字段 `{key}`", field=key, hint="补齐 §7.2 字段")
    for key in ("base_version", "target_version"):
        raw = proposal.get(key)
        if isinstance(raw, bool) or not isinstance(raw, int) or raw < 1:
            raise RevisionError(
                f"`{key}` 必须是 ≥ 1 的整数版本号，实际为 {raw!r}",
                field=key,
                hint="版本号从 1 开始单调递增，例如 base_version: 2 / target_version: 3",
            )
    if int(proposal["target_version"]) <= int(proposal["base_version"]):
        raise RevisionError(
            f"target_version ({proposal['target_version']}) 必须大于 base_version ({proposal['base_version']})",
            field="target_version",
            hint="任何行为性改动必须 `version + 1`（纯注释改动不升版、也不生成提案）",
        )
    if proposal.get("status") not in PROPOSAL_STATUSES:
        raise RevisionError(
            f"status {proposal.get('status')!r} 不受支持",
            field="status",
            hint="允许值：" + " | ".join(PROPOSAL_STATUSES),
        )
    if proposal.get("source") not in PROPOSAL_SOURCES:
        raise RevisionError(
            f"source {proposal.get('source')!r} 不受支持",
            field="source",
            hint="允许值：" + " | ".join(PROPOSAL_SOURCES),
        )
    changes = proposal.get("changes")
    if not isinstance(changes, list) or not changes:
        raise RevisionError(
            "修订提案必须包含至少 1 条改动",
            field="changes",
            hint="每条改动写 `{path, op, before?, after, reason}`",
        )
    for index, change in enumerate(changes):
        if not isinstance(change, Mapping):
            raise RevisionError(
                f"changes[{index}] 必须是对象",
                field=f"changes[{index}]",
                hint="写成 `{path: ..., op: replace, after: ...}`",
            )
        if not change.get("path"):
            raise RevisionError(
                f"changes[{index}] 缺少 path",
                field=f"changes[{index}].path",
                hint="例如 `steps[0].timeout_ms`",
            )
        op = str(change.get("op") or "").strip().lower()
        if op not in ALLOWED_OPS:
            raise RevisionError(
                f"changes[{index}].op {op!r} 不受支持",
                field=f"changes[{index}].op",
                hint="允许值：" + " | ".join(ALLOWED_OPS),
            )
        if op in ("replace", "add") and "after" not in change:
            raise RevisionError(
                f"changes[{index}] 的 op={op} 缺少 after",
                field=f"changes[{index}].after",
                hint="写出改动后的值",
            )
        _tokenize(str(change["path"]))
    risk = proposal.get("risk")
    if risk is not None and risk not in RISK_LEVELS:
        raise RevisionError(
            f"risk {risk!r} 不受支持",
            field="risk",
            hint="允许值：" + " | ".join(RISK_LEVELS),
        )


# ---------------------------------------------------------------------------
# proposal dataclass + storage
# ---------------------------------------------------------------------------


@dataclass
class RevisionProposal:
    proposal_id: str
    routine_id: str
    base_version: int
    base_sha256: str
    target_version: int
    source: str
    changes: list[dict[str, Any]]
    summary: str = ""
    status: str = "open"
    risk: str = "low"
    requires_human_approval: bool = True
    proposed_by: str = "rule"
    divergence_refs: list[str] = field(default_factory=list)
    evidence: dict[str, Any] = field(default_factory=dict)
    gates: dict[str, Any] = field(
        default_factory=lambda: {name: None for name in GATE_NAMES}
    )
    decision: dict[str, Any] = field(default_factory=lambda: {"actor": None, "ts": None, "note": None})
    created_at: str = ""
    schema: str = PROPOSAL_SCHEMA

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": self.schema,
            "proposal_id": self.proposal_id,
            "routine_id": self.routine_id,
            "base_version": int(self.base_version),
            "base_sha256": self.base_sha256,
            "target_version": int(self.target_version),
            "created_at": self.created_at,
            "source": self.source,
            "divergence_refs": list(self.divergence_refs),
            "status": self.status,
            "summary": self.summary,
            "changes": [dict(c) for c in self.changes],
            "risk": self.risk,
            "requires_human_approval": bool(self.requires_human_approval),
            "proposed_by": self.proposed_by,
            "evidence": dict(self.evidence),
            "gates": dict(self.gates),
            "decision": dict(self.decision),
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> "RevisionProposal":
        validate_proposal_payload(payload)
        gates = {name: None for name in GATE_NAMES}
        gates.update(dict(payload.get("gates") or {}))
        decision = {"actor": None, "ts": None, "note": None}
        decision.update(dict(payload.get("decision") or {}))
        return cls(
            proposal_id=str(payload["proposal_id"]),
            routine_id=str(payload["routine_id"]),
            base_version=int(payload["base_version"]),
            base_sha256=str(payload["base_sha256"]),
            target_version=int(payload["target_version"]),
            source=str(payload["source"]),
            changes=[dict(c) for c in payload.get("changes") or []],
            summary=str(payload.get("summary") or ""),
            status=str(payload["status"]),
            risk=str(payload.get("risk") or "low"),
            requires_human_approval=bool(payload.get("requires_human_approval", True)),
            proposed_by=str(payload.get("proposed_by") or "rule"),
            divergence_refs=[str(x) for x in (payload.get("divergence_refs") or [])],
            evidence=dict(payload.get("evidence") or {}),
            gates=gates,
            decision=decision,
            created_at=str(payload.get("created_at") or ""),
            schema=str(payload.get("schema") or PROPOSAL_SCHEMA),
        )


def proposals_dir(root: str | Path, routine_id: str) -> Path:
    rid = validate_routine_id(routine_id)
    return Path(root).expanduser() / f"{rid}.proposals"


def proposal_path(root: str | Path, routine_id: str, proposal_id: str) -> Path:
    return proposals_dir(root, routine_id) / f"{proposal_id}.yaml"


def save_proposal(root: str | Path, proposal: RevisionProposal | Mapping[str, Any]) -> Path:
    payload = proposal.to_dict() if isinstance(proposal, RevisionProposal) else dict(proposal)
    validate_proposal_payload(payload)
    path = proposal_path(root, payload["routine_id"], payload["proposal_id"])
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(dump_yaml(payload), encoding="utf-8")
    return path


def _find_proposal_files(root: str | Path) -> list[Path]:
    base = Path(root).expanduser()
    if not base.is_dir():
        return []
    out: list[Path] = []
    for directory in sorted(base.glob("*.proposals")):
        if directory.is_dir():
            out.extend(sorted(directory.glob("*.yaml")))
            out.extend(sorted(directory.glob("*.json")))
    return out


def find_proposal_path(root: str | Path, proposal_id: str) -> Path:
    for path in _find_proposal_files(root):
        if path.stem == proposal_id:
            return path
    raise RevisionError(
        f"未找到修订提案 `{proposal_id}`",
        code="NOT_FOUND",
        field="proposal_id",
        hint="运行 `routine proposal list` 查看已有提案 id",
    )


def load_proposal(root: str | Path, proposal_id: str) -> RevisionProposal:
    path = find_proposal_path(root, proposal_id)
    try:
        payload = load_mapping_file(path, source=str(path))
    except RoutineStoreError as exc:
        raise RevisionError(
            f"修订提案无法解析：{exc.message}",
            code="VALIDATION_ERROR",
            field=exc.field or "proposal",
            hint=exc.hint or "检查 YAML 语法",
        ) from exc
    return RevisionProposal.from_dict(payload)


def list_proposals(
    root: str | Path, routine_id: str | None = None, *, status: str | None = None
) -> list[RevisionProposal]:
    out: list[RevisionProposal] = []
    for path in _find_proposal_files(root):
        if routine_id is not None and not path.parent.name.startswith(f"{routine_id}.proposals"):
            continue
        try:
            payload = load_mapping_file(path, source=str(path))
            proposal = RevisionProposal.from_dict(payload)
        except (RoutineStoreError, RevisionError):
            continue
        if status is not None and proposal.status != status:
            continue
        out.append(proposal)
    out.sort(key=lambda p: (p.created_at, p.proposal_id))
    return out


def next_proposal_id(root: str | Path, routine_id: str) -> str:
    existing = {path.stem for path in _find_proposal_files(root) if path.parent.name == f"{routine_id}.proposals"}
    numbers: list[int] = []
    prefix = f"rev_{routine_id}_"
    for name in existing:
        if name.startswith(prefix):
            tail = name[len(prefix):]
            if tail.isdigit():
                numbers.append(int(tail))
    return f"{prefix}{(max(numbers) + 1 if numbers else 1):04d}"


# ---------------------------------------------------------------------------
# create proposal
# ---------------------------------------------------------------------------


def _now_str(now: datetime | None = None) -> str:
    return (now or datetime.now()).strftime("%Y-%m-%d %H:%M:%S")


def create_proposal(
    root: str | Path,
    routine_id: str,
    *,
    changes: Sequence[Mapping[str, Any]],
    source: str = "manual",
    summary: str = "",
    divergence_refs: Sequence[str] = (),
    proposed_by: str = "rule",
    evidence: Mapping[str, Any] | None = None,
    risk: str | None = None,
    now: datetime | None = None,
    dedupe: bool = True,
) -> RevisionProposal:
    """Validate changes against the active script and persist an ``open`` proposal."""
    if source not in PROPOSAL_SOURCES:
        raise RevisionError(
            f"source {source!r} 不受支持", field="source", hint="允许值：" + " | ".join(PROPOSAL_SOURCES)
        )
    if proposed_by not in PROPOSED_BY:
        raise RevisionError(
            f"proposed_by {proposed_by!r} 不受支持",
            field="proposed_by",
            hint="允许值：" + " | ".join(PROPOSED_BY),
        )
    store = RoutineStore(root)
    script = store.load(routine_id)
    original_payload = script_to_payload(script)
    base_sha = script_sha256(original_payload)

    refs = [str(r) for r in divergence_refs if str(r)]
    if dedupe and refs:
        for existing in list_proposals(root, routine_id, status="open"):
            if set(existing.divergence_refs) & set(refs):
                merged = sorted(set(existing.divergence_refs) | set(refs))
                if merged != existing.divergence_refs:
                    existing.divergence_refs = merged
                    save_proposal(root, existing)
                return existing

    changes_list = [dict(c) for c in changes]
    if not changes_list:
        raise RevisionError(
            "修订提案必须包含至少 1 条改动",
            field="changes",
            hint="例如 `[{path: steps[0].timeout_ms, op: replace, before: 3000, after: 5000, reason: ...}]`",
        )
    proposed_payload = apply_changes_to_payload(original_payload, changes_list)
    proposed_sha = script_sha256(proposed_payload)
    if proposed_sha == base_sha:
        raise RevisionError(
            "改动没有改变脚本行为（规范化 script_sha256 不变），无需创建修订提案",
            code="VALIDATION_ERROR",
            field="changes",
            hint="纯注释/排版改动不升版；确认改动指向行为字段（如 steps[0].timeout_ms）",
        )
    findings = forbidden_findings(changes_list, original=original_payload, proposed=proposed_payload)
    if findings:
        first = findings[0]
        raise RevisionError(
            f"提案违反禁止规则：{first['message']}",
            code="FORBIDDEN",
            field=first["field"],
            hint=first["hint"],
        )
    computed_risk = risk or overall_risk(changes_list)
    if computed_risk not in RISK_LEVELS:
        raise RevisionError(
            f"risk {computed_risk!r} 不受支持", field="risk", hint="允许值：" + " | ".join(RISK_LEVELS)
        )
    # validate the resulting script (schema + lint) early so bad proposals never land
    try:
        parsed_proposed = parse_script(proposed_payload)
    except RoutineSchemaError as exc:
        raise RevisionError(
            f"改动后的脚本不符合 schema：{exc.message}",
            code="VALIDATION_ERROR",
            field=exc.field or "changes",
            hint=exc.hint or "对照 routine.script/v1 schema 修正改动",
        ) from exc
    lint_report = lint_script(parsed_proposed)
    if lint_report.errors:
        first_err = lint_report.errors[0]
        raise RevisionError(
            f"改动后的脚本未通过 lint：{first_err.message}",
            code="VALIDATION_ERROR",
            field=first_err.field or "changes",
            hint=first_err.hint or "运行 `routine lint` 查看全部问题",
        )

    proposal_id = next_proposal_id(root, routine_id)
    target_version = script.version + 1
    from .divergence import redact_value

    clean_evidence = redact_value(dict(evidence or {}))
    proposal = RevisionProposal(
        proposal_id=proposal_id,
        routine_id=routine_id,
        base_version=script.version,
        base_sha256=base_sha,
        target_version=target_version,
        source=source,
        changes=changes_list,
        summary=summary or f"基于 v{script.version} 的 {len(changes_list)} 项修订",
        status="open",
        risk=computed_risk,
        requires_human_approval=True,
        proposed_by=proposed_by,
        divergence_refs=refs,
        evidence=clean_evidence,
        created_at=_now_str(now),
    )
    save_proposal(root, proposal)
    return proposal


def propose_from_divergence(
    root: str | Path,
    routine_id: str,
    divergence: Mapping[str, Any],
    *,
    changes: Sequence[Mapping[str, Any]] | None = None,
    now: datetime | None = None,
) -> RevisionProposal:
    """Create a proposal from a recovered divergence record (spec §7.1).

    Without explicit ``changes`` a conservative low-risk proposal is derived: when the
    failure was a ``wait_for`` timeout, bump that step's timeout by 2000 ms.
    """
    store = RoutineStore(root)
    script = store.load(routine_id)
    payload = script_to_payload(script)
    div_id = str(divergence.get("divergence_id") or "")
    failure = divergence.get("failure") or {}
    if changes is None:
        derived: list[dict[str, Any]] = []
        step_no = int(failure.get("step") or 0)
        steps = payload.get("steps") or []
        if 1 <= step_no <= len(steps) and str(failure.get("step_kind") or "") == "wait_for":
            step = steps[step_no - 1]
            old = step.get("timeout_ms") if isinstance(step.get("timeout_ms"), int) else 3000
            derived.append(
                {
                    "path": f"steps[{step_no - 1}].timeout_ms",
                    "op": "replace",
                    "before": old,
                    "after": int(old) + 2000,
                    "reason": f"兜底记录 {div_id}：{failure.get('code')} 超时，放宽等待",
                }
            )
        if not derived:
            raise RevisionError(
                f"无法从分叉点 {div_id or '（未知）'} 自动推导低风险改动"
                f"（失败步骤类型：{failure.get('step_kind') or '未知'}，失败码：{failure.get('code') or '未知'}）",
                code="VALIDATION_ERROR",
                field="changes",
                hint="显式传入 changes，例如 `[{path: steps[0].timeout_ms, op: replace, after: 5000, reason: 放宽等待}]`",
            )
        changes = derived
    evidence = dict(divergence.get("resolution") or {})
    return create_proposal(
        root,
        routine_id,
        changes=changes,
        source="divergence",
        summary=f"来自分叉点 {div_id} 的修订建议",
        divergence_refs=[div_id] if div_id else [],
        proposed_by="rule",
        evidence=evidence,
        now=now,
    )


# ---------------------------------------------------------------------------
# gates + approve / apply / reject
# ---------------------------------------------------------------------------


def _gate(name: str, status: str, detail: str = "", findings: list | None = None) -> dict[str, Any]:
    return {"name": name, "status": status, "detail": detail, "findings": list(findings or [])}


def evaluate_proposal_gates(
    root: str | Path,
    proposal: RevisionProposal,
    *,
    test_cfg: Any = None,
    max_llm_fallbacks: int = 1,
    gate_overrides: Mapping[str, Any] | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Run lint / dry_run / regression gates on the proposed script (no disk writes)."""
    store = RoutineStore(root)
    script = store.load(proposal.routine_id)
    original_payload = script_to_payload(script)
    proposed_payload = apply_changes_to_payload(original_payload, proposal.changes)
    proposed_payload["version"] = proposal.target_version
    gates: list[dict[str, Any]] = []

    # 1) lint
    try:
        parsed = parse_script(proposed_payload)
        lint_report = lint_script(parsed)
        lint_findings = [f.to_dict() for f in lint_report.errors]
        gates.append(
            _gate("lint", "pass" if not lint_findings else "fail", f"{len(lint_findings)} 条错误" if lint_findings else "schema 与 lint 通过", lint_findings)
        )
    except RoutineSchemaError as exc:
        parsed = None
        gates.append(_gate("lint", "fail", exc.message, [{"code": "SCHEMA_INVALID", "field": exc.field, "message": exc.message, "hint": exc.hint}]))

    # 2) dry_run
    if parsed is not None:
        plan, unresolved = dry_run_plan(parsed)
        findings = [
            {"code": "UNRESOLVED_PLACEHOLDER", "field": "steps", "message": f"未定义变量 {{{name}}}", "hint": "在 params 中声明或改具体值"}
            for name in unresolved
        ]
        gates.append(_gate("dry_run", "pass" if not unresolved else "fail", f"可展开 {len(plan)} 步" if not unresolved else f"未解析变量：{', '.join(unresolved)}", findings))
    else:
        gates.append(_gate("dry_run", "fail", "schema 无效，无法 dry-run"))

    # 3) regression
    if parsed is not None:
        from .regression import discover_cases, run_suite

        cases = discover_cases(root, parsed.id)
        if not cases:
            gates.append(
                _gate(
                    "regression",
                    "fail",
                    "没有回归用例",
                    [{"code": "REGRESSION_NO_CASES", "field": "tests", "message": "缺少回归用例", "hint": f"在 {Path(root) / 'tests' / parsed.id}/ 下添加 fixture 用例"}],
                )
            )
        else:
            suite = run_suite(
                cases,
                parsed,
                routines_root=root,
                test_cfg=test_cfg,
                max_llm_fallbacks=max_llm_fallbacks,
            )
            summary = suite["summary"]
            ok = summary["failed"] == 0 and summary["errors"] == 0 and summary["passed"] > 0
            findings = [
                {"code": "REGRESSION_CASE_FAILED", "case": item["case_id"], "status": item["status"], "diff": item.get("diff") or [], "message": f"用例 {item['case_id']} {item['status']}", "hint": "修复流程或期望"}
                for item in suite["cases"]
                if item["status"] in ("fail", "error")
            ]
            gates.append(_gate("regression", "pass" if ok else "fail", f"{summary['passed']}/{summary['total']} 通过", findings))
    else:
        gates.append(_gate("regression", "fail", "schema 无效，无法跑回归"))

    gates.append(_gate("human_review", "pending", "等待审核人批准"))
    gates.append(_gate("live_trial", "pending", "可选；high 风险变更需要至少 1 次实机试跑"))
    status_map = {gate["name"]: gate["status"] for gate in gates}
    if gate_overrides:
        for gate in gates:
            name = gate["name"]
            if name in gate_overrides:
                override = gate_overrides[name]
                if isinstance(override, Mapping):
                    gate.update({"status": str(override.get("status") or gate["status"]), "detail": str(override.get("detail") or gate["detail"])})
                else:
                    gate["status"] = str(override)
        status_map = {gate["name"]: gate["status"] for gate in gates}
    return gates, status_map


def approve_proposal(
    root: str | Path,
    proposal_id: str,
    *,
    actor: str = "cli",
    confirm_high_risk: bool = False,
    gate_overrides: Mapping[str, Any] | None = None,
    test_cfg: Any = None,
    max_llm_fallbacks: int = 1,
    note: str = "",
    now: datetime | None = None,
    apply: bool = True,
) -> dict[str, Any]:
    """Approve a proposal (running the gates) and, by default, apply it as a new verified version."""
    proposal = load_proposal(root, proposal_id)
    if proposal.status != "open":
        raise RevisionError(
            f"提案 `{proposal_id}` 当前状态为 {proposal.status}，只有 open 提案可以审批",
            code="CONFLICT",
            field="status",
            hint="运行 `routine proposal show <id>` 查看状态；已拒绝/已应用的提案不能重复审批",
        )
    if proposal.risk == "high" and not confirm_high_risk:
        raise RevisionError(
            f"high 风险提案 `{proposal_id}` 需要显式 --confirm-high-risk 才能批准",
            code="APPROVAL_REQUIRED",
            field="confirm_high_risk",
            hint="确认已理解改动影响后，重新执行 `routine proposal approve <id> --confirm-high-risk`",
        )
    store = RoutineStore(root)
    current = store.load(proposal.routine_id)
    current_sha = script_sha256(script_to_payload(current))
    if current_sha != proposal.base_sha256:
        raise RevisionError(
            f"提案 `{proposal_id}` 基于的脚本指纹已过期（conflict）：当前 {current_sha[:12]}… ≠ 提案 {proposal.base_sha256[:12]}…",
            code="CONFLICT",
            field="base_sha256",
            hint="当前脚本已被修改；请基于最新版本重新生成提案（`routine proposal` / `create_proposal`）",
        )

    gates, status_map = evaluate_proposal_gates(
        root,
        proposal,
        test_cfg=test_cfg,
        max_llm_fallbacks=max_llm_fallbacks,
        gate_overrides=gate_overrides,
    )
    failed = [name for name in ("lint", "dry_run", "regression") if status_map.get(name) != "pass"]
    if proposal.risk == "high":
        live = status_map.get("live_trial")
        if live not in ("pass", "pending", None):
            failed.append("live_trial")
        # high risk requires explicit human confirmation even when gates pass
        if not confirm_high_risk:
            failed.append("human_review")
    if failed:
        proposal.gates = {gate["name"]: gate["status"] for gate in gates}
        save_proposal(root, proposal)
        details = "; ".join(
            f"{gate['name']}={gate['status']}" + (f"（{gate['detail']}）" if gate["detail"] else "")
            for gate in gates
            if gate["status"] in ("fail", "pending") and gate["name"] in failed
        )
        raise RevisionError(
            f"提案 `{proposal_id}` 门禁未通过：{details}",
            code="GATE_FAILED",
            field="gates",
            hint="修复失败门禁后重新审批；`routine proposal show <id>` 可查看每条门禁的期望与实际",
        )

    stamp = _now_str(now)
    gates = [
        {**gate, "status": "pass"} if gate["name"] == "human_review" else gate for gate in gates
    ]
    proposal.gates = {gate["name"]: gate["status"] for gate in gates}
    proposal.status = "approved"
    proposal.decision = {"actor": actor, "ts": stamp, "note": note or None}
    save_proposal(root, proposal)
    store.append_revision(
        proposal.routine_id,
        {
            "ts": stamp,
            "actor": actor,
            "op": "approve",
            "proposal_id": proposal.proposal_id,
            "base_version": proposal.base_version,
            "target_version": proposal.target_version,
            "base_sha256": proposal.base_sha256,
            "gate_results": {name: proposal.gates.get(name) for name in ("lint", "dry_run", "regression", "live_trial")},
        },
    )
    if not apply:
        return {"proposal": proposal.to_dict(), "applied": False, "path": str(find_proposal_path(root, proposal.proposal_id))}
    return apply_proposal(root, proposal_id, actor=actor, now=now)


def apply_proposal(
    root: str | Path,
    proposal_id: str,
    *,
    actor: str = "cli",
    now: datetime | None = None,
) -> dict[str, Any]:
    """Apply an ``approved`` proposal: verify base sha, bump version, archive, audit."""
    proposal = load_proposal(root, proposal_id)
    if proposal.status != "approved":
        raise RevisionError(
            f"提案 `{proposal_id}` 当前状态为 {proposal.status}，只有 approved 提案可以 apply",
            code="CONFLICT",
            field="status",
            hint="先执行 `routine proposal approve <id>` 通过门禁",
        )
    store = RoutineStore(root)
    script = store.load(proposal.routine_id)
    original_payload = script_to_payload(script)
    current_sha = script_sha256(original_payload)
    if current_sha != proposal.base_sha256:
        raise RevisionError(
            f"应用提案 `{proposal_id}` 时检测到冲突：当前脚本指纹 {current_sha[:12]}… ≠ base_sha256 {proposal.base_sha256[:12]}…",
            code="CONFLICT",
            field="base_sha256",
            hint="当前版本未被改动；请基于最新脚本重新生成提案后再审批",
        )
    proposed_payload = apply_changes_to_payload(original_payload, proposal.changes)
    proposed_payload["version"] = proposal.target_version
    proposed_payload["status"] = "verified"
    try:
        saved = store.save(proposed_payload, archive=True)
    except RoutineStoreError as exc:
        raise RevisionError(
            f"保存新版本失败：{exc.message}",
            code="VALIDATION_ERROR",
            field=exc.field or "script",
            hint=exc.hint or "运行 `routine lint` 检查脚本",
        ) from exc

    stamp = _now_str(now)
    store.append_revision(
        proposal.routine_id,
        {
            "ts": stamp,
            "actor": actor,
            "op": "apply",
            "routine_id": proposal.routine_id,
            "from_version": proposal.base_version,
            "to_version": proposal.target_version,
            "proposal_id": proposal.proposal_id,
            "script_sha256": saved["sha256"],
        },
    )
    proposal.status = "applied"
    proposal.decision = {**proposal.decision, "actor": actor, "ts": stamp}
    save_proposal(root, proposal)
    return {
        "proposal": proposal.to_dict(),
        "applied": True,
        "script_path": saved["path"],
        "archived": saved["archived"],
        "version": saved["version"],
        "sha256": saved["sha256"],
    }


def reject_proposal(
    root: str | Path,
    proposal_id: str,
    *,
    actor: str = "cli",
    note: str = "",
    now: datetime | None = None,
) -> RevisionProposal:
    proposal = load_proposal(root, proposal_id)
    if proposal.status not in ("open", "approved"):
        raise RevisionError(
            f"提案 `{proposal_id}` 当前状态为 {proposal.status}，不能拒绝",
            code="CONFLICT",
            field="status",
            hint="只有 open / approved 提案可以被拒绝",
        )
    proposal.status = "rejected"
    proposal.decision = {"actor": actor, "ts": _now_str(now), "note": note or None}
    save_proposal(root, proposal)
    return proposal


# ---------------------------------------------------------------------------
# rollback
# ---------------------------------------------------------------------------


def rollback_plan(root: str | Path, routine_id: str, to_version: int) -> dict[str, Any]:
    store = RoutineStore(root)
    current = store.load(routine_id)
    if isinstance(to_version, bool) or not isinstance(to_version, int) or to_version < 1:
        raise RevisionError("`--to` 必须是 ≥ 1 的整数版本号", field="to_version", hint="例如 `--to 2`")
    if to_version == current.version:
        raise RevisionError(
            f"当前已是 v{to_version}，无需回滚",
            code="VALIDATION_ERROR",
            field="to_version",
            hint="指定一个更早的历史版本号（`routine revisions <id>` 可查看）",
        )
    try:
        target = store.load(routine_id, version=to_version)
    except RoutineStoreError as exc:
        raise RevisionError(
            f"找不到历史版本 v{to_version}：{exc.message}",
            code="NOT_FOUND",
            field="to_version",
            hint=exc.hint or "确认 `.history/<id>/` 下已归档该版本",
        ) from exc
    target_payload = script_to_payload(target)
    new_payload = dict(target_payload)
    new_payload["version"] = current.version + 1
    new_payload["status"] = "verified"
    parsed = parse_script(new_payload)
    lint_report = lint_script(parsed)
    return {
        "routine_id": routine_id,
        "from_version": current.version,
        "to_version": to_version,
        "new_version": current.version + 1,
        "payload": new_payload,
        "lint_errors": [f.to_dict() for f in lint_report.errors],
        "target_sha256": script_sha256(target_payload),
        "current_sha256": script_sha256(script_to_payload(current)),
    }


def rollback_routine(
    root: str | Path,
    routine_id: str,
    to_version: int,
    *,
    actor: str = "cli",
    now: datetime | None = None,
    test_cfg: Any = None,
    max_llm_fallbacks: int = 1,
) -> dict[str, Any]:
    plan = rollback_plan(root, routine_id, to_version)
    if plan["lint_errors"]:
        first = plan["lint_errors"][0]
        raise RevisionError(
            f"历史版本 v{to_version} 未通过 lint，不能回滚激活：{first['message']}",
            code="GATE_FAILED",
            field=first.get("field") or "steps",
            hint=first.get("hint") or "修复历史版本或选择其它版本",
        )
    # Same gates as a normal promotion: when regression cases exist they must all pass.
    from .regression import discover_cases, run_suite

    cases = discover_cases(root, routine_id)
    if cases:
        parsed_target = parse_script(plan["payload"])
        suite = run_suite(
            cases,
            parsed_target,
            routines_root=root,
            test_cfg=test_cfg,
            max_llm_fallbacks=max_llm_fallbacks,
        )
        summary = suite["summary"]
        if summary["failed"] > 0 or summary["errors"] > 0 or summary["passed"] == 0:
            raise RevisionError(
                f"历史版本 v{to_version} 回归用例未全部通过（{summary['passed']}/{summary['total']}），不能回滚激活",
                code="GATE_FAILED",
                field="regression",
                hint="运行 `routine test <id> --version <v>` 查看失败用例；修复后再回滚",
            )
    store = RoutineStore(root)
    try:
        saved = store.save(plan["payload"], archive=True)
    except RoutineStoreError as exc:
        raise RevisionError(
            f"回滚写入失败：{exc.message}",
            code="VALIDATION_ERROR",
            field=exc.field or "script",
            hint=exc.hint or "检查历史版本内容与 lint",
        ) from exc
    stamp = _now_str(now)
    store.append_revision(
        routine_id,
        {
            "ts": stamp,
            "actor": actor,
            "op": "rollback",
            "routine_id": routine_id,
            "from_version": plan["from_version"],
            "to_version": plan["to_version"],
            "new_version": plan["new_version"],
            "script_sha256": saved["sha256"],
        },
    )
    return {
        "routine_id": routine_id,
        "from_version": plan["from_version"],
        "to_version": to_version,
        "new_version": saved["version"],
        "script_path": saved["path"],
        "archived": saved["archived"],
        "sha256": saved["sha256"],
    }


# ---------------------------------------------------------------------------
# quarantine / failure-rate tracking
# ---------------------------------------------------------------------------


def _state_path(root: str | Path, routine_id: str) -> Path:
    return Path(root).expanduser() / ".state" / f"{routine_id}.runs.json"


def _load_state(root: str | Path, routine_id: str) -> dict[str, Any]:
    path = _state_path(root, routine_id)
    if not path.is_file():
        return {"version": 0, "consecutive_failures": 0, "recent": []}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"version": 0, "consecutive_failures": 0, "recent": []}
    if not isinstance(data, dict):
        return {"version": 0, "consecutive_failures": 0, "recent": []}
    data.setdefault("consecutive_failures", 0)
    data.setdefault("recent", [])
    return data


def _save_state(root: str | Path, routine_id: str, state: Mapping[str, Any]) -> None:
    path = _state_path(root, routine_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{time.time_ns()}.tmp")
    tmp.write_text(json.dumps(dict(state), ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def load_run_state(root: str | Path, routine_id: str) -> dict[str, Any]:
    """Public read-only view of the consecutive-failure / fallback window state."""
    state = _load_state(root, routine_id)
    recent = list(state.get("recent") or [])
    fallback_count = sum(1 for item in recent if isinstance(item, Mapping) and item.get("fallback"))
    return {
        "routine_id": routine_id,
        "version": int(state.get("version") or 0),
        "consecutive_failures": int(state.get("consecutive_failures") or 0),
        "recent": recent,
        "fallback_rate": (fallback_count / len(recent)) if recent else 0.0,
    }


def record_run_outcome(
    root: str | Path,
    routine_id: str,
    version: int,
    *,
    outcome: str,
    fallback_used: bool = False,
    revision_cfg: Any = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Track consecutive failures / fallback rate and auto-quarantine (spec §7.6).

    ``outcome`` values: ``completed`` (resets streak), ``failed`` /
    ``llm_fallback_failed`` (failure), ``cancelled`` (ignored).
    """
    if outcome == "cancelled":
        return {"quarantined": False, "consecutive_failures": 0, "reason": "cancelled"}
    cfg = revision_cfg
    threshold_failures = int(getattr(cfg, "quarantine_consecutive_failures", 3))
    threshold_rate = float(getattr(cfg, "quarantine_fallback_rate", 0.8))
    state = _load_state(root, routine_id)
    if int(state.get("version") or 0) != int(version):
        state = {"version": int(version), "consecutive_failures": 0, "recent": []}
    failed = outcome in ("failed", "llm_fallback_failed")
    if failed:
        state["consecutive_failures"] = int(state.get("consecutive_failures") or 0) + 1
    else:
        state["consecutive_failures"] = 0
    recent = list(state.get("recent") or [])
    recent.append({"outcome": outcome, "fallback": bool(fallback_used)})
    recent = recent[-10:]
    state["recent"] = recent
    _save_state(root, routine_id, state)

    reason = ""
    warning = ""
    fallback_count = sum(1 for item in recent if item.get("fallback"))
    fallback_rate = (fallback_count / len(recent)) if recent else 0.0
    if failed and state["consecutive_failures"] >= max(1, threshold_failures):
        reason = f"{state['consecutive_failures']} consecutive failures"
    elif len(recent) >= 10 and fallback_rate >= threshold_rate:
        reason = f"fallback rate {fallback_count}/{len(recent)} >= {threshold_rate:.0%}"
    elif len(recent) >= 10 and fallback_rate >= 0.6:
        warning = f"fallback rate {fallback_count}/{len(recent)} >= 60%"
    quarantined = False
    if reason:
        store = RoutineStore(root)
        try:
            current = store.load(routine_id)
        except RoutineStoreError:
            current = None
        if current is not None and current.status == "verified":
            try:
                store.set_status(routine_id, "quarantined", actor="runtime", reason=reason, now=now)
                quarantined = True
            except RoutineStoreError:
                quarantined = False
    return {
        "quarantined": quarantined,
        "consecutive_failures": int(state["consecutive_failures"]),
        "fallback_rate": fallback_rate,
        "reason": reason,
        "warning": warning,
    }


def reinstate_routine(
    root: str | Path,
    routine_id: str,
    *,
    actor: str = "cli",
    reason: str = "",
    test_cfg: Any = None,
    max_llm_fallbacks: int = 1,
    gate_overrides: Mapping[str, Any] | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Reinstate a quarantined routine after lint + regression gates pass (spec §7.6)."""
    store = RoutineStore(root)
    script = store.load(routine_id)
    if script.status != "quarantined":
        raise RevisionError(
            f"流程 `{routine_id}` 当前状态为 {script.status}，只有 quarantined 需要恢复",
            code="CONFLICT",
            field="status",
            hint="用 `routine show <id>` 查看状态",
        )
    lint_report = lint_script(script)
    if lint_report.errors:
        first = lint_report.errors[0]
        raise RevisionError(
            f"恢复失败：lint 未通过（{first.message}）",
            code="GATE_FAILED",
            field=first.field or "steps",
            hint=first.hint or "先修复 lint 错误",
        )
    from .regression import discover_cases, run_suite

    cases = discover_cases(root, routine_id)
    if cases:
        suite = run_suite(cases, script, routines_root=root, test_cfg=test_cfg, max_llm_fallbacks=max_llm_fallbacks)
        summary = suite["summary"]
        if summary["failed"] > 0 or summary["errors"] > 0 or summary["passed"] == 0:
            raise RevisionError(
                f"恢复失败：回归用例未全部通过（{summary['passed']}/{summary['total']}）",
                code="GATE_FAILED",
                field="regression",
                hint="修复回归失败后重试；`routine verify <id>` 可查看门禁表",
            )
    elif gate_overrides and gate_overrides.get("regression") == "pass":
        pass
    else:
        raise RevisionError(
            "恢复失败：没有回归用例（需要至少 1 个通过的回归用例）",
            code="GATE_FAILED",
            field="regression",
            hint=f"在 {Path(root) / 'tests' / routine_id}/ 下补充 fixture 用例",
        )
    entry = store.set_status(
        routine_id,
        "verified",
        actor=actor,
        reason=reason or "reinstate after review",
        now=now,
    )
    return {"routine_id": routine_id, "status": "verified", "revision": entry}
