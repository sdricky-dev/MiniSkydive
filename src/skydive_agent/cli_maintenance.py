"""PRD-20 maintenance CLI: doctor/status/schema/backup/restore/migrate/audit/secrets/cache/diagnostics/notify/completion."""
from __future__ import annotations

import argparse
import csv
import dataclasses
import hashlib
import importlib.util
import io
import json
import os
import re
import secrets as _secrets
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import time
import urllib.request
import uuid
import zipfile
from pathlib import Path
from typing import Any, Mapping, Sequence

from .cli_daemon import _api_data, _healthz, _http_request
from .cli_experience import _Palette, _color_enabled, _cli_version
from .cli_routine import (
    RoutineCliError,
    _envelope,
    _load_cfg,
    _parse_time_bound,
    _render_error,
)
from .config import AppConfig, load_config

DEFAULT_CONFIG = "config.toml"
BACKUP_SCHEMA = "skydive.backup/v1"
DIAGNOSTICS_SCHEMA = "skydive.diagnostics/v1"
SECRETS_SCHEMA = "skydive.secrets/v1"
MAINTENANCE_COMMANDS = (
    "doctor",
    "status",
    "schema",
    "backup",
    "restore",
    "migrate",
    "audit",
    "secrets",
    "cache",
    "diagnostics",
    "notify",
    "completion",
)

MAINT_HELP_EPILOG = """维护命令：
  doctor       全局体检（配置/依赖/权限/流程 lint/经验库/daemon/密钥引用/磁盘）
  status       一屏总览（版本、daemon、serve、流程/经验/分叉计数、磁盘）
  schema       查看各数据文件 schema 版本
  backup       备份自动化资产到 tar.gz（--out FILE [--include state|config|audit|all] [--dry-run]）
  restore      从备份恢复（默认预演；--yes 执行，恢复前自动备份当前）
  migrate      状态库迁移（默认预演；--apply --yes 执行）
  audit        审计：query / export / verify
  secrets      密钥引用：set / list / remove / check（值只从 stdin 或 keychain 读取，绝不回显）
  cache        缓存：stats / clear --what ocr|frames|tmp（默认预演；--apply 执行）
  diagnostics  脱敏诊断包：collect [--out ZIP] [--since 24h] [--include-frames] [--include-text]
  notify       通知通道自检：test [--channel system|webhook|im]
  completion   Shell 补全脚本：bash | zsh | fish

示例：
  skydive-agent doctor --json
  skydive-agent status
  skydive-agent backup --out backups/miniskydive.tar.gz
  skydive-agent restore --from backups/miniskydive.tar.gz --dry-run
  skydive-agent migrate --dry-run
  skydive-agent audit verify --json
  echo -n "sk-xxx" | skydive-agent secrets set API_KEY --stdin
  skydive-agent secrets list
  skydive-agent diagnostics collect --out diag.zip
  skydive-agent completion zsh
"""

# ---------------------------------------------------------------------------
# shared helpers
# ---------------------------------------------------------------------------


def _wrap_maint_exc(exc: Exception) -> RoutineCliError:
    if isinstance(exc, RoutineCliError):
        return exc
    from .daemon.errors import DaemonError

    if isinstance(exc, DaemonError):
        return RoutineCliError(exc.code, exc.message, field=exc.field, hint=exc.hint)
    from .routines.store import RoutineStoreError

    if isinstance(exc, RoutineStoreError):
        missing = any(t in exc.message for t in ("不存在", "未找到", "找不到"))
        return RoutineCliError("NOT_FOUND" if missing else "SCHEMA_INVALID", exc.message, field=exc.field or None, hint=exc.hint or None)
    return RoutineCliError(
        "EXECUTION_FAILED",
        f"执行失败：{exc}",
        hint="查看日志或加 --json 查看结构化错误；如持续失败请附上输出反馈",
    )


def _add_common(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--config", default=DEFAULT_CONFIG, metavar="PATH", help=f"配置文件路径（默认 {DEFAULT_CONFIG}）")
    parser.add_argument("--runs-dir", dest="runs_dir", metavar="DIR", help="覆盖 context.runs_dir")
    parser.add_argument("--memory-id", dest="memory_id", metavar="ID", help="覆盖 context.desktop_memory_id（默认 desktop）")
    parser.add_argument("--routines-dir", dest="routines_dir", metavar="DIR", help="覆盖 [routines] dir（默认 routines）")
    parser.add_argument("--daemon-url", dest="daemon_url", metavar="URL", help="daemon 控制面地址（默认 http://<daemon.host>:<daemon.port>）")
    parser.add_argument("--json", dest="json", action="store_true", help="输出 skydive.cli/v1 JSON 信封")
    parser.add_argument("--color", choices=["auto", "always", "never"], default="auto", help="彩色输出策略")
    parser.add_argument("--no-color", dest="no_color", action="store_true", help="关闭彩色输出")


def _runs_dir(cfg: AppConfig) -> Path:
    return Path(str(cfg.context.runs_dir)).expanduser()


def _routines_dir(cfg: AppConfig) -> Path:
    return Path(str(cfg.routines.dir)).expanduser()


def _session_dir(cfg: AppConfig) -> Path:
    return _runs_dir(cfg) / str(cfg.context.desktop_memory_id)


def _now_str() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


# ---------------------------------------------------------------------------
# ops audit (runs/audit/ops.jsonl with optional hash chain)
# ---------------------------------------------------------------------------


def _ops_audit_path(cfg: AppConfig) -> Path:
    return _runs_dir(cfg) / "audit" / "ops.jsonl"


def _entry_hash(entry: Mapping[str, Any]) -> str:
    body = {k: v for k, v in entry.items() if k != "hash"}
    canonical = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256((str(body.get("prev_hash") or "") + canonical).encode("utf-8")).hexdigest()


def append_ops_audit(
    cfg: AppConfig,
    command: str,
    target: str = "",
    *,
    dry_run: bool = False,
    result: str = "ok",
    exit_code: int = 0,
    duration_ms: float = 0.0,
    actor: str | None = None,
) -> dict[str, Any]:
    path = _ops_audit_path(cfg)
    path.parent.mkdir(parents=True, exist_ok=True)
    prev_hash = ""
    if path.is_file():
        try:
            lines = [ln for ln in path.read_text(encoding="utf-8").splitlines() if ln.strip()]
            if lines:
                last = json.loads(lines[-1])
                prev_hash = str(last.get("hash") or "") if isinstance(last, dict) else ""
        except Exception:
            prev_hash = ""
    entry = {
        "ts": _now_str(),
        "trace_id": f"tr_{time.strftime('%Y%m%dT%H%M%S')}_{uuid.uuid4().hex[:6]}",
        "actor": actor or f"cli:{os.environ.get('USER') or os.environ.get('USERNAME') or 'local'}",
        "command": command,
        "target": str(target or ""),
        "dry_run": bool(dry_run),
        "result": str(result),
        "exit_code": int(exit_code),
        "duration_ms": round(max(0.0, float(duration_ms)), 2),
        "prev_hash": prev_hash,
    }
    entry["hash"] = _entry_hash(entry)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
    return entry


def _read_ops_audit(cfg: AppConfig) -> list[dict[str, Any]]:
    path = _ops_audit_path(cfg)
    if not path.is_file():
        return []
    out: list[dict[str, Any]] = []
    for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip():
            continue
        try:
            item = json.loads(line)
        except ValueError as exc:
            raise RoutineCliError(
                "SCHEMA_INVALID",
                f"审计日志解析失败（第 {lineno} 行）：{exc}",
                path=str(path),
                field=f"ops.jsonl:{lineno}",
                hint="该文件为只追加 JSONL；用 `skydive-agent audit verify` 检查完整性",
            ) from exc
        if isinstance(item, dict):
            out.append(item)
    return out


# ---------------------------------------------------------------------------
# secrets store + references
# ---------------------------------------------------------------------------


def _secrets_path(cfg: AppConfig) -> Path:
    return _runs_dir(cfg) / "secrets" / "secrets.json"


def _load_secrets(cfg: AppConfig) -> dict[str, dict[str, Any]]:
    path = _secrets_path(cfg)
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    items = data.get("items") if isinstance(data, dict) else None
    if not isinstance(items, dict):
        return {}
    return {str(k): dict(v) for k, v in items.items() if isinstance(v, Mapping)}


def _save_secrets(cfg: AppConfig, items: Mapping[str, Mapping[str, Any]]) -> Path:
    path = _secrets_path(cfg)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {"schema": SECRETS_SCHEMA, "updated_at": _now_str(), "items": {str(k): dict(v) for k, v in items.items()}}
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    os.replace(tmp, path)
    return path


def _secret_refs(cfg: AppConfig) -> list[dict[str, str]]:
    from .routines.store import RoutineStore

    refs: list[dict[str, str]] = []
    try:
        scan = RoutineStore(_routines_dir(cfg)).scan()
    except Exception:
        return refs
    for script in scan.scripts:
        for index, step in enumerate(script.all_steps(), 1):
            args = getattr(step, "args", None) or {}
            if isinstance(args, Mapping) and args.get("secret_ref"):
                refs.append({"routine_id": script.id, "step": str(index), "ref": str(args["secret_ref"])})
            source = getattr(step, "source", None) or {}
            if isinstance(source, Mapping) and source.get("secret_ref"):
                refs.append({"routine_id": script.id, "step": str(index), "ref": str(source["secret_ref"])})
    return refs


def _resolve_secret_ref(ref: str, store_items: Mapping[str, Mapping[str, Any]]) -> tuple[bool, str]:
    text = str(ref or "").strip()
    if not text:
        return False, "empty"
    if text.startswith("env:"):
        name = text[4:]
        return (bool(os.environ.get(name)), "env")
    if text.startswith("keychain://"):
        if sys.platform == "darwin" and shutil.which("security"):
            rest = text[len("keychain://"):]
            if "/" in rest:
                service, account = rest.split("/", 1)
                try:
                    proc = subprocess.run(
                        ["security", "find-generic-password", "-s", service, "-a", account, "-w"],
                        capture_output=True,
                        timeout=2,
                        check=False,
                    )
                    return (proc.returncode == 0 and bool(proc.stdout.strip()), "keychain")
                except Exception:
                    return False, "keychain"
        return False, "keychain"
    name = text[len("secret:"):] if text.startswith("secret:") else text
    return (name in store_items, "store")


def _canary_values(cfg: AppConfig) -> list[str]:
    values: list[str] = []
    for item in _load_secrets(cfg).values():
        value = str(item.get("value") or "")
        if value:
            values.append(value)
    return values


# ---------------------------------------------------------------------------
# doctor
# ---------------------------------------------------------------------------


def _permission_check(cfg: AppConfig) -> dict[str, Any]:
    from .actions.executor import check_platform_permissions

    return check_platform_permissions(
        target=str(getattr(cfg.agent, "device_target", "auto") or "auto"),
        adb_serial=str(getattr(cfg.agent, "adb_serial", "") or ""),
        adb_path=str(getattr(cfg.agent, "adb_path", "adb") or "adb"),
    )


def _doctor_result(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    findings: list[dict[str, Any]] = []

    def add(code: str, severity: str, message: str, *, hint: str = "", path: str | None = None, field: str | None = None) -> None:
        findings.append({"code": code, "severity": severity, "message": message, "hint": hint, "path": path, "field": field})

    cfg_arg = getattr(args, "config", None) or DEFAULT_CONFIG
    cfg_path = Path(cfg_arg).expanduser()
    cfg: AppConfig
    try:
        if cfg_path.is_file():
            cfg = load_config(cfg_path)
            add("CONFIG_OK", "info", f"配置可解析：{cfg_path}", path=str(cfg_path))
        elif cfg_arg != DEFAULT_CONFIG:
            raise FileNotFoundError(f"配置文件不存在：{cfg_path}")
        else:
            cfg = load_config(None)
            add("CONFIG_DEFAULT", "info", "未找到 config.toml，使用内置默认配置", hint="复制 config.toml 模板或指定 --config PATH")
    except FileNotFoundError:
        add("CONFIG_MISSING", "error", f"配置文件不存在：{cfg_path}", hint="检查 --config 路径，或省略 --config 使用默认配置", path=str(cfg_path), field="config")
        cfg = AppConfig()
    except Exception as exc:
        add("CONFIG_INVALID", "error", f"配置文件解析失败：{exc}", hint="检查 TOML 语法（引号/括号/节名）；修正后重试", path=str(cfg_path), field="config")
        cfg = AppConfig()
    runs_override = getattr(args, "runs_dir", None)
    if runs_override:
        cfg.context.runs_dir = str(Path(runs_override).expanduser())
    routines_override = getattr(args, "routines_dir", None)
    if routines_override:
        cfg.routines.dir = str(Path(routines_override).expanduser())
    memory_override = getattr(args, "memory_id", None)
    if memory_override:
        cfg.context.desktop_memory_id = str(memory_override)

    # dependencies
    missing_deps = [name for name in ("PIL", "numpy") if importlib.util.find_spec(name) is None]
    if missing_deps:
        add("DEP_MISSING", "error", f"缺少依赖：{', '.join(missing_deps)}", hint="重新安装依赖：`pip install -e .`（或 `uv sync`）")
    else:
        add("DEP_OK", "info", "图像/定位依赖可用（PIL、numpy）")

    # runs dir
    runs_dir = _runs_dir(cfg)
    if runs_dir.exists():
        writable = os.access(runs_dir, os.W_OK)
        add(
            "RUNS_DIR",
            "info" if writable else "error",
            f"runs 目录{'可写' if writable else '不可写'}：{runs_dir}",
            hint="" if writable else f"检查目录权限：chmod u+w {runs_dir}",
            path=str(runs_dir),
        )
    else:
        parent = runs_dir.parent if runs_dir.parent.exists() else None
        writable = os.access(parent, os.W_OK) if parent else False
        add(
            "RUNS_DIR_MISSING",
            "warn" if writable or parent is None else "error",
            f"runs 目录不存在：{runs_dir}",
            hint="首次运行会自动创建；也可手动 `mkdir -p`" if writable else "父目录不可写，请换 --runs-dir",
            path=str(runs_dir),
        )

    # routines lint
    routines_dir = _routines_dir(cfg)
    if routines_dir.is_dir():
        from .routines.lint import lint_script
        from .routines.store import RoutineStore

        scan = RoutineStore(routines_dir).scan()
        lint_errors = 0
        for script in scan.scripts:
            report = lint_script(script)
            lint_errors += len(report.errors)
        if scan.errors or lint_errors:
            first = (scan.errors[0] if scan.errors else {}).get("message") or f"{lint_errors} 条 lint 错误"
            add(
                "ROUTINES_LINT",
                "error",
                f"流程脚本存在问题：{len(scan.errors)} 个无法读取，{lint_errors} 条 lint 错误（{first}）",
                hint="运行 `skydive-agent routine lint --all` 查看逐条位置与修复建议",
                path=str(routines_dir),
            )
        else:
            add("ROUTINES_OK", "info", f"流程脚本通过 lint：{len(scan.scripts)} 个", path=str(routines_dir))
    else:
        add("ROUTINES_MISSING", "warn", f"routines 目录不存在：{routines_dir}", hint="用 `routine draft` / `routine compile` 生成流程脚本", path=str(routines_dir))

    # permissions
    try:
        info = _permission_check(cfg)
        platform = str(info.get("platform") or sys.platform)
        if platform == "darwin" and "screen_recording" in info:
            if not info.get("screen_recording"):
                add("PERM_SCREEN", "error", "缺少 macOS 屏幕录制权限", hint="系统设置 → 隐私与安全性 → 屏幕录制，勾选当前终端/Python 后重启")
            if not info.get("accessibility"):
                add("PERM_AX", "error", "缺少 macOS 辅助功能权限", hint="系统设置 → 隐私与安全性 → 辅助功能，勾选当前终端/Python 后重启")
            if info.get("screen_recording") and info.get("accessibility"):
                add("PERM_OK", "info", "macOS 屏幕录制与辅助功能权限正常")
        else:
            add("PERM_OK", "info", f"权限检查：{platform}（{info.get('status') or 'ok'}）")
    except Exception as exc:
        add("PERM_CHECK_FAILED", "warn", f"权限检查不可用：{exc}", hint="在目标桌面会话中运行 doctor；CI/无头环境可忽略")

    # experience store
    try:
        from .context.experience_maintenance import experience_doctor, resolve_experience_store_path

        exp_path = resolve_experience_store_path(cfg)
        exp_result = experience_doctor(exp_path, config=cfg.experience)
        for check in exp_result.get("checks") or []:
            sev = str(check.get("severity") or "ok")
            if sev == "ok":
                continue
            add(
                f"EXPERIENCE_{str(check.get('id') or 'check').upper()}",
                "error" if sev == "error" else "warn",
                f"经验库：{check.get('message', '')}",
                hint=str(check.get("hint") or ""),
                path=str(exp_path),
            )
    except Exception as exc:
        add("EXPERIENCE_CHECK_FAILED", "warn", f"经验库自检失败：{exc}", hint="检查 runs/<memory_id>/experiences/experiences.json 权限与格式")

    # secret references
    refs = _secret_refs(cfg)
    items = _load_secrets(cfg)
    unresolved = []
    for item in refs:
        ok, _source = _resolve_secret_ref(item["ref"], items)
        if not ok:
            unresolved.append(item)
    if unresolved:
        names = ", ".join(sorted({u["ref"] for u in unresolved}))
        add(
            "SECRET_UNRESOLVED",
            "warn",
            f"{len(unresolved)} 处 secret_ref 无法解析：{names}",
            hint="用 `skydive-agent secrets set <name> --stdin` 或设置对应 env: 环境变量；`secrets check` 查看明细",
        )
    elif refs:
        add("SECRET_OK", "info", f"密钥引用可解析：{len(refs)} 处")

    # daemon
    health = _healthz(cfg, args)
    if health:
        add("DAEMON_OK", "info", f"daemon 运行中（pid={health.get('pid')}，{cfg.daemon.host}:{cfg.daemon.port}）")
    else:
        add(
            "DAEMON_NOT_RUNNING",
            "warn",
            "daemon 未运行（后台作业与调度不可用）",
            hint="启动：`skydive-agent daemon start`；不需要后台任务可忽略",
        )

    # daemon state db
    db_path = runs_dir / "daemon" / "state.db"
    if db_path.is_file():
        try:
            conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=2)
            try:
                row = conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
                version = int(row[0]) if row else 0
            finally:
                conn.close()
            from .daemon.store import SCHEMA_VERSION

            if version > SCHEMA_VERSION:
                add("STATE_DB_VERSION", "error", f"状态库 schema_version={version} 高于当前支持的 {SCHEMA_VERSION}", hint="升级 skydive-agent 后再启动 daemon", path=str(db_path))
            elif version < SCHEMA_VERSION:
                add("STATE_DB_MIGRATE", "warn", f"状态库 schema_version={version} 需要迁移到 {SCHEMA_VERSION}", hint="运行 `skydive-agent migrate --dry-run` 查看计划，再 `migrate --apply --yes`", path=str(db_path))
            else:
                add("STATE_DB_OK", "info", f"daemon 状态库 schema v{version} 正常", path=str(db_path))
        except Exception as exc:
            add("STATE_DB_CORRUPT", "error", f"daemon 状态库无法读取：{exc}", hint="用 `skydive-agent restore --from <备份>` 恢复，或运行 `migrate` 检查", path=str(db_path))

    # disk
    probe = runs_dir if runs_dir.exists() else runs_dir.parent
    try:
        usage = shutil.disk_usage(probe if probe.exists() else Path.cwd())
        free_mb = usage.free / (1024 * 1024)
        if free_mb < float(cfg.daemon.min_free_mb):
            add("DISK_LOW", "warn", f"磁盘剩余空间偏低：{free_mb:.0f} MB < {cfg.daemon.min_free_mb} MB", hint="清理 runs/ 缓存或扩容磁盘")
    except Exception:
        pass

    counts = {"error": 0, "warn": 0, "info": 0}
    for finding in findings:
        counts[finding["severity"]] = counts.get(finding["severity"], 0) + 1
    ok = counts["error"] == 0
    return {"ok": ok, "findings": findings, "counts": counts, "checked_at": _now_str(), "runs_dir": str(runs_dir), "routines_dir": str(routines_dir)}, (0 if ok else 1)


def _cmd_doctor(args: argparse.Namespace, color_enabled: bool) -> tuple[dict[str, Any], str, int]:
    pal = _Palette(color_enabled)
    data, code = _doctor_result(args)
    counts = data["counts"]
    lines = [pal.bold(f"体检结果 · {data['checked_at']} · 错误 {counts['error']} / 警告 {counts['warn']} / 信息 {counts['info']}")]
    order = {"error": 0, "warn": 1, "info": 2}
    labels = {"error": pal.red("ERROR"), "warn": pal.yellow("WARN "), "info": pal.cyan("INFO ")}
    for finding in sorted(data["findings"], key=lambda f: order.get(f["severity"], 3)):
        lines.append(f"  {labels.get(finding['severity'], finding['severity'])} {finding['code']} · {finding['message']}")
        if finding.get("hint"):
            lines.append(pal.dim(f"        怎么改：{finding['hint']}"))
        if finding.get("path"):
            lines.append(pal.dim(f"        位置：{finding['path']}"))
    lines.append(pal.green("全部关键检查通过") if code == 0 else pal.red("存在 ERROR，请按上面的修复命令处理"))
    return data, "\n".join(lines), code


# ---------------------------------------------------------------------------
# status
# ---------------------------------------------------------------------------


def _cmd_status(args: argparse.Namespace, cfg: AppConfig, color_enabled: bool) -> tuple[dict[str, Any], str]:
    from .routines.divergence import list_records
    from .routines.store import RoutineStore

    pal = _Palette(color_enabled)
    runs_dir = _runs_dir(cfg)
    health = _healthz(cfg, args)
    daemon_data: dict[str, Any]
    if health:
        try:
            status_payload = _api_data(cfg, args, "GET", "/v1/daemon/status")
            daemon_data = {"available": True, "health": health, "status": status_payload}
        except Exception as exc:
            daemon_data = {"available": True, "health": health, "error": str(exc)}
    else:
        daemon_data = {"available": False, "hint": "启动：`skydive-agent daemon start`"}

    serve_data: dict[str, Any] = {"available": False}
    try:
        host = cfg.server.host if cfg.server.host not in ("0.0.0.0", "::") else "127.0.0.1"
        with urllib.request.urlopen(f"http://{host}:{int(cfg.server.port)}/health", timeout=0.5) as resp:  # noqa: S310
            if int(getattr(resp, "status", 200)) == 200:
                payload = json.loads(resp.read().decode("utf-8") or "{}")
                serve_data = {"available": True, "health": payload}
    except Exception:
        serve_data = {"available": False, "hint": f"启动：`skydive-agent serve --port {cfg.server.port}`"}

    routines_summary = {"total": 0, "by_status": {}, "errors": 0}
    try:
        scan = RoutineStore(_routines_dir(cfg)).scan()
        by_status: dict[str, int] = {}
        for script in scan.scripts:
            by_status[script.status] = by_status.get(script.status, 0) + 1
        routines_summary = {"total": len(scan.scripts), "by_status": by_status, "errors": len(scan.errors)}
    except Exception:
        pass

    exp_summary = {"total": 0, "by_status": {}}
    try:
        from .context.experience_maintenance import resolve_experience_store_path

        exp_path = resolve_experience_store_path(cfg)
        if exp_path.is_file():
            raw = json.loads(exp_path.read_text(encoding="utf-8"))
            items = raw.get("items") if isinstance(raw, dict) else raw
            items = items if isinstance(items, list) else []
            by_status = {}
            for item in items:
                if isinstance(item, Mapping):
                    st = str(item.get("status") or "active")
                    by_status[st] = by_status.get(st, 0) + 1
            exp_summary = {"total": len(items), "by_status": by_status, "path": str(exp_path)}
    except Exception:
        pass

    session_dir = _session_dir(cfg)
    try:
        records = list_records(session_dir)
    except Exception:
        records = []
    recent = []
    for record in records[:5]:
        failure = record.get("failure") or {}
        routine = record.get("routine") or {}
        resolution = record.get("resolution") or {}
        recent.append(
            {
                "divergence_id": record.get("divergence_id"),
                "ts_str": record.get("ts_str"),
                "routine_id": routine.get("id"),
                "code": failure.get("code"),
                "path": resolution.get("path"),
                "recovered": resolution.get("recovered"),
            }
        )
    disk_mb = 0.0
    if runs_dir.exists():
        try:
            disk_mb = sum(p.stat().st_size for p in runs_dir.rglob("*") if p.is_file()) / (1024 * 1024)
        except OSError:
            pass
    db_path = runs_dir / "daemon" / "state.db"
    schema_version = None
    if db_path.is_file():
        try:
            conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=2)
            try:
                row = conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
                schema_version = int(row[0]) if row else None
            finally:
                conn.close()
        except Exception:
            schema_version = None
    data = {
        "version": _cli_version(),
        "config": {
            "config_path": str(Path(getattr(args, "config", None) or DEFAULT_CONFIG).expanduser()),
            "runs_dir": str(runs_dir),
            "routines_dir": str(_routines_dir(cfg)),
            "daemon": f"{cfg.daemon.host}:{cfg.daemon.port}",
        },
        "daemon": daemon_data,
        "serve": serve_data,
        "routines": routines_summary,
        "experiences": exp_summary,
        "divergences": {"total": len(records), "recent": recent, "session_dir": str(session_dir)},
        "disk_mb": round(disk_mb, 2),
        "schema": {"daemon_state_version": schema_version},
    }
    lines = [
        pal.bold(f"MiniSkydive 状态总览（v{data['version']}）"),
        f"  配置：{data['config']['config_path']}",
        f"  目录：runs={runs_dir} · routines={_routines_dir(cfg)} · 磁盘 {data['disk_mb']} MB",
        f"  daemon：{'运行中 pid=' + str(health.get('pid')) if health else '未运行（`skydive-agent daemon start`）'}",
        f"  serve：{'运行中' if serve_data.get('available') else '未运行（`skydive-agent serve`）'}",
        f"  流程：共 {routines_summary['total']} 个 {routines_summary['by_status']}",
        f"  经验：共 {exp_summary['total']} 张 {exp_summary.get('by_status', {})}",
        f"  分叉：共 {len(records)} 条（最近 {len(recent)} 条见 --json）",
    ]
    if recent:
        lines.append(pal.dim("  最近失败："))
        for item in recent:
            lines.append(pal.dim(f"    - {item['ts_str']} · {item['routine_id']} · {item['code']} · {item['path']}"))
    return data, "\n".join(lines)


# ---------------------------------------------------------------------------
# schema
# ---------------------------------------------------------------------------


def _cmd_schema(args: argparse.Namespace, cfg: AppConfig, color_enabled: bool) -> tuple[dict[str, Any], str]:
    from .daemon.store import SCHEMA_VERSION
    from .routines.divergence import DIVERGENCE_SCHEMA
    from .routines.inject import INJECTION_SCHEMA
    from .routines.regression import CASE_SCHEMA, RESULT_SCHEMA
    from .routines.revision import PROPOSAL_SCHEMA
    from .routines.schema import SCRIPT_SCHEMA

    pal = _Palette(color_enabled)
    schemas = [
        {"name": "routine.script", "schema": SCRIPT_SCHEMA, "version": 1},
        {"name": "routine.regression.case", "schema": CASE_SCHEMA, "version": 1},
        {"name": "routine.regression.result", "schema": RESULT_SCHEMA, "version": 1},
        {"name": "routine.divergence", "schema": DIVERGENCE_SCHEMA, "version": 1},
        {"name": "routine.revision", "schema": PROPOSAL_SCHEMA, "version": 1},
        {"name": "routine.injection", "schema": INJECTION_SCHEMA, "version": 1},
        {"name": "routine.experience.export", "schema": "routine.experience.export/v1", "version": 1},
        {"name": "skydive.cli", "schema": "skydive.cli/v1", "version": 1},
        {"name": "skydive.api", "schema": "skydive.api/v1", "version": 1},
    ]
    db_path = _runs_dir(cfg) / "daemon" / "state.db"
    db_info: dict[str, Any] = {"path": str(db_path), "exists": db_path.is_file(), "schema_version": None, "supported": SCHEMA_VERSION}
    if db_path.is_file():
        try:
            conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=2)
            try:
                row = conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
                db_info["schema_version"] = int(row[0]) if row else None
            finally:
                conn.close()
        except Exception as exc:
            db_info["error"] = str(exc)
    data = {"package_version": _cli_version(), "schemas": schemas, "daemon_state": db_info}
    lines = [pal.bold(f"数据 schema 版本（skydive-agent v{_cli_version()}）")]
    rows = [[s["name"], s["schema"], f"v{s['version']}"] for s in schemas]
    from .cli_routine import _table

    lines.extend(_table(["数据", "schema", "版本"], rows, pal))
    lines.append(f"  daemon 状态库：{db_info['path']} · " + ("不存在（首次启动 daemon 创建）" if not db_info["exists"] else f"schema v{db_info['schema_version']}（支持 v{SCHEMA_VERSION}）"))
    return data, "\n".join(lines)


# ---------------------------------------------------------------------------
# backup / restore
# ---------------------------------------------------------------------------


def _redacted_config_text(path: Path) -> str | None:
    if not path.is_file():
        return None
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return None
    out_lines = []
    pattern = re.compile(r"^(\s*)([A-Za-z0-9_.-]*(?:token|secret|password|passwd|api_key|apikey)[A-Za-z0-9_.-]*)(\s*=\s*)(.+)$", re.IGNORECASE)
    for line in text.splitlines():
        match = pattern.match(line)
        if match:
            out_lines.append(f"{match.group(1)}{match.group(2)}{match.group(3)}\"***\"")
        else:
            out_lines.append(line)
    return "\n".join(out_lines) + "\n"


def _collect_backup_members(cfg: AppConfig, includes: Sequence[str], config_path: Path | None = None) -> dict[str, bytes]:
    members: dict[str, bytes] = {}
    inc = set(includes)
    do_all = "all" in inc
    if do_all or "state" in inc:
        routines_dir = _routines_dir(cfg)
        if routines_dir.is_dir():
            for path in sorted(routines_dir.rglob("*")):
                if not path.is_file():
                    continue
                rel = path.relative_to(routines_dir)
                if rel.parts and rel.parts[0] == ".state":
                    continue
                try:
                    members[f"routines/{rel.as_posix()}"] = path.read_bytes()
                except OSError:
                    continue
        runs_dir = _runs_dir(cfg)
        session_dir = _session_dir(cfg)
        candidates: list[tuple[Path, str]] = []
        exp_file = session_dir / "experiences" / "experiences.json"
        if exp_file.is_file():
            candidates.append((exp_file, f"runs/{session_dir.name}/experiences/experiences.json"))
        exp_audit = session_dir / "experiences" / "experience_events.jsonl"
        if exp_audit.is_file():
            candidates.append((exp_audit, f"runs/{session_dir.name}/experiences/experience_events.jsonl"))
        div_dir = session_dir / "divergences"
        if div_dir.is_dir():
            for path in sorted(div_dir.glob("div_*.json")):
                candidates.append((path, f"runs/{session_dir.name}/divergences/{path.name}"))
        db_path = runs_dir / "daemon" / "state.db"
        if db_path.is_file():
            try:
                tmp = runs_dir / "daemon" / f".backup-{os.getpid()}.db"
                src = sqlite3.connect(str(db_path))
                dest = sqlite3.connect(str(tmp))
                try:
                    src.backup(dest)
                finally:
                    dest.close()
                    src.close()
                candidates.append((tmp, "runs/daemon/state.db"))
            except Exception:
                candidates.append((db_path, "runs/daemon/state.db"))
        for src, arc in candidates:
            try:
                members[arc] = src.read_bytes()
            except OSError:
                continue
        tmp_db = runs_dir / "daemon" / f".backup-{os.getpid()}.db"
        if tmp_db.exists():
            try:
                tmp_db.unlink()
            except OSError:
                pass
    if do_all or "audit" in inc:
        ops = _ops_audit_path(cfg)
        if ops.is_file():
            members["runs/audit/ops.jsonl"] = ops.read_bytes()
        daemon_jsonl = _runs_dir(cfg) / "daemon" / "daemon.jsonl"
        if daemon_jsonl.is_file():
            members["runs/daemon/daemon.jsonl"] = daemon_jsonl.read_bytes()
    if do_all or "config" in inc:
        cfg_path = config_path or Path(DEFAULT_CONFIG).expanduser()
        text = _redacted_config_text(cfg_path)
        if text is not None:
            members["config.toml"] = text.encode("utf-8")
    return members


def _build_backup_archive(cfg: AppConfig, out: Path, members: dict[str, bytes]) -> dict[str, Any]:
    manifest = {
        "schema": BACKUP_SCHEMA,
        "created_at": _now_str(),
        "version": _cli_version(),
        "files": [{"path": name, "sha256": _sha256_bytes(data), "size": len(data)} for name, data in sorted(members.items())],
    }
    manifest_bytes = json.dumps(manifest, ensure_ascii=False, indent=2).encode("utf-8")
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_name(f".{out.name}.{os.getpid()}.tmp")
    try:
        with tarfile.open(tmp, "w:gz") as tar:
            info = tarfile.TarInfo("manifest.json")
            info.size = len(manifest_bytes)
            info.mtime = int(time.time())
            tar.addfile(info, io.BytesIO(manifest_bytes))
            for name, data in sorted(members.items()):
                info = tarfile.TarInfo(name)
                info.size = len(data)
                info.mtime = int(time.time())
                tar.addfile(info, io.BytesIO(data))
        os.replace(tmp, out)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass
    archive_sha = _sha256_file(out)
    return {"manifest": manifest, "archive_sha256": archive_sha, "size_bytes": out.stat().st_size, "file_count": len(members) + 1}


def _cmd_backup(args: argparse.Namespace, cfg: AppConfig, color_enabled: bool) -> tuple[dict[str, Any], str]:
    pal = _Palette(color_enabled)
    includes = [args.include] if getattr(args, "include", None) else ["all"]
    out = Path(str(args.out)).expanduser()
    config_path = Path(getattr(args, "config", None) or DEFAULT_CONFIG).expanduser()
    members = _collect_backup_members(cfg, includes, config_path=config_path)
    if args.dry_run:
        manifest_files = [{"path": n, "size": len(d)} for n, d in sorted(members.items())]
        data = {"dry_run": True, "out": str(out), "includes": includes, "file_count": len(members) + 1, "files": manifest_files, "total_bytes": sum(len(d) for d in members.values())}
        lines = [pal.yellow(pal.bold(f"备份预演（未写入）：将包含 {len(members)} 个文件（{data['total_bytes']} 字节）")), pal.dim(f"  目标：{out}")]
        for item in manifest_files[:20]:
            lines.append(pal.dim(f"    - {item['path']} ({item['size']} B)"))
        if len(manifest_files) > 20:
            lines.append(pal.dim(f"    … 其余 {len(manifest_files) - 20} 个见 --json"))
        return data, "\n".join(lines)
    started = time.perf_counter()
    built = _build_backup_archive(cfg, out, members)
    elapsed = (time.perf_counter() - started) * 1000.0
    append_ops_audit(cfg, "backup", str(out), dry_run=False, result="ok", exit_code=0, duration_ms=elapsed)
    data = {"dry_run": False, "out": str(out), "includes": includes, "file_count": built["file_count"], "size_bytes": built["size_bytes"], "sha256": built["archive_sha256"], "manifest": built["manifest"]}
    lines = [
        pal.green(f"✓ 备份完成：{out}（{built['size_bytes']} 字节，{built['file_count']} 个文件）"),
        pal.dim(f"  归档 sha256：{built['archive_sha256'][:16]}… · 包含：{', '.join(includes)}"),
        pal.dim("  提示：备份不含明文密钥与 daemon token；恢复：`skydive-agent restore --from <file> --dry-run`"),
    ]
    return data, "\n".join(lines)


def _read_backup_archive(path: Path) -> tuple[dict[str, Any], dict[str, bytes], list[str]]:
    if not path.is_file():
        raise RoutineCliError("NOT_FOUND", f"备份文件不存在：{path}", path=str(path), field="from", hint="确认 --from 路径")
    try:
        tar = tarfile.open(path, "r:gz")
    except Exception as exc:
        raise RoutineCliError("VALIDATION_ERROR", f"备份包无法打开：{exc}", path=str(path), field="from", hint="确认是 `skydive-agent backup` 生成的 tar.gz") from exc
    members: dict[str, bytes] = {}
    with tar:
        for info in tar.getmembers():
            name = info.name
            if not info.isfile():
                continue
            if name.startswith("/") or ".." in Path(name).parts:
                raise RoutineCliError("VALIDATION_ERROR", f"备份包含非法路径：{name}", path=str(path), field="from", hint="拒绝恢复可疑备份包")
            fh = tar.extractfile(info)
            if fh is None:
                continue
            members[name] = fh.read()
    manifest_raw = members.pop("manifest.json", None)
    if manifest_raw is None:
        raise RoutineCliError("VALIDATION_ERROR", "备份包缺少 manifest.json", path=str(path), field="from", hint="重新生成备份")
    try:
        manifest = json.loads(manifest_raw.decode("utf-8"))
    except ValueError as exc:
        raise RoutineCliError("VALIDATION_ERROR", f"manifest.json 无法解析：{exc}", path=str(path), field="manifest", hint="备份包损坏") from exc
    if not isinstance(manifest, dict) or manifest.get("schema") != BACKUP_SCHEMA:
        raise RoutineCliError("VALIDATION_ERROR", f"备份 schema 必须为 {BACKUP_SCHEMA!r}", path=str(path), field="manifest", hint="使用 `skydive-agent backup` 生成的备份")
    problems: list[str] = []
    listed: dict[str, dict[str, Any]] = {}
    for item in manifest.get("files") or []:
        if not isinstance(item, dict) or not item.get("path"):
            problems.append("manifest.files 条目格式错误")
            continue
        listed[str(item["path"])] = item
    for name, item in listed.items():
        data = members.get(name)
        if data is None:
            problems.append(f"缺少文件：{name}")
            continue
        if _sha256_bytes(data) != str(item.get("sha256") or ""):
            problems.append(f"校验和不符：{name}")
    extra = [name for name in members if name not in listed]
    if extra:
        problems.append(f"备份包含 manifest 未列出的文件：{', '.join(extra[:3])}")
    return manifest, members, problems


def _cmd_restore(args: argparse.Namespace, cfg: AppConfig, color_enabled: bool) -> tuple[dict[str, Any], str]:
    pal = _Palette(color_enabled)
    src = Path(str(args.from_file)).expanduser()
    manifest, members, problems = _read_backup_archive(src)
    if problems:
        raise RoutineCliError(
            "EXECUTION_FAILED",
            "备份校验失败，拒绝恢复：" + "；".join(problems[:3]),
            path=str(src),
            field="manifest",
            hint="备份包已损坏或被篡改；数据未做任何修改，请换一个备份",
        )
    routines_dir = _routines_dir(cfg)
    runs_dir = _runs_dir(cfg)
    config_target = Path(getattr(args, "config", None) or DEFAULT_CONFIG).expanduser()
    plan: list[dict[str, Any]] = []
    for name in sorted(members):
        if name.startswith("routines/"):
            target = routines_dir / name[len("routines/"):]
            action = "write"
        elif name.startswith("runs/"):
            target = runs_dir / name[len("runs/"):]
            action = "write"
        elif name == "config.toml":
            target = config_target
            action = "write" if not target.exists() else "skip_existing"
        else:
            target = runs_dir / name
            action = "write"
        plan.append({"path": name, "target": str(target), "action": action, "size": len(members[name])})
    data: dict[str, Any] = {
        "from": str(src),
        "dry_run": True,
        "checksum_ok": True,
        "manifest": manifest,
        "files": plan,
        "file_count": len(plan),
        "pre_restore_backup": None,
        "restored": [],
    }
    if not args.yes:
        lines = [
            pal.yellow(pal.bold(f"恢复预演（未修改任何文件）：{src}")),
            f"  备份时间：{manifest.get('created_at')} · 文件数：{len(plan)} · 校验和：全部通过",
        ]
        for item in plan[:20]:
            lines.append(pal.dim(f"    [{item['action']}] {item['path']} → {item['target']}"))
        if len(plan) > 20:
            lines.append(pal.dim(f"    … 其余 {len(plan) - 20} 个见 --json"))
        lines.append(pal.dim("  确认后执行：加 `--yes`（恢复前会自动备份当前数据到 runs/backup/pre-restore-*.tar.gz）"))
        return data, "\n".join(lines)
    if _healthz(cfg, args):
        raise RoutineCliError(
            "CONFLICT",
            "daemon 正在运行，恢复数据可能覆盖运行中的状态库",
            field="daemon",
            hint="先 `skydive-agent daemon stop`，再执行 restore --yes",
        )
    started = time.perf_counter()
    pre_backup_path: str | None = None
    if runs_dir.exists() or routines_dir.exists():
        backup_dir = runs_dir / "backup"
        backup_dir.mkdir(parents=True, exist_ok=True)
        pre_backup_path = str(backup_dir / f"pre-restore-{time.strftime('%Y%m%dT%H%M%S')}.tar.gz")
        pre_members = _collect_backup_members(cfg, ["all"], config_path=config_target)
        _build_backup_archive(cfg, Path(pre_backup_path), pre_members)
    restored: list[str] = []
    for item in plan:
        if item["action"] != "write":
            continue
        target = Path(item["target"])
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_name(f".{target.name}.{os.getpid()}.tmp")
        tmp.write_bytes(members[item["path"]])
        os.replace(tmp, target)
        restored.append(item["path"])
    elapsed = (time.perf_counter() - started) * 1000.0
    append_ops_audit(cfg, "restore", str(src), dry_run=False, result="ok", exit_code=0, duration_ms=elapsed)
    data.update({"dry_run": False, "pre_restore_backup": pre_backup_path, "restored": restored})
    lines = [
        pal.green(f"✓ 已恢复 {len(restored)} 个文件（来自 {src}）"),
        pal.dim(f"  恢复前备份：{pre_backup_path or '（无）'}"),
        pal.dim("  建议运行 `skydive-agent doctor` 确认环境状态"),
    ]
    return data, "\n".join(lines)


# ---------------------------------------------------------------------------
# migrate
# ---------------------------------------------------------------------------


def _cmd_migrate(args: argparse.Namespace, cfg: AppConfig, color_enabled: bool) -> tuple[dict[str, Any], str, int]:
    from .daemon.store import SCHEMA_VERSION, StateDB

    pal = _Palette(color_enabled)
    db_path = _runs_dir(cfg) / "daemon" / "state.db"
    target = int(args.to) if getattr(args, "to", None) is not None else SCHEMA_VERSION
    if target < 1:
        raise RoutineCliError("VALIDATION_ERROR", "--to 必须是 ≥ 1 的整数", field="to", hint=f"当前支持到 v{SCHEMA_VERSION}")
    current = 0
    exists = db_path.is_file()
    if exists:
        try:
            conn = sqlite3.connect(str(db_path), timeout=5)
            try:
                row = conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
                current = int(row[0]) if row else 0
            except sqlite3.DatabaseError:
                current = 0
            finally:
                conn.close()
        except Exception:
            current = 0
    if target > SCHEMA_VERSION:
        raise RoutineCliError(
            "VALIDATION_ERROR",
            f"目标 schema 版本 v{target} 高于当前程序支持的 v{SCHEMA_VERSION}",
            field="to",
            hint="升级 skydive-agent 后再迁移；不要降级/越级迁移",
        )
    steps: list[str] = []
    if not exists:
        steps.append(f"创建状态库 {db_path}（schema v{SCHEMA_VERSION}）")
    elif current < target:
        steps.append(f"备份状态库到 {db_path.name}.bak")
        steps.append(f"按序迁移 schema v{current} → v{target}")
    elif current > target:
        raise RoutineCliError(
            "VALIDATION_ERROR",
            f"当前状态库 schema v{current} 高于目标 v{target}，不支持降级",
            field="to",
            hint=f"目标留空使用当前支持的 v{SCHEMA_VERSION}",
        )
    dry_run = not bool(getattr(args, "apply", False))
    if getattr(args, "dry_run", False) and getattr(args, "apply", False):
        raise RoutineCliError("USAGE_ERROR", "--dry-run 与 --apply 互斥", field="apply", hint="默认就是预演；确认后加 `--apply --yes`")
    data: dict[str, Any] = {
        "db_path": str(db_path),
        "exists": exists,
        "current_version": current if exists else None,
        "target_version": target,
        "steps": steps,
        "dry_run": dry_run,
        "applied": False,
        "backup_path": None,
    }
    if dry_run:
        lines = [pal.bold(f"迁移预演（未修改任何文件）· {db_path}")]
        if not steps:
            lines.append(pal.green("  已是最新 schema，无需迁移"))
        for step in steps:
            lines.append(f"  - {step}")
        lines.append(pal.dim("  执行：加 `--apply --yes`（迁移前自动备份，失败自动回滚）"))
        return data, "\n".join(lines), 0
    if not getattr(args, "yes", False):
        raise RoutineCliError(
            "NEEDS_CONFIRM",
            "执行迁移需要 --yes 确认",
            field="yes",
            hint="先 `skydive-agent migrate --dry-run` 查看计划，再加 `--apply --yes`",
        )
    started = time.perf_counter()
    if exists and current == target:
        lines = [pal.dim(f"状态库已是 v{target}，无需迁移")]
        return data, "\n".join(lines), 0
    db = StateDB(db_path).open()
    try:
        version = db.schema_version
    finally:
        db.close()
    backup_path = str(db_path.with_name(db_path.name + ".bak")) if db_path.with_name(db_path.name + ".bak").is_file() else None
    elapsed = (time.perf_counter() - started) * 1000.0
    append_ops_audit(cfg, "migrate", str(db_path), dry_run=False, result="ok", exit_code=0, duration_ms=elapsed)
    data.update({"applied": True, "dry_run": False, "current_version": version, "backup_path": backup_path})
    lines = [
        pal.green(f"✓ 迁移完成：状态库 schema v{version}"),
        pal.dim(f"  备份：{backup_path or '（新建数据库，无旧备份）'}"),
    ]
    return data, "\n".join(lines), 0


# ---------------------------------------------------------------------------
# audit
# ---------------------------------------------------------------------------


def _cmd_audit(args: argparse.Namespace, cfg: AppConfig, color_enabled: bool) -> tuple[dict[str, Any], str, int]:
    from .cli_routine import _table

    pal = _Palette(color_enabled)
    sub = getattr(args, "audit_cmd", "")
    if sub == "query":
        entries = _read_ops_audit(cfg)
        kind = str(getattr(args, "kind", None) or "").strip()
        actor = str(getattr(args, "actor", None) or "").strip()
        since = _parse_time_bound(getattr(args, "since", None))
        until = _parse_time_bound(getattr(args, "until", None))
        filtered: list[dict[str, Any]] = []
        for entry in entries:
            if kind and not (str(entry.get("command") or "") == kind or str(entry.get("command") or "").startswith(kind)):
                continue
            if actor and actor not in str(entry.get("actor") or ""):
                continue
            ts = str(entry.get("ts") or "")
            if since is not None or until is not None:
                try:
                    epoch = time.mktime(time.strptime(ts, "%Y-%m-%d %H:%M:%S"))
                except ValueError:
                    epoch = 0.0
                if since is not None and epoch < since:
                    continue
                if until is not None and epoch > until:
                    continue
            filtered.append(entry)
        limit = int(getattr(args, "limit", None) or 50)
        offset = int(getattr(args, "offset", None) or 0)
        if limit < 1 or limit > 1000 or offset < 0:
            raise RoutineCliError("USAGE_ERROR", "limit 允许 1-1000，offset ≥ 0", field="limit", hint="例如 --limit 50 --offset 0")
        page = filtered[offset : offset + limit]
        data = {
            "items": page,
            "total": len(filtered),
            "limit": limit,
            "offset": offset,
            "next_cursor": str(offset + limit) if offset + limit < len(filtered) else None,
            "source": str(_ops_audit_path(cfg)),
        }
        lines = [pal.bold(f"审计记录（共 {len(filtered)} 条，显示 {len(page)} 条）· {_ops_audit_path(cfg)}")]
        if not page:
            lines.append(pal.dim("  （暂无记录；写命令会自动追加到 runs/audit/ops.jsonl）"))
        else:
            rows = [[e.get("ts", ""), e.get("actor", ""), e.get("command", ""), e.get("target", ""), "dry" if e.get("dry_run") else "real", e.get("result", ""), e.get("exit_code", "")] for e in page]
            lines.extend(_table(["时间", "操作者", "命令", "对象", "模式", "结果", "退出码"], rows, pal))
        return data, "\n".join(lines), 0
    if sub == "export":
        entries = _read_ops_audit(cfg)
        since = _parse_time_bound(getattr(args, "since", None))
        until = _parse_time_bound(getattr(args, "until", None))
        filtered = []
        for entry in entries:
            try:
                epoch = time.mktime(time.strptime(str(entry.get("ts") or ""), "%Y-%m-%d %H:%M:%S"))
            except ValueError:
                epoch = 0.0
            if since is not None and epoch < since:
                continue
            if until is not None and epoch > until:
                continue
            filtered.append(entry)
        fmt = str(getattr(args, "format", None) or "jsonl").lower()
        out = Path(str(args.out)).expanduser()
        out.parent.mkdir(parents=True, exist_ok=True)
        if fmt == "jsonl":
            content = "".join(json.dumps(e, ensure_ascii=False) + "\n" for e in filtered)
        elif fmt == "csv":
            buffer = io.StringIO()
            cols = ["ts", "trace_id", "actor", "command", "target", "dry_run", "result", "exit_code", "duration_ms", "prev_hash", "hash"]
            writer = csv.writer(buffer)
            writer.writerow(cols)
            for entry in filtered:
                writer.writerow([entry.get(c, "") for c in cols])
            content = buffer.getvalue()
        else:
            raise RoutineCliError("USAGE_ERROR", f"不支持的导出格式：{fmt}", field="format", hint="允许：jsonl | csv")
        out.write_text(content, encoding="utf-8", newline="")
        data = {"out": str(out), "format": fmt, "count": len(filtered), "since": getattr(args, "since", None), "until": getattr(args, "until", None)}
        return data, pal.green(f"✓ 已导出 {len(filtered)} 条审计记录（{fmt}）→ {out}"), 0
    if sub == "verify":
        findings: list[dict[str, Any]] = []
        checked: list[str] = []
        warnings: list[str] = []
        ops_path = _ops_audit_path(cfg)
        if ops_path.is_file():
            checked.append(str(ops_path))
            lines = ops_path.read_text(encoding="utf-8").splitlines()
            prev_ts: float | None = None
            prev_hash: str | None = None
            chained_seen = False
            for lineno, line in enumerate(lines, 1):
                if not line.strip():
                    continue
                try:
                    entry = json.loads(line)
                except ValueError as exc:
                    findings.append({"path": str(ops_path), "line": lineno, "code": "AUDIT_BAD_JSON", "message": f"第 {lineno} 行不是合法 JSON：{exc}", "hint": "恢复该行或从备份还原 ops.jsonl"})
                    continue
                if not isinstance(entry, dict):
                    findings.append({"path": str(ops_path), "line": lineno, "code": "AUDIT_BAD_ENTRY", "message": f"第 {lineno} 行不是对象", "hint": "每行应为 JSON 对象"})
                    continue
                try:
                    ts_epoch = time.mktime(time.strptime(str(entry.get("ts") or ""), "%Y-%m-%d %H:%M:%S"))
                except ValueError:
                    ts_epoch = 0.0
                if prev_ts is not None and ts_epoch < prev_ts - 1:
                    findings.append({"path": str(ops_path), "line": lineno, "code": "AUDIT_TIME_REGRESSION", "message": f"第 {lineno} 行时间戳早于上一行", "hint": "审计日志应按时间追加；疑似被重排或篡改"})
                prev_ts = ts_epoch
                if entry.get("hash"):
                    chained_seen = True
                    if prev_hash is not None and str(entry.get("prev_hash") or "") != prev_hash:
                        findings.append({"path": str(ops_path), "line": lineno, "code": "AUDIT_CHAIN_BROKEN", "message": f"第 {lineno} 行 prev_hash 与上一行 hash 不连续", "hint": "审计链断裂，疑似删改记录；从备份恢复"})
                    expected = _entry_hash(entry)
                    if expected != str(entry.get("hash")):
                        findings.append({"path": str(ops_path), "line": lineno, "code": "AUDIT_HASH_MISMATCH", "message": f"第 {lineno} 行 hash 校验失败（内容被改动）", "hint": "审计记录被篡改；从备份恢复 ops.jsonl"})
                    prev_hash = str(entry.get("hash"))
            if not chained_seen:
                warnings.append(f"{ops_path}：无哈希链，仅校验 JSON 可解析与时间单调（局限说明）")
        # routine revisions
        routines_dir = _routines_dir(cfg)
        if routines_dir.is_dir():
            for path in sorted(routines_dir.glob("*.revisions.jsonl")):
                checked.append(str(path))
                prev_ts = None
                for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                    if not line.strip():
                        continue
                    try:
                        entry = json.loads(line)
                    except ValueError as exc:
                        findings.append({"path": str(path), "line": lineno, "code": "AUDIT_BAD_JSON", "message": f"第 {lineno} 行不是合法 JSON：{exc}", "hint": "修复或移除损坏行"})
                        continue
                    if isinstance(entry, dict):
                        try:
                            ts_epoch = time.mktime(time.strptime(str(entry.get("ts") or ""), "%Y-%m-%d %H:%M:%S"))
                        except ValueError:
                            ts_epoch = 0.0
                        if prev_ts is not None and ts_epoch < prev_ts - 1:
                            findings.append({"path": str(path), "line": lineno, "code": "AUDIT_TIME_REGRESSION", "message": f"第 {lineno} 行时间戳早于上一行", "hint": "修订审计应按时间追加"})
                        prev_ts = ts_epoch
        # experience events
        runs_dir = _runs_dir(cfg)
        if runs_dir.is_dir():
            for path in sorted(runs_dir.glob("*/experiences/experience_events.jsonl")):
                checked.append(str(path))
                for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                    if not line.strip():
                        continue
                    try:
                        json.loads(line)
                    except ValueError as exc:
                        findings.append({"path": str(path), "line": lineno, "code": "AUDIT_BAD_JSON", "message": f"第 {lineno} 行不是合法 JSON：{exc}", "hint": "修复或移除损坏行"})
        data = {"ok": not findings, "checked_files": checked, "findings": findings, "warnings": warnings, "checked_at": _now_str()}
        lines = [pal.bold(f"审计校验 · 检查 {len(checked)} 个文件 · 问题 {len(findings)} 个")]
        for warning in warnings:
            lines.append(pal.yellow(f"  WARN {warning}"))
        for finding in findings:
            lines.append(f"  {pal.red('ERROR')} {finding['code']} · {finding['path']}:{finding.get('line')} · {finding['message']}")
            lines.append(pal.dim(f"        怎么改：{finding['hint']}"))
        if not findings:
            lines.append(pal.green("审计日志完整（哈希链/时间单调校验通过）"))
        return data, "\n".join(lines), (0 if not findings else 1)
    raise RoutineCliError("USAGE_ERROR", f"未知的 audit 子命令：{sub}", hint="可用：query | export | verify")


# ---------------------------------------------------------------------------
# secrets
# ---------------------------------------------------------------------------


def _cmd_secrets(args: argparse.Namespace, cfg: AppConfig, color_enabled: bool) -> tuple[dict[str, Any], str, int]:
    from .cli_routine import _table

    pal = _Palette(color_enabled)
    sub = getattr(args, "secrets_cmd", "")
    if sub == "set":
        name = str(args.name or "").strip()
        if not re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", name):
            raise RoutineCliError("VALIDATION_ERROR", f"密钥名不合法：{name!r}", field="name", hint="使用字母/数字/下划线，且以字母或下划线开头，例如 API_KEY")
        value = ""
        source = "stdin"
        if getattr(args, "from_keychain", None):
            ref = str(args.from_keychain)
            if "/" not in ref:
                raise RoutineCliError("USAGE_ERROR", "--from-keychain 需要 service/account", field="from_keychain", hint="例如 --from-keychain miniskydive/bilibili")
            service, account = ref.split("/", 1)
            if sys.platform == "darwin" and shutil.which("security"):
                proc = subprocess.run(["security", "find-generic-password", "-s", service, "-a", account, "-w"], capture_output=True, text=True, check=False)
                if proc.returncode != 0 or not proc.stdout.strip():
                    raise RoutineCliError("NOT_FOUND", f"keychain 中找不到凭据：{ref}", field="from_keychain", hint="先用 `security add-generic-password` 写入该凭据")
                value = proc.stdout.strip()
                source = "keychain"
            else:
                raise RoutineCliError("ENV_UNAVAILABLE", "当前平台不支持 --from-keychain 读取", field="from_keychain", hint="改用 `echo -n <值> | skydive-agent secrets set NAME --stdin`")
        else:
            raw = sys.stdin.read() if not sys.stdin.isatty() else ""
            if getattr(args, "stdin", False):
                raw = raw.splitlines()[0] if raw else ""
            value = raw.strip()
            if not value:
                raise RoutineCliError(
                    "VALIDATION_ERROR",
                    "没有从 stdin 读取到密钥值（值绝不从命令行参数传入）",
                    field="stdin",
                    hint="示例：`echo -n '你的密钥' | skydive-agent secrets set API_KEY --stdin`",
                )
        items = _load_secrets(cfg)
        items[name] = {"value": value, "source": source, "updated_at": _now_str()}
        _save_secrets(cfg, items)
        append_ops_audit(cfg, "secrets.set", name, dry_run=False, result="ok", exit_code=0)
        data = {"name": name, "set": True, "source": source, "store": str(_secrets_path(cfg))}
        return data, pal.green(f"✓ 已设置密钥 {name}（来源 {source}；值不回显、不写日志）"), 0
    if sub == "list":
        items = _load_secrets(cfg)
        rows_data = [{"name": name, "set": True, "source": str(item.get("source") or ""), "updated_at": str(item.get("updated_at") or "")} for name, item in sorted(items.items())]
        data = {"items": rows_data, "total": len(rows_data), "limit": len(rows_data), "offset": 0, "next_cursor": None, "store": str(_secrets_path(cfg))}
        lines = [pal.bold(f"密钥列表（{len(rows_data)} 个；只显示名称，不显示值）")]
        if not rows_data:
            lines.append(pal.dim("  （尚未设置任何密钥；`echo -n <值> | skydive-agent secrets set NAME --stdin`）"))
        else:
            lines.extend(_table(["名称", "来源", "更新时间"], [[r["name"], r["source"], r["updated_at"]] for r in rows_data], pal))
        return data, "\n".join(lines), 0
    if sub == "remove":
        name = str(args.name or "").strip()
        if not getattr(args, "yes", False):
            raise RoutineCliError("NEEDS_CONFIRM", f"删除密钥 {name} 需要 --yes 确认", field="yes", hint=f"确认后执行：`skydive-agent secrets remove {name} --yes`")
        items = _load_secrets(cfg)
        if name not in items:
            raise RoutineCliError("NOT_FOUND", f"密钥不存在：{name}", field="name", hint="用 `skydive-agent secrets list` 查看已有名称")
        del items[name]
        _save_secrets(cfg, items)
        append_ops_audit(cfg, "secrets.remove", name, dry_run=False, result="ok", exit_code=0)
        return {"name": name, "removed": True}, pal.green(f"✓ 已删除密钥 {name}"), 0
    if sub == "check":
        refs = _secret_refs(cfg)
        items = _load_secrets(cfg)
        results = []
        unresolved = 0
        for item in refs:
            ok, source = _resolve_secret_ref(item["ref"], items)
            if not ok:
                unresolved += 1
            results.append({"routine_id": item["routine_id"], "step": item["step"], "ref": item["ref"], "resolved": ok, "source": source})
        data = {"items": results, "total": len(results), "unresolved": unresolved}
        lines = [pal.bold(f"密钥引用检查（{len(results)} 处，未解析 {unresolved} 处）")]
        for item in results:
            mark = pal.green("✓") if item["resolved"] else pal.red("✗")
            lines.append(f"  {mark} {item['routine_id']} step {item['step']} · {item['ref']} · {item['source']}")
        if unresolved:
            lines.append(pal.dim("怎么改：用 `secrets set <name> --stdin` 写入，或设置 `env:<NAME>` 对应环境变量"))
        return data, "\n".join(lines), (0 if unresolved == 0 else 1)
    raise RoutineCliError("USAGE_ERROR", f"未知的 secrets 子命令：{sub}", hint="可用：set | list | remove | check")


# ---------------------------------------------------------------------------
# cache
# ---------------------------------------------------------------------------


def _cache_inventory(cfg: AppConfig) -> dict[str, Any]:
    runs_dir = _runs_dir(cfg)
    frames: list[Path] = []
    tmp_files: list[Path] = []
    ocr_files: list[Path] = []
    if runs_dir.is_dir():
        for path in runs_dir.rglob("*"):
            if not path.is_file():
                continue
            name = path.name
            parts = path.parts
            if path.suffix == ".tmp" or name.startswith(".") and ".tmp" in name:
                tmp_files.append(path)
            elif "frames" in parts and name.startswith("seq_"):
                frames.append(path)
            elif "ocr_cache" in parts:
                ocr_files.append(path)
    def _summary(paths: Sequence[Path]) -> dict[str, int]:
        return {"files": len(paths), "bytes": sum(p.stat().st_size for p in paths if p.exists())}

    return {
        "runs_dir": str(runs_dir),
        "frames": {**_summary(frames), "paths": [str(p) for p in sorted(frames, key=lambda p: p.stat().st_mtime)]},
        "tmp": {**_summary(tmp_files), "paths": [str(p) for p in tmp_files]},
        "ocr": {**_summary(ocr_files), "paths": [str(p) for p in ocr_files]},
    }


def _cmd_cache(args: argparse.Namespace, cfg: AppConfig, color_enabled: bool) -> tuple[dict[str, Any], str, int]:
    pal = _Palette(color_enabled)
    sub = getattr(args, "cache_cmd", "")
    inv = _cache_inventory(cfg)
    if sub == "stats":
        data = {
            "runs_dir": inv["runs_dir"],
            "frames": {"files": inv["frames"]["files"], "bytes": inv["frames"]["bytes"]},
            "tmp": {"files": inv["tmp"]["files"], "bytes": inv["tmp"]["bytes"]},
            "ocr": {"files": inv["ocr"]["files"], "bytes": inv["ocr"]["bytes"]},
            "total_bytes": inv["frames"]["bytes"] + inv["tmp"]["bytes"] + inv["ocr"]["bytes"],
        }
        lines = [
            pal.bold(f"缓存统计 · {inv['runs_dir']}"),
            f"  frames：{data['frames']['files']} 个文件 / {data['frames']['bytes']} 字节",
            f"  tmp：{data['tmp']['files']} 个文件 / {data['tmp']['bytes']} 字节",
            f"  ocr：{data['ocr']['files']} 个文件 / {data['ocr']['bytes']} 字节",
        ]
        return data, "\n".join(lines), 0
    if sub == "clear":
        if getattr(args, "dry_run", False) and getattr(args, "apply", False):
            raise RoutineCliError("USAGE_ERROR", "--dry-run 与 --apply 互斥", field="apply", hint="默认就是预演；确认后加 `--apply`")
        what = str(getattr(args, "what", None) or "")
        if what not in ("ocr", "frames", "tmp"):
            raise RoutineCliError("USAGE_ERROR", f"不支持的 --what：{what!r}", field="what", hint="允许：ocr | frames | tmp")
        targets: list[Path] = []
        if what == "tmp":
            targets = list(inv["tmp"]["paths"])
        elif what == "ocr":
            targets = list(inv["ocr"]["paths"])
        else:
            keep = max(0, int(getattr(cfg.context, "frame_retention_min_keep", 64) or 0))
            by_session: dict[str, list[str]] = {}
            for path in inv["frames"]["paths"]:
                parent = str(Path(path).parent)
                by_session.setdefault(parent, []).append(path)
            for paths in by_session.values():
                if len(paths) > keep:
                    targets.extend(paths[: len(paths) - keep])
        total_bytes = sum(Path(p).stat().st_size for p in targets if Path(p).exists())
        apply = bool(getattr(args, "apply", False))
        removed = 0
        if apply:
            for path in targets:
                try:
                    Path(path).unlink()
                    removed += 1
                except OSError:
                    continue
            append_ops_audit(cfg, f"cache.clear.{what}", inv["runs_dir"], dry_run=False, result="ok", exit_code=0)
        data = {
            "what": what,
            "dry_run": not apply,
            "applied": apply,
            "would_remove": len(targets),
            "removed": removed,
            "bytes": total_bytes,
            "paths": targets[:50],
        }
        lines = [
            pal.bold(f"缓存清理{'（预演，未删除）' if not apply else '（已执行）'} · {what}"),
            f"  {'将删除' if not apply else '已删除'} {len(targets) if not apply else removed} 个文件 / {total_bytes} 字节",
        ]
        if what == "frames":
            lines.append(pal.dim(f"  保留每个会话最新 {getattr(cfg.context, 'frame_retention_min_keep', 64)} 帧（不删被引用的最新证据）"))
        if not apply:
            lines.append(pal.dim("  确认后执行：加 `--apply`"))
        return data, "\n".join(lines), 0
    raise RoutineCliError("USAGE_ERROR", f"未知的 cache 子命令：{sub}", hint="可用：stats | clear")


# ---------------------------------------------------------------------------
# diagnostics
# ---------------------------------------------------------------------------


def _cmd_diagnostics(args: argparse.Namespace, cfg: AppConfig, color_enabled: bool) -> tuple[dict[str, Any], str]:
    from .routines.divergence import list_records
    from .routines.store import dump_yaml

    pal = _Palette(color_enabled)
    sub = getattr(args, "diagnostics_cmd", "")
    if sub != "collect":
        raise RoutineCliError("USAGE_ERROR", f"未知的 diagnostics 子命令：{sub}", hint="可用：collect")
    include_frames = bool(getattr(args, "include_frames", False))
    include_text = bool(getattr(args, "include_text", False))
    since_ts = _parse_time_bound(getattr(args, "since", None)) or (time.time() - 86400)
    runs_dir = _runs_dir(cfg)
    members: dict[str, bytes] = {}

    doctor_data, _code = _doctor_result(args)
    members["doctor.json"] = json.dumps(doctor_data, ensure_ascii=False, indent=2).encode("utf-8")
    health = _healthz(cfg, args)
    if health:
        try:
            daemon_status = _api_data(cfg, args, "GET", "/v1/daemon/status")
        except Exception as exc:
            daemon_status = {"available": False, "error": str(exc)}
    else:
        daemon_status = {"available": False}
    members["daemon_status.json"] = json.dumps(daemon_status, ensure_ascii=False, indent=2).encode("utf-8")
    config_path = Path(getattr(args, "config", None) or DEFAULT_CONFIG).expanduser()
    redacted = _redacted_config_text(config_path)
    if redacted is not None:
        members["config.redacted.toml"] = redacted.encode("utf-8")
    daemon_jsonl = runs_dir / "daemon" / "daemon.jsonl"
    if daemon_jsonl.is_file():
        tail_lines = []
        for line in daemon_jsonl.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            if float(rec.get("ts") or 0.0) >= since_ts:
                tail_lines.append(line)
        members["logs/daemon_tail.jsonl"] = ("\n".join(tail_lines[-200:]) + ("\n" if tail_lines else "")).encode("utf-8")
    session_dir = _session_dir(cfg)
    records = []
    try:
        for record in list_records(session_dir)[:20]:
            failure = record.get("failure") or {}
            routine = record.get("routine") or {}
            resolution = record.get("resolution") or {}
            summary: dict[str, Any] = {
                "divergence_id": record.get("divergence_id"),
                "ts_str": record.get("ts_str"),
                "routine_id": routine.get("id"),
                "routine_version": routine.get("version"),
                "code": failure.get("code"),
                "step": failure.get("step"),
                "path": resolution.get("path"),
                "recovered": resolution.get("recovered"),
            }
            if include_text:
                summary["message"] = failure.get("message")
                summary["goal"] = record.get("goal")
            records.append(summary)
    except Exception:
        records = []
    members["recent_failures.json"] = json.dumps({"items": records, "total": len(records)}, ensure_ascii=False, indent=2).encode("utf-8")
    if include_text:
        history_path = session_dir / "history.txt"
        if history_path.is_file():
            members["text/history_tail.txt"] = "\n".join(history_path.read_text(encoding="utf-8", errors="replace").splitlines()[-200:]).encode("utf-8")
    if include_frames and runs_dir.is_dir():
        frame_files: list[Path] = []
        for path in runs_dir.glob("*/frames/seq_*"):
            if path.is_file() and path.suffix.lower() in (".jpg", ".jpeg", ".png"):
                frame_files.append(path)
        frame_files.sort(key=lambda p: p.stat().st_mtime, reverse=True)
        for index, path in enumerate(frame_files[:5]):
            try:
                members[f"frames/{index}_{path.name}"] = path.read_bytes()
            except OSError:
                continue
    # canary sanitisation
    canaries = _canary_values(cfg)
    hits = 0
    if canaries:
        for name, data in list(members.items()):
            cleaned = data
            for value in canaries:
                needle = value.encode("utf-8")
                if needle and needle in cleaned:
                    hits += 1
                    cleaned = cleaned.replace(needle, b"***")
            members[name] = cleaned
    manifest = {
        "schema": DIAGNOSTICS_SCHEMA,
        "created_at": _now_str(),
        "version": _cli_version(),
        "platform": sys.platform,
        "includes": {"frames": include_frames, "text": include_text},
        "canary_ok": True,
        "canary_hits": hits,
        "members": sorted(members) + ["manifest.json"],
    }
    members["manifest.json"] = json.dumps(manifest, ensure_ascii=False, indent=2).encode("utf-8")
    out_arg = getattr(args, "out", None)
    out = Path(str(out_arg)).expanduser() if out_arg else runs_dir / "diagnostics" / f"diag-{time.strftime('%Y%m%dT%H%M%S')}.zip"
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_name(f".{out.name}.{os.getpid()}.tmp")
    try:
        with zipfile.ZipFile(tmp, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for name, data in sorted(members.items()):
                zf.writestr(name, data)
        os.replace(tmp, out)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass
    append_ops_audit(cfg, "diagnostics.collect", str(out), dry_run=False, result="ok", exit_code=0)
    data = {
        "out": str(out),
        "size_bytes": out.stat().st_size,
        "members": sorted(members),
        "includes": {"frames": include_frames, "text": include_text},
        "canary_ok": True,
        "canary_hits": hits,
        "since": getattr(args, "since", None),
    }
    lines = [
        pal.green(f"✓ 已生成脱敏诊断包：{out}（{data['size_bytes']} 字节，{len(members)} 个成员）"),
        pal.dim(f"  包含：doctor / daemon status / 配置脱敏版 / 日志尾部 / 最近失败摘要"),
        pal.dim(f"  金丝雀扫描：{'通过' if hits == 0 else f'已替换 {hits} 处'}（secret 值不会出现在包内）"),
    ]
    if include_frames:
        lines.append(pal.yellow("  注意：已显式包含最近 5 张截图（--include-frames），分享前请确认"))
    if include_text:
        lines.append(pal.yellow("  注意：已显式包含用户文本（--include-text），分享前请确认"))
    return data, "\n".join(lines)


# ---------------------------------------------------------------------------
# notify test / completion
# ---------------------------------------------------------------------------


def _cmd_notify(args: argparse.Namespace, cfg: AppConfig, color_enabled: bool) -> tuple[dict[str, Any], str, int]:
    from .daemon.notify import Notifier

    pal = _Palette(color_enabled)
    sub = getattr(args, "notify_cmd", "")
    if sub != "test":
        raise RoutineCliError("USAGE_ERROR", f"未知的 notify 子命令：{sub}", hint="可用：test")
    channel = str(getattr(args, "channel", None) or "").strip().lower()
    if channel and channel not in ("system", "webhook", "im"):
        raise RoutineCliError("USAGE_ERROR", f"不支持的 --channel：{channel}", field="channel", hint="允许：system | webhook | im")
    notify_cfg = dataclasses.replace(cfg.notify)
    if channel:
        notify_cfg.system = channel == "system"
        notify_cfg.im = channel == "im"
        if channel != "webhook":
            notify_cfg.webhook_url = ""
    notifier = Notifier(notify_cfg)
    delivered = notifier.notify("notify.test", reason="test notification")
    data = {
        "channel": channel or "all",
        "delivered": delivered,
        "sent": notifier.sent_count,
        "skipped": notifier.skipped_count,
        "channels": {"system": bool(notify_cfg.system), "webhook": bool(notify_cfg.webhook_url), "im": bool(notify_cfg.im)},
    }
    if not delivered:
        raise RoutineCliError(
            "EXECUTION_FAILED",
            "通知测试未送达任何通道",
            field="notify",
            hint="检查 [notify] 配置：system=true（桌面通知）或 webhook_url 指向可达地址；也可用 --channel 单独测试",
        )
    return data, pal.green(f"✓ 通知测试已发送（通道：{data['channel']}）"), 0


def _completion_script(shell: str) -> str:
    commands = "serve asr-serve mic smoke experience routine divergence daemon job schedule doctor status schema backup restore migrate audit secrets cache diagnostics notify completion"
    if shell == "bash":
        return (
            "_skydive_complete() {\n"
            "  local cur=\"${COMP_WORDS[COMP_CWORD]}\"\n"
            "  if [ \"$COMP_CWORD\" -eq 1 ]; then\n"
            f"    COMPREPLY=( $(compgen -W \"{commands}\" -- \"$cur\") )\n"
            "    return 0\n"
            "  fi\n"
            "}\n"
            "complete -F _skydive_complete skydive-agent\n"
        )
    if shell == "zsh":
        return (
            "#compdef skydive-agent\n"
            "_skydive() {\n"
            "  local -a commands\n"
            f"  commands=({commands})\n"
            "  if (( CURRENT == 2 )); then\n"
            "    _describe 'command' commands\n"
            "  fi\n"
            "}\n"
            "compdef _skydive skydive-agent\n"
        )
    if shell == "fish":
        lines = ["complete -c skydive-agent -f -n '__fish_use_subcommand' -a 'serve asr-serve mic smoke experience routine divergence daemon job schedule doctor status schema backup restore migrate audit secrets cache diagnostics notify completion'"]
        return "\n".join(lines) + "\n"
    raise RoutineCliError("USAGE_ERROR", f"不支持的 shell：{shell}", field="shell", hint="允许：bash | zsh | fish")


def _cmd_completion(args: argparse.Namespace, color_enabled: bool) -> tuple[dict[str, Any], str]:
    shell = str(args.shell or "").lower()
    script = _completion_script(shell)
    data = {"shell": shell, "script": script}
    return data, script


# ---------------------------------------------------------------------------
# argparse registration
# ---------------------------------------------------------------------------


def register_maintenance_commands(sub: Any) -> None:
    p = sub.add_parser("doctor", help="全局体检（配置/依赖/权限/流程 lint/经验库/daemon/密钥引用/磁盘）", description="只读体检；仅 WARN 时退出码 0，有 ERROR 时退出码 1。", epilog=MAINT_HELP_EPILOG, formatter_class=argparse.RawDescriptionHelpFormatter)
    _add_common(p)

    p = sub.add_parser("status", help="一屏总览（版本、daemon、serve、流程/经验/分叉计数、磁盘）", description="daemon 未运行时降级显示文件态并提示启动命令。", formatter_class=argparse.RawDescriptionHelpFormatter)
    _add_common(p)

    p = sub.add_parser("schema", help="查看各数据文件 schema 版本", formatter_class=argparse.RawDescriptionHelpFormatter)
    _add_common(p)

    p = sub.add_parser("backup", help="备份自动化资产到 tar.gz", description="打包 routines、状态库、经验/分叉、审计与脱敏配置；不含明文密钥与 token。", formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--out", required=True, metavar="FILE", help="输出 tar.gz 路径")
    p.add_argument("--include", choices=["state", "config", "audit", "all"], default="all", help="包含范围（默认 all）")
    p.add_argument("--dry-run", action="store_true", help="只预览将包含的文件，不写归档")
    _add_common(p)

    p = sub.add_parser("restore", help="从备份恢复（默认预演）", description="校验备份 manifest 与 sha256；--yes 才执行，执行前自动备份当前数据。", formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--from", dest="from_file", required=True, metavar="FILE", help="备份 tar.gz 路径")
    p.add_argument("--dry-run", action="store_true", help="只预演（默认行为）")
    p.add_argument("--yes", action="store_true", help="确认执行恢复（恢复前自动备份当前）")
    _add_common(p)

    p = sub.add_parser("migrate", help="状态库迁移（默认预演）", description="备份后按序迁移 daemon 状态库 schema；失败自动回滚。", formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--to", type=int, metavar="N", help="目标 schema 版本（默认当前支持版本）")
    p.add_argument("--dry-run", action="store_true", help="只展示迁移计划（默认行为）")
    p.add_argument("--apply", action="store_true", help="执行迁移（需同时 --yes）")
    p.add_argument("--yes", action="store_true", help="确认执行迁移")
    _add_common(p)

    p = sub.add_parser("audit", help="审计：query / export / verify", formatter_class=argparse.RawDescriptionHelpFormatter)
    asub = p.add_subparsers(dest="audit_cmd", required=True)
    ap = asub.add_parser("query", help="查询审计记录", formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--kind", metavar="CMD", help="按命令过滤（前缀匹配，如 backup）")
    ap.add_argument("--actor", metavar="NAME", help="按操作者过滤（子串）")
    ap.add_argument("--since", metavar="TIME", help="起始时间（7d/24h 或 YYYY-MM-DD HH:MM:SS）")
    ap.add_argument("--until", metavar="TIME", help="结束时间")
    ap.add_argument("--limit", type=int, metavar="N", help="每页条数（默认 50）")
    ap.add_argument("--offset", type=int, metavar="N", help="偏移量（默认 0）")
    _add_common(ap)
    ap = asub.add_parser("export", help="导出审计记录", formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", required=True, metavar="FILE", help="输出文件")
    ap.add_argument("--format", choices=["jsonl", "csv"], default="jsonl", help="导出格式（默认 jsonl）")
    ap.add_argument("--since", metavar="TIME", help="起始时间")
    ap.add_argument("--until", metavar="TIME", help="结束时间")
    _add_common(ap)
    ap = asub.add_parser("verify", help="校验审计日志完整性", formatter_class=argparse.RawDescriptionHelpFormatter)
    _add_common(ap)

    p = sub.add_parser("secrets", help="密钥引用：set / list / remove / check", formatter_class=argparse.RawDescriptionHelpFormatter)
    ssub = p.add_subparsers(dest="secrets_cmd", required=True)
    sp = ssub.add_parser("set", help="设置密钥（值只从 stdin 或 keychain 读取）", formatter_class=argparse.RawDescriptionHelpFormatter)
    sp.add_argument("name", metavar="NAME", help="密钥名（如 API_KEY）")
    sp.add_argument("--stdin", action="store_true", help="从 stdin 第一行读取值（默认也读 stdin）")
    sp.add_argument("--from-keychain", dest="from_keychain", metavar="SERVICE/ACCOUNT", help="从系统 keychain 读取（macOS）")
    _add_common(sp)
    sp = ssub.add_parser("list", help="列出密钥名称（不显示值）", formatter_class=argparse.RawDescriptionHelpFormatter)
    _add_common(sp)
    sp = ssub.add_parser("remove", help="删除密钥（需 --yes）", formatter_class=argparse.RawDescriptionHelpFormatter)
    sp.add_argument("name", metavar="NAME", help="密钥名")
    sp.add_argument("--yes", action="store_true", help="确认删除")
    _add_common(sp)
    sp = ssub.add_parser("check", help="检查流程脚本 secret_ref 可达性", formatter_class=argparse.RawDescriptionHelpFormatter)
    _add_common(sp)

    p = sub.add_parser("cache", help="缓存：stats / clear --what ocr|frames|tmp", formatter_class=argparse.RawDescriptionHelpFormatter)
    csub = p.add_subparsers(dest="cache_cmd", required=True)
    cp = csub.add_parser("stats", help="缓存统计", formatter_class=argparse.RawDescriptionHelpFormatter)
    _add_common(cp)
    cp = csub.add_parser("clear", help="清理缓存（默认预演；--apply 执行）", formatter_class=argparse.RawDescriptionHelpFormatter)
    cp.add_argument("--what", choices=["ocr", "frames", "tmp"], required=True, help="清理目标")
    cp.add_argument("--dry-run", action="store_true", help="只预览（默认行为）")
    cp.add_argument("--apply", action="store_true", help="真正删除")
    _add_common(cp)

    p = sub.add_parser("diagnostics", help="脱敏诊断包：collect", formatter_class=argparse.RawDescriptionHelpFormatter)
    dsub = p.add_subparsers(dest="diagnostics_cmd", required=True)
    dp = dsub.add_parser("collect", help="生成脱敏诊断包 zip", formatter_class=argparse.RawDescriptionHelpFormatter)
    dp.add_argument("--out", metavar="ZIP", help="输出 zip 路径（默认 runs/diagnostics/diag-<ts>.zip）")
    dp.add_argument("--since", metavar="TIME", help="日志时间范围（默认 24h）")
    dp.add_argument("--include-frames", action="store_true", help="显式包含最近 5 张截图（默认不含）")
    dp.add_argument("--include-text", action="store_true", help="显式包含用户文本（默认不含）")
    _add_common(dp)

    p = sub.add_parser("notify", help="通知通道自检：test", formatter_class=argparse.RawDescriptionHelpFormatter)
    nsub = p.add_subparsers(dest="notify_cmd", required=True)
    np = nsub.add_parser("test", help="发送测试通知", formatter_class=argparse.RawDescriptionHelpFormatter)
    np.add_argument("--channel", choices=["system", "webhook", "im"], help="只测试指定通道（默认全部已启用通道）")
    _add_common(np)

    p = sub.add_parser("completion", help="输出 shell 补全脚本（bash | zsh | fish）", formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("shell", choices=["bash", "zsh", "fish"], help="目标 shell")
    p.add_argument("--json", dest="json", action="store_true", help="输出 skydive.cli/v1 JSON 信封")
    p.add_argument("--color", choices=["auto", "always", "never"], default="auto", help="彩色输出策略")
    p.add_argument("--no-color", dest="no_color", action="store_true", help="关闭彩色输出")


def run_maintenance_cli(args: argparse.Namespace) -> int:
    started = time.perf_counter()
    cmd = str(getattr(args, "cmd", "doctor"))
    sub = ""
    for attr in ("audit_cmd", "secrets_cmd", "cache_cmd", "diagnostics_cmd", "notify_cmd"):
        value = getattr(args, attr, "")
        if value:
            sub = str(value)
            break
    command = f"{cmd}.{sub}" if sub else cmd
    json_mode = bool(getattr(args, "json", False))
    color_enabled = _color_enabled(args)
    exit_code = 0
    try:
        if cmd == "doctor":
            data, human, exit_code = _cmd_doctor(args, color_enabled)
        elif cmd == "completion":
            data, human = _cmd_completion(args, color_enabled)
        else:
            cfg = _load_cfg(args)
            if cmd == "status":
                data, human = _cmd_status(args, cfg, color_enabled)
            elif cmd == "schema":
                data, human = _cmd_schema(args, cfg, color_enabled)
            elif cmd == "backup":
                data, human = _cmd_backup(args, cfg, color_enabled)
            elif cmd == "restore":
                data, human = _cmd_restore(args, cfg, color_enabled)
            elif cmd == "migrate":
                data, human, exit_code = _cmd_migrate(args, cfg, color_enabled)
            elif cmd == "audit":
                data, human, exit_code = _cmd_audit(args, cfg, color_enabled)
            elif cmd == "secrets":
                data, human, exit_code = _cmd_secrets(args, cfg, color_enabled)
            elif cmd == "cache":
                data, human, exit_code = _cmd_cache(args, cfg, color_enabled)
            elif cmd == "diagnostics":
                data, human = _cmd_diagnostics(args, cfg, color_enabled)
            elif cmd == "notify":
                data, human, exit_code = _cmd_notify(args, cfg, color_enabled)
            else:
                raise RoutineCliError("USAGE_ERROR", f"未知的维护命令：{cmd}", hint="查看 `skydive-agent --help`")
    except Exception as exc:  # noqa: BLE001 - never leak raw traceback
        wrapped = _wrap_maint_exc(exc)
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
                error={"code": "EXECUTION_FAILED", "message": f"命令完成但退出码为 {exit_code}", "path": None, "field": None, "hint": "查看 data 中的 findings/issues 明细"},
            )
        print(json.dumps(env, ensure_ascii=False, indent=2))
    elif human:
        print(human)
    return exit_code
