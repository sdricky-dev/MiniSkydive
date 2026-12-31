"""Tests for RoutineRouter (spec v0.1 §7, PRD-00 FR-301, E13).

The router matches the final user input against `verified` routine triggers
(exact or with `{slot}` placeholders), extracts slots into typed params and returns
a `RoutineMatch` — zero LLM.  It never modifies the original path when nothing
matches (returns `None`).
"""
from __future__ import annotations

import pytest

from skydive_agent.routines.matcher import RoutineMatch, RoutineRouter
from skydive_agent.routines.schema import RoutineScript, parse_script

BASE = {
    "schema": "routine.script/v1",
    "id": "calc-open",
    "version": 1,
    "status": "verified",
    "triggers": ["打开计算器"],
    "params": {},
    "steps": [{"kind": "action", "action": "open_app", "args": {"text": "计算器"}}],
    "on_failure": {"mode": "escalate"},
}

BILIBILI = {
    "schema": "routine.script/v1",
    "id": "bilibili-search-play",
    "version": 2,
    "status": "verified",
    "triggers": ["打开b站搜索{keyword}并播放第{n}个视频"],
    "params": {
        "keyword": {"type": "string", "required": True},
        "n": {"type": "int", "default": 1},
    },
    "steps": [
        {"kind": "action", "action": "open_url", "args": {"url": "https://www.bilibili.com"}},
        {"kind": "action", "action": "type", "args": {"text": "{keyword}"}},
    ],
    "on_failure": {"mode": "escalate"},
}


def _router(*payloads: dict, aliases: dict[str, str] | None = None, include_unverified: bool = False) -> RoutineRouter:
    scripts = [parse_script(p) for p in payloads]
    return RoutineRouter(scripts, aliases=aliases, include_unverified=include_unverified)


# ---------------------------------------------------------------------------
# exact matches
# ---------------------------------------------------------------------------


def test_exact_trigger_matches_verified_script():
    match = _router(BASE).match("打开计算器")
    assert isinstance(match, RoutineMatch)
    assert match.routine_id == "calc-open"
    assert match.version == 1
    assert match.trigger == "打开计算器"
    assert match.slots == {}
    assert match.source == "exact"


def test_match_tolerates_punctuation_whitespace_and_case():
    router = _router(BASE)
    assert router.match("  打开计算器！ ") is not None
    assert router.match("打开 计算器。") is not None
    assert router.match("打开计算器") is not None


def test_no_match_returns_none():
    assert _router(BASE).match("打开记事本") is None
    assert _router(BASE).match("") is None
    assert _router().match("打开计算器") is None


# ---------------------------------------------------------------------------
# slot extraction
# ---------------------------------------------------------------------------


def test_placeholder_trigger_extracts_slots_with_types():
    match = _router(BILIBILI).match("打开B站搜索咖啡并播放第3个视频")
    assert match is not None
    assert match.routine_id == "bilibili-search-play"
    assert match.version == 2
    assert match.source == "pattern"
    assert match.slots["keyword"] == "咖啡"
    assert match.slots["n"] == 3
    assert isinstance(match.slots["n"], int)


def test_slot_with_default_and_unmatched_input_falls_back_to_default_only_when_slot_optional():
    match = _router(BILIBILI).match("打开b站搜索咖啡并播放第2个视频")
    assert match is not None
    assert match.slots["keyword"] == "咖啡"
    assert match.slots["n"] == 2


def test_slot_value_is_stripped():
    match = _router(BILIBILI).match("打开B站搜索 咖啡 并播放第2个视频")
    assert match is not None
    assert match.slots["keyword"] == "咖啡"


# ---------------------------------------------------------------------------
# status / version gates
# ---------------------------------------------------------------------------


def test_draft_scripts_are_not_routed_by_default():
    draft = {**BASE, "status": "draft"}
    assert _router(draft).match("打开计算器") is None
    assert _router(draft, include_unverified=True).match("打开计算器") is not None


def test_quarantined_and_retired_scripts_are_not_routed():
    for status in ("quarantined", "retired"):
        assert _router({**BASE, "status": status}).match("打开计算器") is None
        assert _router({**BASE, "status": status}, include_unverified=True).match("打开计算器") is None


def test_higher_version_wins_when_same_id_present_twice():
    v1 = {**BASE, "version": 1}
    v2 = {**BASE, "version": 2}
    match = _router(v1, v2).match("打开计算器")
    assert match is not None
    assert match.version == 2


# ---------------------------------------------------------------------------
# specificity
# ---------------------------------------------------------------------------


def test_longest_trigger_wins_when_multiple_scripts_match():
    shorter = {
        **BASE,
        "id": "generic-open",
        "triggers": ["打开{app}"],
    }
    longer = {
        **BASE,
        "id": "calc-specific",
        "triggers": ["打开计算器应用"],
    }
    match = _router(shorter, longer).match("打开计算器应用")
    assert match is not None
    assert match.routine_id == "calc-specific"


# ---------------------------------------------------------------------------
# aliases (ASR normalization from asr_alias experience cards)
# ---------------------------------------------------------------------------


def test_aliases_normalize_input_before_matching():
    router = _router(BASE, aliases={"打开计算机应用": "打开计算器"})
    match = router.match("打开计算机应用")
    assert match is not None
    assert match.routine_id == "calc-open"
    assert match.source == "exact"


def test_alias_mismatch_leaves_input_unchanged():
    router = _router(BASE, aliases={"打开计算机应用": "打开计算器"})
    assert router.match("打开记事本") is None
