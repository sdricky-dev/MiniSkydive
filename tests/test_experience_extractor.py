"""Tests for the rule-based experience extractor and store merge/upsert (spec v0.2 §5/§8).

Covers admission filters (§5.2), rule extraction (§5.3), confidence recompute (§5.4)
and merge/dedupe (§5.3 "合并去重", E11).
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from skydive_agent.agent.experience_extractor import (
    ExperienceExtractor,
    RunSegment,
    normalize_goal_pattern,
    summarize_actions,
)
from skydive_agent.config import ExperienceConfig
from skydive_agent.context.experience_store import (
    ExperienceCard,
    ExperienceStore,
    recompute_confidence,
)
from skydive_agent.types import ActionCommand, ActionResult


def _action(verb: str, args: dict | None = None, *, ok: bool = True, raw: str = "") -> ActionResult:
    raw_line = raw or f"{verb} " + " ".join(str(v) for v in (args or {}).values())
    return ActionResult(
        command=ActionCommand(verb=verb, args=dict(args or {}), raw=raw_line),
        ok=ok,
        error=None if ok else "boom",
        elapsed_ms=12.0,
        simulated=False,
    )


def _segment(**kw) -> RunSegment:
    base = dict(
        goal="整理访达下载目录里的发票",
        source="text",
        actions=[
            _action("open_app", {"text": "Finder"}, raw='open_app "Finder"'),
            _action("click", {"x": 320, "y": 240}, raw="click 320 240"),
        ],
        task_completed=True,
        final_status="completed",
        plan="click 下载文件夹 then 重命名发票",
        platform="macos",
        app_hints=("Finder",),
        events_idx=(10, 42),
        frames=("frames/seq_0001_initial.jpg",),
    )
    base.update(kw)
    return RunSegment(**base)


def _extractor(tmp_path: Path, cards: list[ExperienceCard] | None = None, **cfg_kwargs) -> ExperienceExtractor:
    path = tmp_path / "runs" / "desktop" / "experiences" / "experiences.json"
    store = ExperienceStore(cards or [], path=path)
    cfg = ExperienceConfig(**cfg_kwargs)
    return ExperienceExtractor(store, config=cfg)


# ---------------------------------------------------------------------------
# Goal pattern normalization + action summaries (§5.3)
# ---------------------------------------------------------------------------


def test_normalize_goal_pattern_parameterizes_numbers_urls_and_quotes():
    assert normalize_goal_pattern("打开计算器") == "打开计算器"
    assert normalize_goal_pattern("整理 3 个 发票 文件") == "整理 {n} 个 发票 文件"
    assert normalize_goal_pattern("打开 https://example.com/a/b 页面") == "打开 {url} 页面"
    assert normalize_goal_pattern('搜索 "咖啡"') == "搜索 {keyword}"
    assert normalize_goal_pattern("在访达里重命名 invoice.pdf") == "在访达里重命名 {file}"
    # Whitespace / punctuation only collapses; the goal stays readable.
    assert normalize_goal_pattern("  整理   下载目录  ") == "整理 下载目录"


def test_action_summaries_never_leak_raw_pixel_coordinates():
    actions = [
        _action("open_app", {"text": "Finder"}, raw='open_app "Finder"'),
        _action("click", {"x": 320, "y": 240}, raw="click 320 240"),
        _action("type", {"text": "发票"}, raw="type 发票"),
    ]
    summaries = summarize_actions(actions, plan="click 下载文件夹 at X=1055, Y=627")
    joined = " | ".join(summaries)
    assert "320" not in joined and "240" not in joined
    assert "1055" not in joined and "627" not in joined
    assert any("Finder" in s for s in summaries)
    assert any("发票" in s for s in summaries)
    # The plan anchor is preferred over raw coordinates.
    assert any("下载文件夹" in s for s in summaries)


def test_action_summaries_redact_secret_slots():
    actions = [_action("type", {"text": "hunter2", "secret": True}, raw="type hunter2")]
    summaries = summarize_actions(actions, plan="")
    joined = " ".join(summaries)
    assert "hunter2" not in joined
    assert "***" in joined


# ---------------------------------------------------------------------------
# Admission filters (§5.2)
# ---------------------------------------------------------------------------


def test_extract_skips_noise_only_task(tmp_path: Path):
    ex = _extractor(tmp_path)
    segment = _segment(
        actions=[_action("say", {"text": "好了"}, raw='say "好了"'), _action("noop", {}, raw="noop")],
        task_completed=True,
        plan="",
    )
    result = ex.extract(segment)
    assert result.status == "skipped"
    assert result.reason == "no_real_action"
    assert ex.store.cards == []


def test_extract_skips_cancelled_and_voice_partial_and_watch(tmp_path: Path):
    ex = _extractor(tmp_path)
    assert ex.extract(_segment(final_status="stopped")).reason == "cancelled"
    assert ex.extract(_segment(source="voice_partial")).reason == "partial_speech"
    assert ex.extract(_segment(source="screen_watch")).reason == "proactive_watch"
    assert ex.store.cards == []


def test_extract_skips_excluded_apps(tmp_path: Path):
    ex = _extractor(tmp_path, exclude_apps=["1Password"])
    segment = _segment(actions=[_action("open_app", {"text": "1Password"}, raw='open_app "1Password"')])
    result = ex.extract(segment)
    assert result.status == "skipped"
    assert result.reason == "excluded_app"
    assert ex.store.cards == []


# ---------------------------------------------------------------------------
# Rule extraction (§5.3) — E3 / E4 / E5
# ---------------------------------------------------------------------------


def test_extract_records_success_playbook(tmp_path: Path):
    ex = _extractor(tmp_path)
    result = ex.extract(_segment())

    assert result.status == "recorded"
    assert result.kind == "success_playbook"
    card = ex.store.get(result.card_id)
    assert card is not None
    assert card.kind == "success_playbook"
    assert card.status == "active"
    assert card.source == "rule"
    assert card.playbook and all(len(p) <= 160 for p in card.playbook)
    assert card.scope.apps == ["Finder"]
    assert card.scope.platform == "macos"
    assert card.stats.seen == 1
    assert card.stats.confidence == pytest.approx(0.55, abs=0.01)
    assert card.evidence.events_idx == [10, 42]
    assert card.evidence.frames == ["frames/seq_0001_initial.jpg"]
    assert card.outcome.result == "success"

    # The snapshot on disk contains the card and the audit trail records it.
    snapshot = json.loads((tmp_path / "runs" / "desktop" / "experiences" / "experiences.json").read_text("utf-8"))
    assert [item["id"] for item in snapshot["items"]] == [card.id]
    audit = [
        json.loads(line)
        for line in (tmp_path / "runs" / "desktop" / "experiences" / "experience_events.jsonl")
        .read_text("utf-8")
        .splitlines()
    ]
    assert audit[-1]["event"] == "experience.recorded"
    assert audit[-1]["id"] == card.id


def test_extract_records_failure_lesson_with_failure_code(tmp_path: Path):
    ex = _extractor(tmp_path)
    segment = _segment(
        actions=[_action("open_app", {"text": "Finder"}, raw='open_app "Finder"'), _action("click", {"x": 1, "y": 2}, ok=False, raw="click 1 2")],
        task_completed=False,
        final_status="max_steps",
        failure_code="ASSERT_TIMEOUT",
        plan="click 下载文件夹",
    )
    result = ex.extract(segment)
    assert result.status == "recorded"
    assert result.kind == "failure_lesson"
    card = ex.store.get(result.card_id)
    assert card is not None
    assert card.kind == "failure_lesson"
    assert card.outcome.result == "failed"
    assert card.outcome.failure_code == "ASSERT_TIMEOUT"
    assert card.failure_lesson.strip()
    assert card.playbook == []


def test_partial_task_records_only_a_failure_lesson(tmp_path: Path):
    ex = _extractor(tmp_path)
    segment = _segment(
        actions=[
            _action("open_app", {"text": "Finder"}, raw='open_app "Finder"'),
            _action("click", {"x": 5, "y": 6}, ok=False, raw="click 5 6"),
        ],
        task_completed=True,
        failure_code="ASSERT_TIMEOUT",
    )
    result = ex.extract(segment)
    assert result.kind == "failure_lesson"
    card = ex.store.get(result.card_id)
    assert card.outcome.result == "partial"
    assert card.playbook == []


def test_extracted_card_contains_no_pixel_coordinates(tmp_path: Path):
    ex = _extractor(tmp_path)
    ex.extract(_segment(actions=[_action("click", {"x": 320, "y": 240}, raw="click 320 240")]))
    card = ex.store.cards[0]
    blob = json.dumps(card.model_dump(mode="json"), ensure_ascii=False)
    assert '"x": 320' not in blob and '"y": 240' not in blob
    assert "320" not in " ".join(card.playbook)


# ---------------------------------------------------------------------------
# Merge / dedupe (§5.3, E11) + confidence (§5.4)
# ---------------------------------------------------------------------------


def test_recompute_confidence_follows_spec_formula():
    now = datetime(2026, 12, 22, 12, 0, 0)
    recent = now.strftime("%Y-%m-%d %H:%M:%S")
    old = (now - timedelta(days=60)).strftime("%Y-%m-%d %H:%M:%S")
    # 0.55 + 0.10*1 (success_after_hint) + 0.03*min(seen-1,4)
    assert recompute_confidence(seen=2, success_after_hint=1, contradictions=0, last_used=recent, now=now) == pytest.approx(
        0.68
    )
    # Contradictions subtract 0.20 each.
    assert recompute_confidence(seen=2, success_after_hint=1, contradictions=1, last_used=recent, now=now) == pytest.approx(
        0.48
    )
    # Long-unused cards decay 0.05 per 30-day month (floor(60/30) = 2);
    # seen=2 still adds the +0.03 repeat term.
    assert recompute_confidence(seen=2, success_after_hint=0, contradictions=0, last_used=old, now=now) == pytest.approx(
        0.55 + 0.03 - 0.10
    )
    # Clamped to [0.05, 0.92].
    assert recompute_confidence(seen=99, success_after_hint=99, contradictions=0, last_used=recent, now=now) == 0.92
    assert recompute_confidence(seen=1, success_after_hint=0, contradictions=99, last_used=recent, now=now) == 0.05


def test_extract_merges_same_goal_and_steps(tmp_path: Path):
    ex = _extractor(tmp_path)
    first = ex.extract(_segment())
    second = ex.extract(_segment())

    assert second.status == "merged"
    assert second.card_id == first.card_id
    assert len(ex.store.cards) == 1
    card = ex.store.get(first.card_id)
    assert card.stats.seen == 2
    assert card.updated_at != ""
    audit = [
        json.loads(line)
        for line in (tmp_path / "runs" / "desktop" / "experiences" / "experience_events.jsonl")
        .read_text("utf-8")
        .splitlines()
    ]
    assert audit[-1]["event"] == "experience.updated"
    assert audit[-1]["reason"] == "merged_same_steps"


def test_extract_keeps_distinct_steps_side_by_side(tmp_path: Path):
    ex = _extractor(tmp_path)
    first = ex.extract(_segment(plan="click 下载文件夹"))
    second = ex.extract(_segment(plan="click 桌面图标 then 双击 发票文件"))

    assert second.status == "recorded"
    assert second.card_id != first.card_id
    assert len(ex.store.cards) == 2
    # The contradiction counter belongs to the feedback write-back (§5.4), so recording a
    # different step for the same goal must not penalize the older card.
    old = ex.store.get(first.card_id)
    assert old.stats.contradictions == 0
    assert old.stats.confidence == pytest.approx(0.55, abs=0.01)


def test_merged_card_recomputes_confidence_from_stats(tmp_path: Path):
    ex = _extractor(tmp_path)
    ex.extract(_segment())
    card_id = ex.store.cards[0].id
    # A manually corrected confidence must be replaced by the formula on merge.
    card = ex.store.get(card_id)
    card.stats.confidence = 0.99
    ex.store.replace_card(card)
    result = ex.extract(_segment())
    assert result.status == "merged"
    merged = ex.store.get(card_id)
    assert merged.stats.confidence == pytest.approx(0.58, abs=0.01)
