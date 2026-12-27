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
EXPERIENCE_SUBCOMMANDS: tuple[str, ...] = ("list", "edit", "forget", "delete")

EXPERIENCE_HELP_EPILOG = """子命令：
  list    列出卡片（--kind/--app/--status/--min-confidence/--sort/--limit/--offset）
  edit    编辑卡片字段（--confidence/--status/--playbook/--alias/--app/--dry-run …）
  forget  物理删除（<id> | --app APP | --all；批量需 --yes；别名 delete）
  delete  与 forget 等价的别名（支持 <id> | --app APP | --all；批量需 --yes）

示例：
  skydive-agent experience list
  skydive-agent experience list --kind failure_lesson --json
  skydive-agent experience edit exp_xxx --confidence 0.90 --status retired --dry-run
  skydive-agent experience delete exp_xxx --dry-run
  skydive-agent experience forget --all --dry-run
  skydive-agent experience forget --all --yes --json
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
    return tokens[0]


def render_usage_error(message: str, *, raw_argv: Sequence[str], prog: str = "skydive-agent") -> int:
    """Render an argparse usage error as a PRD-20 error (JSON envelope or three-element text)."""
    command = _infer_command(raw_argv)
    if command.startswith("experience.") and command.split(".", 1)[1] not in EXPERIENCE_SUBCOMMANDS:
        hint = "可用子命令：list | edit | forget | delete；查看 `skydive-agent experience --help` 获取示例"
    elif command == "experience":
        hint = "查看 `skydive-agent experience --help` 获取子命令与示例"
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
        elif sub == "edit":
            data, human = _cmd_edit(args, cfg, color_enabled)
        elif sub in ("forget", "delete"):
            data, human = _cmd_delete(args, cfg, color_enabled)
        else:
            raise MaintenanceError(
                "USAGE_ERROR",
                f"未知的子命令：{sub}",
                hint="可用子命令：list | edit | forget | delete",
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
