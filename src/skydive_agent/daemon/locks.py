"""Cross-process locks for the daemon: pid lock, desktop lock, user activity and preempt."""
from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path
from typing import Any

from .errors import DaemonError


def pid_alive(pid: int) -> bool:
    """Best-effort process liveness check (POSIX and Windows)."""
    if pid <= 0:
        return False
    if sys.platform == "win32":
        try:
            import ctypes

            PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            handle = ctypes.windll.kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
            if not handle:
                return False
            try:
                exit_code = ctypes.c_ulong()
                ok = ctypes.windll.kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code))
                return bool(ok) and exit_code.value == 259  # STILL_ACTIVE
            finally:
                ctypes.windll.kernel32.CloseHandle(handle)
        except Exception:
            return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _read_json(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _write_json_atomic(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{time.time_ns()}.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


class PidLock:
    """Single-instance lock (``runs/daemon/daemon.pid``, flock on POSIX)."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path).expanduser()
        self._handle: Any = None

    def read(self) -> dict[str, Any]:
        return _read_json(self.path)

    def acquire(self) -> dict[str, Any]:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        info = {
            "pid": os.getpid(),
            "started_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "version": "0.3.0",
        }
        if sys.platform == "win32":
            try:
                fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            except FileExistsError:
                existing = self.read()
                pid = int(existing.get("pid") or 0)
                if not pid_alive(pid):
                    try:
                        self.path.unlink()
                    except OSError:
                        pass
                    fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
                else:
                    raise DaemonError(
                        "LOCKED",
                        f"daemon 已在运行（pid={pid}，启动于 {existing.get('started_at', '未知')}）",
                        field="daemon.pid",
                        hint="使用 `skydive-agent daemon status` 查看；需要重启请用 `skydive-agent daemon restart`",
                    ) from None
            os.write(fd, json.dumps(info, ensure_ascii=False).encode("utf-8"))
            os.close(fd)
            self._handle = True
            return info
        import fcntl

        handle = self.path.open("a+", encoding="utf-8")
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            existing = self.read()
            handle.close()
            pid = int(existing.get("pid") or 0)
            raise DaemonError(
                "LOCKED",
                f"daemon 已在运行（pid={pid}，启动于 {existing.get('started_at', '未知')}）",
                field="daemon.pid",
                hint="使用 `skydive-agent daemon status` 查看；需要重启请用 `skydive-agent daemon restart`",
            ) from None
        handle.seek(0)
        handle.truncate()
        handle.write(json.dumps(info, ensure_ascii=False) + "\n")
        handle.flush()
        try:
            os.chmod(self.path, 0o600)
        except OSError:
            pass
        self._handle = handle
        return info

    def release(self) -> None:
        handle = self._handle
        self._handle = None
        if handle is None:
            return
        if sys.platform == "win32":
            try:
                self.path.unlink()
            except OSError:
                pass
            return
        try:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        except Exception:
            pass
        try:
            handle.close()
        except Exception:
            pass
        try:
            self.path.unlink()
        except OSError:
            pass

    @property
    def held(self) -> bool:
        return self._handle is not None


class DesktopLock:
    """Exclusive desktop lock JSON (``runs/daemon/desktop.lock``)."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path).expanduser()

    def read(self) -> dict[str, Any] | None:
        if not self.path.is_file():
            return None
        data = _read_json(self.path)
        return data or None

    def status(self) -> dict[str, Any]:
        info = self.read()
        if not info:
            return {"locked": False, "holder": None, "pid": None, "job_id": None, "acquired_at": None}
        pid = int(info.get("pid") or 0)
        alive = pid_alive(pid) if pid else False
        if not alive:
            return {
                "locked": False,
                "holder": info.get("holder"),
                "pid": pid or None,
                "job_id": info.get("job_id"),
                "acquired_at": info.get("acquired_at"),
                "stale": True,
            }
        return {
            "locked": True,
            "holder": info.get("holder"),
            "pid": pid,
            "job_id": info.get("job_id"),
            "acquired_at": info.get("acquired_at"),
            "stale": False,
        }

    def cleanup_stale(self) -> bool:
        info = self.read()
        if not info:
            return False
        pid = int(info.get("pid") or 0)
        if pid and pid != os.getpid() and not pid_alive(pid):
            try:
                self.path.unlink()
            except OSError:
                return False
            return True
        return False

    def acquire(self, *, holder: str, job_id: str = "", mode: str = "replay") -> bool:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "holder": holder,
            "pid": os.getpid(),
            "job_id": job_id,
            "acquired_at": time.time(),
            "mode": mode,
        }
        for _attempt in range(2):
            try:
                fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            except FileExistsError:
                existing = self.read() or {}
                pid = int(existing.get("pid") or 0)
                if pid and pid != os.getpid() and not pid_alive(pid):
                    try:
                        self.path.unlink()
                    except OSError:
                        pass
                    continue
                if pid == os.getpid() and existing.get("holder") == holder and existing.get("job_id") == job_id:
                    _write_json_atomic(self.path, payload)
                    return True
                return False
            try:
                os.write(fd, json.dumps(payload, ensure_ascii=False).encode("utf-8"))
            finally:
                os.close(fd)
            return True
        return False

    def release(self, *, holder: str | None = None, job_id: str | None = None) -> bool:
        info = self.read()
        if not info:
            return False
        if holder is not None and info.get("holder") != holder:
            return False
        if job_id is not None and info.get("job_id") != job_id:
            return False
        try:
            self.path.unlink()
            return True
        except OSError:
            return False


def write_user_activity(
    path: str | Path,
    *,
    active: bool = True,
    screen_locked: bool = False,
    source: str = "serve",
    ts: float | None = None,
) -> Path:
    p = Path(path).expanduser()
    _write_json_atomic(
        p,
        {
            "ts": time.time() if ts is None else ts,
            "active": bool(active),
            "screen_locked": bool(screen_locked),
            "source": source,
        },
    )
    return p


def read_user_activity(path: str | Path) -> dict[str, Any]:
    p = Path(path).expanduser()
    if not p.is_file():
        return {}
    return _read_json(p)


def user_busy_reason(path: str | Path, *, idle_grace_s: float = 3.0, now: float | None = None) -> str | None:
    info = read_user_activity(path)
    if not info:
        return None
    if info.get("screen_locked") or info.get("locked"):
        return "screen_locked"
    if info.get("active"):
        ts = float(info.get("ts") or 0.0)
        current = time.time() if now is None else now
        if current - ts <= max(0.0, float(idle_grace_s)):
            return "user_active"
    return None


def request_preempt(path: str | Path, reason: str = "superseded") -> Path:
    p = Path(path).expanduser()
    _write_json_atomic(p, {"reason": reason, "ts": time.time()})
    return p


def consume_preempt(path: str | Path) -> str | None:
    p = Path(path).expanduser()
    if not p.is_file():
        return None
    info = _read_json(p)
    try:
        p.unlink()
    except OSError:
        pass
    return str(info.get("reason") or "superseded")
