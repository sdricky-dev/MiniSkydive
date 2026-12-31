"""`skydive-agent experience` maintenance CLI (spec v0.2 §10).

Subcommands: ``list`` / ``edit`` / ``forget`` (alias ``delete``).

* Human mode: colorized tables/diffs with next-step hints (``--color=auto|always|never``,
  ``--no-color``).
* ``--json`` mode: PRD-20 ``skydive.cli/v1`` envelope on stdout (results) / stderr (errors).
* Errors always carry the three elements (位置 / 原因 / 怎么改) and stable exit codes
  (0 ok, 1 not found/execution failure, 2 usage/schema error, 3 confirm/lock conflict).
"""
from __future__ import annotations

import argparse
import importlib.metadata
import json
import os
import sys
import time
import unicodedata
import uuid
from pathlib import Path
from typing import Any, Sequence

from .config import AppConfig, load_config

# NOTE: the experience service pulls in pydantic (~120 ms), so it is imported inside the
# command handlers instead of at module import time. The CLI keeps its startup fast, and
# `--help` / `serve` never pay for the experience stack. The enum tuples below mirror
# `context.experience_maintenance`; `tests/test_experience_cli.py` asserts they stay in sync.
EXPERIENCE_KINDS: tuple[str, ...] = (
    "success_playbook",
    "failure_lesson",
    "asr_alias",
    "env_note",
    "preference",
)
EXPERIENCE_STATUSES: tuple[str, ...] = (
    "active",
    "promoted_to_routine",
    "superseded",
    "retired",
)
SORT_FIELDS: tuple[str, ...] = ("confidence", "recent", "seen")

CLI_SCHEMA = "skydive.cli/v1"
DEFAULT_CONFIG = "config.toml"
EXPERIENCE_SUBCOMMANDS: tuple[str, ...] = (
    "list",
    "search",
    "show",
    "add",
    "edit",
    "feedback",
    "stats",
    "doctor",
    "forget",
    "delete",
    "prune",
    "export",
    "import",
)

EXPERIENCE_HELP_EPILOG = """子命令：
  list     列出卡片（--kind/--app/--status/--min-confidence/--sort/--target/--limit/--offset）
  search   用真实检索引擎搜索，并预览首步注入块（--explain/--top/--target）
  show     查看一张卡片（完整字段 + 证据 + 最近反馈）
  add      人工新增卡片（--file card.json [--dry-run]）
  edit     编辑卡片字段（--confidence/--status/--playbook/--alias/--app/--dry-run …）
  feedback 手工反馈（--helpful / --wrong [--note "..."]）
  stats    汇总（数量 / 平均置信度 / Top 应用 / 审计计数）
  doctor   自检（目录 / 快照 / 备份 / 上限 / 过期 / 加载耗时）
  forget   物理删除（<id> | --app APP | --all；批量需 --yes）
  delete   与 forget 等价的别名（支持 <id> | --app APP | --all；批量需 --yes）
  prune    按 TTL / 矛盾次数 / 低置信 / 上限预览或执行清理（默认只预览，--apply 才写入）
  export   导出卡片与统计到 JSON 文件（--anonymize 去掉证据路径与别名）
  import   从导出文件导入卡片（按匹配键合并；冲突需 --merge；--dry-run 预览）

示例：
  skydive-agent experience list
  skydive-agent experience list --kind failure_lesson --json
  skydive-agent experience search "整理下载目录里的发票" --explain
  skydive-agent experience show exp_xxx
  skydive-agent experience add --file card.json --dry-run
  skydive-agent experience edit exp_xxx --confidence 0.90 --status retired --dry-run
  skydive-agent experience feedback exp_xxx --helpful --note "省了 3 步"
  skydive-agent experience stats
  skydive-agent experience doctor
  skydive-agent experience delete exp_xxx --dry-run
  skydive-agent experience forget --all --dry-run
  skydive-agent experience forget --all --yes --json
  skydive-agent experience prune --dry-run
  skydive-agent experience prune --apply --json
  skydive-agent experience export runs/backup/experiences.json --anonymize
  skydive-agent experience import runs/backup/experiences.json --dry-run
  skydive-agent experience import runs/backup/experiences.json --merge
"""

_EXAMPLES_LIST = """示例：
  skydive-agent experience list
  skydive-agent experience list --kind failure_lesson --app Chrome --min-confidence 0.6
  skydive-agent experience list --status retired --sort recent --limit 10 --json
  skydive-agent experience list --runs-dir ./runs --memory-id desktop --json
"""

_EXAMPLES_EDIT = """示例：
  skydive-agent experience edit exp_xxx --confidence 0.90 --status retired --dry-run
  skydive-agent experience edit exp_xxx --playbook "先列出清单" --playbook "再逐条确认"
  skydive-agent experience edit exp_xxx --alias "打开计算器" --app Calculator --platform macos --json
  skydive-agent experience edit exp_xxx --kind failure_lesson --failure-lesson "改版后锚点失效" --dry-run
"""

_EXAMPLES_DELETE = """示例：
  skydive-agent experience delete exp_xxx --dry-run
  skydive-agent experience delete exp_xxx --json
  skydive-agent experience forget --app Chrome --dry-run
  skydive-agent experience forget --all --yes --json
"""

_EXAMPLES_SEARCH = """示例：
  skydive-agent experience search "整理下载目录里的发票"
  skydive-agent experience search "打开计算机应用" --app Calculator --explain --json
  skydive-agent experience search "整理发票" --target windows --top 10
"""

_EXAMPLES_SHOW = """示例：
  skydive-agent experience show exp_20261222T170800_4a1b2c
  skydive-agent experience show exp_20261222T170800_4a1b2c --json
"""

_EXAMPLES_ADD = """示例：
  skydive-agent experience add --file card.json --dry-run
  skydive-agent experience add --file card.json --json
  skydive-agent experience add --file card.json --runs-dir ./runs --memory-id desktop
"""

_EXAMPLES_FEEDBACK = """示例：
  skydive-agent experience feedback exp_xxx --helpful --note "省了 3 步"
  skydive-agent experience feedback exp_xxx --wrong --json
  skydive-agent experience feedback exp_xxx --wrong --dry-run
"""

_EXAMPLES_STATS = """示例：
  skydive-agent experience stats
  skydive-agent experience stats --runs-dir ./runs --json
"""

_EXAMPLES_DOCTOR = """示例：
  skydive-agent experience doctor
  skydive-agent experience doctor --runs-dir ./runs --json
"""

_EXAMPLES_PRUNE = """示例：
  skydive-agent experience prune --dry-run
  skydive-agent experience prune --dry-run --json
  skydive-agent experience prune --apply
  skydive-agent experience prune --apply --json
"""

_EXAMPLES_EXPORT = """示例：
  skydive-agent experience export runs/backup/experiences.json
  skydive-agent experience export runs/backup/experiences.json --anonymize
  skydive-agent experience export ./experiences.json --json
"""

_EXAMPLES_IMPORT = """示例：
  skydive-agent experience import runs/backup/experiences.json --dry-run
  skydive-agent experience import runs/backup/experiences.json --json
  skydive-agent experience import runs/backup/experiences.json --merge
  skydive-agent experience import runs/backup/experiences.json --merge --dry-run
"""

_ANSI: dict[str, str] = {
    "reset": "\x1b[0m",
    "bold": "\x1b[1m",
    "dim": "\x1b[2m",
    "red": "\x1b[31m",
    "green": "\x1b[32m",
    "yellow": "\x1b[33m",
    "cyan": "\x1b[36m",
}


def _maintenance():
    """Lazily import the experience maintenance service (pydantic-heavy, ~120 ms)."""
    from .context import experience_maintenance

    return experience_maintenance


def _cli_version() -> str:
    try:
        return importlib.metadata.version("skydive-agent")
    except Exception:
        return "0.3.0"


class _Palette:
    def __init__(self, enabled: bool) -> None:
        self.enabled = enabled

    def paint(self, text: str, *styles: str) -> str:
        if not self.enabled or not text:
            return text
        prefix = "".join(_ANSI.get(s, "") for s in styles)
        return f"{prefix}{text}{_ANSI['reset']}" if prefix else text

    def bold(self, text: str) -> str:
        return self.paint(text, "bold")

    def dim(self, text: str) -> str:
        return self.paint(text, "dim")

    def cyan(self, text: str) -> str:
        return self.paint(text, "cyan")

    def green(self, text: str) -> str:
        return self.paint(text, "green")

    def yellow(self, text: str) -> str:
        return self.paint(text, "yellow")

    def red(self, text: str) -> str:
        return self.paint(text, "bold", "red")


def _color_enabled(args: argparse.Namespace) -> bool:
    if getattr(args, "no_color", False):
        return False
    mode = getattr(args, "color", "auto")
    if mode == "never":
        return False
    if mode == "always":
        return True
    if os.environ.get("NO_COLOR") is not None or os.environ.get("TERM", "") == "dumb":
        return False
    return bool(getattr(sys.stdout, "isatty", lambda: False)())


def _char_width(ch: str) -> int:
    if unicodedata.combining(ch):
        return 0
    return 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1


def _display_width(text: str) -> int:
    return sum(_char_width(ch) for ch in text)


def _truncate_display(text: str, max_width: int, ellipsis: str = "…") -> str:
    if max_width <= 0:
        return ""
    if _display_width(text) <= max_width:
        return text
    ell_w = _display_width(ellipsis)
    out: list[str] = []
    used = 0
    for ch in text:
        w = _char_width(ch)
        if used + w > max_width - ell_w:
            break
        out.append(ch)
        used += w
    return "".join(out) + ellipsis


def _pad_display(text: str, width: int) -> str:
    clipped = _truncate_display(text, width)
    return clipped + " " * max(0, width - _display_width(clipped))


def _trace_id() -> str:
    return f"tr_{time.strftime('%Y%m%dT%H%M%S')}_{uuid.uuid4().hex[:6]}"


def build_ok_envelope(command: str, data: Any, *, elapsed_ms: float) -> dict[str, Any]:
    return {
        "schema": CLI_SCHEMA,
        "ok": True,
        "data": data,
        "meta": {
            "command": command,
            "version": _cli_version(),
            "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
            "trace_id": _trace_id(),
            "elapsed_ms": round(max(0.0, elapsed_ms), 2),
        },
    }


def build_error_envelope(command: str, exc: MaintenanceError, *, elapsed_ms: float = 0.0) -> dict[str, Any]:
    return {
        "schema": CLI_SCHEMA,
        "ok": False,
        "data": None,
        "error": exc.to_dict(),
        "meta": {
            "command": command,
            "version": _cli_version(),
            "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
            "trace_id": _trace_id(),
            "elapsed_ms": round(max(0.0, elapsed_ms), 2),
        },
    }


def render_error(
    exc: MaintenanceError,
    *,
    command: str,
    json_mode: bool,
    color_enabled: bool,
    elapsed_ms: float = 0.0,
) -> int:
    if json_mode:
        print(
            json.dumps(build_error_envelope(command, exc, elapsed_ms=elapsed_ms), ensure_ascii=False, indent=2),
            file=sys.stderr,
        )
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
        f"  {pal.bold('怎么改：')}{exc.hint or '检查参数后重试；查看 `skydive-agent --help`'}",
    ]
    print("\n".join(lines), file=sys.stderr)
    return exc.exit_code


def _infer_command(raw_argv: Sequence[str]) -> str:
    tokens = [t for t in raw_argv if isinstance(t, str) and not t.startswith("-")]
    if not tokens:
        return "skydive-agent"
    if tokens[0] == "experience":
        if len(tokens) >= 2:
            return f"experience.{tokens[1]}"
        return "experience"
    if tokens[0] in ("routine", "divergence", "daemon", "job", "schedule", "audit", "secrets", "cache", "diagnostics", "notify"):
        if len(tokens) >= 2:
            return f"{tokens[0]}.{tokens[1]}"
        return tokens[0]
    return tokens[0]


def render_usage_error(message: str, *, raw_argv: Sequence[str], prog: str = "skydive-agent") -> int:
    """Render an argparse usage error as a PRD-20 error (JSON envelope or three-element text)."""
    command = _infer_command(raw_argv)
    if command.startswith("experience.") and command.split(".", 1)[1] not in EXPERIENCE_SUBCOMMANDS:
        hint = (
            "可用子命令：list | search | show | add | edit | feedback | stats | doctor | "
            "forget | delete | prune | export | import；查看 `skydive-agent experience --help` 获取示例"
        )
    elif command == "experience":
        hint = "查看 `skydive-agent experience --help` 获取子命令与示例"
    elif command.startswith("routine.") and command.split(".", 1)[1] not in (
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
    ):
        hint = (
            "可用子命令：lint | list | show | run | test | verify | revisions | rollback | "
            "proposal | quarantine | draft | compile | export | import | divergence；"
            "查看 `skydive-agent routine --help` 获取示例"
        )
    elif command == "routine":
        hint = "查看 `skydive-agent routine --help` 获取子命令与示例"
    elif command.startswith("divergence.") and command.split(".", 1)[1] not in (
        "list",
        "show",
        "resolve",
        "export",
        "prune",
    ):
        hint = "可用子命令：list | show | resolve | export | prune；查看 `skydive-agent divergence --help` 获取示例"
    elif command == "divergence":
        hint = "查看 `skydive-agent divergence --help` 获取子命令与示例"
    elif command == "daemon":
        hint = "查看 `skydive-agent daemon --help` 获取子命令与示例（run/start/stop/restart/status/logs/install-service）"
    elif command.startswith("daemon."):
        hint = "可用子命令：run | start | stop | restart | status | logs | install-service | uninstall-service；查看 `skydive-agent daemon --help`"
    elif command == "job":
        hint = "查看 `skydive-agent job --help` 获取子命令与示例（submit/list/show/logs/cancel/retry）"
    elif command.startswith("job."):
        hint = "可用子命令：submit | list | show | logs | cancel | retry；查看 `skydive-agent job --help`"
    elif command == "schedule":
        hint = "查看 `skydive-agent schedule --help` 获取子命令与示例（add/list/show/pause/resume/remove/run-now）"
    elif command.startswith("schedule."):
        hint = "可用子命令：add | list | show | pause | resume | remove | run-now；查看 `skydive-agent schedule --help`"
    elif command == "skydive-agent":
        hint = "查看 `skydive-agent --help` 获取子命令列表；例如 `skydive-agent experience list --help`"
    else:
        hint = f"查看 `skydive-agent {command.replace('.', ' ')} --help` 获取用法与示例"
    from .context.experience_maintenance import MaintenanceError

    exc = MaintenanceError("USAGE_ERROR", message, hint=hint)
    json_mode = "--json" in raw_argv
    if json_mode:
        print(json.dumps(build_error_envelope(command, exc), ensure_ascii=False, indent=2), file=sys.stderr)
        return exc.exit_code
    color_enabled = (
        "--no-color" not in raw_argv
        and "--color=never" not in raw_argv
        and os.environ.get("NO_COLOR") is None
        and bool(getattr(sys.stdout, "isatty", lambda: False)())
    )
    pal = _Palette(color_enabled)
    loc = f"skydive-agent {command}" if command != "skydive-agent" else "skydive-agent"
    lines = [
        pal.red(f"错误 · {exc.code} · 退出码 {exc.exit_code}"),
        f"  {pal.bold('位置：')}{loc}",
        f"  {pal.bold('原因：')}{message}",
        f"  {pal.bold('怎么改：')}{hint}",
    ]
    print("\n".join(lines), file=sys.stderr)
    return exc.exit_code


# ---------------------------------------------------------------------------
# Config + flag parsing
# ---------------------------------------------------------------------------


def _load_cfg(args: argparse.Namespace) -> AppConfig:
    from .context.experience_maintenance import MaintenanceError

    cfg_arg = getattr(args, "config", None) or DEFAULT_CONFIG
    cfg_path = Path(cfg_arg).expanduser()
    try:
        if cfg_path.is_file():
            cfg = load_config(cfg_path)
        elif cfg_arg != DEFAULT_CONFIG:
            raise MaintenanceError(
                "CONFIG_MISSING",
                f"配置文件不存在：{cfg_path}",
                path=str(cfg_path),
                hint="检查 --config 路径；或省略 --config 使用内置默认配置",
            )
        else:
            cfg = load_config(None)
    except MaintenanceError:
        raise
    except Exception as exc:
        raise MaintenanceError(
            "CONFIG_INVALID",
            f"配置文件解析失败：{exc}",
            path=str(cfg_path),
            hint="检查 TOML 语法（引号/括号/节名）；修正后重试，或加 --config 指向其他配置文件",
        ) from exc
    runs_override = getattr(args, "runs_dir", None)
    if runs_override:
        cfg.context.runs_dir = str(Path(runs_override).expanduser().resolve())
    memory_override = getattr(args, "memory_id", None)
    if memory_override:
        cfg.context.desktop_memory_id = str(memory_override)
    return cfg


def _store_path(args: argparse.Namespace, cfg: AppConfig) -> Path:
    """Store path honouring an explicit `--memory-id` even when persistent memory is off."""
    from .context.experience_maintenance import resolve_experience_store_path

    return resolve_experience_store_path(cfg, memory_id=getattr(args, "memory_id", None))


def _load_store(args: argparse.Namespace, cfg: AppConfig) -> Any:
    from .context.experience_maintenance import load_experience_store

    return load_experience_store(cfg, memory_id=getattr(args, "memory_id", None))


def _parse_int_flag(
    raw: str | None,
    *,
    flag: str,
    field: str,
    default: int,
    minimum: int,
    maximum: int | None = None,
) -> int:
    from .context.experience_maintenance import MaintenanceError

    if raw is None:
        return default
    bound = f"{minimum}–{maximum}" if maximum is not None else f">= {minimum}"
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError):
        raise MaintenanceError(
            "USAGE_ERROR",
            f"{flag} 需要整数，实际为 {raw!r}",
            field=field,
            hint=f"示例：{flag} {default}（范围 {bound}）",
        ) from None
    if value < minimum or (maximum is not None and value > maximum):
        raise MaintenanceError(
            "USAGE_ERROR",
            f"{flag} 超出允许范围：{value}",
            field=field,
            hint=f"允许范围：{bound}（示例：{flag} {default}）",
        )
    return value


def _parse_float_flag(
    raw: str | None,
    *,
    flag: str,
    field: str,
    minimum: float,
    maximum: float,
    example: str,
) -> float | None:
    from .context.experience_maintenance import MaintenanceError

    if raw is None:
        return None
    try:
        value = float(str(raw).strip())
    except (TypeError, ValueError):
        raise MaintenanceError(
            "USAGE_ERROR",
            f"{flag} 需要数字，实际为 {raw!r}",
            field=field,
            hint=f"示例：{flag} {example}（范围 {minimum:.2f}–{maximum:.2f}）",
        ) from None
    if not (minimum <= value <= maximum):
        raise MaintenanceError(
            "USAGE_ERROR",
            f"{flag} 超出允许范围：{value}",
            field=field,
            hint=f"允许范围：{minimum:.2f}–{maximum:.2f}（示例：{flag} {example}）",
        )
    return value


def _add_common_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--config",
        default=DEFAULT_CONFIG,
        metavar="PATH",
        help=f"配置文件路径（默认 {DEFAULT_CONFIG}；不存在时使用内置默认配置）",
    )
    parser.add_argument(
        "--runs-dir",
        dest="runs_dir",
        metavar="DIR",
        help="覆盖 context.runs_dir（经验库位于 <DIR>/<desktop_memory_id>/<experience.dir>/experiences.json）",
    )
    parser.add_argument(
        "--memory-id",
        dest="memory_id",
        metavar="ID",
        help="覆盖 context.desktop_memory_id（默认 desktop）",
    )
    parser.add_argument(
        "--json",
        dest="json",
        action="store_true",
        help="输出机器可读的 skydive.cli/v1 JSON 信封（结果到 stdout，错误到 stderr）",
    )
    parser.add_argument(
        "--color",
        choices=["auto", "always", "never"],
        default="auto",
        help="彩色输出策略（默认 auto：仅 TTY 启用；尊重 NO_COLOR）",
    )
    parser.add_argument("--no-color", dest="no_color", action="store_true", help="禁用彩色输出（等价于 --color=never）")


def register_experience_commands(experience_parser: argparse.ArgumentParser) -> None:
    """Attach ``list`` / ``edit`` / ``forget`` / ``delete`` to the ``experience`` parser."""
    sub = experience_parser.add_subparsers(dest="exp_cmd", required=True)

    p_list = sub.add_parser(
        "list",
        help="列出经验卡片（筛选 / 排序 / 分页）",
        description=(
            "列出经验库卡片；--json 输出 skydive.cli/v1 信封"
            "（items / total / limit / offset / next_cursor / status_counts / store）。"
        ),
        epilog=_EXAMPLES_LIST,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p_list.add_argument("--kind", metavar="KIND", help="按类型过滤：" + " | ".join(EXPERIENCE_KINDS))
    p_list.add_argument("--app", metavar="APP", help="按应用/域名过滤（精确匹配；≥3 字符支持不区分大小写子串匹配；空值不匹配任何卡片）")
    p_list.add_argument("--status", metavar="STATUS", help="按状态过滤：" + " | ".join(EXPERIENCE_STATUSES))
    p_list.add_argument("--min-confidence", dest="min_confidence", metavar="F", help="最低置信度（0.00–1.00，含边界）")
    p_list.add_argument("--sort", default="confidence", metavar="BY", help="排序字段：" + " | ".join(SORT_FIELDS))
    p_list.add_argument(
        "--target",
        metavar="PLATFORM",
        help="按目标平台过滤/取词表（macos | windows | linux | android；auto=本机）",
    )
    p_list.add_argument("--limit", default=None, metavar="N", help="每页条数（默认 20，范围 1–500）")
    p_list.add_argument("--offset", default=None, metavar="N", help="偏移量（默认 0；也可直接填上一页的 next_cursor）")
    _add_common_options(p_list)

    p_edit = sub.add_parser(
        "edit",
        help="按字段编辑经验卡片（支持 --dry-run）",
        description=(
            "校验并修改一张经验卡片的可编辑字段；写入前自动备份 .bak 并追加 "
            "experience_events.jsonl 审计，运行中的 runtime 下一次检索会按 mtime 自动重载。"
        ),
        epilog=_EXAMPLES_EDIT,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p_edit.add_argument("card_id", metavar="ID", help="经验卡片 id（如 exp_20261222T170800_4a1b2c）")
    p_edit.add_argument("--kind", metavar="KIND", help="卡片类型：" + " | ".join(EXPERIENCE_KINDS))
    p_edit.add_argument("--status", metavar="STATUS", help="状态：" + " | ".join(EXPERIENCE_STATUSES))
    p_edit.add_argument("--confidence", metavar="F", help="置信度 0.00–1.00")
    p_edit.add_argument("--goal-pattern", dest="goal_pattern", metavar="TEXT", help='归一化目标模式，如 "打开{app}"')
    p_edit.add_argument("--precondition", dest="preconditions", metavar="TEXT", help="适用前提说明")
    p_edit.add_argument("--playbook", action="append", metavar="TEXT", help="成功要点（可重复；整体替换原列表；传空字符串清空）")
    p_edit.add_argument("--failure-lesson", dest="failure_lesson", metavar="TEXT", help="失败教训文本")
    p_edit.add_argument("--do-not", dest="do_not", action="append", metavar="TEXT", help="不要做的事项（可重复；整体替换原列表）")
    p_edit.add_argument("--alias", dest="aliases", action="append", metavar="TEXT", help="别名 / ASR 误识别（可重复；整体替换原列表；传空字符串清空）")
    p_edit.add_argument("--app", dest="apps", action="append", metavar="APP", help="限定应用（可重复；整体替换 scope.apps）")
    p_edit.add_argument("--bundle-id", dest="bundle_ids", action="append", metavar="ID", help="限定 bundle id（可重复；整体替换 scope.bundle_ids）")
    p_edit.add_argument("--domain", dest="domains", action="append", metavar="DOMAIN", help="限定域名（可重复；整体替换 scope.domains）")
    p_edit.add_argument("--platform", dest="platform", metavar="PLATFORM", help="限定平台：（空）| macos | windows | linux | android")
    p_edit.add_argument("--dry-run", dest="dry_run", action="store_true", help="只校验并展示字段差异，不写入文件 / 备份 / 审计")
    p_edit.add_argument("--lock-timeout", dest="lock_timeout", default="10", metavar="SECONDS", help="等待经验库文件锁的秒数（默认 10）")
    _add_common_options(p_edit)

    p_search = sub.add_parser(
        "search",
        help="用真实检索引擎搜索经验，并预览首步注入块",
        description=(
            "按查询命中经验卡片（零 LLM 检索），并给出与运行时一致的首步注入装配预览"
            "（候选 Top 4 / 注入 ≤3 条 / ≤600 字符 / 截断与整条丢弃记账）。"
        ),
        epilog=_EXAMPLES_SEARCH,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p_search.add_argument("query", metavar="QUERY", help="检索词（如 \"整理下载目录里的发票\"）")
    p_search.add_argument("--kind", metavar="KIND", help="按类型过滤：" + " | ".join(EXPERIENCE_KINDS))
    p_search.add_argument("--app", metavar="APP", help="按应用/域名过滤（同时作为检索范围线索）")
    p_search.add_argument("--status", metavar="STATUS", help="按状态过滤：" + " | ".join(EXPERIENCE_STATUSES))
    p_search.add_argument("--min-confidence", dest="min_confidence", metavar="F", help="最低置信度（0.00–1.00）")
    p_search.add_argument("--target", metavar="PLATFORM", help="目标平台（决定应用词表与卡片平台比对）")
    p_search.add_argument("--top", default="5", metavar="N", help="展示命中条数（默认 5；不改变注入候选窗口 Top 4）")
    p_search.add_argument("--explain", action="store_true", help="展开评分分解与 matched_by")
    _add_common_options(p_search)

    p_show = sub.add_parser(
        "show",
        help="查看一张经验卡片的完整内容与最近反馈",
        description="展示卡片全部字段、证据引用与最近一次反馈记录。",
        epilog=_EXAMPLES_SHOW,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p_show.add_argument("card_id", metavar="ID", help="经验卡片 id")
    _add_common_options(p_show)

    p_add = sub.add_parser(
        "add",
        help="人工新增经验卡片（--file <json|yaml>）",
        description=(
            "从文件新增一张经验卡片（source=human）：按 routine.experience/v1 校验，"
            "缺省字段自动补全；写入前自动备份 .bak 并追加审计。"
        ),
        epilog=_EXAMPLES_ADD,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p_add.add_argument("--file", required=True, metavar="PATH", help="卡片文件（.json，或安装 PyYAML 后用 .yaml）")
    p_add.add_argument("--dry-run", dest="dry_run", action="store_true", help="只校验卡片，不写入文件 / 备份 / 审计")
    p_add.add_argument("--lock-timeout", dest="lock_timeout", default="10", metavar="SECONDS", help="等待经验库文件锁的秒数（默认 10）")
    _add_common_options(p_add)

    p_fb = sub.add_parser(
        "feedback",
        help="手工反馈一条经验（--helpful / --wrong）",
        description=(
            "认为这条经验有用 → 置信度上升；认为是错的 → 累计矛盾，连续两次自动退役。"
            "写入前自动备份 .bak 并追加审计。"
        ),
        epilog=_EXAMPLES_FEEDBACK,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p_fb.add_argument("card_id", metavar="ID", help="经验卡片 id")
    p_fb.add_argument("--helpful", action="store_true", help="认为这条经验有用（置信度 +0.10）")
    p_fb.add_argument("--wrong", action="store_true", help="认为这条经验是错的（矛盾 +1、置信度 −0.20；两次自动退役）")
    p_fb.add_argument("--note", default="", metavar="TEXT", help="备注（写入审计事件）")
    p_fb.add_argument("--dry-run", dest="dry_run", action="store_true", help="只展示影响，不写入文件 / 备份 / 审计")
    p_fb.add_argument("--lock-timeout", dest="lock_timeout", default="10", metavar="SECONDS", help="等待经验库文件锁的秒数（默认 10）")
    _add_common_options(p_fb)

    p_stats = sub.add_parser(
        "stats",
        help="经验库汇总（数量 / 平均置信度 / Top 应用 / 审计计数）",
        description="统计卡片数量（按 kind / status）、平均置信度、Top 应用、最旧与最新卡片，以及审计事件计数。",
        epilog=_EXAMPLES_STATS,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    _add_common_options(p_stats)

    p_doctor = sub.add_parser(
        "doctor",
        help="经验库自检（目录 / 快照 / 备份 / 上限 / 过期 / 加载耗时）",
        description="只读体检：目录可写性、快照与 .bak 可解析性、卡片上限、TTL 过期、索引加载耗时；不会修改任何文件。",
        epilog=_EXAMPLES_DOCTOR,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    _add_common_options(p_doctor)

    p_prune = sub.add_parser(
        "prune",
        help="按 TTL / 矛盾次数 / 低置信 / 上限预览或执行清理（默认只预览）",
        description=(
            "清理计划：到期（TTL）、矛盾 ≥ 2、置信 < 0.25 的活跃卡片退役；"
            "仍超过 max_per_app / max_records 时按置信最低、最近使用最旧淘汰。"
            "默认只预览（不写盘），加 --apply 才写入（自动备份 .bak 并追加 experience.cleanup 审计）。"
        ),
        epilog=_EXAMPLES_PRUNE,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p_prune.add_argument("--dry-run", dest="dry_run", action="store_true", help="只预览清理计划（默认行为，不写入文件 / 备份 / 审计）")
    p_prune.add_argument("--apply", action="store_true", help="执行清理计划（退役 / 淘汰并写入快照、备份与审计）")
    p_prune.add_argument("--lock-timeout", dest="lock_timeout", default="10", metavar="SECONDS", help="等待经验库文件锁的秒数（默认 10）")
    _add_common_options(p_prune)

    p_export = sub.add_parser(
        "export",
        help="导出卡片与统计到 JSON 文件（--anonymize 去掉证据路径与别名）",
        description=(
            "把经验库卡片与统计导出为 routine.experience.export/v1 JSON 文件，"
            "可用于备份或迁移到另一台机器后 `experience import`。"
        ),
        epilog=_EXAMPLES_EXPORT,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p_export.add_argument("path", metavar="PATH", help="导出文件路径（如 runs/backup/experiences.json）")
    p_export.add_argument("--anonymize", action="store_true", help="去掉证据路径（trace_ref / frames）与别名（aliases）")
    _add_common_options(p_export)

    p_import = sub.add_parser(
        "import",
        help="从导出文件导入卡片（按匹配键合并；冲突需 --merge）",
        description=(
            "导入 `experience export` 产物或 routine.experience.store/v1 快照："
            "新卡片直接新增；与库内卡片匹配键相同的卡片为冲突，"
            "未加 --merge 时退出码 3（先用 --dry-run 预览）；--merge 时按匹配键合并（重复导入幂等）。"
        ),
        epilog=_EXAMPLES_IMPORT,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p_import.add_argument("path", metavar="PATH", help="导入文件路径（JSON）")
    p_import.add_argument("--merge", action="store_true", help="按匹配键合并冲突卡片（重复导入幂等）")
    p_import.add_argument("--dry-run", dest="dry_run", action="store_true", help="只展示将新增 / 合并 / 冲突的数量，不写入文件 / 备份 / 审计")
    p_import.add_argument("--lock-timeout", dest="lock_timeout", default="10", metavar="SECONDS", help="等待经验库文件锁的秒数（默认 10）")
    _add_common_options(p_import)

    for cmd_name, help_text, desc in (
        (
            "forget",
            "物理删除经验卡片（<id> | --app APP | --all；批量需 --yes；别名 delete）",
            "物理删除经验卡片：按 id 直接执行（可加 --dry-run 预览）；--app / --all 批量删除需先 --dry-run 预览并加 --yes 确认。",
        ),
        (
            "delete",
            "experience forget 的别名：删除经验卡片",
            "物理删除经验卡片（等价于 `experience forget`）：按 id 直接执行；也支持 --app / --all（批量需 --yes）。",
        ),
    ):
        p_del = sub.add_parser(
            cmd_name,
            help=help_text,
            description=desc,
            epilog=_EXAMPLES_DELETE,
            formatter_class=argparse.RawDescriptionHelpFormatter,
        )
        p_del.add_argument("card_id", nargs="?", metavar="ID", help="经验卡片 id；省略时需配合 --app 或 --all")
        p_del.add_argument("--app", metavar="APP", help="删除匹配该应用/域名的全部卡片（精确或 ≥3 字符子串；空值不匹配；需 --yes 或 --dry-run）")
        p_del.add_argument("--all", dest="all_cards", action="store_true", help="删除经验库内全部卡片（需 --yes 或 --dry-run）")
        p_del.add_argument("--yes", action="store_true", help="确认执行批量删除（非交互环境必需）")
        p_del.add_argument("--dry-run", dest="dry_run", action="store_true", help="只展示将删除的卡片，不写入文件 / 备份 / 审计")
        p_del.add_argument("--lock-timeout", dest="lock_timeout", default="10", metavar="SECONDS", help="等待经验库文件锁的秒数（默认 10）")
        _add_common_options(p_del)


# ---------------------------------------------------------------------------
# Human renderers
# ---------------------------------------------------------------------------


def _render_list_human(data: dict[str, Any], *, cfg: AppConfig, palette: _Palette) -> str:
    from .context.experience_inject import card_summary
    from .context.experience_maintenance import resolve_experience_store_path
    from .context.experience_store import ExperienceCard

    store_path = data.get("store") or str(resolve_experience_store_path(cfg))
    counts = data.get("status_counts") or {}
    total_lib = int(data.get("library_total", 0))
    total = int(data.get("total", 0))
    items = data.get("items") or []
    bits = []
    for label, key in (("活跃", "active"), ("退役", "retired"), ("待升级", "promoted_to_routine"), ("已被替代", "superseded")):
        n = int(counts.get(key, 0))
        if n or key in ("active", "retired"):
            bits.append(f"{label} {n}")
    filters = data.get("filters") or {}
    active_filters: list[str] = []
    for key in ("kind", "app", "status"):
        if filters.get(key) is not None:
            active_filters.append(f"{key}={filters[key]}")
    if filters.get("min_confidence") is not None:
        active_filters.append(f"min_confidence={float(filters['min_confidence']):.2f}")
    if filters.get("target"):
        active_filters.append(f"target={filters['target']}")
    header = palette.cyan(palette.bold(f"经验库：{store_path}"))
    if active_filters and total != total_lib:
        header += f" · 筛选后 {total} 条 / 库内 {total_lib} 条（{' · '.join(bits)}，上限 {cfg.experience.max_records}）"
    else:
        header += f" · 共 {total_lib} 条（{' · '.join(bits)}，上限 {cfg.experience.max_records}）"
    lines = [header]
    if active_filters:
        lines.append(palette.dim(f"筛选：{' · '.join(active_filters)}；排序：{data.get('sort', 'confidence')}"))
    if not items:
        if total_lib == 0:
            lines.append("经验库为空。")
            lines.append(
                palette.dim(
                    "提示：确认 --runs-dir / --memory-id / --config 指向正确数据目录；新增经验会在任务终态自动入库。"
                )
            )
        else:
            lines.append("当前筛选条件下没有匹配的经验卡片。")
            lines.append(
                palette.dim(
                    "提示：放宽 --kind / --app / --status / --min-confidence 后重试；或运行 `skydive-agent experience list` 查看全部。"
                )
            )
        return "\n".join(lines)

    id_w, kind_w, status_w, conf_w, seen_w, summary_w = 30, 17, 19, 5, 5, 60
    header = (
        f"{_pad_display('ID', id_w)} {_pad_display('KIND', kind_w)} {_pad_display('STATUS', status_w)} "
        f"{_pad_display('CONF', conf_w)} {_pad_display('SEEN', seen_w)} GOAL / 摘要"
    )
    lines.append(palette.cyan(palette.bold(header)))
    for item in items:
        card = ExperienceCard.model_validate(item)
        conf = float(card.stats.confidence)
        summary = card_summary(card, max_card_chars=summary_w, low_confidence_marker=False)
        goal = card.goal_pattern.strip()
        text = f"{goal} — {summary}" if summary and summary != goal else goal
        status_cell = _pad_display(card.status, status_w)
        if card.status == "retired":
            status_cell = palette.dim(status_cell)
        elif card.status != "active":
            status_cell = palette.yellow(status_cell)
        conf_pad = _pad_display(f"{conf:.2f}", conf_w)
        conf_cell = palette.yellow(conf_pad) if conf < 0.6 else conf_pad
        row = (
            f"{_pad_display(card.id, id_w)} {_pad_display(card.kind, kind_w)} {status_cell} "
            f"{conf_cell} {_pad_display(str(card.stats.seen), seen_w)} {_truncate_display(text, summary_w + 30)}"
        )
        if card.status == "retired":
            row = palette.dim(row)
        lines.append(row)

    offset = int(data.get("offset", 0))
    lines.append(
        palette.dim(
            f"显示第 {offset + 1}–{offset + len(items)} 条 / 筛选后 {total} 条 / 库内 {total_lib} 条"
        )
    )
    nxt = data.get("next_cursor")
    if nxt:
        lines.append(palette.dim(f"下一页：加 `--offset {nxt}`（或 `--json` 读取 next_cursor）"))
    lines.append(
        palette.dim(
            "提示：编辑 `skydive-agent experience edit <id> --help` · 删除 `skydive-agent experience delete <id> --dry-run` · 机器可读 `--json`"
        )
    )
    return "\n".join(lines)


def _format_value(value: Any) -> str:
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False)
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def _render_diff_lines(changes: dict[str, dict[str, Any]], palette: _Palette) -> list[str]:
    lines: list[str] = []
    for field, diff in changes.items():
        old = _format_value(diff.get("old"))
        new = _format_value(diff.get("new"))
        lines.append(f"  · {palette.bold(field)}: {palette.dim(old)} → {palette.green(new)}")
    return lines


def _render_edit_human(result: dict[str, Any], *, palette: _Palette) -> str:
    card_id = result.get("id", "")
    changes = result.get("changes") or {}
    if not result.get("changed"):
        return "\n".join(
            [
                palette.green(f"✓ 无需修改：{card_id} 的字段值没有变化（未写入文件）"),
                palette.dim(
                    "提示：用 `skydive-agent experience edit --help` 查看可编辑字段；或 `experience list --json` 查看当前值。"
                ),
            ]
        )
    lines: list[str] = []
    count = len(changes)
    if result.get("dry_run"):
        lines.append(palette.yellow(f"预演（未写入）：将更新 {card_id}（{count} 个字段）"))
    else:
        lines.append(palette.green(f"✓ 已更新 {card_id}（{count} 个字段）"))
    lines.extend(_render_diff_lines(changes, palette))
    if result.get("dry_run"):
        backup = result.get("backup") or (str(result.get("store", "")) + ".bak")
        lines.append(palette.dim(f"提示：去掉 --dry-run 以写入；写入前旧快照自动备份为 {backup}。"))
        lines.append(palette.dim("运行中的 runtime 下一次首步检索会按 mtime 自动重载经验库。"))
    else:
        lines.append(palette.dim(f"已写入：{result.get('store')}"))
        lines.append(palette.dim(f"旧快照备份：{result.get('backup')}"))
        lines.append(palette.dim("提示：运行中的 runtime 下一次首步检索会按 mtime 自动重载；验证：`skydive-agent experience list --json`。"))
    return "\n".join(lines)


def _card_brief(card: dict[str, Any]) -> str:
    stats = card.get("stats") or {}
    return (
        f"{card.get('id')} · {card.get('kind')} · status={card.get('status')} · "
        f"conf={float(stats.get('confidence', 0.0)):.2f} · {card.get('goal_pattern', '')}"
    )


def _render_delete_single_human(result: dict[str, Any], *, palette: _Palette) -> str:
    card = result.get("card") or {}
    if result.get("dry_run"):
        return "\n".join(
            [
                palette.yellow("预演（未写入）：将删除 1 条经验卡片"),
                "  · " + _card_brief(card),
                palette.dim(f"提示：去掉 --dry-run 执行删除；删除前旧快照自动备份为 {result.get('store')}.bak。"),
            ]
        )
    lines = [
        palette.green(
            f"✓ 已删除 {result.get('id')}（{card.get('kind')} · {card.get('goal_pattern')}）· 剩余 {result.get('remaining')} 条"
        ),
        palette.dim(f"已写入：{result.get('store')}"),
        palette.dim(f"旧快照备份：{result.get('backup')}"),
        palette.dim("提示：运行中的 runtime 下一次首步检索会自动重载；如需恢复可用备份文件覆盖。"),
    ]
    return "\n".join(lines)


def _render_delete_batch_human(result: dict[str, Any], *, palette: _Palette) -> str:
    items = result.get("items") or []
    if result.get("dry_run"):
        lines = [palette.yellow(f"预演（未写入）：将删除 {result.get('would_delete', len(items))} 条经验卡片")]
        lines.extend("  · " + _card_brief(card) for card in items)
        lines.append(palette.dim(f"提示：加 --yes 确认删除；删除前旧快照自动备份为 {result.get('store')}.bak。"))
        return "\n".join(lines)
    lines = [
        palette.green(
            f"✓ 已删除 {result.get('deleted_count', len(items))} 条经验卡片 · 剩余 {result.get('remaining')} 条"
        )
    ]
    lines.extend("  · " + _card_brief(card) for card in items)
    lines.append(palette.dim(f"已写入：{result.get('store')} · 旧快照备份：{result.get('backup')}"))
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Command handlers
# ---------------------------------------------------------------------------


def _parse_lock_timeout(args: argparse.Namespace) -> float:
    raw = getattr(args, "lock_timeout", None)
    value = _parse_float_flag(raw, flag="--lock-timeout", field="lock_timeout", minimum=0.0, maximum=3600.0, example="10")
    return 10.0 if value is None else value


def _cmd_list(args: argparse.Namespace, cfg: AppConfig, color_enabled: bool) -> tuple[dict[str, Any], str]:
    limit = _parse_int_flag(args.limit, flag="--limit", field="limit", default=20, minimum=1, maximum=500)
    offset = _parse_int_flag(args.offset, flag="--offset", field="offset", default=0, minimum=0)
    min_conf = _parse_float_flag(
        args.min_confidence,
        flag="--min-confidence",
        field="min_confidence",
        minimum=0.0,
        maximum=1.0,
        example="0.60",
    )
    from .context.experience_maintenance import list_experience_cards

    store = _load_store(args, cfg)
    data = list_experience_cards(
        store,
        kind=args.kind,
        app=args.app,
        status=args.status,
        min_confidence=min_conf,
        sort=args.sort,
        limit=limit,
        offset=offset,
        target=args.target,
    )
    return data, _render_list_human(data, cfg=cfg, palette=_Palette(color_enabled))


def _build_edit_changes(args: argparse.Namespace) -> dict[str, Any]:
    from .context.experience_maintenance import MaintenanceError

    changes: dict[str, Any] = {}
    for attr, key in (
        ("kind", "kind"),
        ("status", "status"),
        ("goal_pattern", "goal_pattern"),
        ("preconditions", "preconditions"),
        ("failure_lesson", "failure_lesson"),
    ):
        value = getattr(args, attr, None)
        if value is not None:
            changes[key] = value
    if args.confidence is not None:
        changes["confidence"] = _parse_float_flag(
            args.confidence,
            flag="--confidence",
            field="confidence",
            minimum=0.0,
            maximum=1.0,
            example="0.82",
        )
    if args.aliases is not None:
        changes["aliases"] = list(args.aliases)
    if args.playbook is not None:
        changes["playbook"] = list(args.playbook)
    if args.do_not is not None:
        changes["do_not"] = list(args.do_not)
    scope: dict[str, Any] = {}
    if args.apps is not None:
        scope["apps"] = list(args.apps)
    if args.bundle_ids is not None:
        scope["bundle_ids"] = list(args.bundle_ids)
    if args.domains is not None:
        scope["domains"] = list(args.domains)
    if args.platform is not None:
        scope["platform"] = args.platform
    if scope:
        changes["scope"] = scope
    if not changes:
        raise MaintenanceError(
            "VALIDATION_ERROR",
            "没有指定要修改的字段",
            hint=(
                "至少指定一个：--status / --confidence / --goal-pattern / --playbook / "
                "--failure-lesson / --do-not / --alias / --app / --domain / --platform；"
                "运行 `skydive-agent experience edit --help` 查看示例"
            ),
        )
    return changes


def _cmd_edit(args: argparse.Namespace, cfg: AppConfig, color_enabled: bool) -> tuple[dict[str, Any], str]:
    from .context.experience_maintenance import MaintenanceError, edit_experience

    store_path = _store_path(args, cfg)
    try:
        changes = _build_edit_changes(args)
        lock_timeout = _parse_lock_timeout(args)
    except MaintenanceError as exc:
        if exc.path is None:
            exc.path = str(store_path)
        raise
    result = edit_experience(
        store_path,
        args.card_id,
        changes,
        config=cfg.experience,
        dry_run=bool(args.dry_run),
        actor="cli",
        lock_timeout_s=lock_timeout,
    )
    return result, _render_edit_human(result, palette=_Palette(color_enabled))


def _cmd_delete(args: argparse.Namespace, cfg: AppConfig, color_enabled: bool) -> tuple[dict[str, Any], str]:
    from .context.experience_maintenance import (
        MaintenanceError,
        delete_experience,
        delete_experiences,
        list_card_ids,
    )

    store_path = _store_path(args, cfg)
    card_id = (args.card_id or "").strip()
    use_app = args.app is not None
    use_all = bool(args.all_cards)
    target_count = sum([1 if card_id else 0, 1 if use_app else 0, 1 if use_all else 0])
    if target_count == 0:
        raise MaintenanceError(
            "USAGE_ERROR",
            "缺少删除目标：请提供 <id>、--app APP 或 --all 之一",
            path=str(store_path),
            field="id",
            hint="示例：`skydive-agent experience delete <id> --dry-run`、`experience forget --app Chrome --dry-run` 或 `experience forget --all --yes`",
        )
    if target_count > 1:
        raise MaintenanceError(
            "USAGE_ERROR",
            "删除目标冲突：<id>、--app、--all 只能指定一个",
            path=str(store_path),
            field="id",
            hint="一次只能选一种目标；先用 --dry-run 预览将删除的卡片，再加 --yes 执行批量删除",
        )
    try:
        lock_timeout = _parse_lock_timeout(args)
    except MaintenanceError as exc:
        if exc.path is None:
            exc.path = str(store_path)
        raise
    palette = _Palette(color_enabled)

    if card_id:
        result = delete_experience(
            store_path,
            card_id,
            config=cfg.experience,
            dry_run=bool(args.dry_run),
            actor="cli",
            lock_timeout_s=lock_timeout,
        )
        return result, _render_delete_single_human(result, palette=palette)

    # Batch target resolution from a read-only snapshot (duplicates/race handled inside delete_experiences).
    existing_store = _load_store(args, cfg)
    if use_app:
        ids = list_card_ids(existing_store, app=args.app)
        label = f"应用 {args.app}"
    else:
        ids = list_card_ids(existing_store)
        label = "全部卡片"
    if not ids:
        reason = "经验库为空，没有可删除的卡片" if use_all else f"经验库中没有匹配 {label} 的卡片"
        raise MaintenanceError(
            "NOT_FOUND",
            f"删除目标为空：{reason}",
            path=str(store_path),
            field="id",
            hint="运行 `skydive-agent experience list` 查看可用卡片；确认 --runs-dir/--memory-id 指向正确目录",
        )
    dry_run = bool(args.dry_run)
    if not dry_run and not args.yes:
        raise MaintenanceError(
            "NEEDS_CONFIRM",
            f"批量删除需要确认：将删除 {len(ids)} 张经验卡片（{label}）",
            path=str(store_path),
            field="yes",
            hint=(
                f"将删除 {len(ids)} 条（{label}）；确认后加 --yes 执行，或先用 --dry-run 预览。"
                "非交互环境不会弹出询问。"
            ),
        )
    result = delete_experiences(
        store_path,
        ids,
        config=cfg.experience,
        dry_run=dry_run,
        actor="cli",
        lock_timeout_s=lock_timeout,
    )
    return result, _render_delete_batch_human(result, palette=palette)


def _cmd_search(args: argparse.Namespace, cfg: AppConfig, color_enabled: bool) -> tuple[dict[str, Any], str]:
    from .context.experience_maintenance import search_experiences

    top = _parse_int_flag(args.top, flag="--top", field="top", default=5, minimum=1, maximum=100)
    min_conf = _parse_float_flag(
        args.min_confidence,
        flag="--min-confidence",
        field="min_confidence",
        minimum=0.0,
        maximum=1.0,
        example="0.60",
    )
    data = search_experiences(
        _store_path(args, cfg),
        args.query,
        app=args.app,
        kind=args.kind,
        status=args.status,
        min_confidence=min_conf,
        limit=top,
        explain=bool(args.explain),
        target=args.target,
        config=cfg.experience,
    )
    palette = _Palette(color_enabled)
    lines = [
        palette.cyan(palette.bold(f"查询：{args.query}"))
        + f" · 命中 {data['total']} 条 · 库内 {data['library_total']} 条"
    ]
    for index, item in enumerate(data["items"], start=1):
        hit = item.get("hit") or {}
        lines.append(
            palette.bold(f"{index}) {item['id']}  {item['kind']}")
            + f"  score {float(hit.get('score', 0.0)):.2f}  conf {float(item['stats']['confidence']):.2f}"
        )
        if args.explain and hit:
            breakdown = hit.get("breakdown") or {}
            detail = "  ".join(f"{k}={float(v):.2f}" for k, v in breakdown.items())
            lines.append(palette.dim(f"   breakdown: {detail}"))
            matched = hit.get("matched_by") or []
            if matched:
                lines.append(palette.dim(f"   matched_by: {', '.join(matched)}"))
    preview = data.get("inject_preview") or {}
    lines.append(palette.dim(f"首步注入预览：{preview.get('meta', '')}"))
    if preview.get("notice"):
        lines.append(palette.yellow(f"  {preview['notice']}"))
    if not data["items"]:
        lines.append(palette.dim("提示：换关键词，或先 `experience list` 看现有卡片"))
    return data, "\n".join(lines)


def _cmd_show(args: argparse.Namespace, cfg: AppConfig, color_enabled: bool) -> tuple[dict[str, Any], str]:
    from .context.experience_maintenance import _audit_entries, find_card
    from .context.experience_store import ExperienceStore

    store = ExperienceStore.from_file(_store_path(args, cfg), config=cfg.experience, quarantine_corrupt=False)
    card = find_card(store, args.card_id)
    last_feedback = None
    for entry in reversed(_audit_entries(_store_path(args, cfg))):
        if entry.get("event") == "experience.feedback" and entry.get("id") == card.id:
            last_feedback = entry
            break
    data = {
        "card": card.model_dump(by_alias=True, mode="json"),
        "store": str(_store_path(args, cfg)),
        "last_feedback": last_feedback,
    }
    palette = _Palette(color_enabled)
    stats = card.stats
    apps = "、".join(card.scope.apps) if card.scope.apps else "（不限）"
    domains = "、".join(card.scope.domains) if card.scope.domains else "（不限）"
    platform = card.scope.platform or "（不限）"
    lines = [
        palette.cyan(palette.bold(f"{card.id}  ·  {card.kind}  ·  {card.status}")),
        f"目标模式：{card.goal_pattern}",
        f"别名：{'、'.join(card.aliases) if card.aliases else '（无）'}",
        f"范围：apps={apps} · domains={domains} · platform={platform}",
        f"置信度：{float(stats.confidence):.2f} · seen={stats.seen} · 有效反馈={stats.success_after_hint} · 矛盾={stats.contradictions}",
        f"更新时间：{card.updated_at} · 最近使用：{stats.last_used}",
    ]
    if card.playbook:
        lines.append("要点：")
        lines.extend(f"  · {item}" for item in card.playbook)
    if card.failure_lesson:
        lines.append(f"教训：{card.failure_lesson}")
    if card.do_not:
        lines.append("不要做：")
        lines.extend(f"  · {item}" for item in card.do_not)
    if card.evidence.events_idx or card.evidence.frames:
        lines.append(
            f"证据：events_idx={card.evidence.events_idx or '（无）'} frames={len(card.evidence.frames)}"
        )
    if last_feedback:
        lines.append(
            palette.dim(
                f"最近反馈：{last_feedback.get('outcome')} · {last_feedback.get('reason')} "
                f"· Δconf {last_feedback.get('delta_confidence')}"
            )
        )
    else:
        lines.append(palette.dim("最近反馈：（无）"))
    lines.append(palette.dim("提示：修改用 `skydive-agent experience edit <id> --help`；反馈用 `experience feedback <id> --helpful|--wrong`"))
    return data, "\n".join(lines)


def _load_card_payload(path: str) -> dict[str, Any]:
    """Read a card file (JSON, or YAML when PyYAML is installed)."""
    from .context.experience_maintenance import MaintenanceError

    file_path = Path(path).expanduser()
    if not file_path.is_file():
        raise MaintenanceError(
            "VALIDATION_ERROR",
            f"卡片文件不存在：{file_path}",
            path=str(file_path),
            field="file",
            hint="检查 --file 路径；可先用 --dry-run 验证卡片内容",
        )
    text = file_path.read_text(encoding="utf-8")
    if file_path.suffix.lower() in (".yaml", ".yml"):
        try:
            import yaml  # type: ignore[import-not-found]
        except Exception:
            raise MaintenanceError(
                "VALIDATION_ERROR",
                "当前环境未安装 PyYAML，无法解析 YAML 卡片",
                path=str(file_path),
                field="file",
                hint="改用 JSON 文件（`experience add --file card.json`），或安装 PyYAML：pip install pyyaml",
            ) from None
        try:
            payload = yaml.safe_load(text)
        except Exception as exc:
            raise MaintenanceError(
                "SCHEMA_INVALID",
                f"YAML 解析失败：{exc}",
                path=str(file_path),
                field="file",
                hint="检查 YAML 语法；或改用 JSON 文件",
            ) from exc
    else:
        try:
            payload = json.loads(text)
        except ValueError as exc:
            raise MaintenanceError(
                "SCHEMA_INVALID",
                f"JSON 解析失败：{exc}",
                path=str(file_path),
                field="file",
                hint="检查 JSON 语法（引号/逗号）；或改用 YAML（需安装 PyYAML）",
            ) from exc
    if not isinstance(payload, dict):
        raise MaintenanceError(
            "SCHEMA_INVALID",
            "卡片文件必须是一个对象",
            path=str(file_path),
            field="file",
            hint='示例：{"kind": "failure_lesson", "goal_pattern": "…", "failure_lesson": "…"}',
        )
    return payload


def _cmd_add(args: argparse.Namespace, cfg: AppConfig, color_enabled: bool) -> tuple[dict[str, Any], str]:
    from .context.experience_maintenance import add_experience

    payload = _load_card_payload(args.file)
    result = add_experience(
        _store_path(args, cfg),
        payload,
        config=cfg.experience,
        actor="cli",
        dry_run=bool(args.dry_run),
        lock_timeout_s=_parse_lock_timeout(args),
    )
    palette = _Palette(color_enabled)
    card = result["card"]
    title = "预演（未写入）" if result["dry_run"] else "✓ 已新增"
    lines = [
        palette.green(palette.bold(f"{title}：{card['id']}（{card['kind']}）"))
        if not result["dry_run"]
        else palette.yellow(palette.bold(f"{title}：{card['id']}（{card['kind']}）"))
    ]
    lines.append(f"目标模式：{card['goal_pattern']}")
    if card.get("playbook"):
        lines.extend(f"  · {item}" for item in card["playbook"])
    if card.get("failure_lesson"):
        lines.append(f"教训：{card['failure_lesson']}")
    lines.append(palette.dim(f"置信度：{float(card['stats']['confidence']):.2f} · 来源：{card['source']}"))
    if result["dry_run"]:
        lines.append(palette.dim("提示：去掉 --dry-run 即可写入（写入前自动备份 .bak 并追加审计）"))
    else:
        lines.append(palette.dim(f"已写入：{result['store']} · 备份：{result['store']}.bak"))
    return result, "\n".join(lines)


def _cmd_feedback(args: argparse.Namespace, cfg: AppConfig, color_enabled: bool) -> tuple[dict[str, Any], str]:
    from .context.experience_maintenance import MaintenanceError, record_manual_feedback

    if args.helpful and args.wrong:
        raise MaintenanceError(
            "USAGE_ERROR",
            "--helpful 与 --wrong 不能同时使用",
            field="outcome",
            hint="二选一：--helpful（认为有用）或 --wrong（认为是错的）",
        )
    if not args.helpful and not args.wrong:
        raise MaintenanceError(
            "USAGE_ERROR",
            "缺少反馈类型",
            field="outcome",
            hint="二选一：--helpful（认为有用）或 --wrong（认为是错的）",
        )
    outcome = "helpful" if args.helpful else "wrong"
    result = record_manual_feedback(
        _store_path(args, cfg),
        args.card_id,
        outcome=outcome,
        note=args.note or "",
        config=cfg.experience,
        actor="cli",
        dry_run=bool(args.dry_run),
        lock_timeout_s=_parse_lock_timeout(args),
    )
    palette = _Palette(color_enabled)
    delta = result.get("delta_confidence")
    delta_text = "—" if delta is None else f"{float(delta):+.2f}"
    title = "预演（未写入）" if result["dry_run"] else "✓ 已记录反馈"
    lines = [
        palette.green(palette.bold(f"{title}：{result['id']} · {outcome}"))
        if not result["dry_run"]
        else palette.yellow(palette.bold(f"{title}：{result['id']} · {outcome}")),
        f"动作：{result['action']} · 置信度 {float(result['confidence']):.2f}（Δ {delta_text}）· 状态 {result['status']}",
    ]
    if result.get("note"):
        lines.append(f"备注：{result['note']}")
    if result["action"] == "retired":
        lines.append(palette.dim("提示：这条卡片已累计 2 次矛盾并自动退役，不再参与检索与注入"))
    elif result["action"] == "contradiction":
        lines.append(palette.dim("提示：再错一次就会自动退役；可用 `experience edit <id> --status active` 撤销"))
    return result, "\n".join(lines)


def _cmd_stats(args: argparse.Namespace, cfg: AppConfig, color_enabled: bool) -> tuple[dict[str, Any], str]:
    from .context.experience_maintenance import experience_stats

    data = experience_stats(_store_path(args, cfg), config=cfg.experience)
    palette = _Palette(color_enabled)
    lines = [
        palette.cyan(palette.bold(f"经验库：{data['store']}")),
        f"卡片：{data['library_total']} 条（活跃 {data['active']} · 退役 {data['retired']} · 过期 {data['expired']}）· 上限 {data['max_records']}",
        f"平均置信度：{float(data['avg_confidence']):.2f}",
        "类型：" + " · ".join(f"{kind} {count}" for kind, count in data["by_kind"].items()),
    ]
    if data["top_apps"]:
        lines.append("Top 应用：" + " · ".join(f"{item['app']}×{item['count']}" for item in data["top_apps"][:5]))
    if data.get("oldest"):
        lines.append(f"最旧：{data['oldest']['id']}（{data['oldest']['updated_at']}）")
    if data.get("newest"):
        lines.append(f"最新：{data['newest']['id']}（{data['newest']['updated_at']}）")
    lines.append(
        palette.dim(
            f"审计：记录 {data['recorded_total']} · 更新 {data['updated_total']} · "
            f"反馈 {data['feedback_total']} · 删除 {data['forgotten_total']}"
        )
    )
    return data, "\n".join(lines)


def _cmd_doctor(args: argparse.Namespace, cfg: AppConfig, color_enabled: bool) -> tuple[dict[str, Any], str]:
    from .context.experience_maintenance import experience_doctor

    data = experience_doctor(_store_path(args, cfg), config=cfg.experience)
    palette = _Palette(color_enabled)
    summary = data["summary"]
    lines = [palette.cyan(palette.bold(f"经验库体检：{data['store']}"))]
    icons = {"ok": "✓", "warn": "!", "error": "✗"}
    for check in data["checks"]:
        severity = check["severity"]
        paint = {"ok": palette.green, "warn": palette.yellow, "error": palette.red}[severity]
        lines.append(paint(f"{icons[severity]} {check['id']}: {check['message']}"))
        if check.get("hint"):
            lines.append(palette.dim(f"    怎么改：{check['hint']}"))
    verdict = (
        palette.green("通过：没有 ERROR")
        if summary["errors"] == 0
        else palette.red(f"未通过：{summary['errors']} 个 ERROR")
    )
    lines.append(f"{verdict}（错误 {summary['errors']} · 警告 {summary['warnings']} · 通过 {summary['ok']}）")
    return data, "\n".join(lines)


def _render_prune_human(data: dict[str, Any], *, palette: _Palette) -> str:
    counts = data.get("counts") or {}
    limits = data.get("limits") or {}
    retired = int(counts.get("retired", 0))
    deleted = int(counts.get("deleted", 0))
    kept = int(counts.get("kept", 0))
    items = data.get("items") or []
    lines: list[str] = []
    if data.get("dry_run"):
        if data.get("changed"):
            lines.append(
                palette.yellow(
                    palette.bold(f"将处理 {retired + deleted} 条（未执行；加 --apply 才会写入）：")
                )
            )
        else:
            lines.append(palette.green("无需清理：0 条需要处理"))
    else:
        if data.get("changed"):
            lines.append(
                palette.green(palette.bold(f"✓ 已清理：退役 {retired} 条 · 删除 {deleted} 条 · 保留 {kept} 条"))
            )
        else:
            lines.append(palette.dim("无需清理：没有需要退役或淘汰的卡片（未写入文件）"))
    pending = [i for i in items if i.get("action") in ("retire", "delete")]
    keeps = [i for i in items if i.get("action") == "keep"]
    shown: list[dict[str, Any]] = pending[:30]
    for item in shown:
        action = str(item.get("action", ""))
        paint = palette.yellow if action == "retire" else palette.red
        lines.append(f"  {paint(f'{action:<7}')} {item.get('id', '')}  {item.get('detail', '')}")
    if len(pending) > len(shown):
        lines.append(palette.dim(f"  … 其余 {len(pending) - len(shown)} 条见 --json 输出"))
    for item in keeps[:5]:
        lines.append(palette.dim(f"  keep    {item.get('id', '')}  {item.get('detail', '')}"))
    if len(keeps) > 5:
        lines.append(palette.dim(f"  … 其余 {len(keeps) - 5} 条保留"))
    evicted = len([i for i in pending if i.get("action") == "delete"])
    check = (
        f"上限检查：活跃 {limits.get('active_before', counts.get('active_before', 0))} → "
        f"{limits.get('active_after', counts.get('active_after', 0))} / {limits.get('max_records', '?')}"
        f" · 单应用 ≤ {limits.get('max_per_app', '?')}"
        f" · TTL {limits.get('ttl_days', '?')} 天"
    )
    check += f" → 命中上限淘汰 {evicted} 条" if evicted else " → 无需淘汰"
    lines.append(check)
    if data.get("dry_run"):
        if data.get("changed"):
            lines.append(
                palette.dim(
                    "提示：确认后加 --apply 执行（写入前自动备份 .bak 并追加 experience.cleanup 审计）；"
                    "机器可读加 --json"
                )
            )
    elif data.get("changed"):
        if data.get("backup"):
            lines.append(palette.dim(f"已写入：{data.get('store')} · 备份：{data['backup']}"))
        if data.get("audit_path"):
            lines.append(palette.dim(f"审计：experience.cleanup 已追加到 {data['audit_path']}"))
    return "\n".join(lines)


def _cmd_prune(args: argparse.Namespace, cfg: AppConfig, color_enabled: bool) -> tuple[dict[str, Any], str]:
    from .context.experience_maintenance import MaintenanceError, prune_experiences

    if args.apply and args.dry_run:
        raise MaintenanceError(
            "USAGE_ERROR",
            "--apply 与 --dry-run 不能同时使用",
            field="apply",
            hint="默认只预览（等价 --dry-run）；确认后只用 --apply 执行，例如 `experience prune --apply`",
        )
    try:
        lock_timeout = _parse_lock_timeout(args)
    except MaintenanceError as exc:
        if exc.path is None:
            exc.path = str(_store_path(args, cfg))
        raise
    result = prune_experiences(
        _store_path(args, cfg),
        apply=bool(args.apply),
        config=cfg.experience,
        actor="cli",
        lock_timeout_s=lock_timeout,
    )
    return result, _render_prune_human(result, palette=_Palette(color_enabled))


def _format_bytes(num: int) -> str:
    if num < 1024:
        return f"{num} B"
    if num < 1024 * 1024:
        return f"{num / 1024:.1f} KB"
    return f"{num / (1024 * 1024):.1f} MB"


def _cmd_export(args: argparse.Namespace, cfg: AppConfig, color_enabled: bool) -> tuple[dict[str, Any], str]:
    from .context.experience_maintenance import export_experiences

    data = export_experiences(
        _store_path(args, cfg),
        args.path,
        anonymize=bool(args.anonymize),
        config=cfg.experience,
    )
    palette = _Palette(color_enabled)
    anon = " · 已匿名化（去掉证据路径与别名）" if data["anonymized"] else ""
    lines = [
        palette.green(palette.bold(f"✓ 已导出 {data['count']} 张卡片 → {data['path']}"))
        + palette.dim(f"（{_format_bytes(int(data['bytes']))}{anon}）"),
        palette.dim(f"格式：{data['schema']} · 导出时间：{data['exported_at']}"),
        palette.dim(f"提示：迁移到另一台机器：`skydive-agent experience import {data['path']} --dry-run` 先预览"),
    ]
    return data, "\n".join(lines)


def _cmd_import(args: argparse.Namespace, cfg: AppConfig, color_enabled: bool) -> tuple[dict[str, Any], str]:
    from .context.experience_maintenance import MaintenanceError, import_experiences

    try:
        lock_timeout = _parse_lock_timeout(args)
    except MaintenanceError as exc:
        if exc.path is None:
            exc.path = str(_store_path(args, cfg))
        raise
    data = import_experiences(
        _store_path(args, cfg),
        args.path,
        merge=bool(args.merge),
        dry_run=bool(args.dry_run),
        config=cfg.experience,
        actor="cli",
        lock_timeout_s=lock_timeout,
    )
    palette = _Palette(color_enabled)
    counts = data.get("counts") or {}
    bits = f"新增 {counts.get('added', 0)} 张 · 合并 {counts.get('merged', 0)} 张 · 冲突 {counts.get('conflicts', 0)} 张（共 {counts.get('incoming', 0)} 张）"
    if data.get("dry_run"):
        header = palette.yellow(palette.bold(f"预演（未写入）：{bits}"))
    elif data.get("changed"):
        header = palette.green(palette.bold(f"✓ 已导入：{bits}"))
    else:
        header = palette.dim(f"无需导入：{bits}（未写入文件）")
    lines = [
        header,
        palette.dim(f"来源：{data['source']} → {data['store']}"),
    ]
    actions = {"add": palette.green, "merge": palette.cyan, "conflict": palette.yellow}
    labels = {"add": "add   ", "merge": "merge ", "conflict": "冲突  "}
    for item in (data.get("items") or [])[:12]:
        action = str(item.get("action", ""))
        paint = actions.get(action, palette.dim)
        lines.append(f"  {paint(labels.get(action, action))} {item.get('id', '')}  {item.get('kind', '')}  {item.get('goal_pattern', '')}")
    if len(data.get("items") or []) > 12:
        lines.append(palette.dim(f"  … 其余 {len(data['items']) - 12} 条见 --json 输出"))
    if data.get("dry_run"):
        if counts.get("conflicts") and not args.merge:
            lines.append(
                palette.dim(
                    "提示：有冲突卡片，直接导入会退出码 3；加 --merge 按匹配键合并导入，或去掉 --dry-run 仅当无冲突时执行"
                )
            )
        else:
            lines.append(palette.dim("提示：去掉 --dry-run 执行导入（写入前自动备份 .bak 并追加审计）"))
    elif data.get("changed"):
        if data.get("backup"):
            lines.append(palette.dim(f"已写入：{data.get('store')}（库内共 {data.get('library_total', 0)} 张）· 备份：{data['backup']}"))
        if data.get("audit_path"):
            lines.append(palette.dim(f"审计：已追加到 {data['audit_path']}"))
    return data, "\n".join(lines)


def run_experience_cli(args: argparse.Namespace) -> int:
    from .context.experience_maintenance import MaintenanceError

    started = time.perf_counter()
    sub = getattr(args, "exp_cmd", "")
    command = f"experience.{sub}"
    json_mode = bool(getattr(args, "json", False))
    color_enabled = _color_enabled(args)
    try:
        cfg = _load_cfg(args)
        if sub == "list":
            data, human = _cmd_list(args, cfg, color_enabled)
        elif sub == "search":
            data, human = _cmd_search(args, cfg, color_enabled)
        elif sub == "show":
            data, human = _cmd_show(args, cfg, color_enabled)
        elif sub == "add":
            data, human = _cmd_add(args, cfg, color_enabled)
        elif sub == "feedback":
            data, human = _cmd_feedback(args, cfg, color_enabled)
        elif sub == "stats":
            data, human = _cmd_stats(args, cfg, color_enabled)
        elif sub == "doctor":
            data, human = _cmd_doctor(args, cfg, color_enabled)
        elif sub == "prune":
            data, human = _cmd_prune(args, cfg, color_enabled)
        elif sub == "export":
            data, human = _cmd_export(args, cfg, color_enabled)
        elif sub == "import":
            data, human = _cmd_import(args, cfg, color_enabled)
        elif sub == "edit":
            data, human = _cmd_edit(args, cfg, color_enabled)
        elif sub in ("forget", "delete"):
            data, human = _cmd_delete(args, cfg, color_enabled)
        else:
            raise MaintenanceError(
                "USAGE_ERROR",
                f"未知的子命令：{sub}",
                hint=(
                    "可用子命令：list | search | show | add | edit | feedback | stats | doctor | "
                    "forget | delete | prune | export | import"
                ),
            )
    except MaintenanceError as exc:
        return render_error(
            exc,
            command=command,
            json_mode=json_mode,
            color_enabled=color_enabled,
            elapsed_ms=(time.perf_counter() - started) * 1000.0,
        )
    except Exception as exc:  # never leak a raw traceback to operators
        wrapped = MaintenanceError(
            "EXECUTION_FAILED",
            f"执行失败：{exc}",
            hint="查看日志，或用 --runs-dir / --config 确认数据目录；如持续失败请附上 `--json` 输出反馈",
        )
        return render_error(
            wrapped,
            command=command,
            json_mode=json_mode,
            color_enabled=color_enabled,
            elapsed_ms=(time.perf_counter() - started) * 1000.0,
        )
    elapsed_ms = (time.perf_counter() - started) * 1000.0
    if json_mode:
        print(
            json.dumps(build_ok_envelope(command, data, elapsed_ms=elapsed_ms), ensure_ascii=False, indent=2)
        )
    else:
        print(human)
    return 0
