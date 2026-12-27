"""Tests for experience redaction (spec §5.5 / §7.5, E9).

Covers:

* ``redact_text``  — heuristic secrets (password / OTP / bank card / API key / token),
  configured ``redact_patterns`` and literal secret-slot values;
* ``redact_card``  — scrubs card text fields and records ``redaction.applied`` + field paths;
* extractor       — secret slot values never leak into the stored card;
* injection block — configured patterns are re-applied before rendering;
* add / import    — cards are scrubbed before they enter the store.
"""
from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

import pytest

from skydive_agent.agent.experience_extractor import ExperienceExtractor, RunSegment
from skydive_agent.config import ExperienceConfig
from skydive_agent.context.experience_inject import build_inject_block
from skydive_agent.context.experience_maintenance import add_experience, export_experiences, import_experiences
from skydive_agent.context.experience_store import (
    ExperienceCard,
    ExperienceEvidence,
    ExperienceScope,
    ExperienceStats,
    ExperienceStore,
    redact_card,
    redact_text,
)
from skydive_agent.types import ActionCommand, ActionResult

CANARY = "CANARY-SECRET-42"


def _action(verb: str, args: dict | None = None, *, ok: bool = True) -> ActionResult:
    raw_line = f"{verb} " + " ".join(str(v) for v in (args or {}).values())
    return ActionResult(
        command=ActionCommand(verb=verb, args=dict(args or {}), raw=raw_line),
        ok=ok,
        error=None if ok else "boom",
        elapsed_ms=5.0,
        simulated=False,
    )


def _card(
    *,
    id: str = "exp_redact",
    goal: str = "打开{app}",
    playbook: list[str] | None = None,
    failure_lesson: str = "",
    preconditions: str = "",
    aliases: list[str] | None = None,
    do_not: list[str] | None = None,
    confidence: float = 0.82,
) -> ExperienceCard:
    stamp = "2026-12-20 12:00:00"
    return ExperienceCard(
        id=id,
        kind="success_playbook",
        created_at=stamp,
        updated_at=stamp,
        goal_pattern=goal,
        aliases=list(aliases or []),
        scope=ExperienceScope(apps=["Finder"]),
        preconditions=preconditions,
        playbook=list(playbook if playbook is not None else ["先 dry-run 列出映射"]),
        failure_lesson=failure_lesson,
        do_not=list(do_not or []),
        evidence=ExperienceEvidence(trace_ref="traces/t1.json", events_idx=[1, 2], frames=["f1.png"]),
        stats=ExperienceStats(
            seen=2,
            success_after_hint=0,
            contradictions=0,
            last_used=stamp,
            last_seen=stamp,
            confidence=confidence,
        ),
        status="active",
        source="rule",
    )


# ---------------------------------------------------------------------------
# redact_text / redact_card
# ---------------------------------------------------------------------------


def test_redact_text_masks_password_otp_bank_and_keys():
    text = (
        "登录密码：hunter2 验证码是 123456 卡号 6222 0212 3456 7890 "
        "token=sk-abcdefghijklmnop1234 Bearer abcdefgh12345678"
    )
    masked, changed = redact_text(text)
    assert changed is True
    for secret in ("hunter2", "123456", "6222 0212 3456 7890", "sk-abcdefghijklmnop1234", "abcdefgh12345678"):
        assert secret not in masked, secret
    assert "***" in masked


def test_redact_text_applies_config_patterns_and_literal_secrets():
    masked, changed = redact_text(
        "canary CANARY-1234 and my raw value hunter2",
        patterns=[r"CANARY-[A-Z0-9]+"],
        secrets=["hunter2"],
    )
    assert changed is True
    assert "CANARY-1234" not in masked
    assert "hunter2" not in masked
    assert masked.count("***") == 2


def test_redact_text_leaves_plain_text_unchanged():
    text = "打开访达并整理下载目录里的发票"
    assert redact_text(text) == (text, False)
    # invalid user regex is ignored instead of raising
    assert redact_text("普通文本", patterns=["([unclosed"]) == ("普通文本", False)


def test_redact_card_records_applied_fields_without_mutating_original():
    card = _card(
        goal="登录密码：hunter2 后打开银行",
        playbook=["输入验证码 123456", "点确认"],
        failure_lesson="token=sk-abcdefghijklmnop1234 失效",
        aliases=["我的卡号 6222 0212 3456 7890"],
        do_not=["不要说出密码"],
    )
    cleaned, fields = redact_card(card)

    assert "goal_pattern" in fields
    assert "playbook[0]" in fields
    assert "failure_lesson" in fields
    assert "aliases[0]" in fields
    assert "playbook[1]" not in fields
    assert cleaned.redaction.applied is True
    assert set(fields).issubset(set(cleaned.redaction.fields))
    joined = " ".join([cleaned.goal_pattern, *cleaned.playbook, cleaned.failure_lesson, *cleaned.aliases])
    for secret in ("hunter2", "123456", "sk-abcdefghijklmnop1234", "6222 0212 3456 7890"):
        assert secret not in joined
    # original model is untouched (returns a copy)
    assert "hunter2" in card.goal_pattern
    assert card.redaction.fields == []


def test_redact_card_uses_configured_patterns():
    cfg = ExperienceConfig(redact_patterns=[r"CANARY-[A-Z0-9]+"])
    card = _card(playbook=[f"使用 {CANARY} 登录"])
    cleaned, fields = redact_card(card, config=cfg)
    assert fields == ["playbook[0]"]
    assert CANARY not in cleaned.playbook[0]
    assert "***" in cleaned.playbook[0]


# ---------------------------------------------------------------------------
# extractor: secret slot values never leak
# ---------------------------------------------------------------------------


def test_extractor_redacts_secret_slot_values_from_every_summary(tmp_path: Path):
    store = ExperienceStore([], path=tmp_path / "runs" / "desktop" / "experiences" / "experiences.json")
    extractor = ExperienceExtractor(store, config=ExperienceConfig())
    segment = RunSegment(
        goal="打开终端并设置环境变量",
        source="text",
        actions=[
            _action("type", {"text": CANARY, "secret": True}),
            _action("type", {"text": CANARY}),
            _action("bash", {"command": f"echo {CANARY}"}),
        ],
        task_completed=True,
        final_status="completed",
        plan="",
        platform="macos",
        app_hints=("Terminal",),
        events_idx=(1, 9),
    )

    result = extractor.extract(segment)

    assert result.recorded is True
    stored = store.get(result.card_id)
    assert stored is not None
    dumped = json.dumps(stored.model_dump(by_alias=True, mode="json"), ensure_ascii=False)
    assert CANARY not in dumped
    assert stored.redaction.applied is True
    assert stored.redaction.fields


# ---------------------------------------------------------------------------
# injection: re-redact before rendering
# ---------------------------------------------------------------------------


def test_injection_block_redacts_configured_patterns_before_rendering():
    cfg = ExperienceConfig(redact_patterns=[r"CANARY-[A-Z0-9]+"])
    card = _card(playbook=[f"先输入 {CANARY} 再确认"])
    result = build_inject_block([card], cfg)
    assert result.text
    assert CANARY not in result.text
    assert "***" in result.text
    assert result.chars <= cfg.max_inject_chars


def test_injection_block_redacts_heuristic_secrets_already_in_card():
    card = _card(playbook=["登录密码：hunter2 后点确认"])
    result = build_inject_block([card], ExperienceConfig())
    assert "hunter2" not in result.text
    assert "***" in result.text


# ---------------------------------------------------------------------------
# add / import scrub before writing
# ---------------------------------------------------------------------------


def test_add_experience_scrubs_payload_before_store(tmp_path: Path):
    target = tmp_path / "runs" / "desktop" / "experiences" / "experiences.json"
    payload = {
        "id": "exp_human",
        "kind": "failure_lesson",
        "goal_pattern": "登录{app}",
        "failure_lesson": "登录密码：hunter2 已过期，验证码 123456 需重发",
    }
    result = add_experience(target, payload, config=ExperienceConfig())
    lesson = result["card"]["failure_lesson"]
    assert "hunter2" not in lesson and "123456" not in lesson
    assert result["card"]["redaction"]["applied"] is True


def test_import_scrubs_incoming_cards(tmp_path: Path):
    src_path = tmp_path / "src" / "runs" / "desktop" / "experiences" / "experiences.json"
    store = ExperienceStore(
        [_card(id="exp_src", playbook=[f"先输入 {CANARY} 再确认"])],
        path=src_path,
    )
    store.save()
    export_file = tmp_path / "export.json"
    export_experiences(src_path, export_file, config=ExperienceConfig())
    target = tmp_path / "dst" / "runs" / "desktop" / "experiences" / "experiences.json"

    import_experiences(
        target,
        export_file,
        config=ExperienceConfig(redact_patterns=[r"CANARY-[A-Z0-9]+"]),
    )
    imported = ExperienceStore.from_file(target, config=ExperienceConfig())
    card = imported.get("exp_src")
    assert card is not None
    assert CANARY not in json.dumps(card.model_dump(by_alias=True, mode="json"), ensure_ascii=False)
    assert card.redaction.applied is True
