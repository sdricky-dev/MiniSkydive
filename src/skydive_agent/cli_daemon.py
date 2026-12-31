"""`skydive-agent daemon | job | schedule` CLI (PRD-10 §8, PRD-20 §6-§7)."""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Mapping, Sequence

from .cli_experience import _Palette, _color_enabled
from .cli_routine import (
    RoutineCliError,
    _envelope,
    _load_cfg,
    _parse_duration_seconds,
    _parse_params,
    _parse_time_bound,
    _render_error,
)
from .config import AppConfig

DEFAULT_CONFIG = "config.toml"

DAEMON_HELP_EPILOG = """子命令：
  run                前台运行 daemon（供 launchd/systemd/nohup 调用）
  start              后台启动（若已在运行则提示）
  stop               优雅停止（取消当前作业、释放桌面锁）
  restart            重启
  status             查看状态（--service 显示服务安装状态；daemon 未运行时降级显示）
  logs               查看日志（--since 1h / --tail 200 / --json / -f）
  install-service    生成开机自启配置（macOS launchd / Linux systemd / Windows 任务脚本）
  uninstall-service  删除自启配置（--purge-data 需 --yes）

示例：
  skydive-agent daemon start
  skydive-agent daemon status --json
  skydive-agent daemon logs --since 1h --tail 50
  skydive-agent daemon stop
  skydive-agent daemon install-service
"""

JOB_HELP_EPILOG = """子命令：
  submit   提交作业（--routine <id> [--version N] [--param k=v]... [--dry-run] [--idempotency-key K] [--not-after S]）
  list     列出作业（--state queued,running --routine-id R --limit N --offset N --json）
  show     作业详情（<id> [--json]）
  logs     作业日志（<id> [--tail 200] [--json]）
  cancel   取消作业（<id> [--reason "..."]）
  retry    以原参数重试终态作业（<id>）

示例：
  skydive-agent job submit --routine calc-open --dry-run
  skydive-agent job submit --routine calc-open --param keyword=咖啡 --idempotency-key daily-1
  skydive-agent job list --state queued,running --json
  skydive-agent job show job_20261222T090000_a1b2c3
  skydive-agent job logs job_20261222T090000_a1b2c3 --tail 50
  skydive-agent job cancel job_20261222T090000_a1b2c3 --reason "不需要了"
  skydive-agent job retry job_20261222T090000_a1b2c3
"""

SCHEDULE_HELP_EPILOG = """子命令：
  add      创建调度（--routine <id> (--cron "0 9 * * 1-5" [--tz TZ] | --every 1800 [--jitter 30] | --watch [--every-ms 800] [--cooldown-ms 60000])）
  list     列出调度（--json）
  show     查看调度（<id> [--json]）
  pause    暂停调度（<id>）
  resume   恢复调度（<id>）
  remove   删除调度（<id>）
  run-now  立即触发一次（<id>）

示例：
  skydive-agent schedule add --routine calc-open --cron "0 9 * * 1-5" --tz Asia/Shanghai
  skydive-agent schedule add --routine calc-open --every 1800 --jitter 30 --overlap skip
  skydive-agent schedule add --routine watch-mail --watch --every-ms 800 --cooldown-ms 60000
  skydive-agent schedule list --json
  skydive-agent schedule pause sch_20261222T090000_a1b2c3
  skydive-agent schedule run-now sch_20261222T090000_a1b2c3
"""


def _wrap_daemon_exc(exc: Exception) -> RoutineCliError:
    from .daemon.errors import DaemonError

    if isinstance(exc, RoutineCliError):
        return exc
    if isinstance(exc, DaemonError):
        return RoutineCliError(exc.code, exc.message, field=exc.field, hint=exc.hint)
    return RoutineCliError(
        "EXECUTION_FAILED",
        f"执行失败：{exc}",
        hint="检查 daemon 日志（`skydive-agent daemon logs`）与配置；加 --json 查看结构化错误",
    )


def _add_common(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--config", default=DEFAULT_CONFIG, metavar="PATH", help=f"配置文件路径（默认 {DEFAULT_CONFIG}）")
    parser.add_argument("--runs-dir", dest="runs_dir", metavar="DIR", help="覆盖 context.runs_dir（daemon 数据位于 <DIR>/daemon/）")
    parser.add_argument("--daemon-url", dest="daemon_url", metavar="URL", help="daemon 控制面地址（默认 http://<daemon.host>:<daemon.port>）")
    parser.add_argument("--json", dest="json", action="store_true", help="输出 skydive.cli/v1 JSON 信封")
    parser.add_argument("--color", choices=["auto", "always", "never"], default="auto", help="彩色输出策略")
    parser.add_argument("--no-color", dest="no_color", action="store_true", help="关闭彩色输出")


def _daemon_base(args: argparse.Namespace, cfg: AppConfig) -> str:
    explicit = getattr(args, "daemon_url", None)
    if explicit:
        return str(explicit).rstrip("/")
    host = str(cfg.daemon.host or "127.0.0.1")
    if host in ("0.0.0.0", "::"):
        host = "127.0.0.1"
    return f"http://{host}:{int(cfg.daemon.port)}"


def _token_path(cfg: AppConfig) -> Path:
    return Path(str(cfg.context.runs_dir)).expanduser() / "daemon" / "token"


def _read_token(cfg: AppConfig) -> str:
    path = _token_path(cfg)
    try:
        return path.read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def _http_request(
    cfg: AppConfig,
    args: argparse.Namespace,
    method: str,
    path: str,
    body: Mapping[str, Any] | None = None,
    *,
    timeout: float = 10.0,
    auth: bool = True,
) -> tuple[int, dict[str, Any]]:
    base = _daemon_base(args, cfg)
    url = base + path
    data = None
    headers = {"Accept": "application/json"}
    if body is not None:
        data = json.dumps(dict(body), ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    if auth:
        token = _read_token(cfg)
        if not token:
            raise RoutineCliError(
                "DAEMON_UNAVAILABLE",
                f"daemon 未运行或缺少 token：{_token_path(cfg)}",
                field="token",
                hint="启动 daemon：`skydive-agent daemon start`；然后重试",
            )
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 - local daemon only
            raw = resp.read().decode("utf-8")
            status = int(getattr(resp, "status", 200))
            try:
                payload = json.loads(raw) if raw else {}
            except ValueError:
                payload = {"raw": raw}
            return status, payload if isinstance(payload, dict) else {"raw": payload}
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            payload = json.loads(raw)
        except ValueError:
            payload = {}
        err = payload.get("error") if isinstance(payload, dict) else None
        if isinstance(err, dict):
            raise RoutineCliError(
                str(err.get("code") or "EXECUTION_FAILED"),
                str(err.get("message") or f"daemon 返回 HTTP {exc.code}"),
                field=err.get("field"),
                hint=err.get("hint"),
            ) from None
        raise RoutineCliError("EXECUTION_FAILED", f"daemon 返回 HTTP {exc.code}", hint="查看 `skydive-agent daemon logs`") from None
    except (urllib.error.URLError, ConnectionError, TimeoutError, OSError) as exc:
        raise RoutineCliError(
            "DAEMON_UNAVAILABLE",
            f"daemon 不可达（{base}）：{getattr(exc, 'reason', exc)}",
            field="daemon",
            hint="启动 daemon：`skydive-agent daemon start`；查看状态：`skydive-agent daemon status`",
        ) from None


def _api_data(cfg: AppConfig, args: argparse.Namespace, method: str, path: str, body: Mapping[str, Any] | None = None, **kw: Any) -> Any:
    _status, payload = _http_request(cfg, args, method, path, body, **kw)
    if not payload.get("ok"):
        err = payload.get("error") or {}
        raise RoutineCliError(
            str(err.get("code") or "EXECUTION_FAILED"),
            str(err.get("message") or "daemon 返回错误"),
            field=err.get("field"),
            hint=err.get("hint"),
        )
    return payload.get("data")


def _healthz(cfg: AppConfig, args: argparse.Namespace, timeout: float = 1.0) -> dict[str, Any] | None:
    try:
        _status, payload = _http_request(cfg, args, "GET", "/healthz", timeout=timeout, auth=False)
        return payload
    except Exception:
        return None


# ---------------------------------------------------------------------------
# daemon commands
# ---------------------------------------------------------------------------


def _service_file_path(home: Path | None = None) -> tuple[str, Path]:
    home_dir = home or Path.home()
    if sys.platform == "darwin":
        return "launchd", home_dir / "Library" / "LaunchAgents" / "com.miniskydive.daemon.plist"
    if sys.platform == "win32":
        return "windows", home_dir / ".miniskydive" / "daemon-start.cmd"
    return "systemd", home_dir / ".config" / "systemd" / "user" / "miniskydive-daemon.service"


def install_service(cfg: AppConfig, *, config_arg: str = DEFAULT_CONFIG, home: Path | None = None) -> dict[str, Any]:
    platform_name, path = _service_file_path(home)
    path.parent.mkdir(parents=True, exist_ok=True)
    runs_dir = Path(str(cfg.context.runs_dir)).expanduser().resolve()
    daemon_dir = runs_dir / "daemon"
    daemon_dir.mkdir(parents=True, exist_ok=True)
    config_path = str(Path(config_arg).expanduser().resolve()) if config_arg and Path(config_arg).exists() else ""
    args_list = [sys.executable, "-m", "skydive_agent.cli", "daemon", "run"]
    if config_path:
        args_list.extend(["--config", config_path])
    if platform_name == "launchd":
        args_xml = "".join(f"    <string>{a}</string>\n" for a in args_list)
        content = (
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            '<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">\n'
            '<plist version="1.0">\n<dict>\n'
            "  <key>Label</key><string>com.miniskydive.daemon</string>\n"
            f"  <key>ProgramArguments</key>\n  <array>\n{args_xml}  </array>\n"
            "  <key>RunAtLoad</key><true/>\n"
            "  <key>KeepAlive</key><true/>\n"
            f"  <key>StandardOutPath</key><string>{daemon_dir / 'launchd.out.log'}</string>\n"
            f"  <key>StandardErrorPath</key><string>{daemon_dir / 'launchd.err.log'}</string>\n"
            f"  <key>WorkingDirectory</key><string>{Path.cwd()}</string>\n"
            "</dict>\n</plist>\n"
        )
        hint = f"加载：`launchctl load -w {path}`；卸载：`skydive-agent daemon uninstall-service`"
    elif platform_name == "systemd":
        exec_start = " ".join(args_list)
        content = (
            "[Unit]\nDescription=MiniSkydive background daemon\nAfter=network.target\n\n"
            "[Service]\nType=simple\n"
            f"ExecStart={exec_start}\n"
            "Restart=on-failure\nRestartSec=3\n\n"
            "[Install]\nWantedBy=default.target\n"
        )
        hint = "启用：`systemctl --user daemon-reload && systemctl --user enable --now miniskydive-daemon`"
    else:
        content = "@echo off\r\n" + " ".join(f'"{a}"' if " " in a else a for a in args_list) + "\r\n"
        hint = f"注册登录任务：`schtasks /Create /TN MiniSkydiveDaemon /SC ONLOGON /TR \"{path}\"`"
    path.write_text(content, encoding="utf-8")
    return {"platform": platform_name, "path": str(path), "installed": True, "hint": hint}


def uninstall_service(cfg: AppConfig, *, home: Path | None = None) -> dict[str, Any]:
    platform_name, path = _service_file_path(home)
    removed = False
    if path.is_file():
        try:
            path.unlink()
            removed = True
        except OSError:
            removed = False
    hints = {
        "launchd": f"如已加载：`launchctl bootout gui/$(id -u) {path}`（或 `launchctl unload {path}`）",
        "systemd": "如已启用：`systemctl --user disable --now miniskydive-daemon`",
        "windows": "如已注册：`schtasks /Delete /TN MiniSkydiveDaemon /F`",
    }
    return {"platform": platform_name, "path": str(path), "removed": removed, "hint": hints.get(platform_name, "")}


def _cmd_daemon(args: argparse.Namespace, cfg: AppConfig, color_enabled: bool) -> tuple[dict[str, Any], str, int]:
    from .daemon import Daemon

    pal = _Palette(color_enabled)
    sub = getattr(args, "daemon_cmd", "")
    if sub == "run":
        daemon = Daemon(cfg)
        try:
            asyncio.run(daemon.run())
        except KeyboardInterrupt:
            pass
        return {"stopped": True}, pal.dim("daemon 已停止"), 0
    if sub == "start":
        health = _healthz(cfg, args)
        if health and health.get("status") in ("ok", "degraded"):
            data = {"started": False, "already_running": True, "health": health}
            return data, pal.yellow(f"daemon 已在运行（pid={health.get('pid')}）"), 0
        log_dir = Path(str(cfg.context.runs_dir)).expanduser() / "daemon"
        log_dir.mkdir(parents=True, exist_ok=True)
        out_path = log_dir / "daemon.out.log"
        cmd = [sys.executable, "-m", "skydive_agent.cli", "daemon", "run"]
        cfg_arg = getattr(args, "config", None) or DEFAULT_CONFIG
        if cfg_arg:
            cmd.extend(["--config", cfg_arg])
        if getattr(args, "runs_dir", None):
            cmd.extend(["--runs-dir", str(args.runs_dir)])
        env = dict(os.environ)
        kwargs: dict[str, Any] = {}
        if sys.platform == "win32":
            kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) | getattr(subprocess, "DETACHED_PROCESS", 0)
        else:
            kwargs["start_new_session"] = True
        with out_path.open("ab") as log_file:
            proc = subprocess.Popen(cmd, stdout=log_file, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, env=env, **kwargs)
        deadline = time.time() + 6.0
        health = None
        while time.time() < deadline:
            time.sleep(0.15)
            health = _healthz(cfg, args, timeout=0.5)
            if health and health.get("status") in ("ok", "degraded"):
                break
            if proc.poll() is not None:
                break
        if not health or health.get("status") not in ("ok", "degraded"):
            code = proc.poll()
            raise RoutineCliError(
                "DAEMON_UNAVAILABLE",
                f"daemon 启动失败（退出码 {code}）",
                field="daemon",
                hint=f"查看启动日志 {out_path}，或前台运行 `skydive-agent daemon run --config {cfg_arg}` 排查",
            )
        data = {"started": True, "pid": proc.pid, "health": health, "log": str(out_path)}
        return data, pal.green(f"✓ daemon 已启动（pid={proc.pid}，{cfg.daemon.host}:{cfg.daemon.port}）"), 0
    if sub == "stop":
        health = _healthz(cfg, args)
        if not health:
            data = {"stopped": False, "running": False}
            return data, pal.dim("daemon 未运行"), 0
        _api_data(cfg, args, "POST", "/v1/daemon/stop", {"graceful": True})
        deadline = time.time() + max(2.0, float(cfg.daemon.shutdown_grace_s) + 2.0)
        while time.time() < deadline:
            time.sleep(0.15)
            if not _healthz(cfg, args, timeout=0.4):
                break
        data = {"stopped": True, "running": bool(_healthz(cfg, args, timeout=0.4))}
        return data, pal.green("✓ daemon 已停止"), 0
    if sub == "restart":
        try:
            health = _healthz(cfg, args)
            if health:
                _api_data(cfg, args, "POST", "/v1/daemon/stop", {"graceful": True})
                deadline = time.time() + max(2.0, float(cfg.daemon.shutdown_grace_s) + 2.0)
                while time.time() < deadline:
                    time.sleep(0.15)
                    if not _healthz(cfg, args, timeout=0.4):
                        break
        except Exception:
            pass
        return _cmd_daemon(argparse.Namespace(**{**vars(args), "daemon_cmd": "start"}), cfg, color_enabled)
    if sub == "status":
        service = {"platform": _service_file_path()[0], "path": str(_service_file_path()[1]), "installed": _service_file_path()[1].is_file()}
        health = _healthz(cfg, args)
        if health:
            status_data = _api_data(cfg, args, "GET", "/v1/daemon/status")
            data = {"available": True, "running": True, "health": health, "status": status_data, "service": service}
            lines = [
                pal.green(f"daemon 运行中 · pid={status_data.get('pid')} · {status_data.get('host')}:{status_data.get('port')}"),
                f"  作业：queued={status_data['jobs']['queued']} running={status_data['jobs']['running']} deferred={status_data['jobs']['deferred']} total={status_data['jobs']['total']}",
                f"  调度：共 {status_data['schedules']['total']} 个，启用 {status_data['schedules']['enabled']} 个",
                f"  桌面锁：{status_data['desktop']}",
                pal.dim(f"  数据目录：{status_data.get('data_dir')} · schema v{status_data.get('schema_version')}"),
            ]
            if getattr(args, "service", False):
                lines.append(f"  服务：{service['platform']} · {'已安装' if service['installed'] else '未安装'} · {service['path']}")
            return data, "\n".join(lines), 0
        data = {"available": False, "running": False, "health": None, "status": None, "service": service}
        lines = [
            pal.yellow("daemon 未运行"),
            pal.dim("  启动：`skydive-agent daemon start`；前台调试：`skydive-agent daemon run`"),
        ]
        if getattr(args, "service", False):
            lines.append(f"  服务：{service['platform']} · {'已安装' if service['installed'] else '未安装'} · {service['path']}")
        return data, "\n".join(lines), 0
    if sub == "logs":
        jsonl = Path(str(cfg.context.runs_dir)).expanduser() / "daemon" / "daemon.jsonl"
        since_ts = _parse_time_bound(getattr(args, "since", None))
        tail = max(1, int(getattr(args, "tail", None) or 100))
        level = str(getattr(args, "level", None) or "").strip().lower()
        follow = bool(getattr(args, "follow", False))

        def _read_records() -> list[dict[str, Any]]:
            if not jsonl.is_file():
                return []
            records: list[dict[str, Any]] = []
            for line in jsonl.read_text(encoding="utf-8").splitlines():
                if not line.strip():
                    continue
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(rec, dict):
                    continue
                if since_ts is not None and float(rec.get("ts") or 0.0) < since_ts:
                    continue
                event = str(rec.get("event") or "")
                if level == "error" and not (event in ("error", "job.failed", "job.expired", "job.orphaned", "notify.failed")):
                    continue
                if level == "warn" and event in ("job.finished", "notify.sent", "schedule.fired"):
                    continue
                records.append(rec)
            return records

        records = _read_records()[-tail:]
        if not follow:
            data = {"path": str(jsonl), "items": records, "total": len(records), "tail": tail}
            lines = []
            for rec in records:
                bits = " ".join(f"{k}={v}" for k, v in rec.items() if k not in ("ts", "ts_str", "event") and v not in (None, ""))
                lines.append(f"[{rec.get('ts_str', '')}] {rec.get('event', '')} {bits}".rstrip())
            if not lines:
                lines.append(pal.dim(f"（暂无日志：{jsonl}）"))
            return data, "\n".join(lines), 0
        # follow mode: stream new records until interrupted
        print(pal.dim(f"跟踪 {jsonl}（Ctrl+C 退出）"), file=sys.stderr)
        seen = len(_read_records())
        try:
            while True:
                all_records = _read_records()
                new_records = all_records[seen:]
                for rec in new_records:
                    bits = " ".join(f"{k}={v}" for k, v in rec.items() if k not in ("ts", "ts_str", "event") and v not in (None, ""))
                    print(f"[{rec.get('ts_str', '')}] {rec.get('event', '')} {bits}".rstrip(), flush=True)
                seen = len(all_records)
                time.sleep(0.5)
        except KeyboardInterrupt:
            pass
        return {"path": str(jsonl), "follow": True}, "", 0
    if sub == "install-service":
        data = install_service(cfg, config_arg=getattr(args, "config", None) or DEFAULT_CONFIG)
        lines = [
            pal.green(f"✓ 已生成 {data['platform']} 服务配置：{data['path']}"),
            pal.dim(f"  {data['hint']}"),
        ]
        return data, "\n".join(lines), 0
    if sub == "uninstall-service":
        data = uninstall_service(cfg)
        if getattr(args, "purge_data", False):
            if not getattr(args, "yes", False):
                raise RoutineCliError(
                    "NEEDS_CONFIRM",
                    "--purge-data 会删除 runs/daemon 下的状态库、日志与作业记录，需要 --yes 确认",
                    field="yes",
                    hint="先确认已备份；确需删除请加 `--purge-data --yes`",
                )
            data_dir = Path(str(cfg.context.runs_dir)).expanduser() / "daemon"
            if data_dir.is_dir():
                import shutil

                shutil.rmtree(data_dir, ignore_errors=True)
                data["purged"] = str(data_dir)
        lines = [
            pal.green(f"✓ 已删除服务配置：{data['path']}") if data.get("removed") else pal.dim(f"服务配置不存在：{data['path']}"),
            pal.dim(f"  {data.get('hint', '')}"),
        ]
        if data.get("purged"):
            lines.append(pal.yellow(f"  已清除数据目录：{data['purged']}"))
        return data, "\n".join(lines), 0
    raise RoutineCliError("USAGE_ERROR", f"未知的 daemon 子命令：{sub}", hint="可用：run | start | stop | restart | status | logs | install-service | uninstall-service")


# ---------------------------------------------------------------------------
# job commands
# ---------------------------------------------------------------------------


def _job_line(pal: _Palette, job: Mapping[str, Any]) -> str:
    state = str(job.get("state") or "")
    paint = pal.green if state == "succeeded" else (pal.red if state in ("failed", "orphaned") else (pal.yellow if state in ("queued", "deferred", "running", "leased") else pal.dim))
    return f"{pal.cyan(str(job.get('id')))} · {job.get('routine_id')} · {paint(state)} · trigger={job.get('trigger')} · mode={job.get('mode')}"


def _cmd_job(args: argparse.Namespace, cfg: AppConfig, color_enabled: bool) -> tuple[dict[str, Any], str]:
    pal = _Palette(color_enabled)
    sub = getattr(args, "job_cmd", "")
    if sub == "submit":
        body: dict[str, Any] = {
            "routine_id": args.routine,
            "params": _parse_params(getattr(args, "param", None)),
            "dry_run": bool(getattr(args, "dry_run", False)),
        }
        if getattr(args, "version", None) is not None:
            body["version"] = int(args.version)
        if getattr(args, "idempotency_key", None):
            body["idempotency_key"] = args.idempotency_key
        if getattr(args, "priority", None) is not None:
            body["priority"] = int(args.priority)
        if getattr(args, "timeout", None) is not None:
            body["timeout_s"] = float(args.timeout)
        if getattr(args, "not_after", None) is not None:
            body["not_after_s"] = float(args.not_after)
        data = _api_data(cfg, args, "POST", "/v1/jobs", body)
        job = data["job"]
        if data.get("deduped"):
            lines = [pal.yellow(f"幂等键命中：返回已有作业 {job['id']}（{job['state']}）")]
        else:
            lines = [pal.green(f"✓ 已提交作业 {job['id']}（{job['state']}）"), f"  {job['routine_id']} · mode={job['mode']} · trigger={job['trigger']}"]
            lines.append(pal.dim(f"  查询：`skydive-agent job show {job['id']}`；日志：`job logs {job['id']}`"))
        return data, "\n".join(lines)
    if sub == "list":
        qp: dict[str, str] = {}
        if getattr(args, "state", None):
            qp["state"] = str(args.state)
        if getattr(args, "routine_id", None):
            qp["routine_id"] = str(args.routine_id)
        if getattr(args, "schedule_id", None):
            qp["schedule_id"] = str(args.schedule_id)
        if getattr(args, "limit", None):
            qp["limit"] = str(args.limit)
        if getattr(args, "offset", None):
            qp["offset"] = str(args.offset)
        path = "/v1/jobs" + ("?" + urllib.parse.urlencode(qp) if qp else "")
        data = _api_data(cfg, args, "GET", path)
        lines = [pal.bold(f"作业列表（共 {data.get('total', 0)} 个）")]
        items = data.get("items") or []
        if not items:
            lines.append(pal.dim("  （没有匹配的作业）"))
        for job in items:
            lines.append("  " + _job_line(pal, job))
        if data.get("next_cursor"):
            lines.append(pal.dim(f"更多：加 --offset {data['next_cursor']}"))
        return data, "\n".join(lines)
    if sub == "show":
        data = _api_data(cfg, args, "GET", f"/v1/jobs/{urllib.parse.quote(str(args.job_id))}")
        job = data["job"]
        lines = [
            _job_line(pal, job),
            f"  创建：{job.get('created_at')} · 开始：{job.get('started_at')} · 结束：{job.get('finished_at')}",
            f"  结果：{job.get('result')} · 原因：{job.get('reason')} · divergence：{job.get('divergence_id')}",
            pal.dim(f"  日志：{job.get('log_path')}"),
        ]
        for event in data.get("events") or []:
            lines.append(pal.dim(f"  - {event.get('kind')} @ {event.get('ts')} {event.get('data')}"))
        return data, "\n".join(lines)
    if sub == "logs":
        tail = getattr(args, "tail", None) or 200
        data = _api_data(cfg, args, "GET", f"/v1/jobs/{urllib.parse.quote(str(args.job_id))}/log?tail={int(tail)}")
        lines = list(data.get("lines") or [])
        if not lines:
            lines = [pal.dim("（暂无日志）")]
        return data, "\n".join(lines)
    if sub == "cancel":
        body = {"reason": str(getattr(args, "reason", None) or "cli_cancel")}
        data = _api_data(cfg, args, "POST", f"/v1/jobs/{urllib.parse.quote(str(args.job_id))}/cancel", body)
        job = data["job"]
        return data, pal.yellow(f"已请求取消作业 {job['id']}（当前状态 {job['state']}）")
    if sub == "retry":
        data = _api_data(cfg, args, "POST", f"/v1/jobs/{urllib.parse.quote(str(args.job_id))}/retry", {})
        job = data["job"]
        return data, pal.green(f"✓ 已创建重试作业 {job['id']}（retry_of={job.get('retry_of')}，{job['state']}）")
    raise RoutineCliError("USAGE_ERROR", f"未知的 job 子命令：{sub}", hint="可用：submit | list | show | logs | cancel | retry")


# ---------------------------------------------------------------------------
# schedule commands
# ---------------------------------------------------------------------------


def _cmd_schedule(args: argparse.Namespace, cfg: AppConfig, color_enabled: bool) -> tuple[dict[str, Any], str]:
    pal = _Palette(color_enabled)
    sub = getattr(args, "schedule_cmd", "")
    if sub == "add":
        kinds = [name for name in ("cron", "every", "watch") if getattr(args, name, None) not in (None, False)]
        if len(kinds) != 1:
            raise RoutineCliError(
                "USAGE_ERROR",
                "需要且只能指定一种调度类型：--cron | --every | --watch",
                field="kind",
                hint='例如 `--cron "0 9 * * 1-5"` 或 `--every 1800` 或 `--watch --every-ms 800`',
            )
        kind = {"cron": "cron", "every": "interval", "watch": "watch"}[kinds[0]]
        if kind == "cron":
            expr = {"cron": str(args.cron)}
            if getattr(args, "tz", None):
                expr["timezone"] = str(args.tz)
        elif kind == "interval":
            expr = {"every_s": float(args.every)}
            if getattr(args, "jitter", None) is not None:
                expr["jitter_s"] = float(args.jitter)
        else:
            expr = {}
            if getattr(args, "every_ms", None) is not None:
                expr["every_ms"] = float(args.every_ms)
            if getattr(args, "cooldown_ms", None) is not None:
                expr["cooldown_ms"] = float(args.cooldown_ms)
        body = {
            "routine_id": args.routine,
            "kind": kind,
            "expr": expr,
            "params": _parse_params(getattr(args, "param", None)),
        }
        if getattr(args, "overlap", None):
            body["overlap_policy"] = args.overlap
        if getattr(args, "misfire", None):
            body["misfire_policy"] = args.misfire
        data = _api_data(cfg, args, "POST", "/v1/schedules", body)
        schedule = data["schedule"]
        lines = [
            pal.green(f"✓ 已创建调度 {schedule['id']}（{schedule['kind']}）"),
            f"  流程：{schedule['routine_id']} · 表达式：{json.dumps(schedule['expr'], ensure_ascii=False)}",
            pal.dim(f"  下次触发：{schedule.get('next_fire_at')} · overlap={schedule.get('overlap_policy')} · misfire={schedule.get('misfire_policy')}"),
        ]
        return data, "\n".join(lines)
    if sub == "list":
        data = _api_data(cfg, args, "GET", "/v1/schedules")
        lines = [pal.bold(f"调度列表（共 {data.get('total', 0)} 个）")]
        items = data.get("items") or []
        if not items:
            lines.append(pal.dim("  （暂无调度）"))
        for schedule in items:
            state = "启用" if schedule.get("enabled") else "暂停"
            lines.append(
                f"  {pal.cyan(schedule['id'])} · {schedule['routine_id']} · {schedule['kind']} · {state} · "
                f"{json.dumps(schedule['expr'], ensure_ascii=False)} · next={schedule.get('next_fire_at')}"
            )
        return data, "\n".join(lines)
    if sub == "show":
        data = _api_data(cfg, args, "GET", f"/v1/schedules/{urllib.parse.quote(str(args.schedule_id))}")
        schedule = data["schedule"]
        return data, "\n".join(
            [
                f"{pal.cyan(schedule['id'])} · {schedule['routine_id']} · {schedule['kind']}",
                f"  启用：{schedule['enabled']} · 表达式：{json.dumps(schedule['expr'], ensure_ascii=False)}",
                f"  overlap={schedule['overlap_policy']} · misfire={schedule['misfire_policy']}",
                f"  next_fire_at={schedule.get('next_fire_at')} · last_fire_at={schedule.get('last_fire_at')}",
            ]
        )
    if sub in ("pause", "resume"):
        enabled = sub == "resume"
        data = _api_data(cfg, args, "PATCH", f"/v1/schedules/{urllib.parse.quote(str(args.schedule_id))}", {"enabled": enabled})
        schedule = data["schedule"]
        return data, pal.green(f"✓ 调度 {schedule['id']} 已{'恢复' if enabled else '暂停'}")
    if sub == "remove":
        data = _api_data(cfg, args, "DELETE", f"/v1/schedules/{urllib.parse.quote(str(args.schedule_id))}")
        return data, pal.green(f"✓ 已删除调度 {args.schedule_id}")
    if sub == "run-now":
        data = _api_data(cfg, args, "POST", f"/v1/schedules/{urllib.parse.quote(str(args.schedule_id))}/run-now", {})
        job = data["job"]
        return data, pal.green(f"✓ 已触发调度 {args.schedule_id} → 作业 {job['id']}")
    raise RoutineCliError("USAGE_ERROR", f"未知的 schedule 子命令：{sub}", hint="可用：add | list | show | pause | resume | remove | run-now")


# ---------------------------------------------------------------------------
# argparse registration
# ---------------------------------------------------------------------------


def register_daemon_commands(parser: argparse.ArgumentParser) -> None:
    sub = parser.add_subparsers(dest="daemon_cmd", required=True)
    p = sub.add_parser("run", help="前台运行 daemon（供服务管理器调用）", formatter_class=argparse.RawDescriptionHelpFormatter)
    _add_common(p)
    p = sub.add_parser("start", help="后台启动 daemon", formatter_class=argparse.RawDescriptionHelpFormatter)
    _add_common(p)
    p = sub.add_parser("stop", help="优雅停止 daemon", formatter_class=argparse.RawDescriptionHelpFormatter)
    _add_common(p)
    p = sub.add_parser("restart", help="重启 daemon", formatter_class=argparse.RawDescriptionHelpFormatter)
    _add_common(p)
    p = sub.add_parser("status", help="查看 daemon 状态", formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--service", action="store_true", help="同时显示开机自启服务安装状态")
    _add_common(p)
    p = sub.add_parser("logs", help="查看 daemon 日志", formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("-f", "--follow", action="store_true", help="持续跟踪新日志（Ctrl+C 退出）")
    p.add_argument("--since", metavar="TIME", help="起始时间（7d/24h/30m 或 YYYY-MM-DD HH:MM:SS）")
    p.add_argument("--level", choices=["info", "warn", "error"], help="日志级别过滤（error/warn 为事件粗分类）")
    p.add_argument("--tail", type=int, default=100, metavar="N", help="显示最近 N 条（默认 100）")
    _add_common(p)
    p = sub.add_parser("install-service", help="生成开机自启配置（launchd/systemd/Windows 脚本）", formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--user", action="store_true", help="安装为用户级服务（当前平台均为用户级）")
    _add_common(p)
    p = sub.add_parser("uninstall-service", help="删除开机自启配置", formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--purge-data", action="store_true", help="同时删除 runs/daemon 数据（需 --yes）")
    p.add_argument("--yes", action="store_true", help="确认删除数据")
    _add_common(p)


def register_job_commands(parser: argparse.ArgumentParser) -> None:
    sub = parser.add_subparsers(dest="job_cmd", required=True)
    p = sub.add_parser("submit", help="提交后台作业", formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--routine", required=True, metavar="ID", help="流程 id")
    p.add_argument("--version", type=int, metavar="N", help="指定历史版本")
    p.add_argument("--param", action="append", metavar="K=V", help="传入参数（可重复）")
    p.add_argument("--dry-run", action="store_true", help="只模拟执行（DryRunExecutor），不触碰真实桌面")
    p.add_argument("--idempotency-key", dest="idempotency_key", metavar="KEY", help="幂等键（重复提交返回已有作业）")
    p.add_argument("--priority", type=int, metavar="P", help="优先级 0-3（默认 1；越小越优先）")
    p.add_argument("--timeout", type=float, metavar="S", help="作业超时秒数（默认 [daemon] job_timeout_s）")
    p.add_argument("--not-after", dest="not_after", type=float, metavar="S", help="截止时间（秒）；到期未执行转为 expired")
    p.add_argument("--force", action="store_true", help="兼容参数（不绕过桌面锁）")
    _add_common(p)
    p = sub.add_parser("list", help="列出作业", formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--state", metavar="S[,S]", help="按状态过滤（逗号分隔）")
    p.add_argument("--routine-id", dest="routine_id", metavar="ID", help="按流程 id 过滤")
    p.add_argument("--schedule-id", dest="schedule_id", metavar="ID", help="按调度 id 过滤")
    p.add_argument("--limit", type=int, metavar="N", help="每页条数（默认 50）")
    p.add_argument("--offset", type=int, metavar="N", help="偏移量（默认 0）")
    _add_common(p)
    p = sub.add_parser("show", help="查看作业详情", formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("job_id", metavar="JOB_ID", help="作业 id")
    _add_common(p)
    p = sub.add_parser("logs", help="查看作业日志", formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("job_id", metavar="JOB_ID", help="作业 id")
    p.add_argument("--tail", type=int, default=200, metavar="N", help="显示最近 N 条（默认 200）")
    _add_common(p)
    p = sub.add_parser("cancel", help="取消作业", formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("job_id", metavar="JOB_ID", help="作业 id")
    p.add_argument("--reason", default="cli_cancel", metavar="TEXT", help="取消原因（写入事件与作业记录）")
    _add_common(p)
    p = sub.add_parser("retry", help="重试终态作业", formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("job_id", metavar="JOB_ID", help="作业 id")
    _add_common(p)


def register_schedule_commands(parser: argparse.ArgumentParser) -> None:
    sub = parser.add_subparsers(dest="schedule_cmd", required=True)
    p = sub.add_parser("add", help="创建调度", formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--routine", required=True, metavar="ID", help="流程 id")
    p.add_argument("--cron", metavar="EXPR", help='5 字段 cron，例如 "0 9 * * 1-5"')
    p.add_argument("--tz", metavar="TZ", help="时区（IANA，例如 Asia/Shanghai）")
    p.add_argument("--every", type=float, metavar="SEC", help="间隔秒数")
    p.add_argument("--jitter", type=float, metavar="SEC", help="抖动秒数（0-N）")
    p.add_argument("--watch", action="store_true", help="监听调度（mode: watch 流程）")
    p.add_argument("--every-ms", dest="every_ms", type=float, metavar="MS", help="watch 采样间隔毫秒（默认 800）")
    p.add_argument("--cooldown-ms", dest="cooldown_ms", type=float, metavar="MS", help="watch 冷却毫秒（默认 60000）")
    p.add_argument("--param", action="append", metavar="K=V", help="传入参数（可重复）")
    p.add_argument("--overlap", choices=["skip", "queue", "replace"], help="重叠策略（默认 skip）")
    p.add_argument("--misfire", choices=["skip", "run_once"], help="错过触发策略（默认 skip）")
    _add_common(p)
    p = sub.add_parser("list", help="列出调度", formatter_class=argparse.RawDescriptionHelpFormatter)
    _add_common(p)
    p = sub.add_parser("show", help="查看调度", formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("schedule_id", metavar="SCHEDULE_ID", help="调度 id")
    _add_common(p)
    p = sub.add_parser("pause", help="暂停调度", formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("schedule_id", metavar="SCHEDULE_ID", help="调度 id")
    _add_common(p)
    p = sub.add_parser("resume", help="恢复调度", formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("schedule_id", metavar="SCHEDULE_ID", help="调度 id")
    _add_common(p)
    p = sub.add_parser("remove", help="删除调度", formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("schedule_id", metavar="SCHEDULE_ID", help="调度 id")
    _add_common(p)
    p = sub.add_parser("run-now", help="立即触发一次", formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("schedule_id", metavar="SCHEDULE_ID", help="调度 id")
    _add_common(p)


def run_daemon_cli(args: argparse.Namespace) -> int:
    started = time.perf_counter()
    cmd = getattr(args, "cmd", "daemon")
    sub = getattr(args, f"{cmd}_cmd", "")
    command = f"{cmd}.{sub}"
    json_mode = bool(getattr(args, "json", False))
    color_enabled = _color_enabled(args)
    exit_code = 0
    try:
        cfg = _load_cfg(args)
        if cmd == "daemon":
            data, human, exit_code = _cmd_daemon(args, cfg, color_enabled)
        elif cmd == "job":
            data, human = _cmd_job(args, cfg, color_enabled)
        elif cmd == "schedule":
            data, human = _cmd_schedule(args, cfg, color_enabled)
        else:
            raise RoutineCliError("USAGE_ERROR", f"未知命令组：{cmd}", hint="可用：daemon | job | schedule")
    except Exception as exc:  # noqa: BLE001 - never leak traceback
        wrapped = _wrap_daemon_exc(exc)
        return _render_error(
            wrapped,
            command=command,
            json_mode=json_mode,
            color_enabled=color_enabled,
            elapsed_ms=(time.perf_counter() - started) * 1000.0,
        )
    elapsed_ms = (time.perf_counter() - started) * 1000.0
    if json_mode:
        if exit_code == 0:
            env = _envelope(command, data, ok=True, elapsed_ms=elapsed_ms)
        else:
            env = _envelope(
                command,
                data,
                ok=False,
                elapsed_ms=elapsed_ms,
                error={"code": "EXECUTION_FAILED", "message": f"命令完成但退出码为 {exit_code}", "path": None, "field": None, "hint": "查看 data 明细"},
            )
        print(json.dumps(env, ensure_ascii=False, indent=2))
    elif human:
        print(human)
    return exit_code
