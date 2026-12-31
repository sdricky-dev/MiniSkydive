"""Cron / interval / watch scheduling helpers and quiet-hours parsing (PRD-10 FR-B06/B07)."""
from __future__ import annotations

import random
import re
import time
from datetime import datetime
from typing import Any, Mapping
from zoneinfo import ZoneInfo

from .errors import DaemonError

_MONTH_NAMES = {
    "JAN": 1, "FEB": 2, "MAR": 3, "APR": 4, "MAY": 5, "JUN": 6,
    "JUL": 7, "AUG": 8, "SEP": 9, "OCT": 10, "NOV": 11, "DEC": 12,
}
_DOW_NAMES = {"SUN": 0, "MON": 1, "TUE": 2, "WED": 3, "THU": 4, "FRI": 5, "SAT": 6}
_FIELD_RANGES = ((0, 59), (0, 23), (1, 31), (1, 12), (0, 7))


def _parse_field(raw: str, *, low: int, high: int, names: Mapping[str, int] | None, field: str) -> tuple[set[int], bool]:
    text = raw.strip()
    if not text:
        raise DaemonError("VALIDATION_ERROR", f"cron {field} 字段为空", field="cron", hint="标准 5 字段：分 时 日 月 周，例如 `0 9 * * 1-5`")
    wildcard = text == "*"
    values: set[int] = set()
    for part in text.split(","):
        part = part.strip()
        if not part:
            raise DaemonError("VALIDATION_ERROR", f"cron {field} 字段含有空项", field="cron", hint="用逗号分隔，例如 `1,15,30`")
        step = 1
        if "/" in part:
            base, step_raw = part.split("/", 1)
            try:
                step = int(step_raw)
            except ValueError:
                raise DaemonError("VALIDATION_ERROR", f"cron {field} 的步长无效：{step_raw!r}", field="cron", hint="步长写成 `/5`") from None
            if step <= 0:
                raise DaemonError("VALIDATION_ERROR", f"cron {field} 的步长必须 ≥ 1", field="cron", hint="例如 `*/5`")
        else:
            base = part
        base = base.strip()
        if base == "*":
            start, end = low, high
        elif "-" in base:
            left, right = base.split("-", 1)
            start = _parse_atom(left, low=low, high=high, names=names, field=field)
            end = _parse_atom(right, low=low, high=high, names=names, field=field)
            if start > end:
                raise DaemonError("VALIDATION_ERROR", f"cron {field} 的范围 {base!r} 起点大于终点", field="cron", hint="例如 `1-5`")
        else:
            start = end = _parse_atom(base, low=low, high=high, names=names, field=field)
        for value in range(start, end + 1, step):
            values.add(0 if (field == "dow" and value == 7) else value)
    if not values:
        raise DaemonError("VALIDATION_ERROR", f"cron {field} 没有有效值", field="cron", hint="检查表达式是否为 5 字段标准 cron")
    return values, wildcard


def _parse_atom(atom: str, *, low: int, high: int, names: Mapping[str, int] | None, field: str) -> int:
    text = atom.strip().upper()
    if names and text in names:
        return names[text]
    try:
        value = int(text)
    except ValueError:
        raise DaemonError(
            "VALIDATION_ERROR",
            f"cron {field} 字段值无效：{atom!r}",
            field="cron",
            hint="使用数字或标准英文缩写（月份 JAN-DEC、星期 SUN-SAT）",
        ) from None
    if value < low or value > high:
        raise DaemonError(
            "VALIDATION_ERROR",
            f"cron {field} 字段值 {value} 超出范围 {low}-{high}",
            field="cron",
            hint="标准 5 字段 cron：分 0-59、时 0-23、日 1-31、月 1-12、周 0-7（0/7=周日）",
        )
    return value


def parse_cron(expr: str) -> dict[str, Any]:
    """Parse a standard 5-field cron expression (minute hour dom month dow)."""
    text = str(expr or "").strip()
    parts = text.split()
    if len(parts) != 5:
        raise DaemonError(
            "VALIDATION_ERROR",
            f"cron 表达式必须是 5 个字段（分 时 日 月 周），实际为 {len(parts)} 个：{expr!r}",
            field="cron",
            hint="标准 5 字段，例如 `0 9 * * 1-5`；不支持秒级 6/7 字段",
        )
    fields = []
    wildcards = []
    for index, (raw, (low, high), field_name) in enumerate(
        zip(parts, _FIELD_RANGES, ("minute", "hour", "dom", "month", "dow"))
    ):
        names = _MONTH_NAMES if field_name == "month" else (_DOW_NAMES if field_name == "dow" else None)
        values, wildcard = _parse_field(raw, low=low, high=high, names=names, field=field_name)
        fields.append(values)
        wildcards.append(wildcard)
    return {
        "expr": text,
        "minutes": fields[0],
        "hours": fields[1],
        "doms": fields[2],
        "months": fields[3],
        "dows": fields[4],
        "dom_wildcard": wildcards[2],
        "dow_wildcard": wildcards[4],
    }


def cron_matches(parsed: Mapping[str, Any], dt: datetime) -> bool:
    if dt.minute not in parsed["minutes"]:
        return False
    if dt.hour not in parsed["hours"]:
        return False
    if dt.month not in parsed["months"]:
        return False
    dom_ok = dt.day in parsed["doms"]
    dow_ok = (dt.weekday() + 1) % 7 in parsed["dows"]  # Python Monday=0 → cron Sunday=0
    if parsed["dom_wildcard"] and parsed["dow_wildcard"]:
        day_ok = True
    elif parsed["dom_wildcard"]:
        day_ok = dow_ok
    elif parsed["dow_wildcard"]:
        day_ok = dom_ok
    else:
        day_ok = dom_ok or dow_ok
    return day_ok


def _tz(tz_name: str | None) -> Any:
    if not tz_name:
        return None
    try:
        return ZoneInfo(str(tz_name))
    except Exception as exc:
        raise DaemonError(
            "VALIDATION_ERROR",
            f"时区无效：{tz_name!r}",
            field="timezone",
            hint="使用 IANA 时区名，例如 `Asia/Shanghai`；留空跟随系统",
        ) from exc


def next_cron_fire(expr: str, after_ts: float, tz_name: str | None = None) -> float:
    """Return the next matching timestamp strictly after ``after_ts`` (minute granularity)."""
    parsed = parse_cron(expr)
    tz = _tz(tz_name)
    # start at the next whole minute strictly after after_ts
    start = int(after_ts // 60) * 60 + 60
    for offset in range(0, 366 * 24 * 60):
        ts = start + offset * 60
        dt = datetime.fromtimestamp(ts, tz) if tz is not None else datetime.fromtimestamp(ts)
        if cron_matches(parsed, dt):
            return float(ts)
    raise DaemonError("VALIDATION_ERROR", f"cron 表达式在一年内没有触发时间：{expr!r}", field="cron", hint="检查日期/月份组合是否可能成立")


def validate_schedule_expr(kind: str, expr: Any) -> dict[str, Any]:
    if kind not in ("cron", "interval", "watch"):
        raise DaemonError("VALIDATION_ERROR", f"调度类型 {kind!r} 不受支持", field="kind", hint="允许：cron | interval | watch")
    if not isinstance(expr, Mapping):
        raise DaemonError("VALIDATION_ERROR", "expr 必须是对象", field="expr", hint="例如 {cron: '0 9 * * *'} 或 {every_s: 1800}")
    out = dict(expr)
    if kind == "cron":
        if not out.get("cron"):
            raise DaemonError("VALIDATION_ERROR", "cron 调度缺少 `cron` 表达式", field="expr.cron", hint="例如 {cron: '0 9 * * 1-5', timezone: 'Asia/Shanghai'}")
        parse_cron(str(out["cron"]))
        if out.get("timezone"):
            _tz(str(out["timezone"]))
    elif kind == "interval":
        try:
            every = float(out.get("every_s"))
        except (TypeError, ValueError):
            raise DaemonError("VALIDATION_ERROR", "interval 调度需要 `every_s`（秒）", field="expr.every_s", hint="例如 {every_s: 1800}") from None
        if every <= 0:
            raise DaemonError("VALIDATION_ERROR", f"every_s 必须 > 0，实际为 {every}", field="expr.every_s", hint="例如 {every_s: 1800}")
        jitter = out.get("jitter_s", 0)
        try:
            jitter_val = float(jitter or 0)
        except (TypeError, ValueError):
            raise DaemonError("VALIDATION_ERROR", "jitter_s 必须是数字", field="expr.jitter_s", hint="例如 {every_s: 1800, jitter_s: 30}") from None
        if jitter_val < 0:
            raise DaemonError("VALIDATION_ERROR", "jitter_s 不能为负数", field="expr.jitter_s", hint="例如 30")
        out["every_s"] = every
        out["jitter_s"] = jitter_val
    else:  # watch
        try:
            every_ms = float(out.get("every_ms", 800))
            cooldown_ms = float(out.get("cooldown_ms", 60000))
        except (TypeError, ValueError):
            raise DaemonError("VALIDATION_ERROR", "watch 调度的 every_ms/cooldown_ms 必须是数字", field="expr", hint="例如 {every_ms: 800, cooldown_ms: 60000}") from None
        if every_ms <= 0:
            raise DaemonError("VALIDATION_ERROR", "every_ms 必须 > 0", field="expr.every_ms", hint="例如 800")
        if cooldown_ms < 0:
            raise DaemonError("VALIDATION_ERROR", "cooldown_ms 不能为负数", field="expr.cooldown_ms", hint="例如 60000")
        out["every_ms"] = every_ms
        out["cooldown_ms"] = cooldown_ms
    return out


def compute_next_fire(
    schedule: Mapping[str, Any],
    after_ts: float,
    *,
    rng: random.Random | None = None,
) -> float:
    kind = str(schedule.get("kind") or "")
    expr = schedule.get("expr") or {}
    if kind == "cron":
        return next_cron_fire(str(expr.get("cron") or ""), after_ts, expr.get("timezone") or None)
    if kind == "interval":
        every = float(expr.get("every_s") or 60.0)
        jitter = float(expr.get("jitter_s") or 0.0)
        extra = rng.uniform(0.0, jitter) if (rng is not None and jitter > 0) else 0.0
        return float(after_ts + every + extra)
    if kind == "watch":
        every_ms = float(expr.get("every_ms") or 800.0)
        return float(after_ts + every_ms / 1000.0)
    raise DaemonError("VALIDATION_ERROR", f"调度类型 {kind!r} 不受支持", field="kind", hint="允许：cron | interval | watch")


_QUIET_RE = re.compile(r"^\s*(\d{1,2}):(\d{2})\s*-\s*(\d{1,2}):(\d{2})\s*$")


def parse_quiet_hours(text: str | None) -> list[tuple[int, int]]:
    raw = str(text or "").strip()
    if not raw:
        return []
    ranges: list[tuple[int, int]] = []
    for part in raw.split(","):
        match = _QUIET_RE.match(part)
        if not match:
            raise DaemonError(
                "VALIDATION_ERROR",
                f"quiet_hours 格式无效：{part!r}",
                field="quiet_hours",
                hint="使用 `HH:MM-HH:MM`（可逗号分隔多段），例如 `23:00-07:00`",
            )
        sh, sm, eh, em = (int(x) for x in match.groups())
        if sh > 23 or eh > 23 or sm > 59 or em > 59:
            raise DaemonError("VALIDATION_ERROR", f"quiet_hours 时间超出范围：{part!r}", field="quiet_hours", hint="小时 0-23，分钟 0-59")
        ranges.append((sh * 60 + sm, eh * 60 + em))
    return ranges


def in_quiet_hours(text: str | None, now_ts: float | None = None, tz_name: str | None = None) -> bool:
    ranges = parse_quiet_hours(text)
    if not ranges:
        return False
    ts = time.time() if now_ts is None else now_ts
    tz = _tz(tz_name)
    dt = datetime.fromtimestamp(ts, tz) if tz is not None else datetime.fromtimestamp(ts)
    minute = dt.hour * 60 + dt.minute
    for start, end in ranges:
        if start == end:
            continue
        if start < end:
            if start <= minute < end:
                return True
        else:  # wraps midnight
            if minute >= start or minute < end:
                return True
    return False
