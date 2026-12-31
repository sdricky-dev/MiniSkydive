"""Tests for PRD-20 maintenance CLI (doctor/status/backup/restore/migrate/audit/secrets/cache/diagnostics/notify/completion)."""
from __future__ import annotations

import io
import json
import os
import sqlite3
import stat
import tarfile
import threading
import time
import zipfile
from datetime import datetime
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

import pytest

from skydive_agent import cli
from skydive_agent import cli_maintenance as maint
from skydive_agent.daemon.store import SCHEMA_VERSION, StateDB
from skydive_agent.routines import divergence as div
from skydive_agent.routines.store import RoutineStore, dump_yaml

GOAL = "打开计算器"
FAST_DAEMON = ["--daemon-url", "http://127.0.0.1:65530"]


def _script_payload(
    *,
    sid: str = "calc-open",
    params: dict[str, Any] | None = None,
    steps: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    return {
        "schema": "routine.script/v1",
        "id": sid,
        "version": 1,
        "status": "verified",
        "triggers": [GOAL],
        "params": dict(params or {}),
        "steps": list(steps or [{"kind": "action", "action": "open_app", "args": {"text": "计算器"}}]),
        "on_failure": {"mode": "escalate"},
    }


def _setup(tmp_path: Path, *, script: dict[str, Any] | None = None) -> tuple[Path, Path]:
    runs = tmp_path / "runs"
    routines = tmp_path / "routines"
    store = RoutineStore(routines)
    store.save(script or _script_payload())
    return runs, routines


def _common(runs: Path, routines: Path | None = None) -> list[str]:
    args = ["--runs-dir", str(runs), *FAST_DAEMON]
    if routines is not None:
        args.extend(["--routines-dir", str(routines)])
    return args


def _json(capsys: pytest.CaptureFixture[str], *, err: bool = False) -> dict[str, Any]:
    captured = capsys.readouterr()
    return json.loads(captured.err if err else captured.out)


def _setup_experience(runs: Path) -> Path:
    path = runs / "desktop" / "experiences" / "experiences.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"items": [{"id": "exp_1", "status": "active"}]}, ensure_ascii=False), encoding="utf-8")
    return path


# ---------------------------------------------------------------------------
# doctor / status / schema
# ---------------------------------------------------------------------------


def test_doctor_ok_warn_error_and_broken_config(tmp_path: Path, capsys, monkeypatch):
    runs, routines = _setup(tmp_path)
    _setup_experience(runs)
    monkeypatch.setattr(
        maint,
        "_permission_check",
        lambda cfg: {"platform": "darwin", "screen_recording": True, "accessibility": True},
    )
    code = cli.main(["doctor", "--json", *_common(runs, routines)])
    env = _json(capsys)
    assert code == 0 and env["ok"] is True
    assert env["data"]["ok"] is True
    assert env["data"]["counts"]["error"] == 0
    codes = {f["code"] for f in env["data"]["findings"]}
    assert "CONFIG_DEFAULT" in codes or "CONFIG_OK" in codes
    assert "DAEMON_NOT_RUNNING" in codes
    assert all("hint" in f for f in env["data"]["findings"])

    # broken routine → ERROR + exit 1
    (routines / "bad.yaml").write_text("schema: routine.script/v1\nid: bad\n", encoding="utf-8")
    code = cli.main(["doctor", "--json", *_common(runs, routines)])
    env = _json(capsys)
    assert code == 1 and env["data"]["ok"] is False
    lint_finding = next(f for f in env["data"]["findings"] if f["code"] == "ROUTINES_LINT")
    assert lint_finding["severity"] == "error" and "routine lint" in lint_finding["hint"]

    # missing permission → ERROR
    (routines / "bad.yaml").unlink()
    monkeypatch.setattr(
        maint,
        "_permission_check",
        lambda cfg: {"platform": "darwin", "screen_recording": False, "accessibility": False},
    )
    code = cli.main(["doctor", "--json", *_common(runs, routines)])
    env = _json(capsys)
    assert code == 1
    assert {"PERM_SCREEN", "PERM_AX"} <= {f["code"] for f in env["data"]["findings"]}

    # broken config file → CONFIG_INVALID error
    bad_cfg = tmp_path / "bad.toml"
    bad_cfg.write_text("[routines\nbroken", encoding="utf-8")
    code = cli.main(["doctor", "--config", str(bad_cfg), "--json", *_common(runs, routines)])
    env = _json(capsys)
    assert code == 1
    assert any(f["code"] == "CONFIG_INVALID" for f in env["data"]["findings"])


def test_status_and_schema(tmp_path: Path, capsys):
    runs, routines = _setup(tmp_path)
    _setup_experience(runs)
    session_dir = runs / "desktop"
    div.record_failure(
        session_dir,
        run_id="rrun_1",
        session_id="desktop",
        routine_id="calc-open",
        routine_version=1,
        routine_status="verified",
        script_sha256="abc",
        goal=GOAL,
        failure_code="ASSERT_TIMEOUT",
        step=1,
        step_kind="wait_for",
        message="timeout",
        resolution_path="failed",
        divergence_id="div_status_111111",
    )
    code = cli.main(["status", "--json", *_common(runs, routines)])
    env = _json(capsys)
    assert code == 0 and env["ok"] is True
    data = env["data"]
    assert data["daemon"]["available"] is False and "hint" in data["daemon"]
    assert data["routines"]["total"] == 1 and data["routines"]["by_status"]["verified"] == 1
    assert data["experiences"]["total"] == 1
    assert data["divergences"]["total"] == 1
    assert data["divergences"]["recent"][0]["divergence_id"] == "div_status_111111"
    assert "disk_mb" in data

    code = cli.main(["schema", "--json", *_common(runs, routines)])
    env = _json(capsys)
    assert code == 0
    names = {s["name"] for s in env["data"]["schemas"]}
    assert {"routine.script", "routine.divergence", "routine.revision"} <= names
    assert env["data"]["daemon_state"]["exists"] is False

    # daemon state db version visible after creation
    db = StateDB(runs / "daemon" / "state.db").open()
    db.close()
    code = cli.main(["schema", "--json", *_common(runs, routines)])
    env = _json(capsys)
    assert env["data"]["daemon_state"]["schema_version"] == SCHEMA_VERSION


# ---------------------------------------------------------------------------
# backup / restore
# ---------------------------------------------------------------------------


def test_backup_restore_dry_run_apply_and_tamper(tmp_path: Path, capsys, monkeypatch):
    runs, routines = _setup(tmp_path)
    exp_path = _setup_experience(runs)
    store = RoutineStore(routines)
    store.append_revision("calc-open", {"ts": "2026-12-22 14:41:03", "actor": "cli", "op": "apply", "from_version": 1, "to_version": 2})
    div.record_failure(
        runs / "desktop",
        run_id="rrun_b",
        session_id="desktop",
        routine_id="calc-open",
        routine_version=1,
        routine_status="verified",
        script_sha256="abc",
        goal=GOAL,
        failure_code="ASSERT_TIMEOUT",
        step=1,
        step_kind="wait_for",
        message="timeout",
        resolution_path="failed",
        divergence_id="div_backup_111111",
    )
    db = StateDB(runs / "daemon" / "state.db").open()
    db.create_job({"id": "job_b", "routine_id": "calc-open", "mode": "dry_run", "trigger": "manual", "state": "queued", "created_at": time.time(), "timeout_ms": 1000})
    db.close()
    config_path = tmp_path / "config.toml"
    config_path.write_text('[llm]\napi_key_value = "sk-super-secret"\n[server]\nport = 8790\n', encoding="utf-8")

    out = tmp_path / "backup.tar.gz"
    code = cli.main(["backup", "--out", str(out), "--config", str(config_path), "--runs-dir", str(runs), "--routines-dir", str(routines), "--json"])
    env = _json(capsys)
    assert code == 0 and env["ok"] is True
    assert env["data"]["dry_run"] is False and Path(env["data"]["out"]).is_file()
    assert env["data"]["file_count"] >= 4
    with tarfile.open(out, "r:gz") as tar:
        names = set(tar.getnames())
        assert "manifest.json" in names
        assert "routines/calc-open.yaml" in names
        assert "runs/desktop/experiences/experiences.json" in names
        assert "runs/daemon/state.db" in names
        assert "runs/desktop/divergences/div_backup_111111.json" in names
        assert "config.toml" in names
        config_text = tar.extractfile("config.toml").read().decode("utf-8")
        assert "sk-super-secret" not in config_text and "***" in config_text
        assert not any("secrets" in n for n in names)
        manifest = json.loads(tar.extractfile("manifest.json").read().decode("utf-8"))
        assert manifest["schema"] == "skydive.backup/v1"

    # dry-run backup does not write
    dry_out = tmp_path / "dry.tar.gz"
    code = cli.main(["backup", "--out", str(dry_out), "--dry-run", "--runs-dir", str(runs), "--routines-dir", str(routines), "--json"])
    env = _json(capsys)
    assert code == 0 and env["data"]["dry_run"] is True and not dry_out.exists()

    # modify data then preview restore (no changes)
    (routines / "calc-open.yaml").write_text(dump_yaml(_script_payload(steps=[{"kind": "action", "action": "press", "args": {"key": "enter"}}])), encoding="utf-8")
    exp_path.write_text(json.dumps({"items": []}), encoding="utf-8")
    code = cli.main(["restore", "--from", str(out), "--dry-run", "--config", str(config_path), "--runs-dir", str(runs), "--routines-dir", str(routines), "--json"])
    env = _json(capsys)
    assert code == 0 and env["data"]["dry_run"] is True and env["data"]["checksum_ok"] is True
    assert "press" in (routines / "calc-open.yaml").read_text(encoding="utf-8")

    # restore --yes (config exists → skip_existing)
    code = cli.main(["restore", "--from", str(out), "--yes", "--config", str(config_path), "--runs-dir", str(runs), "--routines-dir", str(routines), "--json"])
    env = _json(capsys)
    assert code == 0 and env["data"]["dry_run"] is False
    assert "routines/calc-open.yaml" in env["data"]["restored"]
    assert env["data"]["pre_restore_backup"] and Path(env["data"]["pre_restore_backup"]).is_file()
    restored_script = RoutineStore(routines).load("calc-open")
    assert restored_script.steps[0].action == "open_app"
    assert json.loads(exp_path.read_text(encoding="utf-8"))["items"][0]["id"] == "exp_1"
    # existing config is not overwritten
    assert "sk-super-secret" in config_path.read_text(encoding="utf-8")

    # tampered bundle → checksum failure, no writes
    tampered = tmp_path / "tampered.tar.gz"
    with tarfile.open(out, "r:gz") as src, tarfile.open(tampered, "w:gz") as dst:
        for member in src.getmembers():
            data = src.extractfile(member).read()
            if member.name == "routines/calc-open.yaml":
                data = data.replace(b"open_app", b"evil_app")
            info = tarfile.TarInfo(member.name)
            info.size = len(data)
            dst.addfile(info, io.BytesIO(data))
    before = (routines / "calc-open.yaml").read_text(encoding="utf-8")
    code = cli.main(["restore", "--from", str(tampered), "--dry-run", "--runs-dir", str(runs), "--routines-dir", str(routines), "--json"])
    env = _json(capsys, err=True)
    assert code == 1 and "校验" in env["error"]["message"]
    assert (routines / "calc-open.yaml").read_text(encoding="utf-8") == before

    # daemon running blocks restore --yes
    monkeypatch.setattr(maint, "_healthz", lambda cfg, args, timeout=1.0: {"status": "ok", "pid": 1})
    code = cli.main(["restore", "--from", str(out), "--yes", "--config", str(config_path), "--runs-dir", str(runs), "--routines-dir", str(routines), "--json"])
    env = _json(capsys, err=True)
    assert code == 3 and env["error"]["code"] == "CONFLICT"


# ---------------------------------------------------------------------------
# migrate / audit
# ---------------------------------------------------------------------------


def test_migrate_preview_confirm_and_apply(tmp_path: Path, capsys):
    runs, routines = _setup(tmp_path)
    db_path = runs / "daemon" / "state.db"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    conn.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    conn.execute("INSERT INTO meta VALUES('schema_version', '0')")
    conn.commit()
    conn.close()

    code = cli.main(["migrate", "--dry-run", "--json", *_common(runs, routines)])
    env = _json(capsys)
    assert code == 0 and env["data"]["dry_run"] is True
    assert env["data"]["current_version"] == 0 and env["data"]["target_version"] == SCHEMA_VERSION
    assert len(env["data"]["steps"]) >= 1
    # untouched
    conn = sqlite3.connect(str(db_path))
    assert conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0] == "0"
    conn.close()

    code = cli.main(["migrate", "--apply", "--json", *_common(runs, routines)])
    env = _json(capsys, err=True)
    assert code == 3 and env["error"]["code"] == "NEEDS_CONFIRM"

    code = cli.main(["migrate", "--apply", "--yes", "--json", *_common(runs, routines)])
    env = _json(capsys)
    assert code == 0 and env["data"]["applied"] is True and env["data"]["current_version"] == SCHEMA_VERSION
    assert Path(env["data"]["backup_path"]).is_file()
    assert StateDB(db_path).open().schema_version == SCHEMA_VERSION

    # already up to date → no steps
    code = cli.main(["migrate", "--dry-run", "--json", *_common(runs, routines)])
    env = _json(capsys)
    assert code == 0 and env["data"]["steps"] == []

    code = cli.main(["migrate", "--to", "99", "--dry-run", "--json", *_common(runs, routines)])
    env = _json(capsys, err=True)
    assert code == 2 and env["error"]["field"] == "to"


def test_audit_query_export_verify_and_tamper_detection(tmp_path: Path, capsys):
    runs, routines = _setup(tmp_path)
    cfg = _make_cfg(runs, routines)
    maint.append_ops_audit(cfg, "backup", "a.tar.gz", dry_run=False, result="ok", exit_code=0, duration_ms=12.5)
    maint.append_ops_audit(cfg, "restore", "a.tar.gz", dry_run=False, result="ok", exit_code=0, duration_ms=20.0)

    code = cli.main(["audit", "query", "--json", *_common(runs, routines)])
    env = _json(capsys)
    assert code == 0 and env["data"]["total"] == 2
    assert env["data"]["items"][0]["command"] == "backup"

    code = cli.main(["audit", "query", "--kind", "restore", "--json", *_common(runs, routines)])
    env = _json(capsys)
    assert code == 0 and [i["command"] for i in env["data"]["items"]] == ["restore"]

    csv_out = tmp_path / "audit.csv"
    code = cli.main(["audit", "export", "--out", str(csv_out), "--format", "csv", "--json", *_common(runs, routines)])
    env = _json(capsys)
    assert code == 0 and env["data"]["count"] == 2
    lines = csv_out.read_text(encoding="utf-8").splitlines()
    assert lines[0].startswith("ts,trace_id,actor,command") and len(lines) == 3

    code = cli.main(["audit", "verify", "--json", *_common(runs, routines)])
    env = _json(capsys)
    assert code == 0 and env["data"]["ok"] is True

    # tamper one field → hash mismatch detected
    ops_path = runs / "audit" / "ops.jsonl"
    entries = [json.loads(line) for line in ops_path.read_text(encoding="utf-8").splitlines()]
    entries[0]["result"] = "tampered"
    ops_path.write_text("\n".join(json.dumps(e, ensure_ascii=False) for e in entries) + "\n", encoding="utf-8")
    code = cli.main(["audit", "verify", "--json", *_common(runs, routines)])
    env = _json(capsys)
    assert code == 1 and env["data"]["ok"] is False
    assert any(f["code"] == "AUDIT_HASH_MISMATCH" for f in env["data"]["findings"])

    # broken JSON in revisions log is also detected
    (routines / "calc-open.revisions.jsonl").write_text("{not json\n", encoding="utf-8")
    code = cli.main(["audit", "verify", "--json", *_common(runs, routines)])
    env = _json(capsys)
    assert code == 1 and any(f["code"] == "AUDIT_BAD_JSON" for f in env["data"]["findings"])


# ---------------------------------------------------------------------------
# secrets
# ---------------------------------------------------------------------------


def test_secrets_set_list_remove_check_and_no_leak(tmp_path: Path, capsys, monkeypatch):
    runs, routines = _setup(
        tmp_path,
        script=_script_payload(
            steps=[
                {
                    "kind": "action",
                    "action": "type",
                    "args": {"text": "***", "secret": True, "secret_ref": "secret:API_KEY"},
                }
            ]
        ),
    )
    canary = "CANARY-MAINT-SECRET-99"
    monkeypatch.setattr("sys.stdin", io.StringIO(canary + "\n"))
    code = cli.main(["secrets", "set", "API_KEY", "--stdin", "--json", *_common(runs, routines)])
    captured = capsys.readouterr()
    assert code == 0 and canary not in captured.out and canary not in captured.err
    env = json.loads(captured.out)
    assert env["data"]["name"] == "API_KEY" and env["data"]["set"] is True
    secret_file = runs / "secrets" / "secrets.json"
    assert secret_file.is_file()
    if os.name == "posix":
        assert stat.S_IMODE(secret_file.stat().st_mode) == 0o600
    # audit does not contain the value
    assert canary not in (runs / "audit" / "ops.jsonl").read_text(encoding="utf-8")

    code = cli.main(["secrets", "list", "--json", *_common(runs, routines)])
    captured = capsys.readouterr()
    assert code == 0 and canary not in captured.out
    env = json.loads(captured.out)
    assert env["data"]["items"][0]["name"] == "API_KEY" and "value" not in env["data"]["items"][0]

    code = cli.main(["secrets", "check", "--json", *_common(runs, routines)])
    env = _json(capsys)
    assert code == 0 and env["data"]["unresolved"] == 0 and env["data"]["items"][0]["source"] == "store"

    # env: reference unresolved → exit 1
    store = RoutineStore(routines)
    store.save(
        _script_payload(
            sid="env-ref",
            steps=[{"kind": "action", "action": "type", "args": {"text": "***", "secret": True, "secret_ref": "env:MISSING_KEY_X"}}],
        )
    )
    monkeypatch.delenv("MISSING_KEY_X", raising=False)
    code = cli.main(["secrets", "check", "--json", *_common(runs, routines)])
    env = _json(capsys)
    assert code == 1 and env["data"]["unresolved"] == 1
    monkeypatch.setenv("MISSING_KEY_X", "x")
    code = cli.main(["secrets", "check", "--json", *_common(runs, routines)])
    env = _json(capsys)
    assert code == 0 and env["data"]["unresolved"] == 0

    code = cli.main(["secrets", "remove", "API_KEY", "--json", *_common(runs, routines)])
    env = _json(capsys, err=True)
    assert code == 3 and env["error"]["code"] == "NEEDS_CONFIRM"
    code = cli.main(["secrets", "remove", "API_KEY", "--yes", "--json", *_common(runs, routines)])
    env = _json(capsys)
    assert code == 0 and env["data"]["removed"] is True
    code = cli.main(["secrets", "remove", "API_KEY", "--yes", "--json", *_common(runs, routines)])
    env = _json(capsys, err=True)
    assert code == 1 and env["error"]["code"] == "NOT_FOUND"


# ---------------------------------------------------------------------------
# cache / diagnostics / notify / completion
# ---------------------------------------------------------------------------


def test_cache_stats_and_clear(tmp_path: Path, capsys):
    runs, routines = _setup(tmp_path)
    frames_dir = runs / "desktop" / "frames"
    frames_dir.mkdir(parents=True)
    for index in range(70):
        path = frames_dir / f"seq_{index:04d}.jpg"
        path.write_bytes(b"x" * 10)
        os.utime(path, (time.time() - 1000 + index, time.time() - 1000 + index))
    (runs / "desktop" / "temp.tmp").write_bytes(b"t" * 5)
    (runs / "desktop" / "ocr_cache").mkdir()
    (runs / "desktop" / "ocr_cache" / "a.bin").write_bytes(b"o" * 7)

    code = cli.main(["cache", "stats", "--json", *_common(runs, routines)])
    env = _json(capsys)
    assert code == 0
    assert env["data"]["frames"] == {"files": 70, "bytes": 700}
    assert env["data"]["tmp"] == {"files": 1, "bytes": 5}
    assert env["data"]["ocr"] == {"files": 1, "bytes": 7}

    code = cli.main(["cache", "clear", "--what", "frames", "--json", *_common(runs, routines)])
    env = _json(capsys)
    assert code == 0 and env["data"]["dry_run"] is True and env["data"]["would_remove"] == 6
    assert len(list(frames_dir.glob("seq_*"))) == 70

    code = cli.main(["cache", "clear", "--what", "frames", "--apply", "--json", *_common(runs, routines)])
    env = _json(capsys)
    assert code == 0 and env["data"]["applied"] is True and env["data"]["removed"] == 6
    assert len(list(frames_dir.glob("seq_*"))) == 64

    code = cli.main(["cache", "clear", "--what", "tmp", "--apply", "--json", *_common(runs, routines)])
    env = _json(capsys)
    assert code == 0 and env["data"]["removed"] == 1 and not (runs / "desktop" / "temp.tmp").exists()

    code = cli.main(["cache", "clear", "--what", "ocr", "--apply", "--json", *_common(runs, routines)])
    env = _json(capsys)
    assert code == 0 and env["data"]["removed"] == 1

    code = cli.main(["cache", "clear", "--what", "tmp", "--apply", "--dry-run", "--json", *_common(runs, routines)])
    env = _json(capsys, err=True)
    assert code == 2 and env["error"]["code"] == "USAGE_ERROR"


def test_diagnostics_collect_redaction_and_include_flags(tmp_path: Path, capsys):
    runs, routines = _setup(tmp_path)
    canary = "CANARY-DIAG-SECRET-55"
    cfg = _make_cfg(runs, routines)
    maint._save_secrets(cfg, {"API_KEY": {"value": canary, "source": "stdin", "updated_at": "now"}})
    history = runs / "desktop" / "history.txt"
    history.parent.mkdir(parents=True, exist_ok=True)
    history.write_text(f"user said {canary}\n", encoding="utf-8")
    daemon_dir = runs / "daemon"
    daemon_dir.mkdir(parents=True, exist_ok=True)
    (daemon_dir / "daemon.jsonl").write_text(
        json.dumps({"ts": time.time(), "event": "job.failed", "reason": f"leaked {canary}"}) + "\n", encoding="utf-8"
    )
    frames_dir = runs / "desktop" / "frames"
    frames_dir.mkdir(parents=True, exist_ok=True)
    (frames_dir / "seq_0001.jpg").write_bytes(b"\xff\xd8fakejpeg")

    out = tmp_path / "diag.zip"
    code = cli.main(["diagnostics", "collect", "--out", str(out), "--runs-dir", str(runs), "--routines-dir", str(routines), "--json"])
    env = _json(capsys)
    assert code == 0 and env["data"]["canary_ok"] is True
    assert env["data"]["includes"] == {"frames": False, "text": False}
    assert env["data"]["canary_hits"] >= 1
    raw = out.read_bytes()
    assert canary.encode() not in raw
    with zipfile.ZipFile(out) as zf:
        names = set(zf.namelist())
        assert "manifest.json" in names and "doctor.json" in names and "daemon_status.json" in names
        assert "recent_failures.json" in names and "logs/daemon_tail.jsonl" in names
        assert not any(n.startswith("frames/") for n in names)
        assert not any(n.startswith("text/") for n in names)
        manifest = json.loads(zf.read("manifest.json"))
        assert manifest["schema"] == "skydive.diagnostics/v1"
        assert manifest["includes"] == {"frames": False, "text": False}
        log_text = zf.read("logs/daemon_tail.jsonl").decode("utf-8")
        assert canary not in log_text and "***" in log_text

    out2 = tmp_path / "diag_full.zip"
    code = cli.main(
        [
            "diagnostics",
            "collect",
            "--out",
            str(out2),
            "--include-frames",
            "--include-text",
            "--runs-dir",
            str(runs),
            "--routines-dir",
            str(routines),
            "--json",
        ]
    )
    env = _json(capsys)
    assert code == 0 and env["data"]["includes"] == {"frames": True, "text": True}
    with zipfile.ZipFile(out2) as zf:
        names = set(zf.namelist())
        assert any(n.startswith("frames/") for n in names)
        assert any(n.startswith("text/") for n in names)
        text = zf.read("text/history_tail.txt").decode("utf-8")
        assert canary not in text and "***" in text
    assert canary.encode() not in out2.read_bytes()


class _HookHandler(BaseHTTPRequestHandler):
    received: list[dict[str, Any]] = []

    def do_POST(self) -> None:  # noqa: N802
        length = int(self.headers.get("Content-Length", "0"))
        body = self.rfile.read(length).decode("utf-8")
        try:
            _HookHandler.received.append(json.loads(body))
        except ValueError:
            _HookHandler.received.append({"raw": body})
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"ok")

    def log_message(self, *_args: Any) -> None:  # silence test server
        return


def test_notify_test_webhook_success_and_failure(tmp_path: Path, capsys):
    runs, routines = _setup(tmp_path)
    _HookHandler.received = []
    server = HTTPServer(("127.0.0.1", 0), _HookHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        cfg_path = tmp_path / "config.toml"
        cfg_path.write_text(
            f'[notify]\nsystem = false\nwebhook_url = "http://127.0.0.1:{port}/hook"\n',
            encoding="utf-8",
        )
        code = cli.main(
            [
                "notify",
                "test",
                "--channel",
                "webhook",
                "--config",
                str(cfg_path),
                "--runs-dir",
                str(runs),
                "--routines-dir",
                str(routines),
                "--json",
            ]
        )
        env = _json(capsys)
        assert code == 0 and env["data"]["delivered"] is True
        assert _HookHandler.received and _HookHandler.received[0]["event"] == "notify.test"
    finally:
        server.shutdown()
        server.server_close()

    # unreachable webhook → failure with hint
    bad_cfg = tmp_path / "bad.toml"
    bad_cfg.write_text('[notify]\nsystem = false\nwebhook_url = "http://127.0.0.1:1/hook"\n', encoding="utf-8")
    code = cli.main(
        ["notify", "test", "--channel", "webhook", "--config", str(bad_cfg), "--runs-dir", str(runs), "--routines-dir", str(routines), "--json"]
    )
    env = _json(capsys, err=True)
    assert code == 1 and env["error"]["code"] == "EXECUTION_FAILED"


def test_completion_scripts_and_version(capsys):
    for shell, needle in (("bash", "complete -F"), ("zsh", "#compdef skydive-agent"), ("fish", "complete -c skydive-agent")):
        code = cli.main(["completion", shell])
        out = capsys.readouterr().out
        assert code == 0 and needle in out
    code = cli.main(["completion", "bash", "--json"])
    env = _json(capsys)
    assert code == 0 and env["data"]["shell"] == "bash" and "complete" in env["data"]["script"]

    code = cli.main(["--version"])
    out = capsys.readouterr().out
    assert code == 0 and out.strip().startswith("skydive-agent ")


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def _make_cfg(runs: Path, routines: Path):
    from skydive_agent.config import AppConfig

    cfg = AppConfig()
    cfg.context.runs_dir = str(runs)
    cfg.routines.dir = str(routines)
    return cfg
