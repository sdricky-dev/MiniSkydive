"""Daemon core: lifecycle, worker, scheduler loop, recovery, notifications and HTTP control API."""
from __future__ import annotations

import asyncio
import copy
import hmac
import json
import os
import random
import secrets
import shutil
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from ..config import AppConfig
from .errors import DaemonError
from .locks import (
    DesktopLock,
    PidLock,
    consume_preempt,
    pid_alive,
    user_busy_reason,
    write_user_activity,
)
from .notify import Notifier
from .scheduler import (
    compute_next_fire,
    in_quiet_hours,
    parse_quiet_hours,
    validate_schedule_expr,
)
from .store import StateDB

API_SCHEMA = "skydive.api/v1"
TERMINAL_STATES = ("succeeded", "failed", "cancelled", "expired", "orphaned")
ACTIVE_STATES = ("queued", "deferred", "leased", "running")
_SECRET_HINTS = ("password", "passwd", "pwd", "token", "api_key", "apikey", "secret", "credential")
_DESTRUCTIVE_ACTIONS = frozenset({"delete", "remove", "rm", "format", "shutdown", "uninstall", "erase"})


def _now_str(ts: float | None = None) -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(time.time() if ts is None else ts))


def _api_meta() -> dict[str, str]:
    return {
        "trace_id": f"tr_{time.strftime('%Y%m%dT%H%M%S')}_{uuid.uuid4().hex[:6]}",
        "ts": _now_str(),
    }


def _api_ok(data: Any, *, status_code: int = 200) -> JSONResponse:
    return JSONResponse(
        {"schema": API_SCHEMA, "ok": True, "data": data, "meta": _api_meta()},
        status_code=status_code,
    )


def _api_error(exc: DaemonError) -> JSONResponse:
    return JSONResponse(
        {"schema": API_SCHEMA, "ok": False, "data": None, "error": exc.to_dict(), "meta": _api_meta()},
        status_code=exc.http_status,
    )


def _is_loopback_host(host: str) -> bool:
    return str(host or "").strip() in ("127.0.0.1", "localhost", "::1", "::ffff:127.0.0.1")


def _has_destructive_step(script: Any) -> bool:
    for step in script.all_steps():
        action = str(getattr(step, "action", "") or "").strip().lower()
        if action in _DESTRUCTIVE_ACTIONS:
            return True
        args = getattr(step, "args", None) or {}
        if isinstance(args, Mapping) and bool(args.get("destructive")):
            return True
    return False


def _secret_param_names(script: Any) -> set[str]:
    names: set[str] = set()
    for name, spec in (getattr(script, "params", None) or {}).items():
        if isinstance(spec, Mapping) and spec.get("secret"):
            names.add(str(name))
        lowered = str(name).lower()
        if any(hint in lowered for hint in _SECRET_HINTS):
            names.add(str(name))
    return names


def _sanitize_params(script: Any, params: Mapping[str, Any] | None) -> dict[str, Any]:
    from ..routines.divergence import redact_value

    secret_names = _secret_param_names(script)
    clean = redact_value(dict(params or {}), secret_keys=secret_names)
    return clean if isinstance(clean, dict) else {}


class Daemon:
    """Single-instance background daemon (jobs, schedules, watch, notifications)."""

    def __init__(
        self,
        cfg: AppConfig,
        *,
        runner: Callable[[Mapping[str, Any], asyncio.Event], Any] | None = None,
        now_fn: Callable[[], float] | None = None,
        watch_sampler: Callable[[], float | None] | None = None,
    ) -> None:
        self.cfg = cfg
        self._now = now_fn or time.time
        self._runner = runner
        self._watch_sampler = watch_sampler
        self._last_watch_gray: bytes | None = None
        self._rng = random.Random(0)
        if int(cfg.daemon.concurrency) != 1:
            raise DaemonError(
                "VALIDATION_ERROR",
                f"daemon.concurrency 只允许 1（GUI 作业串行），实际为 {cfg.daemon.concurrency}",
                field="daemon.concurrency",
                hint="把 config.toml 的 [daemon] concurrency 改回 1",
            )
        if not _is_loopback_host(cfg.daemon.host) and not cfg.daemon.allow_remote:
            raise DaemonError(
                "VALIDATION_ERROR",
                f"daemon.host={cfg.daemon.host!r} 不是回环地址，但 allow_remote=false",
                field="daemon.host",
                hint="使用 127.0.0.1，或显式设置 [daemon] allow_remote=true（注意 v1 不做 TLS）",
            )
        parse_quiet_hours(cfg.daemon.quiet_hours)
        parse_quiet_hours(cfg.notify.quiet_hours)
        self.runs_dir = Path(str(cfg.context.runs_dir)).expanduser()
        self.data_dir = self.runs_dir / "daemon"
        self.jobs_dir = self.data_dir / "jobs"
        self.log_path = self.data_dir / "daemon.log"
        self.jsonl_path = self.data_dir / "daemon.jsonl"
        self.token_path = self.data_dir / "token"
        self.pid_path = self.data_dir / "daemon.pid"
        self.desktop_lock_path = self.data_dir / "desktop.lock"
        self.activity_path = self.data_dir / "user_activity.json"
        self.preempt_path = self.data_dir / "preempt"
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.jobs_dir.mkdir(parents=True, exist_ok=True)
        self.db = StateDB(self.data_dir / "state.db")
        self.pid_lock = PidLock(self.pid_path)
        self.desktop_lock = DesktopLock(self.desktop_lock_path)
        self.token = self._ensure_token()
        self.notifier = Notifier(cfg.notify, log_fn=self.log_event, now_fn=self._now)
        self.status_name = "stopped"
        self.started_at: float | None = None
        self.last_tick_at: float | None = None
        self.last_error: str = ""
        self._started = False
        self._stop_event = asyncio.Event()
        self._stop_requested = False
        self._ticker_task: asyncio.Task[Any] | None = None
        self._running_job: dict[str, Any] | None = None
        self._running_task: asyncio.Task[Any] | None = None
        self._cancel_event: asyncio.Event | None = None
        self._cancel_reason: str = ""
        self._heartbeat_task: asyncio.Task[Any] | None = None
        self._lock_wait_started: float | None = None
        self.metrics_data: dict[str, Any] = {
            "jobs_total": {},
            "queue_depth": 0,
            "worker_busy": False,
            "deferred_total": 0,
            "expired_total": 0,
            "orphaned_total": 0,
            "desktop_lock_wait_ms": 0.0,
            "job_duration_ms_total": 0.0,
            "job_duration_count": 0,
        }
        self.app = self._build_app()

    # -- token / logging ----------------------------------------------

    def _ensure_token(self) -> str:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        if self.token_path.is_file():
            try:
                token = self.token_path.read_text(encoding="utf-8").strip()
                if token:
                    return token
            except OSError:
                pass
        token = secrets.token_hex(32)
        self.token_path.write_text(token + "\n", encoding="utf-8")
        try:
            os.chmod(self.token_path, 0o600)
        except OSError:
            pass
        return token

    def log_event(self, event: str, **fields: Any) -> None:
        ts = self._now()
        record = {"ts": ts, "ts_str": _now_str(ts), "event": event, **fields}
        try:
            self.data_dir.mkdir(parents=True, exist_ok=True)
            with self.jsonl_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(record, ensure_ascii=False) + "\n")
            bits = " ".join(f"{k}={v}" for k, v in fields.items() if v not in (None, ""))
            with self.log_path.open("a", encoding="utf-8") as fh:
                fh.write(f"[{record['ts_str']}] {event} {bits}".rstrip() + "\n")
        except OSError:
            pass

    # -- lifecycle -----------------------------------------------------

    async def startup(self, *, acquire_lock: bool = True) -> None:
        if acquire_lock:
            self.pid_lock.acquire()
        self.db.open()
        self.status_name = "running"
        self.started_at = self._now()
        self._stop_requested = False
        self._stop_event = asyncio.Event()
        self._started = True
        self.log_event("daemon.started", pid=os.getpid(), host=self.cfg.daemon.host, port=self.cfg.daemon.port)
        self.recover()
        self._purge_old_jobs()

    def recover(self) -> dict[str, Any]:
        """Startup recovery: stale locks + orphaned running jobs (never auto-replay GUI jobs)."""
        stale_lock = self.desktop_lock.cleanup_stale()
        orphaned: list[str] = []
        now = self._now()
        for job in self.db.list_jobs(states=["leased", "running"], limit=1000)[0]:
            self.db.update_job(
                job["id"],
                state="orphaned",
                result="failed",
                reason="daemon_restarted",
                finished_at=now,
                lease_until=None,
            )
            self.db.add_event(job["id"], "job.orphaned", {"reason": "daemon_restarted", "previous_state": job["state"]}, ts=now)
            orphaned.append(job["id"])
            self.log_event("job.orphaned", job_id=job["id"], routine_id=job["routine_id"], reason="daemon_restarted")
        # ensure schedules have a next_fire_at
        for schedule in self.db.list_schedules():
            if schedule.get("enabled") and schedule.get("next_fire_at") is None:
                try:
                    next_fire = compute_next_fire(schedule, now, rng=self._rng)
                except DaemonError:
                    next_fire = None
                if next_fire is not None:
                    self.db.update_schedule(schedule["id"], next_fire_at=next_fire)
        queued = self.db.count_jobs(states=["queued", "deferred"])
        self.log_event(
            "daemon.recovered",
            orphaned=len(orphaned),
            requeued=0,
            queued=queued,
            stale_desktop_lock=stale_lock,
        )
        if orphaned:
            self.notifier.notify(
                "daemon.recovered",
                reason=f"{len(orphaned)} orphaned job(s)",
                extra={"orphaned": len(orphaned)},
            )
        return {"orphaned": orphaned, "queued": queued, "stale_desktop_lock": stale_lock}

    def _purge_old_jobs(self) -> int:
        """Retention cleanup for terminal jobs (PRD-10 FR-B12)."""
        try:
            terminal = self.db.terminal_jobs()
            if not terminal:
                return 0
            now = self._now()
            days = int(self.cfg.daemon.jobs_retention_days)
            max_keep = max(1, int(self.cfg.daemon.jobs_retention_max))
            cutoff = now - max(0, days) * 86400 if days > 0 else None
            doomed: list[str] = []
            kept = 0
            for job in terminal:
                finished = float(job.get("finished_at") or job.get("created_at") or 0.0)
                if cutoff is not None and finished < cutoff:
                    doomed.append(job["id"])
                    continue
                kept += 1
            if kept > max_keep:
                surviving = [j for j in terminal if j["id"] not in set(doomed)]
                overflow = kept - max_keep
                doomed.extend(j["id"] for j in surviving[:overflow])
            removed = 0
            for job_id in doomed:
                if self.db.delete_job(job_id):
                    removed += 1
            if removed:
                self.log_event("job.retention_purged", count=removed)
            return removed
        except Exception:
            return 0

    def _watch_diff(self) -> float | None:
        if self._watch_sampler is not None:
            try:
                value = self._watch_sampler()
                return None if value is None else float(value)
            except Exception:
                return None
        try:
            import io

            from PIL import Image

            from ..actions.executor import capture_platform_screen

            target = str(getattr(self.cfg.agent, "device_target", "auto") or "auto")
            frame = capture_platform_screen(
                target=target,
                max_edge=480,
                jpeg_quality=40,
                seq=int(time.time()),
                adb_serial=str(getattr(self.cfg.agent, "adb_serial", "") or ""),
            )
            image = Image.open(io.BytesIO(frame.jpeg_bytes)).convert("L").resize((64, 40))
            current = image.tobytes()
            if self._last_watch_gray is None:
                self._last_watch_gray = current
                return 0.0
            diff = sum(abs(a - b) for a, b in zip(current, self._last_watch_gray)) / (len(current) * 255.0)
            self._last_watch_gray = current
            return float(diff)
        except Exception:
            return None

    async def shutdown(self, *, reason: str = "daemon_stop") -> None:
        if not self._started:
            return
        self.status_name = "stopping"
        if self._ticker_task is not None:
            self._ticker_task.cancel()
            try:
                await self._ticker_task
            except (asyncio.CancelledError, Exception):
                pass
            self._ticker_task = None
        job = self._running_job
        if job is not None and self._running_task is not None and not self._running_task.done():
            self._cancel_reason = reason
            if self._cancel_event is not None:
                self._cancel_event.set()
            grace = max(0.1, float(self.cfg.daemon.shutdown_grace_s))
            try:
                await asyncio.wait_for(asyncio.shield(self._running_task), timeout=grace)
            except asyncio.TimeoutError:
                self._running_task.cancel()
                try:
                    await self._running_task
                except (asyncio.CancelledError, Exception):
                    pass
                if self._running_job is not None:
                    self._finalize_job(job, {"status": "cancelled", "reason": reason})
            except Exception:
                pass
        if self.desktop_lock.status().get("holder") == "daemon":
            self.desktop_lock.release(holder="daemon")
        self.log_event("daemon.stopped", reason=reason)
        self.db.close()
        self.pid_lock.release()
        self.status_name = "stopped"
        self._started = False

    async def run(self) -> None:
        """Foreground run: control API server + scheduler/worker loop."""
        import uvicorn

        await self.startup()
        self._ticker_task = asyncio.create_task(self._ticker_loop())
        config = uvicorn.Config(
            self.app,
            host=self.cfg.daemon.host,
            port=int(self.cfg.daemon.port),
            log_level="warning",
            access_log=False,
        )
        server = uvicorn.Server(config)
        serve_task = asyncio.create_task(server.serve())
        stop_task = asyncio.create_task(self._stop_event.wait())
        try:
            done, _pending = await asyncio.wait({serve_task, stop_task}, return_when=asyncio.FIRST_COMPLETED)
            if stop_task in done:
                server.should_exit = True
            else:
                # server exited on its own (signal / error)
                pass
            try:
                await asyncio.wait_for(serve_task, timeout=max(1.0, float(self.cfg.daemon.shutdown_grace_s)))
            except (asyncio.TimeoutError, Exception):
                serve_task.cancel()
                try:
                    await serve_task
                except Exception:
                    pass
            stop_task.cancel()
            try:
                await stop_task
            except Exception:
                pass
        finally:
            await self.shutdown(reason="daemon_stop")

    async def _ticker_loop(self) -> None:
        interval = max(0.05, float(self.cfg.scheduler.tick_ms) / 1000.0)
        while not self._stop_requested:
            try:
                await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # keep the loop alive; surface via status/last_error
                self.last_error = f"{type(exc).__name__}: {exc}"
                self.log_event("error", where="tick", message=self.last_error)
            await asyncio.sleep(interval)

    # -- job submission / control -------------------------------------

    def _load_script(self, routine_id: str, version: int | None = None, *, draft: bool = False) -> Any:
        from ..routines.store import RoutineStore

        store = RoutineStore(self.cfg.routines.dir)
        try:
            return store.load(routine_id, version=version, draft=draft)
        except Exception as exc:
            wrapped = getattr(exc, "message", str(exc))
            raise DaemonError(
                "NOT_FOUND",
                f"流程脚本不可用：{wrapped}",
                field="routine_id",
                hint=f"用 `skydive-agent routine list` 查看已有流程；脚本目录 {self.cfg.routines.dir}",
            ) from exc

    def _insert_job(
        self,
        *,
        routine_id: str,
        routine_version: int | None,
        mode: str,
        params: dict[str, Any],
        trigger: str,
        schedule_id: str | None,
        priority: int,
        created_by: str,
        timeout_ms: int,
        not_after_at: float | None,
        confirm_destructive: bool = False,
        retry_of: str | None = None,
        idempotency_key: str | None = None,
        attempt: int = 1,
        max_attempts: int = 1,
        trace_id: str | None = None,
    ) -> dict[str, Any]:
        now = self._now()
        stamp = time.strftime("%Y%m%dT%H%M%S", time.localtime(now))
        job_id = f"job_{stamp}_{uuid.uuid4().hex[:6]}"
        job = {
            "id": job_id,
            "routine_id": routine_id,
            "routine_version": routine_version,
            "mode": mode,
            "params": params,
            "trigger": trigger,
            "schedule_id": schedule_id,
            "priority": int(priority),
            "idempotency_key": idempotency_key,
            "created_by": created_by,
            "trace_id": trace_id or f"tr_{stamp}_{uuid.uuid4().hex[:6]}",
            "state": "queued",
            "result": None,
            "reason": None,
            "attempt": int(attempt),
            "max_attempts": int(max_attempts),
            "timeout_ms": int(timeout_ms),
            "not_after_at": not_after_at,
            "created_at": now,
            "started_at": None,
            "finished_at": None,
            "lease_until": None,
            "divergence_id": None,
            "log_path": str(self.jobs_dir / f"{job_id}.log"),
            "retry_of": retry_of,
            "confirm_destructive": bool(confirm_destructive),
        }
        created = self.db.create_job(job)
        self.db.add_event(job_id, "job.submitted", {"trigger": trigger, "priority": job["priority"]}, ts=now)
        self.log_event("job.submitted", job_id=job_id, routine_id=routine_id, trigger=trigger, mode=mode)
        return created

    def submit_job(self, payload: Mapping[str, Any], *, created_by: str = "api", trigger: str = "manual") -> tuple[dict[str, Any], bool]:
        data = dict(payload or {})
        routine_id = str(data.get("routine_id") or "").strip()
        if not routine_id:
            raise DaemonError("VALIDATION_ERROR", "缺少 routine_id", field="routine_id", hint="例如 {\"routine_id\": \"calc-open\"}")
        version = data.get("version")
        if version is not None and (isinstance(version, bool) or not isinstance(version, int) or version < 1):
            raise DaemonError("VALIDATION_ERROR", "version 必须是 ≥ 1 的整数", field="version", hint="例如 {\"version\": 2}；省略表示当前版本")
        script = self._load_script(routine_id, version)
        params_raw = data.get("params") or {}
        if not isinstance(params_raw, dict):
            raise DaemonError("VALIDATION_ERROR", "params 必须是对象", field="params", hint='例如 {"params": {"keyword": "咖啡"}}')
        params = _sanitize_params(script, params_raw)
        mode = str(data.get("mode") or ("dry_run" if data.get("dry_run") else "replay")).strip().lower()
        if mode not in ("replay", "dry_run"):
            raise DaemonError("VALIDATION_ERROR", f"mode {mode!r} 不受支持", field="mode", hint="允许：replay | dry_run")
        dry_flag = data.get("dry_run")
        if dry_flag is not None and not isinstance(dry_flag, bool):
            raise DaemonError("VALIDATION_ERROR", "dry_run 必须是布尔值", field="dry_run", hint="例如 {\"dry_run\": true}")
        idem = str(data.get("idempotency_key") or "").strip() or None
        if idem is not None:
            existing = self.db.get_job_by_idempotency(idem)
            if existing is not None:
                return existing, True
        priority = data.get("priority", 1)
        if isinstance(priority, bool) or not isinstance(priority, int) or priority < 0 or priority > 3:
            raise DaemonError("VALIDATION_ERROR", "priority 必须是 0-3 的整数", field="priority", hint="interactive=0, manual=1, scheduled=2, watch=3")
        timeout_s = data.get("timeout_s")
        timeout_ms = data.get("timeout_ms")
        if timeout_ms is not None:
            if isinstance(timeout_ms, bool) or not isinstance(timeout_ms, int) or timeout_ms <= 0:
                raise DaemonError("VALIDATION_ERROR", "timeout_ms 必须是正整数", field="timeout_ms", hint="例如 {\"timeout_ms\": 120000}")
        elif timeout_s is not None:
            try:
                timeout_ms = int(float(timeout_s) * 1000)
            except (TypeError, ValueError):
                raise DaemonError("VALIDATION_ERROR", "timeout_s 必须是数字", field="timeout_s", hint="例如 {\"timeout_s\": 120}") from None
            if timeout_ms <= 0:
                raise DaemonError("VALIDATION_ERROR", "timeout_s 必须 > 0", field="timeout_s", hint="例如 120")
        else:
            timeout_ms = int(self.cfg.daemon.job_timeout_s) * 1000
        not_after_s = data.get("not_after_s")
        not_after_at = None
        if not_after_s is not None:
            try:
                seconds = float(not_after_s)
            except (TypeError, ValueError):
                raise DaemonError("VALIDATION_ERROR", "not_after_s 必须是数字（秒）", field="not_after_s", hint="例如 {\"not_after_s\": 3600}") from None
            if seconds <= 0:
                raise DaemonError("VALIDATION_ERROR", "not_after_s 必须 > 0", field="not_after_s", hint="例如 3600")
            not_after_at = self._now() + seconds
        confirm_destructive = bool(data.get("confirm_destructive", False))
        now = self._now()
        if self.db.count_jobs_since(now - 86400) >= max(1, int(self.cfg.daemon.max_jobs_per_day)):
            raise DaemonError(
                "QUOTA_EXCEEDED",
                f"已达每日作业上限（{self.cfg.daemon.max_jobs_per_day}）",
                field="quota",
                hint="明天再试，或调大 config.toml 的 [daemon] max_jobs_per_day",
            )
        active = self.db.count_jobs(states=ACTIVE_STATES)
        if active >= max(1, int(self.cfg.daemon.max_queue)):
            raise DaemonError(
                "QUEUE_FULL",
                f"作业队列已满（{active}/{self.cfg.daemon.max_queue}）",
                field="queue",
                hint="等待现有作业完成，或调大 [daemon] max_queue",
            )
        job = self._insert_job(
            routine_id=script.id,
            routine_version=script.version,
            mode=mode,
            params=params,
            trigger=trigger,
            schedule_id=None,
            priority=priority,
            created_by=created_by,
            timeout_ms=timeout_ms,
            not_after_at=not_after_at,
            confirm_destructive=confirm_destructive,
            idempotency_key=idem,
        )
        return job, False

    def get_job_or_raise(self, job_id: str) -> dict[str, Any]:
        job = self.db.get_job(job_id)
        if job is None:
            raise DaemonError("NOT_FOUND", f"作业不存在：{job_id}", field="job_id", hint="用 `skydive-agent job list` 查看已有作业")
        return job

    def cancel_job(self, job_id: str, *, reason: str = "api_cancel") -> dict[str, Any]:
        job = self.get_job_or_raise(job_id)
        now = self._now()
        if job["state"] in TERMINAL_STATES:
            raise DaemonError(
                "CONFLICT",
                f"作业已处于终态 {job['state']}，不能取消",
                field="state",
                hint="终态作业不会再次执行；需要重跑请用 `job retry <id>`",
            )
        if job["state"] in ("queued", "deferred"):
            updated = self.db.update_job(job_id, state="cancelled", result="cancelled", reason=reason, finished_at=now)
            self.db.add_event(job_id, "job.cancelled", {"reason": reason}, ts=now)
            self.log_event("job.cancelled", job_id=job_id, routine_id=job["routine_id"], reason=reason)
            return updated
        self._cancel_reason = reason
        if self._cancel_event is not None:
            self._cancel_event.set()
        self.db.add_event(job_id, "job.cancel_requested", {"reason": reason}, ts=now)
        self.log_event("job.cancel_requested", job_id=job_id, routine_id=job["routine_id"], reason=reason)
        return self.get_job_or_raise(job_id)

    def retry_job(self, job_id: str, *, created_by: str = "api") -> dict[str, Any]:
        original = self.get_job_or_raise(job_id)
        if original["state"] not in TERMINAL_STATES:
            raise DaemonError(
                "CONFLICT",
                f"作业仍在 {original['state']}，只能重试终态作业",
                field="state",
                hint="等待作业结束，或先取消再重试",
            )
        if self.db.count_jobs_since(self._now() - 86400) >= max(1, int(self.cfg.daemon.max_jobs_per_day)):
            raise DaemonError("QUOTA_EXCEEDED", "已达每日作业上限", field="quota", hint="调大 [daemon] max_jobs_per_day 或明天再试")
        if self.db.count_jobs(states=ACTIVE_STATES) >= max(1, int(self.cfg.daemon.max_queue)):
            raise DaemonError("QUEUE_FULL", "作业队列已满", field="queue", hint="等待现有作业完成")
        return self._insert_job(
            routine_id=original["routine_id"],
            routine_version=original.get("routine_version"),
            mode=original["mode"],
            params=dict(original.get("params") or {}),
            trigger="manual",
            schedule_id=None,
            priority=1,
            created_by=created_by,
            timeout_ms=int(original.get("timeout_ms") or 120000),
            not_after_at=None,
            confirm_destructive=bool(original.get("confirm_destructive")),
            retry_of=original["id"],
        )

    # -- schedules -----------------------------------------------------

    def create_schedule(self, payload: Mapping[str, Any], *, created_by: str = "api") -> dict[str, Any]:
        data = dict(payload or {})
        routine_id = str(data.get("routine_id") or "").strip()
        if not routine_id:
            raise DaemonError("VALIDATION_ERROR", "缺少 routine_id", field="routine_id", hint='例如 {"routine_id": "calc-open", "kind": "interval", "expr": {"every_s": 1800}}')
        self._load_script(routine_id)
        kind = str(data.get("kind") or "").strip().lower()
        expr = validate_schedule_expr(kind, data.get("expr") or {})
        params_raw = data.get("params") or {}
        if not isinstance(params_raw, dict):
            raise DaemonError("VALIDATION_ERROR", "params 必须是对象", field="params", hint='例如 {"params": {"keyword": "咖啡"}}')
        script = self._load_script(routine_id)
        if kind == "watch" and str(getattr(script, "mode", "task")) != "watch":
            raise DaemonError(
                "VALIDATION_ERROR",
                f"watch 调度只能绑定 `mode: watch` 的流程（当前 `{script.id}` 为 mode={getattr(script, 'mode', 'task')}）",
                field="kind",
                hint="把流程脚本的 `mode` 改为 `watch`，或改用 cron/interval 调度",
            )
        params = _sanitize_params(script, params_raw)
        misfire = str(data.get("misfire_policy") or self.cfg.scheduler.misfire_policy or "skip")
        overlap = str(data.get("overlap_policy") or self.cfg.scheduler.overlap_policy or "skip")
        if misfire not in ("skip", "run_once"):
            raise DaemonError("VALIDATION_ERROR", f"misfire_policy {misfire!r} 不受支持", field="misfire_policy", hint="允许：skip | run_once")
        if overlap not in ("skip", "queue", "replace"):
            raise DaemonError("VALIDATION_ERROR", f"overlap_policy {overlap!r} 不受支持", field="overlap_policy", hint="允许：skip | queue | replace")
        now = self._now()
        stamp = time.strftime("%Y%m%dT%H%M%S", time.localtime(now))
        schedule_id = f"sch_{stamp}_{uuid.uuid4().hex[:6]}"
        schedule = {
            "id": schedule_id,
            "routine_id": routine_id,
            "params": params,
            "kind": kind,
            "expr": expr,
            "misfire_policy": misfire,
            "overlap_policy": overlap,
            "enabled": True,
            "next_fire_at": None,
            "last_fire_at": None,
            "created_at": now,
            "updated_at": now,
        }
        schedule["next_fire_at"] = compute_next_fire(schedule, now, rng=self._rng)
        created = self.db.create_schedule(schedule)
        self.log_event("schedule.created", schedule_id=schedule_id, routine_id=routine_id, kind=kind)
        return created

    def update_schedule(self, schedule_id: str, payload: Mapping[str, Any]) -> dict[str, Any]:
        schedule = self.db.get_schedule(schedule_id)
        if schedule is None:
            raise DaemonError("NOT_FOUND", f"调度不存在：{schedule_id}", field="schedule_id", hint="用 `skydive-agent schedule list` 查看已有调度")
        data = dict(payload or {})
        updates: dict[str, Any] = {}
        recompute = False
        if "kind" in data or "expr" in data:
            kind = str(data.get("kind") or schedule["kind"])
            expr = validate_schedule_expr(kind, data.get("expr") if "expr" in data else schedule["expr"])
            updates["kind"] = kind
            updates["expr"] = expr
            recompute = True
        if "params" in data:
            params_raw = data.get("params") or {}
            if not isinstance(params_raw, dict):
                raise DaemonError("VALIDATION_ERROR", "params 必须是对象", field="params", hint='例如 {"params": {"keyword": "咖啡"}}')
            script = self._load_script(schedule["routine_id"])
            updates["params"] = _sanitize_params(script, params_raw)
        for key in ("misfire_policy", "overlap_policy"):
            if key in data:
                value = str(data[key])
                allowed = ("skip", "run_once") if key == "misfire_policy" else ("skip", "queue", "replace")
                if value not in allowed:
                    raise DaemonError("VALIDATION_ERROR", f"{key} {value!r} 不受支持", field=key, hint="允许：" + " | ".join(allowed))
                updates[key] = value
        if "enabled" in data:
            enabled = bool(data["enabled"])
            updates["enabled"] = enabled
            if enabled and schedule.get("next_fire_at") is None:
                recompute = True
        if recompute:
            merged = {**schedule, **updates}
            updates["next_fire_at"] = compute_next_fire(merged, self._now(), rng=self._rng)
        updates["updated_at"] = self._now()
        updated = self.db.update_schedule(schedule_id, **updates)
        self.log_event("schedule.updated", schedule_id=schedule_id, fields=sorted(updates))
        return updated

    def run_schedule_now(self, schedule_id: str, *, created_by: str = "api") -> dict[str, Any]:
        schedule = self.db.get_schedule(schedule_id)
        if schedule is None:
            raise DaemonError("NOT_FOUND", f"调度不存在：{schedule_id}", field="schedule_id", hint="用 `skydive-agent schedule list` 查看已有调度")
        if self.db.count_jobs_since(self._now() - 86400) >= max(1, int(self.cfg.daemon.max_jobs_per_day)):
            raise DaemonError("QUOTA_EXCEEDED", "已达每日作业上限", field="quota", hint="调大 [daemon] max_jobs_per_day 或明天再试")
        if self.db.count_jobs(states=ACTIVE_STATES) >= max(1, int(self.cfg.daemon.max_queue)):
            raise DaemonError("QUEUE_FULL", "作业队列已满", field="queue", hint="等待现有作业完成")
        job = self._insert_job(
            routine_id=schedule["routine_id"],
            routine_version=None,
            mode="replay",
            params=dict(schedule.get("params") or {}),
            trigger="manual",
            schedule_id=schedule_id,
            priority=1,
            created_by=created_by,
            timeout_ms=int(self.cfg.daemon.job_timeout_s) * 1000,
            not_after_at=self._now() + 3600.0,
        )
        self.db.update_schedule(schedule_id, last_fire_at=self._now())
        self.log_event("schedule.run_now", schedule_id=schedule_id, job_id=job["id"])
        return job

    # -- tick: expire + schedules + worker ----------------------------

    async def tick(self) -> None:
        if not self._started:
            await self.startup(acquire_lock=False)
        now = self._now()
        self.last_tick_at = now
        self._expire_jobs(now)
        self._handle_preempt(now)
        self._requeue_deferred(now)
        self._fire_schedules(now)
        if self._running_job is None:
            self._start_next_job(now)
        else:
            if self._running_task is not None and self._running_task.done():
                # finalize already ran; clear is handled there
                pass
            else:
                self.db.update_job(self._running_job["id"], lease_until=now + float(self.cfg.daemon.lease_ttl_s))
        self.metrics_data["queue_depth"] = self.db.count_jobs(states=["queued", "deferred"])
        self.metrics_data["worker_busy"] = self._running_job is not None

    def _expire_jobs(self, now: float) -> None:
        for job in self.db.list_jobs(states=["queued", "deferred"], limit=1000)[0]:
            deadline = job.get("not_after_at")
            if deadline is None or float(deadline) > now:
                continue
            self.db.update_job(job["id"], state="expired", result="expired", reason="deadline_exceeded", finished_at=now)
            self.db.add_event(job["id"], "job.expired", {"not_after_at": deadline}, ts=now)
            self.log_event("job.expired", job_id=job["id"], routine_id=job["routine_id"], reason="deadline_exceeded")
            self.metrics_data["expired_total"] += 1
            self.notifier.notify(
                "job.expired",
                job_id=job["id"],
                routine_id=job["routine_id"],
                state="expired",
                reason="deadline_exceeded",
            )

    def _requeue_deferred(self, now: float) -> None:
        busy = user_busy_reason(self.activity_path, idle_grace_s=float(self.cfg.daemon.idle_grace_s), now=now)
        lock = self.desktop_lock.status()
        if busy:
            return
        if lock.get("locked") and lock.get("holder") != "daemon":
            return
        quiet = in_quiet_hours(self.cfg.daemon.quiet_hours, now, self.cfg.daemon.timezone or None)
        for job in self.db.list_jobs(states=["deferred"], limit=1000)[0]:
            if quiet and job["trigger"] in ("cron", "interval", "watch"):
                continue
            self.db.update_job(job["id"], state="queued", reason=None)
            self.db.add_event(job["id"], "job.requeued", {"reason": "idle"}, ts=now)
            self.log_event("job.requeued", job_id=job["id"], routine_id=job["routine_id"], reason="idle")

    def _handle_preempt(self, now: float) -> None:
        reason = consume_preempt(self.preempt_path)
        if not reason:
            return
        job = self._running_job
        if job is None:
            self.log_event("preempt.ignored", reason=reason)
            return
        self.log_event("job.preempted", job_id=job["id"], routine_id=job["routine_id"], reason=reason)
        try:
            self.cancel_job(job["id"], reason=reason)
        except DaemonError:
            pass
        if (
            str(self.cfg.daemon.on_preempt or "cancel") == "requeue"
            and job.get("trigger") in ("cron", "interval", "watch")
            and job.get("retry_of") is None
            and (job.get("not_after_at") is None or float(job["not_after_at"]) > now)
            and self.db.count_jobs(states=ACTIVE_STATES) < max(1, int(self.cfg.daemon.max_queue))
        ):
            try:
                requeued = self._insert_job(
                    routine_id=job["routine_id"],
                    routine_version=job.get("routine_version"),
                    mode=job["mode"],
                    params=dict(job.get("params") or {}),
                    trigger=job["trigger"],
                    schedule_id=job.get("schedule_id"),
                    priority=int(job.get("priority") or 2),
                    created_by="preempt",
                    timeout_ms=int(job.get("timeout_ms") or 120000),
                    not_after_at=job.get("not_after_at"),
                    confirm_destructive=bool(job.get("confirm_destructive")),
                    retry_of=job["id"],
                    attempt=2,
                )
                self.db.add_event(job["id"], "job.requeued", {"new_job_id": requeued["id"], "reason": reason}, ts=now)
                self.log_event("job.requeued", job_id=job["id"], new_job_id=requeued["id"], reason=reason)
            except DaemonError:
                pass

    def _fire_schedules(self, now: float) -> None:
        tick_s = max(0.05, float(self.cfg.scheduler.tick_ms) / 1000.0)
        for schedule in self.db.due_schedules(now):
            due_at = float(schedule.get("next_fire_at") or now)
            next_fire = compute_next_fire(schedule, now, rng=self._rng)
            missed = (now - due_at) > max(2.0, tick_s * 2.5)
            if missed and str(schedule.get("misfire_policy") or "skip") == "skip":
                self.log_event("schedule.missed", schedule_id=schedule["id"], due_at=due_at, policy="skip")
                self.db.update_schedule(schedule["id"], next_fire_at=next_fire)
                continue
            if in_quiet_hours(self.cfg.daemon.quiet_hours, now, self.cfg.daemon.timezone or None):
                self.log_event("schedule.quiet_hours", schedule_id=schedule["id"], routine_id=schedule["routine_id"])
                self.db.update_schedule(schedule["id"], next_fire_at=next_fire)
                continue
            if schedule["kind"] == "watch":
                if not self.cfg.scheduler.watch_enabled:
                    self.db.update_schedule(schedule["id"], next_fire_at=next_fire)
                    continue
                expr = schedule.get("expr") or {}
                every_s = max(0.05, float(expr.get("every_ms") or 800.0) / 1000.0)
                cooldown_s = max(0.0, float(expr.get("cooldown_ms") or 60000.0) / 1000.0)
                lock_info = self.desktop_lock.status()
                busy = user_busy_reason(self.activity_path, idle_grace_s=float(self.cfg.daemon.idle_grace_s), now=now)
                if busy or (lock_info.get("locked") and lock_info.get("holder") != "daemon"):
                    self.log_event("watch.skipped", schedule_id=schedule["id"], reason=busy or "desktop_locked")
                    self.db.update_schedule(schedule["id"], next_fire_at=now + every_s)
                    continue
                diff = self._watch_diff()
                if diff is None:
                    self.log_event("watch.sample_failed", schedule_id=schedule["id"])
                    self.db.update_schedule(schedule["id"], next_fire_at=now + every_s)
                    continue
                threshold = float(expr.get("diff_threshold") or 0.02)
                if diff < threshold:
                    self.db.update_schedule(schedule["id"], next_fire_at=now + every_s)
                    continue
                next_fire = now + cooldown_s if cooldown_s > 0 else next_fire
            active = self.db.count_active_for_schedule(schedule["id"])
            overlap = str(schedule.get("overlap_policy") or self.cfg.scheduler.overlap_policy or "skip")
            if active > 0:
                if overlap == "skip":
                    self.log_event("job.skipped_overlap", schedule_id=schedule["id"], active=active)
                    self.db.update_schedule(schedule["id"], next_fire_at=next_fire)
                    continue
                if overlap == "replace":
                    active_jobs = self.db.list_jobs(states=list(ACTIVE_STATES), schedule_id=schedule["id"], limit=100)[0]
                    for active_job in active_jobs:
                        try:
                            self.cancel_job(active_job["id"], reason="schedule_replace")
                        except DaemonError:
                            pass
            if self.db.count_jobs(states=ACTIVE_STATES) >= max(1, int(self.cfg.daemon.max_queue)):
                self.log_event("schedule.queue_full", schedule_id=schedule["id"])
                self.db.update_schedule(schedule["id"], next_fire_at=next_fire)
                continue
            if self.db.count_jobs_since(now - 86400) >= max(1, int(self.cfg.daemon.max_jobs_per_day)):
                self.log_event("schedule.quota_exceeded", schedule_id=schedule["id"])
                self.db.update_schedule(schedule["id"], next_fire_at=next_fire)
                continue
            job = self._insert_job(
                routine_id=schedule["routine_id"],
                routine_version=None,
                mode="replay",
                params=dict(schedule.get("params") or {}),
                trigger=str(schedule["kind"]),
                schedule_id=schedule["id"],
                priority=2 if schedule["kind"] in ("cron", "interval") else 3,
                created_by="scheduler",
                timeout_ms=int(self.cfg.daemon.job_timeout_s) * 1000,
                not_after_at=now + 3600.0,
            )
            self.db.update_schedule(schedule["id"], last_fire_at=now, next_fire_at=next_fire)
            self.log_event(
                "watch.hit" if schedule["kind"] == "watch" else "schedule.fired",
                schedule_id=schedule["id"],
                job_id=job["id"],
                routine_id=schedule["routine_id"],
            )

    def _start_next_job(self, now: float) -> None:
        if self._running_job is not None:
            return
        self.desktop_lock.cleanup_stale()
        lock_status = self.desktop_lock.status()
        if lock_status.get("locked") and lock_status.get("holder") != "daemon":
            self._defer_or_wait(None, now, "desktop_locked")
            return
        busy_reason = user_busy_reason(self.activity_path, idle_grace_s=float(self.cfg.daemon.idle_grace_s), now=now)
        candidates = self.db.queued_jobs()
        for job in candidates:
            if busy_reason:
                self._defer_or_wait(job, now, busy_reason)
                return
            if job["trigger"] in ("cron", "interval", "watch") and in_quiet_hours(
                self.cfg.daemon.quiet_hours, now, self.cfg.daemon.timezone or None
            ):
                self._defer_or_wait(job, now, "quiet_hours")
                return
            if lock_status.get("locked") and lock_status.get("holder") == "daemon" and self._running_job is None:
                # stale daemon lock left by us (no running job) → release
                self.desktop_lock.release(holder="daemon")
            if not self.desktop_lock.acquire(holder="daemon", job_id=job["id"], mode=job["mode"]):
                self._defer_or_wait(job, now, "desktop_locked")
                return
            if self._lock_wait_started is not None:
                self.metrics_data["desktop_lock_wait_ms"] += (now - self._lock_wait_started) * 1000.0
                self._lock_wait_started = None
            self.db.update_job(
                job["id"],
                state="leased",
                started_at=now,
                lease_until=now + float(self.cfg.daemon.lease_ttl_s),
            )
            self.db.add_event(job["id"], "job.leased", {"lease_until": now + float(self.cfg.daemon.lease_ttl_s)}, ts=now)
            self.db.update_job(job["id"], state="running")
            self.db.add_event(job["id"], "job.started", {}, ts=now)
            self.log_event("job.started", job_id=job["id"], routine_id=job["routine_id"], mode=job["mode"], trigger=job["trigger"])
            cancel_event = asyncio.Event()
            self._cancel_event = cancel_event
            self._cancel_reason = ""
            running_job = self.get_job_or_raise(job["id"])
            self._running_job = running_job
            self._running_task = asyncio.create_task(self._run_job(running_job, cancel_event))
            return
        if not candidates:
            return

    def _defer_or_wait(self, job: Mapping[str, Any] | None, now: float, reason: str) -> None:
        if self._lock_wait_started is None:
            self._lock_wait_started = now
        if job is None:
            return
        if job.get("state") == "queued" and (now - float(job.get("created_at") or now)) >= float(self.cfg.daemon.defer_before_start_s):
            self.db.update_job(job["id"], state="deferred", reason=reason)
            self.db.add_event(job["id"], "job.deferred", {"reason": reason}, ts=now)
            self.log_event("job.deferred", job_id=job["id"], routine_id=job["routine_id"], reason=reason)
            self.metrics_data["deferred_total"] += 1

    # -- worker execution ---------------------------------------------

    async def _run_job(self, job: Mapping[str, Any], cancel_event: asyncio.Event) -> None:
        job_id = str(job["id"])
        log_path = Path(str(job.get("log_path") or self.jobs_dir / f"{job_id}.log"))
        started = time.monotonic()
        try:
            runner = self._runner or self._default_runner
            outcome = runner(job, cancel_event)
            if asyncio.iscoroutine(outcome) or isinstance(outcome, asyncio.Future):
                outcome = await outcome
            result = dict(outcome or {})
        except asyncio.CancelledError:
            result = {"status": "cancelled", "reason": self._cancel_reason or "cancelled"}
        except Exception as exc:  # runner crashed → failed job, never crash daemon
            result = {"status": "failed", "reason": f"{type(exc).__name__}: {exc}"}
        finally:
            self._write_job_log(log_path, job_id, "finished", result if "result" in locals() else {})
        duration_ms = (time.monotonic() - started) * 1000.0
        self.metrics_data["job_duration_ms_total"] += duration_ms
        self.metrics_data["job_duration_count"] += 1
        self._finalize_job(job, result)

    def _write_job_log(self, path: Path, job_id: str, kind: str, data: Mapping[str, Any]) -> None:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            record = {"ts": self._now(), "job_id": job_id, "kind": kind, "data": dict(data)}
            with path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(record, ensure_ascii=False) + "\n")
        except OSError:
            pass

    def _finalize_job(self, job: Mapping[str, Any], result: Mapping[str, Any]) -> None:
        job_id = str(job["id"])
        now = self._now()
        raw_status = str(result.get("status") or "failed")
        llm_status = result.get("llm_status")
        if raw_status == "completed":
            state, result_name = "succeeded", "completed"
            reason = str(result.get("reason") or "") or None
        elif raw_status == "escalated":
            if llm_status == "completed":
                state, result_name = "succeeded", "completed"
                reason = "escalated_fallback_completed"
            else:
                state, result_name = "failed", "failed"
                reason = str(result.get("reason") or "llm_fallback_failed")
        elif raw_status == "cancelled":
            state, result_name = "cancelled", "cancelled"
            reason = str(result.get("reason") or self._cancel_reason or "cancelled")
        else:
            state, result_name = "failed", "failed"
            reason = str(result.get("reason") or result.get("code") or "failed")
        divergence_id = result.get("divergence_id")
        if self.db.get_job(job_id) is not None:
            self.db.update_job(
                job_id,
                state=state,
                result=result_name,
                reason=reason,
                divergence_id=divergence_id,
                finished_at=now,
                lease_until=None,
            )
            event_kind = {"succeeded": "job.finished", "failed": "job.failed", "cancelled": "job.cancelled"}.get(state, "job.finished")
            self.db.add_event(job_id, event_kind, {"state": state, "reason": reason, "divergence_id": divergence_id}, ts=now)
        self.log_event(
            "job.finished" if state == "succeeded" else ("job.failed" if state == "failed" else "job.cancelled"),
            job_id=job_id,
            routine_id=job["routine_id"],
            state=state,
            reason=reason,
            divergence_id=divergence_id,
        )
        self._write_job_log(
            Path(str(job.get("log_path") or self.jobs_dir / f"{job_id}.log")),
            job_id,
            "job." + state,
            {"state": state, "reason": reason, "divergence_id": divergence_id},
        )
        if state == "failed":
            self.notifier.notify(
                "job.failed",
                job_id=job_id,
                routine_id=job["routine_id"],
                state="failed",
                reason=reason or "",
                extra={"divergence_id": divergence_id} if divergence_id else None,
            )
        self.desktop_lock.release(holder="daemon", job_id=job_id)
        if self._running_job is not None and self._running_job.get("id") == job_id:
            self._running_job = None
            self._running_task = None
            self._cancel_event = None
            self._cancel_reason = ""

    async def _default_runner(self, job: Mapping[str, Any], cancel_event: asyncio.Event) -> dict[str, Any]:
        from ..agent.runtime import SkyDiveRuntime
        from ..audio.asr import MockASR
        from ..routines.runner import RoutineRunner
        from ..routines.store import RoutineStore

        store = RoutineStore(self.cfg.routines.dir)
        try:
            script = store.load(str(job["routine_id"]), version=job.get("routine_version"))
        except Exception as exc:
            return {"status": "failed", "reason": f"routine_unavailable: {getattr(exc, 'message', exc)}"}
        if _has_destructive_step(script):
            allowed = bool(self.cfg.daemon.allow_destructive_background) and bool(job.get("confirm_destructive"))
            if not allowed:
                return {
                    "status": "failed",
                    "reason": "POLICY_BLOCKED: 后台作业默认拒绝破坏性步骤（需 [daemon] allow_destructive_background=true 且 confirm_destructive=true）",
                    "code": "POLICY_BLOCKED",
                }
        runtime_cfg = copy.deepcopy(self.cfg)
        runtime_cfg.context.restore_recent_memory = False
        runtime_cfg.agent.auto_capture_screen = False
        if job.get("mode") == "dry_run":
            runtime_cfg.agent.dry_run = True
        timeout_ms = int(job.get("timeout_ms") or 0)
        if timeout_ms > 0:
            current = int(getattr(runtime_cfg.routines, "max_wall_ms", 0) or 0)
            runtime_cfg.routines.max_wall_ms = min(current, timeout_ms) if current > 0 else timeout_ms
        runtime = SkyDiveRuntime(runtime_cfg, asr=MockASR())
        runtime._cancel_event = cancel_event
        params = dict(job.get("params") or {})
        goal = script.triggers[0] if script.triggers else script.id
        try:
            goal = goal.format(**params)
        except Exception:
            pass
        predicate = (lambda expect, args: True) if job.get("mode") == "dry_run" else None
        runner = RoutineRunner(
            runtime,
            script,
            goal=goal,
            params=params,
            predicate=predicate,
            scripts={script.id: script},
        )
        try:
            result = await runner.run()
        except asyncio.CancelledError:
            return {"status": "cancelled", "reason": "cancelled"}
        finally:
            try:
                await runtime.aclose()
            except Exception:
                pass
        return dict(result)

    async def wait_idle(self, timeout: float = 5.0) -> bool:
        """Wait until the currently running job finishes (test/CLI helper)."""
        task = self._running_task
        if task is None:
            return True
        try:
            await asyncio.wait_for(asyncio.shield(task), timeout=timeout)
            return True
        except asyncio.TimeoutError:
            return False

    # -- status / metrics ---------------------------------------------

    def status(self) -> dict[str, Any]:
        counts = self.db.jobs_by_state()
        schedules = self.db.list_schedules()
        next_fire = None
        enabled = [s for s in schedules if s.get("enabled") and s.get("next_fire_at") is not None]
        if enabled:
            next_fire = min(float(s["next_fire_at"]) for s in enabled)
        try:
            disk_mb = sum(p.stat().st_size for p in self.data_dir.rglob("*") if p.is_file()) / (1024 * 1024)
        except OSError:
            disk_mb = 0.0
        return {
            "status": self.status_name,
            "pid": os.getpid(),
            "uptime_s": max(0.0, self._now() - (self.started_at or self._now())),
            "version": "0.3.0",
            "host": self.cfg.daemon.host,
            "port": self.cfg.daemon.port,
            "schema_version": self.db.schema_version,
            "jobs": {
                "by_state": counts,
                "queued": int(counts.get("queued", 0)),
                "running": int(counts.get("running", 0)) + int(counts.get("leased", 0)),
                "deferred": int(counts.get("deferred", 0)),
                "total": sum(counts.values()),
            },
            "worker": {"busy": self._running_job is not None, "job_id": (self._running_job or {}).get("id")},
            "schedules": {"total": len(schedules), "enabled": len(enabled), "next_fire_at": next_fire},
            "desktop": self.desktop_lock.status(),
            "last_tick_at": self.last_tick_at,
            "last_error": self.last_error or None,
            "disk_mb": round(disk_mb, 2),
            "data_dir": str(self.data_dir),
        }

    def metrics(self) -> dict[str, Any]:
        counts = self.db.jobs_by_state()
        avg = 0.0
        if self.metrics_data["job_duration_count"]:
            avg = self.metrics_data["job_duration_ms_total"] / self.metrics_data["job_duration_count"]
        return {
            "jobs_total": counts,
            "queue_depth": self.db.count_jobs(states=["queued", "deferred"]),
            "worker_busy": 1 if self._running_job is not None else 0,
            "deferred_total": self.metrics_data["deferred_total"],
            "expired_total": self.metrics_data["expired_total"],
            "orphaned_total": self.metrics_data["orphaned_total"],
            "desktop_lock_wait_ms": round(self.metrics_data["desktop_lock_wait_ms"], 2),
            "job_duration_ms_avg": round(avg, 2),
            "notify_sent": self.notifier.sent_count,
            "notify_skipped": self.notifier.skipped_count,
        }

    # -- HTTP control API ---------------------------------------------

    def _check_auth(self, request: Request) -> JSONResponse | None:
        header = request.headers.get("authorization") or ""
        expected = f"Bearer {self.token}"
        if not hmac.compare_digest(header, expected):
            return _api_error(
                DaemonError(
                    "UNAUTHORIZED",
                    "缺少或错误的 Bearer token",
                    field="Authorization",
                    hint=f"从 {self.token_path} 读取 token，并带上 `Authorization: Bearer <token>`；`/healthz` 无需鉴权",
                )
            )
        return None

    async def _json_body(self, request: Request, *, hint: str) -> dict[str, Any]:
        try:
            body = await request.json()
        except Exception:
            raise DaemonError("VALIDATION_ERROR", "请求体不是合法 JSON", hint=hint) from None
        if not isinstance(body, dict):
            raise DaemonError("VALIDATION_ERROR", "请求体必须是 JSON 对象", hint=hint)
        return body

    def _build_app(self) -> Starlette:
        daemon = self

        async def healthz(_request: Request) -> JSONResponse:
            counts = daemon.db.jobs_by_state() if daemon._started else {}
            return JSONResponse(
                {
                    "status": "ok" if daemon.status_name in ("running", "stopped") else "degraded",
                    "version": "0.3.0",
                    "pid": os.getpid(),
                    "uptime_s": max(0.0, daemon._now() - (daemon.started_at or daemon._now())),
                    "jobs": {
                        "queued": int(counts.get("queued", 0)) + int(counts.get("deferred", 0)),
                        "running": int(counts.get("running", 0)) + int(counts.get("leased", 0)),
                    },
                    "desktop": daemon.desktop_lock.status(),
                    "last_tick_at": daemon.last_tick_at,
                }
            )

        async def get_status(request: Request) -> JSONResponse:
            if (err := daemon._check_auth(request)) is not None:
                return err
            try:
                return _api_ok(daemon.status())
            except Exception as exc:
                return _api_error(DaemonError("EXECUTION_FAILED", f"读取 daemon 状态失败：{exc}", hint="查看 daemon.log"))

        async def get_metrics(request: Request) -> JSONResponse:
            if (err := daemon._check_auth(request)) is not None:
                return err
            try:
                return _api_ok(daemon.metrics())
            except Exception as exc:
                return _api_error(DaemonError("EXECUTION_FAILED", f"读取指标失败：{exc}", hint="查看 daemon.log"))

        async def stop_daemon(request: Request) -> JSONResponse:
            if (err := daemon._check_auth(request)) is not None:
                return err
            daemon._stop_requested = True
            try:
                daemon._stop_event.set()
            except Exception:
                pass
            daemon.log_event("daemon.stop_requested", source="api")
            return _api_ok({"stopping": True, "pid": os.getpid()})

        async def list_jobs_api(request: Request) -> JSONResponse:
            if (err := daemon._check_auth(request)) is not None:
                return err
            try:
                qp = request.query_params
                raw_states = (qp.get("state") or "").strip()
                states = [s.strip() for s in raw_states.split(",") if s.strip()] or None
                if states:
                    unknown = [s for s in states if s not in TERMINAL_STATES + ACTIVE_STATES]
                    if unknown:
                        raise DaemonError("VALIDATION_ERROR", f"未知的 state 过滤值：{', '.join(unknown)}", field="state", hint="允许：queued | deferred | leased | running | succeeded | failed | cancelled | expired | orphaned")
                limit_raw = qp.get("limit")
                offset_raw = qp.get("cursor") or qp.get("offset")
                try:
                    limit = int(limit_raw) if limit_raw else 50
                    offset = int(offset_raw) if offset_raw else 0
                except ValueError:
                    raise DaemonError("VALIDATION_ERROR", "limit/offset 必须是整数", field="limit", hint="例如 ?limit=20&offset=0") from None
                if limit < 1 or limit > 500 or offset < 0:
                    raise DaemonError("VALIDATION_ERROR", "limit 允许 1-500，offset ≥ 0", field="limit", hint="例如 ?limit=20")
                items, total = daemon.db.list_jobs(
                    states=states,
                    routine_id=(qp.get("routine_id") or "").strip() or None,
                    schedule_id=(qp.get("schedule_id") or "").strip() or None,
                    limit=limit,
                    offset=offset,
                )
                return _api_ok(
                    {
                        "items": items,
                        "total": total,
                        "limit": limit,
                        "offset": offset,
                        "next_cursor": str(offset + limit) if offset + limit < total else None,
                    }
                )
            except DaemonError as exc:
                return _api_error(exc)
            except Exception as exc:
                return _api_error(DaemonError("EXECUTION_FAILED", f"列出作业失败：{exc}", hint="查看 daemon.log"))

        async def submit_job_api(request: Request) -> JSONResponse:
            if (err := daemon._check_auth(request)) is not None:
                return err
            try:
                body = await daemon._json_body(request, hint='例如 {"routine_id": "calc-open", "dry_run": true}')
                job, deduped = daemon.submit_job(body, created_by="api")
                payload = {"job": job, "deduped": deduped}
                return _api_ok(payload, status_code=200 if deduped else 201)
            except DaemonError as exc:
                return _api_error(exc)
            except Exception as exc:
                return _api_error(DaemonError("EXECUTION_FAILED", f"提交作业失败：{exc}", hint="查看 daemon.log"))

        async def get_job_api(request: Request) -> JSONResponse:
            if (err := daemon._check_auth(request)) is not None:
                return err
            try:
                job = daemon.get_job_or_raise(request.path_params.get("job_id", ""))
                events = daemon.db.list_events(job["id"])
                return _api_ok({"job": job, "events": events, "divergence_id": job.get("divergence_id")})
            except DaemonError as exc:
                return _api_error(exc)
            except Exception as exc:
                return _api_error(DaemonError("EXECUTION_FAILED", f"读取作业失败：{exc}", hint="查看 daemon.log"))

        async def get_job_log_api(request: Request) -> JSONResponse:
            if (err := daemon._check_auth(request)) is not None:
                return err
            try:
                job = daemon.get_job_or_raise(request.path_params.get("job_id", ""))
                tail_raw = request.query_params.get("tail") or "200"
                try:
                    tail = max(1, int(tail_raw))
                except ValueError:
                    raise DaemonError("VALIDATION_ERROR", "tail 必须是正整数", field="tail", hint="例如 ?tail=200") from None
                events = daemon.db.list_events(job["id"], limit=tail)
                lines = [
                    json.dumps(
                        {"ts": e["ts"], "job_id": job["id"], "kind": e["kind"], "data": e["data"]},
                        ensure_ascii=False,
                    )
                    for e in events
                ]
                path = Path(str(job.get("log_path") or ""))
                if path.is_file():
                    file_lines = path.read_text(encoding="utf-8").splitlines()
                    for line in file_lines[-tail:]:
                        if line.strip() and line not in lines:
                            lines.append(line)
                return _api_ok({"job_id": job["id"], "lines": lines, "tail": tail, "log_path": str(path)})
            except DaemonError as exc:
                return _api_error(exc)
            except Exception as exc:
                return _api_error(DaemonError("EXECUTION_FAILED", f"读取作业日志失败：{exc}", hint="查看 daemon.log"))

        async def cancel_job_api(request: Request) -> JSONResponse:
            if (err := daemon._check_auth(request)) is not None:
                return err
            try:
                body = await daemon._json_body(request, hint='例如 {"reason": "api_cancel"}')
                job = daemon.cancel_job(request.path_params.get("job_id", ""), reason=str(body.get("reason") or "api_cancel"))
                return _api_ok({"job": job})
            except DaemonError as exc:
                return _api_error(exc)
            except Exception as exc:
                return _api_error(DaemonError("EXECUTION_FAILED", f"取消作业失败：{exc}", hint="查看 daemon.log"))

        async def retry_job_api(request: Request) -> JSONResponse:
            if (err := daemon._check_auth(request)) is not None:
                return err
            try:
                job = daemon.retry_job(request.path_params.get("job_id", ""), created_by="api")
                return _api_ok({"job": job}, status_code=201)
            except DaemonError as exc:
                return _api_error(exc)
            except Exception as exc:
                return _api_error(DaemonError("EXECUTION_FAILED", f"重试作业失败：{exc}", hint="查看 daemon.log"))

        async def list_schedules_api(request: Request) -> JSONResponse:
            if (err := daemon._check_auth(request)) is not None:
                return err
            try:
                items = daemon.db.list_schedules()
                return _api_ok({"items": items, "total": len(items), "limit": len(items), "offset": 0, "next_cursor": None})
            except Exception as exc:
                return _api_error(DaemonError("EXECUTION_FAILED", f"列出调度失败：{exc}", hint="查看 daemon.log"))

        async def create_schedule_api(request: Request) -> JSONResponse:
            if (err := daemon._check_auth(request)) is not None:
                return err
            try:
                body = await daemon._json_body(request, hint='例如 {"routine_id": "calc-open", "kind": "interval", "expr": {"every_s": 1800}}')
                schedule = daemon.create_schedule(body, created_by="api")
                return _api_ok({"schedule": schedule}, status_code=201)
            except DaemonError as exc:
                return _api_error(exc)
            except Exception as exc:
                return _api_error(DaemonError("EXECUTION_FAILED", f"创建调度失败：{exc}", hint="查看 daemon.log"))

        async def get_schedule_api(request: Request) -> JSONResponse:
            if (err := daemon._check_auth(request)) is not None:
                return err
            try:
                schedule = daemon.db.get_schedule(request.path_params.get("schedule_id", ""))
                if schedule is None:
                    raise DaemonError("NOT_FOUND", f"调度不存在：{request.path_params.get('schedule_id', '')}", field="schedule_id", hint="用 `skydive-agent schedule list` 查看已有调度")
                return _api_ok({"schedule": schedule})
            except DaemonError as exc:
                return _api_error(exc)
            except Exception as exc:
                return _api_error(DaemonError("EXECUTION_FAILED", f"读取调度失败：{exc}", hint="查看 daemon.log"))

        async def patch_schedule_api(request: Request) -> JSONResponse:
            if (err := daemon._check_auth(request)) is not None:
                return err
            try:
                body = await daemon._json_body(request, hint='例如 {"enabled": false} 或 {"overlap_policy": "queue"}')
                schedule = daemon.update_schedule(request.path_params.get("schedule_id", ""), body)
                return _api_ok({"schedule": schedule})
            except DaemonError as exc:
                return _api_error(exc)
            except Exception as exc:
                return _api_error(DaemonError("EXECUTION_FAILED", f"更新调度失败：{exc}", hint="查看 daemon.log"))

        async def delete_schedule_api(request: Request) -> JSONResponse:
            if (err := daemon._check_auth(request)) is not None:
                return err
            try:
                sid = request.path_params.get("schedule_id", "")
                if not daemon.db.delete_schedule(sid):
                    raise DaemonError("NOT_FOUND", f"调度不存在：{sid}", field="schedule_id", hint="用 `skydive-agent schedule list` 查看已有调度")
                daemon.log_event("schedule.deleted", schedule_id=sid)
                return _api_ok({"deleted": True, "schedule_id": sid})
            except DaemonError as exc:
                return _api_error(exc)
            except Exception as exc:
                return _api_error(DaemonError("EXECUTION_FAILED", f"删除调度失败：{exc}", hint="查看 daemon.log"))

        async def run_schedule_now_api(request: Request) -> JSONResponse:
            if (err := daemon._check_auth(request)) is not None:
                return err
            try:
                job = daemon.run_schedule_now(request.path_params.get("schedule_id", ""), created_by="api")
                return _api_ok({"job": job}, status_code=201)
            except DaemonError as exc:
                return _api_error(exc)
            except Exception as exc:
                return _api_error(DaemonError("EXECUTION_FAILED", f"立即触发调度失败：{exc}", hint="查看 daemon.log"))

        async def list_routines_api(request: Request) -> JSONResponse:
            if (err := daemon._check_auth(request)) is not None:
                return err
            try:
                from ..routines.store import RoutineStore

                store = RoutineStore(daemon.cfg.routines.dir)
                scan = store.scan()
                items = [
                    {"id": s.id, "version": s.version, "status": s.status, "triggers": list(s.triggers), "steps": len(s.steps)}
                    for s in sorted(scan.scripts, key=lambda s: s.id)
                ]
                return _api_ok({"items": items, "total": len(items), "errors": scan.errors})
            except Exception as exc:
                return _api_error(DaemonError("EXECUTION_FAILED", f"读取流程索引失败：{exc}", hint="检查 [routines] dir"))

        return Starlette(
            routes=[
                Route("/healthz", healthz, methods=["GET"]),
                Route("/v1/daemon/status", get_status, methods=["GET"]),
                Route("/v1/daemon/metrics", get_metrics, methods=["GET"]),
                Route("/v1/daemon/stop", stop_daemon, methods=["POST"]),
                Route("/v1/jobs", list_jobs_api, methods=["GET"]),
                Route("/v1/jobs", submit_job_api, methods=["POST"]),
                Route("/v1/jobs/{job_id}", get_job_api, methods=["GET"]),
                Route("/v1/jobs/{job_id}/log", get_job_log_api, methods=["GET"]),
                Route("/v1/jobs/{job_id}/cancel", cancel_job_api, methods=["POST"]),
                Route("/v1/jobs/{job_id}/retry", retry_job_api, methods=["POST"]),
                Route("/v1/schedules", list_schedules_api, methods=["GET"]),
                Route("/v1/schedules", create_schedule_api, methods=["POST"]),
                Route("/v1/schedules/{schedule_id}", get_schedule_api, methods=["GET"]),
                Route("/v1/schedules/{schedule_id}", patch_schedule_api, methods=["PATCH"]),
                Route("/v1/schedules/{schedule_id}", delete_schedule_api, methods=["DELETE"]),
                Route("/v1/schedules/{schedule_id}/run-now", run_schedule_now_api, methods=["POST"]),
                Route("/v1/routines", list_routines_api, methods=["GET"]),
            ]
        )
