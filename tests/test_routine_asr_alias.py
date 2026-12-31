"""FR-604: active `asr_alias` experience cards feed RoutineRouter aliases."""
from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any, AsyncIterator

from skydive_agent.agent.runtime import SkyDiveRuntime
from skydive_agent.audio.asr import MockASR
from skydive_agent.config import AppConfig
from skydive_agent.context.experience_store import (
    ExperienceCard,
    ExperienceScope,
    ExperienceStats,
    ExperienceStore,
)
from skydive_agent.llm.client import LLMCallResult
from skydive_agent.routines.schema import parse_script

GOAL = "打开计算器"


class _QuietLLM:
    last_usage: dict[str, Any] = {}
    last_ttft_ms: float | None = 1.0

    async def stream_fast_action(self, messages: list[dict[str, Any]]) -> AsyncIterator[str]:
        yield 'say "好了"\ndone "answered"\n'

    async def reflect_low_thinking(self, messages: list[dict[str, Any]]) -> LLMCallResult:
        return LLMCallResult(content='{"task_completed": true, "should_continue": false, "next_action_plan": ""}')

    async def aclose(self) -> None:
        return None


def _card(*, card_id: str, goal_pattern: str, aliases: list[str], status: str = "active") -> ExperienceCard:
    stamp = "2026-12-22 10:00:00"
    return ExperienceCard(
        id=card_id,
        kind="asr_alias",
        created_at=stamp,
        updated_at=stamp,
        goal_pattern=goal_pattern,
        aliases=aliases,
        scope=ExperienceScope(apps=["Calculator"]),
        playbook=[],
        failure_lesson="",
        do_not=[],
        stats=ExperienceStats(seen=2, success_after_hint=0, contradictions=0, last_used=stamp, last_seen=stamp, confidence=0.8),
        status=status,  # type: ignore[arg-type]
        source="human",
    )


def _script() -> Any:
    return parse_script(
        {
            "schema": "routine.script/v1",
            "id": "calc-open",
            "version": 1,
            "status": "verified",
            "triggers": [GOAL],
            "params": {},
            "steps": [{"kind": "action", "action": "open_app", "args": {"text": "计算器"}}],
            "on_failure": {"mode": "escalate"},
        }
    )


def _runtime(tmp_path: Path, cards: list[ExperienceCard]) -> SkyDiveRuntime:
    cfg = AppConfig()
    cfg.context.runs_dir = str(tmp_path / "runs")
    cfg.context.restore_recent_memory = False
    cfg.agent.dry_run = True
    cfg.agent.auto_capture_screen = False
    store = ExperienceStore(cards)
    return SkyDiveRuntime(cfg, llm=_QuietLLM(), asr=MockASR(), routine_scripts=[_script()], experience_store=store)


def test_asr_alias_routes_misheard_input_to_verified_routine(tmp_path: Path):
    store_cards = [
        _card(card_id="exp_alias_1", goal_pattern=GOAL, aliases=["打开计算机应用", "打开计算机"]),
        _card(card_id="exp_alias_retired", goal_pattern=GOAL, aliases=["打开计算"], status="retired"),
    ]
    rt = _runtime(tmp_path, store_cards)
    assert rt._routine_aliases() == {"打开计算机应用": GOAL, "打开计算机": GOAL}
    router = rt._get_routine_router()
    assert router is not None
    match = router.match("打开计算机应用")
    assert match is not None and match.routine_id == "calc-open"
    match2 = rt._match_routine("打开计算机")
    assert match2 is not None and match2.routine_id == "calc-open"
    # retired alias is not applied
    assert router.match("打开计算") is None


def test_asr_alias_with_placeholder_goal_is_ignored(tmp_path: Path):
    rt = _runtime(tmp_path, [_card(card_id="exp_alias_ph", goal_pattern="打开{app}", aliases=["打开某应用"])])
    assert rt._routine_aliases() == {}
    assert rt._get_routine_router().match("打开某应用") is None
