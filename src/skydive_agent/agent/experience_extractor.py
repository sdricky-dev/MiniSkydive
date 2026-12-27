"""Rule-based experience extractor (spec v0.2 §5.2 / §5.3).

Turns one finished task segment into an experience card without calling any model:

* **admission filter** (§5.2): needs at least one real action (GUI verbs or bash),
  skips cancelled tasks, partial-speech / proactive-watch segments, excluded apps
  and secret slots;
* **rule extraction** (§5.3): normalizes the goal into a ``goal_pattern``, summarizes
  the executed steps (verb + anchor text, never raw pixel coordinates), derives the
  scope (apps / domains / platform) and fills the evidence references;
* **persistence**: merges into the snapshot via :meth:`ExperienceStore.upsert_card`
  (same goal + same steps → merge; same goal + different steps → keep both and count a
  contradiction), then writes the snapshot atomically with ``.bak`` rotation and an
  ``experience_events.jsonl`` audit entry.

The LLM refinement stage (`extract = "hybrid" | "llm"`) is not implemented yet: this
module always produces ``source = "rule"`` cards.
"""
from __future__ import annotations

import re
import unicodedata
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Iterable, Sequence

from ..config import ExperienceConfig
from ..context.experience_store import (
    ExperienceCard,
    ExperienceEvidence,
    ExperienceOutcome,
    ExperienceScope,
    ExperienceStats,
    ExperienceStore,
    locked_experience_store,
    normalize_text,
    redact_card,
)
from ..types import ActionResult

# §5.2: verbs that count as a real action (overlay drawing / talking is noise).
REAL_ACTION_VERBS: frozenset[str] = frozenset(
    {
        "open_app",
        "open_url",
        "click",
        "double_click",
        "right_click",
        "drag",
        "scroll",
        "type",
        "press",
        "hotkey",
        "stroke",
        "mouse_down",
        "mouse_up",
        "circle",
        "ellipse",
        "bash",
    }
)
#: Verbs that never count towards admission (noise segments).
NOISE_VERBS: frozenset[str] = frozenset(
    {"say", "reply", "answer", "popup", "speak", "done", "noop", "wait", "clear", "pen", "marker", "label", "caption", "escalate", "plan"}
)

_URL_RE = re.compile(r"(?:https?://|www\.)\S+", re.IGNORECASE)
_QUOTED_RE = re.compile(r"[“”\"'‘]([^“”\"'‘’]{1,60})[“”\"'‘’]")
_FILENAME_RE = re.compile(
    r"\b[\w\-.]+\.(?:pdf|docx?|xlsx?|pptx?|txt|csv|md|json|ya?ml|png|jpe?g|gif|zip|heic|mp4|mov)\b",
    re.IGNORECASE,
)
_NUMBER_RE = re.compile(r"(?<![\w.])(\d+(?:\.\d+)?)(?![\w.])")
_PUNCT_RE = re.compile(r"[^\w㐀-鿿{}]+", re.UNICODE)
_COORD_RE = re.compile(r"(?:X|Y|x|y)\s*=\s*\d+|\b\d{2,5}\s*,\s*\d{2,5}\b|\(\s*\d{2,5}\s*,\s*\d{2,5}\s*\)")
_WS_RE = re.compile(r"\s+")

#: Anchors the planner mentions, e.g. "click 收起 at X=1055, Y=627".
_PLAN_TARGET_RE = re.compile(
    r"(?:^|[\s;；,，、])"
    r"(?P<verb>click|double_click|right_click|点击|双击|右键|type|输入|open_app|打开应用|open_url|打开链接|press|按键|scroll|滚动|wait|等待)"
    r"\s*(?P<target>[^\n;；,，、()]{0,40}?)"
    r"(?=\s+at\b|\s*\(|\s*X=|\s*$|\s+等待|\s+后|\s+再)",
    re.IGNORECASE,
)


def _collapse(text: str) -> str:
    return _WS_RE.sub(" ", text or "").strip()


def normalize_goal_pattern(text: str) -> str:
    """Normalize a user goal into a reusable ``goal_pattern`` (spec §5.3).

    Numbers, quoted keywords, URLs and file names become ``{n}`` / ``{keyword}`` /
    ``{url}`` / ``{file}`` so that the same intent matches across runs.
    """
    s = unicodedata.normalize("NFKC", text or "").strip()
    s = _URL_RE.sub("{url}", s)
    s = _QUOTED_RE.sub("{keyword}", s)
    s = _FILENAME_RE.sub("{file}", s)
    s = _NUMBER_RE.sub("{n}", s)
    s = _PUNCT_RE.sub(" ", s)
    return _collapse(s)


def _strip_coordinates(text: str) -> str:
    """Remove pixel coordinates / trailing position hints from a human sentence."""
    cleaned = _COORD_RE.sub(" ", text or "")
    cleaned = re.sub(r"\b(?:at|坐标|位置)\s*$", " ", cleaned, flags=re.IGNORECASE)
    return _collapse(cleaned)


def _plan_anchors(plan: str) -> list[tuple[str, str]]:
    """Extract ``(verb, anchor)`` pairs from the planner's next-action plan."""
    out: list[tuple[str, str]] = []
    for match in _PLAN_TARGET_RE.finditer(plan or ""):
        verb = match.group("verb").strip().lower()
        target = _strip_coordinates(match.group("target")).strip(" 的:：-—")
        if not target:
            continue
        out.append((verb, target))
    return out


def _verb_aliases(verb: str) -> tuple[str, ...]:
    return {
        "click": ("click", "点击"),
        "double_click": ("double_click", "双击"),
        "right_click": ("right_click", "右键"),
        "type": ("type", "输入"),
        "open_app": ("open_app", "打开应用"),
        "open_url": ("open_url", "打开链接"),
        "press": ("press", "按键"),
        "scroll": ("scroll", "滚动"),
    }.get(verb, (verb,))


def _describe(verb: str, args: dict[str, Any], anchor: str | None) -> str:
    """Build one step summary: verb + human target (never raw pixels)."""
    verb = verb.lower()
    if verb in ("open_app", "open_url"):
        target = str(args.get("text") or args.get("url") or "").strip()
        if verb == "open_url" and target:
            host = target.split("://", 1)[-1].split("/", 1)[0]
            target = host or target
        label = "打开应用" if verb == "open_app" else "打开链接"
        return f"{label} {target}".strip() if target else label
    if verb in ("type", "press", "hotkey"):
        target = str(args.get("text") or args.get("key") or "").strip()
        if args.get("secret"):
            target = "***"
        label = {"type": "输入", "press": "按键", "hotkey": "快捷键"}[verb]
        return f"{label} {target}".strip() if target else label
    if verb in ("click", "double_click", "right_click"):
        label = {"click": "点击", "double_click": "双击", "right_click": "右键"}[verb]
        return f"{label} {anchor}".strip() if anchor else f"{label}界面元素"
    if verb == "scroll":
        target = str(args.get("text") or args.get("direction") or "").strip()
        return f"滚动 {target}".strip() if target else "滚动界面"
    if verb == "drag":
        return "拖拽界面元素"
    if verb in ("circle", "ellipse", "stroke"):
        return "绘制标记"
    if verb in ("mouse_down", "mouse_up"):
        return "按住界面元素"
    if verb == "bash":
        command = str(args.get("command") or args.get("text") or "").strip()
        command = _strip_coordinates(command)
        return f"执行命令 {command[:60]}".strip()
    return verb


def summarize_actions(actions: Sequence[ActionResult], plan: str = "") -> list[str]:
    """Summarize the executed steps (verb + anchor), dropping noise verbs and coordinates."""
    anchors = _plan_anchors(plan)
    summaries: list[str] = []
    anchor_cursor = 0
    for result in actions:
        verb = result.command.verb.lower()
        if verb in NOISE_VERBS:
            continue
        anchor: str | None = None
        if verb in ("click", "double_click", "right_click"):
            for idx in range(anchor_cursor, len(anchors)):
                cand_verb, cand_target = anchors[idx]
                if cand_verb in _verb_aliases(verb) or cand_verb in ("click", "点击"):
                    anchor = cand_target
                    anchor_cursor = idx + 1
                    break
        summary = _describe(verb, result.command.args, anchor)
        if summary:
            summaries.append(summary[:80])
    return summaries


def derive_failure_code(action: ActionResult) -> str:
    """Stable failure code for a failed action.

    The same failing action must produce the same code in later runs so that the
    feedback write-back can match a recorded ``failure_lesson`` (§5.4 / E10).
    Volatile details (coordinates, ids) are masked so the code stays comparable.
    """
    verb = action.command.verb.lower()
    error = _collapse((action.error or "").lower())
    error = re.sub(r"\d+", "#", error)[:60]
    base = f"ACTION_{verb.upper()}_FAILED"
    return f"{base}:{error}" if error else base


def _secret_values(actions: Iterable[ActionResult]) -> list[str]:
    """Literal values held in ``secret: true`` slots (spec §5.5 / §7.5, E9).

    Both the raw value and its normalized form are returned so the value is masked
    even inside a normalized ``goal_pattern`` (which lowercases and strips punctuation).
    """
    out: list[str] = []
    for result in actions:
        args = result.command.args or {}
        if not args.get("secret"):
            continue
        for key in ("text", "command", "value", "password", "key"):
            raw = args.get(key)
            if not isinstance(raw, str) or not raw.strip():
                continue
            for candidate in (raw.strip(), normalize_text(raw)):
                if len(candidate) >= 3 and candidate not in out:
                    out.append(candidate)
    return out


def _open_apps(actions: Iterable[ActionResult]) -> list[str]:
    apps: list[str] = []
    for result in actions:
        if result.command.verb.lower() != "open_app":
            continue
        target = str(result.command.args.get("text") or "").strip()
        if target and target not in apps:
            apps.append(target)
    return apps


def _open_domains(actions: Iterable[ActionResult]) -> list[str]:
    domains: list[str] = []
    for result in actions:
        if result.command.verb.lower() != "open_url":
            continue
        url = str(result.command.args.get("text") or result.command.args.get("url") or "").strip()
        if not url:
            continue
        host = url.split("://", 1)[-1].split("/", 1)[0]
        if host and host not in domains:
            domains.append(host)
    return domains


def _dedupe(values: Iterable[str]) -> list[str]:
    """Order-preserving de-duplication (case-insensitive)."""
    out: list[str] = []
    seen: set[str] = set()
    for value in values:
        cleaned = (value or "").strip()
        if not cleaned:
            continue
        key = cleaned.lower()
        if key in seen:
            continue
        seen.add(key)
        out.append(cleaned)
    return out


def _is_excluded(app: str, excluded: Iterable[str]) -> bool:
    target = normalize_text(app)
    if not target:
        return False
    for blocked in excluded:
        name = normalize_text(blocked)
        if not name:
            continue
        if name == target or (min(len(name), len(target)) >= 3 and (name in target or target in name)):
            return True
    return False


@dataclass
class RunSegment:
    """One finished task segment handed to the extractor (zero LLM)."""

    goal: str
    source: str = "text"
    actions: list[ActionResult] = field(default_factory=list)
    task_completed: bool = False
    final_status: str = "completed"
    plan: str = ""
    platform: str = ""
    app_hints: tuple[str, ...] = ()
    domain_hints: tuple[str, ...] = ()
    events_idx: tuple[int, int] = (0, 0)
    frames: tuple[str, ...] = ()
    failure_code: str | None = None
    failure_step: int | None = None
    trace_ref: str = ""
    divergence_id: str | None = None


@dataclass
class ExtractionResult:
    """Outcome of one extraction attempt."""

    status: str  # recorded | merged | skipped
    card_id: str | None = None
    kind: str | None = None
    reason: str = ""
    confidence: float = 0.0
    seen: int = 0
    delta_confidence: float | None = None

    @property
    def recorded(self) -> bool:
        return self.status in ("recorded", "merged")


class ExperienceExtractor:
    """Rule-based extractor writing into an :class:`ExperienceStore`."""

    def __init__(self, store: ExperienceStore, config: ExperienceConfig | None = None) -> None:
        self.store = store
        self.config = config or store.config

    # -- rules -------------------------------------------------------------

    def _admission(self, segment: RunSegment) -> str:
        """Return an empty string when the segment may be recorded, else the skip reason."""
        if segment.source == "voice_partial":
            return "partial_speech"
        if segment.source == "screen_watch":
            return "proactive_watch"
        if segment.final_status == "stopped":
            return "cancelled"
        real = [a for a in segment.actions if a.command.verb.lower() in REAL_ACTION_VERBS]
        if not real:
            return "no_real_action"
        candidates = [*segment.app_hints, *_open_apps(segment.actions)]
        if any(_is_excluded(app, self.config.exclude_apps) for app in candidates):
            return "excluded_app"
        return ""

    def build_card(self, segment: RunSegment, *, now: datetime | None = None) -> ExperienceCard | None:
        """Build the card for a segment, or ``None`` when the admission filter rejects it."""
        if self._admission(segment):
            return None
        now_dt = now or datetime.now()
        stamp = now_dt.strftime("%Y-%m-%d %H:%M:%S")
        real = [a for a in segment.actions if a.command.verb.lower() in REAL_ACTION_VERBS]
        failed = [a for a in real if not a.ok]
        summaries = summarize_actions(real, segment.plan)

        if failed and segment.task_completed:
            outcome_result = "partial"
        elif failed or not segment.task_completed:
            outcome_result = "failed"
        else:
            outcome_result = "success"

        kind = "success_playbook" if outcome_result == "success" else "failure_lesson"
        failure_code = segment.failure_code
        failure_step = segment.failure_step
        if failure_code is None and failed:
            failure_code = derive_failure_code(failed[0])
        failure_lesson = ""
        playbook: list[str] = []
        if kind == "success_playbook":
            playbook = summaries[:4]
        else:
            detail = "；".join(summaries[:3]) or "任务未完成"
            code = f"（{failure_code}）" if failure_code else ""
            failure_lesson = f"执行失败{code}：{detail}"[:160]

        scope = ExperienceScope(
            apps=_dedupe([*segment.app_hints, *_open_apps(segment.actions)]),
            bundle_ids=[],
            domains=_dedupe([*segment.domain_hints, *_open_domains(segment.actions)]),
            platform=segment.platform,
        )
        outcome = ExperienceOutcome(
            result=outcome_result,  # type: ignore[arg-type]
            failure_code=failure_code,
            step=failure_step if failure_step is not None else (len(real) or None),
        )
        evidence = ExperienceEvidence(
            trace_ref=segment.trace_ref,
            events_idx=list(segment.events_idx),
            frames=list(segment.frames),
            divergence_id=segment.divergence_id,
        )
        stats = ExperienceStats(
            seen=1,
            success_after_hint=0,
            contradictions=0,
            last_used=stamp,
            last_seen=stamp,
            confidence=0.55,
        )
        card = ExperienceCard(
            id=f"exp_{now_dt.strftime('%Y%m%dT%H%M%S')}_{uuid.uuid4().hex[:6]}",
            kind=kind,  # type: ignore[arg-type]
            created_at=stamp,
            updated_at=stamp,
            goal_pattern=normalize_goal_pattern(segment.goal),
            aliases=[],
            scope=scope,
            preconditions="",
            outcome=outcome,
            playbook=playbook,
            failure_lesson=failure_lesson,
            do_not=[],
            evidence=evidence,
            stats=stats,
            status="active",
            source="rule",
        )
        # Spec §5.5 / §7.5: scrub secret-slot values + configured patterns before the
        # card ever reaches the store (redaction.applied + fields are recorded on the card).
        card, _redacted = redact_card(card, config=self.config, secrets=_secret_values(segment.actions))
        return card

    # -- persistence -------------------------------------------------------

    def extract(self, segment: RunSegment, *, now: datetime | None = None) -> ExtractionResult:
        """Extract, merge and persist one segment (atomic write + audit)."""
        now_dt = now or datetime.now()
        skip_reason = self._admission(segment)
        if skip_reason:
            return ExtractionResult(status="skipped", reason=skip_reason)
        candidate = self.build_card(segment, now=now_dt)
        if candidate is None:
            return ExtractionResult(status="skipped", reason="no_real_action")

        path = self.store.path
        if path is None:
            card, action = self.store.upsert_card(candidate, now=now_dt)
            return ExtractionResult(
                status="recorded" if action == "created" else "merged",
                card_id=card.id,
                kind=card.kind,
                reason="merged_same_steps" if action == "merged" else "new_card",
                confidence=card.stats.confidence,
                seen=card.stats.seen,
            )

        audit: list[dict[str, Any]] = []
        with locked_experience_store(path, config=self.config) as locked:
            previous = next((c for c in locked.cards if locked.merge_key(c) == locked.merge_key(candidate)), None)
            previous_confidence = previous.stats.confidence if previous is not None else None
            card, action = locked.upsert_card(candidate, now=now_dt)
            delta = (
                round(card.stats.confidence - previous_confidence, 4)
                if previous_confidence is not None and action == "merged"
                else None
            )
            if action == "merged":
                audit.append(
                    {
                        "ts": card.updated_at,
                        "event": "experience.updated",
                        "id": card.id,
                        "actor": "extractor",
                        "reason": "merged_same_steps",
                        "changes": {"seen": {"old": card.stats.seen - 1, "new": card.stats.seen}},
                    }
                )
            else:
                audit.append(
                    {
                        "ts": card.created_at,
                        "event": "experience.recorded",
                        "id": card.id,
                        "actor": "extractor",
                        "kind": card.kind,
                        "confidence": card.stats.confidence,
                        "source": card.source,
                        "llm_calls": 0,
                    }
                )
            locked.save(audit=audit)
            self.store.replace_cards(locked.cards)

        return ExtractionResult(
            status="recorded" if action == "created" else "merged",
            card_id=card.id,
            kind=card.kind,
            reason="merged_same_steps" if action == "merged" else "new_card",
            confidence=card.stats.confidence,
            seen=card.stats.seen,
            delta_confidence=delta,
        )
