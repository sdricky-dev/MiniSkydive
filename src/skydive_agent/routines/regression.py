"""Regression cases, offline fixture runner and coverage checks (spec: failure-injection §8).

A ``routine.regression/v1`` case describes a repeatable replay scenario:

* ``kind: fixture`` — recorded frames + hand-written/recorded OCR fixtures + a fake
  executor and clock; runs fully offline (CI safe);
* ``kind: golden_trace`` — same fixture machinery, expectations auto-generated from a
  successful compiled plan;
* ``kind: live`` — real desktop run; skipped in CI (requires ``live_tests=true``).

The runner drives the real :class:`~skydive_agent.routines.runner.RoutineRunner`
against a lightweight :class:`FixtureRuntime` (no OS calls, no network, no LLM by
default).  The result JSON uses schema ``routine.regression.result/v1`` and the exit
codes of spec §8.5 (0 all pass, 1 failures, 2 config/parse error, 3 missing coverage).
"""
from __future__ import annotations

import asyncio
import json
import os
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

from ..config import AppConfig
from ..types import ActionCommand, ActionResult, ScreenFrame
from .compiler import dry_run_plan
from .inject import InjectionError, version_matches
from .lint import lint_script
from .locators import (
    TIER_AX,
    TIER_ROI,
    TIER_SCREEN,
    TIER_WINDOW,
    AxElement,
    FrameOCR,
    Locator,
    OcrHit,
    TierResult,
    WindowInfo,
)
from .runner import RoutineRunner
from .schema import RoutineScript, RoutineStep, parse_script
from .state import TaskKind
from .store import (
    RoutineStoreError,
    dump_yaml,
    load_mapping_file,
    load_script_file,
    parse_yaml_text,
)

CASE_SCHEMA = "routine.regression/v1"
RESULT_SCHEMA = "routine.regression.result/v1"

CASE_KINDS: tuple[str, ...] = ("fixture", "golden_trace", "live")

#: Required case types per routine (spec §8.4) — the value is the human hint.
CASE_TYPE_HINTS: dict[str, str] = {
    "happy": "正常路径：final_status=completed、0 次 LLM、0 条 divergence",
    "locator_fallback": "定位回退：注入第 1 层 miss → 第 2/3 层命中，不进入兜底",
    "failure_fallback": "失败兜底：注入全层 miss 或断言失败 → escalated + DivergenceRecord + seed_context",
    "failure_abort": "失败中止：on_failure=abort 或 max_llm_fallbacks=0 时失败后不调 LLM，直接 failed",
    "budget": "预算超限：步数 / loop.max_iterations / 墙钟超限",
    "cancellation": "取消：wait_for 长等待时触发 Esc → cancelled，不生成 divergence",
    "secret_redaction": "脱敏：金丝雀值不出现在事件 / history / 记录 / seed_context",
    "trigger_hygiene": "触发词卫生：过短 / 重叠 / 噪声 trigger 被 lint 拒绝或不被路由命中",
}

_LOCATOR_EXPECTS = frozenset({"text_appears", "text_disappears", "image_appears"})

#: Locator tiers, imported separately to keep the subclass small.
_TIER_NUMBERS = (TIER_AX, TIER_ROI, TIER_WINDOW, TIER_SCREEN)


class RegressionError(ValueError):
    """Invalid regression case / fixture (three error elements)."""

    def __init__(self, message: str, *, field: str = "", hint: str = "") -> None:
        super().__init__(message)
        self.message = message
        self.field = field
        self.hint = hint

    def __str__(self) -> str:  # pragma: no cover - trivial
        return self.message


# ---------------------------------------------------------------------------
# case model
# ---------------------------------------------------------------------------


@dataclass
class RegressionCase:
    """A parsed ``routine.regression/v1`` case."""

    id: str
    routine_id: str
    applies_to: str = ""
    kind: str = "fixture"
    tags: list[str] = field(default_factory=list)
    fixture: dict[str, Any] = field(default_factory=dict)
    params: dict[str, Any] = field(default_factory=dict)
    inject: list[Any] = field(default_factory=list)
    expect: dict[str, Any] = field(default_factory=dict)
    goal: str = ""
    path: str = ""
    raw: dict[str, Any] = field(default_factory=dict)
    schema: str = CASE_SCHEMA

    def matches_version(self, version: int) -> bool:
        return version_matches(self.applies_to, version)

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "schema": self.schema,
            "id": self.id,
            "routine_id": self.routine_id,
            "kind": self.kind,
            "tags": list(self.tags),
            "params": dict(self.params),
            "inject": list(self.inject),
            "expect": dict(self.expect),
        }
        if self.applies_to:
            payload["applies_to"] = self.applies_to
        if self.fixture:
            payload["fixture"] = dict(self.fixture)
        if self.goal:
            payload["goal"] = self.goal
        return payload


def parse_case(payload: Any, *, path: str = "") -> RegressionCase:
    if not isinstance(payload, Mapping):
        raise RegressionError(
            "回归用例必须是对象",
            field="case",
            hint='写成 `schema: routine.regression/v1`、`id`、`routine_id`、`kind: fixture`、`expect: {...}`',
        )
    schema = payload.get("schema") or CASE_SCHEMA
    if schema != CASE_SCHEMA:
        raise RegressionError(
            f"schema 必须为 {CASE_SCHEMA!r}，实际为 {schema!r}",
            field="schema",
            hint=f"写成 `schema: {CASE_SCHEMA}`",
        )
    case_id = str(payload.get("id") or "").strip()
    routine_id = str(payload.get("routine_id") or "").strip()
    if not case_id:
        raise RegressionError("回归用例缺少 `id`", field="id", hint="例如 `id: calc-open__happy`")
    if not routine_id:
        raise RegressionError("回归用例缺少 `routine_id`", field="routine_id", hint="写目标流程的 id")
    kind = str(payload.get("kind") or "fixture").strip()
    if kind not in CASE_KINDS:
        raise RegressionError(
            f"用例 `{case_id}` 的 kind {kind!r} 不受支持",
            field="kind",
            hint="允许值：" + " | ".join(CASE_KINDS),
        )
    tags_raw = payload.get("tags") or []
    if not isinstance(tags_raw, list) or any(not isinstance(t, str) for t in tags_raw):
        raise RegressionError(
            f"用例 `{case_id}` 的 tags 必须是字符串数组",
            field="tags",
            hint="例如 `tags: [happy, locator]`",
        )
    fixture = payload.get("fixture") or {}
    if kind == "fixture" and not fixture:
        raise RegressionError(
            f"fixture 用例 `{case_id}` 必须声明 `fixture.package` 与 `fixture.manifest`",
            field="fixture",
            hint="例如 `fixture: {package: routines/tests/<id>/fixtures/<case>/, manifest: manifest.json}`",
        )
    if fixture and not isinstance(fixture, Mapping):
        raise RegressionError(
            f"用例 `{case_id}` 的 fixture 必须是对象",
            field="fixture",
            hint="写成 `fixture: {package: ..., manifest: manifest.json}`",
        )
    params = payload.get("params") or {}
    if not isinstance(params, Mapping):
        raise RegressionError(f"用例 `{case_id}` 的 params 必须是对象", field="params", hint="写成键值对")
    inject = payload.get("inject") or []
    if not isinstance(inject, list):
        raise RegressionError(
            f"用例 `{case_id}` 的 inject 必须是规则数组",
            field="inject",
            hint="每项是一条 FailureInjectionRule（见 §6.3）",
        )
    expect = payload.get("expect") or {}
    if not isinstance(expect, Mapping):
        raise RegressionError(f"用例 `{case_id}` 的 expect 必须是对象", field="expect", hint="至少写 final_status")
    applies_to = str(payload.get("applies_to") or "")
    try:
        version_matches(applies_to, 1)
    except InjectionError as exc:
        raise RegressionError(
            f"用例 `{case_id}` 的 applies_to 无法解析：{exc.message}",
            field="applies_to",
            hint=exc.hint,
        ) from exc
    return RegressionCase(
        id=case_id,
        routine_id=routine_id,
        applies_to=applies_to,
        kind=kind,
        tags=[str(t) for t in tags_raw],
        fixture=dict(fixture),
        params=dict(params),
        inject=list(inject),
        expect=dict(expect),
        goal=str(payload.get("goal") or ""),
        path=path,
        raw=dict(payload),
    )


def load_case(path: str | Path) -> RegressionCase:
    p = Path(path).expanduser()
    if not p.is_file():
        raise RegressionError(
            f"回归用例文件不存在：{p}",
            field="path",
            hint="确认路径；用例位于 `routines/tests/<routine_id>/<case_id>.yaml`",
        )
    try:
        payload = load_mapping_file(p, source=str(p))
    except RoutineStoreError as exc:
        raise RegressionError(
            f"回归用例无法解析：{exc.message}",
            field=exc.field or "path",
            hint=exc.hint or "检查 YAML/JSON 语法",
        ) from exc
    return parse_case(payload, path=str(p))


def discover_cases(routines_root: str | Path, routine_id: str) -> list[RegressionCase]:
    """Load every case under ``<routines_root>/tests/<routine_id>/`` (yaml/json)."""
    directory = Path(routines_root).expanduser() / "tests" / routine_id
    if not directory.is_dir():
        return []
    cases: list[RegressionCase] = []
    for pattern in ("*.yaml", "*.yml", "*.json"):
        for path in sorted(directory.glob(pattern)):
            if path.is_dir():
                continue
            try:
                cases.append(load_case(path))
            except RegressionError:
                continue
    return cases


# ---------------------------------------------------------------------------
# fixtures: OCR / windows / locator / executor / runtime
# ---------------------------------------------------------------------------


class FixtureOCR:
    """Offline OCR provider backed by ``manifest["ocr"]`` (frame seq → hits)."""

    def __init__(self, ocr_map: Mapping[str, Any]) -> None:
        self.ocr_map: dict[str, list[dict[str, Any]]] = {
            str(key): [dict(item) for item in (value or [])] for key, value in dict(ocr_map).items()
        }
        self.available = True

    def __call__(self, frame: Any, region: Any) -> list[OcrHit]:
        seq = str(getattr(frame, "seq", "") or "")
        raw_hits = self.ocr_map.get(seq, [])
        out: list[OcrHit] = []
        for item in raw_hits:
            bbox = tuple(float(v) for v in item.get("bbox", (0, 0, 0, 0)))
            if region is not None:
                cx = (bbox[0] + bbox[2]) / 2.0
                cy = (bbox[1] + bbox[3]) / 2.0
                x1, y1, x2, y2 = (float(v) for v in region)
                if not (x1 <= cx <= x2 and y1 <= cy <= y2):
                    continue
            out.append(
                OcrHit(
                    text=str(item.get("text") or ""),
                    bbox=bbox,  # type: ignore[arg-type]
                    confidence=float(item.get("confidence", 1.0)),
                )
            )
        return out


class FixtureLocator(Locator):
    """The real locator funnel with fixture providers and injectable tier misses."""

    def __init__(
        self,
        *,
        ocr: FixtureOCR,
        windows: Any = None,
        ax: Any = None,
    ) -> None:
        super().__init__(ocr=ocr, windows=windows, ax=ax, ocr_cache=False)
        self.forced_miss_tiers: set[int] = set()

    def _forced(self, tier: int) -> bool:
        return tier in self.forced_miss_tiers

    def _tier_ax(self, target: Any, window: Any) -> tuple[TierResult, Any]:
        if self._forced(TIER_AX):
            return TierResult(TIER_AX, "miss", detail="injected tier_miss"), None
        return super()._tier_ax(target, window)

    def _tier_roi(self, target: Any, frame: Any, window: Any, frame_size: Any) -> tuple[TierResult, Any]:
        if self._forced(TIER_ROI):
            return TierResult(TIER_ROI, "miss", detail="injected tier_miss"), None
        return super()._tier_roi(target, frame, window, frame_size)

    def _tier_window_ocr(self, target: Any, frame: Any, window: Any) -> tuple[TierResult, Any]:
        if self._forced(TIER_WINDOW):
            return TierResult(TIER_WINDOW, "miss", detail="injected tier_miss"), None
        return super()._tier_window_ocr(target, frame, window)

    def _tier_screen_ocr(self, target: Any, frame: Any) -> tuple[TierResult, Any]:
        if self._forced(TIER_SCREEN):
            return TierResult(TIER_SCREEN, "miss", detail="injected tier_miss"), None
        return super()._tier_screen_ocr(target, frame)

    async def locate(self, target: Any, frame: Any, *, window: Any = None, check_cancel: Any = None) -> Any:
        try:
            return await super().locate(target, frame, window=window, check_cancel=check_cancel)
        finally:
            self.forced_miss_tiers.clear()


class FakeExecutor:
    """Records ActionCommands and advances the fixture frame after each action."""

    def __init__(self, runtime: "FixtureRuntime", frames: Sequence[ScreenFrame]) -> None:
        self.runtime = runtime
        self.frames = list(frames)
        self.index = 0
        self.commands: list[ActionCommand] = []
        self.fail_on: set[str] = set()

    async def execute(self, cmd: ActionCommand, frame: ScreenFrame | None) -> ActionResult:
        self.commands.append(cmd)
        if cmd.verb in self.fail_on:
            return ActionResult(command=cmd, ok=False, error="fixture executor error", elapsed_ms=1.0, simulated=True)
        if self.index + 1 < len(self.frames):
            self.index += 1
            self.runtime._latest_frame = self.frames[self.index]
        return ActionResult(command=cmd, ok=True, elapsed_ms=1.0, simulated=True)


class _FixtureHistory:
    def __init__(self, session_dir: Path) -> None:
        self.session_id = "fixture"
        self.events_path = session_dir / "events.jsonl"
        self.history_path = session_dir / "history.txt"
        self.event_seq = 0
        self.logged_actions: list[tuple[int, str]] = []

    def log_actions(self, step: int, raw: str, results: Any = None, **kwargs: Any) -> None:
        self.logged_actions.append((int(step), str(raw)))
        self.event_seq += 1

    def log_user_input(self, text: str, **kwargs: Any) -> None:
        self.event_seq += 1


class _FixtureMemory:
    def __init__(self) -> None:
        self.turns: list[dict[str, Any]] = []

    def append_user(self, text: str, frame: Any = None, tag: str = "") -> None:
        self.turns.append({"role": "user", "text": text, "tag": tag})

    def append_assistant(self, text: str, tag: str = "") -> None:
        self.turns.append({"role": "assistant", "text": text, "tag": tag})

    def record_usage(self, usage: Any) -> None:
        return None

    def stats(self) -> dict[str, Any]:
        return {}


class FixtureRuntime:
    """Minimal runtime surface consumed by :class:`RoutineRunner` (no OS, no network)."""

    def __init__(
        self,
        cfg: AppConfig,
        manifest: Mapping[str, Any],
        session_dir: Path,
        *,
        fallback_status: str = "completed",
        focus_app: str = "",
        window_title: str = "",
    ) -> None:
        self.cfg = cfg
        self.manifest = dict(manifest)
        self.history = _FixtureHistory(session_dir)
        self.memory = _FixtureMemory()
        self.events: list[dict[str, Any]] = []
        self._cancel_event = asyncio.Event()
        self._cancel_reason: str | None = None
        self._state = "routine_running"
        self._task_kind = "routine"
        self._latest_frame: ScreenFrame | None = None
        self._fallback_status = fallback_status
        self._focus_app = focus_app
        self._window_title = window_title
        self.last_seed_context: dict[str, Any] | None = None
        self._experience_hints: list[str] = []
        self.executor = FakeExecutor(self, [])

    async def _emit(self, event_type: str, **data: Any) -> None:
        self.events.append({"type": event_type, "data": data, "ts": time.time()})

    def _resolved_target(self) -> str:
        return "macos"

    def _resolve_experience_store(self) -> None:
        return None

    async def _run_goal(self, goal: str, *, source: str = "", seed_context: Any = None, **kwargs: Any) -> dict[str, Any]:
        self.last_seed_context = dict(seed_context or {})
        steps: list[dict[str, Any]] = []
        if self._fallback_status == "completed":
            steps = [{"step": 1, "actions": [{"raw": 'say "fallback completed"', "ok": True}]}]
        return {
            "status": self._fallback_status,
            "goal": goal,
            "run_id": "fixture-fallback",
            "steps": steps,
            "total_steps": len(steps),
            "last_reflection": None,
        }


def _make_frame(raw: Mapping[str, Any], *, default_seq: int) -> ScreenFrame:
    seq = int(raw.get("seq", default_seq) or default_seq)
    width = int(raw.get("width", 1280) or 1280)
    height = int(raw.get("height", 800) or 800)
    return ScreenFrame(jpeg_bytes=b"", width=width, height=height, seq=seq)


def _make_windows(manifest: Mapping[str, Any]) -> list[WindowInfo]:
    out: list[WindowInfo] = []
    raw_windows = manifest.get("windows")
    if raw_windows is None:
        focus = manifest.get("focus") or {}
        win = focus.get("window") if isinstance(focus, Mapping) else None
        if isinstance(win, Mapping):
            raw_windows = [win]
        else:
            raw_windows = []
    for item in raw_windows or []:
        if not isinstance(item, Mapping):
            continue
        bounds = item.get("bounds") or (0.0, 0.0, 1280.0, 800.0)
        out.append(
            WindowInfo(
                app=str(item.get("app") or ""),
                title=str(item.get("title") or ""),
                bounds=tuple(float(v) for v in bounds),  # type: ignore[arg-type]
                display_id=item.get("display_id"),
            )
        )
    return out


def _make_ax_provider(manifest: Mapping[str, Any]) -> Any:
    raw_ax = manifest.get("ax")
    if not raw_ax:
        return None

    def provider(window: Any) -> list[AxElement]:
        out: list[AxElement] = []
        for item in raw_ax:
            if not isinstance(item, Mapping):
                continue
            bounds = item.get("bounds") or (0.0, 0.0, 0.0, 0.0)
            out.append(
                AxElement(
                    text=str(item.get("text") or ""),
                    role=str(item.get("role") or ""),
                    bounds=tuple(float(v) for v in bounds),  # type: ignore[arg-type]
                    window=str(item.get("window") or ""),
                )
            )
        return out

    return provider


def _load_manifest(package: Path, manifest_name: str) -> dict[str, Any]:
    manifest_path = package / manifest_name
    if not manifest_path.is_file():
        raise RegressionError(
            f"fixture manifest 不存在：{manifest_path}",
            field="fixture.manifest",
            hint="在 fixture package 目录下创建 manifest.json（含 initial_frame/frames/focus/ocr）",
        )
    try:
        payload = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise RegressionError(
            f"fixture manifest 无法解析：{exc}",
            field="fixture.manifest",
            hint=f"检查 {manifest_path} 是否为合法 JSON",
        ) from exc
    if not isinstance(payload, dict):
        raise RegressionError(
            "fixture manifest 必须是 JSON 对象",
            field="fixture.manifest",
            hint="顶层包含 initial_frame / frames / focus / ocr 等字段",
        )
    return payload


def _resolve_package(package: str, routines_root: Path | None, case_path: str) -> Path:
    raw = Path(package).expanduser()
    candidates: list[Path] = []
    if raw.is_absolute():
        candidates.append(raw)
    else:
        if routines_root is not None:
            candidates.extend([routines_root.parent / raw, routines_root / raw])
        if case_path:
            candidates.append(Path(case_path).expanduser().parent / raw)
        candidates.append(Path.cwd() / raw)
    for candidate in candidates:
        if candidate.is_dir():
            return candidate
    raise RegressionError(
        f"fixture package 目录不存在：{package}",
        field="fixture.package",
        hint=f"尝试过：{', '.join(str(c) for c in candidates)}；确认 package 路径相对仓库根或 routines 根",
    )


# ---------------------------------------------------------------------------
# running one case
# ---------------------------------------------------------------------------


def _norm(text: Any) -> str:
    return " ".join(str(text or "").split())


def _actual_summary(runner_result: Mapping[str, Any], events: Sequence[Mapping[str, Any]], actions: Sequence[str], divergences: int) -> dict[str, Any]:
    target_tiers: dict[str, int] = {}
    for event in events:
        if event.get("type") == "routine.step":
            data = event.get("data") or {}
            if data.get("target_tier") is not None:
                target_tiers[str(data.get("step"))] = int(data["target_tier"])
    return {
        "final_status": runner_result.get("status"),
        "llm_calls": int(runner_result.get("llm_calls") or 0),
        "steps_executed": int(runner_result.get("steps_executed") or 0),
        "actions": list(actions),
        "divergences": int(divergences),
        "target_tiers": target_tiers,
    }


def _diff_expect(expect: Mapping[str, Any], actual: Mapping[str, Any], event_types: Sequence[str]) -> list[dict[str, Any]]:
    diff: list[dict[str, Any]] = []
    if "final_status" in expect and expect["final_status"] != actual["final_status"]:
        diff.append({"path": "final_status", "expected": expect["final_status"], "actual": actual["final_status"]})
    if "llm_calls" in expect and int(expect["llm_calls"]) != actual["llm_calls"]:
        diff.append({"path": "llm_calls", "expected": expect["llm_calls"], "actual": actual["llm_calls"]})
    if "steps_executed" in expect and int(expect["steps_executed"]) != actual["steps_executed"]:
        diff.append({"path": "steps_executed", "expected": expect["steps_executed"], "actual": actual["steps_executed"]})
    if "divergences" in expect and int(expect["divergences"]) != actual["divergences"]:
        diff.append({"path": "divergences", "expected": expect["divergences"], "actual": actual["divergences"]})
    if "actions" in expect:
        expected_actions = list(expect.get("actions") or [])
        actual_actions = list(actual.get("actions") or [])
        for index in range(max(len(expected_actions), len(actual_actions))):
            want = expected_actions[index] if index < len(expected_actions) else None
            got = actual_actions[index] if index < len(actual_actions) else None
            if want is None or got is None or _norm(want) != _norm(got):
                diff.append({"path": f"actions[{index}]", "expected": want, "actual": got})
    if "target_tiers" in expect:
        expected_tiers = {str(k): int(v) for k, v in (expect.get("target_tiers") or {}).items()}
        actual_tiers = {str(k): int(v) for k, v in (actual.get("target_tiers") or {}).items()}
        for step, want in expected_tiers.items():
            got = actual_tiers.get(step)
            if want != got:
                diff.append({"path": f"target_tiers[{step}]", "expected": want, "actual": got})
    for event_type in expect.get("events_must_include") or []:
        if event_type not in event_types:
            diff.append({"path": "events_must_include", "expected": event_type, "actual": None})
    for event_type in expect.get("events_must_exclude") or []:
        if event_type in event_types:
            diff.append({"path": "events_must_exclude", "expected": f"not {event_type}", "actual": event_type})
    return diff


def run_case(
    case: RegressionCase,
    script: RoutineScript,
    *,
    routines_root: str | Path | None = None,
    test_cfg: Any = None,
    max_llm_fallbacks: int = 1,
) -> dict[str, Any]:
    """Execute one regression case offline and return its result record."""
    started = time.perf_counter()
    base: dict[str, Any] = {
        "case_id": case.id,
        "status": "fail",
        "duration_ms": 0.0,
        "expected": dict(case.expect),
        "diff": [],
    }
    if case.routine_id != script.id:
        base["diff"] = [{"path": "routine_id", "expected": case.routine_id, "actual": script.id}]
        base["status"] = "error"
        return base
    if not case.matches_version(script.version):
        base["status"] = "skipped"
        base["note"] = f"applies_to={case.applies_to!r} 不匹配当前版本 v{script.version}"
        return base
    if case.kind == "live":
        base["status"] = "skipped"
        base["note"] = "live 用例需要真机桌面，CI 中跳过（需 [routines.test] live_tests=true 手动运行）"
        return base

    root = Path(routines_root).expanduser() if routines_root is not None else None
    try:
        if case.kind in ("fixture", "golden_trace"):
            package = _resolve_package(str(case.fixture.get("package") or ""), root, case.path)
            manifest = _load_manifest(package, str(case.fixture.get("manifest") or "manifest.json"))
        else:  # pragma: no cover - defensive
            manifest = {}
    except RegressionError as exc:
        base["status"] = "error"
        base["diff"] = [{"path": exc.field or "fixture", "expected": "可加载的 fixture", "actual": exc.message}]
        return base

    focus = manifest.get("focus") if isinstance(manifest.get("focus"), Mapping) else {}
    focus_app = str(focus.get("app") or "")
    window_title = ""
    windows = _make_windows(manifest)
    if windows:
        window_title = windows[0].title
    initial_raw = manifest.get("initial_frame") or {"seq": 1, "width": 1280, "height": 800}
    initial = _make_frame(initial_raw if isinstance(initial_raw, Mapping) else {"seq": 1}, default_seq=1)
    frames = [initial]
    for index, raw_frame in enumerate(manifest.get("frames") or [], start=2):
        frames.append(_make_frame(raw_frame if isinstance(raw_frame, Mapping) else {}, default_seq=index))

    session_tmp = tempfile.TemporaryDirectory(prefix="routine-regression-")
    try:
        session_dir = Path(session_tmp.name)
        cfg = AppConfig()
        cfg.context.runs_dir = str(session_dir)
        cfg.routines.dir = str(root) if root is not None else "routines"
        cfg.routines.max_llm_fallbacks = max_llm_fallbacks
        if test_cfg is not None:
            cfg.routines.test = test_cfg
        fallback_raw = manifest.get("fallback") if isinstance(manifest.get("fallback"), Mapping) else {}
        fallback_status = str(fallback_raw.get("status") or "completed")
        runtime = FixtureRuntime(
            cfg,
            manifest,
            session_dir,
            fallback_status=fallback_status,
            focus_app=focus_app,
            window_title=window_title,
        )
        runtime._latest_frame = initial
        runtime.executor = FakeExecutor(runtime, frames)
        ocr_provider = FixtureOCR(manifest.get("ocr") or {})
        ax_provider = _make_ax_provider(manifest)
        windows_provider = (lambda: windows) if windows else None
        locator = FixtureLocator(ocr=ocr_provider, windows=windows_provider, ax=ax_provider)

        async def predicate(expect: str, args: Mapping[str, Any]) -> bool:
            if expect == "app_frontmost":
                want = str(args.get("app") or "").strip().lower()
                return bool(focus_app and want and (want in focus_app.lower() or focus_app.lower() in want))
            if expect == "window_title":
                want = str(args.get("title") or args.get("text") or "").strip().lower()
                return bool(window_title and want and want in window_title.lower())
            return False

        goal = case.goal or (script.triggers[0] if script.triggers else script.id)
        params = dict(case.params)
        for name, spec in (script.params or {}).items():
            if name not in params and isinstance(spec, Mapping) and "default" in spec:
                params[name] = spec["default"]
        try:
            goal = goal.format(**params)
        except (KeyError, IndexError, ValueError):
            pass

        runner = RoutineRunner(
            runtime,
            script,
            goal=goal,
            params=params,
            predicate=predicate,
            locator=locator,
            injection_rules=case.inject or None,
        )
        cancel_after_ms = manifest.get("cancel_after_ms") or case.raw.get("cancel_after_ms")

        async def _run_runner() -> dict[str, Any]:
            if cancel_after_ms:
                async def _trigger_cancel() -> None:
                    await asyncio.sleep(max(0.0, float(cancel_after_ms) / 1000.0))
                    runtime._cancel_reason = str(manifest.get("cancel_reason") or "user_esc")
                    runtime._cancel_event.set()

                asyncio.create_task(_trigger_cancel())
            try:
                return await runner.run()
            except asyncio.CancelledError:
                return {
                    "status": "cancelled",
                    "llm_calls": 0,
                    "steps_executed": runner.steps_executed,
                    "reason": runtime._cancel_reason or "cancelled",
                }

        try:
            runner_result = asyncio.run(_run_runner())
        except asyncio.CancelledError:
            runner_result = {"status": "cancelled", "llm_calls": 0, "steps_executed": 0}
        except Exception as exc:  # noqa: BLE001 - report as case error
            base["status"] = "error"
            base["duration_ms"] = round((time.perf_counter() - started) * 1000.0, 1)
            base["diff"] = [{"path": "runner", "expected": "正常结束", "actual": f"{type(exc).__name__}: {exc}"}]
            return base

        actions = [cmd.raw for cmd in runtime.executor.commands]
        div_dir = session_dir / "divergences"
        divergences = len(list(div_dir.glob("div_*.json"))) if div_dir.is_dir() else 0
        event_types = [str(event.get("type")) for event in runtime.events]
        actual = _actual_summary(runner_result, runtime.events, actions, divergences)
        diff = _diff_expect(case.expect, actual, event_types)
        base.update(
            {
                "status": "pass" if not diff else "fail",
                "duration_ms": round((time.perf_counter() - started) * 1000.0, 1),
                "final_status": actual["final_status"],
                "llm_calls": actual["llm_calls"],
                "steps_executed": actual["steps_executed"],
                "divergences": actual["divergences"],
                "actions": actions,
                "target_tiers": actual["target_tiers"],
                "events": event_types,
                "diff": diff,
            }
        )
        return base
    finally:
        session_tmp.cleanup()


# ---------------------------------------------------------------------------
# coverage + suite
# ---------------------------------------------------------------------------


def required_case_types(script: RoutineScript, *, max_llm_fallbacks: int = 1) -> list[str]:
    """Required coverage types for ``script`` (spec §8.4)."""
    required = ["happy"]
    uses_locator = any(
        step.kind is TaskKind.WAIT_FOR and step.expect in _LOCATOR_EXPECTS for step in script.all_steps()
    )
    if uses_locator:
        required.append("locator_fallback")
    mode = str((script.on_failure or {}).get("mode") or "escalate").strip().lower()
    if mode == "escalate" and max_llm_fallbacks > 0:
        required.append("failure_fallback")
    else:
        required.append("failure_abort")
    required.extend(["budget", "cancellation"])
    uses_secret = any(
        isinstance(spec, Mapping) and spec.get("secret") for spec in (script.params or {}).values()
    ) or any(bool(step.args.get("secret")) for step in script.all_steps())
    if uses_secret:
        required.append("secret_redaction")
    required.append("trigger_hygiene")
    return required


def _case_type_tags(cases: Iterable[RegressionCase]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for case in cases:
        for tag in {str(t).strip().lower() for t in case.tags}:
            counts[tag] = counts.get(tag, 0) + 1
    return counts


def case_template(routine_id: str, case_type: str) -> dict[str, Any]:
    """A minimal starter template for a missing coverage type (used in hints)."""
    templates: dict[str, dict[str, Any]] = {
        "happy": {"kind": "fixture", "tags": ["happy"], "expect": {"final_status": "completed", "llm_calls": 0, "divergences": 0}},
        "locator_fallback": {"kind": "fixture", "tags": ["locator_fallback"], "inject": [{"id": "inj-tier1", "match": {"routine_id": routine_id}, "inject": {"at": "locator", "behavior": "tier_miss", "tier": 1}, "times": 1}], "expect": {"final_status": "completed"}},
        "failure_fallback": {"kind": "fixture", "tags": ["failure_fallback"], "inject": [{"id": "inj-all-miss", "match": {"routine_id": routine_id}, "inject": {"at": "assert", "behavior": "timeout"}, "times": 1}], "expect": {"final_status": "escalated", "divergences": 1}},
        "failure_abort": {"kind": "fixture", "tags": ["failure_abort"], "inject": [{"id": "inj-abort", "match": {"routine_id": routine_id}, "inject": {"at": "assert", "behavior": "force_false"}, "times": 1}], "expect": {"final_status": "failed", "llm_calls": 0, "divergences": 1}},
        "budget": {"kind": "fixture", "tags": ["budget"], "inject": [{"id": "inj-budget", "match": {"routine_id": routine_id}, "inject": {"at": "budget", "behavior": "force_exceeded", "kind": "steps"}, "times": 1}], "expect": {"final_status": "failed"}},
        "cancellation": {"kind": "fixture", "tags": ["cancellation"], "expect": {"final_status": "cancelled", "divergences": 0}},
        "secret_redaction": {"kind": "fixture", "tags": ["secret_redaction"], "inject": [{"id": "inj-canary", "match": {"routine_id": routine_id}, "inject": {"at": "secret", "behavior": "canary", "value": "CANARY-REPLACE-ME"}, "times": 1}], "expect": {"final_status": "completed"}},
        "trigger_hygiene": {"kind": "fixture", "tags": ["trigger_hygiene"], "expect": {"final_status": "completed"}},
    }
    template = templates.get(case_type, {"kind": "fixture", "tags": [case_type]})
    payload = {"schema": CASE_SCHEMA, "id": f"{routine_id}__{case_type}", "routine_id": routine_id}
    payload.update(template)
    return payload


def check_coverage(
    cases: Sequence[RegressionCase],
    script: RoutineScript,
    *,
    max_llm_fallbacks: int = 1,
) -> dict[str, Any]:
    """Check the required case types are covered by tags (spec §8.4)."""
    required = required_case_types(script, max_llm_fallbacks=max_llm_fallbacks)
    counts = _case_type_tags(case for case in cases if case.matches_version(script.version))
    missing: list[dict[str, Any]] = []
    for case_type in required:
        if counts.get(case_type, 0) < 1:
            missing.append(
                {
                    "type": case_type,
                    "required": 1,
                    "present": counts.get(case_type, 0),
                    "hint": CASE_TYPE_HINTS.get(case_type, ""),
                    "template": case_template(script.id, case_type),
                }
            )
    return {
        "required_types_present": not missing,
        "required": required,
        "present": counts,
        "missing": missing,
    }


def run_suite(
    cases: Sequence[RegressionCase],
    script: RoutineScript,
    *,
    routines_root: str | Path | None = None,
    test_cfg: Any = None,
    max_llm_fallbacks: int = 1,
    now: str | None = None,
) -> dict[str, Any]:
    """Run every case for ``script`` and return a ``routine.regression.result/v1`` payload."""
    started_at = now or time.strftime("%Y-%m-%d %H:%M:%S")
    results: list[dict[str, Any]] = []
    for case in cases:
        if case.routine_id != script.id:
            results.append(
                {
                    "case_id": case.id,
                    "status": "skipped",
                    "duration_ms": 0.0,
                    "expected": dict(case.expect),
                    "diff": [],
                    "note": f"routine_id={case.routine_id!r} 与当前流程不匹配",
                }
            )
            continue
        results.append(
            run_case(
                case,
                script,
                routines_root=routines_root,
                test_cfg=test_cfg,
                max_llm_fallbacks=max_llm_fallbacks,
            )
        )
    passed = sum(1 for item in results if item["status"] == "pass")
    failed = sum(1 for item in results if item["status"] == "fail")
    errors = sum(1 for item in results if item["status"] == "error")
    skipped = sum(1 for item in results if item["status"] == "skipped")
    coverage = check_coverage(cases, script, max_llm_fallbacks=max_llm_fallbacks)
    return {
        "schema": RESULT_SCHEMA,
        "routine_id": script.id,
        "version": script.version,
        "started_at": started_at,
        "summary": {
            "total": len(results),
            "passed": passed,
            "failed": failed,
            "errors": errors,
            "skipped": skipped,
        },
        "cases": results,
        "coverage": coverage,
    }


def suite_exit_code(result: Mapping[str, Any]) -> int:
    """0 all pass; 1 failures/errors; 3 missing coverage; 2 malformed result."""
    if not isinstance(result, Mapping) or result.get("schema") != RESULT_SCHEMA:
        return 2
    summary = result.get("summary") or {}
    if int(summary.get("failed") or 0) > 0 or int(summary.get("errors") or 0) > 0:
        return 1
    if int(summary.get("passed") or 0) == 0:
        return 1
    coverage = result.get("coverage") or {}
    if not coverage.get("required_types_present", True):
        return 3
    return 0


# ---------------------------------------------------------------------------
# golden update
# ---------------------------------------------------------------------------


def update_golden(case: RegressionCase, result: Mapping[str, Any], *, reason: str = "") -> RegressionCase:
    """Update a ``golden_trace`` case's ``expect`` after a real completed run (spec §8.5).

    Only allowed for ``kind: golden_trace`` whose actual run ended ``completed``; never
    rewrites a failure into a pass, and never touches ``fixture`` / ``live`` cases.
    """
    if case.kind != "golden_trace":
        raise RegressionError(
            f"只有 golden_trace 用例允许 --update-golden（当前 kind={case.kind}）",
            field="kind",
            hint="fixture / live 的 expect 只能人工修改；golden_trace 用于防漂移",
        )
    if result.get("status") != "pass":
        raise RegressionError(
            f"golden 用例 `{case.id}` 当前运行未通过，拒绝更新 expect",
            field="expect",
            hint="先修复失败原因（或人工确认后再改 expect）；不得用 --update-golden 把失败改写成通过",
        )
    if result.get("final_status") != "completed":
        raise RegressionError(
            f"golden 用例 `{case.id}` 实际终态为 {result.get('final_status')!r}，只有 completed 才允许更新",
            field="final_status",
            hint="确认流程成功完成后再更新 golden；失败/兜底路径请用 fixture 用例断言",
        )
    if not case.path:
        raise RegressionError("该用例没有磁盘路径，无法写回", field="path", hint="通过 load_case() 加载带路径的用例")
    expect = dict(case.expect)
    expect.update(
        {
            "final_status": "completed",
            "llm_calls": int(result.get("llm_calls") or 0),
            "divergences": int(result.get("divergences") or 0),
            "actions": list(result.get("actions") or []),
        }
    )
    if result.get("target_tiers"):
        expect["target_tiers"] = dict(result["target_tiers"])
    updated = dict(case.raw)
    updated["expect"] = expect
    if reason:
        updated["update_note"] = str(reason)
    path = Path(case.path)
    if path.suffix.lower() in (".yaml", ".yml"):
        path.write_text(dump_yaml(updated), encoding="utf-8")
    else:
        path.write_text(json.dumps(updated, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return parse_case(updated, path=str(path))


# ---------------------------------------------------------------------------
# verify gates
# ---------------------------------------------------------------------------


def run_verify(
    store: Any,
    routine_id: str,
    *,
    version: int | None = None,
    draft: bool = False,
    test_cfg: Any = None,
    max_llm_fallbacks: int = 1,
) -> dict[str, Any]:
    """Run ``routine verify`` gates: lint → dry-run → regression → coverage."""
    script = store.load(routine_id, version=version, draft=draft)
    gates: list[dict[str, Any]] = []

    report = lint_script(script)
    lint_findings = [finding.to_dict() for finding in report.errors]
    gates.append(
        {
            "name": "lint",
            "status": "pass" if not lint_findings else "fail",
            "detail": f"{len(lint_findings)} 条错误" if lint_findings else "schema 与 lint 通过",
            "findings": lint_findings,
        }
    )

    plan, unresolved = dry_run_plan(script)
    dry_findings = [
        {
            "code": "UNRESOLVED_PLACEHOLDER",
            "field": "steps",
            "message": f"未定义变量：{{{name}}}",
            "hint": "在 params 中声明该参数，或在步骤里给出具体值",
            "severity": "error",
        }
        for name in unresolved
    ]
    gates.append(
        {
            "name": "dry_run",
            "status": "pass" if not unresolved else "fail",
            "detail": f"可展开 {len(plan)} 步" if not unresolved else f"未解析变量：{', '.join(unresolved)}",
            "findings": dry_findings,
        }
    )

    cases = discover_cases(store.root, script.id)
    suite = run_suite(
        cases,
        script,
        routines_root=store.root,
        test_cfg=test_cfg,
        max_llm_fallbacks=max_llm_fallbacks,
    )
    summary = suite["summary"]
    reg_findings: list[dict[str, Any]] = []
    for item in suite["cases"]:
        if item["status"] in ("fail", "error"):
            reg_findings.append(
                {
                    "code": "REGRESSION_CASE_FAILED",
                    "case": item["case_id"],
                    "status": item["status"],
                    "diff": item.get("diff") or [],
                    "message": f"用例 {item['case_id']} {item['status']}",
                    "hint": "查看 diff 修复流程或用例期望",
                    "severity": "error",
                }
            )
    if summary["total"] == 0:
        reg_findings.append(
            {
                "code": "REGRESSION_NO_CASES",
                "message": "没有找到任何回归用例",
                "field": "tests",
                "hint": f"在 {store.root / 'tests' / script.id}/ 下添加 fixture 用例（至少 happy）",
                "severity": "error",
            }
        )
    reg_ok = summary["failed"] == 0 and summary["errors"] == 0 and summary["passed"] > 0
    gates.append(
        {
            "name": "regression",
            "status": "pass" if reg_ok else "fail",
            "detail": f"{summary['passed']}/{summary['total']} 通过（failed={summary['failed']}, errors={summary['errors']}, skipped={summary['skipped']}）",
            "findings": reg_findings,
        }
    )

    coverage = suite["coverage"]
    require_cov = bool(getattr(test_cfg, "require_coverage_for_verify", True)) if test_cfg is not None else True
    cov_findings = [
        {
            "code": "REGRESSION_COVERAGE_MISSING",
            "type": item["type"],
            "message": f"缺少必需用例类型 `{item['type']}`",
            "hint": item["hint"],
            "template": item["template"],
            "severity": "error",
        }
        for item in coverage["missing"]
    ]
    cov_ok = coverage["required_types_present"] or not require_cov
    gates.append(
        {
            "name": "coverage",
            "status": "pass" if cov_ok else "fail",
            "detail": "必需用例类型齐备" if cov_ok else "缺少类型：" + ", ".join(i["type"] for i in coverage["missing"]),
            "findings": cov_findings,
        }
    )

    failed_gates = [gate["name"] for gate in gates if gate["status"] != "pass"]
    if not failed_gates:
        exit_code = 0
    elif "coverage" in failed_gates and failed_gates == ["coverage"]:
        exit_code = 3
    else:
        exit_code = 1
    return {
        "routine_id": script.id,
        "version": script.version,
        "status": script.status,
        "passed": not failed_gates,
        "failed_gates": failed_gates,
        "exit_code": exit_code,
        "gates": gates,
        "suite": suite,
        "coverage": coverage,
    }
