"""Divergence records ``routine.divergence/v1`` (spec: failure-injection §5).

A :class:`DivergenceRecord` captures the first point where a replay's expected path
diverged from the live desktop: the failure code, step, expectation/observation,
locator tier bookkeeping, completed steps, redacted params/vars, environment and
artifact references.

Storage rules (spec §5.1 / §5.4):

* ``runs/<session_id>/divergences/<divergence_id>.json``;
* written atomically (temp file + ``os.replace``) **before** ``seed_context`` is built;
* append-only except ``resolution``, which is back-filled after the LLM fallback
  returns (``resolve_record`` re-reads, checks the id, updates and atomically writes);
* secrets never reach disk: secret-keyed params/vars and any supplied canary values are
  replaced by ``***``; ``redaction.applied`` / ``fields`` record what was scrubbed;
* retention cleanup removes the oldest records beyond the day / count limits, while
  records referenced by regression cases are kept.
"""
from __future__ import annotations

import json
import os
import sys
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

from .errors import FailureCode, normalize_code
from .state import REDACTED

DIVERGENCE_SCHEMA = "routine.divergence/v1"

#: Allowed ``resolution.path`` values (spec §5.4).
RESOLUTION_PATHS: tuple[str, ...] = ("escalated", "failed", "aborted")

#: Parameter / variable names that are always redacted even without a ``secret`` flag.
_SECRET_KEY_HINTS: tuple[str, ...] = (
    "password",
    "passwd",
    "pwd",
    "token",
    "secret",
    "api_key",
    "apikey",
    "credential",
    "canary",
)

_REQUIRED_TOP_LEVEL: tuple[str, ...] = (
    "schema",
    "divergence_id",
    "ts",
    "ts_str",
    "run_id",
    "session_id",
    "routine",
    "goal",
    "params",
    "failure",
    "completed_steps",
    "vars",
    "environment",
    "artifacts",
    "resolution",
    "redaction",
    "provenance",
)

_REQUIRED_FAILURE: tuple[str, ...] = (
    "code",
    "step",
    "step_kind",
    "message",
    "expectation",
    "observed",
    "budget",
)

_REQUIRED_ROUTINE: tuple[str, ...] = ("id", "version", "status", "script_sha256")


class DivergenceError(ValueError):
    """Invalid divergence record or resolution update (three error elements)."""

    def __init__(self, message: str, *, field: str = "", hint: str = "") -> None:
        super().__init__(message)
        self.message = message
        self.field = field
        self.hint = hint

    def __str__(self) -> str:  # pragma: no cover - trivial
        return self.message


# ---------------------------------------------------------------------------
# redaction
# ---------------------------------------------------------------------------


def _is_secret_key(key: str) -> bool:
    lowered = (key or "").strip().lower()
    return any(hint in lowered for hint in _SECRET_KEY_HINTS)


def redact_value(value: Any, *, secret_keys: Iterable[str] = (), secret_values: Iterable[str] = ()) -> Any:
    """Recursively redact secret-keyed mapping entries and canary values in strings."""
    keys = {str(k) for k in secret_keys if str(k)}
    values = [str(v) for v in secret_values if v is not None and str(v)]
    return _redact(value, keys, values)


def _redact(value: Any, keys: set[str], values: list[str]) -> Any:
    if isinstance(value, Mapping):
        out: dict[str, Any] = {}
        for key, item in value.items():
            if str(key) in keys or _is_secret_key(str(key)):
                out[str(key)] = REDACTED
            else:
                out[str(key)] = _redact(item, keys, values)
        return out
    if isinstance(value, (list, tuple)):
        return [_redact(item, keys, values) for item in value]
    if isinstance(value, str):
        text = value
        for secret in values:
            if secret:
                text = text.replace(secret, REDACTED)
        return text
    return value


# ---------------------------------------------------------------------------
# ids and paths
# ---------------------------------------------------------------------------


def new_divergence_id(now: datetime | None = None) -> str:
    """``div_<YYYYMMDDTHHMMSS>_<6 hex>`` (spec §5.1)."""
    stamp = (now or datetime.now()).strftime("%Y%m%dT%H%M%S")
    return f"div_{stamp}_{uuid.uuid4().hex[:6]}"


def divergences_dir(session_dir: str | Path) -> Path:
    return Path(session_dir).expanduser() / "divergences"


def record_path(session_dir: str | Path, divergence_id: str) -> Path:
    return divergences_dir(session_dir) / f"{divergence_id}.json"


# ---------------------------------------------------------------------------
# build + validate
# ---------------------------------------------------------------------------


def build_record(
    *,
    run_id: str,
    session_id: str,
    routine_id: str,
    routine_version: int,
    routine_status: str,
    script_sha256: str,
    goal: str,
    params: Mapping[str, Any] | None = None,
    failure_code: FailureCode | str = FailureCode.ASSERT_TIMEOUT,
    step: int = 0,
    step_kind: str = "",
    message: str = "",
    expectation: Mapping[str, Any] | None = None,
    observed: Mapping[str, Any] | None = None,
    locator: Mapping[str, Any] | None = None,
    budget: Mapping[str, Any] | None = None,
    completed_steps: Sequence[Any] | None = None,
    vars_: Mapping[str, Any] | None = None,
    environment: Mapping[str, Any] | None = None,
    artifacts: Mapping[str, Any] | None = None,
    resolution_path: str = "escalated",
    redaction_fields: Sequence[str] | None = None,
    provenance: Mapping[str, Any] | None = None,
    secret_keys: Sequence[str] = (),
    secrets: Sequence[str] = (),
    now: datetime | None = None,
    divergence_id: str | None = None,
) -> dict[str, Any]:
    """Build a validated ``routine.divergence/v1`` payload with all §5.3 fields."""
    now_dt = now or datetime.now()
    secret_names = sorted({str(k) for k in secret_keys if str(k)})
    secret_values = [str(v) for v in secrets if v is not None and str(v)]

    params_clean = redact_value(dict(params or {}), secret_keys=secret_names, secret_values=secret_values)
    vars_clean = redact_value(dict(vars_ or {}), secret_keys=secret_names, secret_values=secret_values)

    steps_out: list[dict[str, Any]] = []
    for index, item in enumerate(completed_steps or [], start=1):
        if isinstance(item, Mapping):
            entry = dict(item)
            entry.setdefault("step", index)
            entry.setdefault("kind", "action")
            entry.setdefault("raw", "")
            entry.setdefault("ok", True)
            entry.setdefault("elapsed_ms", 0.0)
        else:
            entry = {"step": index, "kind": "action", "raw": str(item), "ok": True, "elapsed_ms": 0.0}
        entry = redact_value(entry, secret_keys=secret_names, secret_values=secret_values)
        steps_out.append(entry)

    observed_clean = redact_value(dict(observed or {}), secret_keys=secret_names, secret_values=secret_values)
    observed_clean.setdefault("summary", message)
    locator_clean = dict(locator or {})
    locator_clean.setdefault("tiers_tried", [])
    locator_clean.setdefault("tier_results", [])
    budget_clean = dict(budget or {})
    budget_clean.setdefault("steps_used", 0)
    budget_clean.setdefault("elapsed_ms", 0.0)
    environment_clean = dict(environment or {})
    environment_clean.setdefault("platform", sys.platform)
    environment_clean.setdefault("display_id", None)
    environment_clean.setdefault("display_bounds", None)
    environment_clean.setdefault("frame_size", None)
    environment_clean.setdefault("scale", 1.0)
    environment_clean.setdefault("dpi", None)
    environment_clean.setdefault("window_bounds", None)
    environment_clean.setdefault("cursor_display", None)
    artifacts_clean = dict(artifacts or {})
    artifacts_clean.setdefault("frames_before", [])
    artifacts_clean.setdefault("frame_at_failure", None)
    artifacts_clean.setdefault("patches", [])
    artifacts_clean.setdefault("history_line", None)
    artifacts_clean.setdefault("events_idx", None)

    fields = sorted(set(secret_names) | {str(f) for f in (redaction_fields or []) if str(f)})
    applied = bool(fields or secret_values)
    if secret_values:
        fields = sorted(set(fields) | {"<canary>"})

    payload: dict[str, Any] = {
        "schema": DIVERGENCE_SCHEMA,
        "divergence_id": divergence_id or new_divergence_id(now_dt),
        "ts": time.time() if now is None else now_dt.timestamp(),
        "ts_str": now_dt.strftime("%Y-%m-%d %H:%M:%S.%f")[:-3],
        "run_id": str(run_id),
        "session_id": str(session_id),
        "routine": {
            "id": str(routine_id),
            "version": int(routine_version),
            "status": str(routine_status),
            "script_sha256": str(script_sha256),
        },
        "goal": redact_value(str(goal), secret_values=secret_values),
        "params": params_clean,
        "failure": {
            "code": normalize_code(failure_code).value,
            "step": int(step),
            "step_kind": str(step_kind),
            "message": redact_value(str(message), secret_values=secret_values),
            "expectation": redact_value(dict(expectation or {}), secret_values=secret_values),
            "observed": observed_clean,
            "locator": locator_clean,
            "budget": budget_clean,
        },
        "completed_steps": steps_out,
        "vars": vars_clean,
        "environment": environment_clean,
        "artifacts": artifacts_clean,
        "resolution": {"path": resolution_path},
        "redaction": {"applied": applied, "fields": fields},
        "provenance": {
            "recorded_by": "RoutineRunner",
            **dict(provenance or {}),
        },
    }
    validate_record(payload)
    return payload


def validate_record(record: Any) -> None:
    """Validate a divergence record; raises :class:`DivergenceError` with field/hint."""
    if not isinstance(record, Mapping):
        raise DivergenceError(
            "DivergenceRecord 必须是 JSON 对象",
            field="record",
            hint="传入 dict（build_record 的返回值或读取的 JSON）",
        )
    for key in _REQUIRED_TOP_LEVEL:
        if key not in record:
            raise DivergenceError(
                f"DivergenceRecord 缺少必填字段 `{key}`",
                field=key,
                hint="使用 build_record() 生成完整记录，或补齐 §5.3 字段规格表要求的字段",
            )
    if record.get("schema") != DIVERGENCE_SCHEMA:
        raise DivergenceError(
            f"schema 必须为 {DIVERGENCE_SCHEMA!r}，实际为 {record.get('schema')!r}",
            field="schema",
            hint=f"写成 `schema: {DIVERGENCE_SCHEMA}`",
        )
    routine = record.get("routine")
    if not isinstance(routine, Mapping):
        raise DivergenceError("`routine` 必须是对象", field="routine", hint="{id, version, status, script_sha256}")
    for key in _REQUIRED_ROUTINE:
        if key not in routine:
            raise DivergenceError(f"`routine` 缺少必填字段 `{key}`", field=f"routine.{key}", hint="补齐脚本版本与指纹")
    failure = record.get("failure")
    if not isinstance(failure, Mapping):
        raise DivergenceError("`failure` 必须是对象", field="failure", hint="见 §5.3 failure.* 字段")
    for key in _REQUIRED_FAILURE:
        if key not in failure:
            raise DivergenceError(
                f"`failure` 缺少必填字段 `{key}`",
                field=f"failure.{key}",
                hint="使用 build_record() 生成完整 failure 块",
            )
    try:
        FailureCode(str(failure.get("code")))
    except ValueError as exc:
        raise DivergenceError(
            f"failure.code {failure.get('code')!r} 不是合法失败码",
            field="failure.code",
            hint="允许值：" + " | ".join(code.value for code in FailureCode),
        ) from exc
    resolution = record.get("resolution")
    if not isinstance(resolution, Mapping) or resolution.get("path") not in RESOLUTION_PATHS:
        raise DivergenceError(
            f"resolution.path 必须是 {' | '.join(RESOLUTION_PATHS)} 之一",
            field="resolution.path",
            hint='初始写 "escalated"（等待回填）、"failed" 或 "aborted"（策略拒绝）',
        )
    redaction = record.get("redaction")
    if not isinstance(redaction, Mapping) or "applied" not in redaction:
        raise DivergenceError(
            "`redaction` 必须包含 applied 字段",
            field="redaction.applied",
            hint='写成 `{applied: false, fields: []}` 或由 build_record() 生成',
        )


# ---------------------------------------------------------------------------
# persistence
# ---------------------------------------------------------------------------


def _atomic_write_json(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    last_exc: Exception | None = None
    for attempt in range(60):
        try:
            os.replace(tmp, path)
            return
        except PermissionError as exc:  # Windows: a concurrent reader may hold the target briefly
            last_exc = exc
            time.sleep(0.005 + min(0.05, attempt * 0.001))
    try:
        tmp.unlink()
    except OSError:
        pass
    if last_exc is not None:
        raise last_exc


def write_record(session_dir: str | Path, record: Mapping[str, Any]) -> Path:
    """Atomically write a divergence record; returns the file path."""
    validate_record(record)
    divergence_id = str(record["divergence_id"])
    if not divergence_id or "/" in divergence_id or "\\" in divergence_id or divergence_id.startswith("."):
        raise DivergenceError(
            f"divergence_id {divergence_id!r} 不合法",
            field="divergence_id",
            hint="使用 new_divergence_id() 生成（div_<时间戳>_<6 位 hex>）",
        )
    path = record_path(session_dir, divergence_id)
    _atomic_write_json(path, record)
    return path


def record_failure(
    session_dir: str | Path,
    *,
    secrets: Sequence[str] = (),
    **kwargs: Any,
) -> tuple[dict[str, Any], Path]:
    """Build + validate + atomically write a divergence record."""
    record = build_record(secrets=secrets, **kwargs)
    path = write_record(session_dir, record)
    return record, path


def read_record(path: str | Path) -> dict[str, Any]:
    p = Path(path).expanduser()
    if not p.is_file():
        raise DivergenceError(
            f"未找到分叉点记录：{p}",
            field="path",
            hint="确认 session 目录或 divergence_id 是否正确（`routine divergence list` 可列出）",
        )
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise DivergenceError(
            f"分叉点记录无法解析：{exc}",
            field="path",
            hint=f"检查 {p} 是否为合法 JSON；损坏记录不会自动覆盖",
        ) from exc
    validate_record(data)
    return data


def find_record(session_dir: str | Path, divergence_id: str) -> dict[str, Any]:
    return read_record(record_path(session_dir, divergence_id))


def resolve_record(
    path: str | Path,
    *,
    llm_outcome: str,
    recovered: bool,
    after_actions: Sequence[Any] | None = None,
    recovery_evidence: Any = None,
    secrets: Sequence[str] = (),
    resolved_ts: float | None = None,
) -> dict[str, Any]:
    """Back-fill ``resolution`` after the LLM fallback returns (spec §5.4).

    The record is re-read, its id is preserved, ``resolution`` is updated and the file
    is atomically replaced. Other fields are never modified.
    """
    p = Path(path).expanduser()
    record = read_record(p)
    original_id = record.get("divergence_id")
    resolution = dict(record.get("resolution") or {})
    actions_clean = redact_value(list(after_actions or []), secret_values=secrets)
    evidence_clean = redact_value(recovery_evidence, secret_values=secrets)
    resolution.update(
        {
            "path": resolution.get("path") if resolution.get("path") in ("escalated", "failed") else "escalated",
            "llm_outcome": str(llm_outcome or "unknown"),
            "recovered": bool(recovered),
            "resolved_ts": time.time() if resolved_ts is None else resolved_ts,
            "after_actions": actions_clean,
            "recovery_evidence": evidence_clean,
        }
    )
    updated = {**record, "resolution": resolution}
    if updated.get("divergence_id") != original_id:  # pragma: no cover - defensive
        raise DivergenceError(
            "回填前后 divergence_id 不一致，拒绝写入",
            field="divergence_id",
            hint="记录文件可能被并发改写；请检查是否有其他进程在修改同一 divergence",
        )
    validate_record(updated)
    _atomic_write_json(p, updated)
    return updated


def annotate_record(
    session_dir: str | Path,
    divergence_id: str,
    *,
    note: str = "",
    actor: str = "cli",
    now: float | None = None,
) -> dict[str, Any]:
    """Mark a divergence as reviewed (keeps the file; adds a ``review`` block)."""
    path = record_path(session_dir, divergence_id)
    record = read_record(path)
    record["review"] = {
        "resolved": True,
        "note": str(note or ""),
        "actor": str(actor or "cli"),
        "ts": time.time() if now is None else now,
    }
    _atomic_write_json(path, record)
    return record


def list_records(session_dir: str | Path) -> list[dict[str, Any]]:
    """All readable divergence records under ``session_dir`` (newest first)."""
    directory = divergences_dir(session_dir)
    if not directory.is_dir():
        return []
    out: list[dict[str, Any]] = []
    for path in sorted(directory.glob("div_*.json")):
        try:
            out.append(read_record(path))
        except DivergenceError:
            continue
    out.sort(key=lambda item: float(item.get("ts") or 0.0), reverse=True)
    return out


def cleanup(
    session_dir: str | Path,
    *,
    retention_days: int = 90,
    max_records: int = 500,
    keep_ids: Iterable[str] = (),
    now: float | None = None,
    dry_run: bool = False,
) -> list[str]:
    """Remove the oldest records beyond the retention limits; returns removed ids.

    ``keep_ids`` (records referenced by regression cases) are never removed.
    """
    directory = divergences_dir(session_dir)
    if not directory.is_dir():
        return []
    keep = {str(item) for item in keep_ids}
    entries: list[tuple[float, str, Path]] = []
    for path in directory.glob("div_*.json"):
        divergence_id = path.stem
        if divergence_id in keep:
            continue
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
            ts = float(payload.get("ts") or path.stat().st_mtime)
        except (OSError, ValueError, TypeError):
            ts = path.stat().st_mtime
        entries.append((ts, divergence_id, path))
    entries.sort(key=lambda item: item[0])
    cutoff = (time.time() if now is None else now) - max(0, int(retention_days)) * 86400
    removed: list[str] = []
    keep_count = len(keep)
    remaining = len(entries)
    for ts, divergence_id, path in list(entries):
        expired = retention_days > 0 and ts < cutoff
        over_limit = max_records > 0 and (remaining + keep_count) > max_records
        if not (expired or over_limit):
            continue
        if not dry_run:
            try:
                path.unlink()
            except OSError:
                continue
        removed.append(divergence_id)
        remaining -= 1
    return removed


@dataclass
class DivergenceStats:
    """Small summary used by CLI/API listings."""

    total: int = 0
    by_code: dict[str, int] = field(default_factory=dict)
    recovered: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {"total": self.total, "by_code": dict(self.by_code), "recovered": self.recovered}


def summarize(records: Sequence[Mapping[str, Any]]) -> DivergenceStats:
    stats = DivergenceStats(total=len(records))
    for record in records:
        code = str((record.get("failure") or {}).get("code") or "UNKNOWN")
        stats.by_code[code] = stats.by_code.get(code, 0) + 1
        if (record.get("resolution") or {}).get("recovered"):
            stats.recovered += 1
    return stats
