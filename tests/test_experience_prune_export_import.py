"""Tests for `experience prune / export / import` (spec §10.1 / §10.2 / E14).

Covers the three remaining maintenance commands:

* ``prune``  — TTL / contradictions / low-confidence retirement + over-limit eviction
  (``max_records`` / ``max_per_app``), dry-run by default, ``--apply`` writes with
  ``.bak`` rotation and ``experience.cleanup`` audit;
* ``export`` — card library + stats snapshot, ``--anonymize`` strips evidence paths
  and aliases;
* ``import`` — adds new cards, conflicts require ``--merge`` (exit 3), merged by the
  §5.3 match key and idempotent on re-import.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from skydive_agent import cli
from skydive_agent.config import ExperienceConfig
from skydive_agent.context.experience_maintenance import (
    MaintenanceError,
    export_experiences,
    import_experiences,
    prune_experiences,
)
from skydive_agent.context.experience_store import (
    ExperienceCard,
    ExperienceEvidence,
    ExperienceScope,
    ExperienceStats,
    ExperienceStore,
)

NOW = datetime(2026, 12, 20, 12, 0, 0)
EXPORT_SCHEMA = "routine.experience.export/v1"


def _stamp(days_ago: float = 0.0) -> str:
    return (NOW - timedelta(days=days_ago)).strftime("%Y-%m-%d %H:%M:%S")


def _card(
    *,
    id: str,
    kind: str = "success_playbook",
    goal: str = "整理下载目录里的发票",
    confidence: float = 0.8,
    seen: int = 1,
    contradictions: int = 0,
    success_after_hint: int = 0,
    last_used_days_ago: float = 1.0,
    updated_days_ago: float | None = None,
    status: str = "active",
    apps: tuple[str, ...] = ("Finder",),
    domains: tuple[str, ...] = (),
    platform: str = "",
    playbook: list[str] | None = None,
    failure_lesson: str = "",
    do_not: list[str] | None = None,
    aliases: list[str] | None = None,
    trace_ref: str = "",
    frames: list[str] | None = None,
    events_idx: list[int] | None = None,
    source: str = "rule",
) -> ExperienceCard:
    updated = _stamp(updated_days_ago if updated_days_ago is not None else last_used_days_ago)
    last_used = _stamp(last_used_days_ago)
    return ExperienceCard(
        id=id,
        kind=kind,  # type: ignore[arg-type]
        created_at=updated,
        updated_at=updated,
        goal_pattern=goal,
        aliases=list(aliases or []),
        scope=ExperienceScope(apps=list(apps), domains=list(domains), platform=platform),
        playbook=list(playbook if playbook is not None else ["先 dry-run 列出映射，再逐条改名"]),
        failure_lesson=failure_lesson,
        do_not=list(do_not or []),
        evidence=ExperienceEvidence(
            trace_ref=trace_ref,
            events_idx=list(events_idx or []),
            frames=list(frames or []),
        ),
        stats=ExperienceStats(
            seen=seen,
            success_after_hint=success_after_hint,
            contradictions=contradictions,
            last_used=last_used,
            last_seen=last_used,
            confidence=confidence,
        ),
        status=status,  # type: ignore[arg-type]
        source=source,
    )


def _seed(tmp_path: Path, cards: list[ExperienceCard]) -> tuple[Path, Path]:
    runs = tmp_path / "runs"
    path = runs / "desktop" / "experiences" / "experiences.json"
    ExperienceStore(cards, path=path).save()
    return runs, path


def _audit(path: Path) -> list[dict[str, Any]]:
    audit_path = path.parent / "experience_events.jsonl"
    if not audit_path.exists():
        return []
    return [json.loads(line) for line in audit_path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _cli_json(capsys) -> dict[str, Any]:
    out = capsys.readouterr()
    assert out.err == "", out.err
    return json.loads(out.out)


# ---------------------------------------------------------------------------
# prune
# ---------------------------------------------------------------------------


def test_prune_dry_run_plans_retire_and_keep_without_writing(tmp_path: Path):
    cards = [
        _card(id="exp_ttl", last_used_days_ago=112, updated_days_ago=112, confidence=0.31),
        _card(id="exp_contra", contradictions=2, confidence=0.6, last_used_days_ago=3),
        _card(id="exp_low", confidence=0.20, last_used_days_ago=2),
        _card(id="exp_ok", confidence=0.82, last_used_days_ago=2),
        _card(id="exp_retired", status="retired", confidence=0.7, last_used_days_ago=2),
    ]
    _, path = _seed(tmp_path, cards)
    before = path.read_text(encoding="utf-8")

    data = prune_experiences(path, apply=False, config=ExperienceConfig(), now=NOW)

    assert data["dry_run"] is True
    assert data["applied"] is False
    assert data["changed"] is True
    assert set(data["retire_ids"]) == {"exp_ttl", "exp_contra", "exp_low"}
    assert data["delete_ids"] == []
    by_id = {item["id"]: item for item in data["items"]}
    assert by_id["exp_ttl"]["action"] == "retire"
    assert by_id["exp_ttl"]["reason"] == "ttl"
    assert "112" in by_id["exp_ttl"]["detail"]
    assert by_id["exp_contra"]["reason"] == "contradictions"
    assert by_id["exp_low"]["reason"] == "low_confidence"
    assert by_id["exp_ok"]["action"] == "keep"
    assert "exp_retired" not in by_id  # already retired: untouched, not in plan
    assert data["counts"]["retired"] == 3
    assert data["counts"]["deleted"] == 0
    assert data["counts"]["kept"] == 1
    # dry-run never writes, never rotates .bak, never appends audit
    assert path.read_text(encoding="utf-8") == before
    assert not (path.parent / "experiences.json.bak").exists()
    assert _audit(path) == []


def test_prune_apply_retires_audits_and_rotates_backup(tmp_path: Path):
    cards = [
        _card(id="exp_ttl", last_used_days_ago=112, updated_days_ago=112, confidence=0.31),
        _card(id="exp_contra", contradictions=2, confidence=0.6, last_used_days_ago=3),
        _card(id="exp_ok", confidence=0.82, last_used_days_ago=2),
    ]
    _, path = _seed(tmp_path, cards)

    data = prune_experiences(path, apply=True, config=ExperienceConfig(), now=NOW)

    assert data["dry_run"] is False
    assert data["applied"] is True
    assert data["changed"] is True
    assert data["counts"]["retired"] == 2
    assert data["counts"]["kept"] == 1
    store = ExperienceStore.from_file(path, config=ExperienceConfig())
    assert store.get("exp_ttl").status == "retired"
    assert store.get("exp_contra").status == "retired"
    assert store.get("exp_ok").status == "active"
    assert (path.parent / "experiences.json.bak").exists()
    assert data["backup"] == str(path) + ".bak"
    audit = _audit(path)
    retired = [e for e in audit if e.get("event") == "experience.retired"]
    assert {e["id"] for e in retired} == {"exp_ttl", "exp_contra"}
    cleanup = [e for e in audit if e.get("event") == "experience.cleanup"]
    assert len(cleanup) == 1
    assert cleanup[0]["retired"] == 2
    assert cleanup[0]["deleted"] == 0
    assert cleanup[0]["kept"] == 1
    assert cleanup[0]["actor"] == "cli"


def test_prune_enforces_max_per_app_and_max_records(tmp_path: Path):
    cards = [
        _card(id="exp_keep_hi", confidence=0.90, last_used_days_ago=1, apps=("Calculator",)),
        _card(id="exp_drop_mid", confidence=0.50, last_used_days_ago=3, apps=("Calculator",)),
        _card(id="exp_drop_old", confidence=0.50, last_used_days_ago=10, apps=("Calculator",)),
        _card(id="exp_keep_mid", confidence=0.70, last_used_days_ago=1, apps=("Calculator",)),
        _card(id="exp_other", confidence=0.60, last_used_days_ago=2, apps=("Notes",)),
    ]
    _, path = _seed(tmp_path, cards)
    cfg = ExperienceConfig(max_per_app=2, max_records=100, ttl_days=90)

    data = prune_experiences(path, apply=False, config=cfg, now=NOW)

    assert set(data["delete_ids"]) == {"exp_drop_old", "exp_drop_mid"}
    by_id = {item["id"]: item for item in data["items"]}
    assert by_id["exp_drop_old"]["action"] == "delete"
    assert by_id["exp_drop_old"]["reason"] == "max_per_app"

    applied = prune_experiences(path, apply=True, config=cfg, now=NOW)
    assert applied["counts"]["deleted"] == 2
    store = ExperienceStore.from_file(path, config=cfg)
    assert {c.id for c in store.cards} == {"exp_keep_hi", "exp_keep_mid", "exp_other"}
    audit = _audit(path)
    forgotten = [e for e in audit if e.get("event") == "experience.forgotten"]
    assert {e["id"] for e in forgotten} == {"exp_drop_old", "exp_drop_mid"}
    cleanup = [e for e in audit if e.get("event") == "experience.cleanup"]
    assert cleanup and cleanup[0]["deleted"] == 2


def test_prune_enforces_max_records(tmp_path: Path):
    cards = [
        _card(id="exp_a", confidence=0.90, last_used_days_ago=1, apps=("A",)),
        _card(id="exp_b", confidence=0.40, last_used_days_ago=5, apps=("B",)),
        _card(id="exp_c", confidence=0.30, last_used_days_ago=2, apps=("C",)),
        _card(id="exp_d", confidence=0.80, last_used_days_ago=1, apps=("D",)),
    ]
    _, path = _seed(tmp_path, cards)
    cfg = ExperienceConfig(max_records=2, max_per_app=30, ttl_days=90)

    data = prune_experiences(path, apply=False, config=cfg, now=NOW)

    assert set(data["delete_ids"]) == {"exp_b", "exp_c"}
    by_id = {item["id"]: item for item in data["items"]}
    assert by_id["exp_b"]["reason"] == "max_records"
    assert data["limits"]["max_records"] == 2
    assert data["limits"]["active_after"] == 2


def test_prune_noop_apply_does_not_write(tmp_path: Path):
    _, path = _seed(tmp_path, [_card(id="exp_ok", confidence=0.82, last_used_days_ago=2)])
    before = path.read_text(encoding="utf-8")

    data = prune_experiences(path, apply=True, config=ExperienceConfig(), now=NOW)

    assert data["applied"] is True
    assert data["changed"] is False
    assert data["counts"]["retired"] == 0 and data["counts"]["deleted"] == 0
    assert path.read_text(encoding="utf-8") == before
    assert not (path.parent / "experiences.json.bak").exists()
    assert _audit(path) == []


def test_cli_prune_json_and_human(tmp_path: Path, capsys):
    runs, path = _seed(
        tmp_path,
        [
            _card(id="exp_ttl", last_used_days_ago=112, updated_days_ago=112, confidence=0.31),
            _card(id="exp_ok", confidence=0.82, last_used_days_ago=2),
        ],
    )
    code = cli.main(["experience", "prune", "--runs-dir", str(runs), "--json"])
    assert code == 0
    data = _cli_json(capsys)["data"]
    assert data["dry_run"] is True
    assert data["retire_ids"] == ["exp_ttl"]
    assert data["store"].endswith("experiences.json")

    code = cli.main(["experience", "prune", "--runs-dir", str(runs), "--color", "never"])
    assert code == 0
    out = capsys.readouterr().out
    assert "将处理 1 条" in out
    assert "retire" in out
    assert "exp_ttl" in out
    assert "上限检查" in out
    assert "--apply" in out

    code = cli.main(["experience", "prune", "--runs-dir", str(runs), "--apply", "--json"])
    assert code == 0
    applied = _cli_json(capsys)["data"]
    assert applied["applied"] is True and applied["changed"] is True
    assert applied["counts"]["retired"] == 1
    assert ExperienceStore.from_file(path, config=ExperienceConfig()).get("exp_ttl").status == "retired"

    code = cli.main(["experience", "prune", "--runs-dir", str(runs), "--apply", "--json"])
    assert code == 0
    again = _cli_json(capsys)["data"]
    assert again["changed"] is False


def test_cli_prune_rejects_apply_and_dry_run_together(tmp_path: Path, capsys):
    runs, _ = _seed(tmp_path, [_card(id="exp_ok")])
    code = cli.main(["experience", "prune", "--runs-dir", str(runs), "--apply", "--dry-run", "--json"])
    assert code == 2
    err = json.loads(capsys.readouterr().err)["error"]
    assert err["code"] == "USAGE_ERROR"
    assert "--apply" in err["hint"] or "--dry-run" in err["hint"]


# ---------------------------------------------------------------------------
# export
# ---------------------------------------------------------------------------


def test_export_writes_payload_with_stats_and_cards(tmp_path: Path):
    cards = [
        _card(id="exp_a", aliases=["整理发票"], trace_ref="traces/t1.json", frames=["f1.png"], events_idx=[1, 2]),
        _card(id="exp_b", kind="failure_lesson", goal="打开{app}", failure_lesson="锚点失效", apps=("Chrome",)),
    ]
    _, path = _seed(tmp_path, cards)
    out = tmp_path / "exports" / "backup.json"

    data = export_experiences(path, out, config=ExperienceConfig(), now=NOW)

    assert data["exported"] is True
    assert data["count"] == 2
    assert data["anonymized"] is False
    assert data["path"] == str(out)
    assert out.is_file()
    payload = json.loads(out.read_text(encoding="utf-8"))
    assert payload["schema"] == EXPORT_SCHEMA
    assert payload["anonymized"] is False
    assert payload["exported_at"] == "2026-12-20 12:00:00"
    assert len(payload["items"]) == 2
    assert payload["stats"]["library_total"] == 2
    assert payload["stats"]["by_kind"]["success_playbook"] == 1
    item = next(i for i in payload["items"] if i["id"] == "exp_a")
    assert item["aliases"] == ["整理发票"]
    assert item["evidence"]["trace_ref"] == "traces/t1.json"


def test_export_anonymize_strips_aliases_and_evidence_paths(tmp_path: Path):
    cards = [
        _card(id="exp_a", aliases=["整理发票"], trace_ref="traces/t1.json", frames=["f1.png"], events_idx=[1, 2]),
    ]
    _, path = _seed(tmp_path, cards)
    out = tmp_path / "anon.json"

    data = export_experiences(path, out, anonymize=True, config=ExperienceConfig(), now=NOW)

    assert data["anonymized"] is True
    payload = json.loads(out.read_text(encoding="utf-8"))
    assert payload["anonymized"] is True
    item = payload["items"][0]
    assert item["aliases"] == []
    assert item["evidence"]["trace_ref"] == ""
    assert item["evidence"]["frames"] == []
    # the live store was not touched
    store = ExperienceStore.from_file(path, config=ExperienceConfig())
    assert store.get("exp_a").aliases == ["整理发票"]


def test_cli_export_json_and_human(tmp_path: Path, capsys):
    runs, _ = _seed(tmp_path, [_card(id="exp_a")])
    out = tmp_path / "out.json"

    code = cli.main(["experience", "export", str(out), "--runs-dir", str(runs), "--json"])
    assert code == 0
    data = _cli_json(capsys)["data"]
    assert data["exported"] is True and data["count"] == 1
    assert out.is_file()

    code = cli.main(["experience", "export", str(out), "--runs-dir", str(runs), "--anonymize", "--color", "never"])
    assert code == 0
    human = capsys.readouterr().out
    assert "已导出" in human
    assert "匿名" in human


# ---------------------------------------------------------------------------
# import
# ---------------------------------------------------------------------------


def _export_file(tmp_path: Path, cards: list[ExperienceCard], name: str = "src.json") -> Path:
    _, src_path = _seed(tmp_path / name.replace(".", "_"), cards)
    out = tmp_path / name
    export_experiences(src_path, out, config=ExperienceConfig(), now=NOW)
    return out


def test_import_adds_cards_from_export(tmp_path: Path):
    export_file = _export_file(tmp_path, [_card(id="exp_a"), _card(id="exp_b", goal="打开{app}", apps=("Chrome",))])
    runs = tmp_path / "target" / "runs"
    target = runs / "desktop" / "experiences" / "experiences.json"

    data = import_experiences(target, export_file, config=ExperienceConfig(), now=NOW)

    assert data["dry_run"] is False
    assert data["changed"] is True
    assert data["counts"]["added"] == 2
    assert data["counts"]["merged"] == 0
    assert data["counts"]["conflicts"] == 0
    store = ExperienceStore.from_file(target, config=ExperienceConfig())
    assert {c.id for c in store.cards} == {"exp_a", "exp_b"}
    audit = _audit(target)
    assert len([e for e in audit if e.get("event") == "experience.recorded"]) == 2
    assert data["backup"] == str(target) + ".bak"


def test_import_dry_run_previews_without_writing(tmp_path: Path):
    export_file = _export_file(tmp_path, [_card(id="exp_a")])
    runs = tmp_path / "target" / "runs"
    target = runs / "desktop" / "experiences" / "experiences.json"

    data = import_experiences(target, export_file, dry_run=True, config=ExperienceConfig(), now=NOW)

    assert data["dry_run"] is True
    assert data["changed"] is False
    assert data["counts"]["added"] == 1
    assert data["items"][0]["action"] == "add"
    assert not target.exists()
    assert _audit(target) == []


def test_import_conflict_requires_merge_and_dry_run_previews_conflict(tmp_path: Path):
    cards = [_card(id="exp_a", confidence=0.55, seen=2, playbook=["旧步骤"])]
    export_file = _export_file(tmp_path, cards)
    runs = tmp_path / "target" / "runs"
    target = runs / "desktop" / "experiences" / "experiences.json"
    ExperienceStore(cards, path=target).save()
    before = target.read_text(encoding="utf-8")

    preview = import_experiences(target, export_file, dry_run=True, config=ExperienceConfig(), now=NOW)
    assert preview["dry_run"] is True
    assert preview["counts"]["conflicts"] == 1
    assert preview["items"][0]["action"] == "conflict"
    assert preview["changed"] is False

    with pytest.raises(MaintenanceError) as excinfo:
        import_experiences(target, export_file, config=ExperienceConfig(), now=NOW)
    exc = excinfo.value
    assert exc.code == "NEEDS_CONFIRM"
    assert exc.exit_code == 3
    assert "--merge" in (exc.hint or "")
    assert target.read_text(encoding="utf-8") == before
    assert not (target.parent / "experiences.json.bak").exists()


def test_import_merge_upserts_by_match_key_and_is_idempotent(tmp_path: Path):
    incoming = [
        _card(
            id="exp_a",
            confidence=0.82,
            seen=5,
            success_after_hint=2,
            last_used_days_ago=1,
            updated_days_ago=1,
            playbook=["新步骤：先列清单", "再逐条确认"],
            aliases=["整理发票"],
            source="llm",
        )
    ]
    export_file = _export_file(tmp_path, incoming)
    existing = [
        _card(
            id="exp_old",
            confidence=0.55,
            seen=2,
            success_after_hint=0,
            last_used_days_ago=20,
            updated_days_ago=20,
            playbook=["旧步骤"],
            source="rule",
        )
    ]
    runs = tmp_path / "target" / "runs"
    target = runs / "desktop" / "experiences" / "experiences.json"
    ExperienceStore(existing, path=target).save()

    preview = import_experiences(target, export_file, merge=True, dry_run=True, config=ExperienceConfig(), now=NOW)
    assert preview["dry_run"] is True
    assert preview["counts"]["merged"] == 1
    assert preview["items"][0]["action"] == "merge"

    data = import_experiences(target, export_file, merge=True, config=ExperienceConfig(), now=NOW)
    assert data["counts"]["merged"] == 1
    assert data["counts"]["added"] == 0
    store = ExperienceStore.from_file(target, config=ExperienceConfig())
    assert len(store.cards) == 1
    merged = store.cards[0]
    assert merged.id == "exp_old"
    assert merged.stats.confidence == pytest.approx(0.82)
    assert merged.stats.seen == 5
    assert merged.stats.success_after_hint == 2
    assert merged.playbook == ["新步骤：先列清单", "再逐条确认"]
    assert merged.aliases == ["整理发票"]
    audit = _audit(target)
    updated = [e for e in audit if e.get("event") == "experience.updated"]
    assert len(updated) == 1 and updated[0]["reason"] == "import_merged"

    # Re-importing the same export is idempotent (no seen/confidence inflation).
    again = import_experiences(target, export_file, merge=True, config=ExperienceConfig(), now=NOW)
    assert again["counts"]["merged"] == 1
    store2 = ExperienceStore.from_file(target, config=ExperienceConfig())
    assert len(store2.cards) == 1
    assert store2.cards[0].stats.seen == 5
    assert store2.cards[0].stats.confidence == pytest.approx(0.82)


def test_import_invalid_file_reports_schema_error(tmp_path: Path):
    runs = tmp_path / "target" / "runs"
    target = runs / "desktop" / "experiences" / "experiences.json"
    bad_json = tmp_path / "bad.json"
    bad_json.write_text("{not json", encoding="utf-8")

    with pytest.raises(MaintenanceError) as excinfo:
        import_experiences(target, bad_json, config=ExperienceConfig(), now=NOW)
    assert excinfo.value.code == "SCHEMA_INVALID"
    assert excinfo.value.exit_code == 2
    assert excinfo.value.path == str(bad_json)

    bad_card = tmp_path / "bad_card.json"
    bad_card.write_text(
        json.dumps(
            {
                "schema": EXPORT_SCHEMA,
                "items": [
                    {
                        "id": "exp_bad",
                        "goal_pattern": "打开{app}",
                        "kind": "success_tip",
                        "playbook": ["x"],
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(MaintenanceError) as excinfo2:
        import_experiences(target, bad_card, config=ExperienceConfig(), now=NOW)
    assert excinfo2.value.code == "SCHEMA_INVALID"
    assert "kind" in (excinfo2.value.field or "")

    missing = tmp_path / "missing.json"
    with pytest.raises(MaintenanceError) as excinfo3:
        import_experiences(target, missing, config=ExperienceConfig(), now=NOW)
    assert excinfo3.value.code == "VALIDATION_ERROR"
    assert excinfo3.value.path == str(missing)


def test_cli_export_import_roundtrip_and_conflict_exit_code(tmp_path: Path, capsys):
    src_runs, _ = _seed(tmp_path / "src", [_card(id="exp_a")])
    dst_runs = tmp_path / "dst" / "runs"
    out = tmp_path / "lib.json"

    code = cli.main(["experience", "export", str(out), "--runs-dir", str(src_runs), "--json"])
    assert code == 0
    _cli_json(capsys)

    code = cli.main(["experience", "import", str(out), "--runs-dir", str(dst_runs), "--dry-run", "--json"])
    assert code == 0
    preview = _cli_json(capsys)["data"]
    assert preview["dry_run"] is True
    assert preview["counts"]["added"] == 1

    code = cli.main(["experience", "import", str(out), "--runs-dir", str(dst_runs), "--json"])
    assert code == 0
    imported = _cli_json(capsys)["data"]
    assert imported["counts"]["added"] == 1

    code = cli.main(["experience", "import", str(out), "--runs-dir", str(dst_runs), "--json"])
    assert code == 3
    err = json.loads(capsys.readouterr().err)["error"]
    assert err["code"] == "NEEDS_CONFIRM"
    assert "--merge" in err["hint"]

    code = cli.main(["experience", "import", str(out), "--runs-dir", str(dst_runs), "--merge", "--color", "never"])
    assert code == 0
    human = capsys.readouterr().out
    assert "已导入" in human
    assert "合并 1" in human


def test_cli_help_lists_new_subcommands(capsys):
    code = cli.main(["experience", "--help"])
    assert code == 0
    out = capsys.readouterr().out
    for name in ("prune", "export", "import"):
        assert name in out
