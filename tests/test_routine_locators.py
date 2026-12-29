"""Tests for the routine locator funnel + OCR probe (spec v0.1 §5.2/§8, failure §5.3).

Tier 0 = AX / window list, tier 1 = ROI (template patch + local OCR), tier 2 = whole
window OCR, tier 3 = screen OCR.  Every tier is cancelable between layers and reports
`tier_results` ({tier, result, elapsed_ms, hits, region}).
"""
from __future__ import annotations

import asyncio
import io
from pathlib import Path
from typing import Any

import pytest
from PIL import Image, ImageDraw

from skydive_agent.agent.runtime import SkyDiveRuntime
from skydive_agent.audio.asr import MockASR
from skydive_agent.config import AppConfig
from skydive_agent.llm.client import LLMCallResult
from skydive_agent.routines.locators import (
    AxElement,
    FrameOCR,
    Locator,
    LocateTarget,
    OcrHit,
    WindowInfo,
    parse_target,
    target_from_step,
    text_score,
)
from skydive_agent.routines.runner import RoutineRunner
from skydive_agent.routines.schema import parse_script
from skydive_agent.types import ScreenFrame

WINDOW = WindowInfo(app="Google Chrome", title="Bilibili", bounds=(0.0, 0.0, 800.0, 600.0))


def _jpeg(size: tuple[int, int] = (800, 600), color: tuple[int, int, int] = (250, 250, 250)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, format="JPEG", quality=95)
    return buf.getvalue()


def _frame(seq: int = 1) -> ScreenFrame:
    data = _jpeg()
    return ScreenFrame(jpeg_bytes=data, width=800, height=600, seq=seq)


class _OcrSpy:
    """OCR provider stub: decides what to return per region and records calls."""

    def __init__(self, handler) -> None:
        self.handler = handler
        self.calls: list[tuple[Any, Any]] = []

    def __call__(self, frame: Any, region: Any) -> list[OcrHit]:
        self.calls.append((getattr(frame, "seq", None), region))
        return list(self.handler(region) or [])


def _run(coro):
    return asyncio.run(coro)


# ---------------------------------------------------------------------------
# target parsing + text score
# ---------------------------------------------------------------------------


def test_parse_target_from_mapping_and_from_step_anchor():
    target = parse_target(
        {
            "kind": "anchor_text",
            "text": "搜索",
            "window": "Google Chrome",
            "rel": [0.64, 0.12],
            "patch": "assets/search.png",
            "roi_pad": 1.8,
            "locate_order": ["roi", "window", "screen"],
            "text_threshold": 0.82,
        }
    )
    assert isinstance(target, LocateTarget)
    assert target.kind == "anchor_text"
    assert target.text == "搜索"
    assert target.window == "Google Chrome"
    assert target.rel == (0.64, 0.12)
    assert target.patch == "assets/search.png"
    assert target.roi_pad == 1.8
    assert target.locate_order == ("roi", "window", "screen")
    assert target.text_threshold == 0.82

    script = parse_script(
        {
            "schema": "routine.script/v1",
            "id": "r",
            "version": 1,
            "status": "verified",
            "triggers": ["打开搜索"],
            "steps": [
                {"kind": "action", "action": "click", "args": {"anchor": "搜索"}},
                {"kind": "action", "action": "click", "args": {"anchor": "确定", "window": "Google Chrome"}},
            ],
        }
    )
    from_step = target_from_step(script.steps[0])
    assert from_step is not None
    assert from_step.text == "搜索"
    assert from_step.kind == "anchor_text"
    second = target_from_step(script.steps[1])
    assert second is not None and second.window == "Google Chrome"


def test_text_score_matches_exact_substring_and_rejects_unrelated():
    assert text_score("搜索", "搜索") == 1.0
    assert text_score("搜索", "搜索 ") == 1.0
    assert text_score("搜索", "点击搜索") >= 0.9
    assert text_score("搜索", "确定") < 0.5
    assert text_score("", "搜索") == 0.0
    assert text_score("搜索", "ＳＯＵ") < 0.5  # NFKC folded, unrelated


# ---------------------------------------------------------------------------
# tier 0: AX / window list
# ---------------------------------------------------------------------------


def test_tier0_ax_hit_short_circuits_the_funnel():
    def ax(win):
        assert win is not None and win.app == "Google Chrome"
        return [AxElement(text="搜索", bounds=(100.0, 50.0, 180.0, 80.0), role="button")]

    ocr = _OcrSpy(lambda region: [OcrHit(text="搜索", bbox=(0, 0, 10, 10), confidence=0.9)])
    locator = Locator(ocr=ocr, windows=lambda: [WINDOW], ax=ax)
    target = parse_target({"text": "搜索", "window": "Google Chrome"})
    result = _run(locator.locate(target, _frame()))

    assert result.ok is True
    assert result.tier == 0
    assert result.tiers_tried == [0]
    assert result.hit is not None
    assert result.hit.center == (140.0, 65.0)
    assert result.hit.text == "搜索"
    assert ocr.calls == []  # tier 0 short-circuits — no OCR needed
    assert result.tier_results[0].tier == 0
    assert result.tier_results[0].result == "hit"
    assert result.tier_results[0].to_dict()["hits"] >= 1


# ---------------------------------------------------------------------------
# tier 1: ROI (OCR + template patch)
# ---------------------------------------------------------------------------


def test_tier1_roi_ocr_hit_uses_a_cropped_region():
    regions: list[Any] = []

    def handler(region):
        regions.append(region)
        if region is not None and region[0] <= 400 <= region[2] and region[1] <= 300 <= region[3]:
            return [OcrHit(text="搜索", bbox=(380.0, 290.0, 420.0, 310.0), confidence=0.95)]
        return []

    ocr = _OcrSpy(handler)
    locator = Locator(ocr=ocr, windows=lambda: [WINDOW])
    target = parse_target({"text": "搜索", "window": "Google Chrome", "rel": [0.5, 0.5], "roi_pad": 1.8})
    result = _run(locator.locate(target, _frame()))

    assert result.ok is True
    assert result.tier == 1
    assert result.tiers_tried == [1]
    assert result.hit is not None
    assert result.hit.center == (400.0, 300.0)
    assert result.hit.text == "搜索"
    assert result.hit.method == "ocr"
    assert result.hit.rel is not None
    assert result.hit.rel[0] == pytest.approx(0.5, abs=1e-6)
    assert result.hit.rel[1] == pytest.approx(0.5, abs=1e-6)
    # OCR was asked for the cropped ROI only, not the full frame
    assert len(regions) == 1
    region = regions[0]
    assert region is not None
    assert 0 <= region[0] < region[2] <= 800 and 0 <= region[1] < region[3] <= 600
    assert region[2] - region[0] < 800


def test_tier1_template_patch_hit_without_ocr(tmp_path: Path):
    # build a frame with a distinctive block pasted near the centre (400, 300)
    base = Image.new("RGB", (800, 600), (250, 250, 250))
    draw = ImageDraw.Draw(base)
    draw.rectangle([380, 290, 419, 309], fill=(10, 20, 200))
    draw.rectangle([392, 296, 404, 303], fill=(255, 200, 0))
    patch = base.crop((380, 290, 420, 310))
    patch_path = tmp_path / "patch.png"
    patch.save(patch_path)

    buf = io.BytesIO()
    base.save(buf, format="JPEG", quality=95)
    frame = ScreenFrame(jpeg_bytes=buf.getvalue(), width=800, height=600, seq=3)

    locator = Locator(windows=lambda: [WINDOW])  # no OCR provider at all
    target = parse_target(
        {"text": "搜索", "window": "Google Chrome", "rel": [0.5, 0.5], "patch": str(patch_path), "roi_pad": 1.8}
    )
    result = _run(locator.locate(target, frame))

    assert result.ok is True
    assert result.tier == 1
    assert result.hit is not None
    assert result.hit.method == "template"
    assert result.hit.confidence >= 0.8
    assert result.hit.center[0] == pytest.approx(400.0, abs=2.0)
    assert result.hit.center[1] == pytest.approx(300.0, abs=2.0)


# ---------------------------------------------------------------------------
# tier 2 / tier 3 fallbacks
# ---------------------------------------------------------------------------


def test_tier1_miss_falls_back_to_tier2_window_ocr():
    def handler(region):
        if region == (0.0, 0.0, 800.0, 600.0):
            return [OcrHit(text="搜索", bbox=(300.0, 40.0, 360.0, 70.0), confidence=0.9)]
        return []

    ocr = _OcrSpy(handler)
    locator = Locator(ocr=ocr, windows=lambda: [WINDOW])
    target = parse_target({"text": "搜索", "window": "Google Chrome", "rel": [0.5, 0.5], "roi_pad": 1.8})
    result = _run(locator.locate(target, _frame()))

    assert result.ok is True
    assert result.tier == 2
    assert result.tiers_tried == [1, 2]
    by_tier = {r.tier: r for r in result.tier_results}
    assert by_tier[1].result == "miss"
    assert by_tier[2].result == "hit"
    assert result.hit is not None and result.hit.center == (330.0, 55.0)


def test_tier2_miss_falls_back_to_tier3_screen_ocr():
    def handler(region):
        if region is None:
            return [OcrHit(text="搜索", bbox=(10.0, 20.0, 50.0, 40.0), confidence=0.88)]
        return []

    ocr = _OcrSpy(handler)
    locator = Locator(ocr=ocr, windows=lambda: [WINDOW])
    target = parse_target({"text": "搜索", "window": "Google Chrome", "rel": [0.5, 0.5], "roi_pad": 1.8})
    result = _run(locator.locate(target, _frame()))

    assert result.ok is True
    assert result.tier == 3
    assert result.tiers_tried == [1, 2, 3]
    assert result.hit is not None and result.hit.center == (30.0, 30.0)


def test_all_tiers_miss_returns_not_ok_with_full_accounting():
    ocr = _OcrSpy(lambda region: [])
    locator = Locator(ocr=ocr, windows=lambda: [WINDOW])
    target = parse_target({"text": "搜索", "window": "Google Chrome", "rel": [0.5, 0.5], "roi_pad": 1.8})
    result = _run(locator.locate(target, _frame()))

    assert result.ok is False
    assert result.hit is None
    assert result.tier is None
    assert result.tiers_tried == [1, 2, 3]
    assert [r.result for r in result.tier_results if r.tier in (1, 2, 3)] == ["miss", "miss", "miss"]
    payload = result.to_dict()
    assert payload["ok"] is False
    assert [row["tier"] for row in payload["tier_results"]] == [r.tier for r in result.tier_results]
    assert all("elapsed_ms" in row for row in payload["tier_results"])
    assert all("hits" in row for row in payload["tier_results"])


# ---------------------------------------------------------------------------
# locate_order, threshold, missing providers, cancellation
# ---------------------------------------------------------------------------


def test_locate_order_restricts_tiers_and_marks_others_skipped():
    ocr = _OcrSpy(lambda region: [OcrHit(text="搜索", bbox=(10.0, 20.0, 50.0, 40.0), confidence=0.9)] if region is None else [])
    locator = Locator(ocr=ocr, windows=lambda: [WINDOW])
    target = parse_target({"text": "搜索", "window": "Google Chrome", "locate_order": ["screen"]})
    result = _run(locator.locate(target, _frame()))

    assert result.ok is True
    assert result.tier == 3
    assert result.tiers_tried == [3]
    by_tier = {r.tier: r for r in result.tier_results}
    assert by_tier[1].result == "skipped"
    assert by_tier[2].result == "skipped"
    assert by_tier[3].result == "hit"


def test_text_threshold_rejects_weak_matches():
    def handler(region):
        if region is None:
            # "搜一搜" vs "搜索": SequenceMatcher ratio 0.4 — below 0.82, above 0.1
            return [OcrHit(text="搜一搜", bbox=(10.0, 20.0, 50.0, 40.0), confidence=0.9)]
        return []

    ocr = _OcrSpy(handler)
    locator = Locator(ocr=ocr, windows=lambda: [WINDOW])
    target = parse_target({"text": "搜索", "window": "Google Chrome", "locate_order": ["screen"], "text_threshold": 0.82})
    result = _run(locator.locate(target, _frame()))
    assert result.ok is False

    # a low threshold lets the weak match through
    target_low = parse_target({"text": "搜索", "window": "Google Chrome", "locate_order": ["screen"], "text_threshold": 0.1})
    result_low = _run(locator.locate(target_low, _frame()))
    assert result_low.ok is True
    assert result_low.hit is not None and result_low.hit.text == "搜一搜"


def test_missing_providers_yield_skipped_tiers_and_no_hit():
    locator = Locator()  # no OCR, no windows, no AX
    result = _run(locator.locate(parse_target({"text": "搜索"}), _frame()))
    assert result.ok is False
    assert result.tiers_tried == []
    assert [r.result for r in result.tier_results] == ["skipped", "skipped", "skipped", "skipped"]


def test_cancel_between_tiers_stops_the_funnel():
    calls = {"n": 0}

    def check_cancel() -> None:
        calls["n"] += 1
        if calls["n"] >= 3:
            raise asyncio.CancelledError()

    ocr = _OcrSpy(lambda region: [])
    locator = Locator(ocr=ocr, windows=lambda: [WINDOW])
    target = parse_target({"text": "搜索", "window": "Google Chrome", "rel": [0.5, 0.5]})

    async def _go():
        await locator.locate(target, _frame(), check_cancel=check_cancel)

    with pytest.raises(asyncio.CancelledError):
        _run(_go())
    # tier 0 was skipped (no AX), tier 1 ran, then the cancel check before tier 2 fired
    assert calls["n"] >= 3


# ---------------------------------------------------------------------------
# FrameOCR cache
# ---------------------------------------------------------------------------


def test_frame_ocr_caches_by_frame_and_region():
    provider_calls = {"n": 0}

    def provider(frame, region):
        provider_calls["n"] += 1
        return [OcrHit(text="x", bbox=(0, 0, 1, 1))]

    ocr = FrameOCR(provider)
    frame = _frame(seq=7)
    first = ocr(frame, (0, 0, 100, 100))
    second = ocr(frame, (0.0, 0.0, 100.0, 100.0))
    assert first == second
    assert provider_calls["n"] == 1
    assert ocr.calls == 1
    ocr(frame, (0, 0, 200, 200))
    assert provider_calls["n"] == 2
    ocr(_frame(seq=8), (0, 0, 100, 100))
    assert provider_calls["n"] == 3

    uncached = FrameOCR(provider, cache=False)
    uncached(frame, (0, 0, 100, 100))
    uncached(frame, (0, 0, 100, 100))
    assert provider_calls["n"] == 5


# ---------------------------------------------------------------------------
# runner integration: wait_for text_appears via the locator
# ---------------------------------------------------------------------------


class _QuietLLM:
    last_usage: dict[str, Any] = {}
    last_ttft_ms: float | None = 1.0

    async def stream_fast_action(self, messages):
        yield 'say "好了"\ndone "answered"\n'

    async def reflect_low_thinking(self, messages) -> LLMCallResult:
        return LLMCallResult(content='{"task_completed": true, "should_continue": false, "next_action_plan": ""}')

    async def aclose(self) -> None:
        return None


def test_runner_wait_for_text_appears_uses_locator(tmp_path: Path):
    ocr = _OcrSpy(
        lambda region: [OcrHit(text="搜索", bbox=(300.0, 40.0, 360.0, 70.0), confidence=0.9)]
        if region is None or region == (0.0, 0.0, 800.0, 600.0)
        else []
    )
    locator = Locator(ocr=ocr)

    cfg = AppConfig()
    cfg.context.runs_dir = str(tmp_path / "runs")
    cfg.context.restore_recent_memory = False
    cfg.agent.dry_run = True
    cfg.agent.auto_capture_screen = False
    script = parse_script(
        {
            "schema": "routine.script/v1",
            "id": "bili-search",
            "version": 1,
            "status": "verified",
            "triggers": ["打开B站搜索"],
            "steps": [
                {"kind": "wait_for", "expect": "text_appears", "args": {"text": "搜索"}, "timeout_ms": 500},
                {"kind": "action", "action": "press", "args": {"key": "enter"}},
            ],
            "on_failure": {"mode": "escalate"},
        }
    )
    rt = SkyDiveRuntime(cfg, llm=_QuietLLM(), asr=MockASR(), routine_scripts=[script], routine_locator=locator)
    rt._latest_frame = _frame()
    events = []
    rt.on_event(events.append)

    res = asyncio.run(rt.submit_text("打开B站搜索"))

    assert res["status"] == "completed"
    assert res["steps_executed"] == 1
    assert any(e.type == "routine.completed" for e in events)
    assert ocr.calls  # the locator actually probed OCR
