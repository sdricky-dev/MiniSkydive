"""Experience memory store, card schema, zero-LLM retrieval and snapshot persistence (spec v0.2 §4/§5.5/§6).

Implements the ``routine.experience/v1`` card schema, the snapshot loader
(``experiences.json`` with ``.bak`` fallback and ``.corrupt`` quarantine), atomic
snapshot persistence (file lock + ``.bak`` rotation + JSONL audit), and
``ExperienceStore.retrieve()``:

* query normalization (NFKC / lower / punctuation stripping) + ``asr_alias`` expansion;
* candidate filters: active status, platform, scope, confidence, TTL, ``exclude_apps``;
* scoring: ``0.45*text_sim + 0.20*scope_match + 0.25*confidence + 0.10*recency + 0.10*alias_boost``;
* per-goal kind-bucket dedupe (1 success_playbook + 1 failure_lesson + 1 asr_alias/env_note + 1 preference);
* ranked ``ExperienceHit`` list (the injection stage takes the Top ``max_candidates`` window).

No LLM calls are made anywhere in this module.
"""
from __future__ import annotations

import errno
import json
import logging
import math
import os
import re
import shutil
import sys
import threading
import time
import unicodedata
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Iterable, Iterator, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from ..config import ExperienceConfig

try:  # POSIX
    import fcntl
except ImportError:  # pragma: no cover - Windows
    fcntl = None  # type: ignore[assignment]
try:  # Windows
    import msvcrt
except ImportError:  # pragma: no cover - POSIX
    msvcrt = None  # type: ignore[assignment]

logger = logging.getLogger(__name__)

EXPERIENCE_SCHEMA = "routine.experience/v1"
STORE_SCHEMA = "routine.experience.store/v1"

#: Hits scoring below this are discarded (spec §6.3).
MIN_SCORE = 0.35
#: A ``goal_pattern`` template hit guarantees at least this ``text_sim`` (same as prototype goalHit).
GOAL_MATCH_FLOOR = 0.82
#: Explicit alias hit guarantee (spec §6.3: alias exact → text_sim = 1.0).
ALIAS_MATCH_FLOOR = 1.0
#: BM25 saturation constant used for normalizing raw BM25 into [0, 1).
BM25_SATURATION = 1.0
#: Alias-expansion matches only support (never outrank) an explicit alias match.
ALIAS_EXPANSION_CAP = 0.75
DEFAULT_RECENCY = 0.5

ExperienceKind = Literal["success_playbook", "failure_lesson", "asr_alias", "env_note", "preference"]
ExperienceStatus = Literal["active", "promoted_to_routine", "superseded", "retired"]

_KIND_BUCKETS: dict[str, str] = {
    "success_playbook": "success_playbook",
    "failure_lesson": "failure_lesson",
    "asr_alias": "alias_env",
    "env_note": "alias_env",
    "preference": "preference",
}
_PUNCT_RE = re.compile(r"[^\w\u3400-\u9fff{}]+", re.UNICODE)
_PLACEHOLDER_RE = re.compile(r"\{[^{}]+\}")
_ASCII_WORD_RE = re.compile(r"[a-z0-9_]+")
_CJK_RUN_RE = re.compile(r"[\u3400-\u9fff]+")
_TS_FORMATS = ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d")


# ---------------------------------------------------------------------------
# Card schema (routine.experience/v1)
# ---------------------------------------------------------------------------


class ExperienceScope(BaseModel):
    apps: list[str] = Field(default_factory=list)
    bundle_ids: list[str] = Field(default_factory=list)
    domains: list[str] = Field(default_factory=list)
    platform: str = ""  # "" = platform-agnostic (macos / windows / linux / android)


class ExperienceOutcome(BaseModel):
    result: Literal["success", "partial", "failed"] = "success"
    failure_code: str | None = None
    step: int | None = None
    recovered_by_llm: bool | None = None


class ExperienceEvidence(BaseModel):
    trace_ref: str = ""
    events_idx: list[int] = Field(default_factory=list)
    frames: list[str] = Field(default_factory=list)
    divergence_id: str | None = None


class ExperienceStats(BaseModel):
    seen: int = 1
    success_after_hint: int = 0
    contradictions: int = 0
    last_used: str = ""
    last_seen: str = ""
    confidence: float = Field(default=0.55, ge=0.0, le=1.0, allow_inf_nan=False)
    #: Consecutive successful runs with consistent step summaries (spec §8 promotion, E12).
    success_streak: int = 0


class ExperienceRedaction(BaseModel):
    applied: bool = True
    fields: list[str] = Field(default_factory=list)


class ExperienceCard(BaseModel):
    """One experience card (``routine.experience/v1``)."""

    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    schema_: str = Field(default=EXPERIENCE_SCHEMA, alias="schema")
    id: str
    kind: ExperienceKind
    created_at: str = ""
    updated_at: str = ""
    goal_pattern: str
    aliases: list[str] = Field(default_factory=list)
    scope: ExperienceScope = Field(default_factory=ExperienceScope)
    preconditions: str = ""
    outcome: ExperienceOutcome = Field(default_factory=ExperienceOutcome)
    playbook: list[str] = Field(default_factory=list)
    failure_lesson: str = ""
    do_not: list[str] = Field(default_factory=list)
    evidence: ExperienceEvidence = Field(default_factory=ExperienceEvidence)
    stats: ExperienceStats = Field(default_factory=ExperienceStats)
    status: ExperienceStatus = "active"
    source: Literal["rule", "llm", "human"] = "rule"
    redaction: ExperienceRedaction = Field(default_factory=ExperienceRedaction)


# ---------------------------------------------------------------------------
# Text helpers (zero-LLM, pure Python)
# ---------------------------------------------------------------------------


def normalize_text(text: str) -> str:
    """NFKC + lowercase + punctuation-to-space + whitespace collapse (placeholders ``{x}`` kept)."""
    s = unicodedata.normalize("NFKC", text or "").strip().lower()
    s = _PUNCT_RE.sub(" ", s)
    return re.sub(r"\s+", " ", s).strip()


def _compact(text: str) -> str:
    return re.sub(r"\s+", "", normalize_text(text))


def _ngrams(text: str, n: int = 3) -> set[str]:
    c = _compact(text)
    if not c:
        return set()
    if len(c) < n:
        return {c}
    return {c[i : i + n] for i in range(len(c) - n + 1)}


def jaccard_3gram(a: str, b: str) -> float:
    """Character 3-gram Jaccard similarity on normalized text."""
    return _jaccard_sets(frozenset(_ngrams(a)), frozenset(_ngrams(b)))


def recompute_confidence(
    *,
    seen: int,
    success_after_hint: int,
    contradictions: int,
    last_used: str = "",
    now: datetime | None = None,
) -> float:
    """Spec §5.4 confidence formula (transparent and reproducible).

    ``confidence = clamp(0.55 + 0.10*success_after_hint + 0.03*min(seen-1, 4)
    - 0.20*contradictions - 0.05*floor(days_since_last_used/30), 0.05, 0.92)``
    """
    now_dt = now or datetime.now()
    ts = _parse_ts(last_used)
    days = max(0, (now_dt - ts).days) if ts is not None else 0
    value = (
        0.55
        + 0.10 * int(success_after_hint)
        + 0.03 * min(max(int(seen) - 1, 0), 4)
        - 0.20 * int(contradictions)
        - 0.05 * (days // 30)
    )
    return max(0.05, min(0.92, round(value, 4)))


#: Two contradictions retire a card (spec §8 lifecycle).
RETIRED_CONTRADICTIONS = 2
#: Confidence deltas used by the feedback write-back (§5.4 coefficients).
FEEDBACK_SUCCESS_DELTA = 0.10
FEEDBACK_CONTRADICTION_DELTA = 0.20


# ---------------------------------------------------------------------------
# Redaction (spec §5.5 / §7.5, E9)
# ---------------------------------------------------------------------------

#: Replacement text for masked secrets.
REDACTED = "***"

#: Heuristic secret patterns: password / OTP / bank card / API key / bearer token.
_SECRET_HEURISTICS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?i)\b(?:password|passwd|pwd)\s*[:=：]\s*(\S+)"),
    re.compile(r"(?:密码|口令)\s*(?:是|为|[:=：])?\s*([^\s，。；,;]{3,})"),
    re.compile(r"(?i)\b(?:otp|verification[ _-]?code|passcode)\s*[:=：]?\s*(\d{4,8})\b"),
    re.compile(r"(?:验证码|校验码|动态码)\s*(?:是|为|[:=：])?\s*(\d{4,8})"),
    re.compile(r"(?i)\b(?:api[_-]?key|access[_-]?token|secret[_-]?key|token)\s*[:=：]\s*([A-Za-z0-9_\-.]{8,})"),
    re.compile(r"(?i)\bBearer\s+([A-Za-z0-9_\-.]{8,})"),
    re.compile(r"\b(?:sk-[A-Za-z0-9]{12,}|AKIA[0-9A-Z]{16}|ghp_[A-Za-z0-9]{20,})\b"),
    re.compile(r"(?<!\d)(?:\d[ -]?){13,19}(?!\d)"),
)


def _mask_secret_match(match: re.Match[str]) -> str:
    """Replace the captured secret group (or the whole match) with ``***``."""
    if match.lastindex:
        start, end = match.span(1)
        whole = match.group(0)
        return f"{whole[: start - match.start()]}{REDACTED}{whole[end - match.start():]}"
    return REDACTED


def redact_text(
    text: str,
    *,
    patterns: Iterable[str] | None = None,
    secrets: Iterable[str] | None = None,
) -> tuple[str, bool]:
    """Mask credentials in one text (spec §5.5 / §7.5).

    Order: literal secret-slot values → built-in heuristics (password / OTP / bank
    card / API key / bearer token) → configured ``redact_patterns`` (invalid regexes
    are ignored). Returns ``(masked, changed)``.
    """
    if not text:
        return text, False
    masked = text
    for secret in secrets or ():
        raw = str(secret or "").strip()
        if len(raw) >= 3 and raw in masked:
            masked = masked.replace(raw, REDACTED)
    for rx in _SECRET_HEURISTICS:
        masked = rx.sub(_mask_secret_match, masked)
    for raw_pattern in patterns or ():
        try:
            rx = re.compile(str(raw_pattern))
        except re.error:
            continue
        masked = rx.sub(REDACTED, masked)
    return masked, masked != text


def redact_card(
    card: "ExperienceCard",
    *,
    config: ExperienceConfig | None = None,
    secrets: Iterable[str] | None = None,
) -> tuple["ExperienceCard", list[str]]:
    """Return a redacted copy of the card plus the changed field paths (spec §5.5).

    Text fields scrubbed: ``goal_pattern`` / ``preconditions`` / ``failure_lesson`` /
    ``aliases[]`` / ``playbook[]`` / ``do_not[]``. When anything changes,
    ``redaction.applied`` is set to ``True`` and the paths are merged into
    ``redaction.fields``; the input card is never mutated.
    """
    patterns = config.redact_patterns if config is not None else []
    clean = card.model_copy(deep=True)
    fields: list[str] = []

    def _scrub(value: str, path: str) -> str:
        cleaned, changed = redact_text(value, patterns=patterns, secrets=secrets)
        if changed:
            fields.append(path)
        return cleaned

    clean.goal_pattern = _scrub(clean.goal_pattern, "goal_pattern")
    clean.preconditions = _scrub(clean.preconditions, "preconditions")
    clean.failure_lesson = _scrub(clean.failure_lesson, "failure_lesson")
    clean.aliases = [_scrub(a, f"aliases[{i}]") for i, a in enumerate(clean.aliases)]
    clean.playbook = [_scrub(p, f"playbook[{i}]") for i, p in enumerate(clean.playbook)]
    clean.do_not = [_scrub(d, f"do_not[{i}]") for i, d in enumerate(clean.do_not)]
    if fields:
        clean.redaction.applied = True
        merged = list(clean.redaction.fields)
        for path in fields:
            if path not in merged:
                merged.append(path)
        clean.redaction.fields = merged
    return clean, fields


@dataclass(frozen=True)
class FeedbackResult:
    """Outcome of one feedback write-back on a card."""

    card: ExperienceCard
    action: str  # success | contradiction | retired | unrelated | skipped
    delta_confidence: float | None = None
    reason: str = ""


def _jaccard_sets(a: frozenset[str], b: frozenset[str]) -> float:
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


def tokenize(text: str) -> list[str]:
    """Lightweight tokens: ASCII words + CJK bigrams (single CJK char for 1-char runs)."""
    s = normalize_text(text)
    tokens: list[str] = list(_ASCII_WORD_RE.findall(s))
    for run in _CJK_RUN_RE.findall(s):
        if len(run) == 1:
            tokens.append(run)
        else:
            tokens.extend(run[i : i + 2] for i in range(len(run) - 1))
    seen: set[str] = set()
    ordered: list[str] = []
    for tok in tokens:
        if tok and tok not in seen:
            seen.add(tok)
            ordered.append(tok)
    return ordered


def _bm25_norm_scores(query_tokens: list[str], docs_tokens: list[list[str]], k1: float = 1.5, b: float = 0.75) -> list[float]:
    """Return raw BM25 scores for each document (normalized later via x / (x + BM25_SATURATION))."""
    n_docs = len(docs_tokens)
    if n_docs == 0 or not query_tokens:
        return [0.0] * n_docs
    avgdl = sum(len(d) for d in docs_tokens) / n_docs or 1.0
    df: dict[str, int] = {}
    for toks in docs_tokens:
        for tok in set(toks):
            df[tok] = df.get(tok, 0) + 1
    q_unique = list(dict.fromkeys(query_tokens))
    idf = {
        tok: math.log(1.0 + (n_docs - df.get(tok, 0) + 0.5) / (df.get(tok, 0) + 0.5))
        for tok in q_unique
    }
    scores: list[float] = []
    for toks in docs_tokens:
        tf: dict[str, int] = {}
        for tok in toks:
            tf[tok] = tf.get(tok, 0) + 1
        doc_len = len(toks) or 1
        score = 0.0
        for tok in q_unique:
            freq = tf.get(tok, 0)
            if freq == 0:
                continue
            denom = freq + k1 * (1.0 - b + b * doc_len / avgdl)
            score += idf[tok] * freq * (k1 + 1.0) / denom
        scores.append(score)
    return scores


def _parse_ts(raw: str | None) -> datetime | None:
    if not raw:
        return None
    s = raw.strip().replace("T", " ")
    for fmt in _TS_FORMATS:
        try:
            return datetime.strptime(s, fmt)
        except ValueError:
            continue
    return None


def default_platform() -> str:
    if sys.platform == "darwin":
        return "macos"
    if sys.platform == "win32":
        return "windows"
    if sys.platform.startswith("linux"):
        return "linux"
    return ""


def _goal_core(goal_pattern: str) -> str:
    """Goal pattern with ``{placeholder}`` slots removed (used for similarity + containment)."""
    return re.sub(r"\s+", " ", normalize_text(_PLACEHOLDER_RE.sub(" ", goal_pattern))).strip()


def _compile_goal_template(goal_pattern_norm: str) -> re.Pattern[str] | None:
    if "{" not in goal_pattern_norm:
        return None
    parts: list[str] = []
    pos = 0
    for m in _PLACEHOLDER_RE.finditer(goal_pattern_norm):
        parts.append(re.escape(goal_pattern_norm[pos : m.start()]))
        parts.append(".*?")
        pos = m.end()
    parts.append(re.escape(goal_pattern_norm[pos:]))
    try:
        return re.compile("".join(parts))
    except re.error:  # pragma: no cover - defensive
        return None


@dataclass(frozen=True)
class _CardDoc:
    """Per-card precomputed search fields (built once at store construction)."""

    card: ExperienceCard
    text: str
    tokens: tuple[str, ...]
    token_set: frozenset[str]
    trigrams: frozenset[str]
    goal_core: str
    goal_core_trigrams: frozenset[str]
    goal_core_compact: str
    goal_pattern_norm: str
    goal_template: re.Pattern[str] | None
    aliases_norm: tuple[str, ...]
    alias_trigrams: tuple[frozenset[str], ...]


def _build_card_doc(card: ExperienceCard) -> _CardDoc:
    text = _card_search_text(card)
    toks = tuple(tokenize(text))
    goal_norm = normalize_text(card.goal_pattern)
    goal_core = _goal_core(card.goal_pattern)
    aliases_norm = tuple(normalize_text(a) for a in card.aliases)
    return _CardDoc(
        card=card,
        text=text,
        tokens=toks,
        token_set=frozenset(toks),
        trigrams=frozenset(_ngrams(text)),
        goal_core=goal_core,
        goal_core_trigrams=frozenset(_ngrams(goal_core)) if goal_core else frozenset(),
        goal_core_compact=re.sub(r"\s+", "", goal_core),
        goal_pattern_norm=goal_norm,
        goal_template=_compile_goal_template(goal_norm) if goal_norm else None,
        aliases_norm=aliases_norm,
        alias_trigrams=tuple(frozenset(_ngrams(a)) if a else frozenset() for a in aliases_norm),
    )


def _goal_matches(normalized_goal: str, compact_goal: str, doc: _CardDoc) -> bool:
    if not doc.goal_pattern_norm or not normalized_goal:
        return False
    if normalized_goal == doc.goal_pattern_norm:
        return True
    if doc.goal_template is not None and doc.goal_template.fullmatch(normalized_goal):
        return True
    core = doc.goal_core_compact
    return bool(core) and len(core) >= 2 and (core in compact_goal or compact_goal in core)


def _card_search_text(card: ExperienceCard) -> str:
    parts: list[str] = [card.goal_pattern, *card.aliases]
    if card.kind == "failure_lesson":
        if card.failure_lesson:
            parts.append(card.failure_lesson)
    else:
        parts.extend(card.playbook)
    parts.extend(card.do_not)
    if card.preconditions:
        parts.append(card.preconditions)
    return " ".join(p for p in parts if p)


# ---------------------------------------------------------------------------
# Query + hit types
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ExperienceQuery:
    raw: str
    normalized_goal: str
    tokens: tuple[str, ...] = ()
    alias_expansions: tuple[str, ...] = ()
    app_hints: tuple[str, ...] = ()
    domain_hints: tuple[str, ...] = ()
    frontmost_app: str = ""
    platform: str = ""


@dataclass(frozen=True)
class ExperienceHit:
    experience_id: str
    score: float
    breakdown: dict[str, float]
    matched_by: list[str]
    card: ExperienceCard = field(repr=False, compare=False)

    def to_dict(self) -> dict[str, Any]:
        """JSON-friendly payload (``experience search --explain/--json``)."""
        return {
            "experience_id": self.experience_id,
            "kind": self.card.kind,
            "goal_pattern": self.card.goal_pattern,
            "score": round(self.score, 4),
            "breakdown": {k: round(v, 4) for k, v in self.breakdown.items()},
            "matched_by": list(self.matched_by),
        }


# ---------------------------------------------------------------------------
# Candidate filters / scoring
# ---------------------------------------------------------------------------


def resolve_scope_target(target: str | None) -> str:
    """Canonical device target for scope hints (`auto` → host platform)."""
    if target is None:
        return ""
    t = str(target).strip().lower()
    if not t or t == "auto":
        from ..actions.executor import normalize_device_target

        return normalize_device_target("auto")
    from ..actions.executor import normalize_device_target

    return normalize_device_target(t)


def _instant_app_table(target: str | None = None) -> tuple[tuple[re.Pattern[str], str], ...]:
    """Compiled instant-app table for scope hints (upstream keeps one table per target).

    Upstream v0.2.1 moved the tables to ``_INSTANT_APPS_BY_TARGET`` (per device target);
    older layouts exposed a single ``_INSTANT_APPS``. The table is selected by the active
    target so that "打开记事本" resolves to Notepad on Windows but to nothing on macOS.
    """
    try:
        from ..actions import parser as _parser
    except Exception:  # pragma: no cover - parser import is optional for retrieval
        return ()
    by_target = getattr(_parser, "_INSTANT_APPS_BY_TARGET", None)
    if isinstance(by_target, dict):
        key = resolve_scope_target(target) or "macos"
        table = by_target.get(key)
        if not table:
            table = by_target.get("macos") or next(iter(by_target.values()), ())
        return tuple(table)
    legacy = getattr(_parser, "_INSTANT_APPS", None)
    return tuple(legacy) if legacy else ()


def _derive_scope_hints(query: str, target: str | None = None) -> tuple[list[str], list[str]]:
    """Best-effort app/domain hints from the parser's instant-app/site tables (spec §6.1).

    The app vocabulary follows the active device target (upstream v0.2.1 keeps one keyword
    table per target); site hints are target-independent.
    """
    apps: list[str] = []
    domains: list[str] = []
    if not query:
        return apps, domains
    try:
        from ..actions.parser import _INSTANT_SITES
    except Exception:  # pragma: no cover - parser import is optional for retrieval
        return apps, domains
    for pattern, app in _instant_app_table(target):
        if pattern.search(query):
            apps.append(app)
    for pattern, url in _INSTANT_SITES:
        if pattern.search(query):
            host = url.split("://", 1)[-1].split("/", 1)[0]
            if host:
                domains.append(host)
    return apps, domains


def _norm_hints(values: Iterable[str] | None) -> tuple[str, ...]:
    if not values:
        return ()
    seen: set[str] = set()
    out: list[str] = []
    for v in values:
        n = normalize_text(v)
        if n and n not in seen:
            seen.add(n)
            out.append(n)
    return tuple(out)


def _name_matches(a: str, b: str) -> bool:
    if not a or not b:
        return False
    if a == b:
        return True
    shorter = min(a, b, key=len)
    return len(shorter) >= 3 and (a in b or b in a)


def _platform_ok(card_platform: str, current: str) -> bool:
    cp = normalize_text(card_platform)
    if not cp or cp in {"any", "*"}:
        return True
    return bool(current) and cp == current


def _is_excluded(card: ExperienceCard, exclude_apps: Iterable[str] | None) -> bool:
    ex = _norm_hints(exclude_apps)
    if not ex:
        return False
    names = [normalize_text(n) for n in (*card.scope.apps, *card.scope.bundle_ids, *card.scope.domains) if n]
    for name in names:
        for blocked in ex:
            if _name_matches(name, blocked):
                return True
    return False


def _scope_match(card: ExperienceCard, query: ExperienceQuery) -> tuple[bool, float, list[str]]:
    """Return (allowed, scope_match, matched_by). Generic card → 0.5; app/domain hint → 1.0; frontmost only → 0.7."""
    apps = [normalize_text(a) for a in (*card.scope.apps, *card.scope.bundle_ids) if a and normalize_text(a)]
    domains = [normalize_text(d) for d in card.scope.domains if d and normalize_text(d)]
    if not apps and not domains:
        return True, 0.5, []

    matched_by: list[str] = []
    strong = False
    for hint in query.app_hints:
        hit = next((a for a in apps if _name_matches(a, hint)), None)
        if hit is not None:
            strong = True
            entry = f"app:{hint}"
            if entry not in matched_by:
                matched_by.append(entry)
    for hint in query.domain_hints:
        hit = next((d for d in domains if _name_matches(d, hint)), None)
        if hit is not None:
            strong = True
            entry = f"domain:{hint}"
            if entry not in matched_by:
                matched_by.append(entry)
    if strong:
        return True, 1.0, matched_by

    front = normalize_text(query.frontmost_app)
    if front and any(_name_matches(a, front) for a in apps):
        return True, 0.7, matched_by + [f"app:{front}"]
    return False, 0.0, []


def _recency(card: ExperienceCard, now: datetime) -> float:
    ts = _parse_ts(card.stats.last_used) or _parse_ts(card.updated_at) or _parse_ts(card.stats.last_seen)
    if ts is None:
        return DEFAULT_RECENCY
    days = max(0.0, (now - ts).total_seconds() / 86400.0)
    return math.exp(-days / 30.0)


def _within_ttl(card: ExperienceCard, now: datetime, ttl_days: int) -> bool:
    if ttl_days <= 0:
        return True
    stamps = [
        ts
        for ts in (_parse_ts(card.updated_at), _parse_ts(card.stats.last_used), _parse_ts(card.stats.last_seen))
        if ts is not None
    ]
    if not stamps:
        return True
    return (now - max(stamps)) <= timedelta(days=ttl_days)


def _text_similarity(
    card_doc: _CardDoc,
    query: ExperienceQuery,
    query_trigrams: frozenset[str],
    compact_goal: str,
    bm25_norm: float,
    expansion_trigrams: tuple[frozenset[str], ...],
) -> tuple[float, list[str], bool]:
    """Compute ``text_sim`` (0..1), ``matched_by`` and whether an exact alias matched."""
    card = card_doc.card
    q = query.normalized_goal
    matched: list[str] = []

    alias_exact: str | None = None
    for raw_alias, norm_alias in zip(card.aliases, card_doc.aliases_norm):
        if raw_alias and raw_alias.strip() and norm_alias and norm_alias == q:
            alias_exact = raw_alias.strip()
            break
    goal_hit = _goal_matches(q, compact_goal, card_doc)
    if goal_hit:
        matched.append("goal")

    overlap = [t for t in query.tokens if t in card_doc.token_set]
    for tok in overlap[:2]:
        matched.append(f"keyword:{tok}")

    if alias_exact is not None:
        return ALIAS_MATCH_FLOOR, [f"alias:{alias_exact}", *matched], True

    sims: list[float] = [
        bm25_norm,
        _jaccard_sets(query_trigrams, card_doc.trigrams),
        _jaccard_sets(query_trigrams, card_doc.goal_core_trigrams),
    ]
    for raw_alias, norm_alias, alias_tri in zip(card.aliases, card_doc.aliases_norm, card_doc.alias_trigrams):
        sims.append(_jaccard_sets(query_trigrams, alias_tri))
        if norm_alias and len(norm_alias) >= 2 and (norm_alias in q or q in norm_alias):
            matched.append(f"alias:{raw_alias.strip()}")
            sims.append(0.85)
    for exp_tri in expansion_trigrams:
        # Expansion is a weaker signal than an explicit alias match: cap it so
        # other cards sharing the expanded goal never outrank the alias card.
        sims.append(min(ALIAS_EXPANSION_CAP, _jaccard_sets(exp_tri, card_doc.goal_core_trigrams)))
        sims.append(min(ALIAS_EXPANSION_CAP, _jaccard_sets(exp_tri, card_doc.trigrams)))

    text_sim = max(sims) if sims else 0.0
    if goal_hit:
        text_sim = max(text_sim, GOAL_MATCH_FLOOR)
    return min(1.0, text_sim), matched, False


def _dedupe_by_goal_kind(hits: list[ExperienceHit]) -> list[ExperienceHit]:
    """Spec §6.2 rule 7: per goal keep at most 1 success + 1 failure + 1 alias/env + 1 preference."""
    seen: set[tuple[str, str]] = set()
    out: list[ExperienceHit] = []
    for hit in hits:
        bucket = _KIND_BUCKETS.get(hit.card.kind, hit.card.kind)
        key = (normalize_text(hit.card.goal_pattern), bucket)
        if key in seen:
            continue
        seen.add(key)
        out.append(hit)
    return out


# ---------------------------------------------------------------------------
# Store
# ---------------------------------------------------------------------------


def _snapshot_items(raw: Any) -> list[Any]:
    if isinstance(raw, dict) and isinstance(raw.get("items"), list):
        return raw["items"]
    if isinstance(raw, list):
        return raw
    raise ValueError("experience snapshot must be an object with an 'items' list")


def _load_cards_from_file(path: Path) -> list[ExperienceCard] | None:
    """Parse a snapshot file; returns ``None`` when unreadable / malformed."""
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        items = _snapshot_items(raw)
    except (OSError, ValueError):
        return None
    cards: list[ExperienceCard] = []
    for item in items:
        try:
            cards.append(ExperienceCard.model_validate(item))
        except (ValidationError, TypeError, ValueError):
            logger.warning("Skipping invalid experience card in %s", path)
    return cards


def experience_store_path(runs_dir: str | Path, memory_id: str = "desktop", config: ExperienceConfig | None = None) -> Path:
    cfg = config or ExperienceConfig()
    return Path(runs_dir).expanduser() / memory_id / cfg.dir / "experiences.json"


# ---------------------------------------------------------------------------
# Persistence primitives (lock / atomic write / exceptions)
# ---------------------------------------------------------------------------

_PROCESS_LOCK_GUARD = threading.Lock()


class ExperienceStoreError(RuntimeError):
    """Persistence failure while reading or writing the experience snapshot."""


class ExperienceStoreLocked(ExperienceStoreError):
    """Another process already holds the experience snapshot file lock."""

    def __init__(self, lock_path: str | Path, *, pid: int | None = None, waited_s: float = 0.0) -> None:
        self.lock_path = str(lock_path)
        self.pid = pid
        self.waited_s = float(waited_s)
        holder = f"，当前由 pid {pid} 持有" if pid else ""
        super().__init__(
            f"经验库文件锁被占用（{self.lock_path}{holder}），等待 {self.waited_s:.1f}s 后超时"
        )


def _read_lock_pid(fd: int) -> int | None:
    if fcntl is None:  # Windows msvcrt byte locks may deny reading the locked region.
        return None
    try:
        os.lseek(fd, 0, os.SEEK_SET)
        raw = os.read(fd, 64).decode("ascii", errors="ignore").strip()
        return int(raw.split()[0]) if raw else None
    except (OSError, ValueError):
        return None


def _write_lock_pid(fd: int) -> None:
    try:
        os.lseek(fd, 0, os.SEEK_SET)
        os.ftruncate(fd, 0)
        os.write(fd, str(os.getpid()).encode("ascii"))
    except OSError:
        pass


def _try_lock_fd(fd: int) -> None:
    if fcntl is not None:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return
    if msvcrt is not None:  # pragma: no cover - Windows
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        return
    raise BlockingIOError("no OS file lock available")


def _unlock_fd(fd: int) -> None:
    if fcntl is not None:
        fcntl.flock(fd, fcntl.LOCK_UN)
    elif msvcrt is not None:  # pragma: no cover - Windows
        try:
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        except OSError:
            pass


@contextmanager
def _store_file_lock(target: Path, *, timeout_s: float = 10.0) -> Iterator[None]:
    """Serialize snapshot writes across processes using a sibling `.lock` file."""
    lock_path = target.with_name(target.name + ".lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    timeout = max(0.0, float(timeout_s))
    if fcntl is None and msvcrt is None:  # pragma: no cover - exotic platform
        if not _PROCESS_LOCK_GUARD.acquire(timeout=timeout):
            raise ExperienceStoreLocked(lock_path, waited_s=timeout)
        try:
            yield
        finally:
            _PROCESS_LOCK_GUARD.release()
        return
    deadline = time.monotonic() + timeout
    fd = os.open(str(lock_path), os.O_RDWR | os.O_CREAT, 0o644)
    locked = False
    try:
        while True:
            try:
                _try_lock_fd(fd)
                locked = True
                break
            except OSError as exc:
                busy = isinstance(exc, BlockingIOError) or getattr(exc, "errno", None) in (
                    errno.EACCES,
                    errno.EAGAIN,
                    errno.EDEADLK,
                )
                if not busy:
                    raise ExperienceStoreError(f"无法锁定经验库文件 {lock_path}：{exc}") from exc
                if time.monotonic() >= deadline:
                    raise ExperienceStoreLocked(
                        lock_path, pid=_read_lock_pid(fd), waited_s=timeout
                    ) from None
                time.sleep(0.05)
        _write_lock_pid(fd)
        yield
    finally:
        if locked:
            try:
                _unlock_fd(fd)
            except OSError:
                pass
        try:
            os.close(fd)
        except OSError:
            pass


@contextmanager
def locked_experience_store(
    path: str | Path,
    *,
    config: ExperienceConfig | None = None,
    lock_timeout_s: float = 10.0,
) -> Iterator["ExperienceStore"]:
    """Acquire the store lock and load the freshest snapshot under it (for writes)."""
    target = Path(path).expanduser()
    with _store_file_lock(target, timeout_s=lock_timeout_s):
        store = ExperienceStore.from_file(target, config=config)
        store.path = target
        store._lock_held = True
        try:
            yield store
        finally:
            store._lock_held = False


class ExperienceStore:
    """In-memory experience card collection with snapshot loading and zero-LLM retrieval."""

    def __init__(
        self,
        cards: Iterable[ExperienceCard] = (),
        *,
        config: ExperienceConfig | None = None,
        path: str | Path | None = None,
    ) -> None:
        self.config = config or ExperienceConfig()
        self._cards: list[ExperienceCard] = list(cards)
        self._docs: list[_CardDoc] = [_build_card_doc(c) for c in self._cards]
        self.path: Path | None = Path(path).expanduser() if path is not None else None
        self._lock_held: bool = False

    # -- construction -----------------------------------------------------

    @classmethod
    def from_cards(
        cls,
        cards: Iterable[ExperienceCard],
        *,
        config: ExperienceConfig | None = None,
    ) -> "ExperienceStore":
        return cls(cards, config=config)

    @classmethod
    def from_file(
        cls,
        path: str | Path,
        *,
        config: ExperienceConfig | None = None,
        quarantine_corrupt: bool = True,
    ) -> "ExperienceStore":
        """Load a snapshot; corrupt primaries fall back to ``.bak``.

        ``quarantine_corrupt`` controls whether an unreadable primary (with no usable
        ``.bak``) is renamed to ``.corrupt``. Read-only callers (list / dry-run / API GET)
        pass ``False`` so they never mutate disk.
        """
        p = Path(path).expanduser()
        if not p.exists():
            return cls((), config=config, path=p)
        cards = _load_cards_from_file(p)
        if cards is not None:
            return cls(cards, config=config, path=p)
        # Primary unreadable → try the .bak snapshot (spec §5.5).
        bak = p.with_name(p.name + ".bak")
        if bak.exists():
            bak_cards = _load_cards_from_file(bak)
            if bak_cards is not None:
                logger.warning("Experience snapshot %s is corrupt; loaded %s instead", p, bak)
                return cls(bak_cards, config=config, path=p)
        if not quarantine_corrupt:
            logger.warning(
                "Experience snapshot %s is corrupt and has no usable .bak; leaving it untouched (read-only load)",
                p,
            )
            return cls((), config=config, path=p)
        # Both unreadable → quarantine the bad primary and start empty.
        try:
            corrupt = p.with_name(p.name + ".corrupt")
            p.replace(corrupt)
            logger.warning("Experience snapshot %s is corrupt; renamed to %s and starting with an empty store", p, corrupt)
        except OSError:  # pragma: no cover - best effort
            logger.warning("Experience snapshot %s is corrupt and could not be renamed", p)
        return cls((), config=config, path=p)

    @classmethod
    def for_memory(
        cls,
        runs_dir: str | Path,
        memory_id: str = "desktop",
        *,
        config: ExperienceConfig | None = None,
    ) -> "ExperienceStore":
        return cls.from_file(experience_store_path(runs_dir, memory_id, config), config=config)

    @property
    def cards(self) -> list[ExperienceCard]:
        return list(self._cards)

    def record_feedback(
        self,
        card_id: str,
        *,
        outcome: str,
        failure_code: str | None = None,
        step: int | None = None,
        now: datetime | None = None,
    ) -> tuple[ExperienceCard, FeedbackResult]:
        """Apply task feedback to one card (spec §5.4 / §8, E10).

        * ``outcome="success"`` → ``success_after_hint += 1`` and confidence rises by
          :data:`FEEDBACK_SUCCESS_DELTA` (clamped to 0.05–0.92);
        * ``outcome="wrong"`` → manual correction (§8): ``contradictions += 1``, confidence
          drops by :data:`FEEDBACK_CONTRADICTION_DELTA`, retired at
          :data:`RETIRED_CONTRADICTIONS` contradictions;
        * ``outcome="failed"`` + the same failure code (and a matching step when the card
          defines one) on a ``failure_lesson`` → ``contradictions += 1``, confidence drops
          by :data:`FEEDBACK_CONTRADICTION_DELTA`, and the card is retired once
          :data:`RETIRED_CONTRADICTIONS` contradictions accumulated;
        * any other failure → unrelated: only ``last_used`` is refreshed.

        Confidence is adjusted **relative to the current value** (the §5.4 coefficients)
        so a contradicted card can still reach the two-strike retirement instead of
        dropping below the injection threshold after the first contradiction.
        """
        from .experience_maintenance import MaintenanceError  # local import avoids a cycle

        card = self.get(card_id)
        if card is None:
            raise MaintenanceError(
                "NOT_FOUND",
                f"未找到经验卡片 {card_id}",
                path=self._store_path_str(),
                field="id",
                hint="运行 `skydive-agent experience list` 或 GET /v1/experiences 查看可用 id",
            )
        now_dt = now or datetime.now()
        stamp = now_dt.strftime("%Y-%m-%d %H:%M:%S")
        updated = card.model_copy(deep=True)
        updated.stats.last_used = stamp
        updated.updated_at = stamp

        outcome_norm = (outcome or "").strip().lower()
        delta: float | None = None
        if outcome_norm == "success":
            updated.stats.success_after_hint = int(updated.stats.success_after_hint) + 1
            before = float(updated.stats.confidence)
            updated.stats.confidence = max(
                0.05, min(0.92, round(before + FEEDBACK_SUCCESS_DELTA, 4))
            )
            delta = round(updated.stats.confidence - before, 4)
            action, reason = "success", "task_succeeded"
        elif outcome_norm == "wrong":
            # Manual correction (§8 "人工纠正"): the operator says the card is wrong.
            updated.stats.contradictions = int(updated.stats.contradictions) + 1
            updated.stats.success_streak = 0
            before = float(updated.stats.confidence)
            updated.stats.confidence = max(
                0.05, min(0.92, round(before - FEEDBACK_CONTRADICTION_DELTA, 4))
            )
            delta = round(updated.stats.confidence - before, 4)
            if updated.stats.contradictions >= RETIRED_CONTRADICTIONS:
                updated.status = "retired"
                action, reason = "retired", "manual_wrong"
            else:
                action, reason = "contradiction", "manual_wrong"
        elif outcome_norm == "failed":
            same_code = bool(failure_code) and (updated.outcome.failure_code or "") == failure_code
            same_step = (
                updated.outcome.step is None
                or step is None
                or updated.outcome.step == step
            )
            if updated.kind == "failure_lesson" and same_code and same_step:
                updated.stats.contradictions = int(updated.stats.contradictions) + 1
                updated.stats.success_streak = 0
                before = float(updated.stats.confidence)
                updated.stats.confidence = max(
                    0.05, min(0.92, round(before - FEEDBACK_CONTRADICTION_DELTA, 4))
                )
                delta = round(updated.stats.confidence - before, 4)
                if updated.stats.contradictions >= RETIRED_CONTRADICTIONS:
                    updated.status = "retired"
                    action, reason = "retired", "same_failure_code"
                else:
                    action, reason = "contradiction", "same_failure_code"
            else:
                action, reason = "unrelated", "different_failure"
        else:
            action, reason = "unrelated", "no_match"

        self.replace_card(updated)
        return updated, FeedbackResult(
            card=updated, action=action, delta_confidence=delta, reason=reason
        )

    # -- persistence ------------------------------------------------------

    def _reindex(self) -> None:
        self._docs = [_build_card_doc(c) for c in self._cards]

    def _store_path_str(self) -> str | None:
        return str(self.path) if self.path is not None else None

    def get(self, card_id: str) -> ExperienceCard | None:
        for card in self._cards:
            if card.id == card_id:
                return card
        return None

    def replace_card(self, card: ExperienceCard) -> ExperienceCard:
        for idx, existing in enumerate(self._cards):
            if existing.id == card.id:
                self._cards[idx] = card
                self._reindex()
                return card
        raise KeyError(card.id)

    def remove_card(self, card_id: str) -> ExperienceCard | None:
        for idx, existing in enumerate(self._cards):
            if existing.id == card_id:
                removed = self._cards.pop(idx)
                self._reindex()
                return removed
        return None

    def replace_cards(self, cards: Iterable[ExperienceCard]) -> None:
        """Replace the whole card set (used to refresh an in-memory store after a locked write)."""
        self._cards = list(cards)
        self._reindex()

    @staticmethod
    def merge_key(card: ExperienceCard) -> tuple[str, tuple[str, ...], tuple[str, ...], str, str]:
        """Match key for merge/dedupe (spec §5.3): goal + scope + platform + kind."""
        return (
            normalize_text(card.goal_pattern),
            tuple(sorted(normalize_text(a) for a in card.scope.apps if a)),
            tuple(sorted(normalize_text(d) for d in card.scope.domains if d)),
            normalize_text(card.scope.platform),
            card.kind,
        )

    @staticmethod
    def step_signature(card: ExperienceCard) -> tuple[str, ...]:
        """Step summaries of a card (used to compare two cards' steps, spec §5.3)."""
        parts = [p.strip() for p in card.playbook if p and p.strip()]
        if card.failure_lesson and card.failure_lesson.strip():
            parts.append(card.failure_lesson.strip())
        return tuple(parts)

    @classmethod
    def step_similarity(cls, a: ExperienceCard, b: ExperienceCard) -> float:
        """Jaccard over step summaries (1.0 = same steps, 0 = nothing in common)."""
        sa = set(cls.step_signature(a))
        sb = set(cls.step_signature(b))
        if not sa or not sb:
            return 0.0
        return len(sa & sb) / len(sa | sb)

    def upsert_card(
        self,
        card: ExperienceCard,
        *,
        now: datetime | None = None,
        merge_threshold: float = 0.6,
    ) -> tuple[ExperienceCard, str]:
        """Merge or insert a card (spec §5.3 "合并去重").

        * same match key + similar step summaries (Jaccard over step summaries ≥
          ``merge_threshold``) → merge into the existing card (``seen += 1``, evidence
          refreshed, confidence recomputed);
        * same match key but different steps → keep both cards side by side (the contradiction
          counter is owned by the feedback write-back, see §5.4);
        * otherwise → the card is inserted as-is.

        Returns ``(card, action)`` with ``action`` in ``{"created", "merged"}``.
        """
        now_dt = now or datetime.now()
        stamp = now_dt.strftime("%Y-%m-%d %H:%M:%S")
        key = self.merge_key(card)
        existing = next((c for c in self._cards if self.merge_key(c) == key), None)
        if existing is None:
            self._cards.append(card)
            self._reindex()
            return card, "created"

        similarity = self.step_similarity(existing, card)
        if similarity >= merge_threshold:
            merged = existing.model_copy(deep=True)
            merged.stats.seen = int(existing.stats.seen) + 1
            merged.stats.last_seen = stamp
            merged.stats.last_used = stamp
            merged.updated_at = stamp
            if card.playbook and len(" | ".join(card.playbook)) > len(" | ".join(merged.playbook)):
                merged.playbook = list(card.playbook)
            if card.failure_lesson and len(card.failure_lesson) > len(merged.failure_lesson):
                merged.failure_lesson = card.failure_lesson
            evidence = merged.evidence
            if card.evidence.events_idx:
                evidence.events_idx = [*evidence.events_idx, *card.evidence.events_idx][-3:]
            if card.evidence.frames:
                evidence.frames = [*evidence.frames, *card.evidence.frames][-3:]
            merged.stats.confidence = recompute_confidence(
                seen=merged.stats.seen,
                success_after_hint=merged.stats.success_after_hint,
                contradictions=merged.stats.contradictions,
                last_used=merged.stats.last_used,
                now=now_dt,
            )
            self.replace_card(merged)
            return merged, "merged"

        # Different steps for the same goal: keep both cards side by side.
        # The contradiction counter is owned by the feedback write-back (§5.4 / E10), which is
        # the only place that can observe "the same failure happened again" — counting it here
        # too would double-count a single failing run and retire cards after one failure.
        self._cards.append(card)
        self._reindex()
        return card, "created"

    def snapshot_dict(self, *, now: datetime | None = None) -> dict[str, Any]:
        """Build the ``routine.experience.store/v1`` snapshot (newest ``updated_at`` first)."""
        now_dt = now or datetime.now()

        def _sort_key(card: ExperienceCard) -> datetime:
            return _parse_ts(card.updated_at) or _parse_ts(card.created_at) or datetime.min

        ordered = sorted(self._cards, key=_sort_key, reverse=True)
        return {
            "schema": STORE_SCHEMA,
            "updated_at": now_dt.strftime("%Y-%m-%d %H:%M:%S"),
            "items": [card.model_dump(by_alias=True, mode="json") for card in ordered],
        }

    def save(
        self,
        path: str | Path | None = None,
        *,
        audit: Iterable[dict[str, Any]] | None = None,
        lock_timeout_s: float = 10.0,
    ) -> Path:
        """Atomically persist the snapshot (rotate ``.bak`` + append JSONL audit)."""
        target = Path(path).expanduser() if path is not None else self.path
        if target is None:
            raise ExperienceStoreError(
                "经验库尚未绑定存储路径：请传入 path 或使用 ExperienceStore.from_file(...)"
            )
        target = Path(target).expanduser()
        audit_entries = list(audit) if audit else []
        if self._lock_held and self.path is not None and target.resolve() == self.path.resolve():
            self._write_locked(target, audit=audit_entries)
            return target
        with _store_file_lock(target, timeout_s=lock_timeout_s):
            self._write_locked(target, audit=audit_entries)
        return target

    def _write_locked(self, target: Path, *, audit: list[dict[str, Any]] | None = None) -> None:
        tmp = target.with_name(f".{target.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            payload = json.dumps(self.snapshot_dict(), ensure_ascii=False, indent=2) + "\n"
            if target.exists():
                # Only rotate a readable snapshot into .bak: never overwrite a good backup
                # with a corrupt primary (e.g. when cards were just recovered from .bak).
                if _load_cards_from_file(target) is not None:
                    shutil.copy2(target, target.with_name(target.name + ".bak"))
                else:
                    logger.warning(
                        "Skipping .bak rotation for %s because the current primary snapshot is unreadable",
                        target,
                    )
            tmp.write_text(payload, encoding="utf-8")
            last_exc: Exception | None = None
            for attempt in range(60):
                try:
                    os.replace(tmp, target)
                    break
                except PermissionError as exc:  # Windows: a concurrent reader may hold the target briefly
                    last_exc = exc
                    time.sleep(0.005 + min(0.05, attempt * 0.001))
            else:
                if last_exc is not None:
                    raise last_exc
        except OSError as exc:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
            raise ExperienceStoreError(f"写入经验库快照失败（{target}）：{exc}") from exc
        if audit:
            audit_path = target.parent / "experience_events.jsonl"
            try:
                with audit_path.open("a", encoding="utf-8") as fh:
                    for entry in audit:
                        fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
            except OSError as exc:  # pragma: no cover - best effort audit
                logger.warning("Failed to append experience audit to %s: %s", audit_path, exc)

    # -- query building ---------------------------------------------------

    def build_query(
        self,
        query: str,
        *,
        app_hints: Iterable[str] | None = None,
        domain_hints: Iterable[str] | None = None,
        frontmost_app: str | None = None,
        platform: str | None = None,
        target: str | None = None,
    ) -> ExperienceQuery:
        normalized_goal = normalize_text(query)
        expansions: list[str] = []
        if normalized_goal:
            for doc in self._docs:
                card = doc.card
                if card.kind != "asr_alias" or card.status != "active":
                    continue
                if any(
                    norm_alias
                    and len(norm_alias) >= 2
                    and (
                        norm_alias == normalized_goal
                        or norm_alias in normalized_goal
                        or normalized_goal in norm_alias
                    )
                    for norm_alias in doc.aliases_norm
                ):
                    core = doc.goal_core_compact
                    if core and core not in expansions:
                        expansions.append(core)
        derived_apps, derived_domains = _derive_scope_hints(query, target)
        # The scope platform follows the active target when one is given (upstream runs one
        # target at a time); an explicit `platform` still wins, otherwise the host platform.
        effective_platform = (
            normalize_text(platform)
            if platform
            else (resolve_scope_target(target) or default_platform())
        )
        return ExperienceQuery(
            raw=query,
            normalized_goal=normalized_goal,
            tokens=tuple(tokenize(normalized_goal)),
            alias_expansions=tuple(expansions),
            app_hints=_norm_hints([*derived_apps, *(app_hints or ())]),
            domain_hints=_norm_hints([*derived_domains, *(domain_hints or ())]),
            frontmost_app=normalize_text(frontmost_app) if frontmost_app else "",
            platform=effective_platform,
        )

    # -- retrieval --------------------------------------------------------

    def retrieve(
        self,
        query: str | ExperienceQuery,
        *,
        app_hints: Iterable[str] | None = None,
        domain_hints: Iterable[str] | None = None,
        frontmost_app: str | None = None,
        platform: str | None = None,
        now: datetime | None = None,
        min_score: float = MIN_SCORE,
        statuses: Iterable[str] | None = None,
        min_confidence: float | None = None,
        target: str | None = None,
    ) -> list[ExperienceHit]:
        """Rank cards for ``query``; returns hits sorted by score desc (zero LLM).

        ``statuses`` defaults to ``{"active"}`` (spec §6.2). ``min_confidence`` defaults
        to ``self.config.min_confidence``; callers can pass an explicit floor to widen or
        tighten filtering for search/explain use cases. ``target`` selects the per-platform
        app vocabulary used for the scope hints (upstream v0.2.1 keeps one table per target).
        """
        cfg = self.config
        if isinstance(statuses, str):
            allowed_statuses = {statuses}
        elif statuses is not None:
            allowed_statuses = set(statuses)
        else:
            allowed_statuses = {"active"}
        confidence_floor = float(cfg.min_confidence if min_confidence is None else min_confidence)
        if isinstance(query, ExperienceQuery):
            q = query
        else:
            q = self.build_query(
                query,
                app_hints=app_hints,
                domain_hints=domain_hints,
                frontmost_app=frontmost_app,
                platform=platform,
                target=target,
            )
        if not q.normalized_goal:
            return []
        now_dt = now or datetime.now()

        pool: list[tuple[_CardDoc, float, list[str]]] = []
        for doc in self._docs:
            card = doc.card
            if card.status not in allowed_statuses:
                continue
            if not _platform_ok(card.scope.platform, q.platform):
                continue
            if _is_excluded(card, cfg.exclude_apps):
                continue
            scope_ok, scope_match, scope_matched = _scope_match(card, q)
            if not scope_ok:
                continue
            if float(card.stats.confidence) < confidence_floor:
                continue
            if not _within_ttl(card, now_dt, cfg.ttl_days):
                continue
            pool.append((doc, scope_match, scope_matched))
        if not pool:
            return []

        query_trigrams = frozenset(_ngrams(q.normalized_goal))
        compact_goal = _compact(q.normalized_goal)
        expansion_trigrams = tuple(frozenset(_ngrams(exp)) for exp in q.alias_expansions if exp)
        doc_tokens = [doc.tokens for doc, _, _ in pool]
        bm25_raw = _bm25_norm_scores(list(q.tokens), doc_tokens)

        hits: list[ExperienceHit] = []
        for (doc, scope_match, scope_matched), raw_bm25 in zip(pool, bm25_raw):
            card = doc.card
            bm25_norm = raw_bm25 / (raw_bm25 + BM25_SATURATION) if raw_bm25 > 0 else 0.0
            text_sim, matched_by, alias_exact = _text_similarity(
                doc, q, query_trigrams, compact_goal, bm25_norm, expansion_trigrams
            )
            if text_sim <= 0.0:
                continue
            alias_boost = 0.10 if alias_exact else 0.0
            confidence = float(card.stats.confidence)
            recency = _recency(card, now_dt)
            score = min(
                1.0,
                0.45 * text_sim
                + 0.20 * scope_match
                + 0.25 * confidence
                + 0.10 * recency
                + 0.10 * alias_boost,
            )
            if score < min_score:
                continue
            breakdown = {
                "text_sim": text_sim,
                "scope_match": scope_match,
                "confidence": confidence,
                "recency": recency,
                "alias_boost": alias_boost,
            }
            hits.append(
                ExperienceHit(
                    experience_id=card.id,
                    score=score,
                    breakdown=breakdown,
                    matched_by=[*matched_by, *scope_matched],
                    card=card,
                )
            )

        hits.sort(key=lambda h: (-h.score, -float(h.card.stats.confidence), h.experience_id))
        return _dedupe_by_goal_kind(hits)
