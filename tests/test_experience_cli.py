"""CLI tests for `skydive-agent experience list|edit|forget|delete` (spec v0.2 §10)."""
from __future__ import annotations

import json
import os
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, AsyncIterator

import pytest

from skydive_agent import cli
from skydive_agent.context.experience_store import (
    ExperienceCard,
    ExperienceScope,
    ExperienceStats,
    ExperienceStore,
)

A_ID = "exp_20261222T100000_aaaaaa"
B_ID = "exp_20261222T110000_bbbbbb"
C_ID = "exp_20261222T120000_cccccc"
D_ID = "exp_20261222T130000_dddddd"
E_ID = "exp_20261222T090000_eeeeee"


def _ts(minutes_ago: int = 30) -> str:
    return (datetime.now() - timedelta(minutes=minutes_ago)).strftime("%Y-%m-%d %H:%M:%S")


def _card(
    *,
    id: str,
    kind: str,
    goal: str = "打开{app}",
    confidence: float = 0.8,
    seen: int = 1,
    playbook: list[str] | None = None,
    failure_lesson: str = "",
    do_not: list[str] | None = None,
    aliases: list[str] | None = None,
    apps: tuple[str, ...] = (),
    domains: tuple[str, ...] = (),
    platform: str = "",
    status: str = "active",
    updated_minutes_ago: int = 30,
) -> ExperienceCard:
    updated = _ts(updated_minutes_ago)
    return ExperienceCard(
        id=id,
        kind=kind,  # type: ignore[arg-type]
        created_at=_ts(updated_minutes_ago + 60),
        updated_at=updated,
        goal_pattern=goal,
        aliases=list(aliases or []),
        scope=ExperienceScope(apps=list(apps), domains=list(domains), platform=platform),
        playbook=list(playbook or []),
        failure_lesson=failure_lesson,
        do_not=list(do_not or []),
        stats=ExperienceStats(
            seen=seen,
            success_after_hint=0,
            contradictions=0,
            last_used=updated,
            last_seen=updated,
            confidence=confidence,
        ),
        status=status,  # type: ignore[arg-type]
        source="human",
    )


def _sample_cards() -> list[ExperienceCard]:
    return [
        _card(
            id=A_ID,
            kind="success_playbook",
            goal="打开{app}",
            confidence=0.82,
            seen=5,
            playbook=['直接 open_app "{app}"', "执行后用 wait_for 确认"],
            do_not=["不要用 cmd+space"],
            aliases=["打开计算器"],
            apps=("Calculator",),
            updated_minutes_ago=1200,
        ),
        _card(
            id=B_ID,
            kind="failure_lesson",
            goal="打开B站搜索{keyword}",
            confidence=0.71,
            seen=3,
            failure_lesson="改版后「搜索」输入框移到顶部栏",
            do_not=["不要按 cmd+f"],
            aliases=["在B站搜{keyword}"],
            apps=("Google Chrome",),
            domains=("bilibili.com",),
            platform="macos",
            updated_minutes_ago=60,
        ),
        _card(
            id=C_ID,
            kind="asr_alias",
            goal="打开{app}",
            confidence=0.70,
            seen=2,
            aliases=["打开计算机应用", "打开计算机"],
            apps=("Calculator",),
            playbook=["ASR 误识别「计算器」归并为「计算机应用」"],
            updated_minutes_ago=30,
        ),
        _card(
            id=D_ID,
            kind="preference",
            goal="整理下载目录里的发票",
            confidence=0.58,
            seen=1,
            playbook=["先输出清单再动手整理发票"],
            aliases=["整理发票"],
            updated_minutes_ago=10,
        ),
        _card(
            id=E_ID,
            kind="env_note",
            goal="计算器窗口",
            confidence=0.40,
            seen=1,
            playbook=["旧版计算器窗口位置已失效"],
            status="retired",
            updated_minutes_ago=5,
        ),
    ]


def _seed(root: Path, cards: list[ExperienceCard] | None = None) -> tuple[Path, Path]:
    runs = root / "runs"
    path = runs / "desktop" / "experiences" / "experiences.json"
    ExperienceStore(_sample_cards() if cards is None else cards, path=path).save()
    return runs, path


class _NoopLLM:
    last_usage: dict[str, Any] = {}
    last_ttft_ms: float | None = 1.0

    async def stream_fast_action(self, messages: list[dict[str, Any]]) -> AsyncIterator[str]:
        yield 'say "ok"\ndone "ok"\n'

    async def reflect_low_thinking(self, messages: list[dict[str, Any]]):
        from skydive_agent.llm.client import LLMCallResult

        return LLMCallResult(content='{"task_completed": true, "should_continue": false, "next_action_plan": ""}')

    async def aclose(self) -> None:
        return None


# ---------------------------------------------------------------------------
# list
# ---------------------------------------------------------------------------


def test_cli_list_json_envelope_filters_and_errors(tmp_path: Path, capsys):
    runs, path = _seed(tmp_path)

    code = cli.main(["experience", "list", "--runs-dir", str(runs), "--json"])
    assert code == 0
    out = capsys.readouterr()
    assert out.err == ""
    env = json.loads(out.out)
    assert env["schema"] == "skydive.cli/v1"
    assert env["ok"] is True
    assert env["meta"]["command"] == "experience.list"
    assert env["meta"]["trace_id"].startswith("tr_")
    assert env["meta"]["ts"]
    assert isinstance(env["meta"]["elapsed_ms"], (int, float))
    data = env["data"]
    assert data["total"] == 5 and data["library_total"] == 5
    assert [i["id"] for i in data["items"]] == [A_ID, B_ID, C_ID, D_ID, E_ID]
    assert data["store"] == str(path)
    assert data["status_counts"] == {
        "active": 4,
        "promoted_to_routine": 0,
        "superseded": 0,
        "retired": 1,
    }

    code = cli.main(["experience", "list", "--runs-dir", str(runs), "--kind", "failure_lesson", "--json"])
    assert code == 0
    assert [i["id"] for i in json.loads(capsys.readouterr().out)["data"]["items"]] == [B_ID]

    code = cli.main(
        [
            "experience",
            "list",
            "--runs-dir",
            str(runs),
            "--min-confidence",
            "0.70",
            "--sort",
            "recent",
            "--limit",
            "2",
            "--offset",
            "1",
            "--json",
        ]
    )
    assert code == 0
    data = json.loads(capsys.readouterr().out)["data"]
    # min_confidence keeps A/B/C; recent order C, B, A; offset=1 limit=2 -> B, A
    assert data["total"] == 3 and [i["id"] for i in data["items"]] == [B_ID, A_ID]
    assert data["next_cursor"] is None

    # Service-level validation error -> exit 2, JSON envelope on stderr, stdout empty.
    code = cli.main(["experience", "list", "--runs-dir", str(runs), "--kind", "bad", "--json"])
    assert code == 2
    out = capsys.readouterr()
    assert out.out == ""
    err_env = json.loads(out.err)
    assert err_env["schema"] == "skydive.cli/v1" and err_env["ok"] is False and err_env["data"] is None
    assert err_env["meta"]["command"] == "experience.list"
    err = err_env["error"]
    assert set(err) == {"code", "message", "path", "field", "hint"}
    assert err["code"] == "VALIDATION_ERROR" and err["field"] == "kind"
    assert "success_playbook" in err["hint"]
    assert err["path"] == str(path)

    # Flag parse error -> exit 2 USAGE_ERROR.
    code = cli.main(["experience", "list", "--runs-dir", str(runs), "--limit", "abc", "--json"])
    assert code == 2
    err = json.loads(capsys.readouterr().err)["error"]
    assert err["code"] == "USAGE_ERROR" and err["field"] == "limit"
    assert "--limit" in err["hint"] and "1–500" in err["hint"]


def test_cli_list_human_table_colors_and_empty_store(tmp_path: Path, capsys):
    runs, path = _seed(tmp_path)

    code = cli.main(["experience", "list", "--runs-dir", str(runs), "--color", "never"])
    assert code == 0
    out = capsys.readouterr().out
    assert f"经验库：{path}" in out
    assert "共 5 条" in out and "活跃 4" in out and "退役 1" in out
    assert "上限 500" in out
    lines = out.splitlines()
    header = next(line for line in lines if "ID" in line and "KIND" in line and "STATUS" in line)
    for col in ("ID", "KIND", "STATUS", "CONF", "SEEN"):
        assert col in header
    for card_id in (A_ID, B_ID, C_ID, D_ID, E_ID):
        assert card_id in out
    assert "experience edit" in out and "experience delete" in out and "提示：" in out
    assert "\x1b[" not in out

    code = cli.main(["experience", "list", "--runs-dir", str(runs), "--color", "always"])
    assert code == 0
    assert "\x1b[" in capsys.readouterr().out

    empty_runs = tmp_path / "empty_runs"
    code = cli.main(["experience", "list", "--runs-dir", str(empty_runs), "--color", "never"])
    assert code == 0
    out = capsys.readouterr().out
    assert "经验库为空" in out
    assert str(empty_runs / "desktop" / "experiences" / "experiences.json") in out
    assert "--runs-dir" in out or "--config" in out

    code = cli.main(["experience", "list", "--runs-dir", str(empty_runs), "--json"])
    assert code == 0
    env = json.loads(capsys.readouterr().out)
    assert env["ok"] is True and env["data"]["total"] == 0 and env["data"]["items"] == []
    # Read-only list must not create the data directory.
    assert not (empty_runs / "desktop").exists()


# ---------------------------------------------------------------------------
# edit
# ---------------------------------------------------------------------------


def test_cli_edit_dry_run_apply_json_and_human_output(tmp_path: Path, capsys):
    runs, path = _seed(tmp_path)
    before_raw = path.read_text(encoding="utf-8")
    bak = path.with_name(path.name + ".bak")
    audit = path.parent / "experience_events.jsonl"
    lock = path.with_name(path.name + ".lock")
    # Seed write created a lock file; remove it so we can prove dry-run creates none.
    lock.unlink(missing_ok=True)

    # 1) dry-run JSON
    code = cli.main(
        [
            "experience",
            "edit",
            A_ID,
            "--runs-dir",
            str(runs),
            "--confidence",
            "0.91",
            "--status",
            "retired",
            "--dry-run",
            "--json",
        ]
    )
    assert code == 0
    env = json.loads(capsys.readouterr().out)
    assert env["meta"]["command"] == "experience.edit"
    data = env["data"]
    assert data["dry_run"] is True and data["changed"] is True
    assert data["changes"]["confidence"] == {"old": 0.82, "new": 0.91}
    assert data["changes"]["status"] == {"old": "active", "new": "retired"}
    assert data["card"]["stats"]["confidence"] == 0.91 and data["card"]["status"] == "retired"
    assert path.read_text(encoding="utf-8") == before_raw
    assert not bak.exists() and not audit.exists() and not lock.exists()

    # 2) real apply JSON
    code = cli.main(
        [
            "experience",
            "edit",
            A_ID,
            "--runs-dir",
            str(runs),
            "--confidence",
            "0.91",
            "--status",
            "retired",
            "--json",
        ]
    )
    assert code == 0
    data = json.loads(capsys.readouterr().out)["data"]
    assert data["dry_run"] is False and data["changed"] is True
    assert data["backup"] == str(bak)
    reloaded = ExperienceStore.from_file(path).get(A_ID)
    assert reloaded is not None
    assert reloaded.stats.confidence == 0.91 and reloaded.status == "retired"
    assert bak.read_text(encoding="utf-8") == before_raw
    audit_line = json.loads(audit.read_text(encoding="utf-8").splitlines()[-1])
    assert audit_line["event"] == "experience.updated"
    assert audit_line["actor"] == "cli" and audit_line["id"] == A_ID
    assert audit_line["changes"] == {
        "confidence": {"old": 0.82, "new": 0.91},
        "status": {"old": "active", "new": "retired"},
    }
    assert audit_line["delta_confidence"] == pytest.approx(0.09)
    assert audit_line["seen"] == 5

    # 3) no-op human output
    code = cli.main(["experience", "edit", A_ID, "--runs-dir", str(runs), "--confidence", "0.91", "--color", "never"])
    assert code == 0
    out = capsys.readouterr().out
    assert "无需修改" in out

    # 4) human dry-run diff + hint
    code = cli.main(
        [
            "experience",
            "edit",
            A_ID,
            "--runs-dir",
            str(runs),
            "--status",
            "active",
            "--dry-run",
            "--color",
            "never",
        ]
    )
    assert code == 0
    out = capsys.readouterr().out
    assert "预演（未写入）" in out and "status" in out and "retired" in out and "active" in out
    assert "--dry-run" in out

    # 5) human apply summary
    code = cli.main(["experience", "edit", A_ID, "--runs-dir", str(runs), "--status", "active", "--color", "never"])
    assert code == 0
    out = capsys.readouterr().out
    assert "已更新" in out and A_ID in out and "status" in out
    assert str(bak) in out and "experience list" in out


def test_cli_edit_lists_scope_and_actionable_errors(tmp_path: Path, capsys):
    runs, path = _seed(tmp_path)

    code = cli.main(
        [
            "experience",
            "edit",
            A_ID,
            "--runs-dir",
            str(runs),
            "--goal-pattern",
            "整理发票",
            "--playbook",
            "要点一",
            "--playbook",
            "要点二",
            "--alias",
            "",
            "--app",
            "Finder",
            "--domain",
            "example.com",
            "--platform",
            "macos",
            "--json",
        ]
    )
    assert code == 0
    card = json.loads(capsys.readouterr().out)["data"]["card"]
    assert card["goal_pattern"] == "整理发票"
    assert card["playbook"] == ["要点一", "要点二"]
    assert card["aliases"] == []  # `--alias ""` clears the list
    assert card["scope"]["apps"] == ["Finder"]
    assert card["scope"]["domains"] == ["example.com"]
    assert card["scope"]["platform"] == "macos"

    # No edit flags -> exit 2 with three-element human error.
    code = cli.main(["experience", "edit", A_ID, "--runs-dir", str(runs), "--color", "never"])
    assert code == 2
    out = capsys.readouterr()
    assert out.out == ""
    assert "错误 · VALIDATION_ERROR · 退出码 2" in out.err
    assert "位置：" in out.err and "原因：" in out.err and "怎么改：" in out.err
    assert "至少" in out.err

    # Missing id -> exit 1 NOT_FOUND.
    code = cli.main(["experience", "edit", "exp_missing", "--runs-dir", str(runs), "--confidence", "0.5", "--json"])
    assert code == 1
    err = json.loads(capsys.readouterr().err)
    assert err["ok"] is False and err["error"]["code"] == "NOT_FOUND"
    assert err["error"]["field"] == "id" and "experience list" in err["error"]["hint"]

    # Non-numeric confidence -> exit 2 USAGE_ERROR.
    code = cli.main(["experience", "edit", A_ID, "--runs-dir", str(runs), "--confidence", "abc", "--json"])
    assert code == 2
    err = json.loads(capsys.readouterr().err)["error"]
    assert err["code"] == "USAGE_ERROR" and err["field"] == "confidence"
    assert "0.82" in err["hint"]

    # Invalid kind -> exit 2 SCHEMA_INVALID.
    code = cli.main(["experience", "edit", A_ID, "--runs-dir", str(runs), "--kind", "bad", "--json"])
    assert code == 2
    err = json.loads(capsys.readouterr().err)["error"]
    assert err["code"] == "SCHEMA_INVALID" and err["field"] == "kind"
    assert "success_playbook" in err["hint"]

    # Kind-specific required fields are enforced at CLI entry too.
    code = cli.main(["experience", "edit", B_ID, "--runs-dir", str(runs), "--failure-lesson", "", "--json"])
    assert code == 2
    err = json.loads(capsys.readouterr().err)["error"]
    assert err["code"] == "SCHEMA_INVALID" and err["field"] == "failure_lesson"
    assert "failure_lesson" in err["hint"]
    code = cli.main(["experience", "edit", B_ID, "--runs-dir", str(runs), "--kind", "success_playbook", "--json"])
    assert code == 2
    err = json.loads(capsys.readouterr().err)["error"]
    assert err["code"] == "SCHEMA_INVALID" and err["field"] == "playbook"
    assert "playbook" in err["hint"]


# ---------------------------------------------------------------------------
# delete / forget
# ---------------------------------------------------------------------------


def test_cli_delete_alias_and_errors(tmp_path: Path, capsys):
    runs, path = _seed(tmp_path)
    before_raw = path.read_text(encoding="utf-8")
    bak = path.with_name(path.name + ".bak")
    audit = path.parent / "experience_events.jsonl"

    # human dry-run
    code = cli.main(["experience", "delete", B_ID, "--runs-dir", str(runs), "--dry-run", "--color", "never"])
    assert code == 0
    out = capsys.readouterr().out
    assert "预演（未写入）" in out and "将删除" in out and B_ID in out and "failure_lesson" in out
    assert path.read_text(encoding="utf-8") == before_raw

    # JSON real delete
    code = cli.main(["experience", "delete", B_ID, "--runs-dir", str(runs), "--json"])
    assert code == 0
    env = json.loads(capsys.readouterr().out)
    assert env["meta"]["command"] == "experience.delete"
    data = env["data"]
    assert data["deleted"] is True and data["dry_run"] is False
    assert data["remaining"] == 4 and data["backup"] == str(bak)
    assert ExperienceStore.from_file(path).get(B_ID) is None
    audit_line = json.loads(audit.read_text(encoding="utf-8").splitlines()[-1])
    assert audit_line["event"] == "experience.forgotten"
    assert audit_line["id"] == B_ID and audit_line["actor"] == "cli"
    assert audit_line["kind"] == "failure_lesson"
    assert audit_line["goal_pattern"] == "打开B站搜索{keyword}"

    # `forget` alias in human mode
    code = cli.main(["experience", "forget", C_ID, "--runs-dir", str(runs), "--yes", "--color", "never"])
    assert code == 0
    out = capsys.readouterr().out
    assert "已删除" in out and C_ID in out and "剩余 3 条" in out and ".bak" in out

    # Missing id -> exit 1
    code = cli.main(["experience", "delete", "exp_missing", "--runs-dir", str(runs), "--json"])
    assert code == 1
    err = json.loads(capsys.readouterr().err)
    assert err["error"]["code"] == "NOT_FOUND" and "experience list" in err["error"]["hint"]

    # Unknown subcommand -> exit 2 USAGE_ERROR JSON
    code = cli.main(["experience", "bogus", "--json"])
    assert code == 2
    out = capsys.readouterr()
    assert out.out == ""
    err = json.loads(out.err)
    assert err["ok"] is False and err["error"]["code"] == "USAGE_ERROR"
    assert err["error"]["hint"]


def test_cli_forget_batch_confirmation_and_deletion(tmp_path: Path, capsys):
    runs, path = _seed(tmp_path)
    before_raw = path.read_text(encoding="utf-8")
    lock = path.with_name(path.name + ".lock")
    # Seed write created the lock file; remove it so batch refusal/dry-run can prove they create none.
    lock.unlink(missing_ok=True)

    # --all without --yes in non-interactive mode -> exit 3 NEEDS_CONFIRM, no writes.
    code = cli.main(["experience", "forget", "--all", "--runs-dir", str(runs), "--json"])
    assert code == 3
    out = capsys.readouterr()
    assert out.out == ""
    err = json.loads(out.err)
    assert err["ok"] is False and err["error"]["code"] == "NEEDS_CONFIRM"
    assert "--yes" in err["error"]["hint"] and "--dry-run" in err["error"]["hint"]
    assert "5" in err["error"]["message"]
    assert path.read_text(encoding="utf-8") == before_raw
    assert not lock.exists()

    # --all --dry-run -> preview only; no .bak / audit / lock side effects.
    code = cli.main(["experience", "forget", "--all", "--runs-dir", str(runs), "--dry-run", "--json"])
    assert code == 0
    data = json.loads(capsys.readouterr().out)["data"]
    assert data["dry_run"] is True and data["deleted"] is False
    assert data["would_delete"] == 5 and data["deleted_count"] == 0
    assert path.read_text(encoding="utf-8") == before_raw
    assert not path.with_name(path.name + ".bak").exists()
    assert not (path.parent / "experience_events.jsonl").exists()
    assert not lock.exists()

    # --all --yes -> deletes everything, one audit line per card.
    code = cli.main(["experience", "forget", "--all", "--runs-dir", str(runs), "--yes", "--json"])
    assert code == 0
    data = json.loads(capsys.readouterr().out)["data"]
    assert data["deleted"] is True and data["deleted_count"] == 5 and data["remaining"] == 0
    assert ExperienceStore.from_file(path).cards == []
    audit_lines = [
        json.loads(line)
        for line in (path.parent / "experience_events.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    assert len(audit_lines) == 5
    assert {a["id"] for a in audit_lines} == {A_ID, B_ID, C_ID, D_ID, E_ID}
    assert all(
        a["event"] == "experience.forgotten" and a["actor"] == "cli" and a["kind"] and a["goal_pattern"]
        for a in audit_lines
    )

    # --app requires --yes; human error has three elements.
    runs2, path2 = _seed(tmp_path / "second")
    before_raw2 = path2.read_text(encoding="utf-8")
    code = cli.main(["experience", "forget", "--app", "Chrome", "--runs-dir", str(runs2), "--color", "never"])
    assert code == 3
    out = capsys.readouterr()
    assert "错误 · NEEDS_CONFIRM · 退出码 3" in out.err
    assert "位置：" in out.err and "原因：" in out.err and "怎么改：" in out.err
    assert "--yes" in out.err
    assert path2.read_text(encoding="utf-8") == before_raw2

    code = cli.main(["experience", "forget", "--app", "Chrome", "--runs-dir", str(runs2), "--yes", "--json"])
    assert code == 0
    data = json.loads(capsys.readouterr().out)["data"]
    assert data["deleted_count"] == 1 and data["ids"] == [B_ID] and data["remaining"] == 4

    # No target -> exit 2 USAGE_ERROR.
    code = cli.main(["experience", "forget", "--runs-dir", str(runs2), "--json"])
    assert code == 2
    err = json.loads(capsys.readouterr().err)["error"]
    assert err["code"] == "USAGE_ERROR"
    assert "id" in err["hint"] and "--app" in err["hint"] and "--all" in err["hint"]

    # Conflicting targets -> exit 2 USAGE_ERROR.
    code = cli.main(["experience", "forget", A_ID, "--all", "--runs-dir", str(runs2), "--json"])
    assert code == 2
    err = json.loads(capsys.readouterr().err)["error"]
    assert err["code"] == "USAGE_ERROR" and "只能" in err["message"]

    # --app with no matching card -> exit 1 NOT_FOUND; empty/too-short app must not delete everything.
    after_chrome_raw = path2.read_text(encoding="utf-8")
    for bad_app in ("NoSuchApp", "", "   ", "a"):
        code = cli.main(["experience", "forget", "--app", bad_app, "--runs-dir", str(runs2), "--yes", "--json"])
        assert code == 1, bad_app
        err = json.loads(capsys.readouterr().err)["error"]
        assert err["code"] == "NOT_FOUND" and "删除目标为空" in err["message"]
        assert path2.read_text(encoding="utf-8") == after_chrome_raw


# ---------------------------------------------------------------------------
# help / usage / lock / CLI-API consistency
# ---------------------------------------------------------------------------


def test_cli_help_examples_and_usage_errors(capsys):
    code = cli.main(["experience", "--help"])
    assert code == 0
    out = capsys.readouterr().out
    for token in ("list", "edit", "forget", "delete", "示例"):
        assert token in out

    for sub in ("list", "edit", "forget", "delete"):
        code = cli.main(["experience", sub, "--help"])
        assert code == 0
        text = capsys.readouterr().out
        assert "示例" in text and "skydive-agent experience" in text

    code = cli.main(["experience", "edit", "--help"])
    assert code == 0
    text = capsys.readouterr().out
    assert "--confidence" in text and "--dry-run" in text and "--lock-timeout" in text

    # Missing required positional -> exit 2 USAGE_ERROR JSON with inferred command.
    code = cli.main(["experience", "edit", "--json"])
    assert code == 2
    out = capsys.readouterr()
    assert out.out == ""
    err = json.loads(out.err)
    assert err["schema"] == "skydive.cli/v1" and err["ok"] is False
    assert err["error"]["code"] == "USAGE_ERROR"
    assert err["meta"]["command"] == "experience.edit"
    assert "experience edit --help" in err["error"]["hint"]

    # Pre-existing subcommands still fail cleanly with exit code 2.
    code = cli.main(["serve", "--definitely-not-a-flag"])
    assert code == 2
    err = capsys.readouterr().err
    assert "错误 · USAGE_ERROR · 退出码 2" in err


def test_cli_locked_edit_reports_locked_exit_3(tmp_path: Path, capsys):
    fcntl = pytest.importorskip("fcntl")
    runs, path = _seed(tmp_path)
    before_raw = path.read_text(encoding="utf-8")
    lock_path = path.with_name(path.name + ".lock")
    fd = os.open(str(lock_path), os.O_RDWR | os.O_CREAT, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        os.ftruncate(fd, 0)
        os.write(fd, str(os.getpid()).encode("ascii"))
        code = cli.main(
            [
                "experience",
                "edit",
                A_ID,
                "--runs-dir",
                str(runs),
                "--confidence",
                "0.9",
                "--lock-timeout",
                "0.1",
                "--json",
            ]
        )
        assert code == 3
        err = json.loads(capsys.readouterr().err)["error"]
        assert err["code"] == "LOCKED"
        assert str(os.getpid()) in err["message"]
        assert "锁" in err["hint"]
        assert path.read_text(encoding="utf-8") == before_raw
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def test_cli_memory_id_override_works_when_persistent_memory_disabled(tmp_path: Path, capsys):
    root = tmp_path / "flat_mode"
    runs = root / "runs"
    flat = runs / "experiences" / "experiences.json"
    foo = runs / "foo" / "experiences" / "experiences.json"
    ExperienceStore(
        [_card(id="exp_flat", kind="preference", goal="平面库", confidence=0.80, playbook=["平面库摘要"])],
        path=flat,
    ).save()
    ExperienceStore(
        [_card(id="exp_foo", kind="preference", goal="命名库", confidence=0.80, playbook=["命名库摘要"])],
        path=foo,
    ).save()
    cfg_path = root / "config.toml"
    # Forward slashes keep the TOML literal valid on Windows (a backslash path would
    # be parsed as an escape sequence by tomllib).
    runs_toml = str(runs).replace("\\", "/")
    cfg_path.write_text(
        f'[context]\nruns_dir = "{runs_toml}"\npersistent_desktop_memory = false\n',
        encoding="utf-8",
    )

    code = cli.main(["experience", "list", "--config", str(cfg_path), "--memory-id", "foo", "--json"])
    assert code == 0
    data = json.loads(capsys.readouterr().out)["data"]
    assert [i["id"] for i in data["items"]] == ["exp_foo"]
    assert data["store"] == str(foo)

    # Without --memory-id the flat layout (runs/experiences/experiences.json) is used.
    code = cli.main(["experience", "list", "--config", str(cfg_path), "--json"])
    assert code == 0
    data = json.loads(capsys.readouterr().out)["data"]
    assert [i["id"] for i in data["items"]] == ["exp_flat"]
    assert data["store"] == str(flat)


def test_cli_list_matches_admin_api_and_error_envelopes(tmp_path: Path, capsys):
    from starlette.testclient import TestClient

    from skydive_agent.agent.runtime import SkyDiveRuntime
    from skydive_agent.api.server import create_app
    from skydive_agent.audio.asr import MockASR
    from skydive_agent.config import AppConfig

    runs, _path = _seed(tmp_path)

    cfg = AppConfig()
    cfg.context.runs_dir = str(runs)
    cfg.context.restore_recent_memory = False
    cfg.agent.dry_run = True
    cfg.agent.auto_capture_screen = False
    rt = SkyDiveRuntime(cfg, llm=_NoopLLM(), asr=MockASR())
    scenarios = [
        (["--limit", "50"], "?limit=50"),
        (["--limit", "2"], "?limit=2"),
        (["--limit", "2", "--offset", "2"], "?limit=2&cursor=2"),
        (["--limit", "2", "--offset", "4"], "?limit=2&cursor=4"),
        (["--limit", "50", "--kind", "failure_lesson"], "?limit=50&kind=failure_lesson"),
        (["--limit", "50", "--status", "retired"], "?limit=50&status=retired"),
        (["--limit", "50", "--app", "chrome"], "?limit=50&app=chrome"),
        (["--limit", "50", "--min-confidence", "0.70"], "?limit=50&min_confidence=0.70"),
        (["--limit", "50", "--sort", "recent"], "?limit=50&sort=recent"),
        (["--limit", "50", "--sort", "seen"], "?limit=50&sort=seen"),
    ]
    with TestClient(create_app(runtime=rt)) as client:
        for cli_args, api_query in scenarios:
            code = cli.main(["experience", "list", "--runs-dir", str(runs), "--json", *cli_args])
            assert code == 0, (cli_args, api_query)
            cli_env = json.loads(capsys.readouterr().out)
            assert cli_env["ok"] is True
            r = client.get("/v1/experiences" + api_query)
            assert r.status_code == 200
            api_env = r.json()
            assert api_env["ok"] is True
            # Same service call => byte-for-byte identical data payload for every filter/page.
            assert cli_env["data"] == api_env["data"], (cli_args, api_query)

        code = cli.main(["experience", "list", "--runs-dir", str(runs), "--kind", "bad", "--json"])
        assert code == 2
        cli_err = json.loads(capsys.readouterr().err)["error"]
        r_bad = client.get("/v1/experiences?kind=bad")
        assert r_bad.status_code == 400
        api_err = r_bad.json()["error"]
        assert cli_err == api_err
