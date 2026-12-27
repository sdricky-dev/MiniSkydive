"""Experience injection block assembly (spec v0.2 §7.2).

Turns ranked experience cards into the compact first-step prompt block:

* candidate window = Top ``max_candidates`` (default 4 = 3 injection slots + 1 overflow candidate);
* per-card summary capped at ``max_card_chars`` (default 180);
* whole block (header + lines + footer) capped at ``max_inject_chars`` (default 600);
* assembly per §7.2: keep whole lines while they fit → trim the overflow line with
  ``…（已截断）`` (only when at least ``min_partial_chars`` summary chars fit) → otherwise
  drop that card and every lower-ranked candidate from the window entirely
  (``dropped_count`` / ``dropped_from`` / ``dropped_ids``);
* a candidate that still fits whole but hits the ``max_inject`` cap is *not* a drop;
* header/footer declarations are always preserved; an empty candidate list yields
  an empty block (no placeholder text is injected into the prompt).
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Iterable, Sequence

from ..config import ExperienceConfig
from .experience_store import ExperienceCard, ExperienceHit, ExperienceStore, redact_card, redact_text

INJECT_HEADER = "【相关经验 · 仅供参考，以当前画面为准】"
INJECT_FOOTER = "（若当前界面与经验不符，请忽略经验并重新观察当前截图；不要跳过断言与确认）"
TRUNCATION_MARKER = "…（已截断）"
LOW_CONFIDENCE_MARKER = "（低置信）"
LOW_CONFIDENCE_THRESHOLD = 0.6

_TRAILING_PUNCT_RE = re.compile(r"[…，；、,;：:\s]+$")

_KIND_LABELS: dict[str, str] = {
    "success_playbook": "成功要点",
    "failure_lesson": "失败教训",
    "asr_alias": "ASR 别名",
    "env_note": "环境备注",
    "preference": "用户偏好",
}


def card_label(card: ExperienceCard) -> str:
    """Human-readable card kind label used in notices."""
    return _KIND_LABELS.get(card.kind, card.kind)


def card_tag(card: ExperienceCard) -> str:
    """Line prefix tag: ``成功×N`` / ``失败×N`` / ``别名`` / ``环境备注`` / ``用户偏好``."""
    if card.kind == "success_playbook":
        return f"成功×{card.stats.seen}"
    if card.kind == "failure_lesson":
        return f"失败×{card.stats.seen}"
    if card.kind == "asr_alias":
        return "别名"
    if card.kind == "env_note":
        return "环境备注"
    return "用户偏好"


def card_prefix(card: ExperienceCard) -> str:
    return f"- [{card_tag(card)} · 置信 {card.stats.confidence:.2f}] "


def _raw_summary(card: ExperienceCard) -> str:
    if card.kind == "asr_alias":
        alias = card.aliases[0].strip() if card.aliases and card.aliases[0].strip() else ""
        return f"「{alias}」≈「{card.goal_pattern}」" if alias else card.goal_pattern
    if card.kind == "failure_lesson":
        parts = [card.failure_lesson.strip()] if card.failure_lesson and card.failure_lesson.strip() else []
        if card.do_not and card.do_not[0].strip():
            parts.append(card.do_not[0].strip())
        return "；".join(parts) if parts else (card.preconditions.strip() or card.goal_pattern)
    if card.kind == "success_playbook":
        parts = [p.strip() for p in card.playbook[:2] if p and p.strip()]
        if card.do_not and card.do_not[0].strip():
            parts.append(card.do_not[0].strip())
        return "；".join(parts) if parts else (card.preconditions.strip() or card.goal_pattern)
    # env_note / preference: single line
    for candidate in ((card.playbook[0] if card.playbook else ""), card.preconditions, card.goal_pattern):
        if candidate and candidate.strip():
            return candidate.strip()
    return card.goal_pattern


def card_summary(
    card: ExperienceCard,
    *,
    max_card_chars: int = 180,
    low_confidence_marker: bool = True,
) -> str:
    """Render the per-card summary (≤ ``max_card_chars``); low-confidence cards end with ``（低置信）``."""
    text = _raw_summary(card)
    marker = (
        LOW_CONFIDENCE_MARKER
        if (low_confidence_marker and float(card.stats.confidence) < LOW_CONFIDENCE_THRESHOLD)
        else ""
    )
    limit = max(1, int(max_card_chars))
    if len(text) + len(marker) > limit:
        keep = max(1, limit - len(marker) - 1)
        text = text[:keep] + "…"
    return text + marker


@dataclass(frozen=True)
class InjectBlockItem:
    card_id: str
    kind: str
    prefix: str
    summary: str
    truncated: bool
    line: str


@dataclass(frozen=True)
class InjectBlockResult:
    """Outcome of one injection assembly pass (spec §7.2 accounting fields)."""

    text: str
    lines: tuple[str, ...]
    chars: int
    limit: int
    candidates: int
    injected: int
    raw_chars: int
    truncated: bool
    trimmed_card: int | None  # 1-based position in the candidate window (None when no line was trimmed)
    trimmed_chars: int
    dropped_count: int
    dropped_from: int | None  # 1-based position of the first wholly dropped candidate
    dropped_ids: tuple[str, ...]
    meta: str
    notice: str
    items: tuple[InjectBlockItem, ...] = ()

    @property
    def empty(self) -> bool:
        return self.injected == 0 and not self.text

    def to_dict(self) -> dict[str, Any]:
        """JSON-friendly payload matching the CLI ``inject_preview`` / ``experience.injected`` fields."""
        return {
            "candidates": self.candidates,
            "injected": self.injected,
            "dropped_count": self.dropped_count,
            "dropped_from": self.dropped_from,
            "dropped_ids": list(self.dropped_ids),
            "trimmed_card": self.trimmed_card,
            "trimmed_chars": self.trimmed_chars,
            "chars": self.chars,
            "raw_chars": self.raw_chars,
            "limit": self.limit,
            "truncated": self.truncated,
            "lines": len(self.lines),
            "meta": self.meta,
            "notice": self.notice,
        }


def _as_card(item: ExperienceCard | ExperienceHit) -> ExperienceCard:
    if isinstance(item, ExperienceHit):
        return item.card
    return item


def _empty_result(limit: int, candidates: int = 0) -> InjectBlockResult:
    return InjectBlockResult(
        text="",
        lines=(),
        chars=0,
        limit=limit,
        candidates=candidates,
        injected=0,
        raw_chars=0,
        truncated=False,
        trimmed_card=None,
        trimmed_chars=0,
        dropped_count=0,
        dropped_from=None,
        dropped_ids=(),
        meta="无命中 · 不注入",
        notice="",
        items=(),
    )


def build_inject_block(
    candidates: Iterable[ExperienceCard | ExperienceHit] | None,
    config: ExperienceConfig | None = None,
) -> InjectBlockResult:
    """Assemble the first-step experience hint block per spec v0.2 §7.2.

    ``candidates`` must be given in ranked order (highest score first, e.g. the
    output of :meth:`ExperienceStore.retrieve`). Non-active cards and cards below
    ``inject_min_confidence`` are filtered out before the Top-``max_candidates``
    window is taken; low-confidence survivors (< 0.60) are placed after
    high-confidence cards inside the window.
    """
    cfg = config or ExperienceConfig()
    limit = int(cfg.max_inject_chars)
    max_inject = max(0, int(cfg.max_inject))
    max_candidates = max(1, int(cfg.max_candidates))
    max_card_chars = int(cfg.max_card_chars)
    min_partial = int(cfg.min_partial_chars)

    raw_cards = [_as_card(c) for c in (candidates or [])]
    # Spec §7.5: re-run redaction before rendering (covers cards written before a
    # pattern was configured and any text that slipped past the write-time scrub).
    raw_cards = [redact_card(c, config=cfg)[0] for c in raw_cards]
    eligible = [
        c
        for c in raw_cards
        if c.status == "active" and float(c.stats.confidence) >= float(cfg.inject_min_confidence)
    ]
    window = eligible[:max_candidates]
    if len(window) > 1:
        # Spec §7.2: low-confidence cards (< 0.6) are placed after higher-confidence ones.
        window = [c for c in window if float(c.stats.confidence) >= LOW_CONFIDENCE_THRESHOLD] + [
            c for c in window if float(c.stats.confidence) < LOW_CONFIDENCE_THRESHOLD
        ]

    if not window or max_inject <= 0:
        return _empty_result(limit, candidates=len(window))

    prefixes = [card_prefix(c) for c in window]
    bodies = [card_summary(c, max_card_chars=max_card_chars) for c in window]
    full_lines = [p + b for p, b in zip(prefixes, bodies)]

    def compose(lines_: Sequence[str]) -> str:
        return INJECT_HEADER + "\n" + "\n".join(lines_) + "\n" + INJECT_FOOTER

    raw_chars = len(compose(full_lines))
    kept: list[str] = []
    kept_items: list[InjectBlockItem] = []
    trimmed_idx = -1
    trimmed_chars = 0
    dropped = 0
    drop_from = -1
    budget_full = False

    for i, card in enumerate(window):
        prefix, body, line = prefixes[i], bodies[i], full_lines[i]
        # 1) Still room and the whole line fits → keep it.
        if not budget_full and len(kept) < max_inject and len(compose([*kept, line])) <= limit:
            kept.append(line)
            kept_items.append(InjectBlockItem(card.id, card.kind, prefix, body, False, line))
            continue
        # 2) Still room but the whole line does not fit → try trimming the overflow line.
        if not budget_full and len(kept) < max_inject:
            sum_kept = sum(len(x) for x in kept)
            max_line = limit - (len(INJECT_HEADER) + len(INJECT_FOOTER) + 2 + sum_kept + len(kept))
            body_budget = max_line - len(prefix) - len(TRUNCATION_MARKER)
            cut_body = ""
            if body_budget >= min_partial:
                candidate_body = _TRAILING_PUNCT_RE.sub("", body[:body_budget])
                # Trailing punctuation stripping may shorten the kept summary below the
                # minimum; in that case the card must be dropped whole (spec §7.2 rule 3).
                if len(candidate_body) >= min_partial:
                    cut_body = candidate_body
            if cut_body:
                cut_line = prefix + cut_body + TRUNCATION_MARKER
                if len(compose([*kept, cut_line])) <= limit:
                    kept.append(cut_line)
                    trimmed_idx = i
                    trimmed_chars = len(body) - len(cut_body)
                    budget_full = True
                    kept_items.append(InjectBlockItem(card.id, card.kind, prefix, cut_body, True, cut_line))
                    continue  # budget is now full: check the next overflow candidate for a whole-card drop
            # Whole line and trimmed line both do not fit → drop this card and all lower-ranked ones.
            dropped = len(window) - i
            drop_from = i
            break
        # 3) Injection slots or budget are already full: a line that still fits whole is merely
        #    not selected because of the max_inject cap (not a drop); otherwise it is dropped whole.
        if len(compose([*kept, line])) > limit:
            dropped = len(window) - i
            drop_from = i
        break

    kept_count = len(kept)
    if kept_count == 0:
        if dropped <= 0 or not (0 <= drop_from < len(window)):
            return _empty_result(limit, candidates=len(window))
        dropped_ids = tuple(c.id for c in window[drop_from:])
        first_dropped = drop_from + 1
        tail = "「…（已截断）」之后的内容与整条丢弃的卡片不会进入首步提示，完整内容见经验库卡片。"
        return InjectBlockResult(
            text="",
            lines=(),
            chars=0,
            limit=limit,
            candidates=len(window),
            injected=0,
            raw_chars=raw_chars,
            truncated=True,
            trimmed_card=None,
            trimmed_chars=0,
            dropped_count=dropped,
            dropped_from=first_dropped,
            dropped_ids=dropped_ids,
            meta=f"已注入 0 条 · 丢弃 {dropped} 条 · 0 / {limit} 字符 · 已截断（原文 {raw_chars} 字符）",
            notice=(
                f"⚠ 已触发 {limit} 字符预算截断：第 {first_dropped} 条起 {dropped} 条低分卡片整条丢弃、未注入。"
                f"候选原文 {raw_chars} 字符 → 注入 0 条 0 字符；" + tail
            ),
            items=(),
        )

    text = compose(kept)
    lines = (INJECT_HEADER, *kept, INJECT_FOOTER)
    chars = len(text)
    truncated = trimmed_idx >= 0 or dropped > 0

    if not truncated:
        return InjectBlockResult(
            text=text,
            lines=lines,
            chars=chars,
            limit=limit,
            candidates=len(window),
            injected=kept_count,
            raw_chars=chars,
            truncated=False,
            trimmed_card=None,
            trimmed_chars=0,
            dropped_count=0,
            dropped_from=None,
            dropped_ids=(),
            meta=f"已注入 {kept_count} 条 · {chars} / {limit} 字符",
            notice="",
            items=tuple(kept_items),
        )

    trimmed_card = (trimmed_idx + 1) if trimmed_idx >= 0 else None
    dropped_ids = tuple(c.id for c in window[drop_from:]) if dropped > 0 and drop_from >= 0 else ()
    dropped_from = (drop_from + 1) if dropped > 0 and drop_from >= 0 else None

    parts: list[str] = []
    if trimmed_card is not None:
        parts.append(f"第 {trimmed_card} 条摘要截去 {trimmed_chars} 字符")
    if dropped > 0 and dropped_from is not None:
        d0 = window[dropped_from - 1]
        if dropped == 1:
            parts.append(
                f"第 {dropped_from} 条低分卡片（{card_label(d0)} · 置信 {d0.stats.confidence:.2f}）整条丢弃、未注入"
            )
        else:
            parts.append(f"第 {dropped_from} 条起 {dropped} 条低分卡片整条丢弃、未注入")

    meta = (
        f"已注入 {kept_count} 条"
        + (f" · 丢弃 {dropped} 条" if dropped > 0 else "")
        + f" · {chars} / {limit} 字符 · 已截断（原文 {raw_chars} 字符）"
    )
    tail = (
        "「…（已截断）」之后的内容与整条丢弃的卡片不会进入首步提示，完整内容见经验库卡片。"
        if dropped > 0
        else "「…（已截断）」之后的内容不会进入首步提示，完整内容见经验库卡片。"
    )
    notice = (
        f"⚠ 已触发 {limit} 字符预算截断：" + "；".join(parts) + "。"
        f"候选原文 {raw_chars} 字符 → 注入 {kept_count} 条 {chars} 字符；" + tail
    )

    return InjectBlockResult(
        text=text,
        lines=lines,
        chars=chars,
        limit=limit,
        candidates=len(window),
        injected=kept_count,
        raw_chars=raw_chars,
        truncated=True,
        trimmed_card=trimmed_card,
        trimmed_chars=trimmed_chars,
        dropped_count=dropped,
        dropped_from=dropped_from,
        dropped_ids=dropped_ids,
        meta=meta,
        notice=notice,
        items=tuple(kept_items),
    )


def inject_for_query(
    store: ExperienceStore,
    query: str,
    *,
    app_hints: Iterable[str] | None = None,
    domain_hints: Iterable[str] | None = None,
    frontmost_app: str | None = None,
    platform: str | None = None,
    now: datetime | None = None,
    config: ExperienceConfig | None = None,
    target: str | None = None,
) -> tuple[list[ExperienceHit], InjectBlockResult]:
    """Retrieve ranked hits for ``query`` and assemble the first-step injection block.

    ``target`` selects the per-platform app vocabulary for the scope hints (upstream v0.2.1
    keeps one instant-app keyword table per device target).
    """
    cfg = config or store.config
    hits = store.retrieve(
        query,
        app_hints=app_hints,
        domain_hints=domain_hints,
        frontmost_app=frontmost_app,
        platform=platform,
        now=now,
        target=target,
    )
    return hits, build_inject_block(hits, cfg)


# ---------------------------------------------------------------------------
# seed_context.experience_hints (spec §7.1 / §12 row 6)
# ---------------------------------------------------------------------------

SEED_HINT_MAX_ITEMS = 2
SEED_HINT_MAX_CHARS = 600
SEED_HINT_MIN_SUMMARY_CHARS = 16
_SEED_HINT_KINDS: tuple[str, ...] = ("failure_lesson", "success_playbook")


def _seed_hint_summary(card: ExperienceCard) -> str:
    if card.kind == "failure_lesson":
        summary = (card.failure_lesson or "").strip()
        if not summary and card.playbook:
            summary = card.playbook[0].strip()
        return summary
    return card.playbook[0].strip() if card.playbook else (card.failure_lesson or "").strip()


def build_experience_hints(
    store: ExperienceStore,
    goal: str,
    *,
    app_hints: Iterable[str] | None = None,
    domain_hints: Iterable[str] | None = None,
    frontmost_app: str | None = None,
    platform: str | None = None,
    target: str | None = None,
    config: ExperienceConfig | None = None,
    max_hints: int = SEED_HINT_MAX_ITEMS,
    max_chars: int = SEED_HINT_MAX_CHARS,
    now: datetime | None = None,
) -> list[str]:
    """Build the ``seed_context.experience_hints`` list for the routines escalation path (§7.1).

    The routines runner (not implemented yet) calls this when constructing
    ``RoutineEscalation.seed_context``: at most 2 relevant ``failure_lesson`` /
    ``success_playbook`` cards (ranked by the real retrieval engine), each rendered as
    ``<summary>（失败×N · 置信 0.71 · <id>）`` and redacted, with the whole list capped at
    ``max_chars`` (default 600). Cards that do not fit are trimmed with ``…（已截断）`` or
    skipped when less than ``SEED_HINT_MIN_SUMMARY_CHARS`` summary characters remain.
    """
    cfg = config or store.config
    if max_hints <= 0 or max_chars <= 0:
        return []
    floor = max(float(cfg.min_confidence), float(cfg.inject_min_confidence))
    hits = store.retrieve(
        goal,
        app_hints=app_hints,
        domain_hints=domain_hints,
        frontmost_app=frontmost_app,
        platform=platform,
        target=target,
        now=now,
        statuses=["active"],
        min_confidence=floor,
    )
    hints: list[str] = []
    used = 0
    for hit in hits:
        if len(hints) >= max_hints:
            break
        card = store.get(hit.experience_id)
        if card is None or card.kind not in _SEED_HINT_KINDS:
            continue
        summary = _seed_hint_summary(card)
        if not summary:
            continue
        summary, _ = redact_text(summary, patterns=cfg.redact_patterns)
        suffix, _ = redact_text(
            f"（{card_tag(card)} · 置信 {float(card.stats.confidence):.2f} · {card.id}）",
            patterns=cfg.redact_patterns,
        )
        remaining = max_chars - used
        if remaining <= 0:
            break
        full = f"{summary}{suffix}"
        if len(full) <= remaining:
            hints.append(full)
            used += len(full)
            continue
        keep = remaining - len(suffix) - len(TRUNCATION_MARKER)
        if keep < SEED_HINT_MIN_SUMMARY_CHARS:
            continue
        hints.append(f"{summary[:keep]}{TRUNCATION_MARKER}{suffix}")
        used = max_chars
    return hints
