"""CLI tests for `skydive-agent routine ...` and `divergence ...` (PRD-20 §6-§7)."""
from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from skydive_agent import cli
from skydive_agent.routines import divergence as div
from skydive_agent.routines import regression as reg
from skydive_agent.routines import revision as rev
from skydive_agent.routines.schema import parse_script
from skydive_agent.routines.store import RoutineStore, dump_yaml

GOAL = "打开计算器"


def _action(verb: str, args: dict[str, Any] | None = None) -> dict[str, Any]:
    return {"kind": "action", "action": verb, "args": dict(args or {})}


def _wait_for(expect: str = "app_frontmost", args: dict[str, Any] | None = None, timeout_ms: int = 300) -> dict[str, Any]:
    return {
        "kind": "wait_for",
        "expect": expect,
        "args": dict(args or {"app": "Calculator"}),
        "timeout_ms": timeout_ms,
    }


def _payload(
    steps: list[dict[str, Any]] | None = None,
    *,
    sid: str = "calc-open",
    version: int = 1,
    status: str = "verified",
    on_failure: dict[str, Any] | None = None,
    params: dict[str, Any] | None = None,
    triggers: list[str] | None = None,
) -> dict[str, Any]:
    return {
        "schema": "routine.script/v1",
        "id": sid,
        "version": version,
        "status": status,
        "triggers": list(triggers or [GOAL]),
        "params": dict(params or {}),
        "steps": list(steps or [_action("open_app", {"text": "计算器"}), _wait_for()]),
        "on_failure": dict(on_failure or {"mode": "escalate"}),
    }


def _store(tmp_path: Path, payload: dict[str, Any] | None = None) -> tuple[RoutineStore, Path]:
    root = tmp_path / "routines"
    store = RoutineStore(root)
    if payload is not None:
        store.save(payload)
    return store, root


def _manifest() -> dict[str, Any]:
    return {
        "initial_frame": {"seq": 1, "width": 1280, "height": 800},
        "frames": [{"seq": 2, "width": 1280, "height": 800}],
        "focus": {"app": "Calculator", "window": {"app": "Calculator", "title": "Calculator", "bounds": [0, 0, 800, 600]}},
        "ocr": {"1": [{"text": "搜索", "bbox": [380, 280, 420, 310], "confidence": 0.99}]},
        "clock": 1000,
    }


def _write_case(
    root: Path,
    routine_id: str,
    case_id: str = "happy",
    *,
    tags: list[str] | None = None,
    expect: dict[str, Any] | None = None,
) -> Path:
    directory = root / "tests" / routine_id
    package_rel = f"routines/tests/{routine_id}/fixtures/{case_id}"
    package = root / "tests" / routine_id / "fixtures" / case_id
    package.mkdir(parents=True, exist_ok=True)
    (package / "manifest.json").write_text(json.dumps(_manifest(), ensure_ascii=False, indent=2), encoding="utf-8")
    payload = {
        "schema": reg.CASE_SCHEMA,
        "id": f"{routine_id}__{case_id}",
        "routine_id": routine_id,
        "kind": "fixture",
        "tags": list(tags or ["happy"]),
        "fixture": {"package": package_rel, "manifest": "manifest.json"},
        "expect": dict(expect or {"final_status": "completed", "llm_calls": 0, "divergences": 0}),
    }
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{case_id}.yaml"
    path.write_text(dump_yaml(payload), encoding="utf-8")
    return path


def _json_out(capsys: pytest.CaptureFixture[str]) -> dict[str, Any]:
    out = capsys.readouterr()
    return json.loads(out.out)


def _json_err(capsys: pytest.CaptureFixture[str]) -> dict[str, Any]:
    out = capsys.readouterr()
    return json.loads(out.err)


# ---------------------------------------------------------------------------
# help / usage
# ---------------------------------------------------------------------------


def test_help_contains_examples_and_unknown_subcommand_is_usage_error(capsys):
    code = cli.main(["routine", "--help"])
    out = capsys.readouterr().out
    assert code == 0
    assert "示例：" in out and "proposal" in out and "quarantine" in out

    code = cli.main(["routine", "nope", "--json"])
    env = _json_err(capsys)
    assert code == 2
    assert env["schema"] == "skydive.cli/v1" and env["ok"] is False
    assert env["error"]["code"] == "USAGE_ERROR"
    assert "可用子命令" in env["error"]["hint"]

    code = cli.main(["divergence", "nope", "--json"])
    env2 = _json_err(capsys)
    assert code == 2 and env2["error"]["code"] == "USAGE_ERROR"


# ---------------------------------------------------------------------------
# list / show / lint
# ---------------------------------------------------------------------------


def test_list_show_and_lint_json(tmp_path: Path, capsys):
    store, root = _store(tmp_path, _payload())
    bad = root / "broken.yaml"
    bad.write_text("schema: routine.script/v1\nid: broken\n", encoding="utf-8")

    code = cli.main(["routine", "list", "--routines-dir", str(root), "--json"])
    env = _json_out(capsys)
    assert code == 0 and env["ok"] is True
    assert [i["id"] for i in env["data"]["items"]] == ["calc-open"]
    assert env["data"]["items"][0]["status"] == "verified"
    assert env["data"]["total"] == 1

    code = cli.main(["routine", "list", "--routines-dir", str(root), "--status", "quarantined", "--json"])
    env = _json_out(capsys)
    assert code == 0 and env["data"]["items"] == []

    code = cli.main(["routine", "show", "calc-open", "--routines-dir", str(root), "--json"])
    env = _json_out(capsys)
    assert code == 0
    assert env["data"]["script"]["id"] == "calc-open"
    assert env["data"]["plan"][0].startswith("open_app")

    code = cli.main(["routine", "lint", "calc-open", "--routines-dir", str(root), "--json"])
    env = _json_out(capsys)
    assert code == 0 and env["ok"] is True and env["data"]["errors"] == []

    code = cli.main(["routine", "lint", "--all", "--routines-dir", str(root), "--json"])
    env = _json_out(capsys)
    assert code == 1 and env["ok"] is False
    assert env["data"]["error_count"] >= 1
    assert any(issue["routine_id"] == "" for issue in env["data"]["errors"])


def test_lint_human_output_reports_field_reason_hint(tmp_path: Path, capsys):
    root = tmp_path / "routines"
    root.mkdir()
    bad = root / "bad.yaml"
    bad.write_text(
        dump_yaml(
            _payload(
                [_action("open_app", {"text": "计算器"})],
                triggers=["ab"],
                params={"password": {"type": "string", "default": "my-secret-password"}},
            )
        ),
        encoding="utf-8",
    )
    code = cli.main(["routine", "lint", "--all", "--routines-dir", str(root), "--color", "never"])
    out = capsys.readouterr().out
    assert code == 1
    assert "字段" in out and "原因：" in out and "怎么改：" in out


# ---------------------------------------------------------------------------
# run --dry-run
# ---------------------------------------------------------------------------


def test_run_dry_run_params_and_unresolved(tmp_path: Path, capsys):
    payload = _payload(
        [_action("open_app", {"text": "计算器"}), _wait_for()],
        params={"keyword": {"type": "string", "required": True}},
    )
    payload["steps"].append(_action("type", {"text": "{keyword}"}))
    store, root = _store(tmp_path, payload)

    code = cli.main(["routine", "run", "calc-open", "--dry-run", "--routines-dir", str(root), "--json"])
    env = _json_out(capsys)
    assert code == 1 and env["ok"] is False
    assert env["data"]["unresolved"] == ["keyword"]

    code = cli.main(
        ["routine", "run", "calc-open", "--dry-run", "--param", "keyword=咖啡", "--routines-dir", str(root), "--json"]
    )
    env = _json_out(capsys)
    assert code == 0 and env["ok"] is True
    assert any("咖啡" in line for line in env["data"]["plan"])
    assert env["data"]["params"]["keyword"] == "咖啡"

    # bad param format → usage error
    code = cli.main(["routine", "run", "calc-open", "--dry-run", "--param", "oops", "--routines-dir", str(root), "--json"])
    env = _json_err(capsys)
    assert code == 2 and env["error"]["code"] == "USAGE_ERROR"


# ---------------------------------------------------------------------------
# test / verify
# ---------------------------------------------------------------------------


def test_test_and_verify_exit_codes_and_coverage(tmp_path: Path, capsys):
    store, root = _store(tmp_path, _payload())
    script = store.load("calc-open")
    _write_case(root, "calc-open", "happy")

    code = cli.main(["routine", "test", "calc-open", "--routines-dir", str(root), "--json"])
    env = _json_out(capsys)
    assert code == 3 and env["ok"] is False
    assert env["data"]["summary"]["passed"] == 1
    assert env["data"]["coverage"]["required_types_present"] is False

    code = cli.main(["routine", "verify", "calc-open", "--routines-dir", str(root), "--json"])
    env = _json_out(capsys)
    assert code == 3 and env["ok"] is False
    gates = {g["name"]: g for g in env["data"]["gates"]}
    assert gates["lint"]["status"] == "pass" and gates["regression"]["status"] == "pass"
    assert gates["coverage"]["status"] == "fail"
    assert gates["coverage"]["findings"][0]["template"]["schema"] == reg.CASE_SCHEMA

    # tag the case with every required type → both pass
    required = reg.required_case_types(script)
    _write_case(root, "calc-open", "happy", tags=required)
    code = cli.main(["routine", "test", "calc-open", "--routines-dir", str(root), "--json"])
    env = _json_out(capsys)
    assert code == 0 and env["ok"] is True
    code = cli.main(["routine", "verify", "calc-open", "--routines-dir", str(root), "--json"])
    env = _json_out(capsys)
    assert code == 0 and env["data"]["passed"] is True


# ---------------------------------------------------------------------------
# proposal + rollback
# ---------------------------------------------------------------------------


def test_proposal_cli_create_list_show_approve(tmp_path: Path, capsys):
    store, root = _store(tmp_path, _payload())
    _write_case(root, "calc-open", "happy")
    change = json.dumps({"path": "steps[1].timeout_ms", "op": "replace", "before": 300, "after": 500, "reason": "放宽"})
    code = cli.main(
        [
            "routine",
            "proposal",
            "create",
            "calc-open",
            "--change",
            change,
            "--summary",
            "放宽等待",
            "--routines-dir",
            str(root),
            "--json",
        ]
    )
    env = _json_out(capsys)
    assert code == 0 and env["ok"] is True
    pid = env["data"]["proposal"]["proposal_id"]
    assert pid == "rev_calc-open_0001" and env["data"]["proposal"]["risk"] == "low"

    code = cli.main(["routine", "proposal", "list", "--routines-dir", str(root), "--status", "open", "--json"])
    env = _json_out(capsys)
    assert code == 0 and [i["proposal_id"] for i in env["data"]["items"]] == [pid]

    code = cli.main(["routine", "proposal", "show", pid, "--routines-dir", str(root), "--json"])
    env = _json_out(capsys)
    assert code == 0 and env["data"]["proposal"]["changes"][0]["after"] == 500

    code = cli.main(["routine", "proposal", "approve", pid, "--routines-dir", str(root), "--json"])
    env = _json_out(capsys)
    assert code == 0 and env["data"]["applied"] is True
    assert store.load("calc-open").version == 2
    assert store.load("calc-open").raw["steps"][1]["timeout_ms"] == 500

    # approving again → conflict exit 3
    code = cli.main(["routine", "proposal", "approve", pid, "--routines-dir", str(root), "--json"])
    env = _json_err(capsys)
    assert code == 3 and env["error"]["code"] == "CONFLICT"


def test_proposal_high_risk_requires_confirm_exit_code_4(tmp_path: Path, capsys):
    store, root = _store(tmp_path, _payload())
    _write_case(root, "calc-open", "happy")
    change = json.dumps(
        {
            "path": "steps[]",
            "op": "add",
            "after": [{"kind": "action", "action": "press", "args": {"key": "enter"}}],
            "reason": "新增动作",
        }
    )
    code = cli.main(
        ["routine", "proposal", "create", "calc-open", "--change", change, "--routines-dir", str(root), "--json"]
    )
    env = _json_out(capsys)
    pid = env["data"]["proposal"]["proposal_id"]
    assert env["data"]["proposal"]["risk"] == "high"

    code = cli.main(["routine", "proposal", "approve", pid, "--routines-dir", str(root), "--json"])
    env = _json_err(capsys)
    assert code == 4 and env["error"]["code"] == "APPROVAL_REQUIRED"

    code = cli.main(
        ["routine", "proposal", "approve", pid, "--confirm-high-risk", "--routines-dir", str(root), "--json"]
    )
    env = _json_out(capsys)
    assert code == 0 and env["data"]["applied"] is True
    assert len(store.load("calc-open").raw["steps"]) == 3


def test_rollback_cli_preview_requires_apply_yes(tmp_path: Path, capsys):
    store, root = _store(tmp_path, _payload(version=1))
    store.save(_payload(version=2), archive=True)
    store.save(_payload(version=3), archive=True)
    _write_case(root, "calc-open", "happy")

    code = cli.main(["routine", "rollback", "calc-open", "--to", "2", "--routines-dir", str(root), "--json"])
    env = _json_out(capsys)
    assert code == 0 and env["data"]["dry_run"] is True and env["data"]["new_version"] == 4
    assert store.load("calc-open").version == 3  # untouched

    code = cli.main(["routine", "rollback", "calc-open", "--to", "2", "--apply", "--routines-dir", str(root), "--json"])
    env = _json_err(capsys)
    assert code == 3 and env["error"]["code"] == "NEEDS_CONFIRM"
    assert store.load("calc-open").version == 3

    code = cli.main(
        ["routine", "rollback", "calc-open", "--to", "2", "--apply", "--yes", "--routines-dir", str(root), "--json"]
    )
    env = _json_out(capsys)
    assert code == 0 and env["data"]["applied"] is True
    assert env["data"]["new_version"] == 4
    assert store.load("calc-open").version == 4


# ---------------------------------------------------------------------------
# quarantine
# ---------------------------------------------------------------------------


def test_quarantine_status_and_lift_cli(tmp_path: Path, capsys):
    store, root = _store(tmp_path, _payload())
    for _ in range(3):
        rev.record_run_outcome(root, "calc-open", 1, outcome="failed")
    assert store.load("calc-open").status == "quarantined"

    code = cli.main(["routine", "quarantine", "status", "--routines-dir", str(root), "--json"])
    env = _json_out(capsys)
    assert code == 0 and [i["routine_id"] for i in env["data"]["items"]] == ["calc-open"]

    code = cli.main(["routine", "quarantine", "status", "calc-open", "--routines-dir", str(root), "--json"])
    env = _json_out(capsys)
    assert code == 0 and env["data"]["run_state"]["consecutive_failures"] == 3

    # lift without regression cases → gate failure exit 1
    code = cli.main(
        ["routine", "quarantine", "lift", "calc-open", "--reason", "test", "--routines-dir", str(root), "--json"]
    )
    env = _json_err(capsys)
    assert code == 1 and env["error"]["code"] == "GATE_FAILED"

    _write_case(root, "calc-open", "happy")
    code = cli.main(
        ["routine", "quarantine", "lift", "calc-open", "--reason", "回归已通过", "--routines-dir", str(root), "--json"]
    )
    env = _json_out(capsys)
    assert code == 0 and env["data"]["status"] == "verified"
    assert store.load("calc-open").status == "verified"


# ---------------------------------------------------------------------------
# divergence group
# ---------------------------------------------------------------------------


def _make_divergence(session_dir: Path, *, divergence_id: str, routine_id: str = "calc-open", now: datetime | None = None, code: str = "ASSERT_TIMEOUT") -> dict[str, Any]:
    record, _path = div.record_failure(
        session_dir,
        run_id="rrun_test",
        session_id="desktop",
        routine_id=routine_id,
        routine_version=1,
        routine_status="verified",
        script_sha256="abc123",
        goal=GOAL,
        failure_code=code,
        step=2,
        step_kind="wait_for",
        message="timeout",
        resolution_path="failed",
        now=now,
        divergence_id=divergence_id,
    )
    return record


def test_divergence_cli_list_show_resolve_export_prune(tmp_path: Path, capsys):
    session_dir = tmp_path / "runs" / "desktop"
    _make_divergence(session_dir, divergence_id="div_new_aaaaaa")
    _make_divergence(session_dir, divergence_id="div_old_bbbbbb", now=datetime(2020, 1, 1))
    _make_divergence(session_dir, divergence_id="div_ref_cccccc", routine_id="other", now=datetime(2020, 1, 1))

    code = cli.main(["divergence", "list", "--session-dir", str(session_dir), "--json"])
    env = _json_out(capsys)
    assert code == 0 and env["data"]["total"] == 3

    code = cli.main(["divergence", "list", "--session-dir", str(session_dir), "--routine", "other", "--json"])
    env = _json_out(capsys)
    assert code == 0 and [i["divergence_id"] for i in env["data"]["items"]] == ["div_ref_cccccc"]

    code = cli.main(["divergence", "show", "div_new_aaaaaa", "--session-dir", str(session_dir), "--json"])
    env = _json_out(capsys)
    assert code == 0 and env["data"]["record"]["failure"]["code"] == "ASSERT_TIMEOUT"

    code = cli.main(
        ["divergence", "resolve", "div_new_aaaaaa", "--note", "改版导致", "--session-dir", str(session_dir), "--json"]
    )
    env = _json_out(capsys)
    assert code == 0 and env["data"]["record"]["review"]["resolved"] is True
    assert env["data"]["record"]["review"]["note"] == "改版导致"

    code = cli.main(
        ["divergence", "export", "--format", "csv", "--out", str(tmp_path / "out.csv"), "--session-dir", str(session_dir), "--json"]
    )
    env = _json_out(capsys)
    assert code == 0 and env["data"]["count"] == 3
    text = (tmp_path / "out.csv").read_text(encoding="utf-8")
    assert "divergence_id,ts_str" in text and "div_new_aaaaaa" in text

    # reference div_ref_cccccc from a regression case → prune keeps it
    routines_root = tmp_path / "routines"
    (routines_root / "tests" / "calc-open").mkdir(parents=True, exist_ok=True)
    (routines_root / "tests" / "calc-open" / "ref.yaml").write_text("note: div_ref_cccccc\n", encoding="utf-8")

    code = cli.main(
        [
            "divergence",
            "prune",
            "--older-than",
            "90d",
            "--max",
            "500",
            "--session-dir",
            str(session_dir),
            "--routines-dir",
            str(routines_root),
            "--json",
        ]
    )
    env = _json_out(capsys)
    assert code == 0 and env["data"]["dry_run"] is True
    assert env["data"]["removed"] == ["div_old_bbbbbb"]
    assert (session_dir / "divergences" / "div_old_bbbbbb.json").is_file()

    code = cli.main(
        [
            "divergence",
            "prune",
            "--older-than",
            "90d",
            "--max",
            "500",
            "--apply",
            "--session-dir",
            str(session_dir),
            "--routines-dir",
            str(routines_root),
            "--json",
        ]
    )
    env = _json_out(capsys)
    assert code == 0 and env["data"]["applied"] is True
    assert not (session_dir / "divergences" / "div_old_bbbbbb.json").exists()
    assert (session_dir / "divergences" / "div_ref_cccccc.json").is_file()
    assert (session_dir / "divergences" / "div_new_aaaaaa.json").is_file()


# ---------------------------------------------------------------------------
# export / import / draft / compile
# ---------------------------------------------------------------------------


def test_export_import_cli_roundtrip(tmp_path: Path, capsys):
    store, root = _store(tmp_path, _payload())
    _write_case(root, "calc-open", "happy")
    bundle_path = tmp_path / "bundle.json"
    code = cli.main(["routine", "export", "calc-open", str(bundle_path), "--routines-dir", str(root), "--json"])
    env = _json_out(capsys)
    assert code == 0 and env["data"]["counts"]["tests"] == 1
    bundle = json.loads(bundle_path.read_text(encoding="utf-8"))
    assert bundle["schema"] == "routine.bundle/v1"

    # fresh target
    new_root = tmp_path / "routines2"
    code = cli.main(["routine", "import", str(bundle_path), "--routines-dir", str(new_root), "--json"])
    env = _json_out(capsys)
    assert code == 0 and env["data"]["dry_run"] is True and env["data"]["action"] == "add"
    assert not (new_root / "calc-open.yaml").exists()

    code = cli.main(["routine", "import", str(bundle_path), "--apply", "--routines-dir", str(new_root), "--json"])
    env = _json_out(capsys)
    assert code == 0 and env["data"]["applied"] is True
    new_store = RoutineStore(new_root)
    assert new_store.load("calc-open").version == 1
    assert (new_root / "tests" / "calc-open" / "happy.yaml").exists() or (new_root / "tests" / "calc-open" / "calc-open__happy.json").exists()

    # same bundle again → identical (no conflict)
    code = cli.main(["routine", "import", str(bundle_path), "--routines-dir", str(new_root), "--json"])
    env = _json_out(capsys)
    assert code == 0 and env["data"]["action"] == "identical"


def test_import_conflict_requires_merge(tmp_path: Path, capsys):
    store, root = _store(tmp_path, _payload())
    bundle_path = tmp_path / "bundle.json"
    cli.main(["routine", "export", "calc-open", str(bundle_path), "--routines-dir", str(root), "--json"])
    capsys.readouterr()
    # modify target to v2 different content
    store.save(_payload([_action("open_app", {"text": "计算器"})], version=2), archive=True)

    code = cli.main(["routine", "import", str(bundle_path), "--routines-dir", str(root), "--json"])
    env = _json_out(capsys)
    assert code == 3 and env["ok"] is False and env["data"]["conflict"] is True

    # bundle v1 cannot overwrite v2 even with --merge
    code = cli.main(["routine", "import", str(bundle_path), "--merge", "--apply", "--routines-dir", str(root), "--json"])
    env = _json_out(capsys)
    assert code == 3 and env["data"]["action"] == "conflict"


def test_draft_cli_from_session_events(tmp_path: Path, capsys):
    session_dir = tmp_path / "runs" / "desktop"
    session_dir.mkdir(parents=True)
    events = [
        {"kind": "action.emit", "ts": 100.0, "verb": "open_app", "args": {"text": "计算器"}},
        {"kind": "action.emit", "ts": 101.0, "verb": "press", "args": {"key": "enter"}},
        {"kind": "assistant.reply", "ts": 102.0, "text": "done"},
    ]
    (session_dir / "events.jsonl").write_text("\n".join(json.dumps(e, ensure_ascii=False) for e in events) + "\n", encoding="utf-8")
    out_file = tmp_path / "draft.yaml"
    code = cli.main(
        [
            "routine",
            "draft",
            "--session",
            str(session_dir),
            "--name",
            "calc-draft",
            "--trigger",
            "打开计算器",
            "--out",
            str(out_file),
            "--json",
        ]
    )
    env = _json_out(capsys)
    assert code == 0 and env["data"]["routine_id"] == "calc-draft"
    assert env["data"]["step_count"] == 2
    assert out_file.is_file()
    parsed = parse_script(json.loads(json.dumps(env["data"]["payload"])))
    assert [s.action for s in parsed.steps] == ["open_app", "press"]


def test_compile_cli_script_draft(tmp_path: Path, capsys):
    draft = tmp_path / "draft.yaml"
    draft.write_text(dump_yaml(_payload(status="draft")), encoding="utf-8")
    root = tmp_path / "routines"
    code = cli.main(["routine", "compile", str(draft), "--routines-dir", str(root), "--json"])
    env = _json_out(capsys)
    assert code == 0 and env["ok"] is True
    assert env["data"]["routine_id"] == "calc-open"
    assert (root / "calc-open.yaml").is_file()
