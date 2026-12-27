"""Tests for the LLM refinement stage of experience extraction (spec §5.3 step 2, E5).

Covers:

* ``apply_refinement`` — validates the strict JSON payload (kind / playbook /
  failure_lesson / do_not / preconditions / aliases / confidence_hint), clamps
  confidence and rejects payloads without any recognizable refinement field;
* ``build_refinement_messages`` — compact prompt input, secret values redacted;
* ``refine_card_with_llm`` — one low-thinking call, one retry on invalid JSON,
  timeout / exception → fallback to the rule draft (never raises), token accounting;
* ``ExperienceExtractor.extract_async`` — ``extract="rules"`` (or
  ``llm_extra_call=false``) makes zero LLM calls; ``hybrid`` persists the refined
  card (``source="llm"``) with ``llm_calls`` / ``tokens`` in the audit; LLM failure
  falls back to the rule card (``source="rule"``, recorded anyway);
* runtime end-to-end — hybrid invokes the LLM in the background extraction task
  and emits ``experience.recorded`` with ``source="llm"``, ``llm_calls=1``.
"""
from __future__ import annotations

import asyncio
import copy
import json
from datetime import datetime
from pathlib import Path
from typing import Any, AsyncIterator

import pytest

from skydive_agent.agent.experience_extractor import (
    ExperienceExtractor,
    RunSegment,
    apply_refinement,
    build_refinement_messages,
    refine_card_with_llm,
)
from skydive_agent.agent.runtime import SkyDiveRuntime
from skydive_agent.audio.asr import MockASR
from skydive_agent.config import AppConfig, ExperienceConfig
from skydive_agent.context.experience_store import ExperienceCard, ExperienceStore
from skydive_agent.context.experience_store import ExperienceScope
from skydive_agent.context.experience_store import ExperienceStats
from skydive_agent.llm.client import LLMCallResult
from skydive_agent.types import ActionCommand, ActionResult, EngineEvent

CANARY = "CANARY-LLM-99"
REFINE_MARKER = "经验记忆的提炼器"


def _action(verb: str, args: dict | None = None) -> ActionResult:
    raw_line = f"{verb} " + " ".join(str(v) for v in (args or {}).values())
    return ActionResult(
        command=ActionCommand(verb=verb, args=dict(args or {}), raw=raw_line),
        ok=True,
        error=None,
        elapsed_ms=5.0,
        simulated=False,
    )


def _segment(**kw) -> RunSegment:
    base: dict[str, Any] = dict(
        goal="整理下载目录里的发票",
        source="text",
        actions=[
            _action("open_app", {"text": "Finder"}),
            _action("click", {"x": 320, "y": 240}),
        ],
        task_completed=True,
        final_status="completed",
        plan="click 下载文件夹 then 重命名发票",
        platform="macos",
        app_hints=("Finder",),
        events_idx=(10, 42),
        frames=("frames/seq_0001_initial.jpg",),
    )
    base.update(kw)
    return RunSegment(**base)


def _rule_card(**kw) -> ExperienceCard:
    stamp = "2026-12-20 12:00:00"
    base: dict[str, Any] = dict(
        id="exp_rule_001",
        kind="success_playbook",
        created_at=stamp,
        updated_at=stamp,
        goal_pattern="整理下载目录里的发票",
        aliases=[],
        scope=ExperienceScope(apps=["Finder"], platform="macos"),
        playbook=["打开应用 Finder", "点击界面元素"],
        failure_lesson="",
        do_not=[],
        stats=ExperienceStats(
            seen=1,
            success_after_hint=0,
            contradictions=0,
            last_used=stamp,
            last_seen=stamp,
            confidence=0.55,
        ),
        status="active",
        source="rule",
    )
    base.update(kw)
    return ExperienceCard(**base)


class _RefineLLM:
    """Fake LLM: returns the given contents in order (last one repeats)."""

    last_usage: dict[str, Any] = {}
    last_ttft_ms: float | None = 2.0

    def __init__(self, contents: list[str], *, usage: dict[str, Any] | None = None, delay: float = 0.0):
        self.contents = list(contents)
        self.usage = dict(usage or {"total_tokens": 321})
        self.delay = delay
        self.calls: list[list[dict[str, Any]]] = []

    async def reflect_low_thinking(self, messages: list[dict[str, Any]]) -> LLMCallResult:
        self.calls.append(copy.deepcopy(messages))
        if self.delay:
            await asyncio.sleep(self.delay)
        content = self.contents.pop(0) if len(self.contents) > 1 else self.contents[0]
        return LLMCallResult(content=content, usage=dict(self.usage))


class _ExplodingLLM(_RefineLLM):
    def __init__(self) -> None:
        super().__init__(["{}"])

    async def reflect_low_thinking(self, messages: list[dict[str, Any]]) -> LLMCallResult:
        self.calls.append(copy.deepcopy(messages))
        raise RuntimeError("llm unavailable")


VALID_REFINEMENT = json.dumps(
    {
        "kind": "success_playbook",
        "playbook": ["先 dry-run 列出重命名映射", "逐条确认无重名后再落盘"],
        "do_not": ["不要边识别边改名"],
        "preconditions": "下载目录里只有发票文件",
        "aliases": ["整理发票", "发票改名"],
        "confidence_hint": 0.73,
        "failure_lesson": "",
    },
    ensure_ascii=False,
)


# ---------------------------------------------------------------------------
# apply_refinement
# ---------------------------------------------------------------------------


def test_apply_refinement_updates_fields_and_clamps_confidence():
    draft = _rule_card()
    refined = apply_refinement(
        draft,
        {
            "kind": "success_playbook",
            "playbook": ["先 dry-run 列出重命名映射", "逐条确认无重名后再落盘"],
            "do_not": ["不要边识别边改名"],
            "preconditions": "下载目录里只有发票文件",
            "aliases": ["整理发票", "发票改名"],
            "confidence_hint": 0.73,
        },
    )
    assert refined.source == "llm"
    assert refined.playbook == ["先 dry-run 列出重命名映射", "逐条确认无重名后再落盘"]
    assert refined.do_not == ["不要边识别边改名"]
    assert refined.preconditions == "下载目录里只有发票文件"
    assert refined.aliases == ["整理发票", "发票改名"]
    assert refined.stats.confidence == pytest.approx(0.73)
    # the rule draft itself is untouched
    assert draft.playbook == ["打开应用 Finder", "点击界面元素"]
    assert draft.source == "rule"


def test_apply_refinement_clamps_confidence_hint_and_filters_short_aliases():
    draft = _rule_card()
    refined = apply_refinement(draft, {"confidence_hint": 9.9, "aliases": ["x", "有效别名"]})
    assert refined.stats.confidence == pytest.approx(0.92)
    assert refined.aliases == ["有效别名"]

    low = apply_refinement(draft, {"confidence_hint": -3})
    assert low.stats.confidence == pytest.approx(0.05)


def test_apply_refinement_can_switch_kind_when_fields_are_consistent():
    draft = _rule_card(playbook=[], failure_lesson="")
    draft.kind = "failure_lesson"
    draft.failure_lesson = "执行失败：点击界面元素"
    refined = apply_refinement(draft, {"kind": "success_playbook", "playbook": ["先打开 Finder 再点击"]})
    assert refined.kind == "success_playbook"
    assert refined.playbook == ["先打开 Finder 再点击"]


def test_apply_refinement_rejects_invalid_payloads():
    draft = _rule_card()
    with pytest.raises(ValueError):
        apply_refinement(draft, {"kind": "success_tip", "playbook": ["x"]})
    with pytest.raises(ValueError):
        # no recognized refinement field at all (e.g. a reflection JSON)
        apply_refinement(draft, {"task_completed": True, "should_continue": False})
    with pytest.raises(ValueError):
        apply_refinement(draft, "not a dict")  # type: ignore[arg-type]
    # switching to failure_lesson without any lesson text is rejected
    bare = _rule_card(playbook=["x"], failure_lesson="")
    with pytest.raises(ValueError):
        apply_refinement(bare, {"kind": "failure_lesson"})


# ---------------------------------------------------------------------------
# build_refinement_messages
# ---------------------------------------------------------------------------


def test_build_refinement_messages_is_compact_and_redacts_secrets():
    cfg = ExperienceConfig()
    segment = _segment(
        actions=[
            _action("type", {"text": CANARY, "secret": True}),
            _action("bash", {"command": f"echo {CANARY}"}),
            _action("click", {"x": 320, "y": 240}),
        ]
    )
    draft = _rule_card()
    messages = build_refinement_messages(draft, segment, config=cfg)

    assert messages[0]["role"] == "system"
    assert REFINE_MARKER in messages[0]["content"]
    payload = json.loads(messages[1]["content"])
    assert payload["goal_pattern"] == draft.goal_pattern
    assert payload["draft_kind"] == "success_playbook"
    assert payload["steps"]
    assert payload["scope"]["apps"] == ["Finder"]
    assert payload["outcome"]["result"] == "success"
    # secret slot values never reach the LLM prompt
    assert CANARY not in messages[1]["content"]
    assert all(CANARY not in str(m) for m in messages)


# ---------------------------------------------------------------------------
# refine_card_with_llm
# ---------------------------------------------------------------------------


def test_refine_card_with_llm_success_returns_llm_source_and_tokens():
    llm = _RefineLLM([VALID_REFINEMENT], usage={"prompt_tokens": 200, "completion_tokens": 121, "total_tokens": 321})
    draft = _rule_card()

    outcome = asyncio.run(refine_card_with_llm(llm, draft, _segment(), config=ExperienceConfig()))

    assert outcome.source == "llm"
    assert outcome.fallback is False
    assert outcome.llm_calls == 1
    assert outcome.tokens == 321
    assert outcome.card.playbook == ["先 dry-run 列出重命名映射", "逐条确认无重名后再落盘"]
    assert len(llm.calls) == 1


def test_refine_card_with_llm_retries_once_on_invalid_json_then_falls_back():
    llm = _RefineLLM(["not json at all", "also not json"])
    draft = _rule_card()

    outcome = asyncio.run(refine_card_with_llm(llm, draft, _segment(), config=ExperienceConfig()))

    assert outcome.source == "rule"
    assert outcome.fallback is True
    assert outcome.llm_calls == 2
    assert outcome.card is draft or outcome.card.playbook == draft.playbook
    assert len(llm.calls) == 2


def test_refine_card_with_llm_succeeds_on_retry_after_a_bad_first_answer():
    llm = _RefineLLM(["oops {broken", VALID_REFINEMENT])
    draft = _rule_card()

    outcome = asyncio.run(refine_card_with_llm(llm, draft, _segment(), config=ExperienceConfig()))

    assert outcome.source == "llm"
    assert outcome.llm_calls == 2
    assert outcome.fallback is False
    assert outcome.card.source == "llm"


def test_refine_card_with_llm_timeout_falls_back_without_retry():
    llm = _RefineLLM([VALID_REFINEMENT], delay=0.5)
    draft = _rule_card()
    cfg = ExperienceConfig(extract_timeout_s=0.05)

    outcome = asyncio.run(refine_card_with_llm(llm, draft, _segment(), config=cfg))

    assert outcome.source == "rule"
    assert outcome.fallback is True
    assert outcome.llm_calls == 1
    assert "timeout" in outcome.reason
    assert outcome.card.source == "rule"


def test_refine_card_with_llm_exception_falls_back():
    llm = _ExplodingLLM()
    draft = _rule_card()

    outcome = asyncio.run(refine_card_with_llm(llm, draft, _segment(), config=ExperienceConfig()))

    assert outcome.source == "rule"
    assert outcome.fallback is True
    assert outcome.llm_calls == 1
    assert outcome.card.source == "rule"


# ---------------------------------------------------------------------------
# ExperienceExtractor.extract_async
# ---------------------------------------------------------------------------


def _extractor_with_store(tmp_path: Path, **cfg_kwargs) -> tuple[ExperienceExtractor, ExperienceStore]:
    path = tmp_path / "runs" / "desktop" / "experiences" / "experiences.json"
    store = ExperienceStore([], path=path)
    return ExperienceExtractor(store, config=ExperienceConfig(**cfg_kwargs)), store


def _audit_lines(tmp_path: Path) -> list[dict[str, Any]]:
    audit_path = tmp_path / "runs" / "desktop" / "experiences" / "experience_events.jsonl"
    if not audit_path.exists():
        return []
    return [json.loads(line) for line in audit_path.read_text(encoding="utf-8").splitlines() if line.strip()]


def test_extract_async_rules_mode_makes_zero_llm_calls(tmp_path: Path):
    extractor, store = _extractor_with_store(tmp_path, extract="rules")
    llm = _ExplodingLLM()

    result = asyncio.run(extractor.extract_async(_segment(), llm=llm))

    assert result.recorded is True
    assert result.source == "rule"
    assert result.llm_calls == 0
    assert llm.calls == []
    stored = store.get(result.card_id)
    assert stored is not None and stored.source == "rule"


def test_extract_async_llm_extra_call_false_behaves_like_rules(tmp_path: Path):
    extractor, _ = _extractor_with_store(tmp_path, extract="hybrid", llm_extra_call=False)
    llm = _ExplodingLLM()

    result = asyncio.run(extractor.extract_async(_segment(), llm=llm))

    assert result.source == "rule"
    assert result.llm_calls == 0
    assert llm.calls == []


def test_extract_async_hybrid_persists_refined_card_and_audits_llm_budget(tmp_path: Path):
    extractor, store = _extractor_with_store(tmp_path, extract="hybrid")
    llm = _RefineLLM([VALID_REFINEMENT])

    result = asyncio.run(extractor.extract_async(_segment(), llm=llm))

    assert result.recorded is True
    assert result.source == "llm"
    assert result.llm_calls == 1
    assert result.tokens == 321
    assert result.fallback is False
    stored = store.get(result.card_id)
    assert stored is not None
    assert stored.source == "llm"
    assert stored.playbook == ["先 dry-run 列出重命名映射", "逐条确认无重名后再落盘"]
    assert stored.stats.confidence == pytest.approx(0.73)
    audit = _audit_lines(tmp_path)
    assert audit[-1]["event"] == "experience.recorded"
    assert audit[-1]["source"] == "llm"
    assert audit[-1]["llm_calls"] == 1
    assert audit[-1]["tokens"] == 321


def test_extract_async_hybrid_falls_back_to_rule_card_when_llm_breaks(tmp_path: Path):
    extractor, store = _extractor_with_store(tmp_path, extract="hybrid")
    llm = _RefineLLM(["not json", "still not json"])

    result = asyncio.run(extractor.extract_async(_segment(), llm=llm))

    assert result.recorded is True
    assert result.source == "rule"
    assert result.fallback is True
    assert result.llm_calls == 2
    stored = store.get(result.card_id)
    assert stored is not None
    assert stored.source == "rule"
    assert stored.playbook  # rule summary is still recorded
    audit = _audit_lines(tmp_path)
    assert audit[-1]["source"] == "rule"
    assert audit[-1]["llm_calls"] == 2


def test_extract_async_llm_mode_refines_like_hybrid(tmp_path: Path):
    extractor, store = _extractor_with_store(tmp_path, extract="llm")
    llm = _RefineLLM([VALID_REFINEMENT])

    result = asyncio.run(extractor.extract_async(_segment(), llm=llm))

    assert result.source == "llm"
    assert store.get(result.card_id).source == "llm"


# ---------------------------------------------------------------------------
# runtime end-to-end (hybrid)
# ---------------------------------------------------------------------------


class _RuntimeLLM:
    """Fake runtime LLM: answers the task, reflection, and refinement prompts."""

    last_usage: dict[str, Any] = {}
    last_ttft_ms: float | None = 2.0

    def __init__(self) -> None:
        self.refine_calls = 0

    async def stream_fast_action(self, messages: list[dict[str, Any]]) -> AsyncIterator[str]:
        yield 'click 100 200\ndone "ok"\n'

    async def reflect_low_thinking(self, messages: list[dict[str, Any]]) -> LLMCallResult:
        system = str(messages[0].get("content", "")) if messages else ""
        if REFINE_MARKER in system:
            self.refine_calls += 1
            return LLMCallResult(content=VALID_REFINEMENT, usage={"total_tokens": 111})
        return LLMCallResult(content='{"task_completed": true, "should_continue": false, "next_action_plan": ""}')

    async def aclose(self) -> None:
        return None


def _make_runtime(tmp_path: Path, llm: Any, *, extract: str = "hybrid") -> tuple[SkyDiveRuntime, list[EngineEvent]]:
    cfg = AppConfig()
    cfg.context.runs_dir = str(tmp_path / "runs")
    cfg.context.restore_recent_memory = False
    cfg.agent.dry_run = True
    cfg.agent.auto_capture_screen = False
    cfg.experience.extract = extract
    rt = SkyDiveRuntime(cfg, llm=llm, asr=MockASR())
    events: list[EngineEvent] = []
    rt.on_event(events.append)
    return rt, events


def test_runtime_hybrid_extraction_calls_llm_and_reports_llm_source(tmp_path: Path):
    llm = _RuntimeLLM()
    rt, events = _make_runtime(tmp_path, llm, extract="hybrid")

    async def _run() -> dict[str, Any]:
        res = await rt.submit_text("整理下载目录里的发票", source="text")
        assert res["status"] == "completed"
        task = rt._experience_extract_task
        assert task is not None
        await task
        return res

    asyncio.run(_run())

    assert llm.refine_calls == 1
    snapshot = json.loads(
        (tmp_path / "runs" / "desktop" / "experiences" / "experiences.json").read_text(encoding="utf-8")
    )
    card = snapshot["items"][0]
    assert card["source"] == "llm"
    assert card["playbook"] == ["先 dry-run 列出重命名映射", "逐条确认无重名后再落盘"]
    recorded = [e for e in events if e.type == "experience.recorded"]
    assert len(recorded) == 1
    assert recorded[0].data["source"] == "llm"
    assert recorded[0].data["llm_calls"] == 1
    assert recorded[0].data["tokens"] == 111


def test_runtime_rules_extraction_makes_no_refine_calls(tmp_path: Path):
    llm = _RuntimeLLM()
    rt, events = _make_runtime(tmp_path, llm, extract="rules")

    async def _run() -> None:
        res = await rt.submit_text("整理下载目录里的发票", source="text")
        assert res["status"] == "completed"
        task = rt._experience_extract_task
        assert task is not None
        await task

    asyncio.run(_run())

    assert llm.refine_calls == 0
    recorded = [e for e in events if e.type == "experience.recorded"]
    assert recorded[0].data["source"] == "rule"
    assert recorded[0].data["llm_calls"] == 0
