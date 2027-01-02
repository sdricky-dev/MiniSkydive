"""Tests for revision proposals, gates, rollback and quarantine.

Spec references: failure-injection §7 (proposal format / whitelist / risk / gates /
rollback / quarantine) and §12 acceptance S8–S12.
"""
from __future__ import annotations

import asyncio
import json
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from skydive_agent.agent.runtime import SkyDiveRuntime
from skydive_agent.audio.asr import MockASR
from skydive_agent.config import AppConfig
from skydive_agent.routines import regression as reg
from skydive_agent.routines import revision as rev
from skydive_agent.routines.schema import parse_script
from skydive_agent.routines.store import RoutineStore, dump_yaml

GOAL = "打开计算器"


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def _action(verb: str, args: dict[str, Any] | None = None) -> dict[str, Any]:
    return {"kind": "action", "action": verb, "args": dict(args or {})}


def _wait_for(expect: str = "app_frontmost", args: dict[str, Any] | None = None, timeout_ms: int = 300) -> dict[str, Any]:
    return {
        "kind": "wait_for",
        "expect": expect,
        "args": dict(args or {"app": "Calculator"}),
        "timeout_ms": timeout_ms,
    }


def _payload(
    steps: list[dict[str, Any]],
    *,
    sid: str = "calc-open",
    version: int = 1,
    status: str = "verified",
    on_failure: dict[str, Any] | None = None,
    params: dict[str, Any] | None = None,
    triggers: list[str] | None = None,
) -> dict[str, Any]:
    return {
        "schema": "routine.script/v1",
        "id": sid,
        "version": version,
        "status": status,
        "triggers": list(triggers or [GOAL]),
        "params": dict(params or {}),
        "steps": steps,
        "on_failure": dict(on_failure or {"mode": "escalate"}),
    }


def _store(tmp_path: Path, payload: dict[str, Any] | None = None) -> tuple[RoutineStore, str]:
    root = tmp_path / "routines"
    store = RoutineStore(root)
    if payload is not None:
        store.save(payload)
    return store, payload["id"] if payload else "calc-open"


def _happy_manifest() -> dict[str, Any]:
    return {
        "initial_frame": {"seq": 1, "width": 1280, "height": 800},
        "frames": [{"seq": 2, "width": 1280, "height": 800}],
        "focus": {"app": "Calculator", "window": {"app": "Calculator", "title": "Calculator", "bounds": [0, 0, 800, 600]}},
        "ocr": {"1": [{"text": "搜索", "bbox": [380, 280, 420, 310], "confidence": 0.99}]},
        "clock": 1000,
    }


def _write_case(root: Path, routine_id: str, case_id: str, *, expect: dict[str, Any] | None = None, tags: list[str] | None = None) -> Path:
    directory = root / "tests" / routine_id
    directory.mkdir(parents=True, exist_ok=True)
    package_rel = f"routines/tests/{routine_id}/fixtures/{case_id}"
    package = root / "tests" / routine_id / "fixtures" / case_id
    package.mkdir(parents=True, exist_ok=True)
    (package / "manifest.json").write_text(json.dumps(_happy_manifest(), ensure_ascii=False, indent=2), encoding="utf-8")
    payload = {
        "schema": reg.CASE_SCHEMA,
        "id": f"{routine_id}__{case_id}",
        "routine_id": routine_id,
        "kind": "fixture",
        "tags": list(tags or ["happy"]),
        "fixture": {"package": package_rel, "manifest": "manifest.json"},
        "expect": dict(expect or {"final_status": "completed", "llm_calls": 0, "divergences": 0}),
    }
    path = directory / f"{case_id}.yaml"
    path.write_text(dump_yaml(payload), encoding="utf-8")
    return path


def _revisions(root: Path, routine_id: str) -> list[dict[str, Any]]:
    path = root / f"{routine_id}.revisions.jsonl"
    if not path.is_file():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


# ---------------------------------------------------------------------------
# proposal creation / validation
# ---------------------------------------------------------------------------


def test_create_proposal_low_risk_and_storage(tmp_path: Path) -> None:
    store, sid = _store(tmp_path, _payload([_action("open_app", {"text": "计算器"}), _wait_for(timeout_ms=300)]))
    proposal = rev.create_proposal(
        store.root,
        sid,
        changes=[{"path": "steps[1].timeout_ms", "op": "replace", "before": 300, "after": 500, "reason": "首屏变慢"}],
        source="manual",
        summary="放宽等待",
        proposed_by="human",
    )
    assert proposal.proposal_id == f"rev_{sid}_0001"
    assert proposal.status == "open"
    assert proposal.risk == "low"
    assert proposal.base_version == 1 and proposal.target_version == 2
    assert proposal.base_sha256
    path = rev.find_proposal_path(store.root, proposal.proposal_id)
    assert path == store.root / f"{sid}.proposals" / f"{proposal.proposal_id}.yaml"
    loaded = rev.load_proposal(store.root, proposal.proposal_id)
    assert loaded.changes[0]["after"] == 500
    assert [p.proposal_id for p in rev.list_proposals(store.root, sid)] == [proposal.proposal_id]
    # next id increments
    second = rev.create_proposal(
        store.root,
        sid,
        changes=[{"path": "steps[1].timeout_ms", "op": "replace", "before": 300, "after": 700, "reason": "再放宽"}],
    )
    assert second.proposal_id == f"rev_{sid}_0002"


def test_create_proposal_rejects_bad_paths_noops_and_forbidden(tmp_path: Path) -> None:
    store, sid = _store(
        tmp_path,
        _payload(
            [_action("open_app", {"text": "计算器"}), _wait_for(timeout_ms=300)],
            on_failure={"mode": "escalate", "max_llm_fallbacks": 1},
        ),
    )
    with pytest.raises(rev.RevisionError) as excinfo:
        rev.create_proposal(store.root, sid, changes=[{"path": "steps[9].timeout_ms", "op": "replace", "after": 1}])
    assert excinfo.value.code == "VALIDATION_ERROR" and excinfo.value.field == "changes[].path"

    with pytest.raises(rev.RevisionError) as noop:
        rev.create_proposal(store.root, sid, changes=[{"path": "steps[1].timeout_ms", "op": "replace", "after": 300}])
    assert noop.value.code == "VALIDATION_ERROR" and "script_sha256" in noop.value.message

    with pytest.raises(rev.RevisionError) as meta:
        rev.create_proposal(store.root, sid, changes=[{"path": "version", "op": "replace", "after": 2}])
    assert meta.value.code == "FORBIDDEN" and "version" in meta.value.message

    with pytest.raises(rev.RevisionError) as fallback:
        rev.create_proposal(
            store.root,
            sid,
            changes=[{"path": "on_failure.max_llm_fallbacks", "op": "replace", "before": 1, "after": 2}],
        )
    assert fallback.value.code == "FORBIDDEN" and "max_llm_fallbacks" in fallback.value.message

    with pytest.raises(rev.RevisionError) as bad_op:
        rev.create_proposal(store.root, sid, changes=[{"path": "steps[1].timeout_ms", "op": "move", "after": 1}])
    assert bad_op.value.code == "VALIDATION_ERROR" and bad_op.value.field == "changes[].op"


def test_forbidden_remove_all_assertions(tmp_path: Path) -> None:
    store, sid = _store(tmp_path, _payload([_wait_for(timeout_ms=300)]))
    with pytest.raises(rev.RevisionError) as excinfo:
        rev.create_proposal(
            store.root,
            sid,
            changes=[
                {
                    "path": "steps",
                    "op": "replace",
                    "after": [_action("open_app", {"text": "计算器"})],
                    "reason": "去掉断言",
                }
            ],
        )
    assert excinfo.value.code == "FORBIDDEN"
    assert "断言" in excinfo.value.message


def test_risk_classification_and_overall_risk() -> None:
    assert rev.classify_change_risk({"path": "steps[0].target.rel", "op": "replace"}) == "low"
    assert rev.classify_change_risk({"path": "steps[0].timeout_ms", "op": "replace"}) == "low"
    assert rev.classify_change_risk({"path": "params.keyword.default", "op": "replace"}) == "medium"
    assert rev.classify_change_risk({"path": "triggers[]", "op": "add"}) == "medium"
    assert rev.classify_change_risk({"path": "on_failure.mode", "op": "replace"}) == "high"
    assert rev.classify_change_risk({"path": "steps[0].args.secret_ref", "op": "replace"}) == "high"
    assert rev.classify_change_risk(
        {"path": "steps[]", "op": "add", "after": [{"kind": "action", "action": "press"}]}
    ) == "high"
    assert rev.classify_change_risk(
        {"path": "steps[]", "op": "add", "after": [{"kind": "wait_for", "expect": "app_frontmost", "args": {}}]}
    ) == "low"
    assert rev.overall_risk(
        [
            {"path": "steps[0].timeout_ms", "op": "replace"},
            {"path": "params.keyword.default", "op": "replace"},
        ]
    ) == "medium"


def test_validate_proposal_payload_errors() -> None:
    base = {
        "schema": rev.PROPOSAL_SCHEMA,
        "proposal_id": "rev_x_0001",
        "routine_id": "x",
        "base_version": 1,
        "base_sha256": "abc",
        "target_version": 2,
        "source": "manual",
        "status": "open",
        "changes": [{"path": "steps[0].timeout_ms", "op": "replace", "after": 1}],
    }
    rev.validate_proposal_payload(base)
    with pytest.raises(rev.RevisionError) as excinfo:
        rev.validate_proposal_payload({**base, "schema": "nope"})
    assert excinfo.value.field == "schema"
    with pytest.raises(rev.RevisionError) as excinfo2:
        rev.validate_proposal_payload({**base, "target_version": 1})
    assert excinfo2.value.field == "target_version"
    with pytest.raises(rev.RevisionError) as excinfo3:
        rev.validate_proposal_payload({**base, "status": "weird"})
    assert excinfo3.value.field == "status"
    with pytest.raises(rev.RevisionError) as excinfo4:
        rev.validate_proposal_payload({**base, "changes": []})
    assert excinfo4.value.field == "changes"


def test_propose_from_divergence_derives_wait_timeout_and_redacts(tmp_path: Path) -> None:
    store, sid = _store(tmp_path, _payload([_action("open_app", {"text": "计算器"}), _wait_for(timeout_ms=3000)]))
    divergence = {
        "divergence_id": "div_20261222T141530_a1b2c3",
        "failure": {"code": "ASSERT_TIMEOUT", "step": 2, "step_kind": "wait_for"},
        "resolution": {"llm_outcome": "completed", "secret": "CANARY-123", "actions": ["click 10 10"]},
    }
    proposal = rev.propose_from_divergence(store.root, sid, divergence, now=datetime(2026, 12, 22, 14, 30, 5))
    assert proposal.source == "divergence" and proposal.proposed_by == "rule"
    assert proposal.risk == "low"
    assert proposal.divergence_refs == ["div_20261222T141530_a1b2c3"]
    assert proposal.changes[0]["path"] == "steps[1].timeout_ms"
    assert proposal.changes[0]["before"] == 3000 and proposal.changes[0]["after"] == 5000
    assert proposal.evidence.get("secret") == "***"
    assert "CANARY-123" not in json.dumps(proposal.to_dict(), ensure_ascii=False)
    # dedupe by divergence id merges refs instead of creating a second proposal
    merged = rev.propose_from_divergence(store.root, sid, divergence)
    assert merged.proposal_id == proposal.proposal_id
    assert len(rev.list_proposals(store.root, sid)) == 1
    # non-wait_for failures need explicit changes
    bad = {
        "divergence_id": "div_other",
        "failure": {"code": "ACTION_ERROR", "step": 1, "step_kind": "action"},
        "resolution": {"llm_outcome": "failed"},
    }
    with pytest.raises(rev.RevisionError) as excinfo:
        rev.propose_from_divergence(store.root, sid, bad)
    assert excinfo.value.field == "changes" and "显式传入 changes" in excinfo.value.hint


# ---------------------------------------------------------------------------
# gates / approve / apply / reject
# ---------------------------------------------------------------------------


def test_approve_low_risk_runs_gates_and_applies(tmp_path: Path) -> None:
    store, sid = _store(tmp_path, _payload([_action("open_app", {"text": "计算器"}), _wait_for(timeout_ms=300)]))
    _write_case(store.root, sid, "happy")
    proposal = rev.create_proposal(
        store.root,
        sid,
        changes=[{"path": "steps[1].timeout_ms", "op": "replace", "before": 300, "after": 500, "reason": "放宽"}],
        source="manual",
    )
    result = rev.approve_proposal(store.root, proposal.proposal_id, actor="human:ricky", now=datetime(2026, 12, 22, 14, 41, 2))
    assert result["applied"] is True and result["version"] == 2
    assert result["proposal"]["status"] == "applied"
    gates = result["proposal"]["gates"]
    assert gates["lint"] == "pass" and gates["dry_run"] == "pass" and gates["regression"] == "pass"
    assert gates["human_review"] == "pass"
    current = store.load(sid)
    assert current.version == 2 and current.status == "verified"
    assert store.load(sid).raw["steps"][1]["timeout_ms"] == 500
    assert (store.root / ".history" / sid / "v1.yaml").is_file()
    log = _revisions(store.root, sid)
    assert [entry["op"] for entry in log] == ["approve", "apply"]
    assert log[0]["gate_results"]["regression"] == "pass"
    assert log[1]["from_version"] == 1 and log[1]["to_version"] == 2
    # applied proposals cannot be approved again
    with pytest.raises(rev.RevisionError) as excinfo:
        rev.approve_proposal(store.root, proposal.proposal_id)
    assert excinfo.value.code == "CONFLICT"


def test_apply_rejects_conflict_when_script_changed(tmp_path: Path) -> None:
    store, sid = _store(tmp_path, _payload([_action("open_app", {"text": "计算器"}), _wait_for(timeout_ms=300)]))
    proposal = rev.create_proposal(
        store.root,
        sid,
        changes=[{"path": "steps[1].timeout_ms", "op": "replace", "before": 300, "after": 500}],
    )
    # someone edits the active script to v2 before approval
    store.save(
        _payload([_action("open_app", {"text": "计算器"}), _wait_for(timeout_ms=9999)], version=2),
        archive=True,
    )
    with pytest.raises(rev.RevisionError) as excinfo:
        rev.approve_proposal(store.root, proposal.proposal_id)
    assert excinfo.value.code == "CONFLICT" and excinfo.value.field == "base_sha256"
    current = store.load(sid)
    assert current.version == 2 and current.raw["steps"][1]["timeout_ms"] == 9999
    assert rev.load_proposal(store.root, proposal.proposal_id).status == "open"


def test_apply_after_approve_detects_late_conflict(tmp_path: Path) -> None:
    store, sid = _store(tmp_path, _payload([_action("open_app", {"text": "计算器"}), _wait_for(timeout_ms=300)]))
    _write_case(store.root, sid, "happy")
    proposal = rev.create_proposal(
        store.root,
        sid,
        changes=[{"path": "steps[1].timeout_ms", "op": "replace", "before": 300, "after": 500}],
    )
    approved = rev.approve_proposal(store.root, proposal.proposal_id, apply=False)
    assert approved["applied"] is False and approved["proposal"]["status"] == "approved"
    store.save(
        _payload([_action("open_app", {"text": "计算器"}), _wait_for(timeout_ms=9999)], version=2),
        archive=True,
    )
    with pytest.raises(rev.RevisionError) as excinfo:
        rev.apply_proposal(store.root, proposal.proposal_id)
    assert excinfo.value.code == "CONFLICT"
    assert store.load(sid).raw["steps"][1]["timeout_ms"] == 9999


def test_high_risk_requires_confirm_high_risk(tmp_path: Path) -> None:
    store, sid = _store(tmp_path, _payload([_action("open_app", {"text": "计算器"}), _wait_for(timeout_ms=300)]))
    _write_case(store.root, sid, "happy")
    proposal = rev.create_proposal(
        store.root,
        sid,
        changes=[
            {
                "path": "steps[]",
                "op": "add",
                "after": [{"kind": "action", "action": "press", "args": {"key": "enter"}}],
                "reason": "新增回车动作",
            }
        ],
        source="manual",
        proposed_by="human",
    )
    assert proposal.risk == "high"
    with pytest.raises(rev.RevisionError) as excinfo:
        rev.approve_proposal(store.root, proposal.proposal_id)
    assert excinfo.value.code == "APPROVAL_REQUIRED"
    assert excinfo.value.exit_code == 4
    assert store.load(sid).version == 1
    result = rev.approve_proposal(store.root, proposal.proposal_id, confirm_high_risk=True, actor="human:ricky")
    assert result["applied"] is True and result["version"] == 2
    current = store.load(sid)
    assert len(current.raw["steps"]) == 3 and current.raw["steps"][2]["action"] == "press"


def test_gate_failure_keeps_script_and_proposal_open(tmp_path: Path) -> None:
    store, sid = _store(tmp_path, _payload([_action("open_app", {"text": "计算器"}), _wait_for(timeout_ms=300)]))
    # no regression cases → regression gate fails
    proposal = rev.create_proposal(
        store.root,
        sid,
        changes=[{"path": "steps[1].timeout_ms", "op": "replace", "before": 300, "after": 500}],
    )
    with pytest.raises(rev.RevisionError) as excinfo:
        rev.approve_proposal(store.root, proposal.proposal_id)
    assert excinfo.value.code == "GATE_FAILED" and excinfo.value.field == "gates"
    loaded = rev.load_proposal(store.root, proposal.proposal_id)
    assert loaded.status == "open" and loaded.gates["regression"] == "fail"
    assert store.load(sid).version == 1


def test_reject_proposal(tmp_path: Path) -> None:
    store, sid = _store(tmp_path, _payload([_action("open_app", {"text": "计算器"}), _wait_for(timeout_ms=300)]))
    proposal = rev.create_proposal(
        store.root,
        sid,
        changes=[{"path": "steps[1].timeout_ms", "op": "replace", "before": 300, "after": 500}],
    )
    rejected = rev.reject_proposal(store.root, proposal.proposal_id, actor="human:ricky", note="不需要")
    assert rejected.status == "rejected"
    with pytest.raises(rev.RevisionError) as excinfo:
        rev.approve_proposal(store.root, proposal.proposal_id)
    assert excinfo.value.code == "CONFLICT"


# ---------------------------------------------------------------------------
# rollback (S12)
# ---------------------------------------------------------------------------


def test_rollback_creates_new_version_with_audit(tmp_path: Path) -> None:
    store, sid = _store(tmp_path, _payload([_action("open_app", {"text": "计算器"}), _wait_for(timeout_ms=300)], version=1))
    store.save(_payload([_action("open_app", {"text": "计算器"}), _wait_for(timeout_ms=500)], version=2), archive=True)
    store.save(_payload([_action("open_app", {"text": "计算器"}), _wait_for(timeout_ms=700)], version=3), archive=True)
    # a failing regression case blocks rollback
    bad_case = _write_case(store.root, sid, "happy", expect={"final_status": "failed", "llm_calls": 0, "divergences": 0})
    with pytest.raises(rev.RevisionError) as blocked:
        rev.rollback_routine(store.root, sid, 2)
    assert blocked.value.code == "GATE_FAILED" and blocked.value.field == "regression"
    assert store.load(sid).version == 3
    # fix the case → rollback creates v4 (never reuses old numbers) with v2 content
    bad_case.unlink()
    _write_case(store.root, sid, "happy")
    result = rev.rollback_routine(store.root, sid, 2, actor="human:ricky")
    assert result["from_version"] == 3 and result["to_version"] == 2 and result["new_version"] == 4
    current = store.load(sid)
    assert current.version == 4 and current.status == "verified"
    assert current.raw["steps"][1]["timeout_ms"] == 500
    assert (store.root / ".history" / sid / "v2.yaml").is_file()
    assert (store.root / ".history" / sid / "v3.yaml").is_file()
    log = _revisions(store.root, sid)
    assert any(entry["op"] == "rollback" and entry["new_version"] == 4 for entry in log)
    # invalid targets
    with pytest.raises(rev.RevisionError) as same:
        rev.rollback_plan(store.root, sid, 4)
    assert same.value.code == "VALIDATION_ERROR"
    with pytest.raises(rev.RevisionError) as missing:
        rev.rollback_plan(store.root, sid, 99)
    assert missing.value.code == "NOT_FOUND"


# ---------------------------------------------------------------------------
# quarantine / reinstate (S11)
# ---------------------------------------------------------------------------


def test_record_run_outcome_quarantines_after_three_consecutive_failures(tmp_path: Path) -> None:
    store, sid = _store(tmp_path, _payload([_action("open_app", {"text": "计算器"}), _wait_for(timeout_ms=300)]))
    assert rev.record_run_outcome(store.root, sid, 1, outcome="failed")["quarantined"] is False
    assert rev.record_run_outcome(store.root, sid, 1, outcome="llm_fallback_failed")["quarantined"] is False
    assert store.load(sid).status == "verified"
    third = rev.record_run_outcome(store.root, sid, 1, outcome="failed", now=datetime(2026, 12, 22, 15, 2, 11))
    assert third["quarantined"] is True and third["consecutive_failures"] == 3
    assert "3 consecutive failures" in third["reason"]
    current = store.load(sid)
    assert current.status == "quarantined"
    log = _revisions(store.root, sid)
    assert log[-1]["op"] == "quarantine" and log[-1]["actor"] == "runtime"
    assert log[-1]["reason"] == "3 consecutive failures"
    # a completed run resets the streak
    store.set_status(sid, "verified", actor="cli", reason="reset")
    rev.record_run_outcome(store.root, sid, 1, outcome="failed")
    rev.record_run_outcome(store.root, sid, 1, outcome="failed")
    reset = rev.record_run_outcome(store.root, sid, 1, outcome="completed")
    assert reset["consecutive_failures"] == 0 and reset["quarantined"] is False
    # cancelled runs are ignored entirely
    assert rev.record_run_outcome(store.root, sid, 1, outcome="cancelled")["reason"] == "cancelled"


def test_fallback_rate_window_warns_then_quarantines(tmp_path: Path) -> None:
    store, sid = _store(tmp_path, _payload([_action("open_app", {"text": "计算器"}), _wait_for(timeout_ms=300)]))
    # 10 runs, 7 with fallback → warning at 60% but no quarantine
    for index in range(10):
        result = rev.record_run_outcome(
            store.root, sid, 1, outcome="completed", fallback_used=index < 7
        )
    assert result["quarantined"] is False
    assert result["fallback_rate"] == pytest.approx(0.7)
    assert "60%" in result["warning"]
    assert store.load(sid).status == "verified"
    # 8/10 → quarantined (may trigger as soon as the window reaches 80%)
    results = [
        rev.record_run_outcome(store.root, sid, 1, outcome="completed", fallback_used=index < 8)
        for index in range(10)
    ]
    assert any(item["quarantined"] for item in results)
    assert store.load(sid).status == "quarantined"
    assert _revisions(store.root, sid)[-1]["op"] == "quarantine"


def test_reinstate_requires_regression_then_restores_verified(tmp_path: Path) -> None:
    store, sid = _store(tmp_path, _payload([_action("open_app", {"text": "计算器"}), _wait_for(timeout_ms=300)]))
    for _ in range(3):
        rev.record_run_outcome(store.root, sid, 1, outcome="failed")
    assert store.load(sid).status == "quarantined"
    with pytest.raises(rev.RevisionError) as no_cases:
        rev.reinstate_routine(store.root, sid)
    assert no_cases.value.code == "GATE_FAILED" and no_cases.value.field == "regression"
    _write_case(store.root, sid, "happy")
    result = rev.reinstate_routine(store.root, sid, actor="human:ricky")
    assert result["status"] == "verified"
    assert store.load(sid).status == "verified"
    log = _revisions(store.root, sid)
    assert log[-1]["op"] == "reinstate"
    with pytest.raises(rev.RevisionError) as conflict:
        rev.reinstate_routine(store.root, sid)
    assert conflict.value.code == "CONFLICT"


class _QuietLLM:
    async def stream_fast_action(self, messages: list[dict[str, Any]]):  # pragma: no cover - not called
        yield 'say "好了"\ndone "answered"\n'

    async def reflect_low_thinking(self, messages: list[dict[str, Any]]):  # pragma: no cover
        from skydive_agent.llm.client import LLMCallResult

        return LLMCallResult(content='{"task_completed": true, "should_continue": false, "next_action_plan": ""}')

    async def aclose(self) -> None:
        return None


def test_runner_auto_quarantine_emits_event_and_stops_routing(tmp_path: Path) -> None:
    root = tmp_path / "routines"
    store = RoutineStore(root)
    payload = _payload(
        [_wait_for(timeout_ms=10)],
        on_failure={"mode": "fail"},
    )
    store.save(payload)
    cfg = AppConfig()
    cfg.context.runs_dir = str(tmp_path / "runs")
    cfg.context.restore_recent_memory = False
    cfg.agent.dry_run = True
    cfg.agent.auto_capture_screen = False
    cfg.routines.dir = str(root)

    async def predicate(expect: str, args: dict[str, Any]) -> bool:
        return False

    rt = SkyDiveRuntime(cfg, llm=_QuietLLM(), asr=MockASR(), routine_predicate=predicate)
    events: list[Any] = []
    rt.on_event(events.append)

    first = asyncio.run(rt.submit_text(GOAL))
    assert first["status"] == "failed"
    assert [e.type for e in events if e.type == "routine.quarantined"] == []
    assert store.load("calc-open").status == "verified"

    asyncio.run(rt.submit_text(GOAL))
    third = asyncio.run(rt.submit_text(GOAL))
    assert third["status"] == "failed"
    quarantined_events = [e for e in events if e.type == "routine.quarantined"]
    assert len(quarantined_events) == 1
    assert quarantined_events[0].data["routine_id"] == "calc-open"
    assert quarantined_events[0].data["consecutive_failures"] == 3
    assert "3 consecutive failures" in quarantined_events[0].data["reason"]
    assert store.load("calc-open").status == "quarantined"
    # router no longer matches the quarantined routine
    assert rt._match_routine(GOAL) is None


def test_submit_text_reports_routine_id_without_waiting(tmp_path: Path) -> None:
    """非等待路径要带回 ``routine_id``，供调用方知道命中了哪条流程脚本。

    合并上游时 ``submit_text`` 改成"在锁内启动任务、锁外等待"，这里锁定返回结构，
    避免后续重构再次把 ``routine_id`` 丢掉。
    """
    root = tmp_path / "routines"
    store = RoutineStore(root)
    store.save(_payload([_wait_for(timeout_ms=10)], on_failure={"mode": "escalate"}))
    cfg = AppConfig()
    cfg.context.runs_dir = str(tmp_path / "runs")
    cfg.context.restore_recent_memory = False
    cfg.agent.dry_run = True
    cfg.agent.auto_capture_screen = False
    cfg.routines.dir = str(root)

    async def predicate(expect: str, args: dict[str, Any]) -> bool:
        return False

    rt = SkyDiveRuntime(cfg, llm=_QuietLLM(), asr=MockASR(), routine_predicate=predicate)

    result = asyncio.run(rt.submit_text(GOAL, wait=False))
    assert result["status"] == "started"
    assert result["routine_id"] == "calc-open"
    assert result["goal"] == GOAL

    # 等待路径返回的是流程脚本自身的结果（带 run_id/routine_version），
    # 而不是外层的 started 信封。
    waited = asyncio.run(rt.submit_text(GOAL))
    assert waited["status"] in ("completed", "failed", "escalated")
    assert waited["routine_id"] == "calc-open"
    assert waited["routine_version"] == 1
    assert str(waited["run_id"]).startswith("rrun_")


def test_submit_text_awaits_task_outside_the_task_lock(tmp_path: Path) -> None:
    """等待任务时不能持有 ``_task_lock``。

    运行中的任务自身可能再次取锁（如 ``submit_screen_watch`` /
    ``submit_partial_speech``），若在锁内 await 就会死锁。
    """
    cfg = AppConfig()
    cfg.context.runs_dir = str(tmp_path / "runs")
    cfg.context.restore_recent_memory = False
    cfg.agent.dry_run = True
    cfg.agent.auto_capture_screen = False

    rt = SkyDiveRuntime(cfg, llm=_QuietLLM(), asr=MockASR())

    async def goal_taking_lock(goal: str, **kwargs: Any) -> dict[str, Any]:
        async with rt._task_lock:
            return {"status": "completed", "goal": goal}

    rt._run_goal = goal_taking_lock  # type: ignore[method-assign]
    result = asyncio.run(asyncio.wait_for(rt.submit_text("lock probe"), timeout=10))
    assert result["status"] == "completed"
