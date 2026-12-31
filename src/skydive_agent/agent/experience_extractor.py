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

The LLM refinement stage (`extract = "hybrid" | "llm"`, ``llm_extra_call``) lives in
:func:`refine_card_with_llm` / :meth:`ExperienceExtractor.extract_async`: one
low-thinking call (plus one retry on invalid JSON); timeout / error / invalid JSON
falls back to the rule draft (``source = "rule"``).
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import unicodedata
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Iterable, Mapping, Sequence

from ..config import ExperienceConfig
from ..context.experience_store import (
    ExperienceCard,
    ExperienceEvidence,
    ExperienceOutcome,
    ExperienceScope,
    ExperienceStats,
    ExperienceStore,
    _parse_ts,
    locked_experience_store,
    normalize_text,
    redact_card,
    redact_text,
)
from ..types import ActionResult

logger = logging.getLogger(__name__)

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
    source: str = "rule"  # rule | llm
    llm_calls: int = 0
    tokens: int = 0
    fallback: bool = False
    promoted: bool = False
    candidate_path: str | None = None
    success_streak: int = 0

    @property
    def recorded(self) -> bool:
        return self.status in ("recorded", "merged")


# ---------------------------------------------------------------------------
# LLM refinement stage (spec §5.3 step 2, E5)
# ---------------------------------------------------------------------------

EXPERIENCE_REFINE_SYSTEM_PROMPT = (
    "你是经验记忆的提炼器。给定一张由规则生成的「经验草稿」和一次任务的执行摘要，"
    "请补全或修正卡片的自然语言字段，使其可复用到同类任务。\n"
    "只输出一个严格 JSON 对象，不要输出解释或 Markdown 代码块。\n"
    "JSON 字段（全部可选，不确定则留空）：\n"
    '{"kind": "success_playbook" | "failure_lesson" | "asr_alias" | "env_note" | "preference", '
    '"playbook": ["2-4 条可复用的成功步骤/要点"], '
    '"failure_lesson": "一句可复用的失败教训（kind=failure_lesson 时必填）", '
    '"do_not": ["不要做的事项"], "preconditions": "适用前提（可为空）", '
    '"aliases": ["用户可能的叫法或 ASR 误识别（短词）"], "confidence_hint": 0.55}\n'
    "约束：不复述闲聊；不写裸像素坐标；不编造未发生的步骤；每条要点 ≤ 120 字；aliases 最多 5 条。"
)

REFINEMENT_FIELDS: frozenset[str] = frozenset(
    {"kind", "playbook", "failure_lesson", "do_not", "preconditions", "aliases", "confidence_hint"}
)
_ALLOWED_REFINE_KINDS: tuple[str, ...] = (
    "success_playbook",
    "failure_lesson",
    "asr_alias",
    "env_note",
    "preference",
)
_JSON_OBJ_RE = re.compile(r"\{.*\}", re.S)


@dataclass
class RefinementOutcome:
    """Result of one LLM refinement attempt (falls back to the rule draft on failure)."""

    card: ExperienceCard
    source: str  # llm | rule
    llm_calls: int = 0
    tokens: int = 0
    fallback: bool = False
    reason: str = ""


def build_refinement_messages(
    card: ExperienceCard,
    segment: "RunSegment",
    *,
    config: ExperienceConfig | None = None,
) -> list[dict[str, str]]:
    """Build the compact refinement prompt (no screenshots, no chatter, secrets redacted)."""
    cfg = config or ExperienceConfig()
    steps = summarize_actions(segment.actions, segment.plan)[:8]
    secrets = _secret_values(segment.actions)
    clean_steps: list[str] = []
    for step in steps:
        cleaned, _ = redact_text(step, patterns=cfg.redact_patterns, secrets=secrets)
        clean_steps.append(cleaned)
    payload = {
        "goal_pattern": card.goal_pattern,
        "draft_kind": card.kind,
        "draft_playbook": list(card.playbook[:4]),
        "draft_failure_lesson": card.failure_lesson[:200],
        "outcome": {
            "result": card.outcome.result,
            "failure_code": card.outcome.failure_code,
            "step": card.outcome.step,
        },
        "task_completed": bool(segment.task_completed),
        "scope": {
            "apps": list(card.scope.apps[:4]),
            "domains": list(card.scope.domains[:4]),
            "platform": card.scope.platform,
        },
        "steps": clean_steps,
    }
    user_text = json.dumps(payload, ensure_ascii=False)
    user_text, _ = redact_text(user_text, patterns=cfg.redact_patterns, secrets=secrets)
    return [
        {"role": "system", "content": EXPERIENCE_REFINE_SYSTEM_PROMPT},
        {"role": "user", "content": user_text},
    ]


def _extract_json_object(raw: str) -> dict[str, Any]:
    text = (raw or "").strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text, flags=re.I).strip()
    try:
        obj = json.loads(text)
    except json.JSONDecodeError:
        match = _JSON_OBJ_RE.search(text)
        if not match:
            raise ValueError("LLM 输出不是 JSON 对象") from None
        try:
            obj = json.loads(match.group(0))
        except json.JSONDecodeError as exc:
            raise ValueError(f"LLM 输出不是合法 JSON：{exc}") from None
    if not isinstance(obj, dict):
        raise ValueError("LLM 输出必须是 JSON 对象")
    return obj


def _coerce_str_list(value: Any, *, limit: int, max_len: int) -> list[str]:
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list):
        return []
    out: list[str] = []
    for item in value:
        if not isinstance(item, str):
            continue
        cleaned = item.strip()
        if not cleaned:
            continue
        out.append(cleaned[:max_len])
        if len(out) >= limit:
            break
    return out


def apply_refinement(card: ExperienceCard, obj: Mapping[str, Any]) -> ExperienceCard:
    """Validate and apply the LLM JSON onto a copy of the rule draft (spec §5.3 step 2).

    Raises :class:`ValueError` for an invalid payload (unknown ``kind``, no recognized
    refinement field, or a kind whose required text would be empty) so the caller can
    retry once and then fall back to the rule draft.
    """
    if not isinstance(obj, Mapping):
        raise ValueError("LLM 输出必须是 JSON 对象")
    if not any(key in obj for key in REFINEMENT_FIELDS):
        raise ValueError("JSON 缺少可识别的提炼字段")
    refined = card.model_copy(deep=True)

    if "kind" in obj and obj.get("kind") is not None:
        raw_kind = obj.get("kind")
        kind = raw_kind.strip() if isinstance(raw_kind, str) else ""
        if kind not in _ALLOWED_REFINE_KINDS:
            raise ValueError(f"kind 不受支持：{raw_kind!r}")
        refined.kind = kind  # type: ignore[assignment]

    playbook = _coerce_str_list(obj.get("playbook"), limit=6, max_len=200)
    if playbook:
        refined.playbook = playbook
    failure_lesson = obj.get("failure_lesson")
    if isinstance(failure_lesson, str) and failure_lesson.strip():
        refined.failure_lesson = failure_lesson.strip()[:300]
    do_not = _coerce_str_list(obj.get("do_not"), limit=5, max_len=160)
    if do_not:
        refined.do_not = do_not
    preconditions = obj.get("preconditions")
    if isinstance(preconditions, str) and preconditions.strip():
        refined.preconditions = preconditions.strip()[:200]
    aliases = [a for a in _coerce_str_list(obj.get("aliases"), limit=5, max_len=40) if len(a) >= 2]
    if aliases:
        refined.aliases = aliases
    hint = obj.get("confidence_hint")
    if isinstance(hint, (int, float)) and not isinstance(hint, bool):
        refined.stats.confidence = max(0.05, min(0.92, round(float(hint), 4)))

    if refined.kind == "failure_lesson" and not refined.failure_lesson.strip():
        raise ValueError("kind=failure_lesson 需要 failure_lesson")
    if refined.kind == "success_playbook" and not refined.playbook:
        raise ValueError("kind=success_playbook 需要 playbook")
    refined.source = "llm"
    return refined


def _token_count(usage: Any) -> int:
    if not isinstance(usage, dict):
        return 0
    total = usage.get("total_tokens")
    if isinstance(total, (int, float)) and not isinstance(total, bool):
        return int(total)
    prompt = usage.get("prompt_tokens")
    completion = usage.get("completion_tokens")
    if isinstance(prompt, (int, float)) and isinstance(completion, (int, float)):
        return int(prompt) + int(completion)
    return 0


async def refine_card_with_llm(
    llm: Any,
    card: ExperienceCard,
    segment: "RunSegment",
    *,
    config: ExperienceConfig | None = None,
    timeout_s: float | None = None,
) -> RefinementOutcome:
    """Refine a rule draft with one low-thinking LLM call (+ one retry on invalid JSON).

    Timeout / unavailable LLM / invalid JSON → returns the rule draft unchanged with
    ``source="rule"`` and ``fallback=True`` (never raises). ``llm_calls`` and ``tokens``
    are returned for the ``experience.recorded`` audit; a timeout does not retry.
    """
    cfg = config or ExperienceConfig()
    timeout = float(cfg.extract_timeout_s if timeout_s is None else timeout_s)
    messages = build_refinement_messages(card, segment, config=cfg)
    llm_calls = 0
    tokens = 0
    last_error = ""
    for _attempt in range(2):
        llm_calls += 1
        try:
            result = await asyncio.wait_for(llm.reflect_low_thinking(messages), timeout=timeout)
        except asyncio.TimeoutError:
            last_error = f"timeout>{timeout}s"
            break
        except Exception as exc:  # unavailable / network / provider error → fallback
            last_error = f"{type(exc).__name__}: {exc}"
            break
        tokens += _token_count(getattr(result, "usage", None))
        content = getattr(result, "content", "")
        try:
            refined = apply_refinement(card, _extract_json_object(content))
        except ValueError as exc:
            last_error = str(exc)
            continue
        return RefinementOutcome(card=refined, source="llm", llm_calls=llm_calls, tokens=tokens)
    return RefinementOutcome(
        card=card,
        source="rule",
        llm_calls=llm_calls,
        tokens=tokens,
        fallback=True,
        reason=last_error,
    )


# ---------------------------------------------------------------------------
# Promotion to routine candidate (spec §8, E12)
# ---------------------------------------------------------------------------

#: §8 静默期：新记录 24 小时内不参与升级。
PROMOTION_SILENCE_HOURS = 24


def _is_consistent_success(candidate: ExperienceCard) -> bool:
    return candidate.kind == "success_playbook" and candidate.outcome.result == "success"


def _next_success_streak(
    candidate: ExperienceCard,
    existing: ExperienceCard | None,
    similarity: float,
    cfg: ExperienceConfig,
    *,
    action: str,
) -> int:
    """Update ``stats.success_streak`` after an extraction (spec §8 "连续成功").

    * new card (``created``): 1 when the run succeeded, else 0;
    * merged into an existing card: +1 when the run succeeded **and**
      ``step_similarity >= promote_consistency`` (0.70), else reset to 0.
    """
    success = _is_consistent_success(candidate)
    if action == "created" or existing is None:
        return 1 if success else 0
    if not success:
        return 0
    if similarity + 1e-9 < float(cfg.promote_consistency):
        return 0
    return int(existing.stats.success_streak) + 1


def _promotion_ready(card: ExperienceCard, cfg: ExperienceConfig, now_dt: datetime) -> bool:
    """Promotion gate: streak ≥ threshold, success_playbook active, past 24h silence."""
    if card.kind != "success_playbook" or card.status != "active" or card.outcome.result != "success":
        return False
    threshold = int(cfg.promote_after_successes)
    if threshold <= 0 or int(card.stats.success_streak) < threshold:
        return False
    created = _parse_ts(card.created_at)
    if created is None:
        return False
    return (now_dt - created) >= timedelta(hours=PROMOTION_SILENCE_HOURS)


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

    def _should_refine_with_llm(self) -> bool:
        """True when the config asks for the LLM refinement stage (spec §5.3 step 2)."""
        cfg = self.config
        extract = (cfg.extract or "rules").strip().lower()
        return extract in ("hybrid", "llm") and bool(cfg.llm_extra_call)

    def extract(self, segment: RunSegment, *, now: datetime | None = None) -> ExtractionResult:
        """Rule extraction, merge and persist one segment (zero LLM, atomic write + audit)."""
        now_dt = now or datetime.now()
        skip_reason = self._admission(segment)
        if skip_reason:
            return ExtractionResult(status="skipped", reason=skip_reason)
        candidate = self.build_card(segment, now=now_dt)
        if candidate is None:
            return ExtractionResult(status="skipped", reason="no_real_action")
        return self._persist_card(candidate, now_dt=now_dt)

    async def extract_async(
        self, segment: RunSegment, *, llm: Any = None, now: datetime | None = None
    ) -> ExtractionResult:
        """Rule stage + optional LLM refinement (§5.3 step 2) + persistence.

        ``extract="rules"`` (or ``llm_extra_call=false``) makes zero LLM calls. When the
        refinement fails (timeout / error / invalid JSON) the rule draft is still
        persisted with ``source="rule"`` — records are never lost or blocked.
        """
        now_dt = now or datetime.now()
        skip_reason = self._admission(segment)
        if skip_reason:
            return ExtractionResult(status="skipped", reason=skip_reason)
        candidate = self.build_card(segment, now=now_dt)
        if candidate is None:
            return ExtractionResult(status="skipped", reason="no_real_action")
        llm_calls = 0
        tokens = 0
        fallback = False
        if llm is not None and self._should_refine_with_llm():
            outcome = await refine_card_with_llm(llm, candidate, segment, config=self.config)
            candidate = outcome.card
            llm_calls = outcome.llm_calls
            tokens = outcome.tokens
            fallback = outcome.fallback
        result = self._persist_card(candidate, now_dt=now_dt, llm_calls=llm_calls, tokens=tokens)
        result.source = candidate.source
        result.llm_calls = llm_calls
        result.tokens = tokens
        result.fallback = fallback
        return result

    def _persist_card(
        self,
        candidate: ExperienceCard,
        *,
        now_dt: datetime,
        llm_calls: int = 0,
        tokens: int = 0,
    ) -> ExtractionResult:
        path = self.store.path
        if path is None:
            existing = next(
                (c for c in self.store.cards if self.store.merge_key(c) == self.store.merge_key(candidate)),
                None,
            )
            similarity = self.store.step_similarity(existing, candidate) if existing is not None else 0.0
            card, action = self.store.upsert_card(candidate, now=now_dt)
            card.stats.success_streak = _next_success_streak(
                candidate, existing, similarity, self.config, action=action
            )
            self.store.replace_card(card)
            return ExtractionResult(
                status="recorded" if action == "created" else "merged",
                card_id=card.id,
                kind=card.kind,
                reason="merged_same_steps" if action == "merged" else "new_card",
                confidence=card.stats.confidence,
                seen=card.stats.seen,
                success_streak=int(card.stats.success_streak),
            )

        audit: list[dict[str, Any]] = []
        promoted = False
        candidate_path: str | None = None
        with locked_experience_store(path, config=self.config) as locked:
            existing = next((c for c in locked.cards if locked.merge_key(c) == locked.merge_key(candidate)), None)
            similarity = locked.step_similarity(existing, candidate) if existing is not None else 0.0
            previous_confidence = existing.stats.confidence if existing is not None else None
            card, action = locked.upsert_card(candidate, now=now_dt)
            card.stats.success_streak = _next_success_streak(
                candidate, existing, similarity, self.config, action=action
            )
            locked.replace_card(card)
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
                        "llm_calls": llm_calls,
                        "tokens": tokens,
                    }
                )
            if _promotion_ready(card, self.config, now_dt):
                from ..context.experience_maintenance import write_routine_candidate

                try:
                    written = write_routine_candidate(path, card, now=now_dt)
                except OSError as exc:  # promotion is best-effort; the card stays active
                    logger.warning("Skipping promotion of %s: candidate write failed (%s)", card.id, exc)
                    written = None
                if written is not None:
                    card.status = "promoted_to_routine"
                    card.updated_at = now_dt.strftime("%Y-%m-%d %H:%M:%S")
                    locked.replace_card(card)
                    promoted = True
                    candidate_path = str(written)
                    audit.append(
                        {
                            "ts": card.updated_at,
                            "event": "experience.promoted",
                            "id": card.id,
                            "actor": "extractor",
                            "routine_candidate": candidate_path,
                            "success_streak": int(card.stats.success_streak),
                            "confidence": float(card.stats.confidence),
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
            promoted=promoted,
            candidate_path=candidate_path,
            success_streak=int(card.stats.success_streak),
        )
