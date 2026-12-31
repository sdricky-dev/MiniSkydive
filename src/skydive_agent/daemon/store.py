"""SQLite state store for the daemon: jobs, schedules, job events and schema migrations."""
from __future__ import annotations

import json
import shutil
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

from .errors import DaemonError

SCHEMA_VERSION = 1

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS jobs (
  id TEXT PRIMARY KEY,
  routine_id TEXT NOT NULL,
  routine_version INTEGER,
  mode TEXT NOT NULL DEFAULT 'replay',
  params_json TEXT NOT NULL DEFAULT '{}',
  trigger TEXT NOT NULL,
  schedule_id TEXT,
  priority INTEGER NOT NULL DEFAULT 1,
  idempotency_key TEXT UNIQUE,
  created_by TEXT NOT NULL DEFAULT 'cli',
  trace_id TEXT,
  state TEXT NOT NULL,
  result TEXT,
  reason TEXT,
  attempt INTEGER NOT NULL DEFAULT 1,
  max_attempts INTEGER NOT NULL DEFAULT 1,
  timeout_ms INTEGER NOT NULL DEFAULT 120000,
  not_after_at REAL,
  created_at REAL NOT NULL,
  started_at REAL,
  finished_at REAL,
  lease_until REAL,
  divergence_id TEXT,
  log_path TEXT,
  retry_of TEXT,
  confirm_destructive INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_jobs_state_prio ON jobs(state, priority, created_at);
CREATE INDEX IF NOT EXISTS idx_jobs_schedule ON jobs(schedule_id, created_at);
CREATE TABLE IF NOT EXISTS schedules (
  id TEXT PRIMARY KEY,
  routine_id TEXT NOT NULL,
  params_json TEXT NOT NULL DEFAULT '{}',
  kind TEXT NOT NULL,
  expr_json TEXT NOT NULL DEFAULT '{}',
  misfire_policy TEXT NOT NULL DEFAULT 'skip',
  overlap_policy TEXT NOT NULL DEFAULT 'skip',
  enabled INTEGER NOT NULL DEFAULT 1,
  next_fire_at REAL,
  last_fire_at REAL,
  created_at REAL NOT NULL,
  updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS job_events (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  job_id TEXT NOT NULL,
  ts REAL NOT NULL,
  kind TEXT NOT NULL,
  data_json TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_job_events_job ON job_events(job_id, ts);
"""

_TERMINAL_STATES = ("succeeded", "failed", "cancelled", "expired", "orphaned")
_ACTIVE_STATES = ("queued", "deferred", "leased", "running")

_JOB_COLUMNS = (
    "id",
    "routine_id",
    "routine_version",
    "mode",
    "params_json",
    "trigger",
    "schedule_id",
    "priority",
    "idempotency_key",
    "created_by",
    "trace_id",
    "state",
    "result",
    "reason",
    "attempt",
    "max_attempts",
    "timeout_ms",
    "not_after_at",
    "created_at",
    "started_at",
    "finished_at",
    "lease_until",
    "divergence_id",
    "log_path",
    "retry_of",
    "confirm_destructive",
)

_SCHEDULE_COLUMNS = (
    "id",
    "routine_id",
    "params_json",
    "kind",
    "expr_json",
    "misfire_policy",
    "overlap_policy",
    "enabled",
    "next_fire_at",
    "last_fire_at",
    "created_at",
    "updated_at",
)


def _job_from_row(row: sqlite3.Row) -> dict[str, Any]:
    data = dict(row)
    try:
        params = json.loads(data.pop("params_json", "{}") or "{}")
    except ValueError:
        params = {}
    data["params"] = params if isinstance(params, dict) else {}
    data["confirm_destructive"] = bool(data.get("confirm_destructive"))
    return data


def _schedule_from_row(row: sqlite3.Row) -> dict[str, Any]:
    data = dict(row)
    try:
        params = json.loads(data.pop("params_json", "{}") or "{}")
    except ValueError:
        params = {}
    try:
        expr = json.loads(data.pop("expr_json", "{}") or "{}")
    except ValueError:
        expr = {}
    data["params"] = params if isinstance(params, dict) else {}
    data["expr"] = expr if isinstance(expr, dict) else {}
    data["enabled"] = bool(data.get("enabled"))
    return data


class StateDB:
    """Thread-safe SQLite store with WAL, corrupt-file quarantine and migrations."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path).expanduser()
        self.backup_path = self.path.with_name(self.path.name + ".bak")
        self._conn: sqlite3.Connection | None = None
        self._lock = threading.RLock()
        self.recovered_from_backup = False
        self.migrated_from_version = 0

    # -- lifecycle -----------------------------------------------------

    def open(self) -> "StateDB":
        self.path.parent.mkdir(parents=True, exist_ok=True)
        try:
            self._open_existing_or_new()
        except sqlite3.DatabaseError as exc:
            self._quarantine_corrupt(exc)
            self._restore_or_fail(exc)
        self._ensure_schema()
        return self

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.path), timeout=10.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        return conn

    def _open_existing_or_new(self) -> None:
        self._conn = self._connect()
        self._conn.execute("SELECT name FROM sqlite_master LIMIT 1").fetchall()
        try:
            check = self._conn.execute("PRAGMA quick_check").fetchone()
            if check is not None and str(check[0]).lower() != "ok":
                raise sqlite3.DatabaseError(f"quick_check failed: {check[0]}")
        except sqlite3.DatabaseError:
            raise

    def _close_conn(self) -> None:
        if self._conn is not None:
            try:
                self._conn.close()
            except Exception:
                pass
            self._conn = None

    def _quarantine_corrupt(self, exc: Exception) -> None:
        self._close_conn()
        stamp = time.strftime("%Y%m%dT%H%M%S")
        target = self.path.with_name(f"{self.path.name}.corrupt.{stamp}")
        try:
            if self.path.exists():
                shutil.move(str(self.path), str(target))
            for suffix in ("-wal", "-shm"):
                side = Path(str(self.path) + suffix)
                if side.exists():
                    shutil.move(str(side), str(target) + suffix)
        except OSError:
            pass

    def _restore_or_fail(self, exc: Exception) -> None:
        if self.backup_path.is_file():
            try:
                shutil.copy2(self.backup_path, self.path)
                self.recovered_from_backup = True
                self._open_existing_or_new()
                return
            except Exception:
                self._close_conn()
        raise DaemonError(
            "DB_CORRUPT",
            f"daemon 状态库损坏且没有可用备份：{exc}",
            field="state.db",
            hint="损坏文件已改名保留为 state.db.corrupt.*；请用 `skydive-agent restore` 恢复备份，或删除损坏文件后重启（历史作业将丢失）",
        ) from exc

    def _ensure_schema(self) -> None:
        assert self._conn is not None
        with self._lock:
            tables = {
                str(row[0])
                for row in self._conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            }
            current = 0
            if "meta" in tables:
                row = self._conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
                if row is not None:
                    try:
                        current = int(row[0])
                    except (TypeError, ValueError):
                        current = 0
            if current > SCHEMA_VERSION:
                raise DaemonError(
                    "DB_CORRUPT",
                    f"状态库 schema_version={current} 高于当前程序支持的 {SCHEMA_VERSION}",
                    field="schema_version",
                    hint="升级 skydive-agent 后再启动 daemon；不要用旧版本打开新数据库",
                )
            if current == SCHEMA_VERSION and "jobs" in tables and "schedules" in tables and "job_events" in tables:
                return
            # backup before migrating an existing database
            if self.path.is_file() and tables:
                try:
                    self.backup()
                except Exception:
                    pass
            try:
                self._conn.executescript(_SCHEMA_SQL)
                # additive migrations for older DBs
                columns = {str(r[1]) for r in self._conn.execute("PRAGMA table_info(jobs)").fetchall()}
                if "confirm_destructive" not in columns:
                    self._conn.execute("ALTER TABLE jobs ADD COLUMN confirm_destructive INTEGER NOT NULL DEFAULT 0")
                self._conn.execute(
                    "INSERT INTO meta(key, value) VALUES('schema_version', ?) "
                    "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                    (str(SCHEMA_VERSION),),
                )
                self._conn.commit()
                self.migrated_from_version = current
            except Exception as exc:
                self._conn.rollback()
                self._close_conn()
                if self.backup_path.is_file():
                    try:
                        shutil.copy2(self.backup_path, self.path)
                    except Exception:
                        pass
                raise DaemonError(
                    "DB_CORRUPT",
                    f"状态库迁移失败（v{current} → v{SCHEMA_VERSION}）：{exc}",
                    field="state.db",
                    hint="已尝试恢复迁移前备份；请检查磁盘权限或运行 `skydive-agent migrate --dry-run`",
                ) from exc

    def backup(self) -> Path:
        with self._lock:
            assert self._conn is not None
            target = self.backup_path
            target.parent.mkdir(parents=True, exist_ok=True)
            dest = sqlite3.connect(str(target))
            try:
                self._conn.backup(dest)
            finally:
                dest.close()
            return target

    def close(self) -> None:
        with self._lock:
            self._close_conn()

    def __enter__(self) -> "StateDB":
        return self.open()

    def __exit__(self, *_exc: Any) -> None:
        self.close()

    # -- meta ----------------------------------------------------------

    def get_meta(self, key: str, default: str | None = None) -> str | None:
        with self._lock:
            assert self._conn is not None
            row = self._conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
            return str(row[0]) if row is not None else default

    def set_meta(self, key: str, value: str) -> None:
        with self._lock:
            assert self._conn is not None
            self._conn.execute(
                "INSERT INTO meta(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, str(value)),
            )
            self._conn.commit()

    @property
    def schema_version(self) -> int:
        try:
            return int(self.get_meta("schema_version", str(SCHEMA_VERSION)) or SCHEMA_VERSION)
        except ValueError:
            return SCHEMA_VERSION

    # -- jobs ----------------------------------------------------------

    def create_job(self, job: Mapping[str, Any]) -> dict[str, Any]:
        data = dict(job)
        params = data.pop("params", None)
        if params is None:
            params = data.pop("params_json", {})
            if isinstance(params, str):
                try:
                    params = json.loads(params)
                except ValueError:
                    params = {}
        data["params_json"] = json.dumps(params if isinstance(params, dict) else {}, ensure_ascii=False)
        data.setdefault("confirm_destructive", 0)
        if isinstance(data.get("confirm_destructive"), bool):
            data["confirm_destructive"] = 1 if data["confirm_destructive"] else 0
        cols = [c for c in _JOB_COLUMNS if c in data]
        placeholders = ", ".join("?" for _ in cols)
        with self._lock:
            assert self._conn is not None
            try:
                self._conn.execute(
                    f"INSERT INTO jobs ({', '.join(cols)}) VALUES ({placeholders})",
                    [data[c] for c in cols],
                )
            except sqlite3.IntegrityError as exc:
                raise DaemonError(
                    "CONFLICT",
                    f"作业写入冲突（id 或 idempotency_key 已存在）：{exc}",
                    field="idempotency_key",
                    hint="检查幂等键是否重复；重复提交会返回已有作业（deduped=true）",
                ) from exc
            self._conn.commit()
            row = self._conn.execute("SELECT * FROM jobs WHERE id=?", (data["id"],)).fetchone()
            return _job_from_row(row) if row is not None else self.get_job(str(data["id"])) or {}

    def get_job(self, job_id: str) -> dict[str, Any] | None:
        with self._lock:
            assert self._conn is not None
            row = self._conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
            return _job_from_row(row) if row is not None else None

    def get_job_by_idempotency(self, key: str) -> dict[str, Any] | None:
        with self._lock:
            assert self._conn is not None
            row = self._conn.execute("SELECT * FROM jobs WHERE idempotency_key=?", (key,)).fetchone()
            return _job_from_row(row) if row is not None else None

    def update_job(self, job_id: str, **fields: Any) -> dict[str, Any]:
        allowed = set(_JOB_COLUMNS) - {"id"}
        updates: dict[str, Any] = {}
        for key, value in fields.items():
            if key not in allowed:
                continue
            if key == "params":
                updates["params_json"] = json.dumps(value if isinstance(value, dict) else {}, ensure_ascii=False)
            elif key == "confirm_destructive":
                updates["confirm_destructive"] = 1 if value else 0
            else:
                updates[key] = value
        if not updates:
            job = self.get_job(job_id)
            if job is None:
                raise DaemonError("NOT_FOUND", f"作业不存在：{job_id}", field="job_id", hint="用 `skydive-agent job list` 查看已有作业")
            return job
        assignments = ", ".join(f"{key}=?" for key in updates)
        with self._lock:
            assert self._conn is not None
            self._conn.execute(f"UPDATE jobs SET {assignments} WHERE id=?", [*updates.values(), job_id])
            self._conn.commit()
            row = self._conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
            if row is None:
                raise DaemonError("NOT_FOUND", f"作业不存在：{job_id}", field="job_id", hint="用 `skydive-agent job list` 查看已有作业")
            return _job_from_row(row)

    def list_jobs(
        self,
        *,
        states: Sequence[str] | None = None,
        routine_id: str | None = None,
        schedule_id: str | None = None,
        limit: int = 50,
        offset: int = 0,
        order: str = "created_at DESC",
    ) -> tuple[list[dict[str, Any]], int]:
        clauses: list[str] = []
        params: list[Any] = []
        if states:
            placeholders = ", ".join("?" for _ in states)
            clauses.append(f"state IN ({placeholders})")
            params.extend(states)
        if routine_id:
            clauses.append("routine_id=?")
            params.append(routine_id)
        if schedule_id:
            clauses.append("schedule_id=?")
            params.append(schedule_id)
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        with self._lock:
            assert self._conn is not None
            total = int(self._conn.execute(f"SELECT COUNT(*) FROM jobs{where}", params).fetchone()[0])
            rows = self._conn.execute(
                f"SELECT * FROM jobs{where} ORDER BY {order} LIMIT ? OFFSET ?",
                [*params, int(limit), int(offset)],
            ).fetchall()
            return [_job_from_row(r) for r in rows], total

    def queued_jobs(self) -> list[dict[str, Any]]:
        with self._lock:
            assert self._conn is not None
            rows = self._conn.execute(
                "SELECT * FROM jobs WHERE state='queued' ORDER BY priority ASC, created_at ASC"
            ).fetchall()
            return [_job_from_row(r) for r in rows]

    def count_jobs(self, *, states: Sequence[str] | None = None) -> int:
        where = ""
        params: list[Any] = []
        if states:
            where = " WHERE state IN (" + ", ".join("?" for _ in states) + ")"
            params = list(states)
        with self._lock:
            assert self._conn is not None
            return int(self._conn.execute(f"SELECT COUNT(*) FROM jobs{where}", params).fetchone()[0])

    def count_jobs_since(self, since_ts: float) -> int:
        with self._lock:
            assert self._conn is not None
            return int(self._conn.execute("SELECT COUNT(*) FROM jobs WHERE created_at >= ?", (since_ts,)).fetchone()[0])

    def count_active_for_schedule(self, schedule_id: str) -> int:
        placeholders = ", ".join("?" for _ in _ACTIVE_STATES)
        with self._lock:
            assert self._conn is not None
            return int(
                self._conn.execute(
                    f"SELECT COUNT(*) FROM jobs WHERE schedule_id=? AND state IN ({placeholders})",
                    (schedule_id, *_ACTIVE_STATES),
                ).fetchone()[0]
            )

    def jobs_by_state(self) -> dict[str, int]:
        with self._lock:
            assert self._conn is not None
            rows = self._conn.execute("SELECT state, COUNT(*) AS c FROM jobs GROUP BY state").fetchall()
            return {str(r["state"]): int(r["c"]) for r in rows}

    def terminal_jobs(self) -> list[dict[str, Any]]:
        placeholders = ", ".join("?" for _ in _TERMINAL_STATES)
        with self._lock:
            assert self._conn is not None
            rows = self._conn.execute(
                f"SELECT * FROM jobs WHERE state IN ({placeholders}) ORDER BY COALESCE(finished_at, created_at) ASC",
                _TERMINAL_STATES,
            ).fetchall()
            return [_job_from_row(r) for r in rows]

    def delete_job(self, job_id: str) -> bool:
        with self._lock:
            assert self._conn is not None
            cur = self._conn.execute("DELETE FROM jobs WHERE id=?", (job_id,))
            self._conn.execute("DELETE FROM job_events WHERE job_id=?", (job_id,))
            self._conn.commit()
            return cur.rowcount > 0

    # -- job events ----------------------------------------------------

    def add_event(self, job_id: str, kind: str, data: Mapping[str, Any] | None = None, *, ts: float | None = None) -> None:
        with self._lock:
            assert self._conn is not None
            self._conn.execute(
                "INSERT INTO job_events(job_id, ts, kind, data_json) VALUES (?, ?, ?, ?)",
                (job_id, time.time() if ts is None else ts, kind, json.dumps(dict(data or {}), ensure_ascii=False)),
            )
            self._conn.commit()

    def list_events(self, job_id: str, *, limit: int | None = None) -> list[dict[str, Any]]:
        with self._lock:
            assert self._conn is not None
            if limit is not None and limit > 0:
                rows = self._conn.execute(
                    "SELECT * FROM (SELECT * FROM job_events WHERE job_id=? ORDER BY id DESC LIMIT ?) ORDER BY id ASC",
                    (job_id, int(limit)),
                ).fetchall()
            else:
                rows = self._conn.execute("SELECT * FROM job_events WHERE job_id=? ORDER BY id ASC", (job_id,)).fetchall()
            out = []
            for row in rows:
                try:
                    data = json.loads(row["data_json"] or "{}")
                except ValueError:
                    data = {}
                out.append({"id": row["id"], "job_id": row["job_id"], "ts": row["ts"], "kind": row["kind"], "data": data})
            return out

    # -- schedules -----------------------------------------------------

    def create_schedule(self, schedule: Mapping[str, Any]) -> dict[str, Any]:
        data = dict(schedule)
        params = data.pop("params", {})
        expr = data.pop("expr", {})
        data["params_json"] = json.dumps(params if isinstance(params, dict) else {}, ensure_ascii=False)
        data["expr_json"] = json.dumps(expr if isinstance(expr, dict) else {}, ensure_ascii=False)
        if isinstance(data.get("enabled"), bool):
            data["enabled"] = 1 if data["enabled"] else 0
        cols = [c for c in _SCHEDULE_COLUMNS if c in data]
        placeholders = ", ".join("?" for _ in cols)
        with self._lock:
            assert self._conn is not None
            self._conn.execute(
                f"INSERT INTO schedules ({', '.join(cols)}) VALUES ({placeholders})",
                [data[c] for c in cols],
            )
            self._conn.commit()
            row = self._conn.execute("SELECT * FROM schedules WHERE id=?", (data["id"],)).fetchone()
            return _schedule_from_row(row) if row is not None else {}

    def get_schedule(self, schedule_id: str) -> dict[str, Any] | None:
        with self._lock:
            assert self._conn is not None
            row = self._conn.execute("SELECT * FROM schedules WHERE id=?", (schedule_id,)).fetchone()
            return _schedule_from_row(row) if row is not None else None

    def list_schedules(self) -> list[dict[str, Any]]:
        with self._lock:
            assert self._conn is not None
            rows = self._conn.execute("SELECT * FROM schedules ORDER BY created_at ASC").fetchall()
            return [_schedule_from_row(r) for r in rows]

    def update_schedule(self, schedule_id: str, **fields: Any) -> dict[str, Any]:
        allowed = set(_SCHEDULE_COLUMNS) - {"id"}
        updates: dict[str, Any] = {}
        for key, value in fields.items():
            if key not in allowed:
                continue
            if key == "params":
                updates["params_json"] = json.dumps(value if isinstance(value, dict) else {}, ensure_ascii=False)
            elif key == "expr":
                updates["expr_json"] = json.dumps(value if isinstance(value, dict) else {}, ensure_ascii=False)
            elif key == "enabled":
                updates["enabled"] = 1 if value else 0
            else:
                updates[key] = value
        if not updates:
            schedule = self.get_schedule(schedule_id)
            if schedule is None:
                raise DaemonError("NOT_FOUND", f"调度不存在：{schedule_id}", field="schedule_id", hint="用 `skydive-agent schedule list` 查看已有调度")
            return schedule
        assignments = ", ".join(f"{key}=?" for key in updates)
        with self._lock:
            assert self._conn is not None
            self._conn.execute(f"UPDATE schedules SET {assignments} WHERE id=?", [*updates.values(), schedule_id])
            self._conn.commit()
            row = self._conn.execute("SELECT * FROM schedules WHERE id=?", (schedule_id,)).fetchone()
            if row is None:
                raise DaemonError("NOT_FOUND", f"调度不存在：{schedule_id}", field="schedule_id", hint="用 `skydive-agent schedule list` 查看已有调度")
            return _schedule_from_row(row)

    def delete_schedule(self, schedule_id: str) -> bool:
        with self._lock:
            assert self._conn is not None
            cur = self._conn.execute("DELETE FROM schedules WHERE id=?", (schedule_id,))
            self._conn.commit()
            return cur.rowcount > 0

    def due_schedules(self, now_ts: float) -> list[dict[str, Any]]:
        with self._lock:
            assert self._conn is not None
            rows = self._conn.execute(
                "SELECT * FROM schedules WHERE enabled=1 AND next_fire_at IS NOT NULL AND next_fire_at <= ? ORDER BY next_fire_at ASC",
                (now_ts,),
            ).fetchall()
            return [_schedule_from_row(r) for r in rows]
