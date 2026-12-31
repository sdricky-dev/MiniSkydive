"""Tests for regression cases, fixture runner, coverage and verify gates.

Spec references: failure-injection §8 (RegressionCase / runner / coverage / golden),
§12 acceptance S13–S14.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from skydive_agent.config import RoutinesTestConfig
from skydive_agent.routines import regression as reg
from skydive_agent.routines.schema import parse_script
from skydive_agent.routines.store import RoutineStore, dump_yaml

GOAL = "打开计算器"


def _script_payload(
    steps: list[dict[str, Any]],
    *,
    sid: str = "calc-open",
    on_failure: dict[str, Any] | None = None,
    params: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "schema": "routine.script/v1",
        "id": sid,
        "version": 1,
        "status": "verified",
        "triggers": [GOAL],
        "params": dict(params or {}),
        "steps": steps,
        "on_failure": dict(on_failure or {"mode": "escalate"}),
    }


def _action(verb: str, args: dict[str, Any] | None = None) -> dict[str, Any]:
    return {"kind": "action", "action": verb, "args": dict(args or {})}


def _wait_for(expect: str, args: dict[str, Any], timeout_ms: int = 200) -> dict[str, Any]:
    return {"kind": "wait_for", "expect": expect, "args": dict(args), "timeout_ms": timeout_ms}


def _write_case(root: Path, routine_id: str, case_id: str, payload: dict[str, Any]) -> Path:
    directory = root / "tests" / routine_id
    directory.mkdir(parents=True, exist_ok=True)
    payload = {"schema": reg.CASE_SCHEMA, "id": case_id, "routine_id": routine_id, **payload}
    path = directory / f"{case_id}.yaml"
    path.write_text(dump_yaml(payload), encoding="utf-8")
    return path


def _write_manifest(root: Path, routine_id: str, name: str, manifest: dict[str, Any]) -> str:
    package_rel = f"routines/tests/{routine_id}/fixtures/{name}"
    package = root / "tests" / routine_id / "fixtures" / name
    package.mkdir(parents=True, exist_ok=True)
    (package / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    return package_rel


def _store_with_script(tmp_path: Path, payload: dict[str, Any]) -> tuple[RoutineStore, Any]:
    root = tmp_path / "routines"
    store = RoutineStore(root)
    store.save(payload)
    return store, store.load(payload["id"])


def _happy_manifest() -> dict[str, Any]:
    return {
        "initial_frame": {"seq": 1, "width": 1280, "height": 800},
        "frames": [{"seq": 2, "width": 1280, "height": 800}],
        "focus": {"app": "Calculator", "window": {"app": "Calculator", "title": "Calculator", "bounds": [0, 0, 800, 600]}},
        "ocr": {"1": [{"text": "搜索", "bbox": [380, 280, 420, 310], "confidence": 0.99}]},
        "clock": 1000,
    }


# ---------------------------------------------------------------------------
# fixture runner
# ---------------------------------------------------------------------------


def test_run_fixture_happy_case(tmp_path: Path) -> None:
    store, script = _store_with_script(
        tmp_path,
        _script_payload(
            [
                _action("open_app", {"text": "计算器"}),
                _wait_for("app_frontmost", {"app": "Calculator"}, timeout_ms=300),
            ]
        ),
    )
    pkg = _write_manifest(store.root, script.id, "happy", _happy_manifest())
    _write_case(
        store.root,
        script.id,
        f"{script.id}__happy",
        {
            "kind": "fixture",
            "tags": ["happy"],
            "fixture": {"package": pkg, "manifest": "manifest.json"},
            "expect": {
                "final_status": "completed",
                "llm_calls": 0,
                "divergences": 0,
                "actions": ['open_app {"text": "计算器"}'],
                "events_must_include": ["routine.started", "routine.step", "routine.completed"],
                "events_must_exclude": ["routine.escalated", "routine.assert_failed"],
            },
        },
    )
    cases = reg.discover_cases(store.root, script.id)
    assert len(cases) == 1
    suite = reg.run_suite(cases, script, routines_root=store.root)
    assert suite["schema"] == reg.RESULT_SCHEMA
    assert suite["summary"] == {"total": 1, "passed": 1, "failed": 0, "errors": 0, "skipped": 0}
    case_result = suite["cases"][0]
    assert case_result["status"] == "pass" and case_result["diff"] == []
    assert case_result["final_status"] == "completed" and case_result["llm_calls"] == 0
    assert case_result["divergences"] == 0 and case_result["actions"] == ['open_app {"text": "计算器"}']
    # only happy is present → coverage is missing other required types
    assert suite["coverage"]["required_types_present"] is False
    assert reg.suite_exit_code(suite) == 3


def test_run_fixture_locator_fallback_injection_targets_tier2(tmp_path: Path) -> None:
    store, script = _store_with_script(
        tmp_path,
        _script_payload(
            [
                _wait_for(
                    "text_appears",
                    {"text": "搜索", "window": "Calculator", "rel": [0.5, 0.5]},
                    timeout_ms=400,
                )
            ]
        ),
    )
    pkg = _write_manifest(store.root, script.id, "tier", _happy_manifest())
    _write_case(
        store.root,
        script.id,
        f"{script.id}__locator_fallback",
        {
            "kind": "fixture",
            "tags": ["locator_fallback"],
            "fixture": {"package": pkg, "manifest": "manifest.json"},
            "inject": [
                {
                    "id": "inj-tier1",
                    "match": {"routine_id": script.id, "step": 1, "kind": "wait_for"},
                    "inject": {"at": "locator", "behavior": "tier_miss", "tier": 1},
                    "times": 1,
                }
            ],
            "expect": {
                "final_status": "completed",
                "divergences": 0,
                "target_tiers": {"1": 2},
                "events_must_include": ["routine.step", "routine.injection_applied"],
                "events_must_exclude": ["routine.escalated", "routine.assert_failed"],
            },
        },
    )
    case = reg.discover_cases(store.root, script.id)[0]
    result = reg.run_case(
        case,
        script,
        routines_root=store.root,
        test_cfg=RoutinesTestConfig(allow_failure_injection=True),
    )
    assert result["status"] == "pass", result
    assert result["final_status"] == "completed"
    assert result["target_tiers"] == {"1": 2}
    assert "routine.injection_applied" in result["events"]
    assert result["divergences"] == 0


def test_run_fixture_failure_fallback_creates_divergence(tmp_path: Path) -> None:
    store, script = _store_with_script(
        tmp_path,
        _script_payload([_wait_for("app_frontmost", {"app": "Calculator"}, timeout_ms=30)]),
    )
    manifest = _happy_manifest()
    manifest["focus"]["app"] = "Finder"  # app_frontmost will never match
    pkg = _write_manifest(store.root, script.id, "fallback", manifest)
    _write_case(
        store.root,
        script.id,
        f"{script.id}__failure_fallback",
        {
            "kind": "fixture",
            "tags": ["failure_fallback"],
            "fixture": {"package": pkg, "manifest": "manifest.json"},
            "expect": {
                "final_status": "escalated",
                "llm_calls": 1,
                "divergences": 1,
                "events_must_include": [
                    "routine.assert_failed",
                    "routine.divergence",
                    "routine.escalated",
                    "routine.divergence_resolved",
                ],
            },
        },
    )
    case = reg.discover_cases(store.root, script.id)[0]
    result = reg.run_case(case, script, routines_root=store.root)
    assert result["status"] == "pass", result
    assert result["final_status"] == "escalated"
    assert result["llm_calls"] == 1 and result["divergences"] == 1


def test_run_fixture_budget_injection_fails_with_divergence(tmp_path: Path) -> None:
    store, script = _store_with_script(
        tmp_path,
        _script_payload([_action("open_app", {"text": "计算器"})], on_failure={"mode": "abort"}),
    )
    pkg = _write_manifest(store.root, script.id, "budget", _happy_manifest())
    _write_case(
        store.root,
        script.id,
        f"{script.id}__budget",
        {
            "kind": "fixture",
            "tags": ["budget"],
            "fixture": {"package": pkg, "manifest": "manifest.json"},
            "inject": [
                {
                    "id": "inj-budget",
                    "match": {"routine_id": script.id},
                    "inject": {"at": "budget", "behavior": "force_exceeded", "kind": "steps"},
                    "times": 1,
                }
            ],
            "expect": {
                "final_status": "failed",
                "llm_calls": 0,
                "divergences": 1,
                "events_must_include": ["routine.injection_applied", "routine.budget_exceeded", "routine.failed"],
                "events_must_exclude": ["routine.escalated"],
            },
        },
    )
    case = reg.discover_cases(store.root, script.id)[0]
    result = reg.run_case(
        case, script, routines_root=store.root, test_cfg=RoutinesTestConfig(allow_failure_injection=True)
    )
    assert result["status"] == "pass", result
    assert result["final_status"] == "failed" and result["divergences"] == 1


def test_run_fixture_cancellation_has_no_divergence(tmp_path: Path) -> None:
    store, script = _store_with_script(
        tmp_path,
        _script_payload([_wait_for("app_frontmost", {"app": "Calculator"}, timeout_ms=5000)]),
    )
    manifest = _happy_manifest()
    manifest["focus"]["app"] = "Finder"
    manifest["cancel_after_ms"] = 20
    pkg = _write_manifest(store.root, script.id, "cancel", manifest)
    _write_case(
        store.root,
        script.id,
        f"{script.id}__cancellation",
        {
            "kind": "fixture",
            "tags": ["cancellation"],
            "fixture": {"package": pkg, "manifest": "manifest.json"},
            "expect": {
                "final_status": "cancelled",
                "llm_calls": 0,
                "divergences": 0,
                "events_must_include": ["routine.cancelled"],
                "events_must_exclude": ["routine.divergence", "routine.escalated"],
            },
        },
    )
    case = reg.discover_cases(store.root, script.id)[0]
    result = reg.run_case(case, script, routines_root=store.root)
    assert result["status"] == "pass", result
    assert result["final_status"] == "cancelled" and result["divergences"] == 0


def test_fixture_expectation_mismatch_reports_diff(tmp_path: Path) -> None:
    store, script = _store_with_script(
        tmp_path, _script_payload([_action("open_app", {"text": "计算器"})])
    )
    pkg = _write_manifest(store.root, script.id, "mismatch", _happy_manifest())
    _write_case(
        store.root,
        script.id,
        f"{script.id}__mismatch",
        {
            "kind": "fixture",
            "tags": ["happy"],
            "fixture": {"package": pkg, "manifest": "manifest.json"},
            "expect": {"final_status": "completed", "actions": ["click 1 1"], "llm_calls": 0, "divergences": 0},
        },
    )
    case = reg.discover_cases(store.root, script.id)[0]
    result = reg.run_case(case, script, routines_root=store.root)
    assert result["status"] == "fail"
    assert any(item["path"] == "actions[0]" for item in result["diff"])


# ---------------------------------------------------------------------------
# coverage + verify
# ---------------------------------------------------------------------------


def test_coverage_lists_missing_types_with_templates(tmp_path: Path) -> None:
    script = parse_script(
        _script_payload(
            [
                _wait_for("text_appears", {"text": "搜索", "window": "Calculator", "rel": [0.5, 0.5]}, timeout_ms=100),
            ],
            params={"api_key": {"type": "string", "secret": True}},
        )
    )
    required = reg.required_case_types(script)
    assert {"happy", "locator_fallback", "failure_fallback", "budget", "cancellation", "secret_redaction", "trigger_hygiene"} <= set(required)
    coverage = reg.check_coverage([], script)
    assert coverage["required_types_present"] is False
    missing_types = {item["type"] for item in coverage["missing"]}
    assert missing_types == set(required)
    for item in coverage["missing"]:
        assert item["hint"] and item["template"]["schema"] == reg.CASE_SCHEMA
        assert item["template"]["routine_id"] == script.id

    # abort-mode scripts require failure_abort instead of failure_fallback
    abort_script = parse_script(
        _script_payload([_action("open_app", {"text": "计算器"})], on_failure={"mode": "abort"})
    )
    abort_required = reg.required_case_types(abort_script)
    assert "failure_abort" in abort_required and "failure_fallback" not in abort_required


def test_verify_gates_pass_and_exit_code_3_for_missing_coverage(tmp_path: Path) -> None:
    store, script = _store_with_script(
        tmp_path, _script_payload([_action("open_app", {"text": "计算器"})])
    )
    pkg = _write_manifest(store.root, script.id, "verify", _happy_manifest())
    # one happy case only → lint/dry_run/regression pass, coverage fails
    _write_case(
        store.root,
        script.id,
        f"{script.id}__happy",
        {
            "kind": "fixture",
            "tags": ["happy"],
            "fixture": {"package": pkg, "manifest": "manifest.json"},
            "expect": {"final_status": "completed", "llm_calls": 0, "divergences": 0, "actions": ['open_app {"text": "计算器"}']},
        },
    )
    result = reg.run_verify(store, script.id)
    gate_status = {gate["name"]: gate["status"] for gate in result["gates"]}
    assert gate_status["lint"] == "pass" and gate_status["dry_run"] == "pass"
    assert gate_status["regression"] == "pass" and gate_status["coverage"] == "fail"
    assert result["passed"] is False and result["exit_code"] == 3
    cov_gate = next(g for g in result["gates"] if g["name"] == "coverage")
    assert all("template" in f for f in cov_gate["findings"])

    # tag the same happy case with every required type → coverage passes, verify passes
    required = reg.required_case_types(script)
    _write_case(
        store.root,
        script.id,
        f"{script.id}__happy",
        {
            "kind": "fixture",
            "tags": required,
            "fixture": {"package": pkg, "manifest": "manifest.json"},
            "expect": {"final_status": "completed", "llm_calls": 0, "divergences": 0, "actions": ['open_app {"text": "计算器"}']},
        },
    )
    result2 = reg.run_verify(store, script.id)
    assert result2["passed"] is True and result2["exit_code"] == 0, result2


def test_update_golden_only_for_completed_golden_cases(tmp_path: Path) -> None:
    store, script = _store_with_script(
        tmp_path, _script_payload([_action("open_app", {"text": "计算器"})])
    )
    pkg = _write_manifest(store.root, script.id, "golden", _happy_manifest())
    wrong_path = _write_case(
        store.root,
        script.id,
        f"{script.id}__golden_wrong",
        {
            "kind": "golden_trace",
            "tags": ["happy"],
            "fixture": {"package": pkg, "manifest": "manifest.json"},
            "expect": {"final_status": "completed", "actions": ["click 1 1"], "llm_calls": 0, "divergences": 0},
        },
    )
    case = reg.load_case(wrong_path)
    result = reg.run_case(case, script, routines_root=store.root)
    assert result["status"] == "fail"
    with pytest.raises(reg.RegressionError) as excinfo:
        reg.update_golden(case, result)
    assert "未通过" in excinfo.value.message

    ok_path = _write_case(
        store.root,
        script.id,
        f"{script.id}__golden_ok",
        {
            "kind": "golden_trace",
            "tags": ["happy"],
            "fixture": {"package": pkg, "manifest": "manifest.json"},
            "expect": {"final_status": "completed", "actions": ['open_app {"text": "计算器"}'], "llm_calls": 0, "divergences": 0},
        },
    )
    ok_case = reg.load_case(ok_path)
    ok_result = reg.run_case(ok_case, script, routines_root=store.root)
    assert ok_result["status"] == "pass"
    updated = reg.update_golden(ok_case, ok_result, reason="重新录制")
    assert updated.expect["actions"] == ['open_app {"text": "计算器"}']
    assert "update_note" in updated.raw

    fixture_path = _write_case(
        store.root,
        script.id,
        f"{script.id}__fixture_fixed",
        {
            "kind": "fixture",
            "tags": ["happy"],
            "fixture": {"package": pkg, "manifest": "manifest.json"},
            "expect": {"final_status": "completed", "actions": ['open_app {"text": "计算器"}'], "llm_calls": 0, "divergences": 0},
        },
    )
    fixture_case = reg.load_case(fixture_path)
    fixture_result = reg.run_case(fixture_case, script, routines_root=store.root)
    with pytest.raises(reg.RegressionError) as excinfo2:
        reg.update_golden(fixture_case, fixture_result)
    assert "golden_trace" in excinfo2.value.message


def test_case_validation_errors_have_field_and_hint() -> None:
    with pytest.raises(reg.RegressionError) as excinfo:
        reg.parse_case({"schema": reg.CASE_SCHEMA, "routine_id": "r", "kind": "fixture", "fixture": {}})
    assert excinfo.value.field == "id"

    with pytest.raises(reg.RegressionError) as excinfo2:
        reg.parse_case({"schema": reg.CASE_SCHEMA, "id": "c", "routine_id": "r", "kind": "fixture"})
    assert excinfo2.value.field == "fixture"

    with pytest.raises(reg.RegressionError) as excinfo3:
        reg.parse_case({"schema": reg.CASE_SCHEMA, "id": "c", "routine_id": "r", "kind": "nope"})
    assert excinfo3.value.field == "kind"
