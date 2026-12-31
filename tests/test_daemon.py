"""Tests for the PRD-10 background daemon (state DB, locks, scheduler, API, CLI, recovery)."""
from __future__ import annotations

import asyncio
import json
import os
import socket
import sqlite3
import threading
import time
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Any, AsyncIterator

import pytest
from starlette.testclient import TestClient
from zoneinfo import ZoneInfo

from skydive_agent import cli
from skydive_agent import cli_daemon
from skydive_agent.config import AppConfig
from skydive_agent.daemon import Daemon, DaemonError
from skydive_agent.daemon import locks as dlock
from skydive_agent.daemon import scheduler as sched
from skydive_agent.daemon.store import SCHEMA_VERSION, StateDB
from skydive_agent.routines.store import RoutineStore, dump_yaml

GOAL = "打开计算器"


def _script_payload(
    steps: list[dict[str, Any]] | None = None,
    *,
    sid: str = "calc-open",
    params: dict[str, Any] | None = None,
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


def _cfg(tmp_path: Path, **overrides: Any) -> AppConfig:
    cfg = AppConfig()
    cfg.context.runs_dir = str(tmp_path / "runs")
    cfg.context.restore_recent_memory = False
    cfg.agent.dry_run = True
    cfg.agent.auto_capture_screen = False
    cfg.routines.dir = str(tmp_path / "routines")
    cfg.daemon.host = "127.0.0.1"
    cfg.notify.system = False
    cfg.notify.webhook_url = ""
    cfg.notify.im = False
    for key, value in overrides.items():
        target, _, attr = key.partition("__")
        section = getattr(cfg, target)
        setattr(section, attr, value)
    RoutineStore(cfg.routines.dir).save(_script_payload())
    return cfg


def _api_headers(daemon: Daemon) -> dict[str, str]:
    return {"Authorization": f"Bearer {daemon.token}"}


# ---------------------------------------------------------------------------
# state DB
# ---------------------------------------------------------------------------


def test_state_db_migration_and_corrupt_backup(tmp_path: Path):
    path = tmp_path / "state.db"
    db = StateDB(path).open()
    assert db.schema_version == SCHEMA_VERSION
    job = db.create_job(
        {
            "id": "job_test",
            "routine_id": "calc-open",
            "mode": "dry_run",
            "trigger": "manual",
            "state": "queued",
            "created_at": time.time(),
            "timeout_ms": 1000,
        }
    )
    assert job["params"] == {}
    db.add_event("job_test", "job.submitted", {"x": 1})
    db.backup()
    db.close()

    # corrupt the live file → open restores from .bak and keeps the corrupt copy
    path.write_bytes(b"not a sqlite database")
    db2 = StateDB(path).open()
    assert db2.recovered_from_backup is True
    assert db2.get_job("job_test")["routine_id"] == "calc-open"
    assert any(p.name.startswith("state.db.corrupt.") for p in tmp_path.iterdir())
    db2.close()

    # corrupt with no backup → explicit DB_CORRUPT error (never silently overwrite)
    path2 = tmp_path / "no_backup.db"
    path2.write_bytes(b"garbage")
    with pytest.raises(DaemonError) as excinfo:
        StateDB(path2).open()
    assert excinfo.value.code == "DB_CORRUPT"
    # the bad file is either renamed to *.corrupt.* or left untouched (never overwritten)
    assert any(p.name.startswith("no_backup.db.corrupt.") for p in tmp_path.iterdir()) or path2.exists()

    # old schema version migrates after backing up
    old = tmp_path / "old.db"
    conn = sqlite3.connect(str(old))
    conn.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    conn.execute("INSERT INTO meta VALUES('schema_version', '0')")
    conn.commit()
    conn.close()
    db3 = StateDB(old).open()
    assert db3.migrated_from_version == 0 and db3.schema_version == SCHEMA_VERSION
    db3.close()
    assert (tmp_path / "old.db.bak").is_file()

    # newer schema is refused
    new = tmp_path / "new.db"
    conn = sqlite3.connect(str(new))
    conn.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    conn.execute("INSERT INTO meta VALUES('schema_version', '99')")
    conn.commit()
    conn.close()
    with pytest.raises(DaemonError) as excinfo2:
        StateDB(new).open()
    assert excinfo2.value.code == "DB_CORRUPT"


# ---------------------------------------------------------------------------
# pid lock + offline CLI
# ---------------------------------------------------------------------------


def test_pid_lock_single_instance_and_offline_cli(tmp_path: Path, capsys):
    path = tmp_path / "daemon.pid"
    lock1 = dlock.PidLock(path)
    lock1.acquire()
    lock2 = dlock.PidLock(path)
    with pytest.raises(DaemonError) as excinfo:
        lock2.acquire()
    assert excinfo.value.code == "LOCKED"
    assert f"pid={os.getpid()}" in excinfo.value.message
    lock1.release()
    lock2.acquire()
    lock2.release()

    # daemon status when not running degrades gracefully (exit 0, available=false)
    code = cli.main(
        ["daemon", "status", "--runs-dir", str(tmp_path / "runs"), "--daemon-url", "http://127.0.0.1:65530", "--json"]
    )
    env = json.loads(capsys.readouterr().out)
    assert code == 0 and env["ok"] is True
    assert env["data"]["available"] is False and env["data"]["running"] is False

    # job submit when daemon is unavailable → exit 6 DAEMON_UNAVAILABLE
    code = cli.main(
        [
            "job",
            "submit",
            "--routine",
            "calc-open",
            "--runs-dir",
            str(tmp_path / "runs"),
            "--daemon-url",
            "http://127.0.0.1:65530",
            "--json",
        ]
    )
    env = json.loads(capsys.readouterr().err)
    assert code == 6 and env["error"]["code"] == "DAEMON_UNAVAILABLE"
    assert "daemon start" in env["error"]["hint"]


# ---------------------------------------------------------------------------
# API auth / jobs / schedules
# ---------------------------------------------------------------------------


def test_api_auth_healthz_and_job_submission(tmp_path: Path):
    cfg = _cfg(tmp_path)
    daemon = Daemon(cfg)
    asyncio.run(daemon.startup())
    try:
        with TestClient(daemon.app) as client:
            health = client.get("/healthz")
            assert health.status_code == 200
            assert health.json()["status"] == "ok" and "token" not in health.text

            resp = client.get("/v1/jobs")
            assert resp.status_code == 401
            err = resp.json()["error"]
            assert err["code"] == "UNAUTHORIZED" and err["hint"]

            resp = client.get("/v1/jobs", headers={"Authorization": "Bearer wrong"})
            assert resp.status_code == 401

            headers = _api_headers(daemon)
            resp = client.get("/v1/jobs", headers=headers)
            assert resp.status_code == 200 and resp.json()["data"]["items"] == []

            resp = client.get("/v1/daemon/status", headers=headers)
            assert resp.status_code == 200
            status = resp.json()["data"]
            assert status["status"] == "running" and status["schema_version"] == SCHEMA_VERSION

            resp = client.get("/v1/daemon/metrics", headers=headers)
            assert resp.status_code == 200 and "jobs_total" in resp.json()["data"]

            # submit + idempotency dedupe
            body = {"routine_id": "calc-open", "dry_run": True, "idempotency_key": "idem-1"}
            resp = client.post("/v1/jobs", json=body, headers=headers)
            assert resp.status_code == 201, resp.text
            job = resp.json()["data"]["job"]
            assert job["state"] == "queued" and job["mode"] == "dry_run"
            assert job["params"] == {}

            resp = client.post("/v1/jobs", json=body, headers=headers)
            assert resp.status_code == 200
            data = resp.json()["data"]
            assert data["deduped"] is True and data["job"]["id"] == job["id"]

            # validation errors
            resp = client.post("/v1/jobs", json={"routine_id": "missing"}, headers=headers)
            assert resp.status_code == 404 and resp.json()["error"]["code"] == "NOT_FOUND"
            resp = client.post("/v1/jobs", json={"routine_id": "calc-open", "params": "x"}, headers=headers)
            assert resp.status_code == 400 and resp.json()["error"]["field"] == "params"

            # get + log + cancel queued
            resp = client.get(f"/v1/jobs/{job['id']}", headers=headers)
            assert resp.status_code == 200
            assert [e["kind"] for e in resp.json()["data"]["events"]] == ["job.submitted"]
            resp = client.get(f"/v1/jobs/{job['id']}/log", headers=headers)
            assert resp.status_code == 200 and resp.json()["data"]["lines"]
            resp = client.post(f"/v1/jobs/{job['id']}/cancel", json={"reason": "no_need"}, headers=headers)
            assert resp.status_code == 200
            assert resp.json()["data"]["job"]["state"] == "cancelled"
            # retry cancelled job creates a new queued job
            resp = client.post(f"/v1/jobs/{job['id']}/retry", json={}, headers=headers)
            assert resp.status_code == 201
            retried = resp.json()["data"]["job"]
            assert retried["retry_of"] == job["id"] and retried["state"] == "queued"
    finally:
        asyncio.run(daemon.shutdown())


def test_api_queue_full_and_quota(tmp_path: Path):
    cfg = _cfg(tmp_path, daemon__max_queue=1, daemon__max_jobs_per_day=2)
    daemon = Daemon(cfg)
    asyncio.run(daemon.startup())
    try:
        with TestClient(daemon.app) as client:
            headers = _api_headers(daemon)
            resp = client.post("/v1/jobs", json={"routine_id": "calc-open", "dry_run": True}, headers=headers)
            assert resp.status_code == 201
            resp = client.post("/v1/jobs", json={"routine_id": "calc-open", "dry_run": True}, headers=headers)
            assert resp.status_code == 429
            assert resp.json()["error"]["code"] == "QUEUE_FULL"

            # remove queue pressure by cancelling, then hit the daily quota
            job_id = daemon.db.list_jobs(limit=1)[0][0]["id"]
            daemon.cancel_job(job_id, reason="test")
            resp = client.post("/v1/jobs", json={"routine_id": "calc-open", "dry_run": True}, headers=headers)
            assert resp.status_code == 201
            job2 = resp.json()["data"]["job"]["id"]
            daemon.cancel_job(job2, reason="test")
            resp = client.post("/v1/jobs", json={"routine_id": "calc-open", "dry_run": True}, headers=headers)
            assert resp.status_code == 429
            assert resp.json()["error"]["code"] == "QUOTA_EXCEEDED"
    finally:
        asyncio.run(daemon.shutdown())


# ---------------------------------------------------------------------------
# worker: run / failure / notifications / secret redaction / destructive
# ---------------------------------------------------------------------------


def test_tick_runs_dry_run_job_and_records_events(tmp_path: Path):
    cfg = _cfg(tmp_path)

    async def scenario():
        daemon = Daemon(cfg)
        await daemon.startup()
        job, _ = daemon.submit_job({"routine_id": "calc-open", "dry_run": True})
        await daemon.tick()
        assert await daemon.wait_idle(5.0)
        final = daemon.db.get_job(job["id"])
        assert final["state"] == "succeeded" and final["result"] == "completed"
        assert final["started_at"] is not None and final["finished_at"] is not None
        kinds = [e["kind"] for e in daemon.db.list_events(job["id"])]
        assert kinds[:3] == ["job.submitted", "job.leased", "job.started"]
        assert "job.finished" in kinds
        assert Path(final["log_path"]).is_file()
        assert daemon.desktop_lock.status()["locked"] is False
        status = daemon.status()
        assert status["jobs"]["total"] == 1 and status["worker"]["busy"] is False
        metrics = daemon.metrics()
        assert metrics["jobs_total"].get("succeeded") == 1
        assert metrics["job_duration_ms_avg"] >= 0
        await daemon.shutdown()

    asyncio.run(scenario())


def test_failed_job_records_divergence_and_notifies(tmp_path: Path):
    cfg = _cfg(tmp_path)

    async def failing_runner(job, cancel_event):
        return {"status": "failed", "reason": "boom", "divergence_id": "div_test_123456"}

    async def scenario():
        daemon = Daemon(cfg, runner=failing_runner)
        await daemon.startup()
        job, _ = daemon.submit_job({"routine_id": "calc-open", "dry_run": True})
        await daemon.tick()
        await daemon.wait_idle(5.0)
        final = daemon.db.get_job(job["id"])
        assert final["state"] == "failed" and final["result"] == "failed"
        assert final["divergence_id"] == "div_test_123456"
        assert final["reason"] == "boom"
        assert daemon.notifier.sent_count == 1
        events = [e["kind"] for e in daemon.db.list_events(job["id"])]
        assert "job.failed" in events
        log_text = Path(final["log_path"]).read_text(encoding="utf-8")
        assert "div_test_123456" in log_text
        await daemon.shutdown()

    asyncio.run(scenario())


def test_secret_params_are_redacted_everywhere(tmp_path: Path):
    cfg = _cfg(tmp_path)
    store = RoutineStore(cfg.routines.dir)
    store.save(
        _script_payload(
            [{"kind": "action", "action": "open_app", "args": {"text": "{code}"}}],
            sid="secret-test",
            params={"code": {"type": "string", "secret": True}},
        )
    )
    canary = "CANARY-DAEMON-SECRET-77"

    async def scenario():
        daemon = Daemon(cfg)
        await daemon.startup()
        job, _ = daemon.submit_job({"routine_id": "secret-test", "params": {"code": canary}, "dry_run": True})
        assert job["params"]["code"] == "***"
        await daemon.tick()
        await daemon.wait_idle(5.0)
        job_text = json.dumps(daemon.db.get_job(job["id"]), ensure_ascii=False)
        events_text = json.dumps(daemon.db.list_events(job["id"]), ensure_ascii=False)
        log_text = Path(daemon.log_path).read_text(encoding="utf-8")
        jsonl_text = Path(daemon.jsonl_path).read_text(encoding="utf-8")
        job_log = Path(daemon.db.get_job(job["id"])["log_path"]).read_text(encoding="utf-8")
        for blob in (job_text, events_text, log_text, jsonl_text, job_log):
            assert canary not in blob
        await daemon.shutdown()

    asyncio.run(scenario())


def test_destructive_step_blocked_in_background(tmp_path: Path):
    cfg = _cfg(tmp_path)
    store = RoutineStore(cfg.routines.dir)
    store.save(_script_payload([{"kind": "action", "action": "delete", "args": {"path": "/tmp/x"}}], sid="delete-test"))

    async def scenario():
        daemon = Daemon(cfg)
        await daemon.startup()
        job, _ = daemon.submit_job({"routine_id": "delete-test", "dry_run": True})
        await daemon.tick()
        await daemon.wait_idle(5.0)
        final = daemon.db.get_job(job["id"])
        assert final["state"] == "failed"
        assert "POLICY_BLOCKED" in (final["reason"] or "")
        await daemon.shutdown()

    asyncio.run(scenario())


# ---------------------------------------------------------------------------
# defer / cancel / preempt / recovery
# ---------------------------------------------------------------------------


def test_user_activity_defers_then_requeues_when_idle(tmp_path: Path):
    cfg = _cfg(tmp_path, daemon__defer_before_start_s=0, daemon__idle_grace_s=3)

    async def scenario():
        daemon = Daemon(cfg)
        await daemon.startup()
        dlock.write_user_activity(daemon.activity_path, active=True, source="serve")
        job, _ = daemon.submit_job({"routine_id": "calc-open", "dry_run": True})
        await daemon.tick()
        assert daemon.db.get_job(job["id"])["state"] == "deferred"
        assert daemon.db.get_job(job["id"])["reason"] == "user_active"
        assert daemon.desktop_lock.status()["locked"] is False

        # still busy → stays deferred
        await daemon.tick()
        assert daemon.db.get_job(job["id"])["state"] == "deferred"

        # idle → requeued and executed
        dlock.write_user_activity(daemon.activity_path, active=False, source="serve")
        await daemon.tick()
        assert await daemon.wait_idle(5.0)
        assert daemon.db.get_job(job["id"])["state"] == "succeeded"
        await daemon.shutdown()

    asyncio.run(scenario())


def test_screen_locked_defers_job(tmp_path: Path):
    cfg = _cfg(tmp_path, daemon__defer_before_start_s=0)

    async def scenario():
        daemon = Daemon(cfg)
        await daemon.startup()
        dlock.write_user_activity(daemon.activity_path, active=False, screen_locked=True)
        job, _ = daemon.submit_job({"routine_id": "calc-open", "dry_run": True})
        await daemon.tick()
        deferred = daemon.db.get_job(job["id"])
        assert deferred["state"] == "deferred" and deferred["reason"] == "screen_locked"
        assert daemon.desktop_lock.status()["locked"] is False
        await daemon.shutdown()

    asyncio.run(scenario())


def test_cancel_running_job_at_cancel_point(tmp_path: Path):
    cfg = _cfg(tmp_path)

    async def scenario():
        daemon = Daemon(cfg)
        await daemon.startup()
        started = asyncio.Event()

        async def runner(job, cancel_event):
            started.set()
            await cancel_event.wait()
            return {"status": "cancelled", "reason": "api_cancel"}

        daemon._runner = runner
        job, _ = daemon.submit_job({"routine_id": "calc-open", "dry_run": True})
        await daemon.tick()
        await asyncio.wait_for(started.wait(), 2.0)
        assert daemon.desktop_lock.status()["locked"] is True
        daemon.cancel_job(job["id"], reason="api_cancel")
        assert await daemon.wait_idle(3.0)
        final = daemon.db.get_job(job["id"])
        assert final["state"] == "cancelled" and final["reason"] == "api_cancel"
        assert daemon.desktop_lock.status()["locked"] is False
        kinds = [e["kind"] for e in daemon.db.list_events(job["id"])]
        assert "job.cancel_requested" in kinds and "job.cancelled" in kinds
        await daemon.shutdown()

    asyncio.run(scenario())


def test_preempt_requeues_scheduled_job_once(tmp_path: Path):
    cfg = _cfg(tmp_path, daemon__on_preempt="requeue")

    async def scenario():
        daemon = Daemon(cfg)
        await daemon.startup()
        started = asyncio.Event()

        async def runner(job, cancel_event):
            started.set()
            await cancel_event.wait()
            return {"status": "cancelled", "reason": "superseded"}

        daemon._runner = runner
        job = daemon._insert_job(
            routine_id="calc-open",
            routine_version=1,
            mode="dry_run",
            params={},
            trigger="interval",
            schedule_id="sch_test",
            priority=2,
            created_by="scheduler",
            timeout_ms=10000,
            not_after_at=daemon._now() + 3600,
        )
        await daemon.tick()
        await asyncio.wait_for(started.wait(), 2.0)
        dlock.request_preempt(daemon.preempt_path, "superseded")
        await daemon.tick()
        await daemon.wait_idle(3.0)
        old = daemon.db.get_job(job["id"])
        assert old["state"] == "cancelled" and old["reason"] == "superseded"
        items, total = daemon.db.list_jobs()
        requeued = [i for i in items if i.get("retry_of") == job["id"]]
        assert total == 2 and len(requeued) == 1
        assert requeued[0]["state"] == "queued" and requeued[0]["trigger"] == "interval"
        await daemon.shutdown()

    asyncio.run(scenario())


def test_crash_recovery_orphans_running_and_keeps_queued(tmp_path: Path):
    cfg = _cfg(tmp_path)

    async def scenario():
        daemon = Daemon(cfg)
        await daemon.startup()
        running, _ = daemon.submit_job({"routine_id": "calc-open", "dry_run": True})
        queued, _ = daemon.submit_job({"routine_id": "calc-open", "dry_run": True})
        daemon.db.update_job(
            running["id"],
            state="running",
            started_at=time.time() - 30,
            lease_until=time.time() - 10,
        )
        daemon.db.add_event(running["id"], "job.started", {})
        # simulate a crashed process that left a desktop lock behind
        daemon.desktop_lock_path.write_text(
            json.dumps({"holder": "daemon", "pid": 999999, "job_id": running["id"], "acquired_at": time.time()}),
            encoding="utf-8",
        )
        daemon.db.close()
        daemon.pid_lock.release()

        daemon2 = Daemon(cfg)
        await daemon2.startup()
        orphaned = daemon2.db.get_job(running["id"])
        assert orphaned["state"] == "orphaned" and orphaned["result"] == "failed"
        assert orphaned["reason"] == "daemon_restarted"
        assert daemon2.db.get_job(queued["id"])["state"] == "queued"
        assert daemon2.desktop_lock.status()["locked"] is False
        kinds = [e["kind"] for e in daemon2.db.list_events(running["id"])]
        assert "job.orphaned" in kinds
        log_text = Path(daemon2.jsonl_path).read_text(encoding="utf-8")
        assert "daemon.recovered" in log_text
        assert daemon2.notifier.sent_count >= 1
        await daemon2.shutdown()

    asyncio.run(scenario())


# ---------------------------------------------------------------------------
# scheduler
# ---------------------------------------------------------------------------


def test_cron_parser_and_next_fire():
    parsed = sched.parse_cron("0 9 * * 1-5")
    assert 9 in parsed["hours"] and 0 in parsed["minutes"]
    tz = ZoneInfo("Asia/Shanghai")
    base = datetime(2026, 12, 21, 8, 0, tzinfo=tz).timestamp()  # Monday
    nxt = sched.next_cron_fire("0 9 * * 1-5", base, "Asia/Shanghai")
    assert datetime.fromtimestamp(nxt, tz).strftime("%Y-%m-%d %H:%M") == "2026-12-21 09:00"
    # Friday 09:00 → next is Monday 09:00
    fri = datetime(2026, 12, 25, 9, 0, tzinfo=tz).timestamp()
    nxt2 = sched.next_cron_fire("0 9 * * 1-5", fri, "Asia/Shanghai")
    assert datetime.fromtimestamp(nxt2, tz).strftime("%Y-%m-%d %H:%M") == "2026-12-28 09:00"
    # invalid expressions
    with pytest.raises(DaemonError) as excinfo:
        sched.parse_cron("0 9 * *")
    assert excinfo.value.field == "cron"
    with pytest.raises(DaemonError):
        sched.parse_cron("61 * * * *")
    with pytest.raises(DaemonError):
        sched.validate_schedule_expr("interval", {"every_s": 0})
    with pytest.raises(DaemonError):
        sched.validate_schedule_expr("cron", {"cron": "0 9 * * *", "timezone": "Not/AZone"})
    assert sched.in_quiet_hours("23:00-07:00", datetime(2026, 1, 1, 23, 30).timestamp()) is True
    assert sched.in_quiet_hours("23:00-07:00", datetime(2026, 1, 1, 12, 0).timestamp()) is False


def test_scheduler_fires_interval_overlap_misfire_and_quiet_hours(tmp_path: Path):
    cfg = _cfg(tmp_path)
    cfg.daemon.quiet_hours = ""
    cfg.scheduler.tick_ms = 1000

    async def scenario():
        daemon = Daemon(cfg)
        await daemon.startup()
        schedule = daemon.create_schedule(
            {"routine_id": "calc-open", "kind": "interval", "expr": {"every_s": 2}, "misfire_policy": "skip"}
        )
        sid = schedule["id"]
        now = daemon._now()
        daemon.db.update_schedule(sid, next_fire_at=now - 0.1)
        await daemon.tick()
        await daemon.wait_idle(5.0)
        jobs, total = daemon.db.list_jobs(schedule_id=sid)
        assert total == 1 and jobs[0]["trigger"] == "interval" and jobs[0]["state"] == "succeeded"
        updated = daemon.db.get_schedule(sid)
        assert updated["next_fire_at"] > now and updated["last_fire_at"] is not None

        # overlap skip: active job for the schedule blocks a new one
        daemon._insert_job(
            routine_id="calc-open",
            routine_version=1,
            mode="dry_run",
            params={},
            trigger="interval",
            schedule_id=sid,
            priority=2,
            created_by="scheduler",
            timeout_ms=10000,
            not_after_at=daemon._now() + 3600,
        )
        daemon.db.update_schedule(sid, next_fire_at=daemon._now() - 0.1)
        await daemon.tick()
        _jobs, total_after = daemon.db.list_jobs(schedule_id=sid)
        assert total_after == 2  # skipped overlap, no third job
        assert "job.skipped_overlap" in Path(daemon.jsonl_path).read_text(encoding="utf-8")

        # misfire skip: far-past due time produces no job
        schedule_skip = daemon.create_schedule(
            {"routine_id": "calc-open", "kind": "interval", "expr": {"every_s": 60}, "misfire_policy": "skip"}
        )
        daemon.db.update_schedule(schedule_skip["id"], next_fire_at=daemon._now() - 1000)
        await daemon.tick()
        assert daemon.db.list_jobs(schedule_id=schedule_skip["id"])[1] == 0

        # misfire run_once: far-past due time runs exactly one job
        schedule_once = daemon.create_schedule(
            {"routine_id": "calc-open", "kind": "interval", "expr": {"every_s": 60}, "misfire_policy": "run_once"}
        )
        daemon.db.update_schedule(schedule_once["id"], next_fire_at=daemon._now() - 1000)
        await daemon.tick()
        await daemon.wait_idle(5.0)
        assert daemon.db.list_jobs(schedule_id=schedule_once["id"])[1] == 1

        # quiet hours blocks scheduled jobs
        daemon.cfg.daemon.quiet_hours = "00:00-23:59"
        schedule_quiet = daemon.create_schedule(
            {"routine_id": "calc-open", "kind": "interval", "expr": {"every_s": 60}}
        )
        daemon.db.update_schedule(schedule_quiet["id"], next_fire_at=daemon._now() - 0.1)
        await daemon.tick()
        assert daemon.db.list_jobs(schedule_id=schedule_quiet["id"])[1] == 0
        assert "schedule.quiet_hours" in Path(daemon.jsonl_path).read_text(encoding="utf-8")
        await daemon.shutdown()

    asyncio.run(scenario())


# ---------------------------------------------------------------------------
# service install / uninstall
# ---------------------------------------------------------------------------


def test_install_and_uninstall_service_files(tmp_path: Path, monkeypatch, capsys):
    cfg = _cfg(tmp_path)
    home = tmp_path / "home"
    data = cli_daemon.install_service(cfg, config_arg="", home=home)
    path = Path(data["path"])
    assert path.is_file() and data["installed"] is True
    text = path.read_text(encoding="utf-8")
    assert "daemon" in text and "run" in text
    assert str(home) in str(path)

    removed = cli_daemon.uninstall_service(cfg, home=home)
    assert removed["removed"] is True and not path.exists()

    # --purge-data without --yes → exit 3 NEEDS_CONFIRM
    svc = tmp_path / "svc.plist"
    monkeypatch.setattr(cli_daemon, "_service_file_path", lambda home=None: ("launchd", svc))
    code = cli.main(
        ["daemon", "uninstall-service", "--purge-data", "--runs-dir", str(tmp_path / "runs"), "--json"]
    )
    env = json.loads(capsys.readouterr().err)
    assert code == 3 and env["error"]["code"] == "NEEDS_CONFIRM"


# ---------------------------------------------------------------------------
# end-to-end daemon thread + CLI
# ---------------------------------------------------------------------------


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def test_daemon_end_to_end_cli(tmp_path: Path, capsys):
    port = _free_port()
    cfg = _cfg(tmp_path)
    cfg.daemon.port = port
    cfg.scheduler.tick_ms = 100
    runs_dir = tmp_path / "runs"
    config_path = tmp_path / "config.toml"
    config_path.write_text(
        f"[routines]\ndir = {json.dumps(str(cfg.routines.dir))}\n\n[daemon]\nport = {port}\n\n[notify]\nsystem = false\n\n[agent]\ndry_run = true\n",
        encoding="utf-8",
    )
    daemon = Daemon(cfg)
    thread = threading.Thread(target=lambda: asyncio.run(daemon.run()), daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{port}"
    try:
        ready = False
        for _ in range(60):
            time.sleep(0.1)
            try:
                with urllib.request.urlopen(base + "/healthz", timeout=0.5) as resp:  # noqa: S310
                    if resp.status == 200:
                        ready = True
                        break
            except Exception:
                continue
        assert ready, "daemon did not become ready"
        common = ["--config", str(config_path), "--runs-dir", str(runs_dir), "--json"]

        code = cli.main(["job", "submit", "--routine", "calc-open", "--dry-run", *common])
        env = json.loads(capsys.readouterr().out)
        assert code == 0 and env["ok"] is True
        job_id = env["data"]["job"]["id"]

        final = None
        for _ in range(60):
            time.sleep(0.1)
            code = cli.main(["job", "show", job_id, *common])
            env = json.loads(capsys.readouterr().out)
            assert code == 0
            final = env["data"]["job"]
            if final["state"] in ("succeeded", "failed", "cancelled"):
                break
        assert final is not None and final["state"] == "succeeded"

        code = cli.main(["job", "list", "--state", "succeeded", *common])
        env = json.loads(capsys.readouterr().out)
        assert code == 0 and any(i["id"] == job_id for i in env["data"]["items"])

        code = cli.main(["schedule", "add", "--routine", "calc-open", "--every", "60", *common])
        env = json.loads(capsys.readouterr().out)
        assert code == 0 and env["data"]["schedule"]["kind"] == "interval"
        schedule_id = env["data"]["schedule"]["id"]
        code = cli.main(["schedule", "list", *common])
        env = json.loads(capsys.readouterr().out)
        assert code == 0 and any(s["id"] == schedule_id for s in env["data"]["items"])

        code = cli.main(["daemon", "status", *common])
        env = json.loads(capsys.readouterr().out)
        assert code == 0 and env["data"]["available"] is True

        code = cli.main(["daemon", "stop", *common])
        env = json.loads(capsys.readouterr().out)
        assert code == 0 and env["data"]["stopped"] is True
        thread.join(timeout=8.0)
        assert not thread.is_alive()
    finally:
        if thread.is_alive():
            # best effort: ask the in-process daemon to stop
            daemon._stop_requested = True
            thread.join(timeout=3.0)


def test_watch_schedule_evaluates_screen_diff_and_cooldown(tmp_path: Path):
    cfg = _cfg(tmp_path)
    store = RoutineStore(cfg.routines.dir)
    watch_payload = _script_payload(sid="watch-mail")
    watch_payload["mode"] = "watch"
    store.save(watch_payload)
    # task-mode script cannot be bound to a watch schedule
    with pytest.raises(DaemonError) as excinfo:
        Daemon(cfg).create_schedule({"routine_id": "calc-open", "kind": "watch", "expr": {}})
    assert excinfo.value.code == "VALIDATION_ERROR" and excinfo.value.field == "kind"

    samples = iter([0.0, 0.5, 0.5])

    async def scenario():
        daemon = Daemon(cfg, watch_sampler=lambda: next(samples))
        await daemon.startup()
        schedule = daemon.create_schedule(
            {"routine_id": "watch-mail", "kind": "watch", "expr": {"every_ms": 1000, "cooldown_ms": 5000}}
        )
        sid = schedule["id"]
        now = daemon._now()
        daemon.db.update_schedule(sid, next_fire_at=now - 0.1)
        await daemon.tick()  # diff 0.0 → below threshold → no job
        assert daemon.db.list_jobs(schedule_id=sid)[1] == 0
        daemon.db.update_schedule(sid, next_fire_at=daemon._now() - 0.1)
        await daemon.tick()  # diff 0.5 → hit → job created
        await daemon.wait_idle(5.0)
        jobs, total = daemon.db.list_jobs(schedule_id=sid)
        assert total == 1 and jobs[0]["trigger"] == "watch" and jobs[0]["state"] == "succeeded"
        updated = daemon.db.get_schedule(sid)
        assert updated["next_fire_at"] >= daemon._now() + 4.0  # cooldown applied
        assert "watch.hit" in Path(daemon.jsonl_path).read_text(encoding="utf-8")
        await daemon.shutdown()

    asyncio.run(scenario())


def test_daemon_stop_cancels_running_job_within_grace(tmp_path: Path):
    cfg = _cfg(tmp_path, daemon__shutdown_grace_s=1)

    async def scenario():
        daemon = Daemon(cfg)
        await daemon.startup()
        started = asyncio.Event()

        async def runner(job, cancel_event):
            started.set()
            await cancel_event.wait()
            return {"status": "cancelled", "reason": "daemon_stop"}

        daemon._runner = runner
        job, _ = daemon.submit_job({"routine_id": "calc-open", "dry_run": True})
        await daemon.tick()
        await asyncio.wait_for(started.wait(), 2.0)
        await daemon.shutdown(reason="daemon_stop")
        final = daemon.db.get_job(job["id"]) if False else None
        # DB is closed after shutdown; reopen to verify persisted state
        check = StateDB(daemon.data_dir / "state.db").open()
        try:
            stored = check.get_job(job["id"])
            assert stored["state"] == "cancelled" and stored["reason"] == "daemon_stop"
        finally:
            check.close()
        assert daemon.desktop_lock.status()["locked"] is False

    asyncio.run(scenario())
