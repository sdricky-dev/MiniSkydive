"""Acceptance tests for the routine replay state machine (spec v0.1 §4-§14, T1-T13).

Covers `routines/runner.py` (run-level states, budgets, cancellation, escalation +
`seed_context`) and the runtime preemption matrix guards:

* T1/T2 — half-sentence input is suppressed while a routine is replaying;
* T3    — screen-watch is skipped while replaying;
* T4/T5 — stop_current cancels promptly in wait_for and atomically in execute();
* T6/T13 — a new final input supersedes the replay and the ownership guard protects it;
* T7/T8 — assertion failure escalates to `_run_goal(seed_context=...)`, Esc while
  escalating does not call the LLM;
* T9    — a failed LLM fallback never escalates twice;
* T10   — step / wall-clock / loop budgets emit `routine.budget_exceeded`;
* T11   — secret args never leak into events / history / memory / seed_context.
"""
from __future__ import annotations

import asyncio
import copy
import json
import time
from datetime import datetime
from pathlib import Path
from typing import Any, AsyncIterator

from skydive_agent.agent.runtime import SkyDiveRuntime
from skydive_agent.audio.asr import MockASR
from skydive_agent.config import AppConfig
from skydive_agent.context.experience_store import (
    ExperienceCard,
    ExperienceScope,
    ExperienceStats,
    ExperienceStore,
)
from skydive_agent.llm.client import LLMCallResult
from skydive_agent.routines.runner import render_seed_context
from skydive_agent.routines.schema import parse_script
from skydive_agent.types import ActionCommand, ActionResult, EngineEvent, ScreenFrame

GOAL = "打开计算器"
SECRET = "CANARY-ROUTINE-SECRET-77"


# ---------------------------------------------------------------------------
# fixtures
# ---------------------------------------------------------------------------


class _QuietLLM:
    """LLM stub that answers instantly with a say/done line and records messages."""

    last_usage: dict[str, Any] = {}
    last_ttft_ms: float | None = 1.0

    def __init__(self, lines: list[str] | None = None) -> None:
        self.messages: list[list[dict[str, Any]]] = []
        self.calls = 0
        self._lines = list(lines or ['say "好了"\ndone "answered"\n'])

    async def stream_fast_action(self, messages: list[dict[str, Any]]) -> AsyncIterator[str]:
        self.calls += 1
        self.messages.append(copy.deepcopy(messages))
        line = self._lines.pop(0) if len(self._lines) > 1 else self._lines[0]
        for part in line.splitlines(keepends=True):
            yield part
            await asyncio.sleep(0)

    async def reflect_low_thinking(self, messages: list[dict[str, Any]]) -> LLMCallResult:
        return LLMCallResult(content='{"task_completed": true, "should_continue": false, "next_action_plan": ""}')

    async def aclose(self) -> None:
        return None


class _FailingLLM(_QuietLLM):
    """LLM stub whose fast stream blows up (simulates a broken fallback)."""

    async def stream_fast_action(self, messages: list[dict[str, Any]]) -> AsyncIterator[str]:
        self.calls += 1
        raise RuntimeError("llm down")
        yield ""  # pragma: no cover - keeps the async generator type


class _GatedExecutor:
    """Executor that blocks inside execute() until `release` is set (atomic action region)."""

    def __init__(self) -> None:
        self.executed: list[ActionCommand] = []
        self.started = asyncio.Event()
        self.release = asyncio.Event()

    async def execute(self, cmd: ActionCommand, frame: ScreenFrame | None) -> ActionResult:
        self.executed.append(cmd)
        self.started.set()
        await self.release.wait()
        return ActionResult(command=cmd, ok=True, elapsed_ms=1.0, simulated=True)


def _action(verb: str, args: dict[str, Any] | None = None) -> dict[str, Any]:
    return {"kind": "action", "action": verb, "args": dict(args or {})}


def _wait_for(expect: str = "app_frontmost", args: dict[str, Any] | None = None, timeout_ms: int = 200) -> dict[str, Any]:
    return {"kind": "wait_for", "expect": expect, "args": dict(args or {"app": "计算器"}), "timeout_ms": timeout_ms}


def _script(
    steps: list[dict[str, Any]],
    *,
    sid: str = "calc-open",
    triggers: tuple[str, ...] = (GOAL,),
    on_failure: dict[str, Any] | None = None,
    params: dict[str, Any] | None = None,
) -> Any:
    payload = {
        "schema": "routine.script/v1",
        "id": sid,
        "version": 1,
        "status": "verified",
        "triggers": list(triggers),
        "params": dict(params or {}),
        "steps": steps,
        "on_failure": dict(on_failure or {"mode": "escalate"}),
    }
    return parse_script(payload)


def _runtime(
    tmp_path: Path,
    *,
    scripts: list[Any] | None = None,
    predicate: Any = None,
    executor: Any = None,
    llm: Any = None,
    max_steps: int | None = None,
    max_wall_ms: int | None = None,
    experience_store: ExperienceStore | None = None,
) -> tuple[SkyDiveRuntime, list[EngineEvent]]:
    cfg = AppConfig()
    cfg.context.runs_dir = str(tmp_path / "runs")
    cfg.context.restore_recent_memory = False
    cfg.agent.dry_run = True
    cfg.agent.auto_capture_screen = False
    if max_steps is not None:
        cfg.agent.max_steps_per_task = max_steps
    if max_wall_ms is not None:
        cfg.routines.max_wall_ms = max_wall_ms
    rt = SkyDiveRuntime(
        cfg,
        llm=llm or _QuietLLM(),
        asr=MockASR(),
        executor=executor,
        routine_scripts=scripts,
        routine_predicate=predicate,
        experience_store=experience_store,
    )
    events: list[EngineEvent] = []
    rt.on_event(events.append)
    return rt, events


def _types(events: list[EngineEvent]) -> list[str]:
    return [e.type for e in events]


def _by_type(events: list[EngineEvent], event_type: str) -> list[EngineEvent]:
    return [e for e in events if e.type == event_type]


def _history_events(rt: SkyDiveRuntime) -> list[dict[str, Any]]:
    path = rt.history.events_path
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


# ---------------------------------------------------------------------------
# happy path
# ---------------------------------------------------------------------------


def test_routine_runs_steps_without_llm_and_completes(tmp_path: Path):
    llm = _QuietLLM()
    rt, events = _runtime(
        tmp_path,
        scripts=[_script([_action("open_app", {"text": "计算器"}), _action("press", {"key": "enter"})])],
        llm=llm,
    )
    res = asyncio.run(rt.submit_text(GOAL))

    assert res["status"] == "completed"
    assert res["routine_id"] == "calc-open"
    assert res["routine_version"] == 1
    assert res["steps_executed"] == 2
    assert res["llm_calls"] == 0
    assert llm.calls == 0
    assert [c.verb for c in rt.executor.executed] == ["open_app", "press"]
    assert rt.executor.executed[0].args == {"text": "计算器"}

    types = _types(events)
    assert types.index("routine.matched") < types.index("routine.started") < types.index("routine.completed")
    assert types.count("routine.finished") == 0  # sanity: no such event
    assert len(_by_type(events, "routine.step")) == 2
    completed = _by_type(events, "routine.completed")[0].data
    assert completed["steps_executed"] == 2
    assert completed["llm_calls"] == 0
    started = _by_type(events, "routine.started")[0].data
    assert started["routine_id"] == "calc-open"
    assert started["total_steps"] == 2
    assert started["mode"] == "task"
    matched = _by_type(events, "routine.matched")[0].data
    assert matched["routine_id"] == "calc-open"
    assert matched["trigger"] == GOAL

    # memory: replay user turn + per-step assistant lines + completion line
    tags = [t.tag for t in rt.memory._turns]
    assert "routine_user" in tags
    assert "routine_completed" in tags
    assert any("Routine calc-open@1 completed in 2 steps." in t.text for t in rt.memory._turns)
    assert any("[MODE: ROUTINE_REPLAY]" in t.text for t in rt.memory._turns)
    assert rt._state == "idle"


def test_routine_wait_for_polls_predicate_and_completes(tmp_path: Path):
    calls = {"n": 0}

    async def predicate(expect: str, args: dict[str, Any]) -> bool:
        calls["n"] += 1
        return calls["n"] >= 3

    rt, events = _runtime(
        tmp_path,
        scripts=[_script([_wait_for("app_frontmost", {"app": "计算器"}, 1000), _action("press", {"key": "enter"})])],
        predicate=predicate,
    )
    res = asyncio.run(rt.submit_text(GOAL))
    assert res["status"] == "completed"
    assert res["steps_executed"] == 1  # wait_for does not consume the action budget
    assert calls["n"] >= 3


# ---------------------------------------------------------------------------
# T1/T2/T3 — preemption matrix: partial speech & screen watch
# ---------------------------------------------------------------------------


def test_t1_instant_partial_speech_suppressed_during_routine(tmp_path: Path):
    async def _run() -> None:
        gate = asyncio.Event()

        async def predicate(expect: str, args: dict[str, Any]) -> bool:
            await asyncio.sleep(0.005)
            return gate.is_set()

        rt, events = _runtime(
            tmp_path,
            scripts=[_script([_action("open_app", {"text": "计算器"}), _wait_for(timeout_ms=2000)])],
            predicate=predicate,
        )
        await rt.submit_text(GOAL, wait=False)
        task = rt._active_task
        await asyncio.sleep(0.02)
        assert rt._state == "routine_running"

        res = await rt.submit_partial_speech("打开B站", wait=False)
        assert res == {"status": "skipped", "reason": "routine_running"}
        assert [c.verb for c in rt.executor.executed] == ["open_app"]  # instant open_url NOT executed
        assert not rt._cancel_event.is_set()
        assert all(t.tag != "fast_partial_instant" for t in rt.memory._turns)
        suppressed = _by_type(events, "routine.partial_suppressed")
        assert len(suppressed) == 1
        assert suppressed[0].data["source"] == "instant"
        assert suppressed[0].data["partial"] == "打开B站"

        gate.set()
        res_task = await task
        assert res_task["status"] == "completed"
        assert "routine.completed" in _types(events)

    asyncio.run(_run())


def test_t2_speculative_partial_speech_suppressed_routine_completes(tmp_path: Path):
    async def _run() -> None:
        gate = asyncio.Event()

        async def predicate(expect: str, args: dict[str, Any]) -> bool:
            await asyncio.sleep(0.005)
            return gate.is_set()

        rt, events = _runtime(
            tmp_path,
            scripts=[_script([_action("open_app", {"text": "计算器"}), _wait_for(timeout_ms=2000)])],
            predicate=predicate,
        )
        stop_calls: list[str] = []
        original_stop = rt.stop_current

        async def spy_stop(reason: str = "user_stop") -> None:
            stop_calls.append(reason)
            await original_stop(reason)

        rt.stop_current = spy_stop  # type: ignore[method-assign]

        await rt.submit_text(GOAL, wait=False)
        task = rt._active_task
        await asyncio.sleep(0.02)

        res = await rt.submit_partial_speech("帮我查一下天气", wait=False)
        assert res == {"status": "skipped", "reason": "routine_running"}
        assert stop_calls == []
        suppressed = _by_type(events, "routine.partial_suppressed")
        assert suppressed[0].data["source"] == "speculative"

        gate.set()
        task_res = await task
        assert task_res["status"] == "completed"
        assert "routine.completed" in _types(events)
        assert "routine.cancelled" not in _types(events)
        assert rt.llm.calls == 0

    asyncio.run(_run())


def test_t3_screen_watch_skipped_during_routine(tmp_path: Path):
    async def _run() -> None:
        gate = asyncio.Event()

        async def predicate(expect: str, args: dict[str, Any]) -> bool:
            await asyncio.sleep(0.005)
            return gate.is_set()

        rt, events = _runtime(
            tmp_path,
            scripts=[_script([_wait_for(timeout_ms=2000)])],
            predicate=predicate,
        )
        await rt.submit_text(GOAL, wait=False)
        task = rt._active_task
        await asyncio.sleep(0.01)
        frame = ScreenFrame(jpeg_bytes=b"\xff\xd8\xff\xd9", width=10, height=10)
        res = await rt.submit_screen_watch(frame)
        assert res == {"status": "skipped", "reason": "busy_or_speaking"}
        gate.set()
        await task

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# T4/T5 — cancellation
# ---------------------------------------------------------------------------


def test_t4_stop_current_cancels_wait_for_and_emits_cancelled(tmp_path: Path):
    async def _run() -> None:
        async def predicate(expect: str, args: dict[str, Any]) -> bool:
            await asyncio.sleep(0.005)
            return False

        rt, events = _runtime(
            tmp_path,
            scripts=[_script([_action("open_app", {"text": "计算器"}), _wait_for(timeout_ms=5000)])],
            predicate=predicate,
        )
        await rt.submit_text(GOAL, wait=False)
        task = rt._active_task
        await asyncio.sleep(0.03)
        assert rt._state == "routine_running"

        t0 = time.monotonic()
        await rt.stop_current("user_esc")
        assert time.monotonic() - t0 < 1.0
        assert task.done()
        cancelled = _by_type(events, "routine.cancelled")
        assert len(cancelled) == 1
        assert cancelled[0].data["reason"] == "user_esc"
        assert "routine.escalated" not in _types(events)
        assert rt.llm.calls == 0
        assert rt._state == "idle"

    asyncio.run(_run())


def test_t5_cancel_during_atomic_execute_waits_then_cancels(tmp_path: Path):
    async def _run() -> None:
        ex = _GatedExecutor()
        rt, events = _runtime(
            tmp_path,
            scripts=[_script([_action("open_app", {"text": "计算器"}), _action("press", {"key": "enter"})])],
            executor=ex,
        )
        await rt.submit_text(GOAL, wait=False)
        task = rt._active_task
        await asyncio.wait_for(ex.started.wait(), timeout=1.0)

        stop_task = asyncio.create_task(rt.stop_current("user_esc"))
        await asyncio.sleep(0.05)
        assert not stop_task.done()  # waiting for the atomic action to finish
        assert [c.verb for c in ex.executed] == ["open_app"]
        assert "routine.cancelled" not in _types(events)

        ex.release.set()
        await asyncio.wait_for(stop_task, timeout=1.0)
        assert [c.verb for c in ex.executed] == ["open_app"]  # second step never started
        cancelled = _by_type(events, "routine.cancelled")
        assert len(cancelled) == 1
        assert cancelled[0].data["reason"] == "user_esc"
        assert rt._state == "idle"

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# T6/T13 — supersede + ownership guard
# ---------------------------------------------------------------------------


def test_t6_submit_text_supersedes_running_routine(tmp_path: Path):
    async def _run() -> None:
        gate = asyncio.Event()

        async def predicate(expect: str, args: dict[str, Any]) -> bool:
            await asyncio.sleep(0.005)
            return gate.is_set()

        rt, events = _runtime(
            tmp_path,
            scripts=[_script([_action("open_app", {"text": "计算器"}), _wait_for(timeout_ms=5000)])],
            predicate=predicate,
        )
        await rt.submit_text(GOAL, wait=False)
        task = rt._active_task
        await asyncio.sleep(0.03)

        res = await rt.submit_text("你好呀")
        assert res["status"] == "completed"
        assert task.done()
        cancelled = _by_type(events, "routine.cancelled")
        assert cancelled[0].data["reason"] == "superseded_by_new_input"
        types = _types(events)
        assert types.index("routine.cancelled") < types.index("task.started")
        assert "task.completed" in types
        assert rt._state == "idle"

    asyncio.run(_run())


def test_t13_task_ownership_guard_protects_newer_task_state(tmp_path: Path):
    async def _run() -> None:
        rt, _ = _runtime(tmp_path, scripts=[])

        async def _newer() -> None:
            await asyncio.sleep(0.05)

        newer = asyncio.create_task(_newer())
        rt._active_task = newer
        rt._state = "running"
        rt._task_kind = "llm"

        async def _old_finishing() -> bool:
            return rt._release_task_if_owner()

        old = asyncio.create_task(_old_finishing())
        assert await old is False
        assert rt._state == "running"
        assert rt._task_kind == "llm"

        newer.cancel()
        await asyncio.gather(newer, return_exceptions=True)

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# T7/T8/T9 — escalation, seed_context, cancellation while escalating
# ---------------------------------------------------------------------------


def test_t7_assert_failure_escalates_with_seed_context(tmp_path: Path):
    async def predicate(expect: str, args: dict[str, Any]) -> bool:
        return False

    llm = _QuietLLM()
    rt, events = _runtime(
        tmp_path,
        scripts=[
            _script(
                [
                    _action("open_app", {"text": "计算器"}),
                    _wait_for("app_frontmost", {"app": "计算器"}, timeout_ms=60),
                    _action("press", {"key": "enter"}),
                ],
                on_failure={"mode": "escalate"},
            )
        ],
        predicate=predicate,
        llm=llm,
    )
    states: dict[str, str] = {}

    def _capture(ev: EngineEvent) -> None:
        if ev.type == "routine.escalated":
            states["escalated"] = rt._state

    rt.on_event(_capture)

    res = asyncio.run(rt.submit_text(GOAL))

    types = _types(events)
    assert "routine.assert_failed" in types
    assert types.index("routine.assert_failed") < types.index("routine.escalated")
    assert "routine.failed" not in types
    assert res["status"] == "escalated"
    assert res["llm_status"] == "completed"

    seed = res["seed_context"]
    assert seed["kind"] == "routine_escalation"
    assert seed["routine_id"] == "calc-open"
    assert seed["routine_version"] == 1
    assert seed["goal"] == GOAL
    assert seed["params"] == {}
    assert seed["completed_steps"] == ['open_app {"text": "计算器"}']
    assert seed["divergence"]["step"] == 2
    assert seed["divergence"]["step_kind"] == "wait_for"
    assert "timeout" in seed["divergence"]["observed"]
    assert seed["fallback_index"] == 1
    assert seed["divergence_id"].startswith("div_")
    assert states.get("escalated") == "running"

    # the divergence record was written before seed_context (spec §5.4)
    record_path = tmp_path / "runs" / "desktop" / "divergences" / f"{seed['divergence_id']}.json"
    assert record_path.is_file()
    record = json.loads(record_path.read_text(encoding="utf-8"))
    assert record["schema"] == "routine.divergence/v1"
    assert record["routine"]["id"] == "calc-open"
    assert record["resolution"]["path"] == "escalated"

    # LLM received the seed context block in its first fast user message
    first_messages = llm.messages[0]
    user_text = "\n".join(
        str(part.get("text", "")) if isinstance(part, dict) else str(part)
        for msg in first_messages
        if msg.get("role") == "user"
        for part in ([msg["content"]] if isinstance(msg.get("content"), str) else msg["content"])
    )
    assert "ROUTINE FALLBACK" in user_text or "前情提要" in user_text
    assert "calc-open@1" in user_text
    assert 'open_app {"text": "计算器"}' in user_text

    # no duplicate user_input history record for the fallback
    user_inputs = [e for e in _history_events(rt) if e.get("kind") == "user_input" and e.get("text") == GOAL]
    assert len(user_inputs) == 1


def test_t8_cancel_during_escalating_never_calls_llm(tmp_path: Path):
    async def _run() -> None:
        async def predicate(expect: str, args: dict[str, Any]) -> bool:
            return False

        llm = _QuietLLM()
        rt, events = _runtime(
            tmp_path,
            scripts=[_script([_wait_for(timeout_ms=40)], on_failure={"mode": "escalate"})],
            predicate=predicate,
            llm=llm,
        )

        def _on_assert_failed(ev: EngineEvent) -> None:
            if ev.type == "routine.assert_failed":
                asyncio.get_running_loop().create_task(rt.stop_current("user_esc"))

        rt.on_event(_on_assert_failed)

        await rt.submit_text(GOAL, wait=False)
        task = rt._active_task
        results = await asyncio.gather(task, return_exceptions=True)
        await asyncio.sleep(0.05)  # let stop_current finish

        types = _types(events)
        assert "routine.escalated" not in types
        assert "routine.cancelled" in types
        cancelled = _by_type(events, "routine.cancelled")[0].data
        assert cancelled["reason"] == "user_esc"
        assert llm.calls == 0
        assert results  # task ended (CancelledError)
        assert rt._state == "idle"

    asyncio.run(_run())


def test_t9_failed_llm_fallback_does_not_escalate_twice(tmp_path: Path):
    async def predicate(expect: str, args: dict[str, Any]) -> bool:
        return False

    llm = _FailingLLM()
    rt, events = _runtime(
        tmp_path,
        scripts=[_script([_wait_for(timeout_ms=40)], on_failure={"mode": "escalate"})],
        predicate=predicate,
        llm=llm,
    )
    res = asyncio.run(rt.submit_text(GOAL))

    assert len(_by_type(events, "routine.escalated")) == 1
    assert res["status"] == "escalated"
    assert res["llm_status"] != "completed"
    assert res["fallback_used"] == 1
    assert rt._state == "idle"


def test_escalation_appends_experience_hints_from_store(tmp_path: Path):
    async def predicate(expect: str, args: dict[str, Any]) -> bool:
        return False

    from skydive_agent.agent.runtime import SkyDiveRuntime

    stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    card = ExperienceCard(
        id="exp_calc_lesson",
        kind="failure_lesson",
        created_at=stamp,
        updated_at=stamp,
        goal_pattern=GOAL,
        scope=ExperienceScope(apps=[]),
        failure_lesson="计算器窗口可能被其他应用遮挡，先激活再点击",
        stats=ExperienceStats(
            seen=2, success_after_hint=0, contradictions=0,
            last_used=stamp, last_seen=stamp, confidence=0.8,
        ),
        status="active",
        source="rule",
    )
    store = ExperienceStore.from_cards([card])
    rt, events = _runtime(
        tmp_path,
        scripts=[_script([_wait_for(timeout_ms=40)], on_failure={"mode": "escalate"})],
        predicate=predicate,
        experience_store=store,
    )
    res = asyncio.run(rt.submit_text(GOAL))
    hints = res["seed_context"]["experience_hints"]
    assert hints and any("计算器窗口可能被其他应用遮挡" in h for h in hints)


# ---------------------------------------------------------------------------
# T10 — budgets
# ---------------------------------------------------------------------------


def test_t10_step_budget_exceeded_fails_with_abort(tmp_path: Path):
    steps = [_action("press", {"key": "down"}) for _ in range(6)]
    rt, events = _runtime(
        tmp_path,
        scripts=[_script(steps, on_failure={"mode": "abort"})],
        max_steps=3,
    )
    res = asyncio.run(rt.submit_text(GOAL))
    assert res["status"] == "failed"
    assert res["reason"] == "budget_exceeded"
    budget = _by_type(events, "routine.budget_exceeded")
    assert len(budget) == 1
    assert budget[0].data["limit_kind"] == "steps"
    assert budget[0].data["limit"] == 3
    assert len(rt.executor.executed) == 3
    assert "routine.failed" in _types(events)


def test_t10_wall_clock_budget_escalates_or_aborts(tmp_path: Path):
    async def predicate(expect: str, args: dict[str, Any]) -> bool:
        return False

    rt, events = _runtime(
        tmp_path,
        scripts=[_script([_wait_for(timeout_ms=5000)], on_failure={"mode": "abort"})],
        predicate=predicate,
        max_wall_ms=25,
    )
    res = asyncio.run(rt.submit_text(GOAL))
    assert res["status"] == "failed"
    budget = _by_type(events, "routine.budget_exceeded")
    assert budget and budget[0].data["limit_kind"] == "wall_ms"
    assert budget[0].data["limit"] == 25


def test_t10_loop_counts_iterations_as_steps_and_respects_max_iterations(tmp_path: Path):
    loop = {
        "kind": "loop",
        "max_iterations": 3,
        "steps": [_action("press", {"key": "down"})],
    }
    rt, events = _runtime(tmp_path, scripts=[_script([loop])])
    res = asyncio.run(rt.submit_text(GOAL))
    assert res["status"] == "completed"
    # spec §9: every loop iteration counts as 1 step AND every action inside counts as 1 step
    assert res["steps_executed"] == 6
    assert [c.verb for c in rt.executor.executed] == ["press"] * 3


# ---------------------------------------------------------------------------
# T11 — secret redaction
# ---------------------------------------------------------------------------


def test_t11_secret_args_never_leak_into_events_history_or_memory(tmp_path: Path):
    async def predicate(expect: str, args: dict[str, Any]) -> bool:
        return False

    rt, events = _runtime(
        tmp_path,
        scripts=[
            _script(
                [
                    {"kind": "action", "action": "type", "args": {"text": SECRET, "secret": True}},
                    _wait_for(timeout_ms=40),
                ],
                on_failure={"mode": "escalate"},
            )
        ],
        predicate=predicate,
    )
    res = asyncio.run(rt.submit_text(GOAL))
    # the action really received the secret value
    assert rt.executor.executed[0].args["text"] == SECRET

    # ...but it must not leak into events / history / memory / seed_context
    events_blob = json.dumps([e.to_dict() for e in events], ensure_ascii=False)
    assert SECRET not in events_blob
    assert "***" in events_blob
    history_blob = rt.history.history_path.read_text(encoding="utf-8")
    assert SECRET not in history_blob
    memory_blob = json.dumps(rt.memory.messages(), ensure_ascii=False)
    assert SECRET not in memory_blob
    assert SECRET not in json.dumps(res.get("seed_context", {}), ensure_ascii=False)


# ---------------------------------------------------------------------------
# seed_context rendering
# ---------------------------------------------------------------------------


def test_render_seed_context_contains_key_fields():
    seed = {
        "kind": "routine_escalation",
        "routine_id": "bilibili-search-play",
        "routine_version": 2,
        "goal": "打开 B 站搜索咖啡，播放第 2 个视频",
        "params": {"keyword": "咖啡", "n": 2},
        "completed_steps": ['open_url "https://www.bilibili.com"', 'wait_for text_appears "搜索" -> ok'],
        "divergence": {
            "step": 2,
            "step_kind": "wait_for",
            "expectation": 'text_appears "搜索" in window Google Chrome',
            "observed": "tier1 miss; tier2 miss; timeout_ms=8000",
            "tiers_tried": [1, 2],
            "elapsed_ms": 8120,
        },
        "vars": {"keyword": "咖啡"},
        "frame_seq": 342,
        "fallback_index": 1,
        "divergence_id": "div_20261222T141530_a1b2c3",
        "experience_hints": ["改版后「搜索」输入框移到顶部栏（失败×3 · 置信 0.71）"],
    }
    text = render_seed_context(seed)
    assert "bilibili-search-play@2" in text
    assert "打开 B 站搜索咖啡，播放第 2 个视频" in text
    assert 'open_url "https://www.bilibili.com"' in text
    assert "step 2" in text or "第 2 步" in text
    assert "text_appears" in text
    assert "tier1 miss" in text
    assert "咖啡" in text
    assert "改版后「搜索」输入框移到顶部栏" in text
    assert "div_20261222T141530_a1b2c3" in text
