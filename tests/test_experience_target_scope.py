"""Tests for target-aware scope hints (spec v0.2 §6.1, upstream v0.2.1 per-target app tables).

Upstream v0.2.1 replaced the single ``_INSTANT_APPS`` table with one keyword table per
device target (``_INSTANT_APP_KEYWORDS`` / ``_INSTANT_APPS_BY_TARGET``). Scope hints must
therefore follow the *active* target: "打开记事本" is Notepad on Windows and nothing on
macOS, "打开访达" is Finder on macOS and nothing on Windows.
"""
from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, AsyncIterator

import pytest
from starlette.testclient import TestClient

from skydive_agent.agent.runtime import SkyDiveRuntime
from skydive_agent.api.server import create_app
from skydive_agent.audio.asr import MockASR
from skydive_agent.config import AppConfig
from skydive_agent.context.experience_inject import inject_for_query
from skydive_agent.context.experience_maintenance import list_experience_cards
from skydive_agent.context.experience_store import (
    ExperienceCard,
    ExperienceScope,
    ExperienceStats,
    ExperienceStore,
)
from skydive_agent.llm.client import LLMCallResult

NOTEPAD_ID = "exp_win_notepad"
FINDER_ID = "exp_mac_finder"


def _ts(minutes_ago: int = 30) -> str:
    return (datetime.now() - timedelta(minutes=minutes_ago)).strftime("%Y-%m-%d %H:%M:%S")


def _card(*, id: str, goal: str, apps: list[str], platform: str, aliases: list[str]) -> ExperienceCard:
    stamp = _ts()
    return ExperienceCard(
        id=id,
        kind="success_playbook",
        created_at=stamp,
        updated_at=stamp,
        goal_pattern=goal,
        aliases=aliases,
        scope=ExperienceScope(apps=apps, platform=platform),
        playbook=[f"在 {apps[0]} 里执行该目标" if apps else "按通用流程执行该目标"],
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


def _store(tmp_path: Path) -> ExperienceStore:
    cards = [
        _card(
            id=NOTEPAD_ID,
            goal="打开记事本",
            apps=["Notepad"],
            platform="windows",
            aliases=["打开记事本编辑"],
        ),
        _card(
            id=FINDER_ID,
            goal="打开访达",
            apps=["Finder"],
            platform="macos",
            aliases=["打开访达整理文件"],
        ),
    ]
    return ExperienceStore(cards)


# ---------------------------------------------------------------------------
# Query construction
# ---------------------------------------------------------------------------


def test_build_query_uses_the_target_app_table():
    store = _store(Path("/tmp"))

    # Scope hints are normalized (lower-cased) by the store.
    win = store.build_query("打开记事本", target="windows")
    assert "notepad" in win.app_hints
    assert "finder" not in win.app_hints
    assert win.platform == "windows"

    mac = store.build_query("打开记事本", target="macos")
    assert "notepad" not in mac.app_hints
    assert mac.platform == "macos"

    win_finder = store.build_query("打开访达", target="windows")
    assert "finder" not in win_finder.app_hints

    mac_finder = store.build_query("打开访达", target="macos")
    assert "finder" in mac_finder.app_hints


def test_retrieve_respects_the_target_scope():
    store = _store(Path("/tmp"))

    win_hits = store.retrieve("打开记事本", target="windows")
    assert [h.experience_id for h in win_hits] == [NOTEPAD_ID]

    # The same goal on macOS must not pull a Windows-scoped card in.
    mac_hits = store.retrieve("打开记事本", target="macos")
    assert mac_hits == []

    mac_finder = store.retrieve("打开访达", target="macos")
    assert [h.experience_id for h in mac_finder] == [FINDER_ID]
    assert store.retrieve("打开访达", target="windows") == []


def test_inject_for_query_forwards_the_target():
    store = _store(Path("/tmp"))

    hits, res = inject_for_query(store, "打开记事本", target="windows")
    assert [h.experience_id for h in hits] == [NOTEPAD_ID]
    assert res.injected == 1
    assert "Notepad" in res.text

    _hits, res_mac = inject_for_query(store, "打开记事本", target="macos")
    assert res_mac.injected == 0


# ---------------------------------------------------------------------------
# Maintenance service + Admin API + CLI
# ---------------------------------------------------------------------------


def test_list_experience_cards_filters_by_target_platform(tmp_path: Path):
    store = _store(tmp_path)

    win = list_experience_cards(store, target="windows")
    assert [i["id"] for i in win["items"]] == [NOTEPAD_ID]
    assert win["filters"]["target"] == "windows"

    mac = list_experience_cards(store, target="macos")
    assert [i["id"] for i in mac["items"]] == [FINDER_ID]

    both = list_experience_cards(store)
    assert {i["id"] for i in both["items"]} == {NOTEPAD_ID, FINDER_ID}

    # Platform-agnostic cards stay visible for every target.
    agnostic = _card(id="exp_any", goal="通用流程", apps=[], platform="", aliases=[])
    store.replace_cards([*store.cards, agnostic])
    assert len(list_experience_cards(store, target="windows")["items"]) == 2


def test_admin_api_accepts_target_parameter(tmp_path: Path):
    cfg = AppConfig()
    cfg.context.runs_dir = str(tmp_path / "runs")
    cfg.context.restore_recent_memory = False
    cfg.agent.dry_run = True
    cfg.agent.auto_capture_screen = False
    rt = SkyDiveRuntime(cfg, llm=_StubLLM(), asr=MockASR())

    store_path = tmp_path / "runs" / "desktop" / "experiences" / "experiences.json"
    _store(tmp_path).save(store_path)

    app = create_app(runtime=rt)
    with TestClient(app) as client:
        win = client.get("/v1/experiences", params={"target": "windows"}).json()["data"]
        assert [i["id"] for i in win["items"]] == [NOTEPAD_ID]
        assert win["filters"]["target"] == "windows"

        mac = client.get("/v1/experiences", params={"target": "macos"}).json()["data"]
        assert [i["id"] for i in mac["items"]] == [FINDER_ID]

        search = client.get(
            "/v1/experiences", params={"q": "打开记事本", "target": "windows"}
        ).json()["data"]
        assert [i["id"] for i in search["items"]] == [NOTEPAD_ID]


def test_cli_list_accepts_target_flag(tmp_path: Path, capsys):
    from skydive_agent import cli

    runs = tmp_path / "runs"
    path = runs / "desktop" / "experiences" / "experiences.json"
    _store(tmp_path).save(path)

    code = cli.main(["experience", "list", "--runs-dir", str(runs), "--target", "windows", "--json"])
    assert code == 0
    data = json.loads(capsys.readouterr().out)["data"]
    assert [i["id"] for i in data["items"]] == [NOTEPAD_ID]
    assert data["filters"]["target"] == "windows"

    code = cli.main(["experience", "list", "--runs-dir", str(runs), "--target", "macos", "--json"])
    assert code == 0
    data = json.loads(capsys.readouterr().out)["data"]
    assert [i["id"] for i in data["items"]] == [FINDER_ID]


# ---------------------------------------------------------------------------
# Runtime wiring
# ---------------------------------------------------------------------------


class _StubLLM:
    last_usage: dict[str, Any] = {}
    last_ttft_ms: float | None = 2.0

    async def stream_fast_action(self, messages: list[dict[str, Any]]) -> AsyncIterator[str]:
        yield 'say "ok"\ndone "ok"\n'

    async def reflect_low_thinking(self, messages: list[dict[str, Any]]) -> LLMCallResult:
        return LLMCallResult(
            content='{"task_completed": true, "should_continue": false, "next_action_plan": ""}'
        )

    async def aclose(self) -> None:
        return None


def _runtime_with_target(tmp_path: Path, target: str) -> tuple[SkyDiveRuntime, list[str]]:
    cfg = AppConfig()
    cfg.context.runs_dir = str(tmp_path / "runs")
    cfg.context.restore_recent_memory = False
    cfg.agent.dry_run = True
    cfg.agent.auto_capture_screen = False
    cfg.agent.device_target = target
    rt = SkyDiveRuntime(cfg, llm=_StubLLM(), asr=MockASR())
    return rt, []


def test_runtime_injects_the_target_scoped_card(tmp_path: Path):
    for target, expected in (("windows", NOTEPAD_ID), ("macos", FINDER_ID)):
        root = tmp_path / target
        store_path = root / "runs" / "desktop" / "experiences" / "experiences.json"
        _store(root).save(store_path)
        rt, _ = _runtime_with_target(root, target)

        async def _run() -> dict[str, Any]:
            goal = "打开记事本" if target == "windows" else "打开访达"
            return await rt.submit_text(goal, source="text")

        res = asyncio.run(_run())
        assert res["status"] == "completed"
        assert res["injected_experiences"] == [expected], target
