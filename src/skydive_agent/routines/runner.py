"""Routine replay runner: state machine, cancellation points, budgets and seed_context.

Implements spec v0.1 §5 (run-level phases), §8 (cancellation points & the atomic
action region), §9 (budgets) and §10 (memory writes + `seed_context` on escalation).

The runner is driven by :class:`SkyDiveRuntime` (``_run_routine``): the runtime sets
``_state = "routine_running"`` and the runner walks the steps:

``PREPARED → STEPPING → COMPLETED | ESCALATING → HANDED_OFF | FAILED | CANCELLED``

* every ``action`` step consumes one step from ``cfg.agent.max_steps_per_task`` and
  runs inside an atomic region (``executor.execute`` is shielded: a cancel waits for
  the OS call to return before cancelling the rest of the run);
* ``wait_for`` polls an injectable predicate (default: ``app_frontmost`` via the host
  frontmost-app helper) with a cancelable ``asyncio.sleep`` and the step's
  ``timeout_ms`` (default 3000 ms);
* an internal failure emits ``routine.assert_failed`` then either escalates
  (``on_failure.mode == "escalate"`` and fallback budget left) with a ``seed_context``
  handed to ``runtime._run_goal(..., source="routine_fallback")``, or fails;
* on escalation a ``routine.divergence/v1`` record is written to
  ``<session_dir>/divergences/<divergence_id>.json`` **before** ``seed_context`` is
  built (spec failure-injection §5.4) and its ``resolution`` is back-filled after the
  LLM fallback returns.
"""
from __future__ import annotations

import asyncio
import json
import os
import time
import uuid
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from ..types import ActionCommand, ActionResult
from .compiler import render_action, script_sha256
from .matcher import RoutineMatch
from .schema import RoutineScript, RoutineStep, parse_script
from .state import REDACTED, RoutineEscalation, RunPhase, RunResult, TaskKind

#: Polling interval for ``wait_for`` (cancelable sleep; spec §8 "默认 100–300 ms").
WAIT_POLL_INTERVAL_S = 0.05
#: Default ``wait_for`` timeout when the step does not declare ``timeout_ms``.
DEFAULT_WAIT_TIMEOUT_MS = 3000
#: Hard call depth (spec §9, matches lint's ``MAX_CALL_DEPTH``).
MAX_CALL_DEPTH = 3

_SECRET_KEY_HINTS: tuple[str, ...] = (
    "password",
    "passwd",
    "pwd",
    "token",
    "secret",
    "api_key",
    "apikey",
    "credential",
)


class _BudgetExceeded(Exception):
    """Internal signal raised by a budget check (turned into ``routine.budget_exceeded``)."""

    def __init__(self, limit_kind: str, limit: int, used: int) -> None:
        super().__init__(f"{limit_kind} budget exceeded ({used}/{limit})")
        self.limit_kind = limit_kind
        self.limit = limit
        self.used = used


@dataclass
class RoutineRunResult:
    """Terminal outcome of one replay (``RunResult`` values + detail)."""

    status: str
    routine_id: str
    routine_version: int
    run_id: str
    steps_executed: int
    elapsed_ms: float
    llm_calls: int = 0
    reason: str = ""
    seed_context: dict[str, Any] | None = None
    divergence_id: str | None = None
    fallback_used: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "routine_id": self.routine_id,
            "routine_version": self.routine_version,
            "run_id": self.run_id,
            "steps_executed": self.steps_executed,
            "elapsed_ms": round(self.elapsed_ms, 1),
            "llm_calls": self.llm_calls,
            "reason": self.reason,
            "seed_context": self.seed_context,
            "divergence_id": self.divergence_id,
            "fallback_used": self.fallback_used,
        }


def _name_matches(a: str, b: str) -> bool:
    na, nb = (a or "").strip().lower(), (b or "").strip().lower()
    if not na or not nb:
        return False
    if na == nb:
        return True
    shorter = min(len(na), len(nb))
    return shorter >= 3 and (na in nb or nb in na)


def render_seed_context(seed: Mapping[str, Any]) -> str:
    """Render a ``seed_context`` dict as the compact「前情提要」block (spec §10.2)."""
    lines: list[str] = ["[ROUTINE FALLBACK · 前情提要]"]
    routine_id = seed.get("routine_id", "")
    version = seed.get("routine_version", "")
    lines.append(f"Routine: {routine_id}@{version}")
    lines.append(f"Original goal: {seed.get('goal', '')}")
    params = seed.get("params") or {}
    if params:
        lines.append("Params: " + json.dumps(params, ensure_ascii=False, sort_keys=True))
    completed = seed.get("completed_steps") or []
    if completed:
        lines.append("Completed steps:")
        for index, raw in enumerate(completed, start=1):
            lines.append(f"  {index}. {raw}")
    divergence = seed.get("divergence") or {}
    if divergence:
        step = divergence.get("step")
        kind = divergence.get("step_kind", "")
        lines.append(f"Split point: step {step}" + (f" ({kind})" if kind else ""))
        if divergence.get("expectation"):
            lines.append(f"  expected: {divergence['expectation']}")
        if divergence.get("observed"):
            lines.append(f"  observed: {divergence['observed']}")
        tiers = divergence.get("tiers_tried") or []
        if tiers:
            lines.append(f"  tiers_tried: {list(tiers)}")
        if divergence.get("elapsed_ms") is not None:
            lines.append(f"  elapsed_ms: {divergence['elapsed_ms']}")
    vars_ = seed.get("vars") or {}
    if vars_:
        lines.append("Vars: " + json.dumps(vars_, ensure_ascii=False, sort_keys=True))
    if seed.get("frame_seq") is not None:
        lines.append(f"Frame seq: {seed['frame_seq']}")
    if seed.get("divergence_id"):
        lines.append(f"Divergence: {seed['divergence_id']}")
    hints = seed.get("experience_hints") or []
    if hints:
        lines.append("Experience hints:")
        for hint in hints:
            lines.append(f"  - {hint}")
    lines.append("Continue the original goal from the split point; do not repeat completed steps.")
    return "\n".join(lines)


def load_scripts(directory: str | Path) -> list[RoutineScript]:
    """Load ``routine.script/v1`` files from a directory (``*.json`` and, if PyYAML is installed, ``*.yaml``)."""
    root = Path(directory).expanduser()
    if not root.is_dir():
        return []
    scripts: list[RoutineScript] = []
    for path in sorted(root.glob("*.json")):
        try:
            scripts.append(parse_script(json.loads(path.read_text(encoding="utf-8"))))
        except Exception:
            continue
    yaml_paths = sorted(root.glob("*.yaml"))
    if yaml_paths:
        try:
            import yaml  # type: ignore[import-not-found]
        except Exception:
            yaml = None  # type: ignore[assignment]
        if yaml is not None:
            for path in yaml_paths:
                try:
                    scripts.append(parse_script(yaml.safe_load(path.read_text(encoding="utf-8"))))
                except Exception:
                    continue
    return scripts


class RoutineRunner:
    """Executes one routine script against a :class:`SkyDiveRuntime` (zero LLM)."""

    def __init__(
        self,
        runtime: Any,
        script: RoutineScript,
        *,
        goal: str = "",
        params: Mapping[str, Any] | None = None,
        match: RoutineMatch | None = None,
        predicate: Callable[[str, Mapping[str, Any]], Any] | None = None,
        scripts: Mapping[str, RoutineScript] | None = None,
        mode: str | None = None,
        locator: Any = None,
    ) -> None:
        self.runtime = runtime
        self.script = script
        self.goal = goal or script.id
        self.params = dict(params or {})
        self.match = match
        self.mode = mode or (script.mode or "task")
        self._predicate = predicate
        self._scripts = dict(scripts or {})
        self._locator = locator

        self.run_id = f"rrun_{time.strftime('%Y%m%dT%H%M%S')}_{uuid.uuid4().hex[:6]}"
        self.phase: RunPhase = RunPhase.MATCHED
        self.step_no: int = 0
        self.steps_executed: int = 0
        self.completed_steps: list[str] = []
        self.fallback_used: int = 0
        self.divergence_id: str | None = None

        self._t0: float = 0.0
        self._fail: dict[str, Any] | None = None
        self._call_depth: int = 0
        self._secret_names: set[str] = self._collect_secret_names()

    # -- helpers -----------------------------------------------------------

    def _elapsed_ms(self) -> float:
        return max(0.0, (time.monotonic() - self._t0) * 1000.0)

    def _cancelled(self) -> bool:
        event = getattr(self.runtime, "_cancel_event", None)
        return bool(event is not None and event.is_set())

    def _cancel_reason(self) -> str:
        reason = getattr(self.runtime, "_cancel_reason", None)
        return str(reason or "cancelled")

    def _check_cancel(self) -> None:
        if self._cancelled():
            raise asyncio.CancelledError()

    def _target(self) -> str | None:
        resolver = getattr(self.runtime, "_resolved_target", None)
        try:
            return resolver() if callable(resolver) else None
        except Exception:
            return None

    def _collect_secret_names(self) -> set[str]:
        names: set[str] = set()
        for name, spec in (self.script.params or {}).items():
            if isinstance(spec, Mapping) and spec.get("secret"):
                names.add(str(name))
        for name in self.params:
            lowered = str(name).lower()
            if any(hint in lowered for hint in _SECRET_KEY_HINTS):
                names.add(str(name))
        return names

    def _redacted_params(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for key, value in self.params.items():
            out[key] = REDACTED if key in self._secret_names else value
        return out

    def _expand(self, value: Any) -> Any:
        if not isinstance(value, str):
            return value
        out = value
        for key, val in self.params.items():
            out = out.replace("{" + str(key) + "}", str(val))
        return out

    def _expand_args(self, args: Mapping[str, Any]) -> dict[str, Any]:
        return {key: self._expand(value) for key, value in (args or {}).items()}

    # -- budgets -----------------------------------------------------------

    def _consume_step_budget(self) -> None:
        limit = int(getattr(self.runtime.cfg.agent, "max_steps_per_task", 36))
        if self.steps_executed >= limit:
            raise _BudgetExceeded("steps", limit, self.steps_executed)
        self.steps_executed += 1

    def _check_wall_budget(self) -> None:
        limit_ms = int(getattr(self.runtime.cfg.routines, "max_wall_ms", 120000))
        if limit_ms > 0 and self._elapsed_ms() > limit_ms:
            raise _BudgetExceeded("wall_ms", limit_ms, int(self._elapsed_ms()))

    def _max_fallbacks(self) -> int:
        on_failure = self.script.on_failure or {}
        cfg_value = int(getattr(self.runtime.cfg.routines, "max_llm_fallbacks", 1))
        script_value = on_failure.get("max_llm_fallbacks")
        if isinstance(script_value, int) and not isinstance(script_value, bool) and script_value >= 0:
            return min(script_value, max(0, cfg_value))
        return max(0, cfg_value)

    # -- events / memory ---------------------------------------------------

    async def _emit(self, event_type: str, **data: Any) -> None:
        await self.runtime._emit(event_type, **data)

    def _write_routine_user_turn(self) -> None:
        params_text = json.dumps(self._redacted_params(), ensure_ascii=False, sort_keys=True)
        text = (
            "[MODE: ROUTINE_REPLAY]\n"
            f"User goal: {self.goal}\n"
            f"Routine: {self.script.id}@{self.script.version}\n"
            f"Params: {params_text}\n"
            f"Steps: {len(self.script.steps)}"
        )
        self.runtime.memory.append_user(text, frame=None, tag="routine_user")

    # -- execution ---------------------------------------------------------

    async def run(self) -> dict[str, Any]:
        """Run the replay and return the terminal result dict."""
        self._t0 = time.monotonic()
        try:
            await self._execute()
            if self._fail is None:
                return await self._finish_completed()
            return await self._handle_failure()
        except asyncio.CancelledError:
            self.phase = RunPhase.CANCELLED
            await self._emit(
                "routine.cancelled",
                run_id=self.run_id,
                step=self.step_no,
                reason=self._cancel_reason(),
            )
            raise

    async def _execute(self) -> None:
        self.phase = RunPhase.PREPARED
        self._write_routine_user_turn()
        self._check_cancel()
        self.phase = RunPhase.STEPPING
        await self._emit(
            "routine.started",
            run_id=self.run_id,
            routine_id=self.script.id,
            version=self.script.version,
            total_steps=len(self.script.steps),
            mode=self.mode,
        )
        try:
            await self._run_block(self.script.steps)
        except _BudgetExceeded as exc:
            await self._emit(
                "routine.budget_exceeded",
                run_id=self.run_id,
                limit_kind=exc.limit_kind,
                limit=exc.limit,
                used=exc.used,
            )
            self._fail = {
                "reason": "budget_exceeded",
                "step": self.step_no,
                "step_kind": "budget",
                "check": f"{exc.limit_kind}_budget",
                "expected": f"≤ {exc.limit}",
                "observed": f"used {exc.used}",
                "limit_kind": exc.limit_kind,
            }

    async def _run_block(self, steps: Sequence[RoutineStep]) -> None:
        for step in steps:
            if self._fail is not None:
                return
            self._check_cancel()
            self._check_wall_budget()
            self.step_no += 1
            await self._execute_step(step, self.step_no)

    async def _execute_step(self, step: RoutineStep, step_no: int) -> None:
        kind = step.kind
        if kind is TaskKind.ACTION:
            await self._do_action(step, step_no)
        elif kind is TaskKind.WAIT_FOR:
            await self._do_wait_for(step, step_no)
        elif kind is TaskKind.IF:
            await self._do_if(step, step_no)
        elif kind is TaskKind.LOOP:
            await self._do_loop(step, step_no)
        elif kind is TaskKind.CALL:
            await self._do_call(step, step_no)
        elif kind is TaskKind.EXTRACT:
            await self._fail_step(
                step_no,
                "extract",
                "extract_unsupported",
                expected="extract",
                observed="extract 步骤暂未实现（需要 OCR / 剪贴板模块）",
            )

    # -- step implementations ---------------------------------------------

    async def _execute_atomic(self, cmd: ActionCommand) -> ActionResult:
        """Run one executor call inside the atomic action region (spec §8).

        ``executor.execute`` is shielded: when a cancel arrives mid-call we wait for the
        OS call to finish and re-raise, so no follow-up step is ever started.
        """
        exec_task = asyncio.ensure_future(self.runtime.executor.execute(cmd, self.runtime._latest_frame))
        try:
            return await asyncio.shield(exec_task)
        except asyncio.CancelledError:
            try:
                await asyncio.shield(exec_task)
            except asyncio.CancelledError:
                pass
            except Exception:
                pass
            raise

    async def _do_action(self, step: RoutineStep, step_no: int) -> None:
        self._check_cancel()
        self._consume_step_budget()
        self._check_cancel()
        args = self._expand_args(step.args)
        secret = bool(step.args.get("secret"))
        if secret:
            log_args = {
                key: (value if key == "secret" or not isinstance(value, str) else REDACTED)
                for key, value in args.items()
            }
        else:
            log_args = dict(args)
        raw = render_action(step.action, log_args)
        cmd = ActionCommand(verb=step.action, args=args, raw=raw)
        await self._emit("action.emit", step=step_no, raw=raw, verb=step.action, args=log_args)
        started = time.monotonic()
        res = await self._execute_atomic(cmd)
        elapsed_ms = round(res.elapsed_ms if res.elapsed_ms else (time.monotonic() - started) * 1000.0, 1)

        result_dict = res.to_dict()
        if secret:
            result_dict["raw"] = raw
            result_dict["args"] = log_args
        await self._emit("action.result", step=step_no, **result_dict)
        self.runtime.history.log_actions(step_no, raw, [res])
        self.runtime.memory.append_assistant(raw, tag=f"routine_reply_step_{step_no}")
        await self._emit(
            "routine.step",
            run_id=self.run_id,
            step=step_no,
            kind="action",
            raw=raw,
            ok=bool(res.ok),
            elapsed_ms=elapsed_ms,
        )
        if not res.ok:
            await self._fail_step(
                step_no,
                "action",
                "action_failed",
                expected=raw,
                observed=str(res.error or "action failed"),
            )
            return
        self.completed_steps.append(raw)

    async def _eval_predicate(self, expect: str, args: Mapping[str, Any]) -> bool:
        if self._predicate is not None:
            result = self._predicate(expect, dict(args))
            if asyncio.iscoroutine(result):
                result = await result
            return bool(result)
        if expect in ("text_appears", "text_disappears", "image_appears") and self._locator is not None:
            return await self._eval_locator_predicate(expect, args)
        if expect == "app_frontmost":
            try:
                from ..context.frontmost_app import detect_frontmost_app

                front = detect_frontmost_app(self._target())
            except Exception:
                front = None
            want = str(args.get("app") or "").strip()
            return bool(front and want and _name_matches(front, want))
        return False

    async def _eval_locator_predicate(self, expect: str, args: Mapping[str, Any]) -> bool:
        """Use the locator funnel (OCR / AX / template) for screen-content predicates."""
        frame = getattr(self.runtime, "_latest_frame", None)
        if expect == "text_disappears" and frame is None:
            return True
        if frame is None:
            return False
        if expect == "image_appears":
            target: dict[str, Any] = {
                "kind": "image",
                "patch": str(args.get("patch") or args.get("image") or ""),
                "window": str(args.get("window") or ""),
                "rel": args.get("rel"),
            }
        else:
            target = {
                "kind": "anchor_text",
                "text": str(args.get("text") or ""),
                "window": str(args.get("window") or ""),
                "rel": args.get("rel"),
            }
        result = await self._locator.locate(target, frame, check_cancel=self._check_cancel)
        found = bool(getattr(result, "ok", False))
        return (not found) if expect == "text_disappears" else found

    async def _do_wait_for(self, step: RoutineStep, step_no: int) -> None:
        args = self._expand_args(step.args)
        timeout_ms = int(step.timeout_ms) if step.timeout_ms else DEFAULT_WAIT_TIMEOUT_MS
        started = time.monotonic()
        deadline = started + timeout_ms / 1000.0
        while True:
            self._check_cancel()
            self._check_wall_budget()
            if await self._eval_predicate(step.expect, args):
                break
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                elapsed_ms = round((time.monotonic() - started) * 1000.0, 1)
                await self._emit(
                    "routine.step",
                    run_id=self.run_id,
                    step=step_no,
                    kind="wait_for",
                    ok=False,
                    elapsed_ms=elapsed_ms,
                )
                await self._fail_step(
                    step_no,
                    "wait_for",
                    step.expect,
                    expected=json.dumps(args, ensure_ascii=False, sort_keys=True),
                    observed=f"timeout after {timeout_ms}ms",
                    timeout_ms=timeout_ms,
                    elapsed_ms=elapsed_ms,
                )
                return
            await asyncio.sleep(min(WAIT_POLL_INTERVAL_S, remaining))
        elapsed_ms = round((time.monotonic() - started) * 1000.0, 1)
        line = f"wait_for {step.expect} {json.dumps(args, ensure_ascii=False, sort_keys=True)} -> ok ({elapsed_ms:.0f} ms)"
        await self._emit(
            "routine.step",
            run_id=self.run_id,
            step=step_no,
            kind="wait_for",
            raw=line,
            ok=True,
            elapsed_ms=elapsed_ms,
        )
        self.completed_steps.append(line)

    async def _do_if(self, step: RoutineStep, step_no: int) -> None:
        condition = step.condition or {}
        expect = str(condition.get("kind") or condition.get("expect") or "")
        args = {key: self._expand(value) for key, value in condition.items() if key not in ("kind", "expect")}
        self._check_cancel()
        matched = await self._eval_predicate(expect, args) if expect else False
        branch = step.then if matched else step.else_
        if branch:
            await self._run_block(branch)

    async def _do_loop(self, step: RoutineStep, step_no: int) -> None:
        max_iterations = step.max_iterations
        if not isinstance(max_iterations, int) or isinstance(max_iterations, bool) or max_iterations <= 0:
            await self._fail_step(
                step_no,
                "loop",
                "loop_max_iterations",
                expected="max_iterations ≥ 1",
                observed=str(max_iterations),
            )
            return
        for _ in range(max_iterations):
            self._check_cancel()
            self._check_wall_budget()
            self._consume_step_budget()
            await self._run_block(step.steps)
            if self._fail is not None:
                return

    async def _do_call(self, step: RoutineStep, step_no: int) -> None:
        target = self._scripts.get(step.routine)
        if target is None:
            await self._fail_step(
                step_no,
                "call",
                "call_unknown_routine",
                expected=step.routine,
                observed="未找到被调用的流程",
            )
            return
        if step.routine == self.script.id or self._call_depth >= MAX_CALL_DEPTH:
            await self._fail_step(
                step_no,
                "call",
                "call_depth_exceeded",
                expected=f"call depth ≤ {MAX_CALL_DEPTH} 且不递归",
                observed=step.routine,
            )
            return
        self._call_depth += 1
        try:
            await self._run_block(target.steps)
        finally:
            self._call_depth -= 1

    async def _fail_step(
        self,
        step_no: int,
        step_kind: str,
        check: str,
        *,
        expected: Any = "",
        observed: Any = "",
        timeout_ms: int | None = None,
        elapsed_ms: float | None = None,
    ) -> None:
        self._fail = {
            "reason": check,
            "step": step_no,
            "step_kind": step_kind,
            "check": check,
            "expected": expected,
            "observed": observed,
            "timeout_ms": timeout_ms,
            "elapsed_ms": elapsed_ms if elapsed_ms is not None else round(self._elapsed_ms(), 1),
            "tiers_tried": [],
        }
        await self._emit(
            "routine.assert_failed",
            run_id=self.run_id,
            step=step_no,
            check=check,
            expected=expected,
            observed=observed,
            timeout_ms=timeout_ms,
        )

    # -- terminal states ---------------------------------------------------

    async def _finish_completed(self) -> dict[str, Any]:
        self.phase = RunPhase.COMPLETED
        elapsed_ms = round(self._elapsed_ms(), 1)
        await self._emit(
            "routine.completed",
            run_id=self.run_id,
            steps_executed=self.steps_executed,
            elapsed_ms=elapsed_ms,
            llm_calls=0,
        )
        try:
            self.runtime.memory.append_assistant(
                f"Routine {self.script.id}@{self.script.version} completed in {self.steps_executed} steps.",
                tag="routine_completed",
            )
        except Exception:
            pass
        return {
            "status": RunResult.COMPLETED.value,
            "routine_id": self.script.id,
            "routine_version": self.script.version,
            "run_id": self.run_id,
            "goal": self.goal,
            "steps_executed": self.steps_executed,
            "elapsed_ms": elapsed_ms,
            "llm_calls": 0,
        }

    def _divergence_path(self, divergence_id: str) -> Path:
        events_path = getattr(self.runtime.history, "events_path", None)
        base = Path(events_path).parent if events_path is not None else Path(self.runtime.cfg.context.runs_dir)
        return base / "divergences" / f"{divergence_id}.json"

    def _atomic_write_json(self, path: Path, payload: Mapping[str, Any]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, path)

    def _write_divergence_record(self, resolution_path: str) -> str:
        """Write the ``routine.divergence/v1`` record (before seed_context, spec §5.4)."""
        divergence_id = f"div_{time.strftime('%Y%m%dT%H%M%S')}_{uuid.uuid4().hex[:6]}"
        fail = self._fail or {}
        now = datetime.now()
        record: dict[str, Any] = {
            "schema": "routine.divergence/v1",
            "divergence_id": divergence_id,
            "ts": time.time(),
            "ts_str": now.strftime("%Y-%m-%d %H:%M:%S.%f")[:-3],
            "run_id": self.run_id,
            "session_id": getattr(self.runtime.history, "session_id", ""),
            "routine": {
                "id": self.script.id,
                "version": self.script.version,
                "status": self.script.status,
                "script_sha256": script_sha256(self.script.raw or {}),
            },
            "goal": self.goal,
            "params": self._redacted_params(),
            "failure": {
                "code": str(fail.get("check") or fail.get("reason") or "ROUTINE_FAILED").upper(),
                "step": fail.get("step", self.step_no),
                "step_kind": fail.get("step_kind", ""),
                "message": str(fail.get("observed") or ""),
                "expectation": {
                    "check": fail.get("check", ""),
                    "expected": fail.get("expected", ""),
                },
                "observed": {"summary": fail.get("observed", "")},
                "budget": {
                    "steps_used": self.steps_executed,
                    "elapsed_ms": round(self._elapsed_ms(), 1),
                },
            },
            "completed_steps": [
                {"step": index, "kind": "action", "raw": raw, "ok": True}
                for index, raw in enumerate(self.completed_steps, start=1)
            ],
            "vars": self._redacted_params(),
            "resolution": {"path": resolution_path},
            "redaction": {
                "applied": bool(self._secret_names),
                "fields": sorted(self._secret_names),
            },
        }
        try:
            self._atomic_write_json(self._divergence_path(divergence_id), record)
        except Exception:
            pass
        self.divergence_id = divergence_id
        return divergence_id

    def _resolve_divergence(self, divergence_id: str, llm_result: Mapping[str, Any] | None) -> None:
        """Back-fill the divergence ``resolution`` after the LLM fallback returns."""
        path = self._divergence_path(divergence_id)
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            return
        status = str((llm_result or {}).get("status") or "")
        resolution = record.get("resolution") or {}
        resolution.update(
            {
                "path": "escalated",
                "llm_outcome": status or "unknown",
                "recovered": status == "completed",
                "resolved_ts": time.time(),
            }
        )
        record["resolution"] = resolution
        try:
            self._atomic_write_json(path, record)
        except Exception:
            pass

    def _frame_seq(self) -> int | None:
        frame = getattr(self.runtime, "_latest_frame", None)
        return getattr(frame, "seq", None) if frame is not None else None

    def _experience_hints(self) -> list[str]:
        try:
            resolver = getattr(self.runtime, "_resolve_experience_store", None)
            store = resolver() if callable(resolver) else None
            if store is None:
                return []
            from ..context.experience_inject import build_experience_hints

            return build_experience_hints(
                store,
                self.goal,
                config=self.runtime.cfg.experience,
                target=self._target(),
            )
        except Exception:
            return []

    def _build_seed_context(self, divergence_id: str) -> dict[str, Any]:
        fail = self._fail or {}
        redacted = self._redacted_params()
        escalation = RoutineEscalation(
            routine_id=self.script.id,
            routine_version=self.script.version,
            goal=self.goal,
            params=dict(redacted),
            completed_steps=list(self.completed_steps),
            divergence={
                "step": fail.get("step", self.step_no),
                "step_kind": fail.get("step_kind", ""),
                "expectation": str(fail.get("expected") or ""),
                "observed": str(fail.get("observed") or ""),
                "tiers_tried": list(fail.get("tiers_tried") or []),
                "elapsed_ms": fail.get("elapsed_ms", round(self._elapsed_ms(), 1)),
            },
            vars=dict(redacted),
            frame_seq=self._frame_seq(),
            fallback_index=self.fallback_used + 1,
            divergence_id=divergence_id,
            experience_hints=self._experience_hints(),
            secret_params=tuple(sorted(self._secret_names)),
        )
        return escalation.to_seed_context()

    async def _handle_failure(self) -> dict[str, Any]:
        fail = dict(self._fail or {})
        mode = str((self.script.on_failure or {}).get("mode") or "escalate").strip().lower()
        if mode != "escalate" or self.fallback_used >= self._max_fallbacks():
            self.phase = RunPhase.FAILED
            reason = str(fail.get("reason") or "failed")
            await self._emit(
                "routine.failed",
                run_id=self.run_id,
                step=fail.get("step", self.step_no),
                reason=reason,
            )
            return {
                "status": RunResult.FAILED.value,
                "routine_id": self.script.id,
                "routine_version": self.script.version,
                "run_id": self.run_id,
                "goal": self.goal,
                "steps_executed": self.steps_executed,
                "elapsed_ms": round(self._elapsed_ms(), 1),
                "llm_calls": 0,
                "reason": reason,
                "failure": fail,
            }

        self.phase = RunPhase.ESCALATING
        # Spec §8 / T8: a pending Esc/stop scheduled during `routine.assert_failed` must
        # land before the hand-off — yield once, then check the cancel flag again.
        await asyncio.sleep(0)
        self._check_cancel()
        divergence_id = self._write_divergence_record("escalated")
        seed = self._build_seed_context(divergence_id)
        self._check_cancel()
        self.fallback_used += 1
        self.phase = RunPhase.HANDED_OFF
        self.runtime._state = "running"
        self.runtime._task_kind = "routine_fallback"
        await self._emit(
            "routine.escalated",
            run_id=self.run_id,
            step=fail.get("step", self.step_no),
            reason=str(fail.get("reason") or "assert_failed"),
            fallback_index=self.fallback_used,
            divergence_id=divergence_id,
        )
        llm_result = await self.runtime._run_goal(
            self.goal,
            source="routine_fallback",
            seed_context=seed,
        )
        self._resolve_divergence(divergence_id, llm_result if isinstance(llm_result, Mapping) else None)
        return {
            "status": RunResult.ESCALATED.value,
            "routine_id": self.script.id,
            "routine_version": self.script.version,
            "run_id": self.run_id,
            "goal": self.goal,
            "steps_executed": self.steps_executed,
            "elapsed_ms": round(self._elapsed_ms(), 1),
            "llm_calls": self.fallback_used,
            "seed_context": seed,
            "divergence_id": divergence_id,
            "fallback_used": self.fallback_used,
            "llm_status": (llm_result or {}).get("status") if isinstance(llm_result, Mapping) else None,
        }
