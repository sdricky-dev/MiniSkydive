"""Tests for `seed_context.experience_hints` helper (spec §7.1 / §12 row 6).

The routines runner (not implemented yet) is expected to call
``build_experience_hints(store, goal, ...)`` when it builds the escalation
``seed_context``: at most 2 relevant ``failure_lesson`` / ``success_playbook`` hints,
redacted, each carrying its card id and confidence, whole list ≤ 600 characters.
"""
from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path

import pytest

from skydive_agent.config import ExperienceConfig
from skydive_agent.context.experience_inject import build_experience_hints
from skydive_agent.context.experience_store import (
    ExperienceCard,
    ExperienceScope,
    ExperienceStats,
    ExperienceStore,
)

NOW = datetime(2026, 12, 20, 12, 0, 0)
GOAL = "打开 B 站搜索咖啡并播放第 2 个视频"


def _stamp(days_ago: float = 1.0) -> str:
    return (NOW - timedelta(days=days_ago)).strftime("%Y-%m-%d %H:%M:%S")


def _card(
    *,
    id: str,
    kind: str = "failure_lesson",
    goal: str = GOAL,
    confidence: float = 0.7,
    seen: int = 3,
    failure_lesson: str = "",
    playbook: list[str] | None = None,
    apps: tuple[str, ...] = ("Google Chrome",),
    domains: tuple[str, ...] = (),
    platform: str = "",
    aliases: list[str] | None = None,
) -> ExperienceCard:
    stamp = _stamp()
    return ExperienceCard(
        id=id,
        kind=kind,  # type: ignore[arg-type]
        created_at=stamp,
        updated_at=stamp,
        goal_pattern=goal,
        aliases=list(aliases or []),
        scope=ExperienceScope(apps=list(apps), domains=list(domains), platform=platform),
        playbook=list(playbook or []),
        failure_lesson=failure_lesson,
        stats=ExperienceStats(
            seen=seen,
            success_after_hint=0,
            contradictions=0,
            last_used=stamp,
            last_seen=stamp,
            confidence=confidence,
        ),
        status="active",
        source="rule",
    )


def _store(cards: list[ExperienceCard]) -> ExperienceStore:
    return ExperienceStore.from_cards(cards)


def test_build_experience_hints_returns_at_most_two_relevant_failure_or_playbook_hints():
    cards = [
        _card(
            id="exp_fail",
            kind="failure_lesson",
            confidence=0.71,
            seen=3,
            failure_lesson="改版后「搜索」输入框移到顶部栏 rel≈[0.35,0.06]；旧锚点会点空",
            apps=("Google Chrome",),
            domains=("bilibili.com",),
        ),
        _card(
            id="exp_play",
            kind="success_playbook",
            confidence=0.82,
            seen=5,
            playbook=["直接 open_url 到站内搜索页，比手动点搜索框更稳", "用 wait_for 文本出现再确认"],
            apps=("Google Chrome",),
            domains=("bilibili.com",),
        ),
        _card(
            id="exp_alias",
            kind="asr_alias",
            confidence=0.9,
            seen=2,
            aliases=["打开B站"],
            playbook=["别名卡片不该出现在 seed hints"],
            apps=("Google Chrome",),
            domains=("bilibili.com",),
        ),
        _card(
            id="exp_third",
            kind="failure_lesson",
            confidence=0.6,
            seen=2,
            failure_lesson="第三条不该出现（最多 2 条）",
            apps=("Google Chrome",),
            domains=("bilibili.com",),
        ),
    ]
    hints = build_experience_hints(
        _store(cards),
        GOAL,
        app_hints=["Google Chrome"],
        config=ExperienceConfig(),
        platform="macos",
        now=NOW,
    )
    assert len(hints) == 2
    joined = "\n".join(hints)
    assert "exp_alias" not in joined and "exp_third" not in joined
    ids = [h for h in ("exp_fail", "exp_play") if any(h in x for x in hints)]
    assert len(ids) == 2
    fail_hint = next(h for h in hints if "exp_fail" in h)
    assert "改版后「搜索」输入框移到顶部栏" in fail_hint
    assert "置信 0.71" in fail_hint
    assert "失败×3" in fail_hint
    play_hint = next(h for h in hints if "exp_play" in h)
    assert "直接 open_url 到站内搜索页" in play_hint
    assert "置信 0.82" in play_hint
    assert "成功×5" in play_hint
    assert sum(len(h) for h in hints) <= 600


def test_build_experience_hints_respects_max_chars_budget():
    long_lesson = "锚点失效后先检查页面结构，再用文本重新定位；" * 30  # ~600 chars each
    cards = [
        _card(id="exp_long", failure_lesson=long_lesson, confidence=0.8, seen=2, apps=()),
        _card(id="exp_long2", failure_lesson=long_lesson, confidence=0.75, seen=2, apps=()),
    ]
    hints = build_experience_hints(
        _store(cards), GOAL, config=ExperienceConfig(), platform="macos", now=NOW, max_chars=300
    )
    assert hints
    assert sum(len(h) for h in hints) <= 300
    assert any("…（已截断）" in h for h in hints)


def test_build_experience_hints_redacts_secrets():
    cards = [
        _card(
            id="exp_secret",
            failure_lesson="登录密码：hunter2 已过期，验证码 123456 需重发",
            confidence=0.8,
            seen=2,
            apps=(),
        )
    ]
    hints = build_experience_hints(_store(cards), GOAL, config=ExperienceConfig(), platform="macos", now=NOW)
    assert len(hints) == 1
    assert "hunter2" not in hints[0]
    assert "123456" not in hints[0]
    assert "***" in hints[0]


def test_build_experience_hints_empty_when_nothing_relevant():
    cards = [_card(id="exp_unrelated", goal="整理下载目录里的发票", failure_lesson="完全无关的教训", apps=())]
    assert build_experience_hints(_store(cards), GOAL, config=ExperienceConfig(), platform="macos", now=NOW) == []
    assert build_experience_hints(_store([]), GOAL, config=ExperienceConfig(), platform="macos", now=NOW) == []


def test_build_experience_hints_skips_retired_and_low_confidence_cards():
    cards = [
        _card(id="exp_retired", failure_lesson="已退役的教训", confidence=0.8, apps=()),
        _card(id="exp_low", failure_lesson="置信太低的教训", confidence=0.30, apps=()),
    ]
    cards[0].status = "retired"
    assert build_experience_hints(_store(cards), GOAL, config=ExperienceConfig(), platform="macos", now=NOW) == []


def test_build_experience_hints_uses_scope_hints_and_frontmost_app():
    cards = [
        _card(id="exp_chrome", failure_lesson="Chrome 相关教训", apps=("Google Chrome",)),
        _card(id="exp_notes", failure_lesson="Notes 相关教训", apps=("Notes",), goal=GOAL),
    ]
    store = _store(cards)
    hints = build_experience_hints(
        store,
        GOAL,
        config=ExperienceConfig(),
        platform="macos",
        frontmost_app="Notes",
        now=NOW,
    )
    joined = "\n".join(hints)
    assert "exp_notes" in joined
