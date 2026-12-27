"""Tests for the frontmost-app weak scope hint (spec §6.1).

The runtime passes the host's frontmost application to the retrieval query so that a
card scoped to that app still matches (weak scope match 0.7) even when the goal text
itself does not mention the app name. Remote device targets never use the host's
frontmost app.
"""
from __future__ import annotations

import asyncio
import copy
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, AsyncIterator

import pytest

from skydive_agent.agent.runtime import SkyDiveRuntime
from skydive_agent.audio.asr import MockASR
from skydive_agent.config import AppConfig
from skydive_agent.context import frontmost_app as frontmost_mod
from skydive_agent.context.experience_store import (
    ExperienceCard,
    ExperienceScope,
    ExperienceStats,
    ExperienceStore,
)
from skydive_agent.llm.client import LLMCallResult

# No app keyword in the goal: only the frontmost_app weak hint can match a Finder card.
GOAL = "整理下载目录里的发票"


def _ts(minutes_ago: int = 30) -> str:
    return (datetime.now() - timedelta(minutes=minutes_ago)).strftime("%Y-%m-%d %H:%M:%S")


def _card(*, id: str = "exp_front", apps: tuple[str, ...] = ("Finder",), goal: str = GOAL) -> ExperienceCard:
    stamp = _ts()
    return ExperienceCard(
        id=id,
        kind="success_playbook",
        created_at=stamp,
        updated_at=stamp,
        goal_pattern=goal,
        aliases=[],
        scope=ExperienceScope(apps=list(apps), platform=""),
        playbook=["先 dry-run 列出映射，再逐条改名"],
        stats=ExperienceStats(
            seen=2,
            success_after_hint=0,
            contradictions=0,
            last_used=stamp,
            last_seen=stamp,
            confidence=0.82,
        ),
        status="active",
        source="human",
    )


class _CaptureLLM:
    last_usage: dict[str, Any] = {}
    last_ttft_ms: float | None = 3.0

    def __init__(self) -> None:
        self.messages: list[list[dict[str, Any]]] = []

    async def stream_fast_action(self, messages: list[dict[str, Any]]) -> AsyncIterator[str]:
        self.messages.append(copy.deepcopy(messages))
        yield 'say "好了"\ndone "answered"\n'

    async def reflect_low_thinking(self, messages: list[dict[str, Any]]) -> LLMCallResult:
        return LLMCallResult(content='{"task_completed": true, "should_continue": false, "next_action_plan": ""}')

    async def aclose(self) -> None:
        return None


def _make_runtime(tmp_path: Path, cards: list[ExperienceCard], *, runs: str) -> SkyDiveRuntime:
    cfg = AppConfig()
    cfg.context.runs_dir = str(tmp_path / runs)
    cfg.context.restore_recent_memory = False
    cfg.agent.dry_run = True
    cfg.agent.auto_capture_screen = False
    return SkyDiveRuntime(
        cfg,
        llm=_CaptureLLM(),
        asr=MockASR(),
        experience_store=ExperienceStore.from_cards(cards),
    )


# ---------------------------------------------------------------------------
# platform helpers
# ---------------------------------------------------------------------------


def test_frontmost_owner_picks_first_layer0_window():
    windows = [
        {"kCGWindowLayer": 25, "kCGWindowOwnerName": "Dock"},
        {"kCGWindowLayer": 0, "kCGWindowOwnerName": "Finder"},
        {"kCGWindowLayer": 0, "kCGWindowOwnerName": "Safari"},
    ]
    assert frontmost_mod._frontmost_owner(windows) == "Finder"
    assert frontmost_mod._frontmost_owner([]) is None
    assert frontmost_mod._frontmost_owner([{"kCGWindowLayer": 1, "kCGWindowOwnerName": "X"}]) is None
    assert frontmost_mod._frontmost_owner([{"kCGWindowLayer": 0, "kCGWindowOwnerName": "  "}]) is None


def test_detect_frontmost_app_skips_non_host_target(monkeypatch: pytest.MonkeyPatch):
    host = frontmost_mod._host_target()
    other = "windows" if host != "windows" else "macos"
    called: list[str] = []
    monkeypatch.setattr(
        frontmost_mod, "_platform_frontmost_app", lambda platform: called.append(platform) or "Finder"
    )
    assert frontmost_mod.detect_frontmost_app(other) is None
    assert called == []
    assert frontmost_mod.detect_frontmost_app() == "Finder"
    assert frontmost_mod.detect_frontmost_app(host) == "Finder"
    assert called == [host, host]


def test_detect_frontmost_app_never_raises(monkeypatch: pytest.MonkeyPatch):
    def boom(_platform: str) -> str | None:
        raise RuntimeError("no window server")

    monkeypatch.setattr(frontmost_mod, "_platform_frontmost_app", boom)
    assert frontmost_mod.detect_frontmost_app() is None


# ---------------------------------------------------------------------------
# runtime integration
# ---------------------------------------------------------------------------


def test_runtime_frontmost_app_enables_weak_scope_match(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    card = _card()

    monkeypatch.setattr(frontmost_mod, "detect_frontmost_app", lambda target=None: None)
    rt_without = _make_runtime(tmp_path, [card], runs="runs_no_front")
    res_without = asyncio.run(rt_without.submit_text(GOAL, source="text"))
    assert res_without["status"] == "completed"
    assert res_without["injected_experiences"] == []

    monkeypatch.setattr(frontmost_mod, "detect_frontmost_app", lambda target=None: "Finder")
    rt_with = _make_runtime(tmp_path, [card], runs="runs_with_front")
    res_with = asyncio.run(rt_with.submit_text(GOAL, source="text"))
    assert res_with["status"] == "completed"
    assert res_with["injected_experiences"] == ["exp_front"]
