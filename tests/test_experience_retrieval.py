"""Unit tests for experience schema, zero-LLM retrieval and store loading (spec v0.2 §4/§6)."""
from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

import pytest
from pydantic import ValidationError

from skydive_agent.config import AppConfig, ExperienceConfig, load_config
from skydive_agent.context.experience_store import (
    ExperienceCard,
    ExperienceEvidence,
    ExperienceOutcome,
    ExperienceScope,
    ExperienceStats,
    ExperienceStore,
)
from skydive_agent.context.experience_inject import build_inject_block

NOW = datetime(2026, 12, 22, 18, 0, 0)
RECENT = "2026-12-22 17:30:00"


def _card(
    *,
    id: str,
    kind: str,
    goal: str,
    confidence: float = 0.8,
    seen: int = 1,
    playbook: list[str] | None = None,
    failure_lesson: str = "",
    do_not: list[str] | None = None,
    aliases: list[str] | None = None,
    apps: tuple[str, ...] = (),
    bundle_ids: tuple[str, ...] = (),
    domains: tuple[str, ...] = (),
    platform: str = "",
    status: str = "active",
    last_used: str = RECENT,
    updated_at: str = RECENT,
) -> ExperienceCard:
    return ExperienceCard(
        id=id,
        kind=kind,  # type: ignore[arg-type]
        created_at=RECENT,
        updated_at=updated_at,
        goal_pattern=goal,
        aliases=list(aliases or []),
        scope=ExperienceScope(
            apps=list(apps),
            bundle_ids=list(bundle_ids),
            domains=list(domains),
            platform=platform,
        ),
        playbook=list(playbook or []),
        failure_lesson=failure_lesson,
        do_not=list(do_not or []),
        stats=ExperienceStats(
            seen=seen,
            success_after_hint=0,
            contradictions=0,
            last_used=last_used,
            last_seen=last_used,
            confidence=confidence,
        ),
        status=status,  # type: ignore[arg-type]
        source="human",
    )


def _snapshot(cards: list[ExperienceCard]) -> dict:
    return {
        "schema": "routine.experience.store/v1",
        "updated_at": "2026-12-22 18:00:00",
        "items": [card.model_dump(by_alias=True) for card in cards],
    }


# ---------------------------------------------------------------------------
# Schema
# ---------------------------------------------------------------------------


def test_card_schema_accepts_spec_fields_and_rejects_unknown_kind():
    raw = {
        "schema": "routine.experience/v1",
        "id": "exp_20261221T212046_7c1a9f",
        "kind": "success_playbook",
        "created_at": "2026-12-21 21:20:46",
        "updated_at": "2026-12-22 14:05:00",
        "goal_pattern": "打开{app}",
        "aliases": ["打开应用{app}", "启动{app}"],
        "scope": {"apps": ["Calculator"], "bundle_ids": ["com.apple.calculator"], "domains": [], "platform": "macos"},
        "preconditions": "无",
        "outcome": {"result": "success"},
        "playbook": ["直接 open_app"],
        "do_not": ["不要用 cmd+space"],
        "evidence": {"trace_ref": "runs/desktop/events.jsonl", "events_idx": [980, 1012], "frames": ["frames/a.jpg"]},
        "stats": {
            "seen": 5,
            "success_after_hint": 3,
            "contradictions": 0,
            "last_used": "2026-12-22 14:05:00",
            "last_seen": "2026-12-22 14:05:00",
            "confidence": 0.82,
        },
        "status": "active",
        "source": "llm",
        "redaction": {"applied": True, "fields": []},
    }
    card = ExperienceCard.model_validate(raw)
    assert card.schema_ == "routine.experience/v1"
    assert card.model_dump(by_alias=True)["schema"] == "routine.experience/v1"
    assert isinstance(card.scope, ExperienceScope)
    assert isinstance(card.outcome, ExperienceOutcome)
    assert isinstance(card.evidence, ExperienceEvidence)
    assert isinstance(card.stats, ExperienceStats)
    assert card.stats.confidence == 0.82

    with pytest.raises(ValidationError):
        ExperienceCard.model_validate({**raw, "kind": "not_a_kind"})


# ---------------------------------------------------------------------------
# Scoring: alias exact hit, goal template hit, scope/platform filtering
# ---------------------------------------------------------------------------


def test_alias_card_ranks_first_and_score_matches_formula():
    cards = [
        _card(
            id="exp_alias",
            kind="asr_alias",
            goal="打开{app}",
            aliases=["打开计算机应用", "打开计算机"],
            apps=("Calculator",),
            platform="macos",
            confidence=0.70,
            seen=2,
        ),
        _card(
            id="exp_play",
            kind="success_playbook",
            goal="打开{app}",
            aliases=["打开应用{app}", "启动{app}"],
            playbook=["直接 open_app「{app}」，比 cmd+space 更稳（不会切输入法）"],
            apps=("Calculator",),
            platform="macos",
            confidence=0.82,
            seen=5,
        ),
        _card(
            id="exp_bili",
            kind="failure_lesson",
            goal="打开B站搜索{keyword}并播放第{n}个视频",
            failure_lesson="改版后「搜索」输入框移到顶部栏",
            apps=("Google Chrome",),
            domains=("bilibili.com",),
            platform="macos",
            confidence=0.71,
        ),
        _card(
            id="exp_win",
            kind="success_playbook",
            goal="打开{app}",
            playbook=["windows only"],
            apps=("Calculator",),
            platform="windows",
            confidence=0.90,
        ),
    ]
    store = ExperienceStore.from_cards(cards)
    hits = store.retrieve("打开计算机应用", app_hints=["Calculator"], platform="macos", now=NOW)

    assert [h.experience_id for h in hits] == ["exp_alias", "exp_play"]

    alias_hit, play_hit = hits
    assert alias_hit.breakdown["text_sim"] == pytest.approx(1.0)
    assert alias_hit.breakdown["alias_boost"] == pytest.approx(0.10)
    assert alias_hit.breakdown["scope_match"] == pytest.approx(1.0)
    assert alias_hit.breakdown["confidence"] == pytest.approx(0.70)
    assert 0.99 <= alias_hit.breakdown["recency"] <= 1.0
    assert "alias:打开计算机应用" in alias_hit.matched_by
    assert set(alias_hit.breakdown) == {"text_sim", "scope_match", "confidence", "recency", "alias_boost"}
    expected_alias_score = min(
        1.0,
        0.45 * alias_hit.breakdown["text_sim"]
        + 0.20 * alias_hit.breakdown["scope_match"]
        + 0.25 * alias_hit.breakdown["confidence"]
        + 0.10 * alias_hit.breakdown["recency"]
        + 0.10 * alias_hit.breakdown["alias_boost"],
    )
    assert alias_hit.score == pytest.approx(expected_alias_score, abs=1e-9)
    assert alias_hit.score > play_hit.score

    # Goal-pattern template match ("打开{app}" matches "打开计算机应用").
    assert play_hit.breakdown["text_sim"] >= 0.82
    assert play_hit.breakdown["alias_boost"] == pytest.approx(0.0)
    assert "goal" in play_hit.matched_by
    assert play_hit.breakdown["scope_match"] == pytest.approx(1.0)

    payload = alias_hit.to_dict()
    assert payload["experience_id"] == "exp_alias"
    assert payload["kind"] == "asr_alias"
    assert set(payload) >= {"experience_id", "score", "breakdown", "matched_by"}
    assert payload["score"] == pytest.approx(round(alias_hit.score, 4))


def test_query_object_alias_expansion_and_template_goal_match():
    store = ExperienceStore.from_cards(
        [
            _card(
                id="exp_alias",
                kind="asr_alias",
                goal="打开{app}",
                aliases=["打开计算机应用", "打开计算机"],
                apps=("Calculator",),
                platform="macos",
                confidence=0.70,
            ),
            _card(
                id="exp_play",
                kind="success_playbook",
                goal="打开{app}",
                playbook=["直接 open_app"],
                apps=("Calculator",),
                platform="macos",
                confidence=0.82,
            ),
        ]
    )

    query = store.build_query("打开计算机应用", app_hints=["Calculator"], platform="macos")
    assert query.normalized_goal == "打开计算机应用"
    assert query.tokens
    assert "打开" in query.alias_expansions
    assert query.app_hints == ("calculator",)
    assert query.platform == "macos"

    # Scope hints are also derived from parser instant-app tables when not passed explicitly.
    query_calc = store.build_query("打开计算器", platform="macos")
    assert "calculator" in query_calc.app_hints

    # A different phrasing still hits the "打开{app}" goal template without an alias.
    hits = store.retrieve("打开计算器", app_hints=["Calculator"], platform="macos", now=NOW)
    assert "exp_play" in [h.experience_id for h in hits]
    play_hit = next(h for h in hits if h.experience_id == "exp_play")
    assert play_hit.breakdown["text_sim"] >= 0.82
    assert "goal" in play_hit.matched_by

    # A prebuilt ExperienceQuery can be passed straight to retrieve().
    hits_via_query = store.retrieve(query, now=NOW)
    assert hits_via_query[0].experience_id == "exp_alias"
    assert "alias:打开计算机应用" in hits_via_query[0].matched_by


def test_candidate_filtering_status_confidence_ttl_platform_scope_and_exclude_apps():
    cards = [
        _card(id="v", kind="success_playbook", goal="整理下载目录里的发票", playbook=["有效卡片"], apps=("Finder",), platform="macos", confidence=0.80),
        _card(id="retired", kind="success_playbook", goal="整理下载目录里的发票", playbook=["已退役卡片"], apps=("Finder",), platform="macos", confidence=0.80, status="retired"),
        _card(id="low_conf", kind="success_playbook", goal="整理下载目录里的发票", playbook=["低置信卡片"], apps=("Finder",), platform="macos", confidence=0.40),
        _card(
            id="stale",
            kind="success_playbook",
            goal="整理下载目录里的发票",
            playbook=["过期卡片"],
            apps=("Finder",),
            platform="macos",
            confidence=0.80,
            last_used="2026-06-01 00:00:00",
            updated_at="2026-06-01 00:00:00",
        ),
        _card(id="win", kind="success_playbook", goal="整理下载目录里的发票", playbook=["Windows 卡片"], apps=("Finder",), platform="windows", confidence=0.80),
        _card(id="other_app", kind="success_playbook", goal="整理下载目录里的发票", playbook=["其他应用卡片"], apps=("Calculator",), platform="macos", confidence=0.80),
        _card(id="generic", kind="env_note", goal="整理下载目录里的发票", playbook=["通用卡片"], apps=(), platform="", confidence=0.80),
    ]
    store = ExperienceStore.from_cards(cards, config=ExperienceConfig())
    hits = store.retrieve("整理下载目录里的发票", app_hints=["Finder"], platform="macos", now=NOW)

    assert [h.experience_id for h in hits] == ["v", "generic"]
    by_id = {h.experience_id: h for h in hits}
    assert by_id["v"].breakdown["scope_match"] == pytest.approx(1.0)
    assert by_id["generic"].breakdown["scope_match"] == pytest.approx(0.5)
    assert by_id["v"].score > by_id["generic"].score

    # exclude_apps removes cards scoped to the privacy-sensitive app.
    excluded_store = ExperienceStore.from_cards(cards, config=ExperienceConfig(exclude_apps=["Finder"]))
    excl_hits = excluded_store.retrieve("整理下载目录里的发票", app_hints=["Finder"], platform="macos", now=NOW)
    assert [h.experience_id for h in excl_hits] == ["generic"]

    # Platform filter: expecting windows excludes macos cards but keeps platform-agnostic ones.
    win_hits = store.retrieve("整理下载目录里的发票", app_hints=["Finder"], platform="windows", now=NOW)
    assert [h.experience_id for h in win_hits] == ["win", "generic"]


def test_frontmost_app_is_a_weak_scope_match_and_missing_hints_exclude_scoped_cards():
    cards = [
        _card(id="calc_play", kind="success_playbook", goal="打开{app}", playbook=["直接 open_app"], apps=("Calculator",), platform="macos", confidence=0.80),
        _card(id="generic", kind="env_note", goal="打开{app}", playbook=["通用要点"], apps=(), platform="", confidence=0.80),
    ]
    store = ExperienceStore.from_cards(cards)

    # "打开一下这个应用" matches the goal template but carries no app name, so the
    # scoped card can only be matched by the weak frontmost_app clue.
    with_front = store.retrieve("打开一下这个应用", frontmost_app="Calculator", platform="macos", now=NOW)
    by_id = {h.experience_id: h for h in with_front}
    assert set(by_id) == {"calc_play", "generic"}
    assert by_id["calc_play"].breakdown["scope_match"] == pytest.approx(0.7)
    assert by_id["generic"].breakdown["scope_match"] == pytest.approx(0.5)
    assert with_front[0].experience_id == "calc_play"

    without_hints = store.retrieve("打开一下这个应用", platform="macos", now=NOW)
    assert [h.experience_id for h in without_hints] == ["generic"]


def test_unrelated_query_and_min_score_threshold():
    store = ExperienceStore.from_cards(
        [
            _card(id="inv", kind="success_playbook", goal="整理下载目录里的发票", playbook=["要点"], confidence=0.80),
        ]
    )
    assert store.retrieve("打开计算器", platform="macos", now=NOW) == []
    assert len(store.retrieve("整理下载目录里的发票", platform="macos", now=NOW)) == 1
    assert store.retrieve("整理下载目录里的发票", platform="macos", now=NOW, min_score=0.99) == []


def test_domain_hints_match_and_default_platform(monkeypatch):
    store = ExperienceStore.from_cards(
        [
            _card(
                id="bili",
                kind="failure_lesson",
                goal="打开B站搜索{keyword}并播放第{n}个视频",
                failure_lesson="搜索框移到顶部栏",
                apps=("Google Chrome",),
                domains=("bilibili.com",),
                platform="macos",
                confidence=0.71,
            ),
        ]
    )
    hits = store.retrieve(
        "打开B站搜索咖啡并播放第2个视频",
        app_hints=["Google Chrome"],
        domain_hints=["www.bilibili.com"],
        platform="macos",
        now=NOW,
    )
    assert [h.experience_id for h in hits] == ["bili"]
    assert hits[0].breakdown["scope_match"] == pytest.approx(1.0)
    assert any(m.startswith("domain:") for m in hits[0].matched_by)

    import skydive_agent.context.experience_store as experience_store

    monkeypatch.setattr(experience_store.sys, "platform", "darwin")
    assert experience_store.default_platform() == "macos"
    # platform=None falls back to default_platform() (macos here).
    hits_default = store.retrieve("打开B站搜索咖啡并播放第2个视频", app_hints=["Google Chrome"], now=NOW)
    assert [h.experience_id for h in hits_default] == ["bili"]


def test_bm25_jaccard_partial_match_without_template_floor_and_empty_query():
    store = ExperienceStore.from_cards(
        [
            _card(
                id="inv",
                kind="success_playbook",
                goal="整理下载目录里的发票",
                playbook=["按关键字筛出 PDF 并批量重命名"],
                confidence=0.80,
            ),
        ]
    )
    assert store.retrieve("   ", platform="macos", now=NOW) == []

    hits = store.retrieve("发票 下载 目录 整理", platform="macos", now=NOW)
    assert [h.experience_id for h in hits] == ["inv"]
    assert 0.0 < hits[0].breakdown["text_sim"] < 0.82
    assert any(m.startswith("keyword:") for m in hits[0].matched_by)


def test_same_goal_kind_bucket_dedupe_keeps_top_card_per_bucket():
    cards = [
        _card(id="s1", kind="success_playbook", goal="整理下载目录里的发票", playbook=["成功的要点"], confidence=0.80),
        _card(id="s2", kind="success_playbook", goal="整理下载目录里的发票", playbook=["重复的成功要点"], confidence=0.70),
        _card(id="f1", kind="failure_lesson", goal="整理下载目录里的发票", failure_lesson="失败教训", confidence=0.75),
        _card(id="a1", kind="asr_alias", goal="整理下载目录里的发票", aliases=["整理发票"], confidence=0.72),
        _card(id="e1", kind="env_note", goal="整理下载目录里的发票", playbook=["环境备注"], confidence=0.68),
        _card(id="p1", kind="preference", goal="整理下载目录里的发票", playbook=["用户偏好"], confidence=0.66),
    ]
    store = ExperienceStore.from_cards(cards)
    hits = store.retrieve("整理下载目录里的发票", platform="macos", now=NOW)

    # Same goal: 1 success_playbook + 1 failure_lesson + 1 (asr_alias|env_note) + 1 preference = 4.
    assert [h.experience_id for h in hits] == ["s1", "f1", "a1", "p1"]


def test_top4_candidate_window_ignores_fifth_hit_and_cap_only_is_not_a_drop():
    cards = [
        _card(id="s", kind="success_playbook", goal="整理下载目录里的发票", playbook=["要点一"], confidence=0.86),
        _card(id="f", kind="failure_lesson", goal="整理下载目录里的发票", failure_lesson="教训一", confidence=0.76),
        _card(id="e", kind="env_note", goal="整理下载目录里的发票", playbook=["环境一"], confidence=0.70),
        _card(id="p", kind="preference", goal="整理下载目录里的发票", playbook=["偏好一"], confidence=0.66),
        _card(id="x5", kind="success_playbook", goal="整理下载目录里的发票 归档", playbook=["要点五"], confidence=0.55),
    ]
    store = ExperienceStore.from_cards(cards)
    hits = store.retrieve("整理下载目录里的发票", platform="macos", now=NOW)
    assert [h.experience_id for h in hits] == ["s", "f", "e", "p", "x5"]

    res = build_inject_block(hits, ExperienceConfig())
    # Only the first 4 ranked hits enter the candidate window; the 5th is not a drop.
    assert res.candidates == 4
    assert res.injected == 3
    assert res.dropped_count == 0
    assert res.dropped_ids == ()
    assert "要点五" not in res.text
    assert "偏好一" not in res.text  # 4th candidate fit but hit the max_inject cap → not a drop


def test_top4_window_excludes_fifth_even_when_all_are_long():
    long_summary = "长摘要" * 60
    cards = [
        _card(id="s", kind="success_playbook", goal="整理下载目录里的发票", playbook=[long_summary], confidence=0.86),
        _card(id="f", kind="failure_lesson", goal="整理下载目录里的发票", failure_lesson="教训" * 60, confidence=0.76),
        _card(id="e", kind="env_note", goal="整理下载目录里的发票", playbook=["环境" * 60], confidence=0.70),
        _card(id="p", kind="preference", goal="整理下载目录里的发票", playbook=["偏好" * 60], confidence=0.66),
        _card(id="x5", kind="success_playbook", goal="整理下载目录里的发票 归档", playbook=["第五" * 60], confidence=0.55),
    ]
    store = ExperienceStore.from_cards(cards)
    hits = store.retrieve("整理下载目录里的发票", platform="macos", now=NOW)
    res = build_inject_block(hits, ExperienceConfig())

    assert res.candidates == 4
    assert res.dropped_count == 1
    assert res.dropped_ids == ("p",)  # the 4th candidate is dropped; the 5th never entered
    assert "第五" not in res.text


# ---------------------------------------------------------------------------
# Store loading
# ---------------------------------------------------------------------------


def test_store_roundtrip_bak_fallback_and_corrupt_quarantine(tmp_path: Path):
    cards = [
        _card(id="exp_1", kind="success_playbook", goal="整理下载目录里的发票", playbook=["要点"], confidence=0.8),
        _card(id="exp_2", kind="failure_lesson", goal="整理下载目录里的发票", failure_lesson="教训", confidence=0.7),
    ]
    path = tmp_path / "experiences.json"
    path.write_text(json.dumps(_snapshot(cards), ensure_ascii=False), encoding="utf-8")

    store = ExperienceStore.from_file(path)
    assert [c.id for c in store.cards] == ["exp_1", "exp_2"]
    assert len(store.retrieve("整理下载目录里的发票", platform="macos", now=NOW)) == 2

    # Primary corrupted → fall back to .bak.
    bak = path.with_name(path.name + ".bak")
    bak.write_text(json.dumps(_snapshot(cards), ensure_ascii=False), encoding="utf-8")
    path.write_text("{not valid json", encoding="utf-8")
    store = ExperienceStore.from_file(path)
    assert [c.id for c in store.cards] == ["exp_1", "exp_2"]

    # Both primary and .bak corrupted → quarantine primary and start empty.
    bak.write_text("[broken", encoding="utf-8")
    store = ExperienceStore.from_file(path)
    assert store.cards == []
    corrupt = path.with_name(path.name + ".corrupt")
    assert not path.exists()
    assert corrupt.exists()


def test_for_memory_resolves_runs_dir_memory_id_and_config_dir(tmp_path: Path):
    card = _card(id="exp_1", kind="success_playbook", goal="整理下载目录里的发票", playbook=["要点"], confidence=0.8)
    default_path = tmp_path / "desktop" / "experiences" / "experiences.json"
    default_path.parent.mkdir(parents=True)
    default_path.write_text(json.dumps(_snapshot([card]), ensure_ascii=False), encoding="utf-8")

    store = ExperienceStore.for_memory(tmp_path, "desktop")
    assert [c.id for c in store.cards] == ["exp_1"]

    cfg = ExperienceConfig(dir="exp_custom")
    custom_path = tmp_path / "desktop" / "exp_custom" / "experiences.json"
    custom_path.parent.mkdir(parents=True)
    custom_path.write_text(json.dumps(_snapshot([card, card]), ensure_ascii=False), encoding="utf-8")
    custom_store = ExperienceStore.for_memory(tmp_path, "desktop", config=cfg)
    assert len(custom_store.cards) == 2

    missing = ExperienceStore.for_memory(tmp_path, "another-memory")
    assert missing.cards == []


def test_config_loads_experience_section_and_defaults(tmp_path: Path):
    defaults = AppConfig().experience
    assert defaults.max_inject == 3
    assert defaults.max_candidates == 4
    assert defaults.max_inject_chars == 600
    assert defaults.max_card_chars == 180
    assert defaults.min_partial_chars == 16
    assert defaults.min_confidence == 0.45
    assert defaults.inject_min_confidence == 0.50

    cfg_path = tmp_path / "config.toml"
    cfg_path.write_text(
        "[experience]\n"
        "enabled = true\n"
        "max_inject = 3\n"
        "max_candidates = 4\n"
        "max_inject_chars = 520\n"
        "max_card_chars = 160\n"
        "min_partial_chars = 24\n"
        "min_confidence = 0.40\n"
        "inject_min_confidence = 0.55\n"
        "exclude_apps = [\"Banking\"]\n",
        encoding="utf-8",
    )
    cfg = load_config(cfg_path)
    assert cfg.experience.enabled is True
    assert cfg.experience.max_candidates == 4
    assert cfg.experience.max_inject_chars == 520
    assert cfg.experience.max_card_chars == 160
    assert cfg.experience.min_partial_chars == 24
    assert cfg.experience.min_confidence == pytest.approx(0.40)
    assert cfg.experience.inject_min_confidence == pytest.approx(0.55)
    assert cfg.experience.exclude_apps == ["Banking"]
    assert cfg.experience.max_records == 500
