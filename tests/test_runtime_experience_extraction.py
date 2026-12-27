"""Runtime integration tests for the rule-based experience extraction (spec v0.2 §5).

The extractor runs in the background after a task finishes: a successful GUI task
records a `success_playbook` card, a talk-only task records nothing, and the
`experience.recorded` event reports what was written.
"""
from __future__ import annotations

import asyncio
import json
from datetime import datetime
from pathlib import Path
from typing import Any, AsyncIterator

import pytest

from skydive_agent.agent.runtime import SkyDiveRuntime
from skydive_agent.audio.asr import MockASR
from skydive_agent.config import AppConfig
from skydive_agent.context.experience_store import ExperienceStore
from skydive_agent.llm.client import LLMCallResult
from skydive_agent.types import ActionCommand, ActionResult, EngineEvent


class _ScriptLLM:
    last_usage: dict[str, Any] = {}
    last_ttft_ms: float | None = 2.0

    def __init__(self, script: list[str]) -> None:
        self._script = list(script)
        self.calls = 0

    async def stream_fast_action(self, messages: list[dict[str, Any]]) -> AsyncIterator[str]:
        self.calls += 1
        line = self._script.pop(0) if len(self._script) > 1 else self._script[0]
        yield line

    async def reflect_low_thinking(self, messages: list[dict[str, Any]]) -> LLMCallResult:
        return LLMCallResult(
            content='{"task_completed": true, "should_continue": false, "next_action_plan": ""}'
        )

    async def aclose(self) -> None:
        return None


def _runtime(tmp_path: Path, script: list[str]) -> tuple[SkyDiveRuntime, list[EngineEvent]]:
    cfg = AppConfig()
    cfg.context.runs_dir = str(tmp_path / "runs")
    cfg.context.restore_recent_memory = False
    cfg.agent.dry_run = True
    cfg.agent.auto_capture_screen = False
    cfg.experience.extract = "rules"  # these tests cover the rule path; LLM refinement is covered in test_experience_llm_extract.py
    rt = SkyDiveRuntime(cfg, llm=_ScriptLLM(script), asr=MockASR())
    events: list[EngineEvent] = []
    rt.on_event(events.append)
    return rt, events


def _store_path(tmp_path: Path) -> Path:
    return tmp_path / "runs" / "desktop" / "experiences" / "experiences.json"


def test_successful_gui_task_records_experience_card_and_event(tmp_path: Path):
    rt, events = _runtime(tmp_path, ['click 100 200\ndone "ok"\n'])

    async def _run() -> None:
        res = await rt.submit_text("整理访达下载目录里的发票", source="text")
        assert res["status"] == "completed"
        task = rt._experience_extract_task
        assert task is not None
        await task

    asyncio.run(_run())

    path = _store_path(tmp_path)
    assert path.is_file()
    snapshot = json.loads(path.read_text(encoding="utf-8"))
    assert len(snapshot["items"]) == 1
    card = snapshot["items"][0]
    assert card["kind"] == "success_playbook"
    assert card["source"] == "rule"
    assert card["status"] == "active"
    assert card["playbook"] and all("100" not in p and "200" not in p for p in card["playbook"])
    assert card["stats"]["seen"] == 1
    assert card["stats"]["confidence"] == pytest.approx(0.55, abs=0.01)

    recorded = [e for e in events if e.type == "experience.recorded"]
    assert len(recorded) == 1
    assert recorded[0].data["kind"] == "success_playbook"
    assert recorded[0].data["id"] == card["id"]
    assert recorded[0].data["source"] == "rule"
    assert recorded[0].data["llm_calls"] == 0

    audit = [
        json.loads(line)
        for line in (path.parent / "experience_events.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    assert audit[-1]["event"] == "experience.recorded"
    assert audit[-1]["id"] == card["id"]


def test_talk_only_task_records_nothing(tmp_path: Path):
    rt, events = _runtime(tmp_path, ['say "好的，已经整理好了"\ndone "answered"\n'])

    async def _run() -> None:
        res = await rt.submit_text("整理访达下载目录里的发票", source="text")
        assert res["status"] == "completed"
        task = rt._experience_extract_task
        if task is not None:
            await task

    asyncio.run(_run())

    assert not _store_path(tmp_path).exists()
    assert [e for e in events if e.type == "experience.recorded"] == []


class _FailingExecutor:
    """Executor that fails every click (simulates a broken target)."""

    async def execute(self, command: Any, frame: Any) -> ActionResult:
        return ActionResult(
            command=command,
            ok=False,
            error="boom",
            elapsed_ms=1.0,
            simulated=False,
        )


def _seed_failure_lesson(
    tmp_path: Path,
    card_id: str = "exp_seed_lesson",
    failure_code: str | None = None,
) -> Path:
    """Seed one active failure_lesson whose failure code matches the failing executor."""
    from skydive_agent.agent.experience_extractor import derive_failure_code
    from skydive_agent.context.experience_store import (
        ExperienceCard,
        ExperienceOutcome,
        ExperienceScope,
        ExperienceStats,
        ExperienceStore,
    )

    stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    code = failure_code or derive_failure_code(
        ActionResult(
            command=ActionCommand(verb="click", args={"x": 1, "y": 2}, raw="click 1 2"),
            ok=False,
            error="boom",
        )
    )
    card = ExperienceCard(
        id=card_id,
        kind="failure_lesson",
        created_at=stamp,
        updated_at=stamp,
        goal_pattern="整理访达下载目录里的发票",
        aliases=["整理发票"],
        scope=ExperienceScope(apps=[], platform=""),
        outcome=ExperienceOutcome(result="failed", failure_code=code, step=1),
        failure_lesson="点击目标窗口已失效",
        stats=ExperienceStats(
            seen=1,
            success_after_hint=0,
            contradictions=0,
            last_used=stamp,
            last_seen=stamp,
            confidence=0.82,
        ),
        status="active",
        source="rule",
    )
    path = tmp_path / "runs" / "desktop" / "experiences" / "experiences.json"
    ExperienceStore([card], path=path).save()
    return path


def test_feedback_write_back_raises_confidence_after_success(tmp_path: Path):
    from skydive_agent.context.experience_store import ExperienceStore

    path = _seed_failure_lesson(tmp_path)
    rt, events = _runtime(tmp_path, ['click 100 200\ndone "ok"\n'])

    async def _run() -> None:
        res = await rt.submit_text("整理访达下载目录里的发票", source="text")
        assert res["status"] == "completed"
        assert res["injected_experiences"] == ["exp_seed_lesson"]
        task = rt._experience_extract_task
        assert task is not None
        await task

    asyncio.run(_run())

    card = ExperienceStore.from_file(path).get("exp_seed_lesson")
    assert card.stats.success_after_hint == 1
    assert card.stats.confidence == pytest.approx(0.92)
    assert card.stats.contradictions == 0
    assert card.status == "active"

    feedback = [e for e in events if e.type == "experience.feedback"]
    assert len(feedback) == 1
    assert feedback[0].data["id"] == "exp_seed_lesson"
    assert feedback[0].data["outcome"] == "success"
    assert feedback[0].data["delta_confidence"] == pytest.approx(0.10)


def test_same_failure_code_accumulates_contradictions_and_retires(tmp_path: Path):
    from skydive_agent.context.experience_store import ExperienceStore

    path = _seed_failure_lesson(tmp_path)

    async def _run() -> None:
        for _ in range(2):
            rt, _events = _runtime(tmp_path, ['click 100 200\ndone "ok"\n'])
            rt.executor = _FailingExecutor()
            res = await rt.submit_text("整理访达下载目录里的发票", source="text")
            assert res["status"] in ("paused", "max_steps", "completed")
            task = rt._experience_extract_task
            if task is not None:
                await task

    asyncio.run(_run())

    store = ExperienceStore.from_file(path)
    card = store.get("exp_seed_lesson")
    assert card.stats.contradictions == 2
    assert card.status == "retired"
    assert card.stats.confidence == pytest.approx(0.42)
    # A retired card is no longer retrieved (and therefore no longer injected).
    hits = store.retrieve("整理访达下载目录里的发票", app_hints=["Finder"])
    assert "exp_seed_lesson" not in [h.experience_id for h in hits]

    audit = [
        json.loads(line)
        for line in (path.parent / "experience_events.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    feedback_events = [a for a in audit if a["event"] == "experience.feedback"]
    assert len(feedback_events) == 2
    assert all(a["reason"] == "same_failure_code" for a in feedback_events)
    assert feedback_events[-1]["delta_confidence"] == pytest.approx(-0.20)


def test_failed_task_does_not_penalise_unrelated_cards(tmp_path: Path):
    from skydive_agent.context.experience_store import ExperienceStore

    path = _seed_failure_lesson(
        tmp_path, card_id="exp_other_lesson", failure_code="ACTION_TYPE_FAILED:no-such-field"
    )

    async def _run() -> None:
        rt, _events = _runtime(tmp_path, ['click 100 200\ndone "ok"\n'])
        rt.executor = _FailingExecutor()
        res = await rt.submit_text("整理访达下载目录里的发票", source="text")
        task = rt._experience_extract_task
        if task is not None:
            await task

    asyncio.run(_run())

    card = ExperienceStore.from_file(path).get("exp_other_lesson")
    # The seeded lesson carries a different failure code than the run produced.
    assert card.stats.contradictions == 0
    assert card.status == "active"


def test_repeated_task_merges_into_one_card(tmp_path: Path):
    async def _run() -> None:
        for _ in range(2):
            rt, events = _runtime(tmp_path, ['click 100 200\ndone "ok"\n'])
            res = await rt.submit_text("整理访达下载目录里的发票", source="text")
            assert res["status"] == "completed"
            task = rt._experience_extract_task
            if task is not None:
                await task

    asyncio.run(_run())

    snapshot = json.loads(_store_path(tmp_path).read_text(encoding="utf-8"))
    assert len(snapshot["items"]) == 1
    card = snapshot["items"][0]
    assert card["stats"]["seen"] == 2
    # The second run injected the card and succeeded → success_after_hint += 1 (§5.4),
    # so the merge recompute yields 0.55 + 0.10 (success) + 0.03 (seen 2).
    assert card["stats"]["success_after_hint"] == 1
    assert card["stats"]["confidence"] == pytest.approx(0.68, abs=0.01)
