"""Failure-injection framework for routine replay tests (spec: failure-injection §6).

Rules are **off by default** (`[routines.test] allow_failure_injection = false`): rules
only take effect when the config enables injection *and* rules are explicitly supplied
(CLI ``--inject`` or a regression case's ``inject:`` list).  Otherwise the engine is
disabled and the runner emits ``routine.injection_ignored``.

Supported injection points / behaviours (spec §6.2):

=============  ==========================================================
``at``         behaviours
=============  ==========================================================
``clock``      ``freeze`` / ``advance``
``locator``    ``tier_miss`` (``tier`` 0–3 / ``all``), ``delay``, ``wrong_bbox``, ``no_text``
``ocr``        ``empty`` / ``wrong_text`` / ``slow``
``assert``     ``force_false`` / ``force_true`` / ``timeout``
``executor``   ``error`` / ``ok_false`` / ``no_effect`` / ``hang``
``extract``    ``empty`` / ``bad_pattern``
``env``        ``frontmost`` / ``window_moved`` / ``scale`` / ``frame_frozen``
``secret``     ``canary``
``fallback``   ``fail_immediately`` / ``complete_after``
``budget``     ``force_exceeded``
=============  ==========================================================

Rule format ``routine.injection/v1`` (YAML/JSON)::

    schema: routine.injection/v1
    rules:
      - id: inj-roi-miss-step2
        match: { routine_id: bilibili-search-play, version: ">=2", step: 2, kind: wait_for, text: "搜索", attempt: 1 }
        inject: { at: locator, behavior: tier_miss, tier: 1, elapsed_ms: 96 }
        times: 1

Random profiles (``profile: {seed: ..., p_locator_miss_tier1: ...}``) are expanded into
deterministic rules: the same seed produces the same trigger sequence.
"""
from __future__ import annotations

import random
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

from .store import RoutineStoreError, load_mapping_file

INJECTION_SCHEMA = "routine.injection/v1"

#: All injection points (spec §6.2).
INJECTION_POINTS: tuple[str, ...] = (
    "clock",
    "locator",
    "ocr",
    "assert",
    "executor",
    "extract",
    "env",
    "secret",
    "fallback",
    "budget",
)

#: Allowed behaviours per injection point.
BEHAVIORS: dict[str, tuple[str, ...]] = {
    "clock": ("freeze", "advance"),
    "locator": ("tier_miss", "delay", "wrong_bbox", "no_text"),
    "ocr": ("empty", "wrong_text", "slow"),
    "assert": ("force_false", "force_true", "timeout"),
    "executor": ("error", "ok_false", "no_effect", "hang"),
    "extract": ("empty", "bad_pattern"),
    "env": ("frontmost", "window_moved", "scale", "frame_frozen"),
    "secret": ("canary",),
    "fallback": ("fail_immediately", "complete_after"),
    "budget": ("force_exceeded",),
}

#: Profile probability keys → generated rule descriptors (spec §6.3).
_PROFILE_RULES: tuple[tuple[str, dict[str, Any]], ...] = (
    ("p_locator_miss_tier1", {"at": "locator", "behavior": "tier_miss", "tier": 1}),
    ("p_locator_miss_tier2", {"at": "locator", "behavior": "tier_miss", "tier": 2}),
    ("p_assert_timeout", {"at": "assert", "behavior": "timeout"}),
    ("p_action_error", {"at": "executor", "behavior": "error", "code": "INJECTED"}),
)


class InjectionError(ValueError):
    """Invalid injection rule file (three error elements)."""

    def __init__(self, message: str, *, field: str = "", hint: str = "") -> None:
        super().__init__(message)
        self.message = message
        self.field = field
        self.hint = hint

    def __str__(self) -> str:  # pragma: no cover - trivial
        return self.message


# ---------------------------------------------------------------------------
# version constraints
# ---------------------------------------------------------------------------

_RANGE_RE = re.compile(r"^\s*(\d+)\s*\.\.\s*(\d+)\s*$")
_CMP_RE = re.compile(r"^\s*(>=|<=|==|=|>|<)\s*(\d+)\s*$")


def version_matches(spec: Any, version: int) -> bool:
    """Check ``applies_to`` / ``match.version`` against an integer version.

    Supported: ``>=2`` / ``<=4`` / ``>1`` / ``<5`` / ``=3`` / ``==3`` / ``2..4`` / ``3``
    (comma-separated constraints are AND-ed; empty/None matches everything).
    """
    if spec is None or spec == "":
        return True
    if isinstance(spec, bool):
        return False
    if isinstance(spec, int):
        return version == spec
    text = str(spec).strip()
    if not text or text == "*":
        return True
    for part in [p.strip() for p in text.split(",") if p.strip()]:
        match = _RANGE_RE.match(part)
        if match:
            low, high = int(match.group(1)), int(match.group(2))
            if not (low <= version <= high):
                return False
            continue
        match = _CMP_RE.match(part)
        if match:
            op, num = match.group(1), int(match.group(2))
            ok = {
                ">=": version >= num,
                "<=": version <= num,
                ">": version > num,
                "<": version < num,
                "=": version == num,
                "==": version == num,
            }[op]
            if not ok:
                return False
            continue
        if part.isdigit():
            if version != int(part):
                return False
            continue
        raise InjectionError(
            f"无法解析版本约束 {part!r}",
            field="applies_to",
            hint='使用 `>=2` / `<=4` / `=3` / `2..4` / `3`，多个约束用逗号分隔',
        )
    return True


# ---------------------------------------------------------------------------
# rules
# ---------------------------------------------------------------------------


@dataclass
class InjectionRule:
    """One parsed failure-injection rule."""

    id: str
    match: dict[str, Any] = field(default_factory=dict)
    inject: dict[str, Any] = field(default_factory=dict)
    times: int = 1
    used: int = 0
    chance: float | None = None
    source: str = "rule"

    @property
    def at(self) -> str:
        return str(self.inject.get("at") or "")

    @property
    def behavior(self) -> str:
        return str(self.inject.get("behavior") or "")

    @property
    def behavior_name(self) -> str:
        """Base behaviour name (``complete_after(k)`` → ``complete_after``)."""
        raw = self.behavior
        return raw.split("(", 1)[0].strip()

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "id": self.id,
            "match": dict(self.match),
            "inject": dict(self.inject),
            "times": self.times,
            "used": self.used,
        }
        if self.chance is not None:
            out["chance"] = self.chance
        return out


def _parse_rule(raw: Any, index: int, *, source: str = "rule") -> InjectionRule:
    field_prefix = f"rules[{index}]"
    if not isinstance(raw, Mapping):
        raise InjectionError(
            f"注入规则必须是对象，实际为 {type(raw).__name__}",
            field=field_prefix,
            hint='写成 `- {id: inj-1, match: {...}, inject: {at: locator, behavior: tier_miss}}`',
        )
    rule_id = str(raw.get("id") or "").strip()
    if not rule_id:
        raise InjectionError(
            "注入规则缺少 `id`",
            field=f"{field_prefix}.id",
            hint="给每条规则一个稳定 id，便于断言 `routine.injection_applied` 事件",
        )
    match = raw.get("match") or {}
    if not isinstance(match, Mapping):
        raise InjectionError(
            f"规则 `{rule_id}` 的 `match` 必须是对象",
            field=f"{field_prefix}.match",
            hint='例如 `match: {step: 2, kind: wait_for, text: "搜索"}`；留空 `{}` 表示匹配任意',
        )
    inject = raw.get("inject") or {}
    if not isinstance(inject, Mapping):
        raise InjectionError(
            f"规则 `{rule_id}` 的 `inject` 必须是对象",
            field=f"{field_prefix}.inject",
            hint='例如 `inject: {at: locator, behavior: tier_miss, tier: 1}`',
        )
    at = str(inject.get("at") or "").strip()
    if at not in INJECTION_POINTS:
        raise InjectionError(
            f"规则 `{rule_id}` 的注入点 {at!r} 不受支持",
            field=f"{field_prefix}.inject.at",
            hint="允许值：" + " | ".join(INJECTION_POINTS),
        )
    behavior = str(inject.get("behavior") or "").strip()
    base_behavior = behavior.split("(", 1)[0].strip()
    allowed = BEHAVIORS[at]
    if base_behavior not in allowed:
        raise InjectionError(
            f"规则 `{rule_id}` 在注入点 `{at}` 的 behavior {behavior!r} 不受支持",
            field=f"{field_prefix}.inject.behavior",
            hint="允许值：" + " | ".join(allowed),
        )
    times_raw = raw.get("times", 1)
    if isinstance(times_raw, bool) or not isinstance(times_raw, int) or times_raw < 0:
        raise InjectionError(
            f"规则 `{rule_id}` 的 `times` 必须是非负整数，实际为 {times_raw!r}",
            field=f"{field_prefix}.times",
            hint="1 表示最多触发一次；0 表示不限次数",
        )
    chance = raw.get("chance")
    if chance is not None:
        if isinstance(chance, bool) or not isinstance(chance, (int, float)) or not (0.0 <= float(chance) <= 1.0):
            raise InjectionError(
                f"规则 `{rule_id}` 的 `chance` 必须在 0.0–1.0 之间",
                field=f"{field_prefix}.chance",
                hint="例如 `chance: 0.35`",
            )
        chance = float(chance)
    match_clean = dict(match)
    if "step" in match_clean and match_clean["step"] is not None:
        step_raw = match_clean["step"]
        if isinstance(step_raw, bool) or not isinstance(step_raw, int) or step_raw < 0:
            raise InjectionError(
                f"规则 `{rule_id}` 的 `match.step` 必须是非负整数",
                field=f"{field_prefix}.match.step",
                hint="步骤序号从 1 开始，例如 `step: 2`",
            )
    if "attempt" in match_clean and match_clean["attempt"] is not None:
        att_raw = match_clean["attempt"]
        if isinstance(att_raw, bool) or not isinstance(att_raw, int) or att_raw < 1:
            raise InjectionError(
                f"规则 `{rule_id}` 的 `match.attempt` 必须是 ≥ 1 的整数",
                field=f"{field_prefix}.match.attempt",
                hint="默认 1（第一次尝试就触发）；2 表示第二次尝试才触发",
            )
    return InjectionRule(
        id=rule_id,
        match=match_clean,
        inject=dict(inject),
        times=int(times_raw),
        chance=chance,
        source=source,
    )


def _profile_rules(profile: Mapping[str, Any], *, seed: int) -> list[InjectionRule]:
    rules: list[InjectionRule] = []
    for key, template in _PROFILE_RULES:
        prob = profile.get(key)
        if prob is None:
            continue
        if isinstance(prob, bool) or not isinstance(prob, (int, float)) or not (0.0 <= float(prob) <= 1.0):
            raise InjectionError(
                f"profile.{key} 必须是 0.0–1.0 之间的概率，实际为 {prob!r}",
                field=f"profile.{key}",
                hint="例如 `p_locator_miss_tier1: 0.35`",
            )
        rules.append(
            InjectionRule(
                id=f"profile-{key}",
                match={},
                inject=dict(template),
                times=0,
                chance=float(prob),
                source=f"profile:{seed}",
            )
        )
    delay = profile.get("p_delay_ms")
    if delay is not None:
        if not isinstance(delay, Mapping):
            raise InjectionError(
                "profile.p_delay_ms 必须是 `{min, max}` 对象",
                field="profile.p_delay_ms",
                hint="例如 `p_delay_ms: {min: 10, max: 200}`",
            )
        low = int(delay.get("min", 0))
        high = int(delay.get("max", low))
        if low < 0 or high < low:
            raise InjectionError(
                "profile.p_delay_ms 需要满足 0 ≤ min ≤ max",
                field="profile.p_delay_ms",
                hint="例如 `p_delay_ms: {min: 10, max: 200}`",
            )
        rng = random.Random(f"{seed}:delay_ms")
        rules.append(
            InjectionRule(
                id="profile-p_delay_ms",
                match={},
                inject={"at": "locator", "behavior": "delay", "delay_ms": rng.randint(low, high)},
                times=0,
                chance=None,
                source=f"profile:{seed}",
            )
        )
    return rules


def parse_injection(payload: Any) -> list[InjectionRule]:
    """Parse an injection payload mapping (``routine.injection/v1``) into rules."""
    if not isinstance(payload, Mapping):
        raise InjectionError(
            "注入规则文件必须是对象",
            field="injection",
            hint='顶层写成 `schema: routine.injection/v1` 加 `rules: [...]` 或 `profile: {...}`',
        )
    schema = payload.get("schema") or INJECTION_SCHEMA
    if schema != INJECTION_SCHEMA:
        raise InjectionError(
            f"schema 必须为 {INJECTION_SCHEMA!r}，实际为 {schema!r}",
            field="schema",
            hint=f"写成 `schema: {INJECTION_SCHEMA}`",
        )
    rules: list[InjectionRule] = []
    raw_rules = payload.get("rules")
    if raw_rules is not None:
        if not isinstance(raw_rules, list):
            raise InjectionError(
                "`rules` 必须是数组",
                field="rules",
                hint="例如 `rules: [{id: inj-1, match: {...}, inject: {...}}]`",
            )
        for index, raw in enumerate(raw_rules):
            rules.append(_parse_rule(raw, index))
    profile = payload.get("profile")
    if profile is not None:
        if not isinstance(profile, Mapping):
            raise InjectionError(
                "`profile` 必须是对象",
                field="profile",
                hint="例如 `profile: {seed: 20261222, p_locator_miss_tier1: 0.35}`",
            )
        seed = int(profile.get("seed", 0))
        rules.extend(_profile_rules(profile, seed=seed))
    if not rules:
        raise InjectionError(
            "注入规则文件里没有任何规则（rules 与 profile 都为空）",
            field="rules",
            hint="至少写一条 `rules` 规则，或用 `profile` 生成随机规则",
        )
    seen: set[str] = set()
    for rule in rules:
        if rule.id in seen:
            raise InjectionError(
                f"注入规则 id 重复：{rule.id!r}",
                field="rules[].id",
                hint="每条规则的 id 必须唯一",
            )
        seen.add(rule.id)
    return rules


def load_injection_file(path: str | Path) -> list[InjectionRule]:
    """Load ``routine.injection/v1`` from a YAML/JSON file."""
    p = Path(path).expanduser()
    if not p.is_file():
        raise InjectionError(
            f"注入规则文件不存在：{p}",
            field="injection_file",
            hint="确认 `--inject <file>` 路径；示例见 docs/routine-failure-injection-revision.zh-CN.md §6.3",
        )
    try:
        payload = load_mapping_file(p, source=str(p))
    except RoutineStoreError as exc:
        raise InjectionError(
            f"注入规则文件无法解析：{exc.message}",
            field=exc.field or "injection_file",
            hint=exc.hint or "检查 YAML/JSON 语法",
        ) from exc
    return parse_injection(payload)


def collect_canary_values(rules: Iterable[InjectionRule]) -> list[str]:
    """Canary values declared by ``secret.canary`` rules (to scrub from every output)."""
    values: list[str] = []
    for rule in rules:
        if rule.at != "secret" or rule.behavior_name != "canary":
            continue
        for key in ("value", "canary", "text"):
            raw = rule.inject.get(key)
            if raw is not None and str(raw):
                values.append(str(raw))
                break
    return values


# ---------------------------------------------------------------------------
# engine
# ---------------------------------------------------------------------------


class InjectionEngine:
    """Matches rules for one replay run and tracks trigger counts / attempts."""

    def __init__(
        self,
        rules: Sequence[InjectionRule] = (),
        *,
        allow: bool = True,
        routine_id: str = "",
        version: int = 0,
        seed: int = 0,
        ignored_reason: str = "",
    ) -> None:
        self.rules: list[InjectionRule] = list(rules)
        self.allow = bool(allow)
        self.routine_id = str(routine_id or "")
        self.version = int(version or 0)
        self.seed = int(seed or 0)
        self._attempts: dict[tuple[str, int | None, str], int] = {}
        self.ignored_count = len(self.rules) if (self.rules and not self.allow) else 0
        self.ignored_reason = ignored_reason or ("allow_failure_injection=false" if self.ignored_count else "")

    @property
    def enabled(self) -> bool:
        return self.allow

    @property
    def canary_values(self) -> list[str]:
        return collect_canary_values(self.rules)

    def _matches(
        self,
        rule: InjectionRule,
        *,
        step: int | None,
        kind: str | None,
        text: str | None,
        attempt: int | None,
    ) -> bool:
        match = rule.match or {}
        routine_id = match.get("routine_id")
        if routine_id and str(routine_id) != self.routine_id:
            return False
        if "version" in match and not version_matches(match.get("version"), self.version):
            return False
        if "step" in match and match.get("step") is not None:
            if step is None or int(match["step"]) != int(step):
                return False
        if match.get("kind") and str(match["kind"]) != str(kind or ""):
            return False
        if match.get("text"):
            needle = str(match["text"]).strip().lower()
            hay = str(text or "").strip().lower()
            if needle and needle not in hay:
                return False
        expected_attempt = int(match.get("attempt") or 1)
        actual_attempt = int(attempt or 1)
        if expected_attempt != actual_attempt:
            return False
        return True

    def match(
        self,
        at: str,
        *,
        step: int | None = None,
        kind: str | None = None,
        text: str | None = None,
        attempt: int | None = None,
    ) -> InjectionRule | None:
        """Return the first rule that matches ``at`` + context and consume one trigger."""
        if not self.allow:
            return None
        if attempt is None:
            key = (at, step, str(kind or ""))
            attempt = self._attempts.get(key, 0) + 1
            self._attempts[key] = attempt
        for rule in self.rules:
            if rule.at != at:
                continue
            if not self._matches(rule, step=step, kind=kind, text=text, attempt=attempt):
                continue
            if rule.times and rule.used >= rule.times:
                continue
            if rule.chance is not None and rule.chance < 1.0:
                rng = random.Random(f"{self.seed}:{rule.id}:{step}:{attempt}:{rule.used}")
                if rng.random() >= rule.chance:
                    continue
            rule.used += 1
            return rule
        return None

    # -- behaviour helpers (consumed by the runner / regression harness) -----

    def apply_assert(self, real: bool, rule: InjectionRule) -> bool:
        behavior = rule.behavior_name
        if behavior == "force_false":
            return False
        if behavior == "force_true":
            return True
        if behavior == "timeout":
            return False
        return real

    def apply_fallback(self, runner: Any, llm_result: Any) -> InjectionRule | None:
        """Mutate ``llm_result`` according to a matching ``fallback`` rule (spec §6.4)."""
        if not isinstance(llm_result, dict):
            return None
        rule = self.match("fallback", step=getattr(runner, "step_no", None), kind="fallback")
        if rule is None:
            return None
        behavior = rule.behavior_name
        if behavior == "fail_immediately":
            llm_result["status"] = "failed"
            llm_result["message"] = "injected fallback failure"
        elif behavior == "complete_after":
            llm_result["status"] = "completed"
            k_raw = rule.inject.get("k", 1)
            try:
                k = max(1, int(k_raw))
            except (TypeError, ValueError):
                k = 1
            steps = list(llm_result.get("steps") or [])
            for index in range(k):
                steps.append(
                    {
                        "step": len(steps) + 1,
                        "actions": [
                            {"raw": f'say "injected fallback complete {index + 1}"', "ok": True}
                        ],
                    }
                )
            llm_result["steps"] = steps
            llm_result.setdefault("total_steps", len(steps))
        return rule


def build_engine(
    cfg: Any,
    routine_id: str = "",
    version: int = 0,
    *,
    rules: Sequence[InjectionRule | Mapping[str, Any]] | None = None,
    injection_file: str | Path | None = None,
    allow: bool | None = None,
) -> InjectionEngine:
    """Create an :class:`InjectionEngine` from config + explicit rules/file.

    ``cfg`` is either a :class:`RoutinesConfig` (uses ``cfg.test``) or a
    :class:`RoutinesTestConfig`-like object.
    """
    test_cfg = getattr(cfg, "test", cfg)
    allow_flag = bool(getattr(test_cfg, "allow_failure_injection", False)) if allow is None else bool(allow)
    parsed: list[InjectionRule] = []
    if rules:
        for index, item in enumerate(rules):
            if isinstance(item, InjectionRule):
                parsed.append(item)
            else:
                parsed.append(_parse_rule(item, index))
    elif injection_file:
        parsed = load_injection_file(injection_file)
    elif getattr(test_cfg, "injection_file", ""):
        parsed = load_injection_file(getattr(test_cfg, "injection_file"))
    seed = 0
    for rule in parsed:
        if rule.source.startswith("profile:"):
            try:
                seed = int(rule.source.split(":", 1)[1])
            except ValueError:
                seed = 0
            break
    return InjectionEngine(
        parsed,
        allow=allow_flag,
        routine_id=routine_id,
        version=version,
        seed=seed,
    )
