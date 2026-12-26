"""Tests for the experience feedback write-back (spec v0.2 §5.4 / §8, E10).

* success → ``success_after_hint += 1`` and confidence rises;
* same failure code + step → ``contradictions += 1``, confidence falls, and two
  contradictions retire the card (retired cards are no longer retrieved);
* unrelated failures only refresh ``last_used``;
* the write-back is idempotent per run (a retried run must not double count).
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from skydive_agent.config import ExperienceConfig
from skydive_agent.context.experience_maintenance import MaintenanceError, write_back_feedback
from skydive_agent.context.experience_store import (
    ExperienceCard,
    ExperienceOutcome,
    ExperienceScope,
    ExperienceStats,
    ExperienceStore,
)
from skydive_agent.types import ActionCommand, ActionResult


def _ts(minutes_ago: int = 30) -> str:
    return (datetime.now() - timedelta(minutes=minutes_ago)).strftime("%Y-%m-%d %H:%M:%S")


def _card(
    *,
    id: str,
    kind: str = "failure_lesson",
    confidence: float = 0.82,
    seen: int = 1,
    success_after_hint: int = 0,
    contradictions: int = 0,
    failure_code: str | None = "ACTION_CLICK_FAILED:boom",
    step: int | None = 1,
    status: str = "active",
) -> ExperienceCard:
    stamp = _ts()
    return ExperienceCard(
        id=id,
        kind=kind,  # type: ignore[arg-type]
        created_at=stamp,
        updated_at=stamp,
        goal_pattern="整理访达下载目录里的发票",
        aliases=["整理发票"],
        scope=ExperienceScope(apps=["Finder"], platform="macos"),
        outcome=ExperienceOutcome(result="failed", failure_code=failure_code, step=step),
        playbook=[] if kind == "failure_lesson" else ["先 dry-run 再批量改名"],
        failure_lesson="点击目标窗口已失效" if kind == "failure_lesson" else "",
        stats=ExperienceStats(
            seen=seen,
            success_after_hint=success_after_hint,
            contradictions=contradictions,
            last_used=stamp,
            last_seen=stamp,
            confidence=confidence,
        ),
        status=status,  # type: ignore[arg-type]
        source="rule",
    )


def _store(tmp_path: Path, cards: list[ExperienceCard]) -> tuple[Path, ExperienceStore]:
    path = tmp_path / "runs" / "desktop" / "experiences" / "experiences.json"
    store = ExperienceStore(cards, path=path)
    store.save()
    return path, store


def _failed_action(verb: str = "click", error: str = "boom") -> ActionResult:
    return ActionResult(
        command=ActionCommand(verb=verb, args={"x": 1, "y": 2}, raw=f"{verb} 1 2"),
        ok=False,
        error=error,
        elapsed_ms=5.0,
        simulated=False,
    )


# ---------------------------------------------------------------------------
# Store level
# ---------------------------------------------------------------------------


def test_record_feedback_success_raises_confidence(tmp_path: Path):
    path, store = _store(tmp_path, [_card(id="exp_s1")])
    card, result = store.record_feedback(
        "exp_s1",
        outcome="success",
        now=datetime.now(),
    )
    assert result.action == "success"
    assert result.delta_confidence == pytest.approx(0.10)
    assert card.stats.success_after_hint == 1
    assert card.stats.confidence == pytest.approx(0.92)  # 0.82 + 0.10, clamped
    assert card.status == "active"
    assert card.stats.last_used != _ts(30)
    assert store.get("exp_s1") is not None


def test_record_feedback_contradiction_accumulates_and_retires_after_two(tmp_path: Path):
    path, store = _store(tmp_path, [_card(id="exp_c1")])

    card, result = store.record_feedback(
        "exp_c1",
        outcome="failed",
        failure_code="ACTION_CLICK_FAILED:boom",
        step=1,
        now=datetime.now(),
    )
    assert result.action == "contradiction"
    assert result.delta_confidence == pytest.approx(-0.20)
    assert card.stats.contradictions == 1
    assert card.stats.confidence == pytest.approx(0.62)
    assert card.status == "active"

    card2, result2 = store.record_feedback(
        "exp_c1",
        outcome="failed",
        failure_code="ACTION_CLICK_FAILED:boom",
        step=1,
        now=datetime.now(),
    )
    assert result2.action == "retired"
    assert result2.delta_confidence == pytest.approx(-0.20)
    assert card2.stats.contradictions == 2
    assert card2.stats.confidence == pytest.approx(0.42)
    assert card2.status == "retired"


def test_record_feedback_unrelated_failure_only_refreshes_last_used(tmp_path: Path):
    path, store = _store(tmp_path, [_card(id="exp_u1")])
    before = store.get("exp_u1").stats.last_used
    card, result = store.record_feedback(
        "exp_u1",
        outcome="failed",
        failure_code="ACTION_TYPE_FAILED:no-such-field",
        step=2,
        now=datetime.now(),
    )
    assert result.action == "unrelated"
    assert result.delta_confidence is None
    assert card.stats.contradictions == 0
    assert card.stats.confidence == pytest.approx(0.82)
    assert card.status == "active"
    assert card.stats.last_used >= before


def test_record_feedback_matches_step_only_when_card_defines_it(tmp_path: Path):
    path, store = _store(tmp_path, [_card(id="exp_nostep", step=None)])
    card, result = store.record_feedback(
        "exp_nostep",
        outcome="failed",
        failure_code="ACTION_CLICK_FAILED:boom",
        step=7,
        now=datetime.now(),
    )
    assert result.action == "contradiction"
    assert card.stats.contradictions == 1


def test_record_feedback_unknown_card_raises(tmp_path: Path):
    path, store = _store(tmp_path, [_card(id="exp_s1")])
    with pytest.raises(MaintenanceError) as exc:
        store.record_feedback("exp_missing", outcome="success", now=datetime.now())
    assert exc.value.code == "NOT_FOUND" and exc.value.exit_code == 1
    assert exc.value.field == "id"


# ---------------------------------------------------------------------------
# Service level: persistence, audit, idempotency, dry-run
# ---------------------------------------------------------------------------


def test_write_back_feedback_persists_and_writes_audit(tmp_path: Path):
    path, _ = _store(tmp_path, [_card(id="exp_s1"), _card(id="exp_c1")])
    results = write_back_feedback(
        path,
        ["exp_s1", "exp_c1"],
        outcome="failed",
        failure_code="ACTION_CLICK_FAILED:boom",
        step=1,
        config=ExperienceConfig(),
        actor="runtime",
        run_id="run_20261226T120000_abc123",
    )
    assert len(results) == 2
    by_id = {r.card.id: r for r in results}
    assert by_id["exp_s1"].action == "contradiction"
    assert by_id["exp_c1"].action == "contradiction"

    reloaded = ExperienceStore.from_file(path)
    assert reloaded.get("exp_s1").stats.contradictions == 1
    assert reloaded.get("exp_c1").stats.contradictions == 1

    audit = [
        json.loads(line)
        for line in (path.parent / "experience_events.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    feedback_events = [a for a in audit if a["event"] == "experience.feedback"]
    assert len(feedback_events) == 2
    assert {a["id"] for a in feedback_events} == {"exp_s1", "exp_c1"}
    entry = next(a for a in feedback_events if a["id"] == "exp_s1")
    assert entry["outcome"] == "failed"
    assert entry["delta_confidence"] == pytest.approx(-0.20)
    assert entry["reason"] == "same_failure_code"
    assert entry["actor"] == "runtime"
    assert entry["run_id"] == "run_20261226T120000_abc123"


def test_write_back_feedback_is_idempotent_per_run(tmp_path: Path):
    path, _ = _store(tmp_path, [_card(id="exp_s1")])
    run_id = "run_20261226T120000_dup000"
    first = write_back_feedback(
        path,
        ["exp_s1"],
        outcome="success",
        config=ExperienceConfig(),
        run_id=run_id,
    )
    assert first[0].action == "success"
    second = write_back_feedback(
        path,
        ["exp_s1"],
        outcome="success",
        config=ExperienceConfig(),
        run_id=run_id,
    )
    assert second[0].action == "skipped"
    assert second[0].reason == "already_applied"
    reloaded = ExperienceStore.from_file(path)
    assert reloaded.get("exp_s1").stats.success_after_hint == 1
    audit = [
        json.loads(line)
        for line in (path.parent / "experience_events.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    assert len([a for a in audit if a["event"] == "experience.feedback"]) == 1


def test_write_back_feedback_dry_run_writes_nothing(tmp_path: Path):
    path, _ = _store(tmp_path, [_card(id="exp_s1")])
    raw_before = path.read_text(encoding="utf-8")
    results = write_back_feedback(
        path,
        ["exp_s1"],
        outcome="success",
        config=ExperienceConfig(),
        dry_run=True,
    )
    assert results[0].action == "success"
    assert path.read_text(encoding="utf-8") == raw_before
    assert not (path.parent / "experience_events.jsonl").exists()


def test_retired_cards_are_not_retrieved_or_injected(tmp_path: Path):
    path, store = _store(tmp_path, [_card(id="exp_c1")])
    store.record_feedback(
        "exp_c1",
        outcome="failed",
        failure_code="ACTION_CLICK_FAILED:boom",
        step=1,
        now=datetime.now(),
    )
    store.record_feedback(
        "exp_c1",
        outcome="failed",
        failure_code="ACTION_CLICK_FAILED:boom",
        step=1,
        now=datetime.now(),
    )
    store.save()
    reloaded = ExperienceStore.from_file(path)
    assert reloaded.get("exp_c1").status == "retired"
    hits = reloaded.retrieve("整理访达下载目录里的发票", app_hints=["Finder"])
    assert hits == []
