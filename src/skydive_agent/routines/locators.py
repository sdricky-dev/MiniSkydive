"""Routine locator funnel: AX → ROI (template/OCR) → window OCR → screen OCR.

Implements spec v0.1 §5.2 / §8 (funnel tiers are cancel points between layers) and
failure-injection §5.3 (`failure.locator.tier_results[]` bookkeeping).

Tiers:

* **0 — AX / window list** (``ax`` provider): native controls give text + bounds with
  no OCR cost; skipped when no provider is supplied.
* **1 — ROI** (``target.rel`` in the target window + ``roi_pad``): template patch match
  first (numpy NCC over the ROI crop), then local OCR of the same crop.
* **2 — whole window OCR**: OCR restricted to the resolved target window bounds.
* **3 — screen OCR**: OCR of the whole frame.

Every tier returns a :class:`TierResult` (``tier`` / ``result`` hit|miss|skipped /
``elapsed_ms`` / ``hits`` / ``region``); the funnel stops at the first hit.
``FrameOCR`` caches OCR results per ``(frame.seq, region)`` (``[routines] ocr_cache``).

The OCR and AX providers are injected callables so the funnel stays testable offline
and can be backed by macOS Vision, Windows WinRT or a fixture in regression runs.
"""
from __future__ import annotations

import asyncio
import difflib
import io
import math
import re
import time
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Sequence

import numpy as np
from PIL import Image

#: Tier numbers (failure-injection §5.3 "每层 tier(0–3)").
TIER_AX = 0
TIER_ROI = 1
TIER_WINDOW = 2
TIER_SCREEN = 3

#: Default funnel order for the OCR tiers (spec `locate_order: [roi, window, screen]`).
DEFAULT_LOCATE_ORDER: tuple[str, ...] = ("roi", "window", "screen")
_ORDER_TO_TIER: dict[str, int] = {"roi": TIER_ROI, "window": TIER_WINDOW, "screen": TIER_SCREEN}

DEFAULT_TEXT_THRESHOLD = 0.82
DEFAULT_ROI_PAD = 1.8
DEFAULT_PATCH_THRESHOLD = 0.80
#: Minimum half-size of the ROI box in pixels (keeps tiny windows usable).
_MIN_ROI_HALF = 24.0

BBox = tuple[float, float, float, float]


# ---------------------------------------------------------------------------
# provider payloads
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class OcrHit:
    """One OCR text box (frame pixels)."""

    text: str
    bbox: BBox
    confidence: float = 1.0


@dataclass(frozen=True)
class WindowInfo:
    """A window from the window list (bounds are frame/global pixels: x1, y1, x2, y2)."""

    app: str
    title: str = ""
    bounds: BBox = (0.0, 0.0, 0.0, 0.0)
    display_id: int | None = None


@dataclass(frozen=True)
class AxElement:
    """One accessibility element (native control text + bounds)."""

    text: str
    role: str = ""
    bounds: BBox = (0.0, 0.0, 0.0, 0.0)
    window: str = ""


#: ``ocr(frame, region) -> list[OcrHit]``; ``region`` is a frame-pixel bbox or ``None`` (whole frame).
OcrProvider = Callable[[Any, "BBox | None"], Sequence[OcrHit]]
WindowsProvider = Callable[[], Sequence[WindowInfo]]
AxProvider = Callable[[WindowInfo | None], Sequence[AxElement]]


# ---------------------------------------------------------------------------
# target
# ---------------------------------------------------------------------------


@dataclass
class LocateTarget:
    """The locator part of a step target (spec `target: {kind, text, window, rel, patch, ...}`)."""

    kind: str = "anchor_text"
    text: str = ""
    window: str = ""
    rel: tuple[float, float] | None = None
    patch: str = ""
    roi_pad: float = DEFAULT_ROI_PAD
    locate_order: tuple[str, ...] = DEFAULT_LOCATE_ORDER
    text_threshold: float = DEFAULT_TEXT_THRESHOLD


def parse_target(raw: Mapping[str, Any] | None) -> LocateTarget:
    """Build a :class:`LocateTarget` from a raw mapping (missing fields fall back to defaults)."""
    data = dict(raw or {})
    rel: tuple[float, float] | None = None
    rel_raw = data.get("rel")
    if isinstance(rel_raw, (list, tuple)) and len(rel_raw) >= 2:
        try:
            rel = (float(rel_raw[0]), float(rel_raw[1]))
        except (TypeError, ValueError):
            rel = None
    order_raw = data.get("locate_order")
    if isinstance(order_raw, (list, tuple, str)) and order_raw:
        items = [order_raw] if isinstance(order_raw, str) else list(order_raw)
        order = tuple(str(item).strip().lower() for item in items if str(item).strip().lower() in _ORDER_TO_TIER)
    else:
        order = ()
    if not order:
        order = DEFAULT_LOCATE_ORDER
    try:
        roi_pad = float(data.get("roi_pad") or DEFAULT_ROI_PAD)
    except (TypeError, ValueError):
        roi_pad = DEFAULT_ROI_PAD
    try:
        threshold = float(data.get("text_threshold") or DEFAULT_TEXT_THRESHOLD)
    except (TypeError, ValueError):
        threshold = DEFAULT_TEXT_THRESHOLD
    text = data.get("text") or data.get("anchor") or ""
    return LocateTarget(
        kind=str(data.get("kind") or "anchor_text"),
        text=str(text).strip(),
        window=str(data.get("window") or "").strip(),
        rel=rel,
        patch=str(data.get("patch") or "").strip(),
        roi_pad=roi_pad,
        locate_order=order,
        text_threshold=threshold,
    )


def target_from_step(step: Any) -> LocateTarget | None:
    """Extract a locate target from a routine step's args (``target`` dict or ``anchor`` text)."""
    args = getattr(step, "args", None) or {}
    if not isinstance(args, Mapping):
        return None
    raw_target = args.get("target")
    if isinstance(raw_target, Mapping):
        merged = dict(raw_target)
        if not merged.get("window") and args.get("window"):
            merged["window"] = args.get("window")
        return parse_target(merged)
    anchor = args.get("anchor") or args.get("target_text")
    if isinstance(anchor, str) and anchor.strip():
        return parse_target(
            {
                "kind": "anchor_text",
                "text": anchor,
                "window": args.get("window", ""),
                "rel": args.get("rel"),
                "patch": args.get("patch", ""),
                "roi_pad": args.get("roi_pad", DEFAULT_ROI_PAD),
                "text_threshold": args.get("text_threshold", DEFAULT_TEXT_THRESHOLD),
            }
        )
    return None


# ---------------------------------------------------------------------------
# text helpers
# ---------------------------------------------------------------------------

_WS_RE = re.compile(r"\s+")


def normalize_text(text: str) -> str:
    """NFKC + lowercase + whitespace removed (used for OCR/AX text matching)."""
    s = unicodedata.normalize("NFKC", text or "").strip().lower()
    return _WS_RE.sub("", s)


def text_score(want: str, got: str) -> float:
    """Similarity in [0, 1] between the target text and an OCR/AX text (1.0 = exact)."""
    a, b = normalize_text(want), normalize_text(got)
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    if a in b or b in a:
        return 0.95
    return difflib.SequenceMatcher(None, a, b).ratio()


# ---------------------------------------------------------------------------
# FrameOCR cache
# ---------------------------------------------------------------------------


def _region_key(region: BBox | None) -> tuple[float, ...] | None:
    if region is None:
        return None
    return tuple(round(float(v), 3) for v in region)


class FrameOCR:
    """OCR with a per-``(frame.seq, region)`` cache (spec ``[routines] ocr_cache``)."""

    def __init__(self, provider: OcrProvider | None = None, *, cache: bool = True) -> None:
        self.provider = provider
        self.cache = bool(cache)
        self.calls = 0
        self._cache: dict[tuple[Any, ...], list[OcrHit]] = {}

    @property
    def available(self) -> bool:
        return self.provider is not None

    def clear(self) -> None:
        self._cache.clear()

    def __call__(self, frame: Any, region: BBox | None = None) -> list[OcrHit]:
        if self.provider is None:
            return []
        key = (getattr(frame, "seq", id(frame)), _region_key(region))
        if self.cache and key in self._cache:
            return list(self._cache[key])
        self.calls += 1
        try:
            hits = list(self.provider(frame, region) or [])
        except Exception:
            hits = []
        if self.cache:
            self._cache[key] = list(hits)
        return hits


# ---------------------------------------------------------------------------
# results
# ---------------------------------------------------------------------------


@dataclass
class TierResult:
    """Outcome of one funnel tier (feeds ``failure.locator.tier_results``)."""

    tier: int
    result: str  # hit | miss | skipped
    elapsed_ms: float = 0.0
    hits: int = 0
    detail: str = ""
    region: BBox | None = None

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "tier": self.tier,
            "result": self.result,
            "elapsed_ms": self.elapsed_ms,
            "hits": self.hits,
        }
        if self.region is not None:
            out["region"] = [round(float(v), 1) for v in self.region]
        if self.detail:
            out["detail"] = self.detail
        return out


@dataclass
class LocateHit:
    """Where the target was found."""

    tier: int
    bbox: BBox
    center: tuple[float, float]
    text: str = ""
    confidence: float = 1.0
    method: str = "ocr"  # ax | template | ocr
    rel: tuple[float, float] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "tier": self.tier,
            "bbox": [round(float(v), 1) for v in self.bbox],
            "center": [round(float(v), 1) for v in self.center],
            "text": self.text,
            "confidence": round(float(self.confidence), 4),
            "method": self.method,
            "rel": list(self.rel) if self.rel is not None else None,
        }


@dataclass
class LocateResult:
    """The funnel outcome: hit + per-tier bookkeeping."""

    ok: bool
    hit: LocateHit | None
    tier: int | None
    tier_results: list[TierResult] = field(default_factory=list)
    elapsed_ms: float = 0.0

    @property
    def tiers_tried(self) -> list[int]:
        return [r.tier for r in self.tier_results if r.result in ("hit", "miss")]

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "tier": self.tier,
            "tiers_tried": self.tiers_tried,
            "hit": self.hit.to_dict() if self.hit is not None else None,
            "tier_results": [r.to_dict() for r in self.tier_results],
            "elapsed_ms": self.elapsed_ms,
        }


# ---------------------------------------------------------------------------
# frame / window helpers
# ---------------------------------------------------------------------------


def _frame_image(frame: Any) -> Image.Image | None:
    if frame is None:
        return None
    if isinstance(frame, Image.Image):
        return frame.convert("RGB")
    data = getattr(frame, "jpeg_bytes", None)
    if data is None:
        data = getattr(frame, "png_bytes", None)
    if data is None and isinstance(frame, (bytes, bytearray)):
        data = bytes(frame)
    if not data:
        return None
    try:
        return Image.open(io.BytesIO(data)).convert("RGB")
    except Exception:
        return None


def _frame_size(frame: Any) -> tuple[float, float] | None:
    width = getattr(frame, "width", None)
    height = getattr(frame, "height", None)
    if width and height:
        return float(width), float(height)
    img = _frame_image(frame)
    if img is not None:
        return float(img.width), float(img.height)
    return None


def _window_size(window: WindowInfo | None) -> tuple[float, float]:
    if window is None:
        return 0.0, 0.0
    x1, y1, x2, y2 = (float(v) for v in window.bounds)
    return max(0.0, x2 - x1), max(0.0, y2 - y1)


def find_window(windows: Iterable[WindowInfo], name: str) -> WindowInfo | None:
    """Resolve a window by app / title (case-insensitive substring match)."""
    want = normalize_text(name)
    if not want:
        return None
    for window in windows or ():
        app = normalize_text(window.app)
        title = normalize_text(window.title)
        if want and (want in app or want in title or (app and app in want)):
            return window
    return None


def _make_hit(
    tier: int,
    bbox: BBox,
    *,
    text: str,
    confidence: float,
    window: WindowInfo | None,
    method: str,
) -> LocateHit:
    x1, y1, x2, y2 = (float(v) for v in bbox)
    cx, cy = (x1 + x2) / 2.0, (y1 + y2) / 2.0
    rel: tuple[float, float] | None = None
    ww, wh = _window_size(window)
    if ww > 0 and wh > 0 and window is not None:
        wx1, wy1 = float(window.bounds[0]), float(window.bounds[1])
        rel = (round((cx - wx1) / ww, 4), round((cy - wy1) / wh, 4))
    return LocateHit(
        tier=tier,
        bbox=(x1, y1, x2, y2),
        center=(cx, cy),
        text=text,
        confidence=float(confidence),
        method=method,
        rel=rel,
    )


# ---------------------------------------------------------------------------
# template matching (numpy NCC)
# ---------------------------------------------------------------------------


def _ncc(region: np.ndarray, tpl: np.ndarray) -> tuple[float, tuple[int, int]]:
    """Normalized cross-correlation of ``tpl`` over ``region`` → (score, (x, y))."""
    h, w = region.shape
    th, tw = tpl.shape
    if th > h or tw > w or th == 0 or tw == 0:
        return -1.0, (0, 0)
    centred_tpl = tpl - tpl.mean()
    tpl_norm = math.sqrt(float((centred_tpl * centred_tpl).sum()))
    if tpl_norm <= 1e-9:
        return -1.0, (0, 0)
    best_score = -1.0
    best_xy = (0, 0)
    for y in range(h - th + 1):
        band = region[y : y + th]
        windows = np.lib.stride_tricks.sliding_window_view(band, (th, tw))[0]
        centred = windows - windows.mean(axis=(1, 2), keepdims=True)
        num = (centred * centred_tpl).sum(axis=(1, 2))
        den = np.sqrt((centred * centred).sum(axis=(1, 2))) * tpl_norm
        with np.errstate(divide="ignore", invalid="ignore"):
            scores = np.where(den > 1e-9, num / den, -1.0)
        j = int(np.argmax(scores))
        score = float(scores[j])
        if score > best_score:
            best_score = score
            best_xy = (j, y)
    return best_score, best_xy


def match_template(
    frame: Any, patch: str | Path | Image.Image, region: BBox
) -> tuple[float, BBox] | None:
    """Template-match ``patch`` inside ``region`` of ``frame``; returns ``(score, bbox)``."""
    img = _frame_image(frame)
    if img is None:
        return None
    try:
        if isinstance(patch, Image.Image):
            patch_img = patch.convert("RGB")
        else:
            patch_path = Path(str(patch)).expanduser()
            if not patch_path.is_file():
                return None
            with Image.open(patch_path) as raw_patch:
                patch_img = raw_patch.convert("RGB")
    except Exception:
        return None
    x1, y1, x2, y2 = (int(round(float(v))) for v in region)
    x1, y1 = max(0, x1), max(0, y1)
    x2, y2 = min(img.width, x2), min(img.height, y2)
    if x2 - x1 < patch_img.width or y2 - y1 < patch_img.height:
        return None
    region_gray = np.asarray(img.crop((x1, y1, x2, y2)).convert("L"), dtype=np.float64)
    tpl_gray = np.asarray(patch_img.convert("L"), dtype=np.float64)
    score, (mx, my) = _ncc(region_gray, tpl_gray)
    bbox: BBox = (
        float(x1 + mx),
        float(y1 + my),
        float(x1 + mx + patch_img.width),
        float(y1 + my + patch_img.height),
    )
    return score, bbox


# ---------------------------------------------------------------------------
# Locator
# ---------------------------------------------------------------------------


def _best_text_hit(hits: Sequence[OcrHit], target: LocateTarget) -> tuple[OcrHit | None, float]:
    if not target.text:
        return None, 0.0
    best: OcrHit | None = None
    best_score = 0.0
    for hit in hits:
        score = text_score(target.text, hit.text)
        if score >= target.text_threshold and score > best_score:
            best, best_score = hit, score
    return best, best_score


class Locator:
    """The routine locator funnel (probe + tier bookkeeping)."""

    def __init__(
        self,
        *,
        ocr: FrameOCR | OcrProvider | None = None,
        windows: WindowsProvider | None = None,
        ax: AxProvider | None = None,
        patch_threshold: float = DEFAULT_PATCH_THRESHOLD,
        ocr_cache: bool = True,
    ) -> None:
        if isinstance(ocr, FrameOCR):
            self.ocr = ocr
        else:
            self.ocr = FrameOCR(ocr, cache=ocr_cache)
        self.windows = windows
        self.ax = ax
        self.patch_threshold = float(patch_threshold)

    async def _tick(self, check_cancel: Callable[[], None] | None) -> None:
        """Cancel point between funnel layers (spec §8)."""
        if check_cancel is not None:
            check_cancel()
        await asyncio.sleep(0)
        if check_cancel is not None:
            check_cancel()

    def _resolve_window(self, target: LocateTarget, window: WindowInfo | None) -> WindowInfo | None:
        if window is not None:
            return window
        if self.windows is None:
            return None
        try:
            return find_window(self.windows() or [], target.window)
        except Exception:
            return None

    def _roi_for(
        self, target: LocateTarget, window: WindowInfo | None, frame_size: tuple[float, float] | None
    ) -> BBox | None:
        if frame_size is None or window is None:
            return None
        fw, fh = frame_size
        wx1, wy1, wx2, wy2 = (float(v) for v in window.bounds)
        ww, wh = wx2 - wx1, wy2 - wy1
        if ww <= 0 or wh <= 0:
            return None
        if target.rel is None:
            box = (wx1, wy1, wx2, wy2)
        else:
            cx = wx1 + target.rel[0] * ww
            cy = wy1 + target.rel[1] * wh
            pad = max(float(target.roi_pad), 0.1)
            half_w = max(_MIN_ROI_HALF, ww * 0.10 * pad)
            half_h = max(_MIN_ROI_HALF, wh * 0.10 * pad)
            box = (cx - half_w, cy - half_h, cx + half_w, cy + half_h)
        x1 = max(0.0, min(fw, box[0]))
        y1 = max(0.0, min(fh, box[1]))
        x2 = max(0.0, min(fw, box[2]))
        y2 = max(0.0, min(fh, box[3]))
        if x2 - x1 < 4.0 or y2 - y1 < 4.0:
            return None
        return (x1, y1, x2, y2)

    def _tier_ax(self, target: LocateTarget, window: WindowInfo | None) -> tuple[TierResult, LocateHit | None]:
        if self.ax is None or not target.text:
            return TierResult(TIER_AX, "skipped", detail="未提供 AX/window provider 或目标无文本"), None
        try:
            elements = list(self.ax(window) or [])
        except Exception:
            elements = []
        best: AxElement | None = None
        best_score = 0.0
        hits = 0
        for element in elements:
            score = text_score(target.text, getattr(element, "text", "") or "")
            if score >= target.text_threshold:
                hits += 1
                if score > best_score:
                    best, best_score = element, score
        if best is None:
            return TierResult(TIER_AX, "miss", hits=hits, detail="AX 无匹配"), None
        bbox = tuple(float(v) for v in best.bounds)
        hit = _make_hit(
            TIER_AX, bbox, text=best.text, confidence=best_score, window=window, method="ax"
        )
        return TierResult(TIER_AX, "hit", hits=hits, region=hit.bbox), hit

    def _tier_roi(
        self, target: LocateTarget, frame: Any, window: WindowInfo | None, frame_size: tuple[float, float] | None
    ) -> tuple[TierResult, LocateHit | None]:
        roi = self._roi_for(target, window, frame_size)
        if roi is None:
            return TierResult(TIER_ROI, "skipped", detail="没有 ROI 提示（需要窗口与 rel）"), None
        if target.patch:
            matched = match_template(frame, target.patch, roi)
            if matched is not None:
                score, bbox = matched
                if score >= self.patch_threshold:
                    hit = _make_hit(
                        TIER_ROI, bbox, text=target.text, confidence=score, window=window, method="template"
                    )
                    return TierResult(TIER_ROI, "hit", hits=1, region=roi), hit
        if self.ocr.available:
            hits = self.ocr(frame, roi)
            best, score = _best_text_hit(hits, target)
            if best is not None:
                hit = _make_hit(
                    TIER_ROI,
                    best.bbox,
                    text=best.text,
                    confidence=max(score, float(best.confidence)),
                    window=window,
                    method="ocr",
                )
                return TierResult(TIER_ROI, "hit", hits=len(hits), region=roi), hit
            return TierResult(TIER_ROI, "miss", hits=len(hits), region=roi), None
        if target.patch:
            return TierResult(TIER_ROI, "miss", hits=0, region=roi, detail="模板未命中且无 OCR provider"), None
        return TierResult(TIER_ROI, "skipped", hits=0, region=roi, detail="未提供 OCR provider"), None

    def _tier_window_ocr(
        self, target: LocateTarget, frame: Any, window: WindowInfo | None
    ) -> tuple[TierResult, LocateHit | None]:
        if window is None:
            return TierResult(TIER_WINDOW, "skipped", detail="未解析到目标窗口"), None
        if not self.ocr.available:
            return TierResult(TIER_WINDOW, "skipped", detail="未提供 OCR provider"), None
        region: BBox = tuple(float(v) for v in window.bounds)  # type: ignore[assignment]
        hits = self.ocr(frame, region)
        best, score = _best_text_hit(hits, target)
        if best is not None:
            hit = _make_hit(
                TIER_WINDOW,
                best.bbox,
                text=best.text,
                confidence=max(score, float(best.confidence)),
                window=window,
                method="ocr",
            )
            return TierResult(TIER_WINDOW, "hit", hits=len(hits), region=region), hit
        return TierResult(TIER_WINDOW, "miss", hits=len(hits), region=region), None

    def _tier_screen_ocr(self, target: LocateTarget, frame: Any) -> tuple[TierResult, LocateHit | None]:
        if not self.ocr.available:
            return TierResult(TIER_SCREEN, "skipped", detail="未提供 OCR provider"), None
        hits = self.ocr(frame, None)
        best, score = _best_text_hit(hits, target)
        if best is not None:
            hit = _make_hit(
                TIER_SCREEN,
                best.bbox,
                text=best.text,
                confidence=max(score, float(best.confidence)),
                window=None,
                method="ocr",
            )
            return TierResult(TIER_SCREEN, "hit", hits=len(hits)), hit
        return TierResult(TIER_SCREEN, "miss", hits=len(hits)), None

    async def locate(
        self,
        target: LocateTarget | Mapping[str, Any],
        frame: Any,
        *,
        window: WindowInfo | None = None,
        check_cancel: Callable[[], None] | None = None,
    ) -> LocateResult:
        """Run the funnel for ``target`` against ``frame``; stops at the first hit."""
        t0 = time.perf_counter()
        tgt = target if isinstance(target, LocateTarget) else parse_target(target)
        win = self._resolve_window(tgt, window)
        frame_size = _frame_size(frame)
        tiers: list[int] = [TIER_AX] + [_ORDER_TO_TIER[name] for name in tgt.locate_order]
        results: list[TierResult] = []
        hit: LocateHit | None = None
        for tier in tiers:
            await self._tick(check_cancel)
            started = time.perf_counter()
            if tier == TIER_AX:
                tier_result, tier_hit = self._tier_ax(tgt, win)
            elif tier == TIER_ROI:
                tier_result, tier_hit = self._tier_roi(tgt, frame, win, frame_size)
            elif tier == TIER_WINDOW:
                tier_result, tier_hit = self._tier_window_ocr(tgt, frame, win)
            else:
                tier_result, tier_hit = self._tier_screen_ocr(tgt, frame)
            tier_result.elapsed_ms = round((time.perf_counter() - started) * 1000.0, 1)
            results.append(tier_result)
            if tier_hit is not None:
                hit = tier_hit
                break
        # Tiers excluded by `locate_order` stay visible in the audit trail as skipped.
        for tier in (TIER_ROI, TIER_WINDOW, TIER_SCREEN):
            if tier not in tiers:
                results.append(TierResult(tier, "skipped", detail="未包含在 locate_order"))
        results.sort(key=lambda row: row.tier)
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 1)
        return LocateResult(
            ok=hit is not None,
            hit=hit,
            tier=hit.tier if hit is not None else None,
            tier_results=results,
            elapsed_ms=elapsed_ms,
        )
