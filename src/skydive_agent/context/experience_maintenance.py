"""Experience maintenance service shared by the `experience` CLI and Admin API (spec v0.2 §10, PRD-20 §9).

Provides list/search, single-card lookup, validated edits and deletes on top of
``ExperienceStore`` (atomic snapshot write + ``.bak`` rotation + file lock + JSONL
audit).  All failures raise :class:`MaintenanceError` carrying the project's
standard error three-elements (``path`` / ``field`` / ``hint``) plus CLI exit code
and HTTP status mappings.
"""
from __future__ import annotations

import json
import logging
import os
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable, Sequence

from pydantic import ValidationError

from ..config import AppConfig, ExperienceConfig
from .experience_inject import build_inject_block
from .experience_store import (
    ExperienceCard,
    ExperienceScope,
    ExperienceStore,
    ExperienceStoreError,
    ExperienceStoreLocked,
    FeedbackResult,
    RETIRED_CONTRADICTIONS,
    _parse_ts,
    experience_store_path,
    locked_experience_store,
    normalize_text,
    redact_card,
    resolve_scope_target,
)

logger = logging.getLogger(__name__)

EXPERIENCE_KINDS: tuple[str, ...] = (
    "success_playbook",
    "failure_lesson",
    "asr_alias",
    "env_note",
    "preference",
)
EXPERIENCE_STATUSES: tuple[str, ...] = (
    "active",
    "promoted_to_routine",
    "superseded",
    "retired",
)
EXPERIENCE_PLATFORMS: tuple[str, ...] = ("", "macos", "windows", "linux", "android")
SORT_FIELDS: tuple[str, ...] = ("confidence", "recent", "seen")
EDITABLE_FIELDS: tuple[str, ...] = (
    "kind",
    "status",
    "goal_pattern",
    "aliases",
    "preconditions",
    "playbook",
    "failure_lesson",
    "do_not",
    "scope",
    "confidence",
)
IMMUTABLE_FIELDS: tuple[str, ...] = (
    "id",
    "schema",
    "created_at",
    "updated_at",
    "source",
    "stats",
    "outcome",
    "evidence",
    "redaction",
)
AUDIT_FILENAME = "experience_events.jsonl"


class MaintenanceError(Exception):
    """Human-facing maintenance failure with standard error three-elements."""

    _HTTP_STATUS: dict[str, int] = {
        "NOT_FOUND": 404,
        "VALIDATION_ERROR": 400,
        "SCHEMA_INVALID": 400,
        "USAGE_ERROR": 400,
        "CONFIG_INVALID": 400,
        "CONFIG_MISSING": 400,
        "NEEDS_CONFIRM": 409,
        "CONFLICT": 409,
        "LOCKED": 423,
        "PERMISSION_DENIED": 403,
        "EXECUTION_FAILED": 500,
        "GATE_FAILED": 409,
        "APPROVAL_REQUIRED": 409,
        "QUARANTINED": 409,
    }
    _EXIT_CODE: dict[str, int] = {
        "NOT_FOUND": 1,
        "VALIDATION_ERROR": 2,
        "SCHEMA_INVALID": 2,
        "USAGE_ERROR": 2,
        "CONFIG_INVALID": 2,
        "CONFIG_MISSING": 2,
        "NEEDS_CONFIRM": 3,
        "CONFLICT": 3,
        "LOCKED": 3,
        "PERMISSION_DENIED": 5,
        "EXECUTION_FAILED": 1,
        "GATE_FAILED": 1,
        "APPROVAL_REQUIRED": 4,
        "QUARANTINED": 3,
    }

    def __init__(
        self,
        code: str,
        message: str,
        *,
        path: str | None = None,
        field: str | None = None,
        hint: str | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.path = path
        self.field = field
        self.hint = hint

    @property
    def exit_code(self) -> int:
        return self._EXIT_CODE.get(self.code, 1)

    @property
    def http_status(self) -> int:
        return self._HTTP_STATUS.get(self.code, 400)

    def to_dict(self) -> dict[str, Any]:
        """Five-key error object shared by CLI JSON envelopes and Admin API responses."""
        return {
            "code": self.code,
            "message": self.message,
            "path": self.path,
            "field": self.field,
            "hint": self.hint,
        }


# ---------------------------------------------------------------------------
# Store resolution (mirrors runtime `_experience_store_file`)
# ---------------------------------------------------------------------------


def resolve_experience_store_path(
    cfg: AppConfig,
    *,
    runs_dir: str | Path | None = None,
    memory_id: str | None = None,
) -> Path:
    runs = Path(runs_dir if runs_dir is not None else cfg.context.runs_dir).expanduser()
    exp = cfg.experience
    if cfg.context.persistent_desktop_memory:
        return experience_store_path(runs, memory_id or cfg.context.desktop_memory_id, exp)
    if memory_id:
        return experience_store_path(runs, memory_id, exp)
    return runs / exp.dir / "experiences.json"


def load_experience_store(
    cfg: AppConfig,
    *,
    runs_dir: str | Path | None = None,
    memory_id: str | None = None,
    quarantine_corrupt: bool = False,
) -> ExperienceStore:
    """Load the experience store for maintenance (read-only by default: never renames corrupt files)."""
    path = resolve_experience_store_path(cfg, runs_dir=runs_dir, memory_id=memory_id)
    return ExperienceStore.from_file(path, config=cfg.experience, quarantine_corrupt=quarantine_corrupt)


def _store_path_str(store: ExperienceStore) -> str | None:
    return str(store.path) if store.path is not None else None


def _now_str() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _allowed_txt(values: tuple[str, ...]) -> str:
    return " | ".join(v for v in values if v) or "（空）"


def _validate_enum(
    field: str,
    value: Any,
    allowed: tuple[str, ...],
    *,
    path: str | None,
    hint_prefix: str = "",
    code: str = "VALIDATION_ERROR",
) -> str:
    if not isinstance(value, str) or value not in allowed:
        raise MaintenanceError(
            code,
            f"字段 `{field}` 的值 {value!r} 不受支持",
            path=path,
            field=field,
            hint=f"{hint_prefix}允许值：{_allowed_txt(allowed)}",
        )
    return value


def _clean_str(field: str, value: Any, *, path: str | None) -> str:
    if not isinstance(value, str):
        raise MaintenanceError(
            "VALIDATION_ERROR",
            f"字段 `{field}` 应为字符串，实际为 {type(value).__name__}",
            path=path,
            field=field,
            hint=f"示例：{{\"{field}\": \"文本内容\"}}",
        )
    return value.strip()


def _clean_str_list(field: str, value: Any, *, path: str | None) -> list[str]:
    if not isinstance(value, list):
        raise MaintenanceError(
            "VALIDATION_ERROR",
            f"字段 `{field}` 应为字符串数组，实际为 {type(value).__name__}",
            path=path,
            field=field,
            hint=f"应为字符串数组，例如 {{\"{field}\": [\"条目一\", \"条目二\"]}}；传空数组可清空",
        )
    out: list[str] = []
    for idx, item in enumerate(value):
        if not isinstance(item, str):
            raise MaintenanceError(
                "VALIDATION_ERROR",
                f"字段 `{field}[{idx}]` 必须是字符串",
                path=path,
                field=field,
                hint="数组元素必须全部是字符串；检查是否混入了数字、对象或布尔值",
            )
        cleaned = item.strip()
        if cleaned:
            out.append(cleaned)
    return out


def _validate_confidence(value: Any, *, field: str, path: str | None) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise MaintenanceError(
            "SCHEMA_INVALID",
            f"字段 `{field}` 需要数字，实际为 {value!r}",
            path=path,
            field=field,
            hint="示例：0.82；允许范围 0.00–1.00",
        )
    number = float(value)
    if not (0.0 <= number <= 1.0):
        raise MaintenanceError(
            "SCHEMA_INVALID",
            f"字段 `{field}` 超出允许范围：{number}",
            path=path,
            field=field,
            hint="允许范围 0.00–1.00（检索阈值默认 0.45；注入阈值 0.50）",
        )
    return number


def _validate_scope_change(value: Any, *, path: str | None) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise MaintenanceError(
            "VALIDATION_ERROR",
            "字段 `scope` 应为对象",
            path=path,
            field="scope",
            hint='示例：{"scope": {"apps": ["Finder"], "domains": ["example.com"], "platform": "macos"}}',
        )
    cleaned: dict[str, Any] = {}
    for key, raw in value.items():
        if key not in ("apps", "bundle_ids", "domains", "platform"):
            raise MaintenanceError(
                "VALIDATION_ERROR",
                f"scope 不支持字段 `{key}`",
                path=path,
                field=f"scope.{key}",
                hint="允许字段：apps | bundle_ids | domains | platform",
            )
        if key == "platform":
            if not isinstance(raw, str) or raw.strip() not in EXPERIENCE_PLATFORMS:
                raise MaintenanceError(
                    "SCHEMA_INVALID",
                    f"scope.platform 的值 {raw!r} 不受支持",
                    path=path,
                    field="scope.platform",
                    hint="允许值：（空，表示不限平台）| macos | windows | linux | android",
                )
            cleaned[key] = raw.strip()
        else:
            cleaned[key] = _clean_str_list(f"scope.{key}", raw, path=path)
    return cleaned


# ---------------------------------------------------------------------------
# Read operations
# ---------------------------------------------------------------------------


def _matches_app(card: ExperienceCard, app: str | None) -> bool:
    """Filter by app/domain: exact normalized match, or substring only for ≥3-char hints.

    ``None`` means "no app filter"; an explicitly provided empty/whitespace hint matches
    nothing (critical safety: ``experience forget --app ""`` must never delete every card).
    """
    if app is None:
        return True
    target = normalize_text(app)
    if not target:
        return False
    names = [normalize_text(n) for n in (*card.scope.apps, *card.scope.bundle_ids, *card.scope.domains) if n]
    for name in names:
        if name == target:
            return True
        shorter = min(len(name), len(target))
        if shorter >= 3 and (name in target or target in name):
            return True
    return False


def find_card(store: ExperienceStore, card_id: str) -> ExperienceCard:
    path = _store_path_str(store)
    if not isinstance(card_id, str) or not card_id.strip():
        raise MaintenanceError(
            "VALIDATION_ERROR",
            "经验卡片 id 不能为空",
            path=path,
            field="id",
            hint="运行 `skydive-agent experience list` 或 GET /v1/experiences 查看可用 id",
        )
    card = store.get(card_id.strip())
    if card is None:
        location = f"{path or '<in-memory>'} · id={card_id}"
        raise MaintenanceError(
            "NOT_FOUND",
            f"未找到经验卡片 {card_id}",
            path=location,
            field="id",
            hint="运行 `skydive-agent experience list` 或 GET /v1/experiences 查看可用 id；确认 --runs-dir/--memory-id 指向正确目录",
        )
    return card


def get_experience_card(store: ExperienceStore, card_id: str) -> dict[str, Any]:
    card = find_card(store, card_id)
    return {
        "card": card.model_dump(by_alias=True, mode="json"),
        "store": _store_path_str(store),
    }


def _status_counts(store: ExperienceStore) -> dict[str, int]:
    counts = {status: 0 for status in EXPERIENCE_STATUSES}
    for card in store.cards:
        counts[card.status] = counts.get(card.status, 0) + 1
    return counts


def _updated_dt(card: ExperienceCard) -> datetime:
    return _parse_ts(card.updated_at) or _parse_ts(card.created_at) or datetime.min


def list_experience_cards(
    store: ExperienceStore,
    *,
    kind: str | None = None,
    app: str | None = None,
    status: str | None = None,
    min_confidence: float | None = None,
    sort: str = "confidence",
    limit: int = 20,
    offset: int = 0,
    query: str | None = None,
    explain: bool = False,
    platform: str | None = None,
    target: str | None = None,
) -> dict[str, Any]:
    """List or search experience cards with filters, sorting and cursor pagination."""
    path = _store_path_str(store)
    if kind is not None:
        _validate_enum("kind", kind, EXPERIENCE_KINDS, path=path)
    if status is not None:
        _validate_enum("status", status, EXPERIENCE_STATUSES, path=path)
    if sort not in SORT_FIELDS:
        raise MaintenanceError(
            "VALIDATION_ERROR",
            f"sort 参数 {sort!r} 不受支持",
            path=path,
            field="sort",
            hint=f"允许值：{_allowed_txt(SORT_FIELDS)}",
        )
    if isinstance(limit, bool) or not isinstance(limit, int) or not (1 <= limit <= 500):
        raise MaintenanceError(
            "VALIDATION_ERROR",
            f"limit 必须是 1–500 的整数，实际为 {limit!r}",
            path=path,
            field="limit",
            hint="默认 20（CLI）/ 50（API）；最小 1，最大 500",
        )
    if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
        raise MaintenanceError(
            "VALIDATION_ERROR",
            f"offset 必须是非负整数，实际为 {offset!r}",
            path=path,
            field="offset",
            hint="从 0 开始；也可使用上一页返回的 next_cursor",
        )
    if min_confidence is not None and (
        isinstance(min_confidence, bool)
        or not isinstance(min_confidence, (int, float))
        or not (0.0 <= float(min_confidence) <= 1.0)
    ):
        raise MaintenanceError(
            "VALIDATION_ERROR",
            f"min_confidence 必须在 0.00–1.00 之间，实际为 {min_confidence!r}",
            path=path,
            field="min_confidence",
            hint="允许范围 0.00–1.00；示例：--min-confidence 0.60",
        )

    status_counts = _status_counts(store)
    library_total = len(store.cards)
    filters = {
        "kind": kind,
        "app": app,
        "status": status,
        "min_confidence": float(min_confidence) if min_confidence is not None else None,
        "target": target,
    }
    query_text = (query or "").strip()

    if query_text:
        hits = store.retrieve(
            query_text,
            app_hints=[app] if app else None,
            platform=platform,
            statuses=[status] if status is not None else ["active"],
            min_confidence=min_confidence,
            target=target,
        )
        filtered = []
        for hit in hits:
            card = hit.card
            if kind is not None and card.kind != kind:
                continue
            if app is not None and not _matches_app(card, app):
                continue
            if status is not None and card.status != status:
                continue
            if min_confidence is not None and float(card.stats.confidence) < float(min_confidence):
                continue
            filtered.append(hit)
        total = len(filtered)
        page = filtered[offset : offset + limit]
        items: list[dict[str, Any]] = []
        for hit in page:
            item = hit.card.model_dump(by_alias=True, mode="json")
            item["hit"] = hit.to_dict()
            items.append(item)
        return {
            "mode": "search",
            "query": query_text,
            "explain": bool(explain),
            "items": items,
            "total": total,
            "library_total": library_total,
            "limit": limit,
            "offset": offset,
            "next_cursor": str(offset + limit) if offset + limit < total else None,
            "status_counts": status_counts,
            "filters": filters,
            "store": path,
        }

    cards: list[ExperienceCard] = []
    target_key = resolve_scope_target(target) if target else ""
    for card in store.cards:
        if kind is not None and card.kind != kind:
            continue
        if status is not None and card.status != status:
            continue
        if not _matches_app(card, app):
            continue
        if min_confidence is not None and float(card.stats.confidence) < float(min_confidence):
            continue
        if target_key:
            # Platform-agnostic cards stay visible; scoped cards must match the target.
            card_platform = normalize_text(card.scope.platform)
            if card_platform and card_platform != target_key:
                continue
        cards.append(card)

    if sort == "confidence":
        cards.sort(key=lambda c: (-float(c.stats.confidence), -(_updated_dt(c) - datetime.min).total_seconds(), c.id))
    elif sort == "recent":
        cards.sort(key=lambda c: (-(_updated_dt(c) - datetime.min).total_seconds(), -float(c.stats.confidence), c.id))
    else:  # seen
        cards.sort(key=lambda c: (-int(c.stats.seen), -float(c.stats.confidence), c.id))

    total = len(cards)
    page_cards = cards[offset : offset + limit]
    return {
        "mode": "list",
        "query": None,
        "items": [c.model_dump(by_alias=True, mode="json") for c in page_cards],
        "total": total,
        "library_total": library_total,
        "limit": limit,
        "offset": offset,
        "next_cursor": str(offset + limit) if offset + limit < total else None,
        "sort": sort,
        "status_counts": status_counts,
        "filters": filters,
        "store": path,
    }


def list_card_ids(store: ExperienceStore, *, app: str | None = None) -> list[str]:
    """Return matching card ids in library order (used by CLI `forget --app/--all`)."""
    return [c.id for c in store.cards if _matches_app(c, app)]


# ---------------------------------------------------------------------------
# Edit
# ---------------------------------------------------------------------------


def apply_card_changes(
    card: ExperienceCard,
    changes: dict[str, Any],
    *,
    path: str | None = None,
) -> tuple[ExperienceCard, dict[str, Any]]:
    """Validate ``changes``, return (updated card, field diff) without touching disk."""
    if not isinstance(changes, dict):
        raise MaintenanceError(
            "VALIDATION_ERROR",
            "修改内容必须是字段对象",
            path=path,
            hint=f"可编辑字段：{', '.join(EDITABLE_FIELDS)}",
        )
    if not changes:
        raise MaintenanceError(
            "VALIDATION_ERROR",
            "未提供要修改的字段",
            path=path,
            hint=(
                f"至少提供一个可编辑字段：{' / '.join(EDITABLE_FIELDS)}；"
                "CLI 示例：skydive-agent experience edit <id> --confidence 0.82 --status retired"
            ),
        )

    normalized: dict[str, Any] = {}
    for key, raw in changes.items():
        if key == "stats":
            if not isinstance(raw, dict):
                raise MaintenanceError(
                    "VALIDATION_ERROR",
                    "字段 `stats` 应为对象",
                    path=path,
                    field="stats",
                    hint="维护接口仅支持修改 stats.confidence；其余统计字段由反馈/提炼流程维护",
                )
            for sub_key, sub_val in raw.items():
                if sub_key != "confidence":
                    raise MaintenanceError(
                        "VALIDATION_ERROR",
                        f"字段 `stats.{sub_key}` 不可通过维护接口修改",
                        path=path,
                        field=f"stats.{sub_key}",
                        hint="仅 stats.confidence 可手工调整；其余统计由 feedback/extractor 维护",
                    )
                normalized["confidence"] = sub_val
            continue
        if key in IMMUTABLE_FIELDS:
            raise MaintenanceError(
                "VALIDATION_ERROR",
                f"字段 `{key}` 不可通过维护接口修改",
                path=path,
                field=key,
                hint=f"可编辑字段：{', '.join(EDITABLE_FIELDS)}；需要改 id/证据/统计请走对应流程或删除后新增",
            )
        if key not in EDITABLE_FIELDS:
            raise MaintenanceError(
                "VALIDATION_ERROR",
                f"未知字段 `{key}`",
                path=path,
                field=key,
                hint=f"可编辑字段：{', '.join(EDITABLE_FIELDS)}",
            )
        normalized[key] = raw

    validated: dict[str, Any] = {}
    for key, raw in normalized.items():
        if key in ("kind", "status"):
            allowed = EXPERIENCE_KINDS if key == "kind" else EXPERIENCE_STATUSES
            validated[key] = _validate_enum(key, raw, allowed, path=path, code="SCHEMA_INVALID")
        elif key == "goal_pattern":
            cleaned = _clean_str(key, raw, path=path)
            if not cleaned:
                raise MaintenanceError(
                    "VALIDATION_ERROR",
                    "字段 `goal_pattern` 不能为空",
                    path=path,
                    field=key,
                    hint='goal_pattern 不能为空：填写归一化目标模式，例如 "打开{app}" 或 "整理下载目录里的发票"',
                )
            validated[key] = cleaned
        elif key in ("preconditions", "failure_lesson"):
            validated[key] = _clean_str(key, raw, path=path)
        elif key in ("aliases", "playbook", "do_not"):
            validated[key] = _clean_str_list(key, raw, path=path)
        elif key == "scope":
            validated[key] = _validate_scope_change(raw, path=path)
        elif key == "confidence":
            validated[key] = _validate_confidence(raw, field="confidence", path=path)

    updated = card.model_copy(deep=True)

    def _snapshot(field_name: str, target: ExperienceCard) -> Any:
        if field_name == "confidence":
            return float(target.stats.confidence)
        if field_name == "scope":
            return target.scope.model_dump()
        return getattr(target, field_name)

    old_values: dict[str, Any] = {}
    new_values: dict[str, Any] = {}
    for field_name, value in validated.items():
        old_values[field_name] = _snapshot(field_name, updated)
        if field_name == "confidence":
            updated.stats.confidence = value
        elif field_name == "scope":
            scope_data = updated.scope.model_dump()
            scope_data.update(value)
            updated.scope = ExperienceScope.model_validate(scope_data)
        else:
            setattr(updated, field_name, value)
        new_values[field_name] = _snapshot(field_name, updated)

    if updated.kind == "failure_lesson" and not (updated.failure_lesson or "").strip():
        raise MaintenanceError(
            "SCHEMA_INVALID",
            "failure_lesson 类型卡片必须填写 failure_lesson",
            path=path,
            field="failure_lesson",
            hint='同时提交 failure_lesson 内容，例如 {"kind": "failure_lesson", "failure_lesson": "改版后…"}（CLI: --kind failure_lesson --failure-lesson "…"）',
        )
    if updated.kind == "success_playbook" and not updated.playbook:
        raise MaintenanceError(
            "SCHEMA_INVALID",
            "success_playbook 类型卡片至少需要 1 条 playbook",
            path=path,
            field="playbook",
            hint='同时提交 playbook 数组，例如 {"kind": "success_playbook", "playbook": ["要点一", "要点二"]}（CLI: --kind success_playbook --playbook "要点一"）',
        )

    diff: dict[str, dict[str, Any]] = {}
    for field_name in validated:
        if old_values[field_name] != new_values[field_name]:
            diff[field_name] = {"old": old_values[field_name], "new": new_values[field_name]}
    if not diff:
        return updated, {}
    updated.updated_at = _now_str()
    return updated, diff


def _locked_error(exc: ExperienceStoreLocked, target: Path) -> MaintenanceError:
    return MaintenanceError(
        "LOCKED",
        str(exc),
        path=str(target),
        hint=f"另一个进程正在写入经验库；稍后重试，或检查锁文件 {exc.lock_path} 是否有卡住的进程（--lock-timeout 可调等待时间）",
    )


def _persist_error(exc: ExperienceStoreError, target: Path) -> MaintenanceError:
    return MaintenanceError(
        "EXECUTION_FAILED",
        str(exc),
        path=str(target),
        hint="检查经验库目录权限与磁盘空间后重试",
    )


def edit_experience(
    path: str | Path,
    card_id: str,
    changes: dict[str, Any],
    *,
    config: ExperienceConfig,
    dry_run: bool = False,
    actor: str = "cli",
    lock_timeout_s: float = 10.0,
) -> dict[str, Any]:
    """Validate and persist field edits for one card (dry-run never touches disk)."""
    target = Path(path).expanduser()
    if not isinstance(changes, dict) or not changes:
        raise MaintenanceError(
            "VALIDATION_ERROR",
            "未提供要修改的字段",
            path=str(target),
            hint=(
                f"至少提供一个可编辑字段：{' / '.join(EDITABLE_FIELDS)}；"
                "CLI 示例：skydive-agent experience edit <id> --confidence 0.82 --status retired"
            ),
        )
    if dry_run:
        store = ExperienceStore.from_file(target, config=config, quarantine_corrupt=False)
        card = find_card(store, card_id)
        updated, diff = apply_card_changes(card, changes, path=str(target))
        return {
            "id": card.id,
            "changed": bool(diff),
            "dry_run": True,
            "changes": diff,
            "card": updated.model_dump(by_alias=True, mode="json"),
            "store": str(target),
            "backup": str(target) + ".bak",
        }
    try:
        with locked_experience_store(target, config=config, lock_timeout_s=lock_timeout_s) as store:
            card = find_card(store, card_id)
            updated, diff = apply_card_changes(card, changes, path=str(target))
            if not diff:
                return {
                    "id": card.id,
                    "changed": False,
                    "dry_run": False,
                    "changes": {},
                    "card": updated.model_dump(by_alias=True, mode="json"),
                    "store": str(target),
                }
            store.replace_card(updated)
            audit_entry: dict[str, Any] = {
                "ts": updated.updated_at,
                "event": "experience.updated",
                "id": card.id,
                "actor": actor,
                "changes": diff,
                "seen": updated.stats.seen,
                "reason": "manual_edit",
            }
            if "confidence" in diff:
                audit_entry["delta_confidence"] = round(
                    float(diff["confidence"]["new"]) - float(diff["confidence"]["old"]), 4
                )
            store.save(audit=[audit_entry])
            return {
                "id": card.id,
                "changed": True,
                "dry_run": False,
                "changes": diff,
                "card": updated.model_dump(by_alias=True, mode="json"),
                "store": str(target),
                "backup": str(target) + ".bak",
            }
    except ExperienceStoreLocked as exc:
        raise _locked_error(exc, target) from exc
    except ExperienceStoreError as exc:
        raise _persist_error(exc, target) from exc


# ---------------------------------------------------------------------------
# Delete
# ---------------------------------------------------------------------------


def write_back_feedback(
    path: str | Path,
    card_ids: Sequence[str],
    *,
    outcome: str,
    failure_code: str | None = None,
    step: int | None = None,
    config: ExperienceConfig | None = None,
    actor: str = "runtime",
    run_id: str = "",
    dry_run: bool = False,
    lock_timeout_s: float = 10.0,
) -> list[FeedbackResult]:
    """Apply task feedback to the cards that were injected during a run (spec §5.4 / §8, E10).

    * ``outcome="success"`` → every injected card gets ``success_after_hint += 1`` and a
      confidence bump;
    * ``outcome="failed"`` → only ``failure_lesson`` cards whose ``failure_code`` (and step)
      match the failing run accumulate a contradiction; two contradictions retire them;
    * unrelated failures only refresh ``last_used``.

    The write is idempotent per ``run_id`` (a retried run never double counts) and is
    persisted atomically with a ``.bak`` rotation plus an ``experience.feedback`` audit
    entry. Feedback failures never break the task that triggered them.
    """
    cfg = config or ExperienceConfig()
    target = Path(path).expanduser()
    ids = [cid.strip() for cid in (card_ids or []) if isinstance(cid, str) and cid.strip()]
    if not ids:
        return []

    if dry_run:
        store = ExperienceStore.from_file(target, config=cfg, quarantine_corrupt=False)
        results: list[FeedbackResult] = []
        for cid in ids:
            if store.get(cid) is None:
                continue
            _card_obj, res = store.record_feedback(
                cid, outcome=outcome, failure_code=failure_code, step=step
            )
            results.append(res)
        return results

    try:
        with locked_experience_store(target, config=cfg, lock_timeout_s=lock_timeout_s) as store:
            if run_id and run_id in _applied_run_ids(store):
                skipped: list[FeedbackResult] = []
                for cid in ids:
                    existing = store.get(cid)
                    if existing is not None:
                        skipped.append(
                            FeedbackResult(
                                card=existing, action="skipped", reason="already_applied"
                            )
                        )
                return skipped
            audit: list[dict[str, Any]] = []
            results: list[FeedbackResult] = []
            stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            for cid in ids:
                if store.get(cid) is None:
                    continue
                card, res = store.record_feedback(
                    cid, outcome=outcome, failure_code=failure_code, step=step
                )
                results.append(res)
                entry: dict[str, Any] = {
                    "ts": stamp,
                    "event": "experience.feedback",
                    "id": card.id,
                    "outcome": outcome,
                    "delta_confidence": res.delta_confidence,
                    "reason": res.reason,
                    "actor": actor,
                }
                if run_id:
                    entry["run_id"] = run_id
                audit.append(entry)
            if audit:
                store.save(audit=audit)
            return results
    except ExperienceStoreLocked as exc:
        raise _locked_error(exc, target) from exc
    except ExperienceStoreError as exc:
        raise _persist_error(exc, target) from exc


def _applied_run_ids(store: ExperienceStore) -> set[str]:
    """Run ids that already wrote feedback (idempotency guard)."""
    path = store.path
    if path is None:
        return set()
    audit_path = path.parent / AUDIT_FILENAME
    if not audit_path.exists():
        return set()
    run_ids: set[str] = set()
    try:
        for line in audit_path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                entry = json.loads(line)
            except ValueError:
                continue
            if entry.get("event") == "experience.feedback" and entry.get("run_id"):
                run_ids.add(str(entry["run_id"]))
    except OSError:
        return set()
    return run_ids


def _audit_entries(target: Path) -> list[dict[str, Any]]:
    """Read the JSONL audit trail (best effort; missing/broken file → empty list)."""
    audit_path = target.parent / AUDIT_FILENAME
    if not audit_path.exists():
        return []
    entries: list[dict[str, Any]] = []
    try:
        for line in audit_path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                entry = json.loads(line)
            except ValueError:
                continue
            if isinstance(entry, dict):
                entries.append(entry)
    except OSError:
        return []
    return entries


def _card_kind_hint(field: str) -> str:
    if field == "kind":
        return f"允许值：{' | '.join(EXPERIENCE_KINDS)}"
    if field == "status":
        return f"允许值：{' | '.join(EXPERIENCE_STATUSES)}"
    return "检查字段类型与取值；参考规格 §4.1 的字段规格表"


def add_experience(
    path: str | Path,
    payload: dict[str, Any],
    *,
    config: ExperienceConfig | None = None,
    actor: str = "cli",
    dry_run: bool = False,
    now: datetime | None = None,
    lock_timeout_s: float = 10.0,
) -> dict[str, Any]:
    """Insert a human-written card (spec §10.1 ``experience add``).

    The payload is validated against the ``routine.experience/v1`` schema; kind-specific
    requirements apply (``failure_lesson`` needs a lesson, ``success_playbook`` needs at
    least one playbook item). The card is written atomically with a ``.bak`` rotation and
    an ``experience.recorded`` audit entry.
    """
    cfg = config or ExperienceConfig()
    target = Path(path).expanduser()
    if not isinstance(payload, dict):
        raise MaintenanceError(
            "VALIDATION_ERROR",
            "卡片文件必须是一个 JSON/YAML 对象",
            path=str(target),
            hint='示例：{"kind": "failure_lesson", "goal_pattern": "整理下载目录里的发票", "failure_lesson": "…"}',
        )
    try:
        card = ExperienceCard.model_validate(payload)
    except ValidationError as exc:
        first = exc.errors()[0] if exc.errors() else {}
        loc = [str(part) for part in first.get("loc", ()) if part != "__root__"]
        field = ".".join(loc) or "card"
        raise MaintenanceError(
            "SCHEMA_INVALID",
            f"字段 `{field}` 不合法：{first.get('msg', 'schema 校验失败')}",
            path=str(target),
            field=field,
            hint=_card_kind_hint(field),
        ) from exc

    now_dt = now or datetime.now()
    stamp = now_dt.strftime("%Y-%m-%d %H:%M:%S")
    if not card.id:
        card.id = f"exp_{now_dt.strftime('%Y%m%dT%H%M%S')}_{uuid.uuid4().hex[:6]}"
    card.source = "human"
    card.created_at = card.created_at or stamp
    card.updated_at = stamp
    if card.kind == "failure_lesson" and not (card.failure_lesson or "").strip():
        raise MaintenanceError(
            "SCHEMA_INVALID",
            "failure_lesson 卡片必须填写 failure_lesson",
            path=str(target),
            field="failure_lesson",
            hint='示例：{"kind": "failure_lesson", "failure_lesson": "直接改名会覆盖同名文件，先检查目标是否存在"}',
        )
    if card.kind == "success_playbook" and not card.playbook:
        raise MaintenanceError(
            "SCHEMA_INVALID",
            "success_playbook 卡片至少需要 1 条 playbook",
            path=str(target),
            field="playbook",
            hint='示例：{"kind": "success_playbook", "playbook": ["先 dry-run 列出映射"]}',
        )
    # Spec §5.5: scrub secrets before the card reaches the store (heuristics + redact_patterns).
    card, _redacted = redact_card(card, config=cfg)

    if dry_run:
        return {
            "card": card.model_dump(by_alias=True, mode="json"),
            "created": False,
            "dry_run": True,
            "store": str(target),
        }

    try:
        with locked_experience_store(target, config=cfg, lock_timeout_s=lock_timeout_s) as locked:
            if locked.get(card.id) is not None:
                raise MaintenanceError(
                    "CONFLICT",
                    f"经验卡片 {card.id} 已存在",
                    path=str(target),
                    field="id",
                    hint="换一个 id，或用 `skydive-agent experience edit <id>` 修改已有卡片",
                )
            locked._cards.append(card)
            locked._reindex()
            locked.save(
                audit=[
                    {
                        "ts": stamp,
                        "event": "experience.recorded",
                        "id": card.id,
                        "actor": actor,
                        "kind": card.kind,
                        "confidence": card.stats.confidence,
                        "source": "human",
                        "llm_calls": 0,
                    }
                ]
            )
            return {
                "card": card.model_dump(by_alias=True, mode="json"),
                "created": True,
                "dry_run": False,
                "store": str(target),
            }
    except ExperienceStoreLocked as exc:
        raise _locked_error(exc, target) from exc
    except ExperienceStoreError as exc:
        raise _persist_error(exc, target) from exc


def record_manual_feedback(
    path: str | Path,
    card_id: str,
    *,
    outcome: str,
    note: str = "",
    config: ExperienceConfig | None = None,
    actor: str = "cli",
    dry_run: bool = False,
    now: datetime | None = None,
    lock_timeout_s: float = 10.0,
) -> dict[str, Any]:
    """Apply a manual correction (spec §8 "人工纠正").

    ``outcome="helpful"`` behaves like a successful injection (confidence up),
    ``outcome="wrong"`` counts a contradiction (confidence down, retired after two).
    """
    cfg = config or ExperienceConfig()
    target = Path(path).expanduser()
    outcome_norm = (outcome or "").strip().lower()
    if outcome_norm not in ("helpful", "wrong"):
        raise MaintenanceError(
            "VALIDATION_ERROR",
            f"反馈类型 {outcome!r} 不受支持",
            path=str(target),
            field="outcome",
            hint="使用 --helpful（认为有用）或 --wrong（认为这条经验是错的）",
        )
    store_kind = "success" if outcome_norm == "helpful" else "wrong"
    if dry_run:
        store = ExperienceStore.from_file(target, config=cfg, quarantine_corrupt=False)
        card = find_card(store, card_id)
        updated, result = store.record_feedback(
            card.id, outcome=store_kind, now=now or datetime.now()
        )
        return {
            "id": card.id,
            "outcome": outcome_norm,
            "action": result.action,
            "delta_confidence": result.delta_confidence,
            "reason": result.reason,
            "confidence": updated.stats.confidence,
            "status": updated.status,
            "note": note,
            "dry_run": True,
            "card": updated.model_dump(by_alias=True, mode="json"),
            "store": str(target),
        }
    try:
        with locked_experience_store(target, config=cfg, lock_timeout_s=lock_timeout_s) as locked:
            card = find_card(locked, card_id)
            updated, result = locked.record_feedback(
                card.id, outcome=store_kind, now=now or datetime.now()
            )
            locked.save(
                audit=[
                    {
                        "ts": updated.updated_at,
                        "event": "experience.feedback",
                        "id": updated.id,
                        "outcome": outcome_norm,
                        "delta_confidence": result.delta_confidence,
                        "reason": result.reason,
                        "actor": actor,
                        "note": note,
                    }
                ]
            )
            return {
                "id": updated.id,
                "outcome": outcome_norm,
                "action": result.action,
                "delta_confidence": result.delta_confidence,
                "reason": result.reason,
                "confidence": updated.stats.confidence,
                "status": updated.status,
                "note": note,
                "dry_run": False,
                "card": updated.model_dump(by_alias=True, mode="json"),
                "store": str(target),
            }
    except ExperienceStoreLocked as exc:
        raise _locked_error(exc, target) from exc
    except ExperienceStoreError as exc:
        raise _persist_error(exc, target) from exc


def experience_stats(
    path: str | Path,
    *,
    config: ExperienceConfig | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Summarise the library (counts, confidence, top apps, audit totals)."""
    cfg = config or ExperienceConfig()
    target = Path(path).expanduser()
    now_dt = now or datetime.now()
    store = ExperienceStore.from_file(target, config=cfg, quarantine_corrupt=False)
    cards = store.cards
    by_kind = {kind: 0 for kind in EXPERIENCE_KINDS}
    by_status = {status: 0 for status in EXPERIENCE_STATUSES}
    app_counter: dict[str, int] = {}
    expired = 0
    for card in cards:
        by_kind[card.kind] = by_kind.get(card.kind, 0) + 1
        by_status[card.status] = by_status.get(card.status, 0) + 1
        for app in card.scope.apps:
            app_counter[app] = app_counter.get(app, 0) + 1
        ts = _parse_ts(card.stats.last_used) or _parse_ts(card.updated_at)
        if ts is not None and cfg.ttl_days > 0 and (now_dt - ts).days > cfg.ttl_days:
            expired += 1
    confidences = [float(c.stats.confidence) for c in cards]
    entries = _audit_entries(target)
    newest = max(cards, key=lambda c: _updated_dt(c)) if cards else None
    oldest = min(cards, key=lambda c: _updated_dt(c)) if cards else None
    return {
        "store": str(target),
        "library_total": len(cards),
        "active": by_status.get("active", 0),
        "retired": by_status.get("retired", 0),
        "by_kind": by_kind,
        "by_status": by_status,
        "avg_confidence": round(sum(confidences) / len(confidences), 4) if confidences else 0.0,
        "top_apps": [
            {"app": app, "count": count} for app, count in sorted(app_counter.items(), key=lambda kv: (-kv[1], kv[0]))
        ][:10],
        "oldest": {"id": oldest.id, "updated_at": oldest.updated_at} if oldest else None,
        "newest": {"id": newest.id, "updated_at": newest.updated_at} if newest else None,
        "expired": expired,
        "max_records": cfg.max_records,
        "recorded_total": len([e for e in entries if e.get("event") == "experience.recorded"]),
        "feedback_total": len([e for e in entries if e.get("event") == "experience.feedback"]),
        "updated_total": len([e for e in entries if e.get("event") == "experience.updated"]),
        "forgotten_total": len([e for e in entries if e.get("event") == "experience.forgotten"]),
    }


def experience_doctor(
    path: str | Path,
    *,
    config: ExperienceConfig | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Read-only self-check of the experience store (spec §10.1 ``experience doctor``)."""
    cfg = config or ExperienceConfig()
    target = Path(path).expanduser()
    now_dt = now or datetime.now()
    checks: list[dict[str, Any]] = []

    def _add(check_id: str, severity: str, message: str, hint: str = "") -> None:
        checks.append({"id": check_id, "severity": severity, "message": message, "hint": hint})

    directory = target.parent
    if not directory.exists():
        _add(
            "store_dir",
            "warn",
            f"经验库目录不存在：{directory}",
            "运行一次 `skydive-agent experience add --file <file>` 或完成任务后会自动创建",
        )
    else:
        writable = os.access(directory, os.W_OK)
        _add(
            "store_dir",
            "ok" if writable else "error",
            f"经验库目录{'可写' if writable else '不可写'}：{directory}",
            "" if writable else "检查目录权限（chmod u+w）或换一个 --runs-dir",
        )

    started = time.perf_counter()
    cards: list[ExperienceCard] = []
    if target.exists():
        try:
            raw = json.loads(target.read_text(encoding="utf-8"))
            items = raw.get("items") if isinstance(raw, dict) else raw
            for item in items or []:
                try:
                    cards.append(ExperienceCard.model_validate(item))
                except ValidationError:
                    continue
            _add("snapshot_json", "ok", f"快照可解析：{len(cards)} 张卡片 · {target}")
        except (OSError, ValueError) as exc:
            _add(
                "snapshot_json",
                "error",
                f"快照无法解析：{exc}",
                "从 .bak 恢复（experiences.json.bak）或用 `experience add` 重新写入；doctor 不会修改文件",
            )
    else:
        _add(
            "snapshot_json",
            "warn",
            f"快照不存在：{target}",
            "经验库会在任务终态自动创建",
        )

    bak = target.with_name(target.name + ".bak")
    if bak.exists():
        try:
            json.loads(bak.read_text(encoding="utf-8"))
            _add("backup", "ok", f"备份可用：{bak}")
        except (OSError, ValueError) as exc:
            _add("backup", "error", f"备份不可解析：{exc}", "重新生成备份：先 add/edit 一张卡再检查")
    else:
        _add(
            "backup",
            "warn",
            "没有 .bak 备份（首次写入后会自动生成）",
            "编辑或新增卡片后会自动轮换备份",
        )

    load_ms = round((time.perf_counter() - started) * 1000, 2)
    _add("index_load", "ok", f"索引加载耗时 {load_ms} ms（{len(cards)} 张卡片）")

    if cards:
        over_total = len(cards) > cfg.max_records
        app_counter: dict[str, int] = {}
        for card in cards:
            for app in card.scope.apps:
                app_counter[app] = app_counter.get(app, 0) + 1
        over_apps = [app for app, n in app_counter.items() if n > cfg.max_per_app]
        if over_total or over_apps:
            _add(
                "limits",
                "warn",
                f"超过上限：总卡片 {len(cards)}/{cfg.max_records}"
                + (f"；单应用超限 {', '.join(over_apps)}" if over_apps else ""),
                "用 `experience prune` 预览后清理（或提升 [experience] max_records / max_per_app）",
            )
        else:
            _add("limits", "ok", f"上限正常：{len(cards)}/{cfg.max_records} 条，单应用 ≤ {cfg.max_per_app}")

        expired = 0
        for card in cards:
            ts = _parse_ts(card.stats.last_used) or _parse_ts(card.updated_at)
            if ts is not None and cfg.ttl_days > 0 and (now_dt - ts).days > cfg.ttl_days:
                expired += 1
        if expired:
            _add(
                "expiry",
                "warn",
                f"{expired} 张卡片超过 TTL（{cfg.ttl_days} 天未使用）",
                "用 `experience prune` 预览清理计划",
            )
        else:
            _add("expiry", "ok", f"没有超过 TTL（{cfg.ttl_days} 天）的卡片")

        excluded_hits = [
            card.id
            for card in cards
            if any(_name_match(app, blocked) for app in card.scope.apps for blocked in cfg.exclude_apps)
        ]
        _add(
            "exclude_apps",
            "ok",
            f"exclude_apps 生效：{len(cfg.exclude_apps)} 项配置，命中 {len(excluded_hits)} 张卡片",
        )
    else:
        _add("limits", "ok", f"上限正常：0/{cfg.max_records} 条")
        _add("expiry", "ok", "没有过期卡片")
        _add("exclude_apps", "ok", f"exclude_apps 生效：{len(cfg.exclude_apps)} 项配置")

    errors = len([c for c in checks if c["severity"] == "error"])
    warnings = len([c for c in checks if c["severity"] == "warn"])
    return {
        "store": str(target),
        "checks": checks,
        "summary": {
            "errors": errors,
            "warnings": warnings,
            "ok": len([c for c in checks if c["severity"] == "ok"]),
            "passed": errors == 0,
        },
    }


def _name_match(a: str, b: str) -> bool:
    """Loose app-name comparison used by the exclude_apps report."""
    na, nb = normalize_text(a), normalize_text(b)
    if not na or not nb:
        return False
    if na == nb:
        return True
    shorter = min(len(na), len(nb))
    return shorter >= 3 and (na in nb or nb in na)


def search_experiences(
    path: str | Path,
    query: str,
    *,
    app: str | None = None,
    kind: str | None = None,
    status: str | None = None,
    min_confidence: float | None = None,
    limit: int = 5,
    explain: bool = False,
    target: str | None = None,
    config: ExperienceConfig | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Search the library with the real retrieval engine and preview the injection block."""
    cfg = config or ExperienceConfig()
    target_path = Path(path).expanduser()
    store = ExperienceStore.from_file(target_path, config=cfg, quarantine_corrupt=False)
    data = list_experience_cards(
        store,
        query=query,
        app=app,
        kind=kind,
        status=status,
        min_confidence=min_confidence,
        limit=limit,
        explain=explain,
        target=target,
    )
    hits = store.retrieve(
        query,
        app_hints=[app] if app else None,
        statuses=[status] if status is not None else ["active"],
        min_confidence=min_confidence,
        target=target,
        now=now,
    )
    preview = build_inject_block(hits, cfg)
    data["inject_preview"] = {
        "candidates": preview.candidates,
        "injected": preview.injected,
        "dropped_count": preview.dropped_count,
        "dropped_from": preview.dropped_from,
        "dropped_ids": list(preview.dropped_ids),
        "chars": preview.chars,
        "raw_chars": preview.raw_chars,
        "truncated": preview.truncated,
        "trimmed_card": preview.trimmed_card,
        "trimmed_chars": preview.trimmed_chars,
        "limit": preview.limit,
        "meta": preview.meta,
        "notice": preview.notice,
        "text": preview.text,
    }
    return data


def delete_experience(
    path: str | Path,
    card_id: str,
    *,
    config: ExperienceConfig,
    dry_run: bool = False,
    actor: str = "cli",
    lock_timeout_s: float = 10.0,
) -> dict[str, Any]:
    """Physically delete one card (``experience forget/delete``, ``DELETE /v1/experiences/{id}``)."""
    target = Path(path).expanduser()
    if dry_run:
        store = ExperienceStore.from_file(target, config=config, quarantine_corrupt=False)
        card = find_card(store, card_id)
        return {
            "id": card.id,
            "deleted": False,
            "dry_run": True,
            "card": card.model_dump(by_alias=True, mode="json"),
            "store": str(target),
            "remaining": len(store.cards),
        }
    try:
        with locked_experience_store(target, config=config, lock_timeout_s=lock_timeout_s) as store:
            card = find_card(store, card_id)
            store.remove_card(card.id)
            audit_entry = {
                "ts": _now_str(),
                "event": "experience.forgotten",
                "id": card.id,
                "actor": actor,
                "kind": card.kind,
                "goal_pattern": card.goal_pattern,
            }
            store.save(audit=[audit_entry])
            return {
                "id": card.id,
                "deleted": True,
                "dry_run": False,
                "card": card.model_dump(by_alias=True, mode="json"),
                "store": str(target),
                "backup": str(target) + ".bak",
                "remaining": len(store.cards),
            }
    except ExperienceStoreLocked as exc:
        raise _locked_error(exc, target) from exc
    except ExperienceStoreError as exc:
        raise _persist_error(exc, target) from exc


def delete_experiences(
    path: str | Path,
    card_ids: list[str],
    *,
    config: ExperienceConfig,
    dry_run: bool = False,
    actor: str = "cli",
    lock_timeout_s: float = 10.0,
) -> dict[str, Any]:
    """Physically delete a batch of cards in one locked transaction (CLI ``--all/--app``)."""
    target = Path(path).expanduser()
    ordered_ids: list[str] = []
    for raw in card_ids or []:
        cid = raw.strip() if isinstance(raw, str) else ""
        if cid and cid not in ordered_ids:
            ordered_ids.append(cid)
    if not ordered_ids:
        raise MaintenanceError(
            "NOT_FOUND",
            "删除目标为空：未指定任何经验卡片 id",
            path=str(target),
            field="id",
            hint="指定一个或多个 id；运行 `skydive-agent experience list` 查看可用卡片",
        )
    if dry_run:
        store = ExperienceStore.from_file(target, config=config, quarantine_corrupt=False)
        items = [c for c in (store.get(cid) for cid in ordered_ids) if c is not None]
        if not items:
            raise MaintenanceError(
                "NOT_FOUND",
                "删除目标为空：未找到任何匹配的经验卡片",
                path=str(target),
                field="id",
                hint="运行 `skydive-agent experience list` 查看可用卡片；确认 --runs-dir/--memory-id 指向正确目录",
            )
        return {
            "deleted": False,
            "dry_run": True,
            "ids": [c.id for c in items],
            "deleted_count": 0,
            "would_delete": len(items),
            "items": [c.model_dump(by_alias=True, mode="json") for c in items],
            "store": str(target),
            "remaining": len(store.cards),
        }
    try:
        with locked_experience_store(target, config=config, lock_timeout_s=lock_timeout_s) as store:
            removed: list[ExperienceCard] = []
            for cid in ordered_ids:
                card = store.remove_card(cid)
                if card is not None:
                    removed.append(card)
            if not removed:
                raise MaintenanceError(
                    "NOT_FOUND",
                    "删除目标为空：未找到任何匹配的经验卡片",
                    path=str(target),
                    field="id",
                    hint="运行 `skydive-agent experience list` 查看可用卡片；确认 --runs-dir/--memory-id 指向正确目录",
                )
            ts = _now_str()
            audit = [
                {
                    "ts": ts,
                    "event": "experience.forgotten",
                    "id": card.id,
                    "actor": actor,
                    "kind": card.kind,
                    "goal_pattern": card.goal_pattern,
                }
                for card in removed
            ]
            store.save(audit=audit)
            return {
                "deleted": True,
                "dry_run": False,
                "ids": [c.id for c in removed],
                "deleted_count": len(removed),
                "items": [c.model_dump(by_alias=True, mode="json") for c in removed],
                "store": str(target),
                "backup": str(target) + ".bak",
                "remaining": len(store.cards),
            }
    except ExperienceStoreLocked as exc:
        raise _locked_error(exc, target) from exc
    except ExperienceStoreError as exc:
        raise _persist_error(exc, target) from exc


# ---------------------------------------------------------------------------
# prune / export / import (spec §10.1 / §10.2, E14)
# ---------------------------------------------------------------------------

EXPORT_SCHEMA = "routine.experience.export/v1"
#: Draft routine candidate written by promotion (spec §8 / E12); consumed later by the routines compiler.
ROUTINE_CANDIDATE_SCHEMA = "routine.candidate/v1"
#: §8 静默期：新记录 24 小时内不参与升级。
PROMOTION_SILENCE_HOURS = 24
#: §8 退役阈值：``confidence < 0.25`` 的活跃卡片在 prune 时退役。
RETIRE_CONFIDENCE_FLOOR = 0.25


def write_routine_candidate(
    store_path: str | Path,
    card: ExperienceCard,
    *,
    now: datetime | None = None,
) -> Path:
    """Write the draft routine candidate for a promoted card (spec §8 / E12).

    Staged next to the store under ``candidates/<card_id>.json`` as a
    ``routine.candidate/v1`` document with ``status: "draft"`` and ``verified: false``.
    The routines compiler (not implemented yet) is expected to consume it through its
    lint + regression gates and human review — promotion never auto-verifies a routine.
    """
    now_dt = now or datetime.now()
    target = Path(store_path).expanduser()
    out = target.parent / "candidates" / f"{card.id}.json"
    payload = {
        "schema": ROUTINE_CANDIDATE_SCHEMA,
        "status": "draft",
        "verified": False,
        "source_experience_id": card.id,
        "created_at": now_dt.strftime("%Y-%m-%d %H:%M:%S"),
        "goal_pattern": card.goal_pattern,
        "aliases": list(card.aliases),
        "scope": card.scope.model_dump(mode="json"),
        "preconditions": card.preconditions,
        "steps": list(card.playbook),
        "do_not": list(card.do_not),
        "evidence": card.evidence.model_dump(mode="json"),
        "confidence": float(card.stats.confidence),
        "success_streak": int(card.stats.success_streak),
        "note": "由经验记忆 promotion 生成的 routine 草稿；待 routines 包（RoutineCompiler）lint + 回归门禁 + 人审后才可 verified",
    }
    text = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_name(f".{out.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, out)
    return out


def _prune_eval(card: ExperienceCard, cfg: ExperienceConfig, now_dt: datetime) -> tuple[str, str, str]:
    """Return ``(action, reason, detail)`` for one active card (``retire`` or ``keep``)."""
    if int(card.stats.contradictions) >= RETIRED_CONTRADICTIONS:
        return (
            "retire",
            "contradictions",
            f"contradictions={int(card.stats.contradictions)}（≥ {RETIRED_CONTRADICTIONS}）",
        )
    confidence = float(card.stats.confidence)
    if confidence < RETIRE_CONFIDENCE_FLOOR:
        return "retire", "low_confidence", f"confidence {confidence:.2f} < {RETIRE_CONFIDENCE_FLOOR:.2f}"
    last_ts = _parse_ts(card.stats.last_used) or _parse_ts(card.updated_at)
    if cfg.ttl_days > 0 and last_ts is not None and (now_dt - last_ts).days > cfg.ttl_days:
        days = (now_dt - last_ts).days
        return "retire", "ttl", f"TTL {days} 天未使用（> {cfg.ttl_days} 天）"
    days = (now_dt - last_ts).days if last_ts is not None else None
    detail = f"置信 {confidence:.2f}" + (f" · 最近使用 {days} 天前" if days is not None else "")
    return "keep", "ok", detail


def _evict_sort_key(card: ExperienceCard) -> tuple[float, datetime]:
    """Over-limit eviction order (§5.5): lowest confidence, then oldest ``last_seen``."""
    ts = (
        _parse_ts(card.stats.last_used)
        or _parse_ts(card.stats.last_seen)
        or _parse_ts(card.updated_at)
        or datetime.min
    )
    return (float(card.stats.confidence), ts)


def _build_prune_plan(cards: Sequence[ExperienceCard], cfg: ExperienceConfig, now_dt: datetime) -> dict[str, Any]:
    """Compute the prune plan without touching any file (spec §5.5 / §8 / E14).

    * retire: active cards with ``contradictions >= 2``, ``confidence < 0.25`` or past TTL;
    * evict (delete): when active cards still exceed ``max_per_app`` or ``max_records``,
      drop the lowest-confidence / oldest ``last_seen`` cards until under the limit.
    Non-active cards are left untouched and excluded from the plan.
    """
    active = [c for c in cards if c.status == "active"]
    decisions: dict[str, tuple[str, str, str]] = {}
    for card in active:
        decisions[card.id] = _prune_eval(card, cfg, now_dt)

    evicted: set[str] = set()
    app_names: list[str] = []
    for card in active:
        for app in card.scope.apps:
            if app and app not in app_names:
                app_names.append(app)
    for app in app_names:
        current = [
            c
            for c in active
            if decisions[c.id][0] == "keep" and c.id not in evicted and app in c.scope.apps
        ]
        over = len(current) - cfg.max_per_app
        if over > 0:
            for card in sorted(current, key=_evict_sort_key)[:over]:
                evicted.add(card.id)
                decisions[card.id] = (
                    "delete",
                    "max_per_app",
                    f"单应用 {app} 超限（{len(current)} / {cfg.max_per_app}）",
                )
    survivors = [c for c in active if decisions[c.id][0] == "keep" and c.id not in evicted]
    if len(survivors) > cfg.max_records:
        over = len(survivors) - cfg.max_records
        for card in sorted(survivors, key=_evict_sort_key)[:over]:
            evicted.add(card.id)
            decisions[card.id] = (
                "delete",
                "max_records",
                f"总数超限（{len(survivors)} / {cfg.max_records}）",
            )

    order = {"retire": 0, "delete": 1, "keep": 2}
    ordered = sorted(active, key=lambda c: (order[decisions[c.id][0]], float(c.stats.confidence), c.id))
    items = [
        {
            "id": c.id,
            "kind": c.kind,
            "status": c.status,
            "confidence": float(c.stats.confidence),
            "goal_pattern": c.goal_pattern,
            "action": decisions[c.id][0],
            "reason": decisions[c.id][1],
            "detail": decisions[c.id][2],
        }
        for c in ordered
    ]
    retire_ids = [i["id"] for i in items if i["action"] == "retire"]
    delete_ids = [i["id"] for i in items if i["action"] == "delete"]
    kept = len([i for i in items if i["action"] == "keep"])
    active_after = len(active) - len(retire_ids) - len(delete_ids)
    return {
        "changed": bool(retire_ids or delete_ids),
        "items": items,
        "retire_ids": retire_ids,
        "delete_ids": delete_ids,
        "counts": {
            "library_total": len(cards),
            "active_before": len(active),
            "active_after": active_after,
            "retired": len(retire_ids),
            "deleted": len(delete_ids),
            "kept": kept,
        },
        "limits": {
            "max_records": cfg.max_records,
            "max_per_app": cfg.max_per_app,
            "ttl_days": cfg.ttl_days,
            "min_confidence": RETIRE_CONFIDENCE_FLOOR,
            "active_before": len(active),
            "active_after": active_after,
        },
    }


def prune_experiences(
    path: str | Path,
    *,
    apply: bool = False,
    config: ExperienceConfig | None = None,
    actor: str = "cli",
    now: datetime | None = None,
    lock_timeout_s: float = 10.0,
) -> dict[str, Any]:
    """Preview (default) or apply the prune plan (spec §5.5 / §10.1 / E14).

    Dry-run (``apply=False``) never writes: no snapshot change, no ``.bak``, no audit.
    ``apply=True`` retires / evicts inside one locked transaction, rotates ``.bak`` and
    appends ``experience.retired`` / ``experience.forgotten`` / ``experience.cleanup``
    audit entries.  When nothing needs pruning the file is left untouched.
    """
    cfg = config or ExperienceConfig()
    target = Path(path).expanduser()
    now_dt = now or datetime.now()
    stamp = now_dt.strftime("%Y-%m-%d %H:%M:%S")
    if not apply:
        store = ExperienceStore.from_file(target, config=cfg, quarantine_corrupt=False)
        plan = _build_prune_plan(store.cards, cfg, now_dt)
        return {**plan, "store": str(target), "dry_run": True, "applied": False, "now": stamp}
    try:
        with locked_experience_store(target, config=cfg, lock_timeout_s=lock_timeout_s) as locked:
            plan = _build_prune_plan(locked.cards, cfg, now_dt)
            if not plan["changed"]:
                return {**plan, "store": str(target), "dry_run": False, "applied": True, "now": stamp}
            items_by_id = {item["id"]: item for item in plan["items"]}
            audit: list[dict[str, Any]] = []
            for cid in plan["retire_ids"]:
                card = locked.get(cid)
                if card is None:
                    continue
                updated = card.model_copy(deep=True)
                updated.status = "retired"
                updated.updated_at = stamp
                locked.replace_card(updated)
                info = items_by_id.get(cid, {})
                audit.append(
                    {
                        "ts": stamp,
                        "event": "experience.retired",
                        "id": cid,
                        "actor": actor,
                        "reason": info.get("reason", ""),
                        "contradictions": int(updated.stats.contradictions),
                    }
                )
            for cid in plan["delete_ids"]:
                card = locked.remove_card(cid)
                if card is None:
                    continue
                info = items_by_id.get(cid, {})
                audit.append(
                    {
                        "ts": stamp,
                        "event": "experience.forgotten",
                        "id": cid,
                        "actor": actor,
                        "kind": card.kind,
                        "goal_pattern": card.goal_pattern,
                        "reason": info.get("reason", ""),
                    }
                )
            audit.append(
                {
                    "ts": stamp,
                    "event": "experience.cleanup",
                    "actor": actor,
                    "retired": plan["counts"]["retired"],
                    "deleted": plan["counts"]["deleted"],
                    "kept": plan["counts"]["kept"],
                    "retired_ids": list(plan["retire_ids"]),
                    "deleted_ids": list(plan["delete_ids"]),
                }
            )
            locked.save(audit=audit)
            plan["counts"]["library_total"] = len(locked.cards)
            return {
                **plan,
                "store": str(target),
                "dry_run": False,
                "applied": True,
                "now": stamp,
                "backup": str(target) + ".bak",
                "audit_path": str(target.parent / AUDIT_FILENAME),
            }
    except ExperienceStoreLocked as exc:
        raise _locked_error(exc, target) from exc
    except ExperienceStoreError as exc:
        raise _persist_error(exc, target) from exc


def _anonymize_card(card: ExperienceCard) -> ExperienceCard:
    """Strip evidence paths and aliases for ``experience export --anonymize``."""
    clean = card.model_copy(deep=True)
    clean.aliases = []
    clean.evidence.trace_ref = ""
    clean.evidence.frames = []
    return clean


def export_experiences(
    path: str | Path,
    out_path: str | Path,
    *,
    anonymize: bool = False,
    config: ExperienceConfig | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Export the card library and stats to a JSON file (spec §10.1 ``experience export``)."""
    cfg = config or ExperienceConfig()
    target = Path(path).expanduser()
    out = Path(out_path).expanduser()
    now_dt = now or datetime.now()
    if out.exists() and out.is_dir():
        raise MaintenanceError(
            "USAGE_ERROR",
            f"导出路径是目录：{out}",
            path=str(out),
            field="path",
            hint="给出文件路径，例如 `experience export runs/backup/experiences.json`",
        )
    store = ExperienceStore.from_file(target, config=cfg, quarantine_corrupt=False)
    cards = [_anonymize_card(c) for c in store.cards] if anonymize else list(store.cards)
    stats = experience_stats(target, config=cfg, now=now_dt)
    payload = {
        "schema": EXPORT_SCHEMA,
        "exported_at": now_dt.strftime("%Y-%m-%d %H:%M:%S"),
        "anonymized": bool(anonymize),
        "store": str(target),
        "stats": {
            key: stats[key]
            for key in (
                "library_total",
                "active",
                "retired",
                "by_kind",
                "by_status",
                "avg_confidence",
                "top_apps",
                "expired",
                "max_records",
            )
        },
        "items": [card.model_dump(by_alias=True, mode="json") for card in cards],
    }
    text = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    try:
        out.parent.mkdir(parents=True, exist_ok=True)
        tmp = out.with_name(f".{out.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, out)
    except OSError as exc:
        raise MaintenanceError(
            "EXECUTION_FAILED",
            f"导出失败：{exc}",
            path=str(out),
            hint="检查目标目录是否存在且可写，或换一个导出路径（例如 --runs-dir 下的 backup 目录）",
        ) from exc
    return {
        "path": str(out),
        "exported": True,
        "count": len(cards),
        "anonymized": bool(anonymize),
        "bytes": len(text.encode("utf-8")),
        "schema": EXPORT_SCHEMA,
        "store": str(target),
        "exported_at": payload["exported_at"],
    }


def _load_import_cards(in_path: Path) -> list[ExperienceCard]:
    """Read cards from an export file, a store snapshot or a single card object."""
    if not in_path.is_file():
        raise MaintenanceError(
            "VALIDATION_ERROR",
            f"导入文件不存在：{in_path}",
            path=str(in_path),
            field="file",
            hint="检查 <path> 参数；可先用 `skydive-agent experience export <file>` 生成导入文件",
        )
    try:
        payload = json.loads(in_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise MaintenanceError(
            "SCHEMA_INVALID",
            f"导入文件无法解析：{exc}",
            path=str(in_path),
            field="file",
            hint="导入文件应为 JSON（`experience export` 产物或 routine.experience.store/v1 快照）",
        ) from exc
    if isinstance(payload, list):
        raw_items: Any = payload
    elif isinstance(payload, dict):
        if isinstance(payload.get("items"), list):
            raw_items = payload["items"]
        elif "kind" in payload:
            raw_items = [payload]
        else:
            raise MaintenanceError(
                "SCHEMA_INVALID",
                "导入文件缺少 items 数组",
                path=str(in_path),
                field="items",
                hint="导入文件应为 `experience export` 的导出文件（含 items）或单张卡片对象",
            )
    else:
        raise MaintenanceError(
            "SCHEMA_INVALID",
            "导入文件必须是一个对象或卡片数组",
            path=str(in_path),
            field="file",
            hint="使用 `experience export` 生成导入文件，或给出卡片对象的 items 数组",
        )
    cards: list[ExperienceCard] = []
    for index, raw in enumerate(raw_items, start=1):
        try:
            cards.append(ExperienceCard.model_validate(raw))
        except ValidationError as exc:
            first = exc.errors()[0] if exc.errors() else {}
            loc = [str(part) for part in first.get("loc", ()) if part != "__root__"]
            field = ".".join(loc) or "card"
            raise MaintenanceError(
                "SCHEMA_INVALID",
                f"第 {index} 张卡片字段 `{field}` 不合法：{first.get('msg', 'schema 校验失败')}",
                path=str(in_path),
                field=f"items[{index - 1}].{field}" if field != "card" else f"items[{index - 1}]",
                hint=_card_kind_hint(field),
            ) from exc
    return cards


def _later_ts(a: str, b: str) -> str:
    da, db = _parse_ts(a), _parse_ts(b)
    if da is None:
        return b or a
    if db is None:
        return a
    return a if da >= db else b


def _merge_imported_card(
    existing: ExperienceCard, incoming: ExperienceCard, *, stamp: str
) -> tuple[ExperienceCard, dict[str, Any]]:
    """Merge an imported card into the library card with the same §5.3 match key.

    Kept idempotent: re-importing the same export does not inflate ``seen`` /
    ``confidence`` (the higher values win), and newer content replaces older text.
    """
    merged = existing.model_copy(deep=True)
    changes: dict[str, Any] = {}
    if float(incoming.stats.confidence) > float(existing.stats.confidence):
        changes["confidence"] = {
            "old": float(existing.stats.confidence),
            "new": float(incoming.stats.confidence),
        }
        merged.stats.confidence = float(incoming.stats.confidence)
    for attr in ("seen", "success_after_hint", "contradictions"):
        old_val = int(getattr(existing.stats, attr))
        new_val = int(getattr(incoming.stats, attr))
        if new_val > old_val:
            setattr(merged.stats, attr, new_val)
            changes[attr] = {"old": old_val, "new": new_val}
    last_used = _later_ts(existing.stats.last_used, incoming.stats.last_used)
    if last_used and last_used != existing.stats.last_used:
        merged.stats.last_used = last_used
    last_seen = _later_ts(existing.stats.last_seen, incoming.stats.last_seen)
    if last_seen and last_seen != existing.stats.last_seen:
        merged.stats.last_seen = last_seen
    existing_dt = _parse_ts(existing.updated_at) or datetime.min
    incoming_dt = _parse_ts(incoming.updated_at) or datetime.min
    prefer_incoming = incoming_dt >= existing_dt
    for field_name in ("playbook", "failure_lesson", "do_not", "preconditions", "aliases"):
        old_val = getattr(existing, field_name)
        new_val = getattr(incoming, field_name)
        if not new_val or new_val == old_val:
            continue
        if prefer_incoming or not old_val:
            setattr(merged, field_name, list(new_val) if isinstance(new_val, list) else new_val)
            changes[field_name] = {"old": old_val, "new": new_val}
    if incoming.evidence.events_idx:
        merged.evidence.events_idx = [*existing.evidence.events_idx, *incoming.evidence.events_idx][-3:]
    if incoming.evidence.frames:
        merged.evidence.frames = [*existing.evidence.frames, *incoming.evidence.frames][-3:]
    if incoming.evidence.trace_ref and not existing.evidence.trace_ref:
        merged.evidence.trace_ref = incoming.evidence.trace_ref
    merged.updated_at = stamp
    return merged, changes


def _fresh_card_id(now_dt: datetime, taken: set[str]) -> str:
    for _ in range(16):
        cid = f"exp_{now_dt.strftime('%Y%m%dT%H%M%S')}_{uuid.uuid4().hex[:6]}"
        if cid not in taken:
            return cid
    return f"exp_{now_dt.strftime('%Y%m%dT%H%M%S')}_{uuid.uuid4().hex[:10]}"


def _build_import_plan(
    cards: Sequence[ExperienceCard],
    incoming: Sequence[ExperienceCard],
    *,
    merge: bool,
    now_dt: datetime,
    stamp: str,
) -> list[dict[str, Any]]:
    by_key: dict[tuple[Any, ...], ExperienceCard] = {}
    for card in cards:
        key = ExperienceStore.merge_key(card)
        current = by_key.get(key)
        if current is None or (current.status == "retired" and card.status != "retired"):
            by_key[key] = card
    taken = {c.id for c in cards}
    ops: list[dict[str, Any]] = []
    for card in incoming:
        key = ExperienceStore.merge_key(card)
        existing = by_key.get(key)
        if existing is not None:
            if merge:
                merged, changes = _merge_imported_card(existing, card, stamp=stamp)
                by_key[key] = merged
                ops.append(
                    {
                        "action": "merge",
                        "id": existing.id,
                        "incoming": card,
                        "existing": existing,
                        "card": merged,
                        "changes": changes,
                    }
                )
            else:
                ops.append(
                    {
                        "action": "conflict",
                        "id": existing.id,
                        "incoming": card,
                        "existing": existing,
                        "reason": "merge_key",
                    }
                )
            continue
        new_card = card.model_copy(deep=True)
        if new_card.id in taken:
            if not merge:
                ops.append(
                    {
                        "action": "conflict",
                        "id": card.id,
                        "incoming": card,
                        "existing": None,
                        "reason": "id",
                    }
                )
                continue
            new_card.id = _fresh_card_id(now_dt, taken)
        taken.add(new_card.id)
        by_key[key] = new_card
        ops.append({"action": "add", "id": new_card.id, "incoming": card, "existing": None, "card": new_card})
    return ops


def _import_items(ops: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for op in ops:
        incoming = op["incoming"]
        reason = op.get("reason")
        if not reason:
            reason = {"add": "new_card", "merge": "merged_match_key"}.get(op["action"], op["action"])
        out.append(
            {
                "id": op["id"],
                "action": op["action"],
                "kind": incoming.kind,
                "goal_pattern": incoming.goal_pattern,
                "confidence": float(incoming.stats.confidence),
                "reason": reason,
            }
        )
    return out


def import_experiences(
    path: str | Path,
    in_path: str | Path,
    *,
    merge: bool = False,
    dry_run: bool = False,
    config: ExperienceConfig | None = None,
    actor: str = "cli",
    now: datetime | None = None,
    lock_timeout_s: float = 10.0,
) -> dict[str, Any]:
    """Import cards from an export / snapshot file (spec §10.1 ``experience import``).

    * new cards are added with an ``experience.recorded`` audit entry;
    * cards matching an existing card's §5.3 merge key are conflicts: without
      ``--merge`` the import refuses with ``NEEDS_CONFIRM`` (exit 3 / HTTP 409) after a
      dry-run preview, with ``--merge`` they are merged by match key (idempotent) and
      audited as ``experience.updated`` with ``reason: import_merged``.
    """
    cfg = config or ExperienceConfig()
    target = Path(path).expanduser()
    source = Path(in_path).expanduser()
    now_dt = now or datetime.now()
    stamp = now_dt.strftime("%Y-%m-%d %H:%M:%S")
    incoming = _load_import_cards(source)
    # Spec §5.5: scrub secrets before imported cards enter the store.
    incoming = [redact_card(card, config=cfg)[0] for card in incoming]

    def _counts(ops: Sequence[dict[str, Any]]) -> dict[str, int]:
        return {
            "incoming": len(incoming),
            "added": len([o for o in ops if o["action"] == "add"]),
            "merged": len([o for o in ops if o["action"] == "merge"]),
            "conflicts": len([o for o in ops if o["action"] == "conflict"]),
        }

    if dry_run:
        store = ExperienceStore.from_file(target, config=cfg, quarantine_corrupt=False)
        ops = _build_import_plan(store.cards, incoming, merge=merge, now_dt=now_dt, stamp=stamp)
        return {
            "store": str(target),
            "source": str(source),
            "merge": bool(merge),
            "dry_run": True,
            "changed": False,
            "counts": _counts(ops),
            "items": _import_items(ops),
            "library_total": len(store.cards),
        }
    try:
        with locked_experience_store(target, config=cfg, lock_timeout_s=lock_timeout_s) as locked:
            ops = _build_import_plan(locked.cards, incoming, merge=merge, now_dt=now_dt, stamp=stamp)
            conflicts = [o for o in ops if o["action"] == "conflict"]
            if conflicts and not merge:
                raise MaintenanceError(
                    "NEEDS_CONFIRM",
                    f"导入冲突：{len(conflicts)} 张卡片与库内已有卡片匹配（未加 --merge）",
                    path=str(target),
                    field="merge",
                    hint="加 --merge 按匹配键合并导入（幂等），或先用 --dry-run 预览冲突清单",
                )
            adds = [o for o in ops if o["action"] == "add"]
            merges = [o for o in ops if o["action"] == "merge"]
            changed = bool(adds or merges)
            result: dict[str, Any] = {
                "store": str(target),
                "source": str(source),
                "merge": bool(merge),
                "dry_run": False,
                "changed": changed,
                "counts": _counts(ops),
                "items": _import_items(ops),
            }
            if not changed:
                result["library_total"] = len(locked.cards)
                return result
            audit: list[dict[str, Any]] = []
            for op in adds:
                card = op["card"]
                locked._cards.append(card)
                audit.append(
                    {
                        "ts": stamp,
                        "event": "experience.recorded",
                        "id": card.id,
                        "actor": actor,
                        "kind": card.kind,
                        "confidence": float(card.stats.confidence),
                        "source": card.source,
                        "llm_calls": 0,
                        "reason": "imported",
                    }
                )
            for op in merges:
                locked.replace_card(op["card"])
                audit.append(
                    {
                        "ts": stamp,
                        "event": "experience.updated",
                        "id": op["id"],
                        "actor": actor,
                        "reason": "import_merged",
                        "changes": op.get("changes", {}),
                    }
                )
            locked._reindex()
            locked.save(audit=audit)
            result["library_total"] = len(locked.cards)
            result["backup"] = str(target) + ".bak"
            result["audit_path"] = str(target.parent / AUDIT_FILENAME)
            return result
    except MaintenanceError:
        raise
    except ExperienceStoreLocked as exc:
        raise _locked_error(exc, target) from exc
    except ExperienceStoreError as exc:
        raise _persist_error(exc, target) from exc
