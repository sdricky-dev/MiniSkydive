"""Runtime integration tests for the rule-based experience extraction (spec v0.2 §5).

The extractor runs in the background after a task finishes: a successful GUI task
records a `success_playbook` card, a talk-only task records nothing, and the
`experience.recorded` event reports what was written.
"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any, AsyncIterator

import pytest

from skydive_agent.agent.runtime import SkyDiveRuntime
from skydive_agent.audio.asr import MockASR
from skydive_agent.config import AppConfig
from skydive_agent.context.experience_store import ExperienceStore
from skydive_agent.llm.client import LLMCallResult
from skydive_agent.types import EngineEvent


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
    assert card["stats"]["confidence"] == pytest.approx(0.58, abs=0.01)
