"""Tests for promotion of experience cards into routine candidate drafts (spec §8 / E12).

Criteria (spec §8):

* ``success_streak >= promote_after_successes`` (default 2) — consecutive successful
  runs whose normalized step summaries agree;
* step consistency ``step_similarity >= promote_consistency`` (default 0.70) between
  consecutive successful runs;
* 24h silence period — a card created less than 24 hours ago is never promoted.

On promotion: ``status`` becomes ``promoted_to_routine``, a ``routine.candidate/v1``
draft (``status: "draft"``, ``verified: false``) is written next to the store under
``candidates/<card_id>.json``, an ``experience.promoted`` audit entry is appended and
the runtime emits an ``experience.promoted`` event.
"""
from __future__ import annotations

import asyncio
import copy
import json
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, AsyncIterator

import pytest

from skydive_agent.actions.executor import normalize_device_target
from skydive_agent.agent.experience_extractor import ExperienceExtractor, RunSegment
from skydive_agent.agent.runtime import SkyDiveRuntime
from skydive_agent.audio.asr import MockASR
from skydive_agent.config import AppConfig, ExperienceConfig
from skydive_agent.context.experience_inject import inject_for_query
from skydive_agent.context.experience_store import (
    ExperienceCard,
    ExperienceEvidence,
    ExperienceScope,
    ExperienceStats,
    ExperienceStore,
)
from skydive_agent.llm.client import LLMCallResult
from skydive_agent.types import ActionCommand, ActionResult, EngineEvent

T0 = datetime(2026, 12, 20, 12, 0, 0)
GOAL = "整理下载目录里的发票"
CANDIDATE_SCHEMA = "routine.candidate/v1"


def _action(verb: str, args: dict | None = None, *, ok: bool = True) -> ActionResult:
    raw_line = f"{verb} " + " ".join(str(v) for v in (args or {}).values())
    return ActionResult(
        command=ActionCommand(verb=verb, args=dict(args or {}), raw=raw_line),
        ok=ok,
        error=None if ok else "boom",
        elapsed_ms=5.0,
        simulated=False,
    )


def _segment(*, goal: str = GOAL, plan: str = "", completed: bool = True, actions: list[ActionResult] | None = None) -> RunSegment:
    return RunSegment(
        goal=goal,
        source="text",
        actions=list(actions if actions is not None else [_action("click", {"x": 10, "y": 20})]),
        task_completed=completed,
        final_status="completed" if completed else "failed",
        plan=plan,
        platform=normalize_device_target("auto"),
        events_idx=(1, 5),
    )


def _extractor(tmp_path: Path, **cfg_kwargs: Any) -> tuple[ExperienceExtractor, ExperienceStore, Path]:
    path = tmp_path / "runs" / "desktop" / "experiences" / "experiences.json"
    store = ExperienceStore([], path=path)
    cfg = ExperienceConfig(**cfg_kwargs)
    return ExperienceExtractor(store, config=cfg), store, path


def _audit(path: Path) -> list[dict[str, Any]]:
    audit_path = path.parent / "experience_events.jsonl"
    if not audit_path.exists():
        return []
    return [json.loads(line) for line in audit_path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _card_file(path: Path, card_id: str) -> Path:
    return path.parent / "candidates" / f"{card_id}.json"


# ---------------------------------------------------------------------------
# extraction-side promotion
# ---------------------------------------------------------------------------


def test_step_consistent_successes_promote_and_write_candidate_draft(tmp_path: Path):
    extractor, store, path = _extractor(tmp_path)

    first = extractor.extract(_segment(), now=T0)
    assert first.recorded is True
    assert first.promoted is False
    card = store.get(first.card_id)
    assert card.stats.success_streak == 1
    assert card.status == "active"

    second = extractor.extract(_segment(), now=T0 + timedelta(hours=25))

    assert second.promoted is True
    assert second.card_id == first.card_id
    assert second.success_streak == 2
    assert second.candidate_path == str(_card_file(path, first.card_id))

    stored = store.get(first.card_id)
    assert stored.status == "promoted_to_routine"
    assert stored.stats.success_streak == 2
    assert stored.stats.seen == 2

    candidate_path = Path(second.candidate_path)
    assert candidate_path.is_file()
    payload = json.loads(candidate_path.read_text(encoding="utf-8"))
    assert payload["schema"] == CANDIDATE_SCHEMA
    assert payload["status"] == "draft"
    assert payload["verified"] is False
    assert payload["source_experience_id"] == first.card_id
    assert payload["goal_pattern"] == card.goal_pattern
    assert payload["steps"] == stored.playbook
    assert payload["confidence"] == pytest.approx(stored.stats.confidence)
    assert payload["success_streak"] == 2
    assert payload["scope"]["platform"] == normalize_device_target("auto")

    audit = _audit(path)
    promoted = [e for e in audit if e.get("event") == "experience.promoted"]
    assert len(promoted) == 1
    assert promoted[0]["id"] == first.card_id
    assert promoted[0]["routine_candidate"] == str(candidate_path)
    assert promoted[0]["actor"] == "extractor"


def test_silence_period_blocks_promotion_within_24_hours(tmp_path: Path):
    extractor, store, path = _extractor(tmp_path)

    first = extractor.extract(_segment(), now=T0)
    early = extractor.extract(_segment(), now=T0 + timedelta(hours=1))

    assert early.promoted is False
    assert store.get(first.card_id).status == "active"
    assert store.get(first.card_id).stats.success_streak == 2
    assert not _card_file(path, first.card_id).exists()
    assert [e for e in _audit(path) if e.get("event") == "experience.promoted"] == []

    late = extractor.extract(_segment(), now=T0 + timedelta(hours=25))
    assert late.promoted is True
    assert store.get(first.card_id).status == "promoted_to_routine"


def test_step_inconsistency_resets_success_streak(tmp_path: Path):
    """Similarity 0.6 merges the card (>= merge threshold) but resets the streak (< 0.70)."""
    extractor, store, _ = _extractor(tmp_path)
    base_actions = [
        _action("click", {"x": 1, "y": 1}),
        _action("type", {"text": "发票"}),
        _action("press", {"key": "enter"}),
        _action("scroll", {"direction": "down"}),
    ]
    plan = "click 发票筛选 再 输入 发票 再 按键 enter 再 滚动 底部"
    first = extractor.extract(_segment(actions=base_actions, plan=plan), now=T0)
    card = store.get(first.card_id)
    assert card.stats.success_streak == 1
    base_steps = list(card.playbook)
    assert len(base_steps) == 4

    # Keep 3 of 4 step summaries and replace the last one → Jaccard = 3/5 = 0.60
    alt_actions = [
        _action("click", {"x": 1, "y": 1}),
        _action("type", {"text": "发票"}),
        _action("press", {"key": "enter"}),
        _action("drag", {}),
    ]
    alt_plan = "click 发票筛选 再 输入 发票 再 按键 enter"
    second = extractor.extract(_segment(actions=alt_actions, plan=alt_plan), now=T0 + timedelta(hours=25))

    assert second.promoted is False
    stored = store.get(first.card_id)
    assert stored.stats.success_streak == 0
    assert stored.status == "active"


def test_inconsistent_new_card_starts_at_one_and_never_carries_old_streak(tmp_path: Path):
    extractor, store, _ = _extractor(tmp_path)
    first = extractor.extract(_segment(), now=T0)
    # A different step sequence (< 0.6 similarity) creates a *new* card with streak 1.
    other_actions = [
        _action("type", {"text": "abc"}),
        _action("press", {"key": "escape"}),
        _action("scroll", {"direction": "up"}),
    ]
    second = extractor.extract(_segment(actions=other_actions), now=T0 + timedelta(hours=25))
    assert second.card_id != first.card_id
    assert store.get(second.card_id).stats.success_streak == 1
    assert store.get(first.card_id).status == "active"


def test_contradiction_feedback_resets_success_streak(tmp_path: Path):
    _, store, path = _extractor(tmp_path)
    stamp = T0.strftime("%Y-%m-%d %H:%M:%S")
    card = ExperienceCard(
        id="exp_streak",
        kind="success_playbook",
        created_at=stamp,
        updated_at=stamp,
        goal_pattern=GOAL,
        scope=ExperienceScope(apps=[], platform="macos"),
        playbook=["点击界面元素"],
        stats=ExperienceStats(
            seen=3,
            success_after_hint=1,
            contradictions=0,
            last_used=stamp,
            last_seen=stamp,
            confidence=0.8,
            success_streak=2,
        ),
        status="active",
        source="rule",
    )
    store._cards.append(card)
    store._reindex()
    store.save()

    updated, result = store.record_feedback("exp_streak", outcome="wrong", now=T0)
    assert updated.stats.success_streak == 0
    assert result.action == "contradiction"

    # success feedback does not corrupt the streak
    updated2, _ = store.record_feedback("exp_streak", outcome="success", now=T0)
    assert updated2.stats.success_streak == 0


def test_promoted_card_is_no_longer_retrieved_or_injected(tmp_path: Path):
    extractor, store, _ = _extractor(tmp_path)
    first = extractor.extract(_segment(), now=T0)
    second = extractor.extract(_segment(), now=T0 + timedelta(hours=25))
    assert second.promoted is True

    hits = store.retrieve(GOAL)
    assert first.card_id not in [h.experience_id for h in hits]
    _, res = inject_for_query(store, GOAL, config=extractor.config)
    assert first.card_id not in [item.card_id for item in res.items]
    assert res.text == ""


# ---------------------------------------------------------------------------
# runtime end-to-end
# ---------------------------------------------------------------------------


class _RuntimeLLM:
    last_usage: dict[str, Any] = {}
    last_ttft_ms: float | None = 2.0

    async def stream_fast_action(self, messages: list[dict[str, Any]]) -> AsyncIterator[str]:
        yield 'click 100 200\ndone "ok"\n'

    async def reflect_low_thinking(self, messages: list[dict[str, Any]]) -> LLMCallResult:
        return LLMCallResult(content='{"task_completed": true, "should_continue": false, "next_action_plan": ""}')

    async def aclose(self) -> None:
        return None


def _seed_promotable_card(path: Path, *, streak: int = 1, created_hours_ago: float = 25.0) -> ExperienceCard:
    created = (datetime.now() - timedelta(hours=created_hours_ago)).strftime("%Y-%m-%d %H:%M:%S")
    card = ExperienceCard(
        id="exp_promote_me",
        kind="success_playbook",
        created_at=created,
        updated_at=created,
        goal_pattern=GOAL,
        aliases=[],
        scope=ExperienceScope(apps=[], platform=normalize_device_target("auto")),
        playbook=["点击界面元素"],
        evidence=ExperienceEvidence(events_idx=[1, 2], frames=[]),
        stats=ExperienceStats(
            seen=1,
            success_after_hint=0,
            contradictions=0,
            last_used=created,
            last_seen=created,
            confidence=0.55,
            success_streak=streak,
        ),
        status="active",
        source="rule",
    )
    ExperienceStore([card], path=path).save()
    return card


def test_runtime_emits_experience_promoted_event(tmp_path: Path):
    cfg = AppConfig()
    cfg.context.runs_dir = str(tmp_path / "runs")
    cfg.context.restore_recent_memory = False
    cfg.agent.dry_run = True
    cfg.agent.auto_capture_screen = False
    cfg.experience.extract = "rules"
    path = tmp_path / "runs" / "desktop" / "experiences" / "experiences.json"
    _seed_promotable_card(path)

    rt = SkyDiveRuntime(cfg, llm=_RuntimeLLM(), asr=MockASR())
    events: list[EngineEvent] = []
    rt.on_event(events.append)

    async def _run() -> None:
        res = await rt.submit_text(GOAL, source="text")
        assert res["status"] == "completed"
        task = rt._experience_extract_task
        assert task is not None
        await task

    asyncio.run(_run())

    promoted = [e for e in events if e.type == "experience.promoted"]
    assert len(promoted) == 1
    data = promoted[0].data
    assert data["id"] == "exp_promote_me"
    assert data["routine_candidate"] == str(path.parent / "candidates" / "exp_promote_me.json")
    assert data["success_streak"] == 2
    assert Path(data["routine_candidate"]).is_file()
    store = ExperienceStore.from_file(path, config=cfg.experience)
    assert store.get("exp_promote_me").status == "promoted_to_routine"
