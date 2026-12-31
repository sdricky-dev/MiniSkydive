"""Tests for experience maintenance primitives (spec v0.2 §5.5 / §10, PRD-20 §9).

Covers:
* snapshot persistence: ``{schema, updated_at, items}`` sorted by ``updated_at`` desc,
  atomic replace, ``.bak`` rotation, audit JSONL append, round-trip loading;
* inter-process lock: second writer waits and reports ``LOCKED`` with holder pid;
* maintenance service: list filters/sort/search/pagination, edit validation & diff,
  dry-run no-write guarantees, delete (single + batch), audit events, runtime path layout.
"""
from __future__ import annotations

import json
import os
import time
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from skydive_agent.config import AppConfig, ExperienceConfig
from skydive_agent.context.experience_maintenance import (
    EDITABLE_FIELDS,
    MaintenanceError,
    apply_card_changes,
    delete_experience,
    delete_experiences,
    edit_experience,
    get_experience_card,
    list_card_ids,
    list_experience_cards,
    load_experience_store,
    resolve_experience_store_path,
)
from skydive_agent.context.experience_store import (
    STORE_SCHEMA,
    ExperienceCard,
    ExperienceScope,
    ExperienceStats,
    ExperienceStore,
    ExperienceStoreError,
    ExperienceStoreLocked,
    locked_experience_store,
)


def _ts(minutes_ago: int = 30) -> str:
    return (datetime.now() - timedelta(minutes=minutes_ago)).strftime("%Y-%m-%d %H:%M:%S")


def _card(
    *,
    id: str,
    kind: str,
    goal: str = "打开{app}",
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
    updated_minutes_ago: int = 30,
    last_used_minutes_ago: int | None = None,
) -> ExperienceCard:
    updated = _ts(updated_minutes_ago)
    last_used = _ts(last_used_minutes_ago if last_used_minutes_ago is not None else updated_minutes_ago)
    return ExperienceCard(
        id=id,
        kind=kind,  # type: ignore[arg-type]
        created_at=_ts(updated_minutes_ago + 60),
        updated_at=updated,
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


def _sample_cards() -> list[ExperienceCard]:
    return [
        _card(
            id="exp_20261222T100000_aaaaaa",
            kind="success_playbook",
            goal="打开{app}",
            confidence=0.82,
            seen=5,
            playbook=["直接 open_app \"{app}\"", "执行后用 wait_for 确认"],
            do_not=["不要用 cmd+space"],
            aliases=["打开计算器"],
            apps=("Calculator",),
            updated_minutes_ago=1200,
        ),
        _card(
            id="exp_20261222T110000_bbbbbb",
            kind="failure_lesson",
            goal="打开B站搜索{keyword}",
            confidence=0.71,
            seen=3,
            failure_lesson="改版后「搜索」输入框移到顶部栏",
            do_not=["不要按 cmd+f"],
            aliases=["在B站搜{keyword}"],
            apps=("Google Chrome",),
            domains=("bilibili.com",),
            platform="macos",
            updated_minutes_ago=60,
        ),
        _card(
            id="exp_20261222T120000_cccccc",
            kind="asr_alias",
            goal="打开{app}",
            confidence=0.70,
            seen=2,
            aliases=["打开计算机应用", "打开计算机"],
            apps=("Calculator",),
            playbook=["ASR 误识别「计算器」归并为「计算机应用」"],
            updated_minutes_ago=30,
        ),
        _card(
            id="exp_20261222T130000_dddddd",
            kind="preference",
            goal="整理下载目录里的发票",
            confidence=0.58,
            seen=1,
            playbook=["先输出清单再动手整理发票"],
            aliases=["整理发票"],
            updated_minutes_ago=10,
        ),
        _card(
            id="exp_20261222T090000_eeeeee",
            kind="env_note",
            goal="计算器窗口",
            confidence=0.40,
            seen=1,
            playbook=["旧版计算器窗口位置已失效"],
            status="retired",
            updated_minutes_ago=5,
        ),
    ]


# ---------------------------------------------------------------------------
# Snapshot persistence: atomic write, .bak rotation, audit JSONL, round-trip
# ---------------------------------------------------------------------------


def test_snapshot_save_sorts_by_updated_at_desc_and_roundtrips(tmp_path: Path):
    path = tmp_path / "experiences" / "experiences.json"
    cards = _sample_cards()
    store = ExperienceStore(cards, path=path)

    assert store.save() == path
    raw = json.loads(path.read_text(encoding="utf-8"))
    assert raw["schema"] == STORE_SCHEMA
    assert raw["updated_at"]
    # Newest updated_at first: e (5m), d (10m), c (30m), b (60m), a (1200m)
    assert [item["id"] for item in raw["items"]] == [
        "exp_20261222T090000_eeeeee",
        "exp_20261222T130000_dddddd",
        "exp_20261222T120000_cccccc",
        "exp_20261222T110000_bbbbbb",
        "exp_20261222T100000_aaaaaa",
    ]
    # Card schema uses the `schema` alias in the snapshot.
    assert raw["items"][0]["schema"] == "routine.experience/v1"

    reloaded = ExperienceStore.from_file(path)
    assert reloaded.path == path
    assert [c.id for c in reloaded.cards] == [c.id for c in reversed(cards)]


def test_from_file_missing_retains_path_and_save_creates_parent_dirs(tmp_path: Path):
    path = tmp_path / "nested" / "runs" / "experiences.json"
    store = ExperienceStore.from_file(path)
    assert store.cards == []
    assert store.path == path

    store2 = ExperienceStore([_sample_cards()[0]], path=path)
    assert store2.save() == path
    assert path.is_file()
    assert ExperienceStore.from_file(path).cards[0].id == "exp_20261222T100000_aaaaaa"


def test_save_rotates_bak_appends_audit_and_leaves_no_temp_files(tmp_path: Path):
    path = tmp_path / "experiences" / "experiences.json"
    cards = _sample_cards()
    store = ExperienceStore(cards, path=path)
    store.save()
    first_raw = path.read_text(encoding="utf-8")
    assert not (path.parent / "experience_events.jsonl").exists()

    removed = store.remove_card("exp_20261222T110000_bbbbbb")
    assert removed is not None and removed.id == "exp_20261222T110000_bbbbbb"
    store.save(audit=[{"ts": _ts(0), "event": "experience.forgotten", "id": removed.id, "actor": "cli"}])

    # .bak keeps the previous snapshot verbatim.
    bak = path.with_name(path.name + ".bak")
    assert bak.is_file()
    assert bak.read_text(encoding="utf-8") == first_raw

    raw = json.loads(path.read_text(encoding="utf-8"))
    assert "exp_20261222T110000_bbbbbb" not in [i["id"] for i in raw["items"]]
    assert [p.name for p in path.parent.iterdir() if p.name.endswith(".tmp")] == []

    audit_lines = (path.parent / "experience_events.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(audit_lines) == 1
    assert json.loads(audit_lines[0])["event"] == "experience.forgotten"
    assert json.loads(audit_lines[0])["id"] == removed.id

    # Second save with audit appends another JSONL line.
    store.remove_card("exp_20261222T130000_dddddd")
    store.save(audit=[{"ts": _ts(0), "event": "experience.forgotten", "id": "exp_20261222T130000_dddddd"}])
    assert len((path.parent / "experience_events.jsonl").read_text(encoding="utf-8").splitlines()) == 2


def test_save_without_path_raises_human_readable_error():
    store = ExperienceStore.from_cards(_sample_cards())
    with pytest.raises(ExperienceStoreError) as exc:
        store.save()
    assert "路径" in str(exc.value)


def test_locked_store_reloads_fresh_snapshot_and_save_does_not_deadlock(tmp_path: Path):
    path = tmp_path / "experiences" / "experiences.json"
    ExperienceStore(_sample_cards(), path=path).save()

    with locked_experience_store(path) as store:
        # Freshly loaded under the lock.
        assert len(store.cards) == 5
        store.remove_card("exp_20261222T100000_aaaaaa")
        store.save(audit=[{"ts": _ts(0), "event": "experience.forgotten", "id": "exp_20261222T100000_aaaaaa"}])
        assert store._lock_held is True
    assert store._lock_held is False
    assert len(ExperienceStore.from_file(path).cards) == 4


def test_second_writer_times_out_with_locked_error_that_names_holder_pid(tmp_path: Path):
    fcntl = pytest.importorskip("fcntl")
    path = tmp_path / "experiences" / "experiences.json"
    ExperienceStore(_sample_cards(), path=path).save()
    lock_path = path.with_name(path.name + ".lock")
    fd = os.open(str(lock_path), os.O_RDWR | os.O_CREAT, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        os.ftruncate(fd, 0)
        os.write(fd, str(os.getpid()).encode("ascii"))

        started = time.monotonic()
        with pytest.raises(ExperienceStoreLocked) as exc:
            ExperienceStore.from_file(path).save(lock_timeout_s=0.12)
        assert time.monotonic() - started >= 0.08
        assert exc.value.pid == os.getpid()
        assert "pid" in str(exc.value)
        assert "lock" in str(exc.value).lower() or ".lock" in str(exc.value)

        # A locked_experience_store transaction also refuses cleanly.
        with pytest.raises(ExperienceStoreLocked):
            with locked_experience_store(path, lock_timeout_s=0.08):
                pass
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)

    # Once released, the save succeeds.
    assert ExperienceStore.from_file(path).save(lock_timeout_s=0.2) == path


# ---------------------------------------------------------------------------
# Maintenance service: list / search / get
# ---------------------------------------------------------------------------

A_ID = "exp_20261222T100000_aaaaaa"
B_ID = "exp_20261222T110000_bbbbbb"
C_ID = "exp_20261222T120000_cccccc"
D_ID = "exp_20261222T130000_dddddd"
E_ID = "exp_20261222T090000_eeeeee"


def _maintenance_store(tmp_path: Path, cards: list[ExperienceCard] | None = None) -> tuple[Path, ExperienceStore]:
    path = tmp_path / "runs" / "desktop" / "experiences" / "experiences.json"
    store = ExperienceStore(_sample_cards() if cards is None else cards, path=path)
    store.save()
    return path, store


def test_list_experiences_filters_sorts_and_paginates(tmp_path: Path):
    path, _ = _maintenance_store(tmp_path)
    store = ExperienceStore.from_file(path)

    page1 = list_experience_cards(store, limit=2)
    assert page1["mode"] == "list"
    assert page1["total"] == 5
    assert page1["library_total"] == 5
    assert page1["limit"] == 2 and page1["offset"] == 0
    assert page1["next_cursor"] == "2"
    assert [i["id"] for i in page1["items"]] == [A_ID, B_ID]
    assert page1["items"][0]["schema"] == "routine.experience/v1"
    assert page1["items"][0]["stats"]["confidence"] == 0.82
    assert page1["status_counts"] == {
        "active": 4,
        "promoted_to_routine": 0,
        "superseded": 0,
        "retired": 1,
    }
    assert page1["store"] == str(path)

    page2 = list_experience_cards(store, limit=2, offset=2)
    assert [i["id"] for i in page2["items"]] == [C_ID, D_ID]
    assert page2["next_cursor"] == "4"
    page3 = list_experience_cards(store, limit=2, offset=4)
    assert [i["id"] for i in page3["items"]] == [E_ID]
    assert page3["next_cursor"] is None

    assert [i["id"] for i in list_experience_cards(store, kind="failure_lesson")["items"]] == [B_ID]
    assert [i["id"] for i in list_experience_cards(store, status="retired")["items"]] == [E_ID]
    assert [i["id"] for i in list_experience_cards(store, app="chrome")["items"]] == [B_ID]
    assert [i["id"] for i in list_experience_cards(store, app="Calculator")["items"]] == [A_ID, C_ID]
    assert [i["id"] for i in list_experience_cards(store, min_confidence=0.70)["items"]] == [A_ID, B_ID, C_ID]
    assert [i["id"] for i in list_experience_cards(store, sort="recent")["items"]] == [
        E_ID,
        D_ID,
        C_ID,
        B_ID,
        A_ID,
    ]
    assert [i["id"] for i in list_experience_cards(store, sort="seen")["items"]] == [
        A_ID,
        B_ID,
        C_ID,
        D_ID,
        E_ID,
    ]
    filtered = list_experience_cards(store, kind="failure_lesson", app="Chrome")
    assert filtered["filters"]["kind"] == "failure_lesson"
    assert filtered["filters"]["app"] == "Chrome"
    assert filtered["total"] == 1


def test_app_filter_rejects_empty_and_short_broad_hints(tmp_path: Path):
    path, _ = _maintenance_store(tmp_path)
    store = ExperienceStore.from_file(path)
    # Empty / whitespace app must NEVER behave like "all cards" (would be dangerous for forget --app).
    assert list_card_ids(store, app="") == []
    assert list_card_ids(store, app="   ") == []
    assert list_experience_cards(store, app="")["total"] == 0
    assert list_experience_cards(store, app="   ")["total"] == 0
    # Too-short hints only match exactly (no accidental "a" in every app name).
    assert list_card_ids(store, app="a") == []
    assert list_card_ids(store, app="ca") == []
    # >= 3 chars may match as a case-insensitive substring; exact names always match.
    assert list_card_ids(store, app="chrome") == [B_ID]
    assert list_card_ids(store, app="Google Chrome") == [B_ID]
    # Snapshot is persisted newest-updated first: E, D, C, B, A.
    assert list_card_ids(store, app="Calculator") == [C_ID, A_ID]
    assert list_card_ids(store, app=None) == [E_ID, D_ID, C_ID, B_ID, A_ID]


def test_list_experiences_validates_filter_arguments(tmp_path: Path):
    path, _ = _maintenance_store(tmp_path)
    store = ExperienceStore.from_file(path)
    cases = [
        ({"kind": "nope"}, "VALIDATION_ERROR", "kind", "success_playbook"),
        ({"status": "nope"}, "VALIDATION_ERROR", "status", "retired"),
        ({"sort": "nope"}, "VALIDATION_ERROR", "sort", "confidence"),
        ({"limit": 0}, "VALIDATION_ERROR", "limit", "1"),
        ({"offset": -1}, "VALIDATION_ERROR", "offset", "0"),
        ({"min_confidence": 1.5}, "VALIDATION_ERROR", "min_confidence", "0.00"),
    ]
    for kwargs, code, field, hint_part in cases:
        with pytest.raises(MaintenanceError) as exc:
            list_experience_cards(store, **kwargs)
        err = exc.value
        assert err.code == code and err.field == field and err.exit_code == 2
        assert hint_part in (err.hint or "")
        assert err.path == str(path)
        assert set(err.to_dict()) == {"code", "message", "path", "field", "hint"}


def test_list_experiences_search_mode_returns_ranked_hits(tmp_path: Path):
    path, _ = _maintenance_store(tmp_path)
    store = ExperienceStore.from_file(path)

    data = list_experience_cards(store, query="打开计算机应用", app="Calculator", limit=5)
    assert data["mode"] == "search"
    assert data["query"] == "打开计算机应用"
    assert data["total"] >= 2
    top = data["items"][0]
    assert top["id"] == C_ID
    assert top["hit"]["experience_id"] == C_ID
    assert top["hit"]["score"] > 0
    assert top["hit"]["matched_by"]
    assert "breakdown" in top["hit"]

    paged = list_experience_cards(store, query="打开计算机应用", app="Calculator", limit=1)
    assert paged["total"] >= 2
    assert len(paged["items"]) == 1
    assert paged["next_cursor"] == "1"
    second = list_experience_cards(store, query="打开计算机应用", app="Calculator", limit=1, offset=1)
    assert second["items"][0]["id"] != C_ID

    retired = list_experience_cards(store, query="打开计算机应用", app="Calculator", status="retired")
    assert retired["total"] == 0 and retired["items"] == []
    assert [i["id"] for i in list_experience_cards(store, query="整理下载目录里的发票")["items"]] == [D_ID]


def test_search_mode_applies_kind_and_app_filters(tmp_path: Path):
    path, _ = _maintenance_store(tmp_path)
    store = ExperienceStore.from_file(path)

    base = list_experience_cards(store, query="打开计算机应用", app="Calculator", limit=10)
    assert {i["id"] for i in base["items"]} == {A_ID, C_ID}

    only_alias = list_experience_cards(store, query="打开计算机应用", app="Calculator", kind="asr_alias")
    assert [i["id"] for i in only_alias["items"]] == [C_ID]
    assert only_alias["filters"]["kind"] == "asr_alias"

    only_success = list_experience_cards(store, query="打开计算机应用", app="Calculator", kind="success_playbook")
    assert [i["id"] for i in only_success["items"]] == [A_ID]

    none = list_experience_cards(store, query="打开计算机应用", app="Calculator", kind="failure_lesson")
    assert none["total"] == 0 and none["items"] == []

    # `app` is a strict result filter in search mode too: generic-scope cards must not slip through.
    pref = list_experience_cards(store, query="整理下载目录里的发票")
    assert [i["id"] for i in pref["items"]] == [D_ID]
    assert list_experience_cards(store, query="整理下载目录里的发票", app="Calculator")["total"] == 0


def test_search_mode_honors_status_and_explicit_min_confidence(tmp_path: Path):
    path, _ = _maintenance_store(tmp_path)
    store = ExperienceStore.from_file(path)

    # Retired card E has confidence 0.40, so it needs an explicit floor override plus status=retired.
    retired = list_experience_cards(store, query="计算器窗口", status="retired", min_confidence=0.0)
    assert [i["id"] for i in retired["items"]] == [E_ID]
    assert retired["filters"]["status"] == "retired"
    assert retired["filters"]["min_confidence"] == 0.0
    # Default retrieval floor (0.45) still applies unless explicitly overridden.
    assert list_experience_cards(store, query="计算器窗口", status="retired")["total"] == 0
    active_hits = list_experience_cards(store, query="计算器窗口", status="active", min_confidence=0.0)
    assert active_hits["total"] >= 1
    assert E_ID not in [i["id"] for i in active_hits["items"]]
    assert all(i["status"] == "active" for i in active_hits["items"])

    low = _card(
        id="exp_low_active",
        kind="preference",
        goal="整理下载目录里的发票",
        confidence=0.30,
        playbook=["低置信卡片摘要"],
        aliases=["整理发票"],
        updated_minutes_ago=20,
    )
    store_low = ExperienceStore.from_cards([low], config=ExperienceConfig(min_confidence=0.45))
    # Default search keeps the configured retrieval floor (0.45) -> filtered out.
    assert list_experience_cards(store_low, query="整理下载目录里的发票")["total"] == 0
    # Explicit min_confidence overrides the floor (both wider and stricter).
    widened = list_experience_cards(store_low, query="整理下载目录里的发票", min_confidence=0.0)
    assert [i["id"] for i in widened["items"]] == ["exp_low_active"]
    assert widened["filters"]["min_confidence"] == 0.0
    assert list_experience_cards(store_low, query="整理下载目录里的发票", min_confidence=0.5)["total"] == 0


def test_snapshot_load_skips_out_of_range_and_non_finite_confidence(tmp_path: Path):
    path, _ = _maintenance_store(tmp_path)
    raw = json.loads(path.read_text(encoding="utf-8"))
    bad_high = json.loads(json.dumps(raw["items"][0]))
    bad_high["id"] = "exp_bad_high"
    bad_high["stats"]["confidence"] = 5.0
    bad_nan = json.loads(json.dumps(raw["items"][0]))
    bad_nan["id"] = "exp_bad_nan"
    bad_nan["stats"]["confidence"] = float("nan")
    raw["items"].extend([bad_high, bad_nan])
    # Python json.dumps allows NaN by default (mirrors a hand-edited/corrupt snapshot).
    path.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")

    store = ExperienceStore.from_file(path)
    ids = {c.id for c in store.cards}
    assert len(store.cards) == 5
    assert "exp_bad_high" not in ids and "exp_bad_nan" not in ids
    hits = store.retrieve("打开计算器", app_hints=["Calculator"])
    assert all(h.card.id not in {"exp_bad_high", "exp_bad_nan"} for h in hits)


def test_readonly_list_and_dry_run_do_not_quarantine_corrupt_snapshot(tmp_path: Path):
    path, _ = _maintenance_store(tmp_path)
    corrupt_raw = "{not valid json"
    path.write_text(corrupt_raw, encoding="utf-8")
    corrupt_path = path.with_name(path.name + ".corrupt")

    cfg = AppConfig()
    cfg.context.runs_dir = str(tmp_path / "runs")
    # Read-only list path must not rename or modify the corrupt primary.
    store = load_experience_store(cfg)
    assert store.cards == []
    assert path.read_text(encoding="utf-8") == corrupt_raw
    assert not corrupt_path.exists()

    with pytest.raises(MaintenanceError) as exc:
        edit_experience(path, A_ID, {"confidence": 0.9}, config=ExperienceConfig(), dry_run=True)
    assert exc.value.code == "NOT_FOUND"
    assert path.read_text(encoding="utf-8") == corrupt_raw
    assert not corrupt_path.exists()

    with pytest.raises(MaintenanceError) as exc2:
        delete_experience(path, A_ID, config=ExperienceConfig(), dry_run=True)
    assert exc2.value.code == "NOT_FOUND"
    assert path.read_text(encoding="utf-8") == corrupt_raw
    assert not corrupt_path.exists()


def test_get_experience_card_and_not_found(tmp_path: Path):
    path, _ = _maintenance_store(tmp_path)
    store = ExperienceStore.from_file(path)
    data = get_experience_card(store, A_ID)
    assert data["card"]["id"] == A_ID
    assert data["card"]["schema"] == "routine.experience/v1"
    assert data["store"] == str(path)

    with pytest.raises(MaintenanceError) as exc:
        get_experience_card(store, "exp_missing")
    err = exc.value
    assert err.code == "NOT_FOUND" and err.exit_code == 1 and err.field == "id"
    assert err.path is not None and str(path) in err.path and "exp_missing" in err.path
    assert "experience list" in (err.hint or "")


# ---------------------------------------------------------------------------
# Maintenance service: edit (validation, diff, dry-run, audit, lock)
# ---------------------------------------------------------------------------


def _expect_change_error(card: ExperienceCard, changes: dict, code: str, field: str | None, hint_part: str = ""):
    with pytest.raises(MaintenanceError) as exc:
        apply_card_changes(card, changes)
    err = exc.value
    assert err.code == code, err.to_dict()
    assert err.field == field, err.to_dict()
    if hint_part:
        assert hint_part in (err.hint or ""), err.to_dict()
    assert set(err.to_dict()) == {"code", "message", "path", "field", "hint"}
    return err


def test_apply_card_changes_validates_diffs_and_preserves_original():
    card = _sample_cards()[0]
    assert "confidence" in EDITABLE_FIELDS
    updated, diff = apply_card_changes(
        card,
        {
            "confidence": 0.9,
            "status": "retired",
            "goal_pattern": " 打开应用{app} ",
            "aliases": ["打开应用{app}", " "],
            "playbook": ["新要点一", "新要点二"],
            "scope": {"domains": ["example.com"], "platform": "macos"},
        },
    )
    assert updated.stats.confidence == 0.9
    assert updated.status == "retired"
    assert updated.goal_pattern == "打开应用{app}"
    assert updated.aliases == ["打开应用{app}"]
    assert updated.playbook == ["新要点一", "新要点二"]
    assert updated.scope.apps == ["Calculator"]
    assert updated.scope.domains == ["example.com"]
    assert updated.scope.platform == "macos"
    assert updated.updated_at != card.updated_at
    assert updated.created_at == card.created_at
    assert set(diff) == {"confidence", "status", "goal_pattern", "aliases", "playbook", "scope"}
    assert diff["confidence"] == {"old": 0.82, "new": 0.9}
    assert diff["status"] == {"old": "active", "new": "retired"}
    assert diff["scope"]["new"] == {
        "apps": ["Calculator"],
        "bundle_ids": [],
        "domains": ["example.com"],
        "platform": "macos",
    }
    # Original card object must remain untouched.
    assert card.status == "active" and card.stats.confidence == 0.82

    same, no_diff = apply_card_changes(
        card, {"status": "active", "confidence": 0.82, "playbook": list(card.playbook)}
    )
    assert no_diff == {}
    assert same.updated_at == card.updated_at

    upd2, diff2 = apply_card_changes(card, {"stats": {"confidence": 0.6}})
    assert upd2.stats.confidence == 0.6
    assert diff2 == {"confidence": {"old": 0.82, "new": 0.6}}


def test_apply_card_changes_rejects_bad_input_with_actionable_errors():
    cards = _sample_cards()
    card_a, card_b = cards[0], cards[1]
    _expect_change_error(card_a, {}, "VALIDATION_ERROR", None, "至少")
    _expect_change_error(card_a, {"id": "x"}, "VALIDATION_ERROR", "id", "可编辑")
    _expect_change_error(card_a, {"schema": "x"}, "VALIDATION_ERROR", "schema")
    _expect_change_error(card_a, {"unknown": 1}, "VALIDATION_ERROR", "unknown", "可编辑字段")
    _expect_change_error(card_a, {"kind": "bad"}, "SCHEMA_INVALID", "kind", "success_playbook")
    _expect_change_error(card_a, {"status": "bad"}, "SCHEMA_INVALID", "status", "retired")
    _expect_change_error(card_a, {"confidence": 1.2}, "SCHEMA_INVALID", "confidence", "0.00")
    _expect_change_error(card_a, {"confidence": "0.9"}, "SCHEMA_INVALID", "confidence")
    _expect_change_error(card_a, {"confidence": True}, "SCHEMA_INVALID", "confidence")
    _expect_change_error(card_a, {"goal_pattern": "  "}, "VALIDATION_ERROR", "goal_pattern", "不能为空")
    _expect_change_error(card_a, {"aliases": "nope"}, "VALIDATION_ERROR", "aliases", "字符串数组")
    _expect_change_error(card_a, {"playbook": ["ok", 3]}, "VALIDATION_ERROR", "playbook")
    _expect_change_error(card_a, {"scope": "nope"}, "VALIDATION_ERROR", "scope")
    _expect_change_error(card_a, {"scope": {"foo": []}}, "VALIDATION_ERROR", "scope.foo")
    _expect_change_error(card_a, {"scope": {"platform": "solaris"}}, "SCHEMA_INVALID", "scope.platform", "macos")
    _expect_change_error(card_a, {"stats": {"seen": 99}}, "VALIDATION_ERROR", "stats.seen")
    _expect_change_error(card_a, {"kind": "failure_lesson"}, "SCHEMA_INVALID", "failure_lesson", "failure_lesson")
    _expect_change_error(
        card_b, {"kind": "success_playbook", "playbook": []}, "SCHEMA_INVALID", "playbook", "playbook"
    )
    # A valid kind switch passes once the required field is supplied.
    switched, diff = apply_card_changes(card_b, {"kind": "success_playbook", "playbook": ["新步骤"]})
    assert switched.kind == "success_playbook" and diff["kind"]["new"] == "success_playbook"


def test_edit_experience_persists_diff_audit_and_backup(tmp_path: Path):
    path, _ = _maintenance_store(tmp_path)
    before_raw = path.read_text(encoding="utf-8")
    before_card = ExperienceStore.from_file(path).get(A_ID)
    assert before_card is not None

    result = edit_experience(
        path,
        A_ID,
        {"confidence": 0.90, "status": "retired"},
        config=ExperienceConfig(),
        actor="cli",
    )
    assert result["id"] == A_ID
    assert result["changed"] is True and result["dry_run"] is False
    assert result["changes"]["confidence"] == {"old": 0.82, "new": 0.90}
    assert result["changes"]["status"] == {"old": "active", "new": "retired"}
    assert result["card"]["stats"]["confidence"] == 0.90
    assert result["card"]["status"] == "retired"
    assert result["store"] == str(path)
    assert result["backup"] == str(path) + ".bak"

    reloaded = ExperienceStore.from_file(path)
    updated = reloaded.get(A_ID)
    assert updated is not None
    assert updated.stats.confidence == 0.90 and updated.status == "retired"
    assert updated.updated_at != before_card.updated_at
    assert path.with_name(path.name + ".bak").read_text(encoding="utf-8") == before_raw

    audit_lines = (path.parent / "experience_events.jsonl").read_text(encoding="utf-8").splitlines()
    audit = json.loads(audit_lines[-1])
    assert audit["event"] == "experience.updated"
    assert audit["id"] == A_ID and audit["actor"] == "cli"
    assert audit["changes"]["confidence"] == {"old": 0.82, "new": 0.90}
    assert audit["delta_confidence"] == pytest.approx(0.08)
    assert audit["reason"] == "manual_edit"


def test_edit_recovers_from_valid_bak_without_overwriting_it_with_corrupt_primary(tmp_path: Path):
    path, _ = _maintenance_store(tmp_path)
    good_snapshot = path.read_text(encoding="utf-8")
    path.write_text("{corrupt json", encoding="utf-8")
    bak = path.with_name(path.name + ".bak")
    bak.write_text(good_snapshot, encoding="utf-8")

    result = edit_experience(path, A_ID, {"confidence": 0.91}, config=ExperienceConfig())
    assert result["changed"] is True

    reloaded = ExperienceStore.from_file(path)
    updated = reloaded.get(A_ID)
    assert updated is not None and updated.stats.confidence == 0.91 and len(reloaded.cards) == 5
    # The readable backup must survive; never rotate the corrupt primary into .bak.
    bak_store = ExperienceStore.from_file(bak)
    assert len(bak_store.cards) == 5
    bak_card = bak_store.get(A_ID)
    assert bak_card is not None and bak_card.stats.confidence == 0.82


def test_edit_experience_dry_run_and_noop_do_not_touch_files(tmp_path: Path):
    path, _ = _maintenance_store(tmp_path)
    raw_before = path.read_text(encoding="utf-8")
    bak = path.with_name(path.name + ".bak")
    audit = path.parent / "experience_events.jsonl"
    assert not bak.exists() and not audit.exists()

    dry = edit_experience(path, A_ID, {"confidence": 0.91}, config=ExperienceConfig(), dry_run=True)
    assert dry["dry_run"] is True and dry["changed"] is True
    assert dry["changes"]["confidence"] == {"old": 0.82, "new": 0.91}
    assert dry["card"]["stats"]["confidence"] == 0.91
    assert path.read_text(encoding="utf-8") == raw_before
    assert not bak.exists() and not audit.exists()

    noop = edit_experience(
        path, A_ID, {"confidence": 0.82, "status": "active"}, config=ExperienceConfig()
    )
    assert noop["changed"] is False and noop["dry_run"] is False and noop["changes"] == {}
    assert path.read_text(encoding="utf-8") == raw_before
    assert not bak.exists() and not audit.exists()


def test_edit_experience_errors_not_found_empty_and_locked(tmp_path: Path):
    path, _ = _maintenance_store(tmp_path)
    raw_before = path.read_text(encoding="utf-8")

    with pytest.raises(MaintenanceError) as exc:
        edit_experience(path, "exp_missing", {"confidence": 0.5}, config=ExperienceConfig())
    assert exc.value.code == "NOT_FOUND" and exc.value.exit_code == 1 and exc.value.field == "id"
    assert "experience list" in (exc.value.hint or "")

    with pytest.raises(MaintenanceError) as exc2:
        edit_experience(path, A_ID, {}, config=ExperienceConfig())
    assert exc2.value.code == "VALIDATION_ERROR" and exc2.value.exit_code == 2
    assert "至少" in (exc2.value.hint or "")

    fcntl = pytest.importorskip("fcntl")
    lock_path = path.with_name(path.name + ".lock")
    fd = os.open(str(lock_path), os.O_RDWR | os.O_CREAT, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        os.ftruncate(fd, 0)
        os.write(fd, str(os.getpid()).encode("ascii"))
        with pytest.raises(MaintenanceError) as exc3:
            edit_experience(
                path, A_ID, {"confidence": 0.9}, config=ExperienceConfig(), lock_timeout_s=0.1
            )
        assert exc3.value.code == "LOCKED" and exc3.value.exit_code == 3
        assert str(os.getpid()) in exc3.value.message
        assert "锁" in (exc3.value.hint or "")
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)
    assert path.read_text(encoding="utf-8") == raw_before


# ---------------------------------------------------------------------------
# Maintenance service: delete (single + batch)
# ---------------------------------------------------------------------------


def test_delete_experience_dry_run_apply_audit_and_backup(tmp_path: Path):
    path, _ = _maintenance_store(tmp_path)
    raw_before = path.read_text(encoding="utf-8")

    dry = delete_experience(path, B_ID, config=ExperienceConfig(), dry_run=True)
    assert dry["deleted"] is False and dry["dry_run"] is True
    assert dry["card"]["id"] == B_ID
    assert dry["remaining"] == 5
    assert path.read_text(encoding="utf-8") == raw_before
    assert not path.with_name(path.name + ".bak").exists()
    assert not (path.parent / "experience_events.jsonl").exists()

    res = delete_experience(path, B_ID, config=ExperienceConfig(), actor="api")
    assert res["deleted"] is True and res["dry_run"] is False
    assert res["id"] == B_ID and res["card"]["id"] == B_ID
    assert res["remaining"] == 4
    assert res["store"] == str(path)
    assert res["backup"] == str(path) + ".bak"

    reloaded = ExperienceStore.from_file(path)
    assert reloaded.get(B_ID) is None and len(reloaded.cards) == 4
    assert path.with_name(path.name + ".bak").read_text(encoding="utf-8") == raw_before
    audit = [json.loads(l) for l in (path.parent / "experience_events.jsonl").read_text(encoding="utf-8").splitlines()]
    assert len(audit) == 1
    assert audit[0]["event"] == "experience.forgotten"
    assert audit[0]["id"] == B_ID and audit[0]["actor"] == "api"

    with pytest.raises(MaintenanceError) as exc:
        delete_experience(path, "exp_missing", config=ExperienceConfig())
    assert exc.value.code == "NOT_FOUND" and exc.value.exit_code == 1
    with pytest.raises(MaintenanceError) as exc2:
        delete_experience(path, B_ID, config=ExperienceConfig(), dry_run=True)
    assert exc2.value.code == "NOT_FOUND"


def test_delete_experiences_batch(tmp_path: Path):
    path, _ = _maintenance_store(tmp_path)
    raw_before = path.read_text(encoding="utf-8")
    ids = [A_ID, C_ID]
    lock = path.with_name(path.name + ".lock")
    lock.unlink(missing_ok=True)

    dry = delete_experiences(path, ids, config=ExperienceConfig(), dry_run=True)
    assert dry["deleted"] is False and dry["dry_run"] is True
    assert dry["ids"] == ids and dry["would_delete"] == 2 and dry["deleted_count"] == 0
    assert dry["remaining"] == 5
    assert [i["id"] for i in dry["items"]] == ids
    assert path.read_text(encoding="utf-8") == raw_before
    assert not path.with_name(path.name + ".bak").exists()
    assert not (path.parent / "experience_events.jsonl").exists()
    assert not lock.exists()

    res = delete_experiences(path, ids, config=ExperienceConfig(), actor="cli")
    assert res["deleted"] is True and res["dry_run"] is False
    assert res["ids"] == ids and res["deleted_count"] == 2 and res["remaining"] == 3
    assert res["backup"] == str(path) + ".bak"
    assert [i["id"] for i in res["items"]] == ids
    reloaded = ExperienceStore.from_file(path)
    assert reloaded.get(A_ID) is None and reloaded.get(C_ID) is None and len(reloaded.cards) == 3
    audit = [json.loads(l) for l in (path.parent / "experience_events.jsonl").read_text(encoding="utf-8").splitlines()]
    assert [a["id"] for a in audit] == ids
    assert all(a["event"] == "experience.forgotten" and a["actor"] == "cli" for a in audit)

    for bad in ([], ["exp_missing"], [A_ID]):
        with pytest.raises(MaintenanceError) as exc:
            delete_experiences(path, bad, config=ExperienceConfig())
        assert exc.value.code == "NOT_FOUND" and exc.value.exit_code == 1
        assert "删除目标为空" in exc.value.message


# ---------------------------------------------------------------------------
# Store path resolution & loading
# ---------------------------------------------------------------------------


def test_resolve_experience_store_path_matches_runtime_layout(tmp_path: Path):
    runs = tmp_path / "runs"
    cfg = AppConfig()
    cfg.context.runs_dir = str(runs)
    assert resolve_experience_store_path(cfg) == runs / "desktop" / "experiences" / "experiences.json"

    cfg.experience.dir = "expdata"
    assert resolve_experience_store_path(cfg, memory_id="work") == runs / "work" / "expdata" / "experiences.json"

    cfg.context.persistent_desktop_memory = False
    assert resolve_experience_store_path(cfg) == runs / "expdata" / "experiences.json"
    assert resolve_experience_store_path(cfg, memory_id="alice") == runs / "alice" / "expdata" / "experiences.json"
    assert (
        resolve_experience_store_path(cfg, runs_dir=tmp_path / "other")
        == tmp_path / "other" / "expdata" / "experiences.json"
    )


def test_load_experience_store_returns_configured_store_with_path(tmp_path: Path):
    path, _ = _maintenance_store(tmp_path)
    cfg = AppConfig()
    cfg.context.runs_dir = str(tmp_path / "runs")
    store = load_experience_store(cfg)
    assert store.path == path
    assert store.config is cfg.experience
    assert len(store.cards) == 5
