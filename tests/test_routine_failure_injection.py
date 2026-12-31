"""Tests for failure taxonomy, DivergenceRecord and the failure-injection engine.

Spec references: failure-injection §4 (failure codes), §5 (DivergenceRecord),
§6 (FailureInjectionRule / hooks), §12 acceptance S1–S7, S15–S16.
"""
from __future__ import annotations

import asyncio
import copy
import json
from pathlib import Path
from typing import Any, AsyncIterator

import pytest

from skydive_agent.agent.runtime import SkyDiveRuntime
from skydive_agent.audio.asr import MockASR
from skydive_agent.config import AppConfig
from skydive_agent.llm.client import LLMCallResult
from skydive_agent.routines import divergence as div_mod
from skydive_agent.routines import inject as inj_mod
from skydive_agent.routines.errors import (
    FailureCode,
    allows_escalation,
    classify_failure,
    is_retryable,
    normalize_code,
    writes_divergence,
)
from skydive_agent.routines.runner import RoutineRunner
from skydive_agent.routines.schema import parse_script
from skydive_agent.types import ActionCommand, ActionResult, EngineEvent, ScreenFrame

GOAL = "打开计算器"
CANARY = "CANARY-7f3a-DO-NOT-LEAK"


# ---------------------------------------------------------------------------
# stubs
# ---------------------------------------------------------------------------


class _QuietLLM:
    last_usage: dict[str, Any] = {}
    last_ttft_ms: float | None = 1.0

    def __init__(self) -> None:
        self.calls = 0
        self.messages: list[list[dict[str, Any]]] = []

    async def stream_fast_action(self, messages: list[dict[str, Any]]) -> AsyncIterator[str]:
        self.calls += 1
        self.messages.append(copy.deepcopy(messages))
        yield 'say "好了"\ndone "answered"\n'

    async def reflect_low_thinking(self, messages: list[dict[str, Any]]) -> LLMCallResult:
        return LLMCallResult(content='{"task_completed": true, "should_continue": false, "next_action_plan": ""}')

    async def aclose(self) -> None:
        return None


class _FailingLLM(_QuietLLM):
    async def stream_fast_action(self, messages: list[dict[str, Any]]) -> AsyncIterator[str]:
        self.calls += 1
        raise RuntimeError("llm down")
        yield ""  # pragma: no cover


class _OkExecutor:
    def __init__(self) -> None:
        self.commands: list[ActionCommand] = []

    async def execute(self, cmd: ActionCommand, frame: ScreenFrame | None) -> ActionResult:
        self.commands.append(cmd)
        return ActionResult(command=cmd, ok=True, elapsed_ms=1.0, simulated=True)


def _action(verb: str, args: dict[str, Any] | None = None) -> dict[str, Any]:
    return {"kind": "action", "action": verb, "args": dict(args or {})}


def _wait_for(timeout_ms: int = 40, expect: str = "app_frontmost", args: dict[str, Any] | None = None) -> dict[str, Any]:
    return {
        "kind": "wait_for",
        "expect": expect,
        "args": dict(args or {"app": "计算器"}),
        "timeout_ms": timeout_ms,
    }


def _script(
    steps: list[dict[str, Any]],
    *,
    sid: str = "calc-open",
    version: int = 1,
    status: str = "verified",
    on_failure: dict[str, Any] | None = None,
    params: dict[str, Any] | None = None,
) -> Any:
    return parse_script(
        {
            "schema": "routine.script/v1",
            "id": sid,
            "version": version,
            "status": status,
            "triggers": [GOAL],
            "params": dict(params or {}),
            "steps": steps,
            "on_failure": dict(on_failure or {"mode": "escalate"}),
        }
    )


def _runtime(
    tmp_path: Path,
    *,
    scripts: list[Any] | None = None,
    predicate: Any = None,
    llm: Any = None,
    injection_rules: Any = None,
    allow_injection: bool = False,
    executor: Any = None,
) -> tuple[SkyDiveRuntime, list[EngineEvent]]:
    cfg = AppConfig()
    cfg.context.runs_dir = str(tmp_path / "runs")
    cfg.context.restore_recent_memory = False
    cfg.agent.dry_run = True
    cfg.agent.auto_capture_screen = False
    cfg.routines.test.allow_failure_injection = allow_injection
    rt = SkyDiveRuntime(
        cfg,
        llm=llm or _QuietLLM(),
        asr=MockASR(),
        executor=executor,
        routine_scripts=scripts,
        routine_predicate=predicate,
        routine_injection_rules=injection_rules,
    )
    events: list[EngineEvent] = []
    rt.on_event(events.append)
    return rt, events


def _types(events: list[EngineEvent]) -> list[str]:
    return [event.type for event in events]


# ---------------------------------------------------------------------------
# errors.py
# ---------------------------------------------------------------------------


def test_failure_code_classification_and_helpers() -> None:
    assert classify_failure("app_frontmost", "wait_for") is FailureCode.ASSERT_TIMEOUT
    assert classify_failure("text_appears", "wait_for", locator_all_miss=True) is FailureCode.LOCATE_MISS
    assert classify_failure("action_failed", "action") is FailureCode.ACTION_ERROR
    assert classify_failure("steps_budget", "budget") is FailureCode.BUDGET_EXCEEDED
    assert classify_failure("anything", "budget") is FailureCode.BUDGET_EXCEEDED
    assert classify_failure("destructive_blocked", "action") is FailureCode.POLICY_BLOCKED
    assert classify_failure("x", "assert") is FailureCode.ASSERT_MISMATCH
    assert normalize_code("cancelled") is FailureCode.CANCELLED
    assert normalize_code("weird-unknown") is FailureCode.ASSERT_MISMATCH

    assert is_retryable(FailureCode.LOCATE_MISS) is True
    assert is_retryable(FailureCode.ASSERT_TIMEOUT) is True
    assert is_retryable(FailureCode.ACTION_ERROR) is False
    assert writes_divergence(FailureCode.CANCELLED) is False
    assert writes_divergence(FailureCode.ASSERT_TIMEOUT) is True
    assert allows_escalation(FailureCode.POLICY_BLOCKED) is False
    assert allows_escalation(FailureCode.CANCELLED) is False
    assert allows_escalation(FailureCode.ASSERT_TIMEOUT) is True


# ---------------------------------------------------------------------------
# divergence.py
# ---------------------------------------------------------------------------


def _sample_record(**overrides: Any) -> dict[str, Any]:
    kwargs: dict[str, Any] = dict(
        run_id="rrun_1",
        session_id="desktop",
        routine_id="calc-open",
        routine_version=2,
        routine_status="verified",
        script_sha256="a" * 64,
        goal=f"打开 {CANARY}",
        params={"api_key": "SECRET-1", "query": CANARY},
        failure_code=FailureCode.ASSERT_TIMEOUT,
        step=2,
        step_kind="wait_for",
        message=f"timeout {CANARY}",
        expectation={"check": "app_frontmost", "expected": '{"app": "计算器"}'},
        observed={"summary": "timeout", "frontmost": "Finder"},
        locator={"tiers_tried": [1, 2], "tier_results": [{"tier": 1, "result": "miss"}]},
        budget={"steps_used": 1, "elapsed_ms": 123.0},
        completed_steps=["open_app {\"text\": \"计算器\"}"],
        vars_={"api_key": "SECRET-1"},
        environment={"platform": "darwin"},
        artifacts={"frame_at_failure": "frames/seq_0001.jpg"},
        resolution_path="escalated",
        secret_keys=["api_key"],
        secrets=[CANARY],
    )
    kwargs.update(overrides)
    return div_mod.build_record(**kwargs)


def test_divergence_record_build_validate_redact_and_roundtrip(tmp_path: Path) -> None:
    record = _sample_record()
    div_mod.validate_record(record)
    assert record["schema"] == div_mod.DIVERGENCE_SCHEMA
    assert record["failure"]["code"] == "ASSERT_TIMEOUT"
    assert record["routine"]["id"] == "calc-open" and record["routine"]["version"] == 2
    assert record["failure"]["locator"]["tiers_tried"] == [1, 2]
    assert record["completed_steps"][0]["raw"] == 'open_app {"text": "计算器"}'
    # secrets and canary values are scrubbed everywhere
    text = json.dumps(record, ensure_ascii=False)
    assert "SECRET-1" not in text and CANARY not in text
    assert record["params"]["api_key"] == "***"
    assert record["redaction"]["applied"] is True
    assert "api_key" in record["redaction"]["fields"]

    path = div_mod.write_record(tmp_path, record)
    assert path == tmp_path / "divergences" / f"{record['divergence_id']}.json"
    loaded = div_mod.read_record(path)
    assert loaded["divergence_id"] == record["divergence_id"]
    assert div_mod.find_record(tmp_path, record["divergence_id"])["routine"]["id"] == "calc-open"
    assert [item["divergence_id"] for item in div_mod.list_records(tmp_path)] == [record["divergence_id"]]
    stats = div_mod.summarize([record])
    assert stats.total == 1 and stats.by_code["ASSERT_TIMEOUT"] == 1


def test_divergence_record_validation_reports_field_and_hint() -> None:
    record = _sample_record()
    bad = {k: v for k, v in record.items() if k != "failure"}
    with pytest.raises(div_mod.DivergenceError) as excinfo:
        div_mod.validate_record(bad)
    assert excinfo.value.field == "failure" and excinfo.value.hint

    bad_code = copy.deepcopy(record)
    bad_code["failure"]["code"] = "NOT_A_CODE"
    with pytest.raises(div_mod.DivergenceError) as excinfo2:
        div_mod.validate_record(bad_code)
    assert excinfo2.value.field == "failure.code" and "LOCATE_MISS" in excinfo2.value.hint

    bad_resolution = copy.deepcopy(record)
    bad_resolution["resolution"] = {"path": "whatever"}
    with pytest.raises(div_mod.DivergenceError) as excinfo3:
        div_mod.validate_record(bad_resolution)
    assert excinfo3.value.field == "resolution.path"


def test_divergence_resolve_backfills_only_resolution(tmp_path: Path) -> None:
    record = _sample_record()
    path = div_mod.write_record(tmp_path, record)
    before = json.loads(path.read_text(encoding="utf-8"))

    resolved = div_mod.resolve_record(
        path,
        llm_outcome="completed",
        recovered=True,
        after_actions=[f'say "{CANARY}"', "press enter"],
        recovery_evidence={"note": CANARY},
        secrets=[CANARY],
        resolved_ts=1234.5,
    )
    assert resolved["resolution"]["llm_outcome"] == "completed"
    assert resolved["resolution"]["recovered"] is True
    assert resolved["resolution"]["resolved_ts"] == 1234.5
    assert resolved["resolution"]["after_actions"] == ['say "***"', "press enter"]
    assert resolved["resolution"]["recovery_evidence"] == {"note": "***"}
    # every other field is untouched
    for key in before:
        if key != "resolution":
            assert resolved[key] == before[key]
    assert CANARY not in path.read_text(encoding="utf-8")
    # atomic write leaves no temp files behind
    assert list((tmp_path / "divergences").glob("*.tmp")) == []


def test_divergence_cleanup_respects_limits_and_keep_ids(tmp_path: Path) -> None:
    old = div_mod.build_record(
        run_id="r1", session_id="s", routine_id="a", routine_version=1, routine_status="verified",
        script_sha256="x", goal="g", failure_code=FailureCode.ASSERT_TIMEOUT, step=1,
        divergence_id="div_old_000001",
    )
    keep = div_mod.build_record(
        run_id="r2", session_id="s", routine_id="a", routine_version=1, routine_status="verified",
        script_sha256="x", goal="g", failure_code=FailureCode.ASSERT_TIMEOUT, step=1,
        divergence_id="div_keep_000002",
    )
    mid = div_mod.build_record(
        run_id="r3", session_id="s", routine_id="a", routine_version=1, routine_status="verified",
        script_sha256="x", goal="g", failure_code=FailureCode.ASSERT_TIMEOUT, step=1,
        divergence_id="div_mid_000003",
    )
    for item in (old, keep, mid):
        div_mod.write_record(tmp_path, item)

    removed = div_mod.cleanup(tmp_path, retention_days=90, max_records=2, keep_ids=["div_keep_000002"])
    assert "div_keep_000002" not in removed
    assert len(div_mod.list_records(tmp_path)) == 2
    assert any(r["divergence_id"] == "div_keep_000002" for r in div_mod.list_records(tmp_path))

    removed2 = div_mod.cleanup(tmp_path, retention_days=0, max_records=0, now=1e12)
    assert removed2 == []
    removed3 = div_mod.cleanup(tmp_path, retention_days=1, max_records=0, now=1e12)
    assert set(removed3) == {"div_keep_000002", "div_mid_000003"} or len(removed3) >= 1


# ---------------------------------------------------------------------------
# runner × divergence
# ---------------------------------------------------------------------------


def test_runner_writes_full_divergence_and_resolves_after_fallback(tmp_path: Path) -> None:
    async def predicate(expect: str, args: dict[str, Any]) -> bool:
        return False

    llm = _QuietLLM()
    rt, events = _runtime(
        tmp_path,
        scripts=[_script([_action("open_app", {"text": "计算器"}), _wait_for(timeout_ms=30)])],
        predicate=predicate,
        llm=llm,
    )
    res = asyncio.run(rt.submit_text(GOAL))
    assert res["status"] == "escalated" and res["llm_status"] == "completed"
    div_id = res["divergence_id"]
    assert div_id

    record_path = tmp_path / "runs" / "desktop" / "divergences" / f"{div_id}.json"
    record = json.loads(record_path.read_text(encoding="utf-8"))
    div_mod.validate_record(record)
    assert record["failure"]["code"] == "ASSERT_TIMEOUT"
    assert record["failure"]["step"] == 2 and record["failure"]["step_kind"] == "wait_for"
    assert record["failure"]["expectation"]["check"] == "app_frontmost"
    assert record["failure"]["observed"]["summary"]
    assert record["failure"]["budget"]["steps_used"] == 1
    assert record["completed_steps"] and record["completed_steps"][0]["raw"].startswith("open_app")
    assert record["environment"]["platform"]
    assert record["artifacts"]["events_path"]
    assert record["provenance"]["recorded_by"] == "RoutineRunner"
    assert record["resolution"]["path"] == "escalated"
    assert record["resolution"]["llm_outcome"] == "completed"
    assert record["resolution"]["recovered"] is True
    assert record["resolution"]["after_actions"] == ['say "好了"', 'done "answered"']
    assert record["resolution"]["resolved_ts"] > 0

    types = _types(events)
    assert types.index("routine.assert_failed") < types.index("routine.divergence")
    assert types.index("routine.divergence") < types.index("routine.escalated")
    assert types.index("routine.escalated") < types.index("routine.divergence_resolved")
    resolved_evt = next(e for e in events if e.type == "routine.divergence_resolved")
    assert resolved_evt.data["divergence_id"] == div_id and resolved_evt.data["recovered"] is True


def test_runner_secret_params_never_leak_into_divergence_events_or_seed(tmp_path: Path) -> None:
    async def predicate(expect: str, args: dict[str, Any]) -> bool:
        return False

    script = _script(
        [_wait_for(timeout_ms=30)],
        params={"api_key": {"type": "string", "secret": True, "required": True}},
    )
    rt, events = _runtime(tmp_path, scripts=[script], predicate=predicate)
    runner = RoutineRunner(
        rt,
        script,
        goal=GOAL,
        params={"api_key": CANARY},
        predicate=predicate,
    )
    result = asyncio.run(runner.run())
    assert result["status"] == "escalated"
    assert result["seed_context"]["params"]["api_key"] == "***"
    assert CANARY not in json.dumps(result["seed_context"], ensure_ascii=False)
    assert CANARY not in json.dumps([e.data for e in events], ensure_ascii=False, default=str)
    record_path = tmp_path / "runs" / "desktop" / "divergences" / f"{result['divergence_id']}.json"
    assert CANARY not in record_path.read_text(encoding="utf-8")
    record = json.loads(record_path.read_text(encoding="utf-8"))
    assert record["redaction"]["applied"] is True and "api_key" in record["redaction"]["fields"]


def test_runner_abort_failure_writes_divergence_with_failed_path(tmp_path: Path) -> None:
    async def predicate(expect: str, args: dict[str, Any]) -> bool:
        return False

    rt, events = _runtime(
        tmp_path,
        scripts=[_script([_wait_for(timeout_ms=30)], on_failure={"mode": "abort"})],
        predicate=predicate,
    )
    res = asyncio.run(rt.submit_text(GOAL))
    assert res["status"] == "failed" and res["divergence_id"]
    record_path = tmp_path / "runs" / "desktop" / "divergences" / f"{res['divergence_id']}.json"
    record = json.loads(record_path.read_text(encoding="utf-8"))
    assert record["resolution"]["path"] == "failed"
    types = _types(events)
    assert "routine.divergence" in types and "routine.escalated" not in types
    assert "routine.failed" in types


# ---------------------------------------------------------------------------
# inject.py
# ---------------------------------------------------------------------------


def _rule_payload(**overrides: Any) -> dict[str, Any]:
    rule: dict[str, Any] = {
        "id": "inj-1",
        "match": {"routine_id": "calc-open", "version": ">=2", "step": 2, "kind": "wait_for", "text": "搜索", "attempt": 1},
        "inject": {"at": "locator", "behavior": "tier_miss", "tier": 1, "elapsed_ms": 96},
        "times": 1,
    }
    rule.update(overrides)
    return {"schema": "routine.injection/v1", "rules": [rule]}


def test_injection_rule_parse_and_validation_errors() -> None:
    rules = inj_mod.parse_injection(_rule_payload())
    assert len(rules) == 1
    rule = rules[0]
    assert rule.id == "inj-1" and rule.at == "locator" and rule.behavior_name == "tier_miss"
    assert rule.times == 1 and rule.used == 0
    assert rule.to_dict()["inject"]["tier"] == 1

    bad_at = _rule_payload(inject={"at": "nope", "behavior": "x"})
    with pytest.raises(inj_mod.InjectionError) as exc1:
        inj_mod.parse_injection(bad_at)
    assert exc1.value.field == "rules[0].inject.at" and "locator" in exc1.value.hint

    bad_behavior = _rule_payload(inject={"at": "assert", "behavior": "tier_miss"})
    with pytest.raises(inj_mod.InjectionError) as exc2:
        inj_mod.parse_injection(bad_behavior)
    assert exc2.value.field == "rules[0].inject.behavior"

    dup = _rule_payload()
    dup["rules"].append(dict(dup["rules"][0]))
    with pytest.raises(inj_mod.InjectionError) as exc3:
        inj_mod.parse_injection(dup)
    assert "重复" in exc3.value.message

    bad_times = _rule_payload(times=-1)
    with pytest.raises(inj_mod.InjectionError) as exc4:
        inj_mod.parse_injection(bad_times)
    assert exc4.value.field == "rules[0].times"

    empty = {"schema": "routine.injection/v1", "rules": []}
    with pytest.raises(inj_mod.InjectionError):
        inj_mod.parse_injection(empty)


def test_injection_version_constraints() -> None:
    assert inj_mod.version_matches(">=2", 2) and not inj_mod.version_matches(">=2", 1)
    assert inj_mod.version_matches("=3", 3) and not inj_mod.version_matches("=3", 2)
    assert inj_mod.version_matches("2..4", 3) and not inj_mod.version_matches("2..4", 5)
    assert inj_mod.version_matches(">1,<4", 2) and not inj_mod.version_matches(">1,<4", 4)
    assert inj_mod.version_matches("", 1) and inj_mod.version_matches(None, 1)
    with pytest.raises(inj_mod.InjectionError):
        inj_mod.version_matches("bad-spec", 1)


def test_injection_engine_matches_and_consumes_times() -> None:
    rules = inj_mod.parse_injection(_rule_payload(times=1))
    engine = inj_mod.InjectionEngine(rules, allow=True, routine_id="calc-open", version=2)
    # wrong step / kind / text / attempt → no match (rules have times=1, so probe mismatches first)
    assert engine.match("locator", step=3, kind="wait_for", text="搜索", attempt=1) is None
    engine2 = inj_mod.InjectionEngine(inj_mod.parse_injection(_rule_payload()), allow=True, routine_id="other", version=2)
    assert engine2.match("locator", step=2, kind="wait_for", text="搜索", attempt=1) is None
    engine3 = inj_mod.InjectionEngine(inj_mod.parse_injection(_rule_payload()), allow=True, routine_id="calc-open", version=1)
    assert engine3.match("locator", step=2, kind="wait_for", text="搜索", attempt=1) is None
    engine4 = inj_mod.InjectionEngine(inj_mod.parse_injection(_rule_payload()), allow=True, routine_id="calc-open", version=2)
    assert engine4.match("locator", step=3, kind="wait_for", text="搜索", attempt=1) is None
    assert engine4.match("locator", step=2, kind="action", text="搜索", attempt=1) is None
    assert engine4.match("locator", step=2, kind="wait_for", text="其他", attempt=1) is None
    assert engine4.match("locator", step=2, kind="wait_for", text="搜索", attempt=2) is None
    matched = engine4.match("locator", step=2, kind="wait_for", text="搜索", attempt=1)
    assert matched is not None and matched.id == "inj-1"
    assert matched.used == 1
    # times exhausted → no further trigger
    assert engine4.match("locator", step=2, kind="wait_for", text="搜索", attempt=1) is None
    # wrong injection point
    assert engine4.match("assert", step=2, kind="wait_for", text="搜索", attempt=1) is None


def test_injection_profile_is_deterministic_with_same_seed() -> None:
    payload = {
        "schema": "routine.injection/v1",
        "profile": {
            "seed": 20261222,
            "p_locator_miss_tier1": 0.5,
            "p_assert_timeout": 0.3,
            "p_action_error": 0.2,
            "p_delay_ms": {"min": 10, "max": 20},
        },
    }
    rules_a = inj_mod.parse_injection(copy.deepcopy(payload))
    rules_b = inj_mod.parse_injection(copy.deepcopy(payload))
    assert [r.to_dict() for r in rules_a] == [r.to_dict() for r in rules_b]

    def sequence(rules):
        engine = inj_mod.InjectionEngine(rules, allow=True, routine_id="r", version=1, seed=20261222)
        out = []
        for step in range(1, 15):
            for at in ("locator", "assert", "executor"):
                hit = engine.match(at, step=step, kind="action", attempt=1)
                out.append(hit.id if hit else None)
        return out

    seq_a = sequence(rules_a)
    seq_b = sequence(rules_b)
    assert seq_a == seq_b
    assert any(item is not None for item in seq_a)


def test_injection_disabled_engine_ignores_rules_and_reports_counts() -> None:
    rules = inj_mod.parse_injection(
        _rule_payload(
            match={"routine_id": "calc-open"},
            inject={"at": "assert", "behavior": "force_true"},
            times=0,
        )
    )
    engine = inj_mod.InjectionEngine(rules, allow=False, routine_id="calc-open", version=1)
    assert engine.enabled is False
    assert engine.ignored_count == 1 and "allow_failure_injection" in engine.ignored_reason
    assert engine.match("assert", step=1, kind="wait_for", text="app_frontmost") is None


# ---------------------------------------------------------------------------
# runner × injection
# ---------------------------------------------------------------------------


def test_runner_injection_disabled_ignores_rules_and_emits_ignored(tmp_path: Path) -> None:
    async def predicate(expect: str, args: dict[str, Any]) -> bool:
        return False

    rules = [
        {"id": "inj-force-true", "match": {"routine_id": "calc-open"}, "inject": {"at": "assert", "behavior": "force_true"}, "times": 0}
    ]
    rt, events = _runtime(
        tmp_path,
        scripts=[_script([_wait_for(timeout_ms=30)], on_failure={"mode": "abort"})],
        predicate=predicate,
        injection_rules=rules,
        allow_injection=False,
    )
    res = asyncio.run(rt.submit_text(GOAL))
    assert res["status"] == "failed"
    types = _types(events)
    assert "routine.injection_ignored" in types
    assert "routine.injection_applied" not in types
    ignored = next(e for e in events if e.type == "routine.injection_ignored")
    assert ignored.data["rule_count"] == 1


def test_runner_injection_enabled_applies_assert_rule_and_completes(tmp_path: Path) -> None:
    async def predicate(expect: str, args: dict[str, Any]) -> bool:
        return False

    rules = [
        {"id": "inj-force-true", "match": {"routine_id": "calc-open"}, "inject": {"at": "assert", "behavior": "force_true"}, "times": 0}
    ]
    rt, events = _runtime(
        tmp_path,
        scripts=[_script([_wait_for(timeout_ms=30)])],
        predicate=predicate,
        injection_rules=rules,
        allow_injection=True,
    )
    res = asyncio.run(rt.submit_text(GOAL))
    assert res["status"] == "completed"
    types = _types(events)
    assert "routine.injection_applied" in types and "routine.injection_ignored" not in types
    applied = [e for e in events if e.type == "routine.injection_applied"]
    assert applied[0].data["rule_id"] == "inj-force-true" and applied[0].data["at"] == "assert"


def test_runner_executor_injection_error_and_no_effect(tmp_path: Path) -> None:
    async def predicate(expect: str, args: dict[str, Any]) -> bool:
        return True

    rules = [
        {"id": "inj-exec-error", "match": {"routine_id": "calc-open", "step": 1}, "inject": {"at": "executor", "behavior": "error", "msg": "injected boom"}, "times": 1}
    ]
    rt, events = _runtime(
        tmp_path,
        scripts=[_script([_action("open_app", {"text": "计算器"})], on_failure={"mode": "abort"})],
        predicate=predicate,
        injection_rules=rules,
        allow_injection=True,
        executor=_OkExecutor(),
    )
    res = asyncio.run(rt.submit_text(GOAL))
    assert res["status"] == "failed" and res["code"] == "ACTION_ERROR"
    record = json.loads(
        (tmp_path / "runs" / "desktop" / "divergences" / f"{res['divergence_id']}.json").read_text(encoding="utf-8")
    )
    assert record["failure"]["code"] == "ACTION_ERROR"
    assert "injected boom" in record["failure"]["message"]

    rules2 = [
        {"id": "inj-no-effect", "match": {"routine_id": "calc-open", "step": 1}, "inject": {"at": "executor", "behavior": "no_effect"}, "times": 1}
    ]
    rt2, events2 = _runtime(
        tmp_path / "b",
        scripts=[_script([_action("open_app", {"text": "计算器"})], on_failure={"mode": "abort"})],
        predicate=predicate,
        injection_rules=rules2,
        allow_injection=True,
        executor=_OkExecutor(),
    )
    res2 = asyncio.run(rt2.submit_text(GOAL))
    assert res2["status"] == "failed" and res2["code"] == "POSTCOND_MISSING"


def test_runner_budget_injection_and_fallback_injections(tmp_path: Path) -> None:
    async def predicate(expect: str, args: dict[str, Any]) -> bool:
        return False

    budget_rules = [
        {"id": "inj-budget", "match": {"routine_id": "calc-open"}, "inject": {"at": "budget", "behavior": "force_exceeded", "kind": "steps"}, "times": 1}
    ]
    rt, events = _runtime(
        tmp_path / "budget",
        scripts=[_script([_action("open_app", {"text": "计算器"})], on_failure={"mode": "abort"})],
        predicate=predicate,
        injection_rules=budget_rules,
        allow_injection=True,
        executor=_OkExecutor(),
    )
    res = asyncio.run(rt.submit_text(GOAL))
    assert res["status"] == "failed" and res["code"] == "BUDGET_EXCEEDED"
    assert "routine.budget_exceeded" in _types(events)

    # fallback.fail_immediately overrides a would-be successful LLM fallback
    fail_rules = [
        {"id": "inj-fb-fail", "match": {"routine_id": "calc-open"}, "inject": {"at": "fallback", "behavior": "fail_immediately"}, "times": 1}
    ]
    rt2, _events2 = _runtime(
        tmp_path / "fb1",
        scripts=[_script([_wait_for(timeout_ms=30)])],
        predicate=predicate,
        injection_rules=fail_rules,
        allow_injection=True,
    )
    res2 = asyncio.run(rt2.submit_text(GOAL))
    assert res2["status"] == "escalated" and res2["llm_status"] == "failed"
    rec2 = json.loads(
        (tmp_path / "fb1" / "runs" / "desktop" / "divergences" / f"{res2['divergence_id']}.json").read_text(encoding="utf-8")
    )
    assert rec2["resolution"]["llm_outcome"] == "failed" and rec2["resolution"]["recovered"] is False

    # fallback.complete_after(1) turns a broken LLM fallback into a recovered outcome
    ok_rules = [
        {"id": "inj-fb-ok", "match": {"routine_id": "calc-open"}, "inject": {"at": "fallback", "behavior": "complete_after", "k": 1}, "times": 1}
    ]
    rt3, _events3 = _runtime(
        tmp_path / "fb2",
        scripts=[_script([_wait_for(timeout_ms=30)])],
        predicate=predicate,
        llm=_FailingLLM(),
        injection_rules=ok_rules,
        allow_injection=True,
    )
    res3 = asyncio.run(rt3.submit_text(GOAL))
    assert res3["status"] == "escalated" and res3["llm_status"] == "completed"
    rec3 = json.loads(
        (tmp_path / "fb2" / "runs" / "desktop" / "divergences" / f"{res3['divergence_id']}.json").read_text(encoding="utf-8")
    )
    assert rec3["resolution"]["recovered"] is True
    assert rec3["resolution"]["after_actions"] == ['say "injected fallback complete 1"']


def test_runner_secret_canary_injection_never_leaks(tmp_path: Path) -> None:
    async def predicate(expect: str, args: dict[str, Any]) -> bool:
        return False

    rules = [
        {"id": "inj-canary", "match": {"routine_id": "calc-open"}, "inject": {"at": "secret", "behavior": "canary", "value": CANARY}, "times": 1}
    ]
    script = _script([_wait_for(timeout_ms=30)], on_failure={"mode": "abort"})
    rt, events = _runtime(tmp_path, scripts=[script], predicate=predicate, injection_rules=rules, allow_injection=True)
    runner = RoutineRunner(
        rt,
        script,
        goal=f"打开 {CANARY}",
        params={"query": CANARY},
        predicate=predicate,
        injection_rules=rules,
    )
    res = asyncio.run(runner.run())
    assert res["status"] == "failed"
    record_path = tmp_path / "runs" / "desktop" / "divergences" / f"{res['divergence_id']}.json"
    record = json.loads(record_path.read_text(encoding="utf-8"))
    assert record["redaction"]["applied"] is True
    assert CANARY not in record_path.read_text(encoding="utf-8")
    assert CANARY not in json.dumps([e.data for e in events], ensure_ascii=False, default=str)


def test_divergence_concurrent_resolve_keeps_json_parseable(tmp_path: Path) -> None:
    """S16: concurrent atomic backfill never yields a half-written JSON record."""
    import threading
    import time

    record = div_mod.build_record(
        run_id="r1", session_id="s", routine_id="a", routine_version=1, routine_status="verified",
        script_sha256="x", goal="g", failure_code=FailureCode.ASSERT_TIMEOUT, step=1,
        divergence_id="div_concurrent_000001",
    )
    path = div_mod.write_record(tmp_path, record)
    errors: list[str] = []
    stop = threading.Event()

    def resolver() -> None:
        for index in range(40):
            div_mod.resolve_record(
                path,
                llm_outcome="completed" if index % 2 == 0 else "failed",
                recovered=index % 2 == 0,
                after_actions=[f"click {index} {index}"],
            )

    def reader() -> None:
        while not stop.is_set():
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                if data.get("divergence_id") != "div_concurrent_000001":
                    errors.append("id changed")
            except (FileNotFoundError, PermissionError):
                pass  # transient on Windows while os.replace swaps the file
            except Exception as exc:  # half-written JSON would land here
                errors.append(f"{type(exc).__name__}: {exc}")
            time.sleep(0.001)

    reader_thread = threading.Thread(target=reader, daemon=True)
    reader_thread.start()
    try:
        resolver()
    finally:
        stop.set()
        reader_thread.join(timeout=2.0)
    assert errors == []
    final = json.loads(path.read_text(encoding="utf-8"))
    assert final["divergence_id"] == "div_concurrent_000001"
    assert final["resolution"]["llm_outcome"] in ("completed", "failed")
