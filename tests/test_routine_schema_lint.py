"""Tests for the routines package foundation (spec §5 / §9 / §12-13, T11/T12).

Covers the three modules the P0 baseline names:

* ``routines/state.py``  — ``RunPhase`` / ``RunResult`` / ``TaskKind`` enums and the
  ``RoutineEscalation`` payload dataclass (spec §5.1, §10.2);
* ``routines/schema.py`` — the ``routine.script/v1`` schema (triggers / params / steps /
  wait_for / if / loop / extract / on_failure / mode) with structured errors;
* ``routines/lint.py``   — lint rules: trigger hygiene (reject 1–2 char / overlapping
  triggers), credential rules (reject plaintext secrets), budget ceilings
  (``loop.max_iterations`` ≤ 50), call depth ≤ 3 and no self-recursion.

All errors carry the project's three elements (where / why / how to fix).
"""
from __future__ import annotations

import pytest

from skydive_agent.routines.lint import lint_script
from skydive_agent.routines.schema import (
    RoutineScript,
    RoutineSchemaError,
    parse_script,
)
from skydive_agent.routines.state import (
    RunPhase,
    RunResult,
    RoutineEscalation,
    TaskKind,
)

MINIMAL = {
    "schema": "routine.script/v1",
    "id": "bilibili-search-play",
    "version": 1,
    "status": "verified",
    "triggers": ["打开b站搜索{keyword}"],
    "params": {"keyword": {"type": "string", "required": True}},
    "steps": [
        {"kind": "action", "action": "open_url", "args": {"url": "https://www.bilibili.com"}},
        {"kind": "wait_for", "expect": "text_appears", "args": {"text": "搜索"}, "timeout_ms": 8000},
        {"kind": "action", "action": "type", "args": {"text": "{keyword}"}},
        {"kind": "action", "action": "press", "args": {"key": "enter"}},
    ],
    "on_failure": {"mode": "escalate"},
}


# ---------------------------------------------------------------------------
# state.py
# ---------------------------------------------------------------------------


def test_run_phase_covers_the_spec_state_machine():
    assert {p.value for p in RunPhase} == {
        "matched",
        "prepared",
        "stepping",
        "escalating",
        "handed_off",
        "completed",
        "cancelled",
        "failed",
    }


def test_run_result_terminal_statuses_match_the_spec():
    assert {r.value for r in RunResult} == {"completed", "escalated", "cancelled", "failed"}


def test_task_kind_covers_the_step_types():
    assert {t.value for t in TaskKind} == {"action", "wait_for", "extract", "if", "loop", "call"}


def test_routine_escalation_payload_matches_the_spec_seed_context():
    esc = RoutineEscalation(
        routine_id="bilibili-search-play",
        routine_version=2,
        goal="打开 B 站搜索咖啡，播放第 2 个视频",
        params={"keyword": "咖啡", "n": 2},
        completed_steps=['open_url "https://www.bilibili.com"'],
        divergence={
            "step": 2,
            "step_kind": "wait_for",
            "expectation": 'text_appears "搜索" in window Google Chrome',
            "observed": "tier1 miss; tier2 miss; timeout_ms=8000",
            "tiers_tried": [1, 2],
            "elapsed_ms": 8120,
        },
        vars={"keyword": "咖啡"},
        frame_seq=342,
        fallback_index=1,
        divergence_id="div_20261222T141530_a1b2c3",
        experience_hints=["改版后「搜索」输入框移到顶部栏（失败×3 · 置信 0.71）"],
    )
    payload = esc.to_seed_context()
    assert payload["kind"] == "routine_escalation"
    assert payload["routine_id"] == "bilibili-search-play"
    assert payload["routine_version"] == 2
    assert payload["params"] == {"keyword": "咖啡", "n": 2}
    assert payload["completed_steps"] == ['open_url "https://www.bilibili.com"']
    assert payload["divergence"]["tiers_tried"] == [1, 2]
    assert payload["divergence_id"] == "div_20261222T141530_a1b2c3"
    assert payload["experience_hints"] == ["改版后「搜索」输入框移到顶部栏（失败×3 · 置信 0.71）"]
    assert payload["frame_seq"] == 342
    assert payload["fallback_index"] == 1


def test_routine_escalation_redacts_secret_params():
    esc = RoutineEscalation(
        routine_id="r",
        routine_version=1,
        goal="g",
        params={"token": "super-secret", "keyword": "咖啡"},
    )
    payload = esc.to_seed_context()
    assert payload["params"]["token"] == "***"
    assert payload["params"]["keyword"] == "咖啡"


# ---------------------------------------------------------------------------
# schema.py
# ---------------------------------------------------------------------------


def test_parse_script_accepts_a_minimal_valid_script():
    script = parse_script(MINIMAL)
    assert isinstance(script, RoutineScript)
    assert script.id == "bilibili-search-play"
    assert script.version == 1
    assert script.status == "verified"
    assert script.triggers == ["打开b站搜索{keyword}"]
    assert len(script.steps) == 4
    assert script.steps[0].kind == TaskKind.ACTION
    assert script.steps[1].kind == TaskKind.WAIT_FOR
    assert script.on_failure["mode"] == "escalate"


def test_parse_script_rejects_unknown_schema():
    with pytest.raises(RoutineSchemaError) as excinfo:
        parse_script({**MINIMAL, "schema": "routine.script/v9"})
    err = excinfo.value
    assert err.field == "schema"
    assert "routine.script/v1" in err.hint


def test_parse_script_requires_id_version_and_steps():
    for missing in ("id", "version", "steps"):
        payload = {k: v for k, v in MINIMAL.items() if k != missing}
        with pytest.raises(RoutineSchemaError) as excinfo:
            parse_script(payload)
        assert excinfo.value.field == missing


def test_parse_script_rejects_unknown_step_kind():
    payload = {**MINIMAL, "steps": [{"kind": "teleport", "action": "click"}]}
    with pytest.raises(RoutineSchemaError) as excinfo:
        parse_script(payload)
    assert excinfo.value.field == "steps[0].kind"
    assert "action" in excinfo.value.hint


def test_parse_script_rejects_action_without_action_name():
    payload = {**MINIMAL, "steps": [{"kind": "action"}]}
    with pytest.raises(RoutineSchemaError) as excinfo:
        parse_script(payload)
    assert excinfo.value.field == "steps[0].action"


def test_parse_script_rejects_wait_for_without_expectation():
    payload = {**MINIMAL, "steps": [{"kind": "wait_for", "args": {"text": "x"}}]}
    with pytest.raises(RoutineSchemaError) as excinfo:
        parse_script(payload)
    assert excinfo.value.field == "steps[0].expect"


def test_parse_script_rejects_invalid_status():
    with pytest.raises(RoutineSchemaError) as excinfo:
        parse_script({**MINIMAL, "status": "running"})
    assert excinfo.value.field == "status"
    assert "verified" in excinfo.value.hint


def test_parse_script_rejects_bad_version():
    with pytest.raises(RoutineSchemaError) as excinfo:
        parse_script({**MINIMAL, "version": 0})
    assert excinfo.value.field == "version"


def test_parse_script_rejects_non_integer_version():
    with pytest.raises(RoutineSchemaError) as excinfo:
        parse_script({**MINIMAL, "version": "1"})
    assert excinfo.value.field == "version"


def test_parse_script_expands_step_arguments_from_params():
    script = parse_script(MINIMAL)
    assert script.steps[2].args["text"] == "{keyword}"


# ---------------------------------------------------------------------------
# lint.py
# ---------------------------------------------------------------------------


def test_lint_accepts_a_clean_script():
    report = lint_script(parse_script(MINIMAL))
    assert report.errors == []
    assert report.ok is True


def test_lint_rejects_short_triggers():
    payload = {**MINIMAL, "triggers": ["打开", "b站搜索{keyword}"]}
    report = lint_script(parse_script(payload))
    assert any(e.code == "TRIGGER_TOO_SHORT" for e in report.errors)
    short = next(e for e in report.errors if e.code == "TRIGGER_TOO_SHORT")
    assert short.field.startswith("triggers[0]")
    assert "至少 3" in short.hint


def test_lint_rejects_overlapping_triggers():
    payload = {**MINIMAL, "triggers": ["打开b站搜索{keyword}", "打开b站搜索咖啡"]}
    report = lint_script(parse_script(payload))
    assert any(e.code == "TRIGGER_OVERLAP" for e in report.errors)


def test_lint_rejects_plaintext_credentials():
    payload = {
        **MINIMAL,
        "steps": [
            {"kind": "action", "action": "type", "args": {"text": "hunter2", "secret": True}},
        ],
    }
    report = lint_script(parse_script(payload))
    assert any(e.code == "SECRET_PLAINTEXT" for e in report.errors)
    secret_err = next(e for e in report.errors if e.code == "SECRET_PLAINTEXT")
    assert "secret_ref" in secret_err.hint


def test_lint_rejects_loop_without_max_iterations():
    payload = {
        **MINIMAL,
        "steps": [
            {
                "kind": "loop",
                "steps": [{"kind": "action", "action": "press", "args": {"key": "down"}}],
            }
        ],
    }
    report = lint_script(parse_script(payload))
    assert any(e.code == "LOOP_MAX_ITERATIONS_MISSING" for e in report.errors)


def test_lint_rejects_loop_max_iterations_above_hard_cap():
    payload = {
        **MINIMAL,
        "steps": [
            {
                "kind": "loop",
                "max_iterations": 51,
                "steps": [{"kind": "action", "action": "press", "args": {"key": "down"}}],
            }
        ],
    }
    report = lint_script(parse_script(payload))
    assert any(e.code == "LOOP_MAX_ITERATIONS_TOO_HIGH" for e in report.errors)


def test_lint_rejects_call_depth_above_three():
    def nest(depth: int) -> dict:
        step: dict = {"kind": "action", "action": "press", "args": {"key": "enter"}}
        for _ in range(depth):
            step = {"kind": "loop", "max_iterations": 2, "steps": [step]}
        return step

    payload = {**MINIMAL, "steps": [nest(4)]}
    report = lint_script(parse_script(payload))
    assert any(e.code == "CALL_DEPTH_TOO_DEEP" for e in report.errors)


def test_lint_rejects_self_recursion():
    payload = {
        **MINIMAL,
        "steps": [
            {"kind": "call", "routine": "bilibili-search-play", "args": {}},
        ],
    }
    report = lint_script(parse_script(payload))
    assert any(e.code == "RECURSION" for e in report.errors)


def test_lint_reports_undeclared_placeholder_when_params_empty():
    payload = {
        **MINIMAL,
        "params": {},
        "steps": [
            {"kind": "action", "action": "type", "args": {"text": "{keyword}"}},
        ],
    }
    report = lint_script(parse_script(payload))
    assert any(e.code == "UNKNOWN_PLACEHOLDER" for e in report.errors)


def test_lint_reports_unknown_param_placeholder():
    payload = {
        **MINIMAL,
        "params": {"other": {"type": "string"}},
        "steps": [
            {"kind": "action", "action": "type", "args": {"text": "{keyword}"}},
        ],
    }
    report = lint_script(parse_script(payload))
    assert any(e.code == "UNKNOWN_PLACEHOLDER" for e in report.errors)


def test_lint_error_carries_the_three_elements():
    payload = {**MINIMAL, "triggers": ["打开"]}
    report = lint_script(parse_script(payload))
    err = next(e for e in report.errors if e.code == "TRIGGER_TOO_SHORT")
    assert err.field
    assert err.message
    assert err.hint
