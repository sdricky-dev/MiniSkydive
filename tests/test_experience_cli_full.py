"""Tests for the remaining `experience` maintenance commands (spec v0.2 §10.1/§10.2/§10.4).

Covers `experience search / show / add / feedback / stats / doctor` plus the
loopback Admin API `POST /v1/experiences/{id}/feedback`.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from starlette.testclient import TestClient

from skydive_agent import cli
from skydive_agent.api.server import create_app
from skydive_agent.agent.runtime import SkyDiveRuntime
from skydive_agent.audio.asr import MockASR
from skydive_agent.config import AppConfig
from skydive_agent.context.experience_store import (
    ExperienceCard,
    ExperienceScope,
    ExperienceStats,
    ExperienceStore,
)

CARD_ID = "exp_20261222T170800_4a1b2c"
# The goal mentions the app so the scope hint ("Finder" on macOS) matches the card scope.
GOAL = "整理访达下载目录里的发票"


def _ts(minutes_ago: int = 30) -> str:
    return (datetime.now() - timedelta(minutes=minutes_ago)).strftime("%Y-%m-%d %H:%M:%S")


def _card(*, id: str = CARD_ID, kind: str = "success_playbook", confidence: float = 0.82) -> ExperienceCard:
    stamp = _ts()
    return ExperienceCard(
        id=id,
        kind=kind,  # type: ignore[arg-type]
        created_at=stamp,
        updated_at=stamp,
        goal_pattern=GOAL,
        aliases=["整理发票"],
        scope=ExperienceScope(apps=["Finder"], platform=""),
        playbook=["先 dry-run 列出映射，再逐条改名"],
        stats=ExperienceStats(
            seen=3,
            success_after_hint=1,
            contradictions=0,
            last_used=stamp,
            last_seen=stamp,
            confidence=confidence,
        ),
        status="active",
        source="rule",
    )


def _seed(tmp_path: Path, cards: list[ExperienceCard] | None = None) -> tuple[Path, Path]:
    runs = tmp_path / "runs"
    path = runs / "desktop" / "experiences" / "experiences.json"
    ExperienceStore(cards if cards is not None else [_card()], path=path).save()
    return runs, path


def _cli(capsys) -> Any:
    out = capsys.readouterr()
    assert out.err == "", out.err
    return json.loads(out.out)


# ---------------------------------------------------------------------------
# search
# ---------------------------------------------------------------------------


def test_cli_search_reports_hits_and_inject_preview(tmp_path: Path, capsys):
    runs, _ = _seed(tmp_path)
    code = cli.main(
        ["experience", "search", GOAL, "--runs-dir", str(runs), "--explain", "--json"]
    )
    assert code == 0
    data = _cli(capsys)["data"]
    assert data["query"] == GOAL
    assert data["total"] >= 1
    hit = data["items"][0]
    assert hit["id"] == CARD_ID
    assert hit["hit"]["experience_id"] == CARD_ID
    assert hit["hit"]["score"] > 0
    assert hit["hit"]["matched_by"]
    preview = data["inject_preview"]
    for key in (
        "candidates",
        "injected",
        "dropped_count",
        "dropped_from",
        "dropped_ids",
        "chars",
        "raw_chars",
        "truncated",
        "trimmed_card",
        "trimmed_chars",
    ):
        assert key in preview
    assert preview["candidates"] >= 1
    assert preview["chars"] <= 600
    assert data["store"].endswith("experiences.json")


def test_cli_search_human_output_shows_scores_and_preview(tmp_path: Path, capsys):
    runs, _ = _seed(tmp_path)
    code = cli.main(["experience", "search", GOAL, "--runs-dir", str(runs), "--color", "never"])
    assert code == 0
    out = capsys.readouterr().out
    assert CARD_ID in out
    assert "命中" in out
    assert "首步注入预览" in out


# ---------------------------------------------------------------------------
# show
# ---------------------------------------------------------------------------


def test_cli_show_returns_full_card_with_feedback_history(tmp_path: Path, capsys):
    runs, path = _seed(tmp_path)
    code = cli.main(["experience", "show", CARD_ID, "--runs-dir", str(runs), "--json"])
    assert code == 0
    data = _cli(capsys)["data"]
    assert data["card"]["id"] == CARD_ID
    assert data["card"]["playbook"]
    assert data["store"].endswith("experiences.json")
    assert data["last_feedback"] is None

    code = cli.main(
        ["experience", "feedback", CARD_ID, "--helpful", "--runs-dir", str(runs), "--json"]
    )
    assert code == 0
    _cli(capsys)

    code = cli.main(["experience", "show", CARD_ID, "--runs-dir", str(runs), "--json"])
    assert code == 0
    data = _cli(capsys)["data"]
    assert data["last_feedback"]["outcome"] == "helpful"


def test_cli_show_unknown_id_exits_1(tmp_path: Path, capsys):
    runs, _ = _seed(tmp_path)
    code = cli.main(["experience", "show", "exp_missing", "--runs-dir", str(runs), "--json"])
    assert code == 1
    err = json.loads(capsys.readouterr().err)["error"]
    assert err["code"] == "NOT_FOUND"
    assert "experience list" in err["hint"]


# ---------------------------------------------------------------------------
# add
# ---------------------------------------------------------------------------


def _payload(card_id: str = "exp_manual_001") -> dict[str, Any]:
    return {
        "id": card_id,
        "kind": "failure_lesson",
        "goal_pattern": "整理下载目录里的发票",
        "aliases": ["整理发票"],
        "scope": {"apps": ["Finder"], "platform": ""},
        "failure_lesson": "直接改名会覆盖同名文件，先检查目标是否存在",
        "do_not": ["不要用 mv 覆盖已有文件"],
        "stats": {"seen": 1, "confidence": 0.6},
    }


def test_cli_add_dry_run_validates_without_writing(tmp_path: Path, capsys):
    runs, path = _seed(tmp_path)
    before = path.read_text(encoding="utf-8")
    src = tmp_path / "card.json"
    src.write_text(json.dumps(_payload(), ensure_ascii=False), encoding="utf-8")

    code = cli.main(
        ["experience", "add", "--file", str(src), "--runs-dir", str(runs), "--dry-run", "--json"]
    )
    assert code == 0
    data = _cli(capsys)["data"]
    assert data["dry_run"] is True and data["created"] is False
    assert data["card"]["id"] == "exp_manual_001"
    assert data["card"]["source"] == "human"
    assert path.read_text(encoding="utf-8") == before


def test_cli_add_writes_card_and_audit(tmp_path: Path, capsys):
    runs, path = _seed(tmp_path)
    src = tmp_path / "card.json"
    src.write_text(json.dumps(_payload(), ensure_ascii=False), encoding="utf-8")

    code = cli.main(["experience", "add", "--file", str(src), "--runs-dir", str(runs), "--json"])
    assert code == 0
    data = _cli(capsys)["data"]
    assert data["created"] is True and data["dry_run"] is False

    store = ExperienceStore.from_file(path)
    card = store.get("exp_manual_001")
    assert card is not None
    assert card.kind == "failure_lesson"
    assert card.failure_lesson.startswith("直接改名会覆盖")
    audit = [
        json.loads(line)
        for line in (path.parent / "experience_events.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    assert audit[-1]["event"] == "experience.recorded"
    assert audit[-1]["id"] == "exp_manual_001"
    assert audit[-1]["actor"] == "cli"


def test_cli_add_rejects_invalid_card_with_field_and_hint(tmp_path: Path, capsys):
    runs, _ = _seed(tmp_path)
    src = tmp_path / "bad.json"
    src.write_text(
        json.dumps({"id": "exp_bad", "kind": "nope", "goal_pattern": GOAL}), encoding="utf-8"
    )

    code = cli.main(["experience", "add", "--file", str(src), "--runs-dir", str(runs), "--json"])
    assert code == 2
    err = json.loads(capsys.readouterr().err)["error"]
    assert err["code"] in ("SCHEMA_INVALID", "VALIDATION_ERROR")
    assert err["field"] in ("kind", "goal_pattern")
    assert err["hint"]


def test_cli_add_missing_file_exits_2(tmp_path: Path, capsys):
    runs, _ = _seed(tmp_path)
    code = cli.main(
        ["experience", "add", "--file", str(tmp_path / "nope.json"), "--runs-dir", str(runs), "--json"]
    )
    assert code == 2
    err = json.loads(capsys.readouterr().err)["error"]
    assert err["code"] in ("VALIDATION_ERROR", "USAGE_ERROR")
    assert "hint" in err and err["hint"]


# ---------------------------------------------------------------------------
# feedback (manual)
# ---------------------------------------------------------------------------


def test_cli_feedback_helpful_raises_confidence(tmp_path: Path, capsys):
    runs, path = _seed(tmp_path)
    code = cli.main(
        ["experience", "feedback", CARD_ID, "--helpful", "--note", "很有用", "--runs-dir", str(runs), "--json"]
    )
    assert code == 0
    data = _cli(capsys)["data"]
    assert data["outcome"] == "helpful"
    assert data["action"] == "success"
    assert data["delta_confidence"] == pytest.approx(0.10)
    card = ExperienceStore.from_file(path).get(CARD_ID)
    assert card.stats.success_after_hint == 2
    assert card.stats.confidence == pytest.approx(0.92)


def test_cli_feedback_wrong_twice_retires_the_card(tmp_path: Path, capsys):
    runs, path = _seed(tmp_path)
    for _ in range(2):
        code = cli.main(
            ["experience", "feedback", CARD_ID, "--wrong", "--runs-dir", str(runs), "--json"]
        )
        assert code == 0
        data = _cli(capsys)["data"]
    assert data["action"] == "retired"
    card = ExperienceStore.from_file(path).get(CARD_ID)
    assert card.status == "retired"
    assert card.stats.contradictions == 2
    assert card.stats.confidence == pytest.approx(0.42)


def test_cli_feedback_requires_helpful_or_wrong(tmp_path: Path, capsys):
    runs, _ = _seed(tmp_path)
    code = cli.main(["experience", "feedback", CARD_ID, "--runs-dir", str(runs), "--json"])
    assert code == 2
    err = json.loads(capsys.readouterr().err)["error"]
    assert err["code"] == "USAGE_ERROR"
    assert "--helpful" in err["hint"] and "--wrong" in err["hint"]


# ---------------------------------------------------------------------------
# stats / doctor
# ---------------------------------------------------------------------------


def test_cli_stats_summarizes_the_library(tmp_path: Path, capsys):
    runs, _ = _seed(tmp_path, [_card(), _card(id="exp_second", kind="preference", confidence=0.5)])
    code = cli.main(["experience", "stats", "--runs-dir", str(runs), "--json"])
    assert code == 0
    data = _cli(capsys)["data"]
    assert data["library_total"] == 2
    assert data["by_kind"]["success_playbook"] == 1
    assert data["by_kind"]["preference"] == 1
    assert data["by_status"]["active"] == 2
    assert data["avg_confidence"] == pytest.approx(0.66, abs=0.01)
    assert data["top_apps"][0]["app"] == "Finder"
    assert data["oldest"] and data["newest"]
    assert data["recorded_total"] == 0  # seeding writes the snapshot, not an audit entry


def test_cli_doctor_reports_healthy_store(tmp_path: Path, capsys):
    runs, path = _seed(tmp_path)
    code = cli.main(["experience", "doctor", "--runs-dir", str(runs), "--json"])
    assert code == 0
    data = _cli(capsys)["data"]
    assert data["summary"]["errors"] == 0
    ids = {c["id"] for c in data["checks"]}
    assert {"store_dir", "snapshot_json", "backup", "limits", "expiry"} <= ids
    assert all(c["severity"] in ("ok", "warn", "error") for c in data["checks"])


def test_cli_doctor_flags_corrupt_snapshot(tmp_path: Path, capsys):
    runs, path = _seed(tmp_path)
    path.write_text("{broken", encoding="utf-8")
    code = cli.main(["experience", "doctor", "--runs-dir", str(runs), "--json"])
    assert code == 0
    data = _cli(capsys)["data"]
    assert data["summary"]["errors"] >= 1
    broken = next(c for c in data["checks"] if c["id"] == "snapshot_json")
    assert broken["severity"] == "error"
    assert broken["hint"]
    # A read-only check must not rewrite or quarantine the file.
    assert path.read_text(encoding="utf-8") == "{broken"


def test_cli_doctor_human_output_is_readable(tmp_path: Path, capsys):
    runs, _ = _seed(tmp_path)
    code = cli.main(["experience", "doctor", "--runs-dir", str(runs), "--color", "never"])
    assert code == 0
    out = capsys.readouterr().out
    assert "经验库体检" in out
    assert "错误" in out or "警告" in out or "通过" in out


# ---------------------------------------------------------------------------
# Admin API feedback
# ---------------------------------------------------------------------------


def _api_client(tmp_path: Path) -> TestClient:
    cfg = AppConfig()
    cfg.context.runs_dir = str(tmp_path / "runs")
    cfg.context.restore_recent_memory = False
    cfg.agent.dry_run = True
    cfg.agent.auto_capture_screen = False
    rt = SkyDiveRuntime(cfg, llm=_StubLLM(), asr=MockASR())
    return TestClient(create_app(runtime=rt))


class _StubLLM:
    last_usage: dict[str, Any] = {}
    last_ttft_ms: float | None = 2.0

    async def stream_fast_action(self, messages: list[dict[str, Any]]):
        yield 'say "ok"\ndone "ok"\n'

    async def reflect_low_thinking(self, messages: list[dict[str, Any]]):
        from skydive_agent.llm.client import LLMCallResult

        return LLMCallResult(
            content='{"task_completed": true, "should_continue": false, "next_action_plan": ""}'
        )

    async def aclose(self) -> None:
        return None


def test_admin_api_feedback_endpoint(tmp_path: Path):
    _, path = _seed(tmp_path)
    with _api_client(tmp_path) as client:
        r = client.post(f"/v1/experiences/{CARD_ID}/feedback", json={"outcome": "helpful"})
        assert r.status_code == 200
        data = r.json()["data"]
        assert data["outcome"] == "helpful"
        assert data["action"] == "success"
        assert data["delta_confidence"] == pytest.approx(0.10)
        assert data["card"]["stats"]["success_after_hint"] == 2

        raw_after_helpful = path.read_text(encoding="utf-8")
        audit_path = path.parent / "experience_events.jsonl"
        audit_after_helpful = audit_path.read_text(encoding="utf-8")

        # `outcome` is a required, enum-constrained field: unsupported and missing
        # values both fail with the exact field/message/hint and leave disk untouched.
        bad = client.post(f"/v1/experiences/{CARD_ID}/feedback", json={"outcome": "whatever"})
        assert bad.status_code == 400
        err = bad.json()["error"]
        assert err["code"] == "VALIDATION_ERROR"
        assert err["field"] == "outcome"
        assert "whatever" in err["message"] and "不受支持" in err["message"]
        assert "helpful" in err["hint"] and "wrong" in err["hint"]

        missing_outcome = client.post(f"/v1/experiences/{CARD_ID}/feedback", json={})
        assert missing_outcome.status_code == 400
        err = missing_outcome.json()["error"]
        assert err["code"] == "VALIDATION_ERROR"
        assert err["field"] == "outcome"
        assert "不受支持" in err["message"]
        assert "helpful" in err["hint"] and "wrong" in err["hint"]

        assert path.read_text(encoding="utf-8") == raw_after_helpful
        assert audit_path.read_text(encoding="utf-8") == audit_after_helpful

        missing = client.post("/v1/experiences/exp_nope/feedback", json={"outcome": "helpful"})
        assert missing.status_code == 404
        assert missing.json()["error"]["code"] == "NOT_FOUND"
