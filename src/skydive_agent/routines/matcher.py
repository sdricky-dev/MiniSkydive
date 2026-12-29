"""RoutineRouter: match the final user input against verified routine triggers (spec v0.1 §7).

Zero-LLM routing: triggers are matched against the normalized final input (NFKC,
lowercase, punctuation/whitespace stripped); ``{slot}`` placeholders in a trigger
capture the corresponding text and become typed ``params`` (``int`` coerced when the
param declares ``type: int``).  ``asr_alias`` experience cards can be supplied as a
``aliases`` mapping to normalize ASR-misheard phrases *before* matching.

Only ``verified`` scripts participate in automatic routing (spec v0.2 §7.4); drafts
are matched only when ``include_unverified=True`` (explicit ``routine run``).
Quarantined / retired scripts never route.  When two scripts match, the more specific
(longer literal) trigger wins; identical specificity breaks the tie by routine id.
"""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping

from .schema import RoutineScript

_PLACEHOLDER_SPLIT_RE = re.compile(r"(\{[A-Za-z_][A-Za-z0-9_]*\})")
_PLACEHOLDER_NAME_RE = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*)\}")
_PUNCT_RE = re.compile(r"[^\w\u3400-\u9fff]+", re.UNICODE)


def _normalize(text: str) -> str:
    """NFKC + lowercase + punctuation/whitespace removed (keeps CJK, digits, letters)."""
    s = unicodedata.normalize("NFKC", text or "").strip().lower()
    return _PUNCT_RE.sub("", s)


def _normalize_trigger(trigger: str) -> str:
    """Normalize the literal parts of a trigger while keeping ``{slot}`` placeholders."""
    parts = _PLACEHOLDER_SPLIT_RE.split(trigger or "")
    out: list[str] = []
    for part in parts:
        if _PLACEHOLDER_NAME_RE.fullmatch(part):
            out.append(part.lower())
        else:
            out.append(_normalize(part))
    return "".join(out)


def _trigger_specificity(trigger: str) -> int:
    """Number of literal characters in a trigger (higher = more specific)."""
    literal = _PLACEHOLDER_SPLIT_RE.sub("", trigger or "")
    return len(_normalize(literal))


@dataclass(frozen=True)
class RoutineMatch:
    """The result of a successful route (spec §14 T7: routine.matched payload)."""

    routine_id: str
    version: int
    trigger: str
    slots: dict[str, Any] = field(default_factory=dict)
    source: str = "exact"  # exact | pattern

    def to_event_data(self) -> dict[str, Any]:
        return {
            "routine_id": self.routine_id,
            "version": self.version,
            "trigger": self.trigger,
            "slots": dict(self.slots),
            "source": self.source,
        }


@dataclass
class _CompiledTrigger:
    routine_id: str
    version: int
    trigger: str
    pattern: re.Pattern[str] | None
    slots: tuple[str, ...]
    specificity: int
    params: Mapping[str, Any]


class RoutineRouter:
    """Routes the final input to a verified routine by trigger matching (zero LLM)."""

    def __init__(
        self,
        scripts: Iterable[RoutineScript],
        *,
        aliases: Mapping[str, str] | None = None,
        include_unverified: bool = False,
    ) -> None:
        self._include_unverified = include_unverified
        self._aliases: list[tuple[str, str]] = []
        for alias, replacement in (aliases or {}).items():
            key = _normalize(alias)
            value = _normalize(replacement)
            if len(key) >= 2 and value:
                self._aliases.append((key, value))
        # longest alias first so a longer ASR phrase is replaced before a shorter one
        self._aliases.sort(key=lambda kv: len(kv[0]), reverse=True)
        self._triggers: list[_CompiledTrigger] = []
        self._load(scripts)

    def _allowed_status(self, script: RoutineScript) -> bool:
        if script.status == "verified":
            return True
        if script.status == "draft" and self._include_unverified:
            return True
        return False

    def _load(self, scripts: Iterable[RoutineScript]) -> None:
        # Keep the highest version per (routine id) so a stale v1 file can't shadow v2.
        best: dict[str, RoutineScript] = {}
        for script in scripts:
            if not self._allowed_status(script):
                continue
            current = best.get(script.id)
            if current is None or script.version > current.version:
                best[script.id] = script
        for script in best.values():
            for trigger in script.triggers:
                self._triggers.append(self._compile(script, trigger))

    def _compile(self, script: RoutineScript, trigger: str) -> _CompiledTrigger:
        normalized = _normalize_trigger(trigger)
        slots = tuple(_PLACEHOLDER_NAME_RE.findall(trigger))
        if not slots:
            return _CompiledTrigger(
                routine_id=script.id,
                version=script.version,
                trigger=trigger,
                pattern=None,
                slots=(),
                specificity=_trigger_specificity(trigger),
                params=script.params,
            )
        pieces: list[str] = []
        for part in _PLACEHOLDER_SPLIT_RE.split(normalized):
            if not part:
                continue
            name = _PLACEHOLDER_NAME_RE.fullmatch(part)
            if name:
                pieces.append(f"(?P<{name.group(1)}>.+?)")
            else:
                pieces.append(re.escape(part))
        pattern = re.compile("^" + "".join(pieces) + "$")
        return _CompiledTrigger(
            routine_id=script.id,
            version=script.version,
            trigger=trigger,
            pattern=pattern,
            slots=slots,
            specificity=_trigger_specificity(trigger),
            params=script.params,
        )

    def _apply_aliases(self, text: str) -> str:
        for alias, replacement in self._aliases:
            if alias in text:
                text = text.replace(alias, replacement)
        return text

    def _coerce(self, value: str, params: Mapping[str, Any], name: str) -> Any:
        spec = params.get(name) if isinstance(params, Mapping) else None
        declared_type = ""
        if isinstance(spec, Mapping):
            declared_type = str(spec.get("type") or "").strip().lower()
        if declared_type in ("int", "integer"):
            try:
                return int(value)
            except (TypeError, ValueError):
                return value
        return value

    def match(self, text: str) -> RoutineMatch | None:
        """Route the final input; ``None`` when nothing matches (original path unchanged)."""
        normalized = _normalize(self._apply_aliases(_normalize(text)))
        if not normalized:
            return None
        candidates: list[tuple[int, str, RoutineMatch]] = []
        for compiled in self._triggers:
            if compiled.pattern is None:
                literal = _normalize_trigger(compiled.trigger)
                if normalized != literal:
                    continue
                slots: dict[str, Any] = {}
                source = "exact"
            else:
                matched = compiled.pattern.match(normalized)
                if not matched:
                    continue
                slots = {}
                for name, value in matched.groupdict().items():
                    slots[name] = self._coerce(value, compiled.params, name)
                source = "pattern"
            for name in compiled.slots:
                if name not in slots:
                    spec = compiled.params.get(name) if isinstance(compiled.params, Mapping) else None
                    if isinstance(spec, Mapping) and "default" in spec:
                        slots[name] = spec["default"]
            candidates.append(
                (
                    compiled.specificity,
                    compiled.routine_id,
                    RoutineMatch(
                        routine_id=compiled.routine_id,
                        version=compiled.version,
                        trigger=compiled.trigger,
                        slots=slots,
                        source=source,
                    ),
                )
            )
        if not candidates:
            return None
        # Most specific (longest literal) wins; ties break by routine id (deterministic).
        candidates.sort(key=lambda item: (-item[0], item[1]))
        return candidates[0][2]
