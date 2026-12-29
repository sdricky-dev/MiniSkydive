"""Tests for RoutineCompiler: candidate draft → lint → regression → human review → verified.

Spec references: failure-injection revision §7.4/§7.5 (gate pipeline, revisions audit),
experience §8 / §12 row 12 (promotion candidate consumed by the compiler, never
auto-verified), PRD-00 FR-202/FR-203 (draft → verified lifecycle).
"""
from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from skydive_agent.routines.compiler import (
    CANDIDATE_SCHEMA,
    CompilationResult,
    CompilerError,
    compile_candidate,
    publish_result,
)
from skydive_agent.routines.matcher import RoutineRouter
from skydive_agent.routines.schema import parse_script

NOW = datetime(2026, 12, 29, 12, 0, 0)


def _candidate(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "schema": CANDIDATE_SCHEMA,
        "status": "draft",
        "verified": False,
        "source_experience_id": "exp_20261220T120000_af0c79",
        "created_at": "2026-12-21 13:00:00",
        "goal_pattern": "整理下载目录里的发票",
        "aliases": ["整理发票"],
        "scope": {"apps": ["Finder"], "bundle_ids": [], "domains": [], "platform": "macos"},
        "preconditions": "",
        "steps": ["打开应用 Finder", "点击 发票筛选", "输入 发票", "按键 enter"],
        "do_not": [],
        "evidence": {"trace_ref": "", "events_idx": [1, 2], "frames": []},
        "confidence": 0.58,
        "success_streak": 2,
    }
    base.update(overrides)
    return base


def _write_candidate(tmp_path: Path, payload: dict[str, Any] | None = None) -> Path:
    path = tmp_path / "candidates" / "cand.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload or _candidate(), ensure_ascii=False), encoding="utf-8")
    return path


# ---------------------------------------------------------------------------
# candidate → script draft
# ---------------------------------------------------------------------------


def test_compile_candidate_builds_draft_script_and_passes_gates():
    result = compile_candidate(_candidate())

    assert isinstance(result, CompilationResult)
    assert result.routine_id == "exp-20261220t120000-af0c79"
    script = result.script
    assert script is not None
    assert script["schema"] == "routine.script/v1"
    assert script["id"] == result.routine_id
    assert script["version"] == 1
    assert script["status"] == "draft"
    assert script["triggers"] == ["整理下载目录里的发票"]
    assert script["on_failure"]["mode"] == "escalate"
    actions = [(s["kind"], s["action"], s["args"]) for s in script["steps"]]
    assert actions == [
        ("action", "open_app", {"text": "Finder"}),
        ("action", "click", {"anchor": "发票筛选"}),
        ("action", "type", {"text": "发票"}),
        ("action", "press", {"key": "enter"}),
    ]
    statuses = {g.name: g.status for g in result.gates}
    assert statuses == {"lint": "pass", "dry_run": "pass", "regression": "pass", "human_review": "pending"}
    assert result.verified is False


def test_compile_accepts_candidate_path_and_requires_the_candidate_schema(tmp_path: Path):
    path = _write_candidate(tmp_path)
    result = compile_candidate(path)
    assert result.verified is False
    assert result.gate("lint").passed is True

    with pytest.raises(CompilerError) as excinfo:
        compile_candidate({"schema": "routine.experience/v1", "id": "exp_x"})
    err = excinfo.value
    assert err.field == "schema"
    assert CANDIDATE_SCHEMA in (err.hint or "")


def test_compile_skips_overlay_noise_summaries():
    candidate = _candidate(steps=["打开应用 Finder", "绘制标记", "按住界面元素", "输入 abc"])
    result = compile_candidate(candidate)
    actions = [(s["action"], s["args"]) for s in result.script["steps"]]
    assert actions == [("open_app", {"text": "Finder"}), ("type", {"text": "abc"})]
    assert result.skipped_steps == ["绘制标记", "按住界面元素"]


def test_compile_fails_lint_when_no_step_can_be_compiled():
    result = compile_candidate(_candidate(steps=["绘制标记", "按住界面元素"]))
    lint = result.gate("lint")
    assert lint.status == "fail"
    assert any(f.get("code") == "NO_COMPILABLE_STEPS" for f in lint.findings)
    assert result.verified is False
    assert result.script["status"] == "draft"


def test_compile_places_goal_placeholders_into_params():
    candidate = _candidate(
        goal_pattern="打开b站搜索{keyword}并播放第{n}个视频",
        steps=["打开链接 bilibili.com", "输入 {keyword}", "按键 enter"],
    )
    result = compile_candidate(candidate)
    assert result.gate("lint").passed is True
    params = result.script["params"]
    assert set(params) == {"keyword", "n"}
    assert params["n"]["type"] == "int"
    assert params["keyword"]["type"] == "string"


# ---------------------------------------------------------------------------
# lint gate
# ---------------------------------------------------------------------------


def test_lint_gate_failure_blocks_verification_and_explains_why():
    candidate = _candidate(goal_pattern="打开")  # 2 chars → TRIGGER_TOO_SHORT
    result = compile_candidate(candidate, reviewer="human:ricky")
    lint = result.gate("lint")
    assert lint.status == "fail"
    finding = next(f for f in lint.findings if f["code"] == "TRIGGER_TOO_SHORT")
    assert finding["field"] == "triggers[0]"
    assert "至少 3" in finding["hint"]
    assert result.verified is False
    assert result.script["status"] == "draft"
    assert result.gate("human_review").status == "pending"


# ---------------------------------------------------------------------------
# regression gate
# ---------------------------------------------------------------------------


def test_regression_gate_compares_plan_actions_and_reports_diff():
    bad_case = {
        "schema": "routine.regression/v1",
        "id": "exp-20261220t120000-af0c79__happy",
        "routine_id": "exp-20261220t120000-af0c79",
        "kind": "golden_trace",
        "tags": ["happy"],
        "expect": {
            "final_status": "completed",
            "llm_calls": 0,
            "actions": ['open_app {"text": "Finder"}', 'type {"text": "咖啡"}'],
        },
    }
    result = compile_candidate(_candidate(), regression_cases=[bad_case])
    regression = result.gate("regression")
    assert regression.status == "fail"
    assert regression.detail
    diff = regression.findings[0]["diff"]
    assert any(d.get("expected") == 'type {"text": "咖啡"}' for d in diff)
    assert result.verified is False


def test_regression_gate_passes_with_matching_case():
    case = {
        "schema": "routine.regression/v1",
        "id": "case_happy",
        "routine_id": "exp-20261220t120000-af0c79",
        "kind": "golden_trace",
        "tags": ["happy"],
        "expect": {
            "final_status": "completed",
            "llm_calls": 0,
            "actions": [
                'open_app {"text": "Finder"}',
                'click {"anchor": "发票筛选"}',
                'type {"text": "发票"}',
                'press {"key": "enter"}',
            ],
        },
    }
    result = compile_candidate(_candidate(), regression_cases=[case])
    assert result.gate("regression").passed is True


def test_regression_gate_requires_a_happy_case_by_default():
    result = compile_candidate(_candidate(), regression_cases=[])
    regression = result.gate("regression")
    assert regression.status == "fail"
    assert any(f.get("code") == "REGRESSION_NO_CASES" for f in regression.findings)


def test_auto_generated_golden_case_records_compiled_actions():
    result = compile_candidate(_candidate())
    assert len(result.regression_cases) == 1
    case = result.regression_cases[0]
    assert case["schema"] == "routine.regression/v1"
    assert case["kind"] == "golden_trace"
    assert case["tags"] == ["happy"]
    assert case["routine_id"] == result.routine_id
    assert case["expect"]["final_status"] == "completed"
    assert case["expect"]["llm_calls"] == 0
    assert case["expect"]["actions"][0] == 'open_app {"text": "Finder"}'


# ---------------------------------------------------------------------------
# human review gate
# ---------------------------------------------------------------------------


def test_human_review_marks_script_verified_when_all_gates_pass():
    result = compile_candidate(_candidate(), reviewer="human:ricky")
    assert result.verified is True
    assert result.script["status"] == "verified"
    review = result.gate("human_review")
    assert review.status == "pass"
    assert "human:ricky" in (review.detail or "")
    assert "human:ricky" in json.dumps(result.to_dict(), ensure_ascii=False)


def test_high_risk_requires_confirm_flag():
    blocked = compile_candidate(_candidate(), reviewer="human:ricky", risk="high")
    assert blocked.verified is False
    review = blocked.gate("human_review")
    assert review.status == "fail"
    assert "--confirm-high-risk" in (review.detail or "")

    allowed = compile_candidate(
        _candidate(), reviewer="human:ricky", risk="high", confirm_high_risk=True
    )
    assert allowed.verified is True


def test_invalid_risk_level_is_rejected():
    with pytest.raises(CompilerError) as excinfo:
        compile_candidate(_candidate(), reviewer="human:ricky", risk="extreme")
    assert excinfo.value.field == "risk"


# ---------------------------------------------------------------------------
# publish
# ---------------------------------------------------------------------------


def test_publish_writes_script_cases_history_and_revisions(tmp_path: Path):
    out_dir = tmp_path / "routines"
    result = compile_candidate(_candidate(), reviewer="human:ricky", now=NOW)
    published = publish_result(result, out_dir=out_dir, actor="human:ricky", now=NOW)

    script_path = Path(published["script_path"])
    assert script_path == out_dir / f"{result.routine_id}.json"
    assert script_path.is_file()
    written = json.loads(script_path.read_text(encoding="utf-8"))
    assert written["status"] == "verified"
    assert written["schema"] == "routine.script/v1"

    history_path = Path(published["history_path"])
    assert history_path == out_dir / ".history" / result.routine_id / "v1.draft.json"
    assert history_path.is_file()
    assert json.loads(history_path.read_text(encoding="utf-8"))["status"] == "draft"

    assert published["case_paths"]
    case_path = Path(published["case_paths"][0])
    assert case_path.parent == out_dir / "tests" / result.routine_id
    assert json.loads(case_path.read_text(encoding="utf-8"))["schema"] == "routine.regression/v1"

    revisions = out_dir / f"{result.routine_id}.revisions.jsonl"
    entries = [json.loads(line) for line in revisions.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert [e["op"] for e in entries] == ["approve", "apply"]
    assert entries[0]["actor"] == "human:ricky"
    assert entries[0]["target_version"] == 1
    assert entries[0]["gate_results"]["lint"] == "pass"
    assert entries[0]["gate_results"]["regression"] == "pass"
    assert entries[1]["from_version"] == 0 and entries[1]["to_version"] == 1
    assert entries[1]["script_sha256"] == published["script_sha256"]


def test_publish_refuses_unverified_result(tmp_path: Path):
    result = compile_candidate(_candidate())  # human_review still pending
    with pytest.raises(CompilerError) as excinfo:
        publish_result(result, out_dir=tmp_path / "routines")
    err = excinfo.value
    assert "human_review" in (err.message + err.hint)
    assert not (tmp_path / "routines").exists() or not list((tmp_path / "routines").glob("*.json"))


# ---------------------------------------------------------------------------
# integration with promotion + router
# ---------------------------------------------------------------------------


def test_promotion_candidate_compiles_and_verified_script_routes(tmp_path: Path, ):
    from skydive_agent.context.experience_maintenance import write_routine_candidate
    from skydive_agent.context.experience_store import (
        ExperienceCard,
        ExperienceOutcome,
        ExperienceScope,
        ExperienceStats,
    )

    card = ExperienceCard(
        id="exp_promo_001",
        kind="success_playbook",
        created_at="2026-12-20 12:00:00",
        updated_at="2026-12-20 12:00:00",
        goal_pattern="整理下载目录里的发票",
        scope=ExperienceScope(apps=["Finder"], platform="macos"),
        outcome=ExperienceOutcome(result="success"),
        playbook=["打开应用 Finder", "点击 发票筛选", "输入 发票", "按键 enter"],
        stats=ExperienceStats(
            seen=2, success_after_hint=0, contradictions=0,
            last_used="2026-12-20 12:00:00", last_seen="2026-12-20 12:00:00",
            confidence=0.58, success_streak=2,
        ),
        status="promoted_to_routine",
        source="rule",
    )
    store_path = tmp_path / "runs" / "desktop" / "experiences" / "experiences.json"
    candidate_path = write_routine_candidate(store_path, card)
    candidate = json.loads(candidate_path.read_text(encoding="utf-8"))

    result = compile_candidate(candidate, reviewer="human:ricky")
    assert result.verified is True
    script = parse_script(result.script)
    router = RoutineRouter([script])
    match = router.match("整理下载目录里的发票")
    assert match is not None
    assert match.routine_id == result.routine_id

    # a draft (unreviewed) script never routes automatically
    draft = compile_candidate(candidate)
    assert RoutineRouter([parse_script(draft.script)]).match("整理下载目录里的发票") is None
