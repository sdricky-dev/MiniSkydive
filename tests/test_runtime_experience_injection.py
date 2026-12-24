"""Runtime integration tests for first-step experience retrieval & injection (spec v0.2 §7).

Covers:
* final user input (``step == 1``) gets the Top-4 candidate window / ≤600-char
  experience block appended to ``fast_user_text`` right after the ``Step:`` line
  and before the fast-action instruction, with exact ``over-budget-4`` accounting;
* run context records ``injected_experiences`` and emits exactly one
  ``experience.injected`` event (spec §7.4 / §11) with the full accounting payload;
* ``voice_partial`` / ``proactive_watch`` / instant-clear shortcut skip retrieval
  and injection entirely;
* no hits / disabled config / ``SKYDIVE_EXPERIENCE=off`` leave the first-step
  prompt byte-identical and perform zero retrievals;
* retrieval/assembly failures never break the user task;
* experience snapshots load from ``runs/<memory_id>/<dir>/experiences.json`` and
  hot-reload when the file changes;
* only step 1 injects (multi-step tasks do not re-inject on step 2).
"""
from __future__ import annotations

import asyncio
import copy
import json
import re
from datetime import datetime, timedelta
from io import BytesIO
from pathlib import Path
from typing import Any, AsyncIterator

from PIL import Image

from skydive_agent.agent.prompts import build_system_prompt
from skydive_agent.agent.runtime import SkyDiveRuntime
from skydive_agent.audio.asr import MockASR
from skydive_agent.config import AppConfig
from skydive_agent.context.experience_inject import (
    INJECT_FOOTER,
    INJECT_HEADER,
    TRUNCATION_MARKER,
    build_inject_block,
)
from skydive_agent.context.experience_store import (
    STORE_SCHEMA,
    ExperienceCard,
    ExperienceScope,
    ExperienceStats,
    ExperienceStore,
)
from skydive_agent.llm.client import LLMCallResult
from skydive_agent.types import EngineEvent, ScreenFrame

GOAL = "整理访达下载目录里的发票"

# Long-summary texts copied 1:1 from tests/test_experience_inject.py (over-budget-4 preset).
LONG_A = (
    "批量重命名分两步走：先 dry-run 列出每个文件的「旧名 → 新名 → 金额 → 月份」映射，检查重名冲突数为 0 再落盘；"
    "落盘时用 mv -n，保留原文件的创建时间，失败的文件单独汇总，不要边识别边改名，避免中途失败留下半改状态；"
    "改名完成后核对文件数：保留 + 重命名 + 待确认 应等于扫描总数，不等就停下排查并把映射清单写入日志归档"
)
LONG_B = (
    "下载目录里很容易出现「发票.pdf」「发票(1).pdf」同名或近名文件；用 mv 覆盖前先判断目标是否存在，"
    "存在就加序号后缀并记入日志，绝不静默覆盖；批量脚本必须 set -e 并逐条打印结果，一旦中途失败就停止后续改名，"
    "避免一半改完一半没改；改名前把原文件名写入日志首行，出错时可据此恢复；日志按批次追加，不要在循环里覆盖写同一行"
)
LONG_C = (
    "扫描件 PDF 的文本层为空，直接复制或 pdftotext 只会得到空白；改用 macOS Vision 做 OCR，"
    "语言优先级指定 zh-Hans 再 en-US，识别区域裁到页面下半部分找「价税合计」更稳，单页耗时约 0.6s，"
    "超过 300dpi 的图先缩到 1600px 再识别；识别结果写入临时 JSON，等全部页面处理完再统一采用，避免半截写入"
)
LONG_D = (
    "每次整理先输出「保留 / 重命名 / 移入 _duplicates / 待确认」四组清单，不直接删除任何文件；"
    "金额或抬头拿不准的一律归入待确认，等用户确认后再继续，单次运行最多处理 30 个文件，超出就分批并在日志里记录批号，"
    "方便断点续跑与复盘；待确认清单里附上判定原因（金额缺失 / 抬头不符 / 同名冲突），确认后自动归档到对应月份目录"
)

_TS_RE = re.compile(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}\.\d{3}")


def _ts(minutes_ago: int = 30) -> str:
    return (datetime.now() - timedelta(minutes=minutes_ago)).strftime("%Y-%m-%d %H:%M:%S")


def _card(
    *,
    id: str,
    kind: str,
    goal: str = "整理下载目录里的发票",
    confidence: float = 0.8,
    seen: int = 1,
    playbook: list[str] | None = None,
    failure_lesson: str = "",
    aliases: list[str] | None = None,
    apps: tuple[str, ...] = ("Finder",),
    platform: str = "",
    last_used: str | None = None,
) -> ExperienceCard:
    ts = last_used or _ts()
    return ExperienceCard(
        id=id,
        kind=kind,  # type: ignore[arg-type]
        created_at=ts,
        updated_at=ts,
        goal_pattern=goal,
        aliases=list(aliases or []),
        scope=ExperienceScope(apps=list(apps), platform=platform),
        playbook=list(playbook or []),
        failure_lesson=failure_lesson,
        stats=ExperienceStats(
            seen=seen,
            success_after_hint=0,
            contradictions=0,
            last_used=ts,
            last_seen=ts,
            confidence=confidence,
        ),
        status="active",
        source="human",
    )


def _over_budget_4_cards() -> list[ExperienceCard]:
    return [
        _card(
            id="exp_20261222T170800_4a1b2c",
            kind="success_playbook",
            confidence=0.84,
            seen=9,
            playbook=[LONG_A],
            aliases=["发票批量重命名", "整理发票文件名", "发票按月份归档"],
        ),
        _card(
            id="exp_20261222T170800_5b2c3d",
            kind="failure_lesson",
            confidence=0.72,
            seen=5,
            failure_lesson=LONG_B,
            aliases=["发票文件名冲突", "发票被覆盖了", "mv 覆盖同名文件"],
        ),
        _card(
            id="exp_20261222T170800_6c3d4e",
            kind="env_note",
            confidence=0.69,
            seen=3,
            playbook=[LONG_C],
            aliases=["扫描发票识别", "发票 OCR 空白", "发票没有文本"],
        ),
        _card(
            id="exp_20261222T170800_7d4e5f",
            kind="preference",
            confidence=0.64,
            seen=4,
            playbook=[LONG_D],
            aliases=["整理发票偏好", "发票整理先出清单", "删除前先确认"],
        ),
    ]


def _jpeg(color: tuple[int, int, int] = (20, 30, 50)) -> bytes:
    buf = BytesIO()
    Image.new("RGB", (320, 200), color).save(buf, format="JPEG", quality=60)
    return buf.getvalue()


class _CaptureLLM:
    last_usage: dict[str, Any] = {}
    last_ttft_ms: float | None = 3.0

    def __init__(self, script: list[str] | None = None):
        self.messages: list[list[dict[str, Any]]] = []
        self._script = list(script or ['say "好了"\ndone "answered"\n'])
        self.reflect_calls = 0

    async def stream_fast_action(self, messages: list[dict[str, Any]]) -> AsyncIterator[str]:
        self.messages.append(copy.deepcopy(messages))
        line = self._script.pop(0) if len(self._script) > 1 else self._script[0]
        yield line

    async def reflect_low_thinking(self, messages: list[dict[str, Any]]) -> LLMCallResult:
        self.reflect_calls += 1
        return LLMCallResult(
            content='{"task_completed": true, "should_continue": false, "next_action_plan": ""}'
        )

    async def aclose(self) -> None:
        return None


class _SpyStore:
    """Counts retrieval calls to prove partial/watch/disabled paths never retrieve."""

    def __init__(self, cards: list[ExperienceCard]):
        self.inner = ExperienceStore.from_cards(cards)
        self.calls = 0

    def retrieve(self, *args: Any, **kwargs: Any):
        self.calls += 1
        return self.inner.retrieve(*args, **kwargs)


class _ExplodingStore:
    def retrieve(self, *args: Any, **kwargs: Any):
        raise RuntimeError("store exploded")


def _make_runtime(
    tmp_path: Path,
    llm: _CaptureLLM,
    *,
    store: Any = None,
    mutate: Any = None,
    runs: str = "runs",
) -> SkyDiveRuntime:
    cfg = AppConfig()
    cfg.context.runs_dir = str(tmp_path / runs)
    cfg.context.restore_recent_memory = False
    cfg.agent.dry_run = True
    cfg.agent.auto_capture_screen = False
    if mutate is not None:
        mutate(cfg)
    kwargs: dict[str, Any] = {}
    if store is not None:
        kwargs["experience_store"] = store
    return SkyDiveRuntime(cfg, llm=llm, asr=MockASR(), **kwargs)


def _attach(rt: SkyDiveRuntime) -> list[EngineEvent]:
    events: list[EngineEvent] = []
    rt.on_event(events.append)
    return events


def _user_text(messages: list[dict[str, Any]]) -> str:
    for msg in reversed(messages):
        if msg.get("role") != "user":
            continue
        content = msg.get("content")
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            return "\n".join(
                str(part.get("text", ""))
                for part in content
                if isinstance(part, dict) and part.get("type") == "text"
            )
    return ""


def _normalized(text: str) -> str:
    return _TS_RE.sub("<ts>", text)


# ---------------------------------------------------------------------------
# First-step injection + accounting
# ---------------------------------------------------------------------------


def test_first_step_injects_over_budget_4_block_and_emits_accounting_event(tmp_path: Path):
    cards = _over_budget_4_cards()
    expected = build_inject_block(cards)
    assert (expected.candidates, expected.injected, expected.chars, expected.raw_chars) == (4, 3, 600, 825)
    assert expected.trimmed_card == 3 and expected.trimmed_chars == 41
    assert expected.dropped_ids == (cards[3].id,)

    baseline_llm = _CaptureLLM()
    baseline_rt = _make_runtime(tmp_path, baseline_llm, runs="runs_baseline")
    baseline_res = asyncio.run(baseline_rt.submit_text(GOAL, source="text"))
    assert baseline_res["status"] == "completed"
    baseline_text = _user_text(baseline_llm.messages[0])
    assert INJECT_HEADER not in baseline_text

    llm = _CaptureLLM()
    rt = _make_runtime(tmp_path, llm, store=ExperienceStore.from_cards(cards), runs="runs_injected")
    events = _attach(rt)
    res = asyncio.run(rt.submit_text(GOAL, source="text"))

    assert res["status"] == "completed"
    assert res["injected_experiences"] == [c.id for c in cards[:3]]
    assert re.fullmatch(r"run_\d{8}T\d{6}_[0-9a-f]{6}", res["run_id"])
    status = rt.status()
    assert status["current_run_id"] == res["run_id"]
    assert status["injected_experiences"] == [c.id for c in cards[:3]]

    messages = llm.messages[0]
    assert messages[0] == {"role": "system", "content": build_system_prompt(rt._resolved_target())}
    assert INJECT_HEADER not in str(messages[0]["content"])
    text = _user_text(messages)

    # Exact placement: directly after the `Step: 1/N` line, before the fast-action instruction.
    step_line = f"Step: 1/{rt.cfg.agent.max_steps_per_task}\n"
    assert f"{step_line}{expected.text}\n" in text
    assert (
        text.index(step_line)
        < text.index(INJECT_HEADER)
        < text.index(INJECT_FOOTER)
        < text.index("Emit exactly one GUI command")
    )
    assert text.rstrip().endswith("No thinking or prose.")

    # Same prompt as the no-experience baseline with only the experience block inserted after `Step:`.
    with_block = _normalized(baseline_text).replace(step_line, f"{step_line}{expected.text}\n", 1)
    case_norm = _normalized(text).replace(str(tmp_path / "runs_injected"), "<runs>")
    baseline_norm = _normalized(baseline_text).replace(str(tmp_path / "runs_baseline"), "<runs>")
    assert case_norm == baseline_norm.replace(step_line, f"{step_line}{expected.text}\n", 1)

    # Over-budget-4 invariants inside the actual prompt.
    block_lines = expected.text.splitlines()
    assert len(expected.text) == 600
    assert len(block_lines) == 5
    assert block_lines[0] == INJECT_HEADER
    assert block_lines[-1] == INJECT_FOOTER
    assert block_lines[3].startswith("- [环境备注 · 置信 0.69] ")
    assert block_lines[3].endswith(TRUNCATION_MARKER)
    assert block_lines[3].endswith("缩到 1600" + TRUNCATION_MARKER)
    assert text.count(INJECT_HEADER) == 1
    assert "每次整理先输出" not in text
    assert "用户偏好" not in expected.text

    inj = [e for e in events if e.type == "experience.injected"]
    assert len(inj) == 1
    data = inj[0].data
    assert data["run_id"] == res["run_id"]
    assert data["step"] == 1
    assert data["source"] == "text"
    assert data["ids"] == [c.id for c in cards[:3]]
    assert data["candidates"] == 4
    assert data["injected"] == 3
    assert data["dropped_count"] == 1
    assert data["dropped_from"] == 4
    assert data["dropped_ids"] == [cards[3].id]
    assert data["trimmed_card"] == 3
    assert data["trimmed_chars"] == 41
    assert data["raw_chars"] == 825
    assert data["chars"] == 600
    assert data["query"] == GOAL
    assert data["hits"] == 4
    assert data["meta"] == expected.meta
    assert data["notice"] == expected.notice
    kinds = [e.type for e in events]
    assert kinds.index("task.started") < kinds.index("experience.injected") < kinds.index("task.completed")


def test_second_goal_uses_elif_step_one_branch_and_keeps_system_prefix_identical(tmp_path: Path):
    cards = _over_budget_4_cards()
    expected_block = build_inject_block(cards).text
    llm = _CaptureLLM()
    rt = _make_runtime(tmp_path, llm, store=ExperienceStore.from_cards(cards))
    events = _attach(rt)

    first = asyncio.run(rt.submit_text(GOAL, source="text"))
    second = asyncio.run(rt.submit_text(GOAL, source="api"))

    assert first["status"] == "completed" and second["status"] == "completed"
    assert first["run_id"] != second["run_id"]
    assert first["injected_experiences"] == [c.id for c in cards[:3]]
    assert second["injected_experiences"] == [c.id for c in cards[:3]]
    assert len(llm.messages) == 2
    step_line = f"Step: 1/{rt.cfg.agent.max_steps_per_task}\n"
    first_text = _user_text(llm.messages[0])
    second_text = _user_text(llm.messages[1])
    assert f"{step_line}{expected_block}\n" in first_text
    assert f"{step_line}{expected_block}\n" in second_text
    assert "User request (source):" not in second_text
    assert "New user request (api):" in second_text
    # Byte-identical system prefix across injected calls (KV-cache prefix hit).
    assert llm.messages[0][0] == llm.messages[1][0] == {
        "role": "system",
        "content": build_system_prompt(rt._resolved_target()),
    }

    inj = [e for e in events if e.type == "experience.injected"]
    assert len(inj) == 2
    assert [e.data["run_id"] for e in inj] == [first["run_id"], second["run_id"]]
    assert [e.data["source"] for e in inj] == ["text", "api"]


def test_experience_injected_only_on_first_step_of_multi_step_task(tmp_path: Path):
    cards = _over_budget_4_cards()
    expected_block = build_inject_block(cards).text
    llm = _CaptureLLM(script=["click 100 100\n", 'say "好了"\ndone "answered"\n'])
    rt = _make_runtime(tmp_path, llm, store=ExperienceStore.from_cards(cards))
    events = _attach(rt)

    res = asyncio.run(rt.submit_text(GOAL, source="text"))

    assert res["status"] == "completed"
    assert res["injected_experiences"] == [c.id for c in cards[:3]]
    assert len(llm.messages) == 2
    step1_text = _user_text(llm.messages[0])
    step2_text = _user_text(llm.messages[1])
    assert f"Step: 1/{rt.cfg.agent.max_steps_per_task}\n{expected_block}\n" in step1_text
    assert f"Step: 2/{rt.cfg.agent.max_steps_per_task}" in step2_text
    assert INJECT_HEADER not in step2_text
    assert INJECT_FOOTER not in step2_text
    assert "批量重命名分两步走" not in step2_text

    inj = [e for e in events if e.type == "experience.injected"]
    assert len(inj) == 1
    assert inj[0].data["step"] == 1
    assert inj[0].data["run_id"] == res["run_id"]


# ---------------------------------------------------------------------------
# Excluded triggers: partial speech, proactive watch, instant clear, gated sources
# ---------------------------------------------------------------------------


def test_partial_speech_early_action_does_not_retrieve_or_inject(tmp_path: Path):
    spy = _SpyStore(_over_budget_4_cards())
    llm = _CaptureLLM(script=["noop\n"])
    rt = _make_runtime(tmp_path, llm, store=spy)
    events = _attach(rt)

    res = asyncio.run(rt.submit_partial_speech(GOAL, wait=True))

    assert res["status"] == "early_noop"
    assert res["injected_experiences"] == []
    assert spy.calls == 0
    assert [e for e in events if e.type == "experience.injected"] == []
    assert len(llm.messages) == 1
    prompt_text = _user_text(llm.messages[0])
    assert "Trigger: partial_speech" in prompt_text
    assert INJECT_HEADER not in prompt_text


def test_proactive_screen_watch_does_not_retrieve_or_inject(tmp_path: Path):
    spy = _SpyStore(_over_budget_4_cards())
    llm = _CaptureLLM(script=["noop\n"])
    rt = _make_runtime(tmp_path, llm, store=spy)
    events = _attach(rt)
    frame = ScreenFrame(jpeg_bytes=_jpeg(), width=320, height=200, seq=1)

    res = asyncio.run(rt.submit_screen_watch(frame, change_ratio=0.3, wait=True))

    assert res["status"] == "noop"
    assert res["injected_experiences"] == []
    assert spy.calls == 0
    assert [e for e in events if e.type == "experience.injected"] == []
    assert len(llm.messages) == 1
    prompt_text = _user_text(llm.messages[0])
    assert "Trigger: proactive_screen_change" in prompt_text
    assert INJECT_HEADER not in prompt_text


def test_instant_clear_shortcut_does_not_inject_experience(tmp_path: Path):
    spy = _SpyStore(_over_budget_4_cards())
    llm = _CaptureLLM()
    rt = _make_runtime(tmp_path, llm, store=spy)
    events = _attach(rt)

    res = asyncio.run(rt.submit_text("清除标注", source="text"))

    assert res["status"] == "completed"
    assert res["injected_experiences"] == []
    assert spy.calls == 0
    assert [e for e in events if e.type == "experience.injected"] == []
    assert llm.messages == []  # zero-LLM instant path
    committed_text = _user_text(rt.memory.messages())
    assert "User request (text): 清除标注" in committed_text
    assert INJECT_HEADER not in committed_text


def test_final_input_source_gating(tmp_path: Path):
    cards = _over_budget_4_cards()
    expected_block = build_inject_block(cards).text

    for source in ("voice", "api", "ws_text", "task_reactivate"):
        llm = _CaptureLLM()
        rt = _make_runtime(
            tmp_path, llm, store=ExperienceStore.from_cards(cards), runs=f"runs_{source}"
        )
        events = _attach(rt)
        res = asyncio.run(rt.submit_text(GOAL, source=source))
        assert res["status"] == "completed"
        assert res["injected_experiences"] == [c.id for c in cards[:3]]
        assert f"Step: 1/{rt.cfg.agent.max_steps_per_task}\n{expected_block}\n" in _user_text(llm.messages[0])
        inj = [e for e in events if e.type == "experience.injected"]
        assert len(inj) == 1 and inj[0].data["source"] == source

    for source in ("screen_watch", "voice_partial", "unknown_source"):
        spy = _SpyStore(cards)
        llm = _CaptureLLM()
        rt = _make_runtime(tmp_path, llm, store=spy, runs=f"runs_neg_{source}")
        events = _attach(rt)
        res = asyncio.run(rt.submit_text(GOAL, source=source))
        assert res["status"] == "completed"
        assert res["injected_experiences"] == []
        assert spy.calls == 0
        assert [e for e in events if e.type == "experience.injected"] == []
        assert INJECT_HEADER not in _user_text(llm.messages[0])


# ---------------------------------------------------------------------------
# No hits / disabled config / graceful failure
# ---------------------------------------------------------------------------


def test_no_hits_leaves_fast_user_text_identical_and_emits_no_event(tmp_path: Path):
    cards = _over_budget_4_cards()
    other_goal = "帮我写一首关于秋天的诗"

    baseline_llm = _CaptureLLM()
    baseline_rt = _make_runtime(tmp_path, baseline_llm, runs="runs_baseline")
    baseline_res = asyncio.run(baseline_rt.submit_text(other_goal, source="text"))
    assert baseline_res["status"] == "completed"
    baseline_norm = _normalized(_user_text(baseline_llm.messages[0])).replace(
        str(tmp_path / "runs_baseline"), "<runs>"
    )

    for index, store in enumerate((ExperienceStore.from_cards(cards), ExperienceStore.from_cards([]))):
        runs = f"runs_case_{index}"
        llm = _CaptureLLM()
        rt = _make_runtime(tmp_path, llm, store=store, runs=runs)
        events = _attach(rt)
        res = asyncio.run(rt.submit_text(other_goal, source="text"))
        assert res["status"] == "completed"
        assert res["injected_experiences"] == []
        assert res["run_id"].startswith("run_")
        assert [e for e in events if e.type == "experience.injected"] == []
        text = _user_text(llm.messages[0])
        assert INJECT_HEADER not in text
        assert _normalized(text).replace(str(tmp_path / runs), "<runs>") == baseline_norm


def test_disabled_or_zero_limit_config_skips_retrieval_entirely(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("SKYDIVE_EXPERIENCE", raising=False)
    cards = _over_budget_4_cards()

    baseline_llm = _CaptureLLM()
    baseline_rt = _make_runtime(tmp_path, baseline_llm, runs="runs_baseline")
    asyncio.run(baseline_rt.submit_text(GOAL, source="text"))
    baseline_norm = _normalized(_user_text(baseline_llm.messages[0])).replace(
        str(tmp_path / "runs_baseline"), "<runs>"
    )

    cases = [
        ("enabled_false", lambda cfg: setattr(cfg.experience, "enabled", False), None),
        ("first_step_false", lambda cfg: setattr(cfg.experience, "inject_first_step", False), None),
        ("max_times_zero", lambda cfg: setattr(cfg.experience, "inject_max_times_per_run", 0), None),
        ("env_off", None, "off"),
    ]
    for name, mutate, env_value in cases:
        spy = _SpyStore(cards)
        llm = _CaptureLLM()
        runs = f"runs_{name}"
        rt = _make_runtime(tmp_path, llm, store=spy, mutate=mutate, runs=runs)
        events = _attach(rt)
        if env_value is not None:
            monkeypatch.setenv("SKYDIVE_EXPERIENCE", env_value)
        try:
            res = asyncio.run(rt.submit_text(GOAL, source="text"))
        finally:
            monkeypatch.delenv("SKYDIVE_EXPERIENCE", raising=False)
        assert res["status"] == "completed"
        assert res["injected_experiences"] == []
        assert spy.calls == 0
        assert [e for e in events if e.type == "experience.injected"] == []
        text = _user_text(llm.messages[0])
        assert INJECT_HEADER not in text
        assert _normalized(text).replace(str(tmp_path / runs), "<runs>") == baseline_norm


def test_runtime_experience_config_filters_retrieval_before_injection(tmp_path: Path):
    cards = _over_budget_4_cards()
    llm = _CaptureLLM()
    store = ExperienceStore.from_cards(cards)  # store-level default config (min_confidence=0.45)
    rt = _make_runtime(
        tmp_path,
        llm,
        store=store,
        mutate=lambda cfg: setattr(cfg.experience, "min_confidence", 0.70),
    )
    events = _attach(rt)

    res = asyncio.run(rt.submit_text(GOAL, source="text"))

    assert res["status"] == "completed"
    assert res["injected_experiences"] == [cards[0].id, cards[1].id]
    inj = [e for e in events if e.type == "experience.injected"]
    assert len(inj) == 1
    data = inj[0].data
    assert data["hits"] == 2
    assert data["candidates"] == 2
    assert data["injected"] == 2
    assert data["dropped_count"] == 0
    assert data["chars"] == 437
    assert "环境备注" not in _user_text(llm.messages[0])


def test_injection_failure_is_swallowed_and_task_still_completes(tmp_path: Path, capsys):
    llm = _CaptureLLM()
    rt = _make_runtime(tmp_path, llm, store=_ExplodingStore())
    events = _attach(rt)

    res = asyncio.run(rt.submit_text(GOAL, source="text"))

    assert res["status"] == "completed"
    assert res["injected_experiences"] == []
    assert [e for e in events if e.type == "experience.injected"] == []
    assert len(llm.messages) == 1
    text = _user_text(llm.messages[0])
    assert INJECT_HEADER not in text
    assert f"Step: 1/{rt.cfg.agent.max_steps_per_task}\nEmit exactly one GUI command" in text
    out = capsys.readouterr().out
    assert "[EXPERIENCE]" in out
    assert "store exploded" in out


# ---------------------------------------------------------------------------
# Snapshot file loading + hot reload
# ---------------------------------------------------------------------------


def test_maintenance_edit_is_picked_up_by_runtime_hot_reload(tmp_path: Path):
    from skydive_agent.context.experience_maintenance import edit_experience

    card = _card(
        id="exp_20261222T181000_hotrel",
        kind="preference",
        confidence=0.87,
        seen=2,
        playbook=["旧摘要：先手动改名"],
        aliases=["整理发票"],
    )
    path = tmp_path / "runs" / "desktop" / "experiences" / "experiences.json"
    ExperienceStore([card], path=path).save()

    llm = _CaptureLLM()
    rt = _make_runtime(tmp_path, llm)
    events = _attach(rt)

    first = asyncio.run(rt.submit_text(GOAL, source="text"))
    assert first["status"] == "completed"
    assert first["injected_experiences"] == [card.id]
    first_text = _user_text(llm.messages[0])
    assert INJECT_HEADER in first_text and "旧摘要：先手动改名" in first_text

    edited = edit_experience(
        path,
        card.id,
        {"playbook": ["新摘要：先 dry-run 再批量改名"]},
        config=rt.cfg.experience,
        actor="cli",
    )
    assert edited["changed"] is True

    second = asyncio.run(rt.submit_text(GOAL, source="text"))
    assert second["status"] == "completed"
    assert second["injected_experiences"] == [card.id]
    second_text = _user_text(llm.messages[1])
    assert INJECT_HEADER in second_text
    assert "新摘要：先 dry-run 再批量改名" in second_text
    assert "旧摘要：先手动改名" not in second_text
    inj = [e for e in events if e.type == "experience.injected"]
    assert len(inj) == 2 and [e.data["ids"] for e in inj] == [[card.id], [card.id]]


def test_snapshot_file_loads_from_memory_dir_and_hot_reloads(tmp_path: Path):
    cards = _over_budget_4_cards()
    expected_initial = build_inject_block(cards)
    snap = tmp_path / "runs" / "desktop" / "experiences" / "experiences.json"
    snap.parent.mkdir(parents=True, exist_ok=True)
    snap.write_text(
        json.dumps(
            {"schema": STORE_SCHEMA, "items": [c.model_dump(by_alias=True, mode="json") for c in cards]},
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    llm = _CaptureLLM()
    rt = _make_runtime(tmp_path, llm)
    events = _attach(rt)

    first = asyncio.run(rt.submit_text(GOAL, source="text"))
    assert first["status"] == "completed"
    assert first["injected_experiences"] == [c.id for c in cards[:3]]
    first_text = _user_text(llm.messages[0])
    assert f"Step: 1/{rt.cfg.agent.max_steps_per_task}\n{expected_initial.text}\n" in first_text
    inj = [e for e in events if e.type == "experience.injected"]
    assert len(inj) == 1
    assert (
        inj[0].data["candidates"],
        inj[0].data["injected"],
        inj[0].data["dropped_count"],
        inj[0].data["trimmed_chars"],
    ) == (4, 3, 1, 41)

    reloaded = _card(
        id="exp_20261222T180500_reload",
        kind="success_playbook",
        goal="整理下载目录里的发票",
        confidence=0.90,
        seen=2,
        playbook=["先列出清单再动手整理发票"],
        aliases=["整理发票", "发票整理"],
    )
    expected_reloaded = build_inject_block([reloaded])
    snap.write_text(
        json.dumps(
            {"schema": STORE_SCHEMA, "items": [reloaded.model_dump(by_alias=True, mode="json")]},
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    second = asyncio.run(rt.submit_text(GOAL, source="text"))
    assert second["status"] == "completed"
    assert second["injected_experiences"] == [reloaded.id]
    second_text = _user_text(llm.messages[1])
    assert f"Step: 1/{rt.cfg.agent.max_steps_per_task}\n{expected_reloaded.text}\n" in second_text
    assert "先列出清单再动手整理发票" in second_text
    assert "批量重命名分两步走" not in second_text
    inj = [e for e in events if e.type == "experience.injected"]
    assert len(inj) == 2
    assert inj[1].data["ids"] == [reloaded.id]
    assert inj[1].data["injected"] == 1
    assert inj[1].data["dropped_count"] == 0
    assert inj[1].data["chars"] == expected_reloaded.chars
    assert inj[1].data["raw_chars"] == expected_reloaded.chars
