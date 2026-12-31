"""`skydive-agent routine` / `divergence` maintenance CLI (spec two §7-§12, PRD-20 §6).

Command groups::

    routine lint|list|show|run|test|verify|revisions|rollback|quarantine
    routine proposal list|show|create|from-divergence|approve|reject
    routine draft|compile|export|import
    divergence list|show|resolve|export|prune        (also `routine divergence ...`)

Contracts (PRD-20 §7):

* ``--json`` prints a ``skydive.cli/v1`` envelope (results on stdout, errors on stderr);
* stable exit codes 0-7 (0 ok, 1 execution/validation failure, 2 usage/schema/config,
  3 conflict/confirm, 4 approval required, 5 permission, 6 unavailable, 7 partial);
* human errors always show the three elements: 位置 / 原因 / 怎么改;
* ``routine rollback`` previews by default and needs ``--apply --yes`` to write;
* ``routine test`` keeps spec two's regression exit codes (0 pass, 1 failed, 3 missing
  coverage); ``routine verify`` returns the gate table and the same exit codes.
"""
from __future__ import annotations

import argparse
import asyncio
import csv
import dataclasses
import io
import json
import os
import re
import shutil
import sys
import time
import uuid
from pathlib import Path
from typing import Any, Mapping, Sequence

from .cli_experience import CLI_SCHEMA, _Palette, _cli_version, _color_enabled
from .config import AppConfig, load_config

DEFAULT_CONFIG = "config.toml"
DIVERGENCE_SCHEMA = "routine.divergence/v1"
BUNDLE_SCHEMA = "routine.bundle/v1"

ROUTINE_SUBCOMMANDS: tuple[str, ...] = (
    "draft",
    "compile",
    "lint",
    "list",
    "show",
    "run",
    "test",
    "verify",
    "revisions",
    "rollback",
    "proposal",
    "quarantine",
    "export",
    "import",
    "divergence",
)
PROPOSAL_SUBCOMMANDS: tuple[str, ...] = ("list", "show", "create", "from-divergence", "approve", "reject")
QUARANTINE_SUBCOMMANDS: tuple[str, ...] = ("status", "lift")
DIVERGENCE_SUBCOMMANDS: tuple[str, ...] = ("list", "show", "resolve", "export", "prune")

ROUTINE_HELP_EPILOG = """子命令：
  lint        检查脚本（schema / trigger / 凭据 / 预算 / 循环）；[<id>|<file>|--all]
  list        列出流程（--status / --limit / --offset / --json）
  show        查看流程详情与 dry-run 计划（<id> [--version N] [--draft]）
  run         显式运行流程（<id> [--version N] [--draft] [--param k=v]... [--dry-run] [--inject FILE]）
  test        跑回归用例（<id> [--case C] [--version N] [--update-golden] [--inject FILE]）
  verify      跑门禁表：lint + dry-run + 回归 + 覆盖率（<id> [--version N]）
  revisions   查看修订审计日志（<id>）
  rollback    回滚到历史版本（<id> --to N [--apply --yes]；默认只预览）
  proposal    修订提案：list / show / create / from-divergence / approve / reject
  quarantine  隔离状态与恢复：status [<id>] / lift <id> --reason "..."
  draft       从会话 events.jsonl 生成草稿（--session <id> [--since] [--until] [--name] [--out FILE]）
  compile     编译候选草稿并过门禁（<candidate> [--reviewer NAME] [--out DIR]）
  export      导出流程包（<id> <file>）
  import      导入流程包（<file> [--merge] [--apply]；默认只预览）
  divergence  分叉记录：list / show / resolve / export / prune（等价于顶层 divergence 命令）

示例：
  skydive-agent routine lint --all
  skydive-agent routine list --status verified
  skydive-agent routine show calc-open --json
  skydive-agent routine run calc-open --dry-run
  skydive-agent routine run calc-open --param keyword=咖啡 --inject rules/tier-miss.yaml
  skydive-agent routine test calc-open --json
  skydive-agent routine verify calc-open --version 2
  skydive-agent routine proposal list --status open
  skydive-agent routine proposal approve rev_calc-open_0001 --confirm-high-risk
  skydive-agent routine rollback calc-open --to 2
  skydive-agent routine rollback calc-open --to 2 --apply --yes
  skydive-agent routine quarantine status --json
  skydive-agent routine quarantine lift calc-open --reason "回归已通过"
  skydive-agent routine divergence list --since 7d
"""

DIVERGENCE_HELP_EPILOG = """子命令：
  list     列出分叉记录（--routine / --code / --since / --limit / --offset / --json）
  show     查看一条记录（<divergence_id>）
  resolve  标记已处理并写备注（<divergence_id> --note "..."；不删除记录）
  export   导出记录（--format jsonl|csv [--out FILE] [--since/--until]）
  prune    清理过期/超限记录（默认只预览；--apply 才删除；被用例/提案引用的保留）

示例：
  skydive-agent divergence list --since 7d
  skydive-agent divergence show div_20261222T141530_a1b2c3
  skydive-agent divergence resolve div_20261222T141530_a1b2c3 --note "改版导致锚点漂移"
  skydive-agent divergence export --format csv --out divergences.csv
  skydive-agent divergence prune --older-than 90d --max 500
  skydive-agent divergence prune --older-than 90d --apply --json
"""

_EXAMPLES_LINT = """示例：
  skydive-agent routine lint calc-open
  skydive-agent routine lint routines/calc-open.yaml --json
  skydive-agent routine lint --all
"""

_EXAMPLES_LIST = """示例：
  skydive-agent routine list
  skydive-agent routine list --status quarantined --json
  skydive-agent routine list --all --json
"""

_EXAMPLES_SHOW = """示例：
  skydive-agent routine show calc-open
  skydive-agent routine show calc-open --version 2 --json
"""

_EXAMPLES_RUN = """示例：
  skydive-agent routine run calc-open --dry-run
  skydive-agent routine run calc-open --param keyword=咖啡 --inject rules/tier-miss.yaml
  skydive-agent routine run calc-open --version 2 --draft --dry-run
"""

_EXAMPLES_TEST = """示例：
  skydive-agent routine test calc-open
  skydive-agent routine test calc-open --case happy --json
  skydive-agent routine test calc-open --version 2 --inject rules/tier-miss.yaml
  skydive-agent routine test calc-open --update-golden --reason "重新录制"
"""

_EXAMPLES_VERIFY = """示例：
  skydive-agent routine verify calc-open
  skydive-agent routine verify calc-open --version 2 --json
"""

_EXAMPLES_PROPOSAL = """示例：
  skydive-agent routine proposal list --status open
  skydive-agent routine proposal show rev_calc-open_0001
  skydive-agent routine proposal create calc-open --change '{"path":"steps[1].timeout_ms","op":"replace","after":5000}'
  skydive-agent routine proposal from-divergence calc-open div_20261222T141530_a1b2c3
  skydive-agent routine proposal approve rev_calc-open_0001
  skydive-agent routine proposal reject rev_calc-open_0001 --reason "不需要"
"""

_EXAMPLES_ROLLBACK = """示例：
  skydive-agent routine rollback calc-open --to 2
  skydive-agent routine rollback calc-open --to 2 --apply --yes
  skydive-agent routine rollback calc-open --to 2 --json
"""

_EXAMPLES_QUARANTINE = """示例：
  skydive-agent routine quarantine status
  skydive-agent routine quarantine status calc-open --json
  skydive-agent routine quarantine lift calc-open --reason "回归已通过"
"""

_EXAMPLES_DRAFT = """示例：
  skydive-agent routine draft --session desktop --name calc-open
  skydive-agent routine draft --session runs/desktop --since 24h --name calc-open --out /tmp/calc.yaml
"""

_EXAMPLES_COMPILE = """示例：
  skydive-agent routine compile candidates/exp-1.json --reviewer ricky
  skydive-agent routine compile candidates/exp-1.json --reviewer ricky --confirm-high-risk --json
"""

_EXAMPLES_EXPORT = """示例：
  skydive-agent routine export calc-open backup/calc-open.bundle.json
  skydive-agent routine export calc-open backup/calc-open.bundle.json --json
"""

_EXAMPLES_IMPORT = """示例：
  skydive-agent routine import backup/calc-open.bundle.json
  skydive-agent routine import backup/calc-open.bundle.json --merge --apply
  skydive-agent routine import backup/calc-open.bundle.json --merge --apply --json
"""

_EXAMPLES_DIV_LIST = """示例：
  skydive-agent divergence list
  skydive-agent divergence list --routine calc-open --since 7d --json
  skydive-agent divergence list --code ASSERT_TIMEOUT --limit 10
"""

_EXAMPLES_DIV_SHOW = """示例：
  skydive-agent divergence show div_20261222T141530_a1b2c3
  skydive-agent divergence show div_20261222T141530_a1b2c3 --json
"""

_EXAMPLES_DIV_RESOLVE = """示例：
  skydive-agent divergence resolve div_20261222T141530_a1b2c3 --note "改版导致锚点漂移"
  skydive-agent divergence resolve div_20261222T141530_a1b2c3 --note "已处理" --json
"""

_EXAMPLES_DIV_EXPORT = """示例：
  skydive-agent divergence export --format jsonl --out divergences.jsonl
  skydive-agent divergence export --format csv --since 7d
"""

_EXAMPLES_DIV_PRUNE = """示例：
  skydive-agent divergence prune --older-than 90d --max 500
  skydive-agent divergence prune --older-than 90d --max 500 --apply
  skydive-agent divergence prune --older-than 30d --apply --json
"""


# ---------------------------------------------------------------------------
# error model
# ---------------------------------------------------------------------------


class RoutineCliError(Exception):
    """Maintenance failure with PRD-20 five-key error object and stable exit code."""

    _EXIT: dict[str, int] = {
        "NOT_FOUND": 1,
        "VALIDATION_ERROR": 2,
        "SCHEMA_INVALID": 2,
        "USAGE_ERROR": 2,
        "CONFIG_INVALID": 2,
        "CONFIG_MISSING": 2,
        "EXECUTION_FAILED": 1,
        "GATE_FAILED": 1,
        "TIMEOUT": 1,
        "CONFLICT": 3,
        "LOCKED": 3,
        "NEEDS_CONFIRM": 3,
        "APPROVAL_REQUIRED": 4,
        "QUARANTINED": 3,
        "PERMISSION_DENIED": 5,
        "ENV_UNAVAILABLE": 6,
        "DAEMON_UNAVAILABLE": 6,
        "MODEL_UNAVAILABLE": 6,
        "PARTIAL_SUCCESS": 7,
    }

    def __init__(
        self,
        code: str,
        message: str,
        *,
        path: str | None = None,
        field: str | None = None,
        hint: str | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.path = path
        self.field = field
        self.hint = hint

    @property
    def exit_code(self) -> int:
        return self._EXIT.get(self.code, 1)

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "message": self.message,
            "path": self.path,
            "field": self.field,
            "hint": self.hint,
        }


def _wrap_exception(exc: Exception) -> RoutineCliError:
    if isinstance(exc, RoutineCliError):
        return exc
    from .routines.divergence import DivergenceError
    from .routines.inject import InjectionError
    from .routines.regression import RegressionError
    from .routines.revision import RevisionError
    from .routines.schema import RoutineSchemaError
    from .routines.store import RoutineStoreError

    if isinstance(exc, RevisionError):
        return RoutineCliError(exc.code, exc.message, field=exc.field or None, hint=exc.hint or None)
    if isinstance(exc, (DivergenceError, InjectionError, RegressionError, RoutineSchemaError)):
        return RoutineCliError(
            "SCHEMA_INVALID",
            exc.message,
            field=exc.field or None,
            hint=exc.hint or None,
        )
    if isinstance(exc, RoutineStoreError):
        missing = "不存在" in exc.message or "未找到" in exc.message or "找不到" in exc.message
        code = "NOT_FOUND" if missing else "SCHEMA_INVALID"
        return RoutineCliError(code, exc.message, field=exc.field or None, hint=exc.hint or None)
    from .routines.compiler import CompilerError

    if isinstance(exc, CompilerError):
        return RoutineCliError("VALIDATION_ERROR", exc.message, field=exc.field or None, hint=exc.hint or None)
    return RoutineCliError(
        "EXECUTION_FAILED",
        f"执行失败：{exc}",
        hint="检查参数与数据目录；加 --json 查看结构化错误；如持续失败请附上输出反馈",
    )


# ---------------------------------------------------------------------------
# envelope / rendering helpers
# ---------------------------------------------------------------------------


def _trace_id() -> str:
    return "tr_" + time.strftime("%Y%m%dT%H%M%S") + "_" + uuid.uuid4().hex[:6]


def _meta(command: str, elapsed_ms: float) -> dict[str, Any]:
    return {
        "command": command,
        "version": _cli_version(),
        "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
        "trace_id": _trace_id(),
        "elapsed_ms": round(max(0.0, elapsed_ms), 2),
    }


def _envelope(command: str, data: Any, *, ok: bool, elapsed_ms: float, error: Mapping[str, Any] | None = None) -> dict[str, Any]:
    env: dict[str, Any] = {
        "schema": CLI_SCHEMA,
        "ok": ok,
        "data": data,
        "meta": _meta(command, elapsed_ms),
    }
    if error is not None:
        env["error"] = dict(error)
    return env


def _render_error(
    exc: RoutineCliError,
    *,
    command: str,
    json_mode: bool,
    color_enabled: bool,
    elapsed_ms: float = 0.0,
) -> int:
    if json_mode:
        env = _envelope(command, None, ok=False, elapsed_ms=elapsed_ms, error=exc.to_dict())
        print(json.dumps(env, ensure_ascii=False, indent=2), file=sys.stderr)
        return exc.exit_code
    pal = _Palette(color_enabled)
    loc_parts: list[str] = []
    if exc.path:
        loc_parts.append(exc.path)
    if exc.field:
        loc_parts.append(f"字段 {exc.field}")
    location = " · ".join(loc_parts) if loc_parts else f"skydive-agent {command.replace('.', ' ')}"
    lines = [
        pal.red(f"错误 · {exc.code} · 退出码 {exc.exit_code}"),
        f"  {pal.bold('位置：')}{location}",
        f"  {pal.bold('原因：')}{exc.message}",
        f"  {pal.bold('怎么改：')}{exc.hint or '检查参数后重试；查看对应子命令的 --help'}",
    ]
    print("\n".join(lines), file=sys.stderr)
    return exc.exit_code


def _char_width(ch: str) -> int:
    import unicodedata

    if unicodedata.combining(ch):
        return 0
    return 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1


def _display_width(text: str) -> int:
    return sum(_char_width(ch) for ch in str(text))


def _pad(text: Any, width: int) -> str:
    raw = str(text)
    return raw + " " * max(0, width - _display_width(raw))


def _table(headers: Sequence[str], rows: Sequence[Sequence[Any]], pal: _Palette) -> list[str]:
    widths = [_display_width(h) for h in headers]
    for row in rows:
        for i, cell in enumerate(row):
            if i < len(widths):
                widths[i] = max(widths[i], _display_width(str(cell)))
    header = "  ".join(pal.bold(_pad(h, widths[i])) for i, h in enumerate(headers)).rstrip()
    lines = [header, pal.dim("  ".join("-" * w for w in widths))]
    for row in rows:
        lines.append("  ".join(_pad(cell, widths[i]) if i < len(widths) else str(cell) for i, cell in enumerate(row)).rstrip())
    return lines


def _status_badge(pal: _Palette, status: str) -> str:
    if status == "verified":
        return pal.green(status)
    if status == "quarantined":
        return pal.yellow(status)
    if status == "retired":
        return pal.red(status)
    return pal.dim(status or "draft")


def _fmt_bool(pal: _Palette, ok: bool) -> str:
    return pal.green("✓") if ok else pal.red("✗")


# ---------------------------------------------------------------------------
# config / argument helpers
# ---------------------------------------------------------------------------


def _add_common(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--config",
        default=DEFAULT_CONFIG,
        metavar="PATH",
        help=f"配置文件路径（默认 {DEFAULT_CONFIG}；不存在时使用内置默认配置）",
    )
    parser.add_argument(
        "--routines-dir",
        dest="routines_dir",
        metavar="DIR",
        help="覆盖 [routines] dir（默认 routines）",
    )
    parser.add_argument("--json", dest="json", action="store_true", help="输出 skydive.cli/v1 JSON 信封")
    parser.add_argument(
        "--color",
        choices=["auto", "always", "never"],
        default="auto",
        help="彩色输出策略（默认 auto：仅 TTY 启用；尊重 NO_COLOR）",
    )
    parser.add_argument("--no-color", dest="no_color", action="store_true", help="关闭彩色输出")


def _add_divergence_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--session-dir", dest="session_dir", metavar="DIR", help="会话目录（含 events.jsonl 与 divergences/）")
    parser.add_argument("--runs-dir", dest="runs_dir", metavar="DIR", help="覆盖 context.runs_dir（会话目录 = <DIR>/<memory_id>）")
    parser.add_argument("--memory-id", dest="memory_id", metavar="ID", help="覆盖 context.desktop_memory_id（默认 desktop）")


def _load_cfg(args: argparse.Namespace) -> AppConfig:
    cfg_arg = getattr(args, "config", None) or DEFAULT_CONFIG
    cfg_path = Path(cfg_arg).expanduser()
    try:
        if cfg_path.is_file():
            cfg = load_config(cfg_path)
        elif cfg_arg != DEFAULT_CONFIG:
            raise RoutineCliError(
                "CONFIG_MISSING",
                f"配置文件不存在：{cfg_path}",
                path=str(cfg_path),
                hint="检查 --config 路径；或省略 --config 使用内置默认配置",
            )
        else:
            cfg = load_config(None)
    except RoutineCliError:
        raise
    except Exception as exc:
        raise RoutineCliError(
            "CONFIG_INVALID",
            f"配置文件解析失败：{exc}",
            path=str(cfg_path),
            hint="检查 TOML 语法（引号/括号/节名）；修正后重试",
        ) from exc
    runs_override = getattr(args, "runs_dir", None)
    if runs_override:
        cfg.context.runs_dir = str(Path(runs_override).expanduser())
    memory_override = getattr(args, "memory_id", None)
    if memory_override:
        cfg.context.desktop_memory_id = str(memory_override)
    routines_override = getattr(args, "routines_dir", None)
    if routines_override:
        cfg.routines.dir = str(Path(routines_override).expanduser())
    return cfg


def _root(args: argparse.Namespace, cfg: AppConfig) -> Path:
    return Path(str(cfg.routines.dir)).expanduser()


def _session_dir(args: argparse.Namespace, cfg: AppConfig) -> Path:
    explicit = getattr(args, "session_dir", None)
    if explicit:
        return Path(str(explicit)).expanduser()
    return Path(str(cfg.context.runs_dir)).expanduser() / str(cfg.context.desktop_memory_id)


def _parse_params(items: Sequence[str] | None) -> dict[str, Any]:
    params: dict[str, Any] = {}
    for raw in items or []:
        text = str(raw)
        if "=" not in text:
            raise RoutineCliError(
                "USAGE_ERROR",
                f"--param 需要 k=v 形式，实际为 {text!r}",
                field="param",
                hint='示例：`--param keyword=咖啡 --param count=3`；非字符串值可用 JSON（如 `flag=true`）',
            )
        key, value = text.split("=", 1)
        key = key.strip()
        if not key:
            raise RoutineCliError("USAGE_ERROR", f"--param 的键不能为空：{text!r}", field="param", hint="写成 `--param name=value`")
        stripped = value.strip()
        try:
            parsed = json.loads(stripped)
        except Exception:
            parsed = value
        params[key] = parsed
    return params


def _merged_params(script: Any, explicit: Mapping[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for name, spec in (getattr(script, "params", None) or {}).items():
        if isinstance(spec, Mapping) and "default" in spec:
            out[name] = spec["default"]
    out.update(dict(explicit))
    return out


def _parse_json_or_yaml_file(path: str | Path, *, field: str = "file") -> Any:
    p = Path(path).expanduser()
    if not p.is_file():
        raise RoutineCliError(
            "NOT_FOUND",
            f"文件不存在：{p}",
            path=str(p),
            field=field,
            hint="确认路径是否正确（相对路径基于当前目录）",
        )
    text = p.read_text(encoding="utf-8")
    return _parse_json_or_yaml_text(text, source=str(p))


def _parse_json_or_yaml_text(text: str, *, source: str = "<input>") -> Any:
    try:
        return json.loads(text)
    except Exception:
        pass
    from .routines.store import parse_yaml_text

    return parse_yaml_text(text, source=source)


def _parse_change_args(items: Sequence[str] | None) -> list[dict[str, Any]]:
    changes: list[dict[str, Any]] = []
    for raw in items or []:
        try:
            parsed = json.loads(str(raw))
        except Exception as exc:
            raise RoutineCliError(
                "USAGE_ERROR",
                f"--change 需要 JSON 对象，解析失败：{exc}",
                field="change",
                hint='示例：`--change \'{"path":"steps[1].timeout_ms","op":"replace","after":5000}\'`',
            ) from exc
        if isinstance(parsed, list):
            changes.extend(dict(item) for item in parsed if isinstance(item, Mapping))
        elif isinstance(parsed, Mapping):
            changes.append(dict(parsed))
        else:
            raise RoutineCliError(
                "USAGE_ERROR",
                "--change 需要 JSON 对象或对象数组",
                field="change",
                hint='示例：`--change \'{"path":"steps[1].timeout_ms","op":"replace","after":5000}\'`',
            )
    return changes


def _changes_from_file(path: str | Path) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    payload = _parse_json_or_yaml_file(path, field="file")
    meta: dict[str, Any] = {}
    if isinstance(payload, list):
        return [dict(item) for item in payload if isinstance(item, Mapping)], meta
    if isinstance(payload, Mapping):
        if "changes" in payload and isinstance(payload["changes"], list):
            meta = {
                "source": payload.get("source"),
                "summary": payload.get("summary"),
                "proposed_by": payload.get("proposed_by"),
            }
            return [dict(item) for item in payload["changes"] if isinstance(item, Mapping)], meta
        if "path" in payload and "op" in payload:
            return [dict(payload)], meta
    raise RoutineCliError(
        "SCHEMA_INVALID",
        "改动文件格式无法识别",
        path=str(path),
        field="changes",
        hint='写成 `{changes: [{path, op, after, reason}]}` 或直接 `[{path, op, after}]`',
    )


_DURATION_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*([smhdw])\s*$")


def _parse_duration_seconds(text: str) -> float:
    match = _DURATION_RE.match(str(text or ""))
    if not match:
        raise RoutineCliError(
            "USAGE_ERROR",
            f"无法解析时间范围：{text!r}",
            field="since",
            hint="支持 `30m` / `24h` / `7d` / `2w`，或 ISO 时间（如 2026-12-22 15:00:00）",
        )
    value = float(match.group(1))
    unit = match.group(2)
    factor = {"s": 1.0, "m": 60.0, "h": 3600.0, "d": 86400.0, "w": 604800.0}[unit]
    return value * factor


def _parse_time_bound(text: str | None) -> float | None:
    if not text:
        return None
    raw = str(text).strip()
    if _DURATION_RE.match(raw):
        return time.time() - _parse_duration_seconds(raw)
    try:
        return float(raw)
    except ValueError:
        pass
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d"):
        try:
            from datetime import datetime

            return datetime.strptime(raw, fmt).timestamp()
        except ValueError:
            continue
    raise RoutineCliError(
        "USAGE_ERROR",
        f"无法解析时间：{text!r}",
        field="since",
        hint="支持相对时间 `7d` / `24h` / `30m`，或 `YYYY-MM-DD[ HH:MM:SS]`",
    )


def _parse_days(text: str | None, *, default: int = 90) -> int:
    if not text:
        return default
    raw = str(text).strip().lower()
    if raw.endswith("d"):
        raw = raw[:-1]
    try:
        days = int(float(raw))
    except ValueError as exc:
        raise RoutineCliError(
            "USAGE_ERROR",
            f"--older-than 需要天数（如 90d），实际为 {text!r}",
            field="older_than",
            hint="示例：`--older-than 90d`",
        ) from exc
    if days < 0:
        raise RoutineCliError("USAGE_ERROR", "--older-than 不能为负数", field="older_than", hint="示例：`--older-than 90d`")
    return days


def _paginate(items: Sequence[Any], *, limit: int | None, offset: int | None, all_flag: bool = False, default_limit: int = 50) -> tuple[list[Any], dict[str, Any]]:
    total = len(items)
    if all_flag:
        lim = 1000
    else:
        lim = default_limit if limit is None else int(limit)
    if lim < 1 or lim > 1000:
        raise RoutineCliError("USAGE_ERROR", f"--limit 超出允许范围：{lim}", field="limit", hint="允许范围：1–1000（默认 50）")
    off = 0 if offset is None else int(offset)
    if off < 0:
        raise RoutineCliError("USAGE_ERROR", f"--offset 不能为负数：{off}", field="offset", hint="从 0 开始计数")
    page = list(items[off : off + lim])
    nxt = str(off + lim) if off + lim < total else None
    return page, {"total": total, "limit": lim, "offset": off, "next_cursor": nxt}


def _load_script(store: Any, routine_id: str, *, version: int | None = None, draft: bool = False) -> Any:
    return store.load(routine_id, version=version, draft=draft)


def _rules_to_raw(rules: Sequence[Any]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for rule in rules:
        raw = {
            "id": getattr(rule, "id", ""),
            "match": dict(getattr(rule, "match", {}) or {}),
            "inject": dict(getattr(rule, "inject", {}) or {}),
            "times": int(getattr(rule, "times", 1) or 1),
        }
        chance = getattr(rule, "chance", None)
        if chance is not None:
            raw["chance"] = chance
        out.append(raw)
    return out


# ---------------------------------------------------------------------------
# routine: lint / list / show / revisions
# ---------------------------------------------------------------------------


def _lint_issues_for_script(script: Any, *, path: str = "") -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    from .routines.lint import lint_script

    report = lint_script(script)
    errors = []
    warnings = []
    for finding in report.errors:
        item = finding.to_dict()
        item.update({"routine_id": script.id, "version": script.version, "path": path})
        errors.append(item)
    for finding in report.warnings:
        item = finding.to_dict()
        item.update({"routine_id": script.id, "version": script.version, "path": path})
        warnings.append(item)
    return errors, warnings


def _cmd_lint(args: argparse.Namespace, cfg: AppConfig, color_enabled: bool) -> tuple[dict[str, Any], str, int]:
    from .routines.store import RoutineStore, load_script_file

    pal = _Palette(color_enabled)
    root = _root(args, cfg)
    store = RoutineStore(root)
    target = getattr(args, "target", None)
    check_all = bool(getattr(args, "all", False)) or not target
    if target and check_all and getattr(args, "all", False):
        raise RoutineCliError("USAGE_ERROR", "不能同时指定目标与 --all", field="target", hint="去掉目标，或去掉 --all")

    if not check_all and target:
        candidate_path = Path(str(target)).expanduser()
        if candidate_path.is_file():
            try:
                script = load_script_file(candidate_path)
            except Exception as exc:
                wrapped = _wrap_exception(exc)
                issue = {
                    "code": wrapped.code,
                    "message": wrapped.message,
                    "field": wrapped.field or "",
                    "hint": wrapped.hint or "",
                    "severity": "error",
                    "path": str(candidate_path),
                }
                data = {"ok": False, "path": str(candidate_path), "errors": [issue], "warnings": [], "issues": [issue]}
                lines = [pal.red("✗ ") + str(candidate_path), f"  {pal.bold('字段：')}{issue['field']}", f"  {pal.bold('原因：')}{issue['message']}", f"  {pal.bold('怎么改：')}{issue['hint']}"]
                return data, "\n".join(lines), 1
            script_path = str(candidate_path)
        else:
            script = _load_script(store, str(target), version=args.version, draft=bool(args.draft))
            script_path = str(store.script_path(script.id))
        errors, warnings = _lint_issues_for_script(script, path=script_path)
        data = {
            "ok": not errors,
            "routine_id": script.id,
            "version": script.version,
            "status": script.status,
            "path": script_path,
            "errors": errors,
            "warnings": warnings,
            "issues": errors + warnings,
        }
        lines = [
            f"{_fmt_bool(pal, not errors)} {pal.bold(script.id)} v{script.version} · {_status_badge(pal, script.status)} · {script_path}",
        ]
        for issue in errors + warnings:
            mark = pal.red("ERROR") if issue.get("severity") == "error" else pal.yellow("WARN ")
            lines.append(f"  {mark} {pal.cyan(issue.get('code', ''))} · 字段 {issue.get('field') or '-'}")
            lines.append(f"        原因：{issue.get('message', '')}")
            if issue.get("hint"):
                lines.append(f"        怎么改：{issue['hint']}")
        lines.append(pal.dim(f"汇总：{len(errors)} 条错误，{len(warnings)} 条警告"))
        return data, "\n".join(lines), 1 if errors else 0

    scan = store.scan()
    items: list[dict[str, Any]] = []
    all_errors: list[dict[str, Any]] = []
    all_warnings: list[dict[str, Any]] = []
    for script in scan.scripts:
        path = str(store.script_path(script.id))
        errors, warnings = _lint_issues_for_script(script, path=path)
        items.append(
            {
                "routine_id": script.id,
                "version": script.version,
                "status": script.status,
                "path": path,
                "ok": not errors,
                "errors": errors,
                "warnings": warnings,
            }
        )
        all_errors.extend(errors)
        all_warnings.extend(warnings)
    for err in scan.errors:
        issue = {
            "code": "SCHEMA_INVALID",
            "message": err.get("message", ""),
            "field": err.get("field", ""),
            "hint": err.get("hint", ""),
            "severity": "error",
            "path": err.get("path", ""),
            "routine_id": "",
        }
        all_errors.append(issue)
        items.append({"routine_id": "", "version": 0, "status": "invalid", "path": issue["path"], "ok": False, "errors": [issue], "warnings": []})
    data = {
        "items": items,
        "total": len(items),
        "error_count": len(all_errors),
        "warning_count": len(all_warnings),
        "issues": all_errors + all_warnings,
        "errors": all_errors,
        "warnings": all_warnings,
    }
    lines = [pal.bold(f"流程 lint（{root}）")]
    if not items:
        lines.append(pal.dim("  （目录为空：没有找到 *.yaml / *.json 流程脚本）"))
    for item in items:
        ok = bool(item["ok"])
        lines.append(
            f"  {_fmt_bool(pal, ok)} {pal.bold(item['routine_id'] or Path(item['path']).name)}"
            + (f" v{item['version']}" if item["version"] else "")
            + f" · {_status_badge(pal, item['status'])} · {len(item['errors'])} 错误 / {len(item['warnings'])} 警告"
        )
        for issue in item["errors"] + item["warnings"]:
            mark = pal.red("ERROR") if issue.get("severity") == "error" else pal.yellow("WARN ")
            lines.append(f"      {mark} {pal.cyan(issue.get('code', ''))} · 字段 {issue.get('field') or '-'}")
            lines.append(f"            原因：{issue.get('message', '')}")
            if issue.get("hint"):
                lines.append(f"            怎么改：{issue['hint']}")
    lines.append(pal.dim(f"汇总：{len(items)} 个脚本，{len(all_errors)} 条错误，{len(all_warnings)} 条警告"))
    if all_errors:
        lines.append(pal.dim("提示：修复后运行 `skydive-agent routine lint --all --json` 复检"))
    return data, "\n".join(lines), 1 if all_errors else 0


def _cmd_list(args: argparse.Namespace, cfg: AppConfig, color_enabled: bool) -> tuple[dict[str, Any], str]:
    from .routines.store import RoutineStore

    pal = _Palette(color_enabled)
    root = _root(args, cfg)
    store = RoutineStore(root)
    scan = store.scan()
    scripts = list(scan.scripts)
    status = getattr(args, "status", None)
    if status:
        scripts = [s for s in scripts if s.status == status]
    scripts.sort(key=lambda s: s.id)
    page, meta = _paginate(scripts, limit=args.limit, offset=args.offset, all_flag=bool(getattr(args, "all", False)))
    items = [
        {
            "id": s.id,
            "version": s.version,
            "status": s.status,
            "triggers": list(s.triggers),
            "steps": len(s.steps),
            "mode": s.mode,
            "path": str(store.script_path(s.id)),
        }
        for s in page
    ]
    data = {"items": items, **meta, "errors": scan.errors, "root": str(root)}
    lines = [pal.bold(f"流程列表（{root}）")]
    if not items:
        lines.append(pal.dim("  （没有匹配的流程脚本；用 `routine draft` / `routine compile` 生成草稿）"))
    else:
        rows = [[pal.cyan(i["id"]), f"v{i['version']}", _status_badge(pal, i["status"]), ", ".join(i["triggers"])[:40], i["steps"]] for i in items]
        lines.extend(_table(["ID", "版本", "状态", "触发词", "步骤"], rows, pal))
    if meta["next_cursor"]:
        lines.append(pal.dim(f"更多：加 --offset {meta['next_cursor']} 或 --all"))
    if scan.errors:
        lines.append(pal.yellow(f"警告：{len(scan.errors)} 个文件无法读取（`routine lint --all` 查看详情）"))
    return data, "\n".join(lines)


def _cmd_show(args: argparse.Namespace, cfg: AppConfig, color_enabled: bool) -> tuple[dict[str, Any], str]:
    from .routines.compiler import dry_run_plan
    from .routines.revision import list_proposals
    from .routines.store import RoutineStore, script_to_payload

    pal = _Palette(color_enabled)
    root = _root(args, cfg)
    store = RoutineStore(root)
    script = _load_script(store, args.routine_id, version=args.version, draft=bool(args.draft))
    payload = script_to_payload(script)
    plan, unresolved = dry_run_plan(script)
    revisions = store.read_revisions(script.id)
    proposals = [p.to_dict() for p in list_proposals(root, script.id)]
    data = {
        "routine_id": script.id,
        "path": str(store.script_path(script.id)),
        "script": payload,
        "plan": plan,
        "unresolved": unresolved,
        "revisions": revisions,
        "proposals": proposals,
    }
    lines = [
        f"{pal.bold(script.id)} v{script.version} · {_status_badge(pal, script.status)}",
        pal.dim(f"  路径：{store.script_path(script.id)}"),
        f"  触发词：{', '.join(script.triggers)}",
    ]
    if script.params:
        lines.append("  参数：")
        for name, spec in script.params.items():
            default = spec.get("default") if isinstance(spec, Mapping) else None
            extra = f"（默认 {default!r}）" if default is not None else ""
            lines.append(f"    - {name}{extra}: {spec}")
    lines.append(pal.bold("  Dry-run 计划："))
    for index, line in enumerate(plan, 1):
        lines.append(f"    {index}. {line}")
    if unresolved:
        lines.append(pal.red(f"  未解析变量：{', '.join(unresolved)}"))
    if revisions:
        lines.append(pal.bold(f"  最近修订（共 {len(revisions)} 条）："))
        for entry in revisions[-5:]:
            detail = entry.get("proposal_id") or entry.get("reason") or ""
            lines.append(pal.dim(f"    {entry.get('ts', '')} · {entry.get('actor', '')} · {entry.get('op', '')} {detail}"))
    if proposals:
        open_count = sum(1 for p in proposals if p.get("status") == "open")
        lines.append(pal.dim(f"  修订提案：共 {len(proposals)} 条（open {open_count} 条；`routine proposal list --routine {script.id}`）"))
    return data, "\n".join(lines)


def _cmd_revisions(args: argparse.Namespace, cfg: AppConfig, color_enabled: bool) -> tuple[dict[str, Any], str]:
    from .routines.store import RoutineStore

    pal = _Palette(color_enabled)
    store = RoutineStore(_root(args, cfg))
    entries = store.read_revisions(args.routine_id)
    total = len(entries)
    limit = args.limit or 50
    if limit < 1 or limit > 1000:
        raise RoutineCliError("USAGE_ERROR", f"--limit 超出范围：{limit}", field="limit", hint="允许范围 1–1000（默认 50）")
    page = entries[-limit:]
    data = {
        "routine_id": args.routine_id,
        "items": page,
        "total": total,
        "limit": limit,
        "offset": max(0, total - len(page)),
        "next_cursor": None,
    }
    lines = [pal.bold(f"修订审计 · {args.routine_id}（共 {total} 条，显示最近 {len(page)} 条）")]
    if not page:
        lines.append(pal.dim("  （暂无审计记录）"))
    else:
        rows = []
        for entry in page:
            detail = entry.get("proposal_id") or entry.get("reason") or ""
            version = ""
            if "to_version" in entry:
                version = f"v{entry.get('from_version', '?')} → v{entry['to_version']}"
            elif "version" in entry:
                version = f"v{entry['version']}"
            rows.append([entry.get("ts", ""), entry.get("actor", ""), entry.get("op", ""), version, str(detail)[:36]])
        lines.extend(_table(["时间", "操作者", "操作", "版本", "说明"], rows, pal))
    return data, "\n".join(lines)


# ---------------------------------------------------------------------------
# routine: run / test / verify
# ---------------------------------------------------------------------------


async def _live_run(script: Any, params: dict[str, Any], cfg: AppConfig, injection_rules: Sequence[Any] | None) -> dict[str, Any]:
    from .agent.runtime import SkyDiveRuntime
    from .audio.asr import MockASR
    from .routines.runner import RoutineRunner

    runtime = SkyDiveRuntime(cfg, asr=MockASR(), routine_scripts=[script], routine_injection_rules=list(injection_rules or []) or None)
    events: list[Any] = []
    runtime.on_event(events.append)
    goal = script.triggers[0] if script.triggers else script.id
    try:
        goal = goal.format(**params)
    except Exception:
        pass
    runner = RoutineRunner(
        runtime,
        script,
        goal=goal,
        params=params,
        scripts={script.id: script},
        injection_rules=list(injection_rules or []) or None,
    )
    try:
        result = await runner.run()
    finally:
        try:
            await runtime.aclose()
        except Exception:
            pass
    result = dict(result)
    result["events"] = [e.type for e in events]
    return result


def _cmd_run(args: argparse.Namespace, cfg: AppConfig, color_enabled: bool) -> tuple[dict[str, Any], str, int]:
    from .routines.compiler import dry_run_plan
    from .routines.inject import load_injection_file
    from .routines.store import RoutineStore

    pal = _Palette(color_enabled)
    root = _root(args, cfg)
    store = RoutineStore(root)
    script = _load_script(store, args.routine_id, version=args.version, draft=bool(args.draft))
    warnings: list[str] = []
    if script.status == "quarantined":
        warnings.append(
            f"流程 `{script.id}` 当前处于 quarantined（隔离）状态；显式运行仍会执行，但自动路由不会命中它"
        )
    explicit = _parse_params(getattr(args, "param", None))
    params = _merged_params(script, explicit)
    rules: list[Any] = []
    if getattr(args, "inject", None):
        rules = load_injection_file(args.inject)
        if not cfg.routines.test.allow_failure_injection:
            warnings.append(
                "已提供 --inject 规则，但 [routines.test] allow_failure_injection=false；规则将被忽略（不会注入）"
            )
    if args.dry_run:
        plan, unresolved = dry_run_plan(script, params)
        data = {
            "routine_id": script.id,
            "version": script.version,
            "status": script.status,
            "dry_run": True,
            "plan": plan,
            "unresolved": unresolved,
            "params": params,
            "warnings": warnings,
        }
        lines = [pal.bold(f"Dry-run · {script.id} v{script.version}（{script.status}）")]
        for warning in warnings:
            lines.append(pal.yellow(f"警告：{warning}"))
        for index, line in enumerate(plan, 1):
            lines.append(f"  {index}. {line}")
        if unresolved:
            lines.append(pal.red(f"未解析变量：{', '.join(unresolved)}"))
            lines.append(pal.dim("怎么改：在 params 中声明默认值，或用 --param name=value 传入"))
            return data, "\n".join(lines), 1
        lines.append(pal.dim("提示：去掉 --dry-run 执行真实回放"))
        return data, "\n".join(lines), 0

    result = asyncio.run(_live_run(script, params, cfg, rules or None))
    result["warnings"] = warnings
    result["quarantined"] = script.status == "quarantined"
    status = result.get("status")
    exit_code = 0
    if args.trial and status != "completed":
        exit_code = 1
    lines = [pal.bold(f"运行结果 · {script.id} v{script.version} → {status}")]
    for warning in warnings:
        lines.append(pal.yellow(f"警告：{warning}"))
    lines.append(f"  run_id：{result.get('run_id', '')}")
    lines.append(f"  steps_executed：{result.get('steps_executed', 0)} · llm_calls：{result.get('llm_calls', 0)} · elapsed_ms：{result.get('elapsed_ms', 0)}")
    if result.get("divergence_id"):
        lines.append(f"  divergence_id：{result['divergence_id']}")
    if result.get("reason"):
        lines.append(f"  reason：{result['reason']}（code={result.get('code', '')}）")
    if result.get("events"):
        lines.append(pal.dim("  事件：" + ", ".join(result["events"][:12])))
    if args.trial and status != "completed":
        lines.append(pal.red("--trial 要求本次运行 completed 且无 fallback；当前未满足"))
    return result, "\n".join(lines), exit_code


def _cmd_test(args: argparse.Namespace, cfg: AppConfig, color_enabled: bool) -> tuple[dict[str, Any], str, int]:
    from .routines import regression as reg
    from .routines.inject import load_injection_file
    from .routines.store import RoutineStore

    pal = _Palette(color_enabled)
    root = _root(args, cfg)
    store = RoutineStore(root)
    script = _load_script(store, args.routine_id, version=args.version, draft=bool(args.draft))
    warnings: list[str] = []
    test_cfg = dataclasses.replace(cfg.routines.test, live_tests=True) if getattr(args, "live", False) else cfg.routines.test
    all_cases = reg.discover_cases(root, script.id)
    selected = all_cases
    if getattr(args, "case", None):
        wanted = str(args.case)
        selected = [
            case
            for case in all_cases
            if case.id == wanted or case.id.split("__", 1)[-1] == wanted or case.id.endswith("__" + wanted)
        ]
        if not selected:
            available = ", ".join(c.id for c in all_cases) or "（无）"
            raise RoutineCliError(
                "NOT_FOUND",
                f"未找到回归用例 `{wanted}`（routine={script.id}）",
                field="case",
                hint=f"已有用例：{available}；用例位于 {root / 'tests' / script.id}/",
            )
    if not selected:
        raise RoutineCliError(
            "NOT_FOUND",
            f"流程 `{script.id}` 没有回归用例",
            field="tests",
            hint=f"在 {root / 'tests' / script.id}/ 下添加 fixture 用例（至少 happy；`routine test --help`）",
        )
    if getattr(args, "inject", None):
        rules = load_injection_file(args.inject)
        if not test_cfg.allow_failure_injection:
            warnings.append(
                "已提供 --inject 规则，但 [routines.test] allow_failure_injection=false；规则将被忽略（不会注入）"
            )
        raw_rules = _rules_to_raw(rules)
        for case in selected:
            case.inject = list(case.inject or []) + raw_rules
    result = reg.run_suite(
        selected,
        script,
        routines_root=root,
        test_cfg=test_cfg,
        max_llm_fallbacks=cfg.routines.max_llm_fallbacks,
    )
    if selected is not all_cases:
        result["coverage"] = reg.check_coverage(
            all_cases, script, max_llm_fallbacks=cfg.routines.max_llm_fallbacks
        )
    updated_golden: list[str] = []
    if getattr(args, "update_golden", False):
        result_by_id = {item["case_id"]: item for item in result["cases"]}
        reason = str(getattr(args, "reason", "") or "routine test --update-golden")
        for case in selected:
            if case.kind != "golden_trace":
                continue
            case_result = result_by_id.get(case.id)
            if case_result is None or case_result.get("status") != "pass":
                continue
            try:
                reg.update_golden(case, case_result, reason=reason)
            except reg.RegressionError as exc:
                raise RoutineCliError("CONFLICT", exc.message, field=exc.field or None, hint=exc.hint or None) from exc
            updated_golden.append(case.id)
        if not updated_golden:
            raise RoutineCliError(
                "CONFLICT",
                "--update-golden 只允许更新运行通过的 golden_trace 用例（当前没有可更新的用例）",
                field="kind",
                hint="fixture / live 的 expect 只能人工修改；确认用例 kind=golden_trace 且本次运行 completed 通过",
            )
    result["warnings"] = warnings
    result["updated_golden"] = updated_golden
    if getattr(args, "case", None):
        summary = result["summary"]
        exit_code = 0 if summary["failed"] == 0 and summary["errors"] == 0 and summary["passed"] > 0 else 1
    else:
        exit_code = reg.suite_exit_code(result)
    summary = result["summary"]
    lines = [
        pal.bold(f"回归测试 · {script.id} v{script.version}"),
        f"  汇总：{summary['passed']}/{summary['total']} 通过 · failed={summary['failed']} · errors={summary['errors']} · skipped={summary['skipped']}",
    ]
    for warning in warnings:
        lines.append(pal.yellow(f"警告：{warning}"))
    for item in result["cases"]:
        mark = {"pass": pal.green("✓"), "fail": pal.red("✗"), "error": pal.red("!"), "skipped": pal.yellow("-")}.get(item["status"], "?")
        lines.append(f"  {mark} {pal.bold(item['case_id'])} · {item['status']} · {item.get('duration_ms', 0)} ms")
        for diff in item.get("diff") or []:
            lines.append(f"      {diff.get('path')}: 期望 {diff.get('expected')!r}，实际 {diff.get('actual')!r}")
        if item.get("note"):
            lines.append(pal.dim(f"      {item['note']}"))
    coverage = result.get("coverage") or {}
    if not coverage.get("required_types_present", True):
        missing = coverage.get("missing") or []
        lines.append(pal.yellow("覆盖率缺失：" + ", ".join(str(m.get("type")) for m in missing)))
        for item in missing[:5]:
            lines.append(f"  - {item.get('type')}：{item.get('hint')}")
    if updated_golden:
        lines.append(pal.green(f"已更新 golden 用例：{', '.join(updated_golden)}"))
    if exit_code == 3:
        lines.append(pal.dim("退出码 3：用例已跑完，但缺少必需用例类型（补齐后重跑 `routine verify`）"))
    return result, "\n".join(lines), exit_code


def _cmd_verify(args: argparse.Namespace, cfg: AppConfig, color_enabled: bool) -> tuple[dict[str, Any], str, int]:
    from .routines import regression as reg
    from .routines.store import RoutineStore

    pal = _Palette(color_enabled)
    root = _root(args, cfg)
    store = RoutineStore(root)
    result = reg.run_verify(
        store,
        args.routine_id,
        version=args.version,
        draft=bool(args.draft),
        test_cfg=cfg.routines.test,
        max_llm_fallbacks=cfg.routines.max_llm_fallbacks,
    )
    exit_code = int(result.get("exit_code") or 0)
    lines = [
        pal.bold(f"门禁检查 · {result['routine_id']} v{result['version']}（{result['status']}）"),
    ]
    for gate in result["gates"]:
        ok = gate["status"] == "pass"
        lines.append(f"  {_fmt_bool(pal, ok)} {pal.bold(gate['name'])} · {gate['status']} · {gate.get('detail', '')}")
        for finding in gate.get("findings") or []:
            lines.append(f"      {pal.cyan(finding.get('code', ''))} · 字段 {finding.get('field') or finding.get('case') or '-'}")
            lines.append(f"        原因：{finding.get('message', '')}")
            if finding.get("hint"):
                lines.append(f"        怎么改：{finding['hint']}")
            if finding.get("template"):
                lines.append(pal.dim("        建议模板（写入 tests/<id>/<case>.yaml）："))
                from .routines.store import dump_yaml

                for tline in dump_yaml(finding["template"]).splitlines()[:8]:
                    lines.append(pal.dim("          " + tline))
    if result.get("passed"):
        lines.append(pal.green("全部门禁通过"))
    else:
        lines.append(pal.red("未通过门禁：" + ", ".join(result.get("failed_gates") or [])))
    return result, "\n".join(lines), exit_code


# ---------------------------------------------------------------------------
# routine: proposal / rollback / quarantine
# ---------------------------------------------------------------------------


def _cmd_proposal(args: argparse.Namespace, cfg: AppConfig, color_enabled: bool) -> tuple[dict[str, Any], str]:
    from .routines import revision as rev
    from .routines.divergence import find_record
    from .routines.store import RoutineStore

    pal = _Palette(color_enabled)
    root = _root(args, cfg)
    sub = getattr(args, "proposal_cmd", "")
    if sub == "list":
        proposals = rev.list_proposals(root, getattr(args, "routine", None), status=getattr(args, "status", None))
        page, meta = _paginate(proposals, limit=args.limit, offset=args.offset, all_flag=bool(getattr(args, "all", False)))
        items = []
        for p in page:
            d = p.to_dict()
            d["path"] = str(rev.proposal_path(root, p.routine_id, p.proposal_id))
            items.append(d)
        data = {"items": items, **meta}
        lines = [pal.bold(f"修订提案（{root}）")]
        if not items:
            lines.append(pal.dim("  （没有匹配的提案；用 `routine proposal create` 或 `from-divergence` 生成）"))
        else:
            rows = [
                [
                    pal.cyan(p["proposal_id"]),
                    p["routine_id"],
                    f"v{p['base_version']}→v{p['target_version']}",
                    p["status"],
                    p["risk"],
                    p["source"],
                    str(p.get("summary", ""))[:32],
                ]
                for p in items
            ]
            lines.extend(_table(["提案", "流程", "版本", "状态", "风险", "来源", "摘要"], rows, pal))
        if meta["next_cursor"]:
            lines.append(pal.dim(f"更多：加 --offset {meta['next_cursor']}"))
        return data, "\n".join(lines)
    if sub == "show":
        proposal = rev.load_proposal(root, args.proposal_id)
        path = rev.find_proposal_path(root, args.proposal_id)
        data = {"proposal": proposal.to_dict(), "path": str(path)}
        lines = [
            f"{pal.bold(proposal.proposal_id)} · {proposal.routine_id} · {proposal.status} · 风险 {proposal.risk}",
            pal.dim(f"  路径：{path}"),
            f"  版本：v{proposal.base_version} → v{proposal.target_version} · 来源：{proposal.source} · 提出者：{proposal.proposed_by}",
            f"  摘要：{proposal.summary}",
            pal.bold("  改动："),
        ]
        for index, change in enumerate(proposal.changes, 1):
            lines.append(f"    {index}. {change.get('op')} {change.get('path')}")
            if "before" in change:
                lines.append(f"       before: {json.dumps(change['before'], ensure_ascii=False)}")
            if "after" in change:
                lines.append(f"       after:  {json.dumps(change['after'], ensure_ascii=False)}")
            if change.get("reason"):
                lines.append(pal.dim(f"       reason: {change['reason']}"))
        lines.append(pal.bold("  门禁："))
        for name in rev.GATE_NAMES:
            status = (proposal.gates or {}).get(name)
            lines.append(f"    {name}: {status if status is not None else '未运行'}")
        decision = proposal.decision or {}
        if decision.get("actor"):
            lines.append(pal.dim(f"  决策：{decision.get('actor')} · {decision.get('ts')} · {decision.get('note') or ''}"))
        if proposal.divergence_refs:
            lines.append(pal.dim(f"  关联分叉：{', '.join(proposal.divergence_refs)}"))
        return data, "\n".join(lines)
    if sub == "create":
        changes = _parse_change_args(getattr(args, "change", None))
        meta: dict[str, Any] = {}
        if getattr(args, "file", None):
            file_changes, meta = _changes_from_file(args.file)
            changes.extend(file_changes)
        if not changes:
            raise RoutineCliError(
                "USAGE_ERROR",
                "需要至少一条改动：--change '<json>' 或 --file <changes.yaml>",
                field="changes",
                hint='示例：`routine proposal create calc-open --change \'{"path":"steps[1].timeout_ms","op":"replace","after":5000}\'`',
            )
        proposal = rev.create_proposal(
            root,
            args.routine_id,
            changes=changes,
            source=str(getattr(args, "source", None) or meta.get("source") or "manual"),
            summary=str(getattr(args, "summary", None) or meta.get("summary") or ""),
            proposed_by=str(getattr(args, "proposed_by", None) or meta.get("proposed_by") or "human"),
        )
        path = rev.find_proposal_path(root, proposal.proposal_id)
        data = {"proposal": proposal.to_dict(), "path": str(path)}
        lines = [
            pal.green(f"✓ 已创建提案 {proposal.proposal_id}（{proposal.status} · 风险 {proposal.risk}）"),
            f"  {proposal.routine_id}: v{proposal.base_version} → v{proposal.target_version}",
            pal.dim(f"  路径：{path}"),
            pal.dim(f"  下一步：`routine proposal approve {proposal.proposal_id}`（high 风险需 --confirm-high-risk）"),
        ]
        return data, "\n".join(lines)
    if sub == "from-divergence":
        session_dir = _session_dir(args, cfg)
        record = find_record(session_dir, args.divergence_id)
        changes = _parse_change_args(getattr(args, "change", None)) or None
        proposal = rev.propose_from_divergence(
            root,
            args.routine_id,
            record,
            changes=changes,
        )
        path = rev.find_proposal_path(root, proposal.proposal_id)
        data = {"proposal": proposal.to_dict(), "path": str(path)}
        lines = [
            pal.green(f"✓ 已根据分叉记录 {args.divergence_id} 生成提案 {proposal.proposal_id}（风险 {proposal.risk}）"),
            f"  {proposal.routine_id}: v{proposal.base_version} → v{proposal.target_version}",
            pal.dim(f"  路径：{path}"),
            pal.dim(f"  下一步：`routine proposal show {proposal.proposal_id}` 审核后 approve"),
        ]
        return data, "\n".join(lines)
    if sub == "approve":
        note = str(getattr(args, "note", None) or "")
        if getattr(args, "reinstate", False) and not note:
            note = "reinstate"
        result = rev.approve_proposal(
            root,
            args.proposal_id,
            actor=str(getattr(args, "actor", None) or "cli"),
            confirm_high_risk=bool(getattr(args, "confirm_high_risk", False)),
            note=note,
            apply=not bool(getattr(args, "no_apply", False)),
            test_cfg=cfg.routines.test,
            max_llm_fallbacks=cfg.routines.max_llm_fallbacks,
        )
        proposal = result["proposal"]
        data = result
        lines = [
            pal.green(
                f"✓ 提案 {proposal['proposal_id']} 已批准"
                + (f"并应用为 v{result.get('version')}" if result.get("applied") else "（未应用：--no-apply）")
            ),
            f"  流程：{proposal['routine_id']} · 风险：{proposal['risk']}",
        ]
        for gate in rev.GATE_NAMES:
            status = (proposal.get("gates") or {}).get(gate)
            if status is not None:
                lines.append(f"  {gate}: {status}")
        if result.get("applied"):
            lines.append(pal.dim(f"  新版本文件：{result.get('script_path')} · sha256：{str(result.get('sha256', ''))[:12]}…"))
            if proposal.get("routine_id"):
                lines.append(pal.dim(f"  提示：Router 下一次加载会命中新版本；`routine show {proposal['routine_id']}` 可查看"))
        return data, "\n".join(lines)
    if sub == "reject":
        proposal = rev.reject_proposal(
            root,
            args.proposal_id,
            actor=str(getattr(args, "actor", None) or "cli"),
            note=str(getattr(args, "reason", None) or getattr(args, "note", None) or ""),
        )
        data = {"proposal": proposal.to_dict()}
        lines = [
            pal.yellow(f"已拒绝提案 {proposal.proposal_id}"),
            pal.dim(f"  原因：{proposal.decision.get('note') or '（未填写）'}"),
        ]
        return data, "\n".join(lines)
    raise RoutineCliError(
        "USAGE_ERROR",
        f"未知的 proposal 子命令：{sub}",
        hint="可用：list | show | create | from-divergence | approve | reject",
    )


def _cmd_rollback(args: argparse.Namespace, cfg: AppConfig, color_enabled: bool) -> tuple[dict[str, Any], str]:
    from .routines import revision as rev

    pal = _Palette(color_enabled)
    root = _root(args, cfg)
    if args.apply and args.dry_run:
        raise RoutineCliError("USAGE_ERROR", "--apply 与 --dry-run 互斥", field="apply", hint="先默认预览，再加 `--apply --yes` 执行")
    if not args.apply:
        plan = rev.rollback_plan(root, args.routine_id, args.to)
        data = {**{k: v for k, v in plan.items() if k != "payload"}, "dry_run": True, "applied": False}
        lines = [
            pal.bold(f"回滚预演（未修改任何文件）· {args.routine_id}"),
            f"  当前版本：v{plan['from_version']} → 目标历史版本：v{plan['to_version']} → 将生成新版本：v{plan['new_version']}",
            pal.dim(f"  目标指纹：{plan['target_sha256'][:12]}… · 当前指纹：{plan['current_sha256'][:12]}…"),
        ]
        if plan["lint_errors"]:
            lines.append(pal.red(f"  lint 预检：{len(plan['lint_errors'])} 条错误（回滚会被拒绝）"))
            for issue in plan["lint_errors"]:
                lines.append(f"    - {issue.get('field')}: {issue.get('message')}（{issue.get('hint')}）")
        else:
            lines.append(pal.green("  lint 预检：通过"))
        lines.append(pal.dim(f"  执行：`skydive-agent routine rollback {args.routine_id} --to {args.to} --apply --yes`"))
        return data, "\n".join(lines)
    if not args.yes:
        raise RoutineCliError(
            "NEEDS_CONFIRM",
            "执行回滚需要 --yes 确认（默认只预览，不会修改文件）",
            field="yes",
            hint=f"先预览：`routine rollback {args.routine_id} --to {args.to}`；确认后加 `--apply --yes`",
        )
    result = rev.rollback_routine(
        root,
        args.routine_id,
        args.to,
        actor=str(getattr(args, "actor", None) or "cli"),
        test_cfg=cfg.routines.test,
        max_llm_fallbacks=cfg.routines.max_llm_fallbacks,
    )
    data = {**result, "applied": True, "dry_run": False}
    lines = [
        pal.green(f"✓ 回滚完成：{args.routine_id} 从 v{result['from_version']} 回滚为 v{result['new_version']}（内容 = v{result['to_version']}）"),
        pal.dim(f"  文件：{result['script_path']}"),
        pal.dim(f"  归档：{', '.join(result.get('archived') or []) or '（无）'}"),
        pal.dim("  已追加 revisions.jsonl 审计（op=rollback）"),
    ]
    return data, "\n".join(lines)


def _cmd_quarantine(args: argparse.Namespace, cfg: AppConfig, color_enabled: bool) -> tuple[dict[str, Any], str]:
    from .routines import revision as rev
    from .routines.store import RoutineStore

    pal = _Palette(color_enabled)
    root = _root(args, cfg)
    store = RoutineStore(root)
    sub = getattr(args, "quarantine_cmd", "")
    if sub == "status":
        rid = getattr(args, "routine_id", None)
        if rid:
            script = _load_script(store, rid)
            state = rev.load_run_state(root, rid)
            data = {
                "routine_id": script.id,
                "version": script.version,
                "status": script.status,
                "run_state": state,
            }
            lines = [
                f"{pal.bold(script.id)} v{script.version} · {_status_badge(pal, script.status)}",
                f"  连续失败：{state['consecutive_failures']} · 最近窗口 fallback 率：{state['fallback_rate']:.0%}（窗口 {len(state['recent'])} 次）",
            ]
            if script.status == "quarantined":
                lines.append(pal.yellow(f"  恢复：`routine quarantine lift {script.id} --reason \"回归已通过\"`（需 lint + 回归全过）"))
            return data, "\n".join(lines)
        scripts = store.list_scripts(status="quarantined")
        page, meta = _paginate(scripts, limit=args.limit, offset=args.offset, all_flag=bool(getattr(args, "all", False)))
        items = [
            {
                "routine_id": s.id,
                "version": s.version,
                "status": s.status,
                "run_state": rev.load_run_state(root, s.id),
            }
            for s in page
        ]
        data = {"items": items, **meta}
        lines = [pal.bold(f"隔离中的流程（{len(scripts)} 个）")]
        if not items:
            lines.append(pal.dim("  （当前没有 quarantined 流程）"))
        else:
            rows = [
                [
                    pal.cyan(i["routine_id"]),
                    f"v{i['version']}",
                    i["run_state"]["consecutive_failures"],
                    f"{i['run_state']['fallback_rate']:.0%}",
                ]
                for i in items
            ]
            lines.extend(_table(["ID", "版本", "连续失败", "fallback 率"], rows, pal))
            lines.append(pal.dim("处置：`routine verify <id>` → `routine proposal ...` 或 `routine quarantine lift <id>`"))
        return data, "\n".join(lines)
    if sub == "lift":
        result = rev.reinstate_routine(
            root,
            args.routine_id,
            actor=str(getattr(args, "actor", None) or "cli"),
            reason=str(getattr(args, "reason", None) or ""),
            test_cfg=cfg.routines.test,
            max_llm_fallbacks=cfg.routines.max_llm_fallbacks,
        )
        data = result
        lines = [
            pal.green(f"✓ 已恢复流程 {result['routine_id']} 为 verified"),
            pal.dim(f"  审计：{json.dumps(result.get('revision') or {}, ensure_ascii=False)}"),
        ]
        return data, "\n".join(lines)
    raise RoutineCliError("USAGE_ERROR", f"未知的 quarantine 子命令：{sub}", hint="可用：status | lift")


# ---------------------------------------------------------------------------
# routine: draft / compile / export / import
# ---------------------------------------------------------------------------


def _cmd_draft(args: argparse.Namespace, cfg: AppConfig, color_enabled: bool) -> tuple[dict[str, Any], str]:
    from .routines.lint import lint_script
    from .routines.schema import parse_script
    from .routines.store import dump_yaml

    pal = _Palette(color_enabled)
    session = str(args.session)
    session_dir = Path(session).expanduser()
    if not session_dir.is_dir():
        session_dir = Path(str(cfg.context.runs_dir)).expanduser() / session
    events_path = session_dir / "events.jsonl"
    if not events_path.is_file():
        raise RoutineCliError(
            "NOT_FOUND",
            f"会话事件文件不存在：{events_path}",
            path=str(events_path),
            hint="确认 --session 是会话 id 或会话目录（包含 events.jsonl）；可加 --runs-dir 覆盖根目录",
        )
    since_ts = _parse_time_bound(getattr(args, "since", None))
    until_ts = _parse_time_bound(getattr(args, "until", None))
    steps: list[dict[str, Any]] = []
    skipped = 0
    for line_no, raw in enumerate(events_path.read_text(encoding="utf-8").splitlines(), 1):
        if not raw.strip():
            continue
        try:
            event = json.loads(raw)
        except ValueError:
            skipped += 1
            continue
        if not isinstance(event, Mapping) or event.get("kind") != "action.emit":
            continue
        ts = float(event.get("ts") or 0.0)
        if since_ts is not None and ts < since_ts:
            continue
        if until_ts is not None and ts > until_ts:
            continue
        verb = str(event.get("verb") or "").strip()
        args_raw = event.get("args")
        if not verb:
            raw_cmd = str(event.get("raw") or "").strip()
            parts = raw_cmd.split(" ", 1)
            verb = parts[0] if parts else ""
            args_raw = {}
            if len(parts) > 1:
                try:
                    args_raw = json.loads(parts[1])
                except Exception:
                    args_raw = {}
        if not verb:
            continue
        steps.append({"kind": "action", "action": verb, "args": dict(args_raw) if isinstance(args_raw, Mapping) else {}})
    if not steps:
        raise RoutineCliError(
            "NOT_FOUND",
            f"会话 {session_dir} 在指定时间范围内没有 action.emit 事件",
            path=str(events_path),
            hint="放宽 --since/--until 时间范围；或确认该会话确实执行过动作（events.jsonl 中 kind=action.emit）",
        )
    name = str(getattr(args, "name", None) or f"draft-{session_dir.name}")
    routine_id = re.sub(r"[^a-z0-9-]+", "-", name.lower()).strip("-") or "draft-routine"
    trigger = str(getattr(args, "trigger", None) or name).strip() or routine_id
    payload = {
        "schema": "routine.script/v1",
        "id": routine_id,
        "version": 1,
        "status": "draft",
        "triggers": [trigger],
        "params": {},
        "steps": steps,
        "on_failure": {"mode": "escalate"},
        "mode": "task",
        "origin": {"source_session": session_dir.name, "event_count": len(steps)},
    }
    script = parse_script(payload)
    report = lint_script(script)
    yaml_text = dump_yaml(payload)
    out_path = getattr(args, "out", None)
    written = ""
    if out_path:
        target = Path(str(out_path)).expanduser()
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(yaml_text, encoding="utf-8")
        written = str(target)
    data = {
        "routine_id": routine_id,
        "session": str(session_dir),
        "steps": steps,
        "step_count": len(steps),
        "skipped_lines": skipped,
        "payload": payload,
        "yaml": yaml_text,
        "out": written,
        "lint_warnings": [f.to_dict() for f in report.warnings],
    }
    lines = [
        pal.green(f"✓ 已从会话生成草稿 {routine_id}（{len(steps)} 步）"),
        pal.dim(f"  来源：{events_path}"),
    ]
    for warning in report.warnings:
        lines.append(pal.yellow(f"  lint 警告：{warning.message}（{warning.field}）"))
    if written:
        lines.append(pal.dim(f"  已写入：{written}"))
    else:
        lines.append(yaml_text)
    return data, "\n".join(lines)


def _cmd_compile(args: argparse.Namespace, cfg: AppConfig, color_enabled: bool) -> tuple[dict[str, Any], str, int]:
    from .routines import compiler as comp
    from .routines.store import RoutineStore, dump_yaml

    pal = _Palette(color_enabled)
    payload = _parse_json_or_yaml_file(args.candidate, field="candidate")
    if not isinstance(payload, Mapping):
        raise RoutineCliError("SCHEMA_INVALID", "候选草稿必须是对象", path=args.candidate, field="candidate", hint="传入 routine.candidate/v1 或 routine.script/v1 文件")
    root = _root(args, cfg)
    out_override = getattr(args, "out", None)
    out_dir = root
    if out_override:
        out_path = Path(str(out_override)).expanduser()
        out_dir = out_path if out_path.suffix == "" else out_path.parent
    if payload.get("schema") == "routine.script/v1":
        from .routines.lint import lint_script
        from .routines.schema import parse_script

        script = parse_script(payload)
        report = lint_script(script)
        errors = [f.to_dict() for f in report.errors]
        gates = [
            {"name": "lint", "status": "pass" if not errors else "fail", "detail": f"{len(errors)} 条错误" if errors else "通过", "findings": errors}
        ]
        if errors:
            data = {"routine_id": script.id, "version": script.version, "gates": gates, "verified": False, "written": None}
            lines = [pal.red(f"✗ {script.id} 未通过 lint（{len(errors)} 条错误）")]
            for issue in errors:
                lines.append(f"  - {issue.get('field')}: {issue.get('message')}（{issue.get('hint')}）")
            return data, "\n".join(lines), 1
        store = RoutineStore(out_dir)
        saved = store.save(payload, archive=True)
        data = {"routine_id": script.id, "version": script.version, "gates": gates, "verified": script.status == "verified", "written": saved}
        lines = [
            pal.green(f"✓ 已写入 {script.id} v{script.version}（{saved.get('status')}）"),
            pal.dim(f"  文件：{saved.get('path')}"),
            pal.dim(f"  归档：{', '.join(saved.get('archived') or []) or '（无）'}"),
        ]
        return data, "\n".join(lines), 0
    result = comp.compile_candidate(
        payload,
        routine_id=getattr(args, "id", None),
        reviewer=getattr(args, "reviewer", None),
        confirm_high_risk=bool(getattr(args, "confirm_high_risk", False)),
        risk=str(getattr(args, "risk", None) or "low"),
    )
    data = result.to_dict()
    data["published"] = None
    if result.verified:
        data["published"] = comp.publish_result(result, out_dir=out_dir, actor=getattr(args, "reviewer", None) or "cli")
    lines = [pal.bold(f"编译门禁 · {result.routine_id} v{result.version}（风险 {result.risk}）")]
    for gate in result.gates:
        ok = gate.passed
        lines.append(f"  {_fmt_bool(pal, ok)} {pal.bold(gate.name)} · {gate.status} · {gate.detail}")
        for finding in gate.findings or []:
            lines.append(f"      {finding}")
    if result.skipped_steps:
        lines.append(pal.yellow(f"  跳过无法编译的步骤：{', '.join(result.skipped_steps)}"))
    if result.verified:
        pub = data["published"]
        lines.append(pal.green(f"✓ 已发布为 verified：{pub['script_path']}"))
        lines.append(pal.dim(f"  用例：{', '.join(pub.get('case_paths') or []) or '（无）'}"))
        return data, "\n".join(lines), 0
    failed = [g.name for g in result.gates if not g.passed]
    lines.append(pal.red("未通过全部门禁：" + ", ".join(failed)))
    lines.append(pal.dim("怎么改：补齐失败门禁；human_review 需 `--reviewer <name>`，high 风险还需 `--confirm-high-risk`"))
    return data, "\n".join(lines), 1


def _cmd_export(args: argparse.Namespace, cfg: AppConfig, color_enabled: bool) -> tuple[dict[str, Any], str]:
    from .routines import regression as reg
    from .routines import revision as rev
    from .routines.store import RoutineStore, script_to_payload

    pal = _Palette(color_enabled)
    root = _root(args, cfg)
    store = RoutineStore(root)
    script = _load_script(store, args.routine_id, version=getattr(args, "version", None), draft=bool(getattr(args, "draft", False)))
    history: list[dict[str, str]] = []
    history_dir = root / ".history" / script.id
    if history_dir.is_dir():
        for path in sorted(history_dir.iterdir()):
            if path.is_file() and path.suffix in (".yaml", ".json"):
                history.append({"name": path.name, "text": path.read_text(encoding="utf-8")})
    proposals = [p.to_dict() for p in rev.list_proposals(root, script.id)]
    cases = [dict(case.raw) for case in reg.discover_cases(root, script.id)]
    bundle = {
        "schema": BUNDLE_SCHEMA,
        "exported_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "routine_id": script.id,
        "version": script.version,
        "script": script_to_payload(script),
        "history": history,
        "revisions": store.read_revisions(script.id),
        "proposals": proposals,
        "tests": cases,
    }
    text = json.dumps(bundle, ensure_ascii=False, indent=2) + "\n"
    out_arg = str(args.file)
    if out_arg == "-":
        data = {"routine_id": script.id, "version": script.version, "bundle": bundle, "content": text, "out": "-"}
        return data, text
    out_path = Path(out_arg).expanduser()
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(text, encoding="utf-8")
    data = {
        "routine_id": script.id,
        "version": script.version,
        "out": str(out_path),
        "counts": {
            "history": len(history),
            "revisions": len(bundle["revisions"]),
            "proposals": len(proposals),
            "tests": len(cases),
        },
    }
    lines = [
        pal.green(f"✓ 已导出流程包 {script.id} v{script.version}"),
        f"  文件：{out_path}",
        pal.dim(
            f"  内容：history {len(history)} · revisions {len(bundle['revisions'])} · proposals {len(proposals)} · tests {len(cases)}"
        ),
    ]
    return data, "\n".join(lines)


def _cmd_import(args: argparse.Namespace, cfg: AppConfig, color_enabled: bool) -> tuple[dict[str, Any], str, int]:
    from .routines import regression as reg
    from .routines import revision as rev
    from .routines.schema import parse_script
    from .routines.store import RoutineStore, script_sha256, script_to_payload

    pal = _Palette(color_enabled)
    if args.apply and args.dry_run:
        raise RoutineCliError("USAGE_ERROR", "--apply 与 --dry-run 互斥", field="apply", hint="默认就是预览；确认后加 `--apply`（冲突还需 `--merge`）")
    root = _root(args, cfg)
    store = RoutineStore(root)
    bundle = _parse_json_or_yaml_file(args.file, field="file")
    if not isinstance(bundle, Mapping) or bundle.get("schema") != BUNDLE_SCHEMA:
        raise RoutineCliError(
            "SCHEMA_INVALID",
            f"流程包 schema 必须为 {BUNDLE_SCHEMA!r}",
            path=args.file,
            field="schema",
            hint="使用 `routine export <id> <file>` 生成的流程包",
        )
    script_payload = bundle.get("script")
    if not isinstance(script_payload, Mapping):
        raise RoutineCliError("SCHEMA_INVALID", "流程包缺少 script 对象", path=args.file, field="script", hint="重新导出流程包")
    parsed = parse_script(script_payload)
    incoming_sha = script_sha256(script_to_payload(parsed))
    rid = parsed.id
    existing = None
    existing_path = store.script_path(rid)
    if existing_path.is_file():
        try:
            existing = store.load(rid)
        except Exception:
            existing = None
    conflict = False
    action = "add"
    if existing is not None:
        existing_sha = script_sha256(script_to_payload(existing))
        if existing_sha == incoming_sha:
            action = "identical"
        elif parsed.version > existing.version:
            action = "upgrade"
            conflict = True
        else:
            action = "conflict"
            conflict = True
    counts = {
        "tests": len(bundle.get("tests") or []),
        "proposals": len(bundle.get("proposals") or []),
        "history": len(bundle.get("history") or []),
        "revisions": len(bundle.get("revisions") or []),
    }
    data: dict[str, Any] = {
        "routine_id": rid,
        "version": parsed.version,
        "existing_version": existing.version if existing is not None else None,
        "action": action,
        "conflict": conflict,
        "merge": bool(args.merge),
        "dry_run": not bool(args.apply),
        "applied": False,
        "counts": counts,
        "source": str(Path(args.file).expanduser()),
        "target": str(root),
    }
    lines = [pal.bold(f"流程导入预览 · {rid} v{parsed.version} ← {args.file}")]
    lines.append(f"  动作：{action}" + (f"（现有 v{existing.version}）" if existing is not None else "（新增）"))
    lines.append(pal.dim(f"  附带：tests {counts['tests']} · proposals {counts['proposals']} · history {counts['history']} · revisions {counts['revisions']}"))
    if conflict and not args.merge:
        data["dry_run"] = not bool(args.apply)
        lines.append(pal.yellow("  存在冲突：目标已有不同内容的流程；直接导入会退出码 3"))
        lines.append(pal.dim("  怎么改：加 `--merge` 允许按版本升级覆盖（仅当包内版本更高）；或先导出备份"))
        return data, "\n".join(lines), 3
    if action == "conflict":
        lines.append(pal.red(f"  无法导入：包内 v{parsed.version} 不高于现有 v{existing.version if existing else '?'}，且内容不同"))
        lines.append(pal.dim("  怎么改：在源机器上先升版并重新导出；不要用旧版本覆盖新版本"))
        return data, "\n".join(lines), 3
    if not args.apply:
        lines.append(pal.dim("  预演完成（未写入）：确认后加 `--apply`（冲突需同时 --merge）"))
        return data, "\n".join(lines), 0
    # apply
    saved = None
    if action in ("add", "upgrade"):
        saved = store.save(dict(script_payload), archive=True)
        data["script_path"] = saved["path"]
        data["script_sha256"] = saved["sha256"]
    tests_dir = root / "tests" / rid
    written_tests: list[str] = []
    for case_raw in bundle.get("tests") or []:
        if not isinstance(case_raw, Mapping):
            continue
        case_payload = dict(case_raw)
        case_payload.setdefault("routine_id", rid)
        try:
            case = reg.parse_case(case_payload)
        except reg.RegressionError:
            continue
        tests_dir.mkdir(parents=True, exist_ok=True)
        target = tests_dir / f"{case.id}.json"
        target.write_text(json.dumps(case_payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        written_tests.append(str(target))
    written_proposals: list[str] = []
    for proposal_raw in bundle.get("proposals") or []:
        if not isinstance(proposal_raw, Mapping):
            continue
        try:
            prop = rev.RevisionProposal.from_dict(proposal_raw)
        except rev.RevisionError:
            continue
        if prop.routine_id != rid:
            continue
        target = rev.proposal_path(root, rid, prop.proposal_id)
        if not target.exists():
            rev.save_proposal(root, prop)
            written_proposals.append(str(target))
    history_dir = root / ".history" / rid
    for entry in bundle.get("history") or []:
        if not isinstance(entry, Mapping):
            continue
        name = Path(str(entry.get("name") or "")).name
        if not name or not (name.startswith("v") and (name.endswith(".yaml") or name.endswith(".json"))):
            continue
        history_dir.mkdir(parents=True, exist_ok=True)
        target = history_dir / name
        if not target.exists():
            target.write_text(str(entry.get("text") or ""), encoding="utf-8")
    existing_revisions = store.read_revisions(rid)
    seen = {(e.get("ts"), e.get("op"), e.get("proposal_id")) for e in existing_revisions}
    for entry in bundle.get("revisions") or []:
        if not isinstance(entry, Mapping):
            continue
        key = (entry.get("ts"), entry.get("op"), entry.get("proposal_id"))
        if key in seen:
            continue
        store.append_revision(rid, dict(entry))
        seen.add(key)
    data.update(
        {
            "applied": True,
            "dry_run": False,
            "written_tests": written_tests,
            "written_proposals": written_proposals,
        }
    )
    lines = [
        pal.green(f"✓ 已导入流程 {rid} v{parsed.version}（{action}）"),
        pal.dim(f"  脚本：{data.get('script_path') or existing_path}"),
        pal.dim(f"  用例 {len(written_tests)} · 提案 {len(written_proposals)}"),
    ]
    return data, "\n".join(lines), 0


# ---------------------------------------------------------------------------
# divergence group
# ---------------------------------------------------------------------------


def _referenced_divergence_ids(root: Path) -> set[str]:
    from .routines import revision as rev

    found: set[str] = set()
    pattern = re.compile(r"div_[A-Za-z0-9_]+")
    tests_dir = root / "tests"
    if tests_dir.is_dir():
        for path in tests_dir.rglob("*"):
            if path.is_file() and path.suffix in (".yaml", ".json", ".yml"):
                try:
                    text = path.read_text(encoding="utf-8")
                except OSError:
                    continue
                found.update(pattern.findall(text))
    try:
        for proposal in rev.list_proposals(root):
            found.update(str(ref) for ref in proposal.divergence_refs if str(ref))
    except Exception:
        pass
    return found


def _cmd_divergence(args: argparse.Namespace, cfg: AppConfig, color_enabled: bool) -> tuple[dict[str, Any], str, int]:
    from .routines import divergence as div

    pal = _Palette(color_enabled)
    sub = getattr(args, "div_cmd", "")
    session_dir = _session_dir(args, cfg)
    if sub == "list":
        records = div.list_records(session_dir)
        routine_filter = getattr(args, "routine", None)
        code_filter = getattr(args, "code", None)
        since_ts = _parse_time_bound(getattr(args, "since", None))
        filtered: list[dict[str, Any]] = []
        for record in records:
            if routine_filter and str((record.get("routine") or {}).get("id") or "") != str(routine_filter):
                continue
            failure = record.get("failure") or {}
            if code_filter and str(failure.get("code") or "") != str(code_filter):
                continue
            if since_ts is not None and float(record.get("ts") or 0.0) < since_ts:
                continue
            filtered.append(record)
        page, meta = _paginate(filtered, limit=args.limit, offset=args.offset, default_limit=20)
        items = []
        for record in page:
            resolution = record.get("resolution") or {}
            items.append(
                {
                    "divergence_id": record.get("divergence_id"),
                    "ts_str": record.get("ts_str"),
                    "routine_id": (record.get("routine") or {}).get("id"),
                    "version": (record.get("routine") or {}).get("version"),
                    "code": (record.get("failure") or {}).get("code"),
                    "step": (record.get("failure") or {}).get("step"),
                    "path": resolution.get("path"),
                    "recovered": resolution.get("recovered"),
                    "reviewed": bool(record.get("review")),
                }
            )
        data = {"items": items, **meta, "session_dir": str(session_dir)}
        lines = [pal.bold(f"分叉记录（{session_dir}）")]
        if not items:
            lines.append(pal.dim("  （没有匹配的分叉记录）"))
        else:
            rows = [
                [
                    pal.cyan(i["divergence_id"]),
                    i["ts_str"] or "",
                    i["routine_id"] or "",
                    i["code"] or "",
                    i["step"],
                    i["path"] or "",
                    "✓" if i["recovered"] else ("已处理" if i["reviewed"] else ""),
                ]
                for i in items
            ]
            lines.extend(_table(["分叉 ID", "时间", "流程", "失败码", "步", "路径", "状态"], rows, pal))
        if meta["next_cursor"]:
            lines.append(pal.dim(f"更多：加 --offset {meta['next_cursor']}"))
        return data, "\n".join(lines), 0
    if sub == "show":
        record = div.find_record(session_dir, args.divergence_id)
        data = {"record": record, "session_dir": str(session_dir)}
        routine = record.get("routine") or {}
        failure = record.get("failure") or {}
        resolution = record.get("resolution") or {}
        lines = [
            pal.bold(f"{record.get('divergence_id')} · {record.get('ts_str')}"),
            f"  流程：{routine.get('id')} v{routine.get('version')}（{routine.get('status')}） · sha256 {str(routine.get('script_sha256', ''))[:12]}…",
            f"  run_id：{record.get('run_id')} · session：{record.get('session_id')}",
            f"  失败：{failure.get('code')} @ step {failure.get('step')}（{failure.get('step_kind')}）",
            f"  原因：{failure.get('message')}",
            f"  路径：{resolution.get('path')} · llm_outcome={resolution.get('llm_outcome')} · recovered={resolution.get('recovered')}",
        ]
        if resolution.get("after_actions"):
            lines.append(f"  兜底动作：{', '.join(str(a) for a in resolution['after_actions'])}")
        redaction = record.get("redaction") or {}
        if redaction.get("applied"):
            lines.append(pal.dim(f"  脱敏字段：{', '.join(redaction.get('fields') or [])}"))
        review = record.get("review") or {}
        if review.get("resolved"):
            lines.append(pal.green(f"  已处理：{review.get('note') or '（无备注）'} · {review.get('actor')} · {review.get('ts')}"))
        return data, "\n".join(lines), 0
    if sub == "resolve":
        record = div.annotate_record(
            session_dir,
            args.divergence_id,
            note=str(getattr(args, "note", None) or ""),
            actor=str(getattr(args, "actor", None) or "cli"),
        )
        data = {"record": record, "session_dir": str(session_dir)}
        lines = [
            pal.green(f"✓ 已标记分叉记录 {args.divergence_id} 为已处理（记录保留，不删除）"),
            pal.dim(f"  备注：{record['review'].get('note') or '（无）'}"),
        ]
        return data, "\n".join(lines), 0
    if sub == "export":
        records = div.list_records(session_dir)
        since_ts = _parse_time_bound(getattr(args, "since", None))
        until_ts = _parse_time_bound(getattr(args, "until", None))
        filtered = []
        for record in records:
            ts = float(record.get("ts") or 0.0)
            if since_ts is not None and ts < since_ts:
                continue
            if until_ts is not None and ts > until_ts:
                continue
            filtered.append(record)
        fmt = str(getattr(args, "format", None) or "jsonl").lower()
        if fmt == "jsonl":
            content = "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in filtered)
        elif fmt == "csv":
            buffer = io.StringIO()
            writer = csv.writer(buffer)
            writer.writerow(["divergence_id", "ts_str", "routine_id", "version", "code", "step", "path", "recovered", "reviewed", "note"])
            for record in filtered:
                routine = record.get("routine") or {}
                failure = record.get("failure") or {}
                resolution = record.get("resolution") or {}
                review = record.get("review") or {}
                writer.writerow(
                    [
                        record.get("divergence_id"),
                        record.get("ts_str"),
                        routine.get("id"),
                        routine.get("version"),
                        failure.get("code"),
                        failure.get("step"),
                        resolution.get("path"),
                        resolution.get("recovered"),
                        bool(review.get("resolved")),
                        review.get("note") or "",
                    ]
                )
            content = buffer.getvalue()
        else:
            raise RoutineCliError("USAGE_ERROR", f"不支持的导出格式：{fmt}", field="format", hint="允许：jsonl | csv")
        out_arg = getattr(args, "out", None)
        if out_arg and str(out_arg) != "-":
            out_path = Path(str(out_arg)).expanduser()
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(content, encoding="utf-8")
            data = {"format": fmt, "count": len(filtered), "out": str(out_path), "session_dir": str(session_dir)}
            lines = [pal.green(f"✓ 已导出 {len(filtered)} 条分叉记录（{fmt}）"), pal.dim(f"  文件：{out_path}")]
            return data, "\n".join(lines), 0
        data = {"format": fmt, "count": len(filtered), "out": "-", "content": content, "session_dir": str(session_dir)}
        return data, content, 0
    if sub == "prune":
        if args.apply and args.dry_run:
            raise RoutineCliError("USAGE_ERROR", "--apply 与 --dry-run 互斥", field="apply", hint="默认就是预览；确认后加 --apply")
        days = _parse_days(getattr(args, "older_than", None), default=90)
        max_records = int(getattr(args, "max", None) or 500)
        if max_records < 1:
            raise RoutineCliError("USAGE_ERROR", f"--max 必须 ≥ 1，实际为 {max_records}", field="max", hint="默认 500")
        root = _root(args, cfg)
        keep_ids = _referenced_divergence_ids(root)
        apply = bool(args.apply)
        removed = div.cleanup(
            session_dir,
            retention_days=days,
            max_records=max_records,
            keep_ids=keep_ids,
            dry_run=not apply,
        )
        data = {
            "session_dir": str(session_dir),
            "dry_run": not apply,
            "applied": apply,
            "older_than_days": days,
            "max_records": max_records,
            "removed": removed,
            "removed_count": len(removed),
            "kept_referenced": sorted(keep_ids),
        }
        lines = [pal.bold(f"分叉记录清理{'（预演，未删除）' if not apply else '（已执行）'} · {session_dir}")]
        lines.append(f"  保留期：{days} 天 · 上限：{max_records} 条 · 被引用保留：{len(keep_ids)} 条")
        if removed:
            lines.append(f"  {'将删除' if not apply else '已删除'} {len(removed)} 条：" + ", ".join(removed[:10]) + (" …" if len(removed) > 10 else ""))
        else:
            lines.append(pal.dim("  没有需要清理的记录"))
        if not apply:
            lines.append(pal.dim("  确认后执行：加 `--apply`（被回归用例/提案引用的记录永不删除）"))
        return data, "\n".join(lines), 0
    raise RoutineCliError(
        "USAGE_ERROR",
        f"未知的 divergence 子命令：{sub}",
        hint="可用：list | show | resolve | export | prune",
    )


# ---------------------------------------------------------------------------
# argparse registration
# ---------------------------------------------------------------------------


def register_routine_commands(routine_parser: argparse.ArgumentParser) -> None:
    sub = routine_parser.add_subparsers(dest="routine_cmd", required=True)

    p = sub.add_parser(
        "lint",
        help="检查流程脚本（schema / trigger / 凭据 / 预算 / 循环）",
        description="对单个流程（id 或文件）或整个 routines 目录执行 lint；有 error 时退出码 1。",
        epilog=_EXAMPLES_LINT,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument("target", nargs="?", metavar="ID|FILE", help="流程 id 或脚本文件；省略或 --all 检查全部")
    p.add_argument("--all", action="store_true", help="检查 routines 目录下全部脚本")
    p.add_argument("--version", type=int, metavar="N", help="指定历史版本")
    p.add_argument("--draft", action="store_true", help="允许加载草稿版本")
    _add_common(p)

    p = sub.add_parser(
        "list",
        help="列出流程",
        description="列出 routines 目录下的流程脚本（状态 / 版本 / 触发词 / 步骤数）。",
        epilog=_EXAMPLES_LIST,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument("--status", choices=["draft", "verified", "quarantined", "retired"], help="按状态过滤")
    p.add_argument("--limit", type=int, metavar="N", help="每页条数（默认 50，范围 1–1000）")
    p.add_argument("--offset", type=int, metavar="N", help="偏移量（默认 0）")
    p.add_argument("--all", action="store_true", help="返回全部（上限 1000）")
    _add_common(p)

    p = sub.add_parser(
        "show",
        help="查看流程详情与 dry-run 计划",
        description="显示流程脚本、参数、dry-run 步骤计划、修订审计与提案摘要。",
        epilog=_EXAMPLES_SHOW,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument("routine_id", metavar="ID", help="流程 id")
    p.add_argument("--version", type=int, metavar="N", help="指定历史版本")
    p.add_argument("--draft", action="store_true", help="允许加载草稿版本")
    _add_common(p)

    p = sub.add_parser(
        "run",
        help="显式运行流程（可 --dry-run 预演）",
        description=(
            "显式运行指定流程；--dry-run 只展开静态计划不触达桌面。"
            "隔离（quarantined）流程仍可显式运行，但会打印告警且自动路由不会命中它。"
        ),
        epilog=_EXAMPLES_RUN,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument("routine_id", metavar="ID", help="流程 id")
    p.add_argument("--version", type=int, metavar="N", help="指定历史版本")
    p.add_argument("--draft", action="store_true", help="允许加载草稿版本")
    p.add_argument("--param", action="append", metavar="K=V", help="传入参数（可重复；值按 JSON 解析，失败则当字符串）")
    p.add_argument("--dry-run", action="store_true", help="只输出展开后的步骤计划，不执行任何动作")
    p.add_argument("--trial", action="store_true", help="实机试跑：要求本次运行 completed 且无 fallback，否则退出码 1")
    p.add_argument("--inject", metavar="FILE", help="失败注入规则文件（需 [routines.test] allow_failure_injection=true）")
    p.add_argument("--force", action="store_true", help="兼容参数：显式运行隔离流程（默认已允许，仅作提示）")
    _add_common(p)

    p = sub.add_parser(
        "test",
        help="运行回归用例（fixture / golden_trace）",
        description=(
            "运行该流程的全部离线回归用例；退出码：0 全过、1 失败、3 缺少必需用例类型（覆盖率缺失）。"
            " 使用 --case 只跑单个用例。"
        ),
        epilog=_EXAMPLES_TEST,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument("routine_id", metavar="ID", help="流程 id")
    p.add_argument("--case", metavar="CASE", help="只运行指定用例（完整 id 或 __ 后缀）")
    p.add_argument("--version", type=int, metavar="N", help="指定历史版本")
    p.add_argument("--draft", action="store_true", help="允许加载草稿版本")
    p.add_argument("--update-golden", action="store_true", help="更新通过的 golden_trace 用例 expect（仅 completed 通过时允许）")
    p.add_argument("--reason", metavar="TEXT", help="--update-golden 的变更说明")
    p.add_argument("--inject", metavar="FILE", help="失败注入规则文件（需 [routines.test] allow_failure_injection=true）")
    p.add_argument("--live", action="store_true", help="允许运行 live 用例（真机）")
    _add_common(p)

    p = sub.add_parser(
        "verify",
        help="运行门禁表（lint + dry-run + 回归 + 覆盖率）",
        description="运行 routine verify 门禁并输出门禁表；退出码 0 通过、1 失败、3 仅缺覆盖率。",
        epilog=_EXAMPLES_VERIFY,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument("routine_id", metavar="ID", help="流程 id")
    p.add_argument("--version", type=int, metavar="N", help="指定历史版本")
    p.add_argument("--draft", action="store_true", help="允许加载草稿版本")
    _add_common(p)

    p = sub.add_parser(
        "revisions",
        help="查看修订审计日志",
        description="显示 <id>.revisions.jsonl 的审计条目（approve/apply/rollback/quarantine/reinstate…）。",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument("routine_id", metavar="ID", help="流程 id")
    p.add_argument("--limit", type=int, default=50, metavar="N", help="显示最近 N 条（默认 50）")
    _add_common(p)

    p = sub.add_parser(
        "rollback",
        help="回滚到历史版本（默认只预览）",
        description=(
            "把历史版本复制为新版本（version=current+1，不重用旧号）并走 lint + 回归门禁。"
            " 默认只展示计划；真正写入需要 --apply --yes。"
        ),
        epilog=_EXAMPLES_ROLLBACK,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument("routine_id", metavar="ID", help="流程 id")
    p.add_argument("--to", type=int, required=True, metavar="V", help="目标历史版本号（≥ 1）")
    p.add_argument("--dry-run", action="store_true", help="只预览计划（默认行为）")
    p.add_argument("--apply", action="store_true", help="执行回滚（需同时 --yes）")
    p.add_argument("--yes", action="store_true", help="确认执行回滚")
    p.add_argument("--actor", metavar="NAME", default="cli", help="审计操作者（默认 cli）")
    _add_common(p)

    p = sub.add_parser(
        "proposal",
        help="修订提案：list / show / create / from-divergence / approve / reject",
        description="审核、创建、批准或拒绝修订提案（routine.revision/v1）。",
        epilog=_EXAMPLES_PROPOSAL,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    psub = p.add_subparsers(dest="proposal_cmd", required=True)

    pp = psub.add_parser("list", help="列出修订提案", formatter_class=argparse.RawDescriptionHelpFormatter)
    pp.add_argument("--routine", metavar="ID", help="按流程 id 过滤")
    pp.add_argument("--status", choices=["open", "approved", "rejected", "applied", "superseded"], help="按状态过滤")
    pp.add_argument("--limit", type=int, metavar="N", help="每页条数（默认 50）")
    pp.add_argument("--offset", type=int, metavar="N", help="偏移量（默认 0）")
    pp.add_argument("--all", action="store_true", help="返回全部（上限 1000）")
    _add_common(pp)

    pp = psub.add_parser("show", help="查看提案详情与门禁", formatter_class=argparse.RawDescriptionHelpFormatter)
    pp.add_argument("proposal_id", metavar="PROPOSAL_ID", help="提案 id（如 rev_calc-open_0001）")
    _add_common(pp)

    pp = psub.add_parser("create", help="手工创建修订提案", formatter_class=argparse.RawDescriptionHelpFormatter)
    pp.add_argument("routine_id", metavar="ID", help="流程 id")
    pp.add_argument("--change", action="append", metavar="JSON", help="单条改动 JSON（可重复）")
    pp.add_argument("--file", metavar="FILE", help="改动文件（{changes: [...]} 或 [...]）")
    pp.add_argument("--source", default="manual", help="来源：divergence | regression | manual | feedback | experience")
    pp.add_argument("--summary", metavar="TEXT", help="提案摘要")
    pp.add_argument("--proposed-by", dest="proposed_by", default="human", help="提出者：offline_llm | human | rule")
    _add_common(pp)

    pp = psub.add_parser("from-divergence", help="根据分叉记录生成修订提案", formatter_class=argparse.RawDescriptionHelpFormatter)
    pp.add_argument("routine_id", metavar="ID", help="流程 id")
    pp.add_argument("divergence_id", metavar="DIVERGENCE_ID", help="分叉记录 id")
    pp.add_argument("--change", action="append", metavar="JSON", help="显式改动（省略时按失败类型自动推导低风险改动）")
    pp.add_argument("--summary", metavar="TEXT", help="提案摘要")
    _add_divergence_options(pp)
    _add_common(pp)

    pp = psub.add_parser("approve", help="批准提案（运行门禁并应用为新版本）", formatter_class=argparse.RawDescriptionHelpFormatter)
    pp.add_argument("proposal_id", metavar="PROPOSAL_ID", help="提案 id")
    pp.add_argument("--confirm-high-risk", action="store_true", help="显式确认 high 风险改动（必须）")
    pp.add_argument("--reinstate", action="store_true", help="恢复隔离流程（需门禁全过）")
    pp.add_argument("--no-apply", action="store_true", help="只批准并保存门禁结果，不应用脚本")
    pp.add_argument("--note", metavar="TEXT", help="审核备注")
    pp.add_argument("--actor", metavar="NAME", default="cli", help="审核人（默认 cli）")
    _add_common(pp)

    pp = psub.add_parser("reject", help="拒绝提案", formatter_class=argparse.RawDescriptionHelpFormatter)
    pp.add_argument("proposal_id", metavar="PROPOSAL_ID", help="提案 id")
    pp.add_argument("--reason", "--note", dest="reason", metavar="TEXT", help="拒绝原因")
    pp.add_argument("--actor", metavar="NAME", default="cli", help="审核人（默认 cli）")
    _add_common(pp)

    p = sub.add_parser(
        "quarantine",
        help="隔离状态与恢复：status / lift",
        description="查看被隔离（quarantined）的流程；lift 需要 lint + 回归用例全过才能恢复 verified。",
        epilog=_EXAMPLES_QUARANTINE,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    qsub = p.add_subparsers(dest="quarantine_cmd", required=True)
    qp = qsub.add_parser("status", help="查看隔离状态", formatter_class=argparse.RawDescriptionHelpFormatter)
    qp.add_argument("routine_id", nargs="?", metavar="ID", help="流程 id（省略时列出全部隔离流程）")
    qp.add_argument("--limit", type=int, metavar="N", help="每页条数（默认 50）")
    qp.add_argument("--offset", type=int, metavar="N", help="偏移量（默认 0）")
    qp.add_argument("--all", action="store_true", help="返回全部")
    _add_common(qp)
    qp = qsub.add_parser("lift", help="恢复隔离流程为 verified", formatter_class=argparse.RawDescriptionHelpFormatter)
    qp.add_argument("routine_id", metavar="ID", help="流程 id")
    qp.add_argument("--reason", metavar="TEXT", help="恢复原因（写入审计）")
    qp.add_argument("--actor", metavar="NAME", default="cli", help="操作者（默认 cli）")
    _add_common(qp)

    p = sub.add_parser(
        "draft",
        help="从会话 events.jsonl 生成流程草稿",
        description="读取会话 events.jsonl 的 action.emit 事件，生成 routine.script/v1 草稿（不写入 routines 目录，除非 --out）。",
        epilog=_EXAMPLES_DRAFT,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument("--session", required=True, metavar="ID|DIR", help="会话 id（位于 <runs_dir>/<id>）或会话目录")
    p.add_argument("--since", metavar="TIME", help="起始时间（7d/24h/30m 或 YYYY-MM-DD HH:MM:SS）")
    p.add_argument("--until", metavar="TIME", help="结束时间")
    p.add_argument("--name", metavar="ID", help="生成的流程 id / 触发词（默认 draft-<session>）")
    p.add_argument("--trigger", metavar="TEXT", help="显式触发词（默认使用 --name）")
    p.add_argument("--out", metavar="FILE", help="写入草稿文件（默认打印到 stdout）")
    _add_common(p)

    p = sub.add_parser(
        "compile",
        help="编译候选草稿并过门禁",
        description="编译 routine.candidate/v1（或校验 routine.script/v1 草稿）；全部通过且带 --reviewer 时发布为 verified。",
        epilog=_EXAMPLES_COMPILE,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument("candidate", metavar="FILE", help="候选草稿或脚本文件（JSON/YAML）")
    p.add_argument("--id", dest="id", metavar="ROUTINE_ID", help="覆盖生成的流程 id")
    p.add_argument("--reviewer", metavar="NAME", help="审核人（提供后 human_review 门禁通过，可发布 verified）")
    p.add_argument("--risk", choices=["low", "medium", "high"], default="low", help="风险等级（默认 low）")
    p.add_argument("--confirm-high-risk", action="store_true", help="high 风险时显式确认")
    p.add_argument("--out", metavar="DIR|FILE", help="输出目录（默认 routines 目录）")
    _add_common(p)

    p = sub.add_parser(
        "export",
        help="导出流程包（脚本 + 历史 + 审计 + 提案 + 用例）",
        description="导出 routine.bundle/v1 JSON 流程包，供 routine import 在另一台机器导入。",
        epilog=_EXAMPLES_EXPORT,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument("routine_id", metavar="ID", help="流程 id")
    p.add_argument("file", metavar="FILE", help="输出文件（- 表示 stdout）")
    p.add_argument("--version", type=int, metavar="N", help="导出指定历史版本")
    p.add_argument("--draft", action="store_true", help="允许导出草稿版本")
    _add_common(p)

    p = sub.add_parser(
        "import",
        help="导入流程包（默认只预览）",
        description="导入 routine.bundle/v1；默认预览，--apply 才写入；目标已有不同内容时需 --merge（且包内版本必须更高）。",
        epilog=_EXAMPLES_IMPORT,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument("file", metavar="FILE", help="流程包文件")
    p.add_argument("--merge", action="store_true", help="允许合并覆盖（仅当包内版本更高）")
    p.add_argument("--dry-run", action="store_true", help="只预览（默认行为）")
    p.add_argument("--apply", action="store_true", help="真正写入")
    _add_common(p)

    div_parser = sub.add_parser(
        "divergence",
        help="分叉记录：list / show / resolve / export / prune（等价于顶层 divergence）",
        description="查看与维护会话目录下的分叉记录（divergences/div_*.json）。",
        epilog=DIVERGENCE_HELP_EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    register_divergence_commands(div_parser)


def register_divergence_commands(divergence_parser: argparse.ArgumentParser) -> None:
    sub = divergence_parser.add_subparsers(dest="div_cmd", required=True)

    p = sub.add_parser(
        "list",
        help="列出分叉记录",
        description="列出会话 divergences/ 下的分叉记录，支持按流程、失败码与时间过滤。",
        epilog=_EXAMPLES_DIV_LIST,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument("--routine", metavar="ID", help="按流程 id 过滤")
    p.add_argument("--code", metavar="CODE", help="按失败码过滤（ASSERT_TIMEOUT / LOCATE_MISS / …）")
    p.add_argument("--since", metavar="TIME", help="起始时间（7d/24h 或 YYYY-MM-DD HH:MM:SS）")
    p.add_argument("--limit", type=int, metavar="N", help="每页条数（默认 20，范围 1–1000）")
    p.add_argument("--offset", type=int, metavar="N", help="偏移量（默认 0）")
    _add_divergence_options(p)
    _add_common(p)

    p = sub.add_parser(
        "show",
        help="查看一条分叉记录",
        description="显示 DivergenceRecord 的失败详情、定位器尝试、兜底结果与脱敏信息。",
        epilog=_EXAMPLES_DIV_SHOW,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument("divergence_id", metavar="DIVERGENCE_ID", help="分叉记录 id（div_...）")
    _add_divergence_options(p)
    _add_common(p)

    p = sub.add_parser(
        "resolve",
        help="标记分叉记录已处理（保留记录）",
        description="给分叉记录写入 review 备注（resolved=true）；不删除记录。",
        epilog=_EXAMPLES_DIV_RESOLVE,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument("divergence_id", metavar="DIVERGENCE_ID", help="分叉记录 id")
    p.add_argument("--note", metavar="TEXT", help="处理备注")
    p.add_argument("--actor", metavar="NAME", default="cli", help="操作者（默认 cli）")
    _add_divergence_options(p)
    _add_common(p)

    p = sub.add_parser(
        "export",
        help="导出分叉记录（jsonl / csv）",
        description="按时间范围导出分叉记录；--out 省略或 - 时输出到 stdout。",
        epilog=_EXAMPLES_DIV_EXPORT,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument("--format", choices=["jsonl", "csv"], default="jsonl", help="导出格式（默认 jsonl）")
    p.add_argument("--out", metavar="FILE", help="输出文件（- 或省略表示 stdout）")
    p.add_argument("--since", metavar="TIME", help="起始时间")
    p.add_argument("--until", metavar="TIME", help="结束时间")
    _add_divergence_options(p)
    _add_common(p)

    p = sub.add_parser(
        "prune",
        help="清理过期/超限分叉记录（默认只预览）",
        description="删除超过保留期或超出上限的最旧记录；被回归用例或修订提案引用的记录保留。",
        epilog=_EXAMPLES_DIV_PRUNE,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument("--older-than", dest="older_than", metavar="DAYS", help="保留期（如 90d，默认 90 天）")
    p.add_argument("--max", type=int, metavar="N", help="最多保留条数（默认 500）")
    p.add_argument("--dry-run", action="store_true", help="只预览（默认行为）")
    p.add_argument("--apply", action="store_true", help="真正删除")
    _add_divergence_options(p)
    _add_common(p)


# ---------------------------------------------------------------------------
# entrypoints
# ---------------------------------------------------------------------------


def run_divergence_cli(args: argparse.Namespace) -> int:
    started = time.perf_counter()
    sub = getattr(args, "div_cmd", "")
    command = f"divergence.{sub}"
    json_mode = bool(getattr(args, "json", False))
    color_enabled = _color_enabled(args)
    try:
        cfg = _load_cfg(args)
        data, human, exit_code = _cmd_divergence(args, cfg, color_enabled)
    except Exception as exc:  # noqa: BLE001 - never leak raw traceback to operators
        wrapped = _wrap_exception(exc)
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
                error={
                    "code": "PARTIAL_SUCCESS" if exit_code == 7 else "EXECUTION_FAILED",
                    "message": f"命令完成但退出码为 {exit_code}",
                    "path": None,
                    "field": None,
                    "hint": "查看 data 中的明细",
                },
            )
        print(json.dumps(env, ensure_ascii=False, indent=2))
    else:
        print(human)
    return exit_code


def run_routine_cli(args: argparse.Namespace) -> int:
    started = time.perf_counter()
    sub = getattr(args, "routine_cmd", "")
    if sub == "divergence":
        return run_divergence_cli(args)
    command = f"routine.{sub}"
    if sub == "proposal":
        command = f"routine.proposal.{getattr(args, 'proposal_cmd', '')}"
    elif sub == "quarantine":
        command = f"routine.quarantine.{getattr(args, 'quarantine_cmd', '')}"
    json_mode = bool(getattr(args, "json", False))
    color_enabled = _color_enabled(args)
    exit_code = 0
    try:
        cfg = _load_cfg(args)
        if sub == "lint":
            data, human, exit_code = _cmd_lint(args, cfg, color_enabled)
        elif sub == "list":
            data, human = _cmd_list(args, cfg, color_enabled)
        elif sub == "show":
            data, human = _cmd_show(args, cfg, color_enabled)
        elif sub == "run":
            data, human, exit_code = _cmd_run(args, cfg, color_enabled)
        elif sub == "test":
            data, human, exit_code = _cmd_test(args, cfg, color_enabled)
        elif sub == "verify":
            data, human, exit_code = _cmd_verify(args, cfg, color_enabled)
        elif sub == "revisions":
            data, human = _cmd_revisions(args, cfg, color_enabled)
        elif sub == "proposal":
            data, human = _cmd_proposal(args, cfg, color_enabled)
        elif sub == "rollback":
            data, human = _cmd_rollback(args, cfg, color_enabled)
        elif sub == "quarantine":
            data, human = _cmd_quarantine(args, cfg, color_enabled)
        elif sub == "draft":
            data, human = _cmd_draft(args, cfg, color_enabled)
        elif sub == "compile":
            data, human, exit_code = _cmd_compile(args, cfg, color_enabled)
        elif sub == "export":
            data, human = _cmd_export(args, cfg, color_enabled)
        elif sub == "import":
            data, human, exit_code = _cmd_import(args, cfg, color_enabled)
        else:
            raise RoutineCliError(
                "USAGE_ERROR",
                f"未知的子命令：{sub}",
                hint="可用子命令：" + " | ".join(ROUTINE_SUBCOMMANDS),
            )
    except Exception as exc:  # noqa: BLE001 - never leak raw traceback to operators
        wrapped = _wrap_exception(exc)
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
                error={
                    "code": "PARTIAL_SUCCESS" if exit_code == 7 else ("GATE_FAILED" if sub in ("verify", "compile", "run") else "VALIDATION_ERROR"),
                    "message": f"命令完成但退出码为 {exit_code}",
                    "path": None,
                    "field": None,
                    "hint": "查看 data 中的 issues/gates/diff 明细；修复后重跑",
                },
            )
        print(json.dumps(env, ensure_ascii=False, indent=2))
    else:
        print(human)
    return exit_code
