"""RoutineStore: YAML read/write, version archive, revisions audit and status machine.

Implements the storage layer of the routine specs:

* failure-injection revision §7.4 / §8.1 — ``routines/<id>.yaml`` is always the active
  version, ``.history/<id>/v<N>.yaml`` archives previous versions (``v<N>.draft.yaml``
  archives drafts), ``<id>.revisions.jsonl`` is the append-only audit trail, and
  ``script_sha256`` is the canonical fingerprint (comments / key order / indentation do
  not change it);
* status machine — ``draft → verified → quarantined → retired`` (``quarantined`` can be
  reinstated to ``verified`` after lint passes; only ``verified`` auto-routes);
* state-machine spec §10.3 — plaintext credentials are **never** written to YAML: every
  save runs lint's credential rules and refuses ``SECRET_PLAINTEXT`` findings.

The project has no PyYAML dependency, so this module ships a small, well-tested YAML
subset emitter/parser (block mappings/sequences, flow ``{}`` / ``[]``, quoted and plain
scalars, comments).  Unsupported YAML features (anchors, aliases, block scalars) fail
with the project's three error elements (where / why / how to fix).  ``.json`` files
written by :mod:`skydive_agent.routines.compiler` are read transparently and keep their
format on update.
"""
from __future__ import annotations

import copy
import hashlib
import json
import math
import os
import re
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Mapping

from .lint import LintReport, lint_script
from .schema import (
    SCRIPT_STATUSES,
    RoutineSchemaError,
    RoutineScript,
    RoutineStep,
    parse_script,
)

#: Allowed status transitions (spec §7.4): only ``verified`` auto-routes.
STATUS_TRANSITIONS: dict[str, tuple[str, ...]] = {
    "draft": ("verified", "retired"),
    "verified": ("quarantined", "retired"),
    "quarantined": ("verified", "retired"),
    "retired": (),
}

#: Revision-log ``op`` names for status transitions.
STATUS_OPS: dict[str, str] = {
    "draft": "demote",
    "verified": "verify",
    "quarantined": "quarantine",
    "retired": "retire",
}

SUPPORTED_EXTENSIONS: tuple[str, ...] = ("yaml", "json")

_INT_RE = re.compile(r"^[+-]?\d+$")
_FLOAT_RE = re.compile(r"^[+-]?(?:\d+\.\d*|\.\d+|\d+)(?:[eE][+-]?\d+)?$")
_RESERVED_SCALARS = frozenset({"null", "true", "false", "yes", "no", "on", "off", "~"})
_SPECIAL_FIRST = frozenset("-?:,[]{}#&*!|>'\"%@`")


class RoutineStoreError(ValueError):
    """A routine store failure with the project's three error elements."""

    def __init__(self, message: str, *, field: str = "", hint: str = "") -> None:
        super().__init__(message)
        self.message = message
        self.field = field
        self.hint = hint

    def __str__(self) -> str:  # pragma: no cover - trivial
        return self.message

    def to_dict(self) -> dict[str, str]:
        return {"message": self.message, "field": self.field, "hint": self.hint}


# ---------------------------------------------------------------------------
# ids & status machine
# ---------------------------------------------------------------------------


def validate_routine_id(routine_id: Any) -> str:
    """Validate a routine id so it is always a safe single path segment."""
    if not isinstance(routine_id, str):
        raise RoutineStoreError(
            f"`id` 必须是字符串，实际为 {type(routine_id).__name__}",
            field="id",
            hint="用小写字母、数字与连字符，例如 `bilibili-search-play`",
        )
    if not routine_id.strip():
        raise RoutineStoreError(
            "`id` 不能为空",
            field="id",
            hint="用小写字母、数字与连字符，例如 `bilibili-search-play`",
        )
    rid = routine_id.strip()
    if rid.startswith(".") or any(ch in rid for ch in ("/", "\\", "\x00")):
        raise RoutineStoreError(
            f"`id` {routine_id!r} 不是安全的文件名",
            field="id",
            hint="不能包含路径分隔符，也不能以 `.` 开头；改用 `[a-z0-9-]`，例如 `bilibili-search-play`",
        )
    if any(ch.isspace() for ch in rid):
        raise RoutineStoreError(
            f"`id` {routine_id!r} 不能包含空白字符",
            field="id",
            hint="改用 `[a-z0-9-]`，例如 `bilibili-search-play`",
        )
    return rid


def can_transition(current: str, target: str) -> bool:
    """True when ``current → target`` is allowed (same-status is a no-op)."""
    if current not in STATUS_TRANSITIONS or target not in SCRIPT_STATUSES:
        return False
    if current == target:
        return True
    return target in STATUS_TRANSITIONS[current]


def validate_status_transition(current: str, target: str) -> None:
    """Raise :class:`RoutineStoreError` when the transition is not allowed."""
    if current not in STATUS_TRANSITIONS:
        raise RoutineStoreError(
            f"未知的当前状态 `{current}`",
            field="status",
            hint="允许值：" + " | ".join(SCRIPT_STATUSES),
        )
    if target not in SCRIPT_STATUSES:
        raise RoutineStoreError(
            f"状态 {target!r} 不受支持",
            field="status",
            hint="允许值：" + " | ".join(SCRIPT_STATUSES),
        )
    if can_transition(current, target):
        return
    allowed = STATUS_TRANSITIONS[current]
    allowed_text = " / ".join(allowed) if allowed else "无（终态）"
    raise RoutineStoreError(
        f"不允许的状态迁移：{current} → {target}",
        field="status",
        hint=f"`{current}` 只能迁移到：{allowed_text}；完整状态机：draft → verified → quarantined → retired",
    )


# ---------------------------------------------------------------------------
# canonical fingerprint
# ---------------------------------------------------------------------------


def _step_to_payload(step: RoutineStep) -> dict[str, Any]:
    out: dict[str, Any] = {"kind": step.kind.value}
    if step.action:
        out["action"] = step.action
    if step.args:
        out["args"] = copy.deepcopy(step.args)
    if step.expect:
        out["expect"] = step.expect
    if step.timeout_ms is not None:
        out["timeout_ms"] = step.timeout_ms
    if step.condition:
        out["condition"] = copy.deepcopy(step.condition)
    if step.then:
        out["then"] = [_step_to_payload(s) for s in step.then]
    if step.else_:
        out["else"] = [_step_to_payload(s) for s in step.else_]
    if step.steps:
        out["steps"] = [_step_to_payload(s) for s in step.steps]
    if step.max_iterations is not None:
        out["max_iterations"] = step.max_iterations
    if step.routine:
        out["routine"] = step.routine
    if step.source:
        out["source"] = copy.deepcopy(step.source)
    return out


def script_to_payload(value: RoutineScript | Mapping[str, Any]) -> dict[str, Any]:
    """Return a plain dict payload for a script mapping or :class:`RoutineScript`."""
    if isinstance(value, RoutineScript):
        if value.raw:
            return copy.deepcopy(dict(value.raw))
        return {
            "schema": value.schema,
            "id": value.id,
            "version": value.version,
            "status": value.status,
            "triggers": list(value.triggers),
            "params": copy.deepcopy(value.params),
            "steps": [_step_to_payload(s) for s in value.steps],
            "on_failure": copy.deepcopy(value.on_failure) or {"mode": "escalate"},
            "mode": value.mode,
        }
    if isinstance(value, Mapping):
        return copy.deepcopy(dict(value))
    raise RoutineStoreError(
        f"流程脚本必须是对象，实际为 {type(value).__name__}",
        field="script",
        hint="传入 dict（例如读入的 YAML/JSON 对象）或 RoutineScript",
    )


def script_sha256(payload: RoutineScript | Mapping[str, Any]) -> str:
    """Canonical fingerprint (spec §7.4): sorted keys → compact JSON → SHA-256."""
    data = script_to_payload(payload)
    canonical = json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def script_sha256_from_text(text: str, *, source: str = "<yaml>") -> str:
    """Fingerprint of a YAML/JSON script text (comments and indentation are ignored)."""
    return script_sha256(parse_mapping_text(text, source=source))


# ---------------------------------------------------------------------------
# YAML subset emitter
# ---------------------------------------------------------------------------


def _plain_safe(text: str) -> bool:
    if not text or text != text.strip():
        return False
    if text.lower() in _RESERVED_SCALARS:
        return False
    if _INT_RE.match(text) or _FLOAT_RE.match(text):
        return False
    if text[0] in _SPECIAL_FIRST:
        return False
    if any(ch in text for ch in ("\n", "\r", "\t")) or any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in text):
        return False
    if ": " in text or " #" in text or text.endswith(":"):
        return False
    return True


def _scalar_text(value: Any) -> str:
    if value is None:
        return "null"
    if value is True:
        return "true"
    if value is False:
        return "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        if not math.isfinite(value):
            return json.dumps(str(value))
        return repr(value)
    if isinstance(value, str):
        if _plain_safe(value):
            return value
        return json.dumps(value, ensure_ascii=False)
    return json.dumps(str(value), ensure_ascii=False)


def _key_text(key: Any) -> str:
    text = str(key)
    if _plain_safe(text):
        return text
    return json.dumps(text, ensure_ascii=False)


def _emit_mapping(mapping: Mapping[Any, Any], indent: int, lines: list[str], *, first_prefix: str | None = None) -> None:
    for index, (raw_key, value) in enumerate(mapping.items()):
        key = _key_text(raw_key)
        prefix = first_prefix if (index == 0 and first_prefix is not None) else " " * indent
        if isinstance(value, Mapping) and value:
            lines.append(f"{prefix}{key}:")
            _emit_mapping(value, indent + 2, lines)
        elif isinstance(value, (list, tuple)) and value:
            lines.append(f"{prefix}{key}:")
            _emit_sequence(list(value), indent + 2, lines)
        elif isinstance(value, Mapping):
            lines.append(f"{prefix}{key}: {{}}")
        elif isinstance(value, (list, tuple)):
            lines.append(f"{prefix}{key}: []")
        else:
            lines.append(f"{prefix}{key}: {_scalar_text(value)}")


def _emit_sequence(sequence: list[Any], indent: int, lines: list[str]) -> None:
    for item in sequence:
        if isinstance(item, Mapping) and item:
            _emit_mapping(item, indent + 2, lines, first_prefix=" " * indent + "- ")
        elif isinstance(item, Mapping):
            lines.append(" " * indent + "- {}")
        elif isinstance(item, (list, tuple)) and item:
            lines.append(" " * indent + "-")
            _emit_sequence(list(item), indent + 2, lines)
        elif isinstance(item, (list, tuple)):
            lines.append(" " * indent + "- []")
        else:
            lines.append(" " * indent + "- " + _scalar_text(item))


def dump_yaml(payload: Mapping[str, Any]) -> str:
    """Serialize a mapping as readable, stable block-style YAML (subset, no PyYAML)."""
    if not isinstance(payload, Mapping):
        raise RoutineStoreError(
            f"YAML 顶层必须是映射，实际为 {type(payload).__name__}",
            field="script",
            hint="顶层写成 `schema: routine.script/v1` 这样的键值对",
        )
    if not payload:
        return "{}\n"
    lines: list[str] = []
    _emit_mapping(payload, 0, lines)
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------
# YAML subset parser
# ---------------------------------------------------------------------------


def _yaml_error(source: str, line: int, reason: str, hint: str) -> RoutineStoreError:
    return RoutineStoreError(
        f"YAML 解析失败（{source} 第 {line} 行）：{reason}",
        field=f"{source}:{line}",
        hint=hint,
    )


def _strip_comment(text: str) -> str:
    quote: str | None = None
    index = 0
    length = len(text)
    depth = 0
    while index < length:
        ch = text[index]
        if quote == '"':
            if ch == "\\":
                index += 2
                continue
            if ch == '"':
                quote = None
        elif quote == "'":
            if ch == "'":
                if index + 1 < length and text[index + 1] == "'":
                    index += 2
                    continue
                quote = None
        else:
            if ch in ("'", '"'):
                quote = ch
            elif ch in ("[", "{"):
                depth += 1
            elif ch in ("]", "}"):
                depth = max(0, depth - 1)
            elif ch == "#" and (index == 0 or text[index - 1].isspace()):
                return text[:index]
        index += 1
    return text


@dataclass
class _Line:
    indent: int
    text: str
    no: int


def _is_dash(text: str) -> bool:
    return text == "-" or text.startswith("- ")


def _tokenize(text: str, source: str) -> list[_Line]:
    lines: list[_Line] = []
    for no, raw in enumerate(text.splitlines(), 1):
        leading = raw[: len(raw) - len(raw.lstrip(" \t"))]
        if "\t" in leading:
            raise _yaml_error(
                source,
                no,
                "缩进不能使用 Tab",
                "把缩进改为 2 个空格（不要混用 Tab 与空格）",
            )
        stripped = _strip_comment(raw).rstrip()
        if not stripped.strip():
            continue
        content = stripped.strip()
        if content in ("---", "..."):
            continue
        indent = len(stripped) - len(stripped.lstrip(" "))
        lines.append(_Line(indent=indent, text=content, no=no))
    return lines


def _find_key_colon(text: str) -> int:
    """Index of the mapping colon outside quotes / flow collections, or -1."""
    quote: str | None = None
    depth = 0
    index = 0
    length = len(text)
    while index < length:
        ch = text[index]
        if quote == '"':
            if ch == "\\":
                index += 2
                continue
            if ch == '"':
                quote = None
        elif quote == "'":
            if ch == "'":
                if index + 1 < length and text[index + 1] == "'":
                    index += 2
                    continue
                quote = None
        else:
            if ch in ("'", '"'):
                quote = ch
            elif ch in ("[", "{"):
                depth += 1
            elif ch in ("]", "}"):
                depth = max(0, depth - 1)
            elif ch == ":" and depth == 0:
                if index + 1 == length or text[index + 1].isspace():
                    return index
        index += 1
    return -1


def _split_key_value(text: str, source: str, line_no: int) -> tuple[str, str]:
    colon = _find_key_colon(text)
    if colon < 0:
        raise _yaml_error(
            source,
            line_no,
            f"缺少冒号分隔键值：{text!r}",
            "写成 `key: value`（键后面要冒号）；字符串里含冒号时请加引号",
        )
    key_text = text[:colon].strip()
    if not key_text:
        raise _yaml_error(source, line_no, "键名不能为空", "写成 `key: value`，例如 `schema: routine.script/v1`")
    rest = text[colon + 1 :].strip()
    return key_text, rest


def _parse_key(key_text: str, source: str, line_no: int) -> str:
    if key_text.startswith(('"', "'")):
        value = _parse_scalar_or_flow(key_text, source, line_no)
        if not isinstance(value, (str, int, float, bool)):
            raise _yaml_error(source, line_no, "映射键必须是标量", "用字符串作为键，例如 `id: my-routine`")
        return str(value)
    if key_text.startswith(("&", "*")):
        raise _yaml_error(
            source,
            line_no,
            "不支持 YAML 锚点/别名（& / * anchor）",
            "不支持锚点/别名（& / * anchor）：把复用内容直接展开写入，或改用 JSON",
        )
    return key_text


def _plain_scalar(text: str) -> Any:
    stripped = text.strip()
    if stripped == "":
        return None
    lowered = stripped.lower()
    if stripped == "~" or lowered == "null":
        return None
    if lowered == "true":
        return True
    if lowered == "false":
        return False
    if _INT_RE.match(stripped):
        try:
            return int(stripped, 10)
        except ValueError:  # pragma: no cover - defensive
            return stripped
    if ("." in stripped or "e" in lowered) and _FLOAT_RE.match(stripped):
        try:
            return float(stripped)
        except ValueError:  # pragma: no cover - defensive
            return stripped
    return stripped


class _FlowParser:
    """Single-line parser for YAML flow collections (``{...}`` / ``[...]``)."""

    def __init__(self, text: str, source: str, line_no: int) -> None:
        self.text = text
        self.source = source
        self.line_no = line_no
        self.pos = 0
        self.length = len(text)

    def _error(self, reason: str, hint: str = "检查括号、逗号与引号是否成对；复杂内容改用块式多行写法") -> RoutineStoreError:
        return _yaml_error(self.source, self.line_no, reason, hint)

    def _peek(self) -> str | None:
        return self.text[self.pos] if self.pos < self.length else None

    def _skip_ws(self) -> None:
        while self.pos < self.length and self.text[self.pos] in " \t":
            self.pos += 1

    def parse(self) -> Any:
        value = self.parse_value()
        self._skip_ws()
        if self.pos < self.length:
            raise self._error(f"值后面还有多余内容：{self.text[self.pos:]!r}")
        return value

    def parse_value(self) -> Any:
        self._skip_ws()
        ch = self._peek()
        if ch is None:
            return None
        if ch == "{":
            return self._parse_map()
        if ch == "[":
            return self._parse_list()
        if ch == '"':
            return self._parse_double_quoted()
        if ch == "'":
            return self._parse_single_quoted()
        if ch in ("&", "*"):
            raise self._error(
                "不支持 YAML 锚点/别名（& / * anchor）",
                "不支持锚点/别名（& / * anchor）：把复用内容直接展开写入，或改用 JSON",
            )
        raw = self._read_plain()
        if raw == "":
            raise self._error("存在空的流式条目", "删除多余逗号，或补齐值")
        return _plain_scalar(raw)

    def _read_plain(self) -> str:
        start = self.pos
        while self.pos < self.length and self.text[self.pos] not in ",]}":
            self.pos += 1
        return self.text[start : self.pos].strip()

    def _parse_map(self) -> dict[str, Any]:
        self.pos += 1  # consume '{'
        out: dict[str, Any] = {}
        self._skip_ws()
        if self._peek() == "}":
            self.pos += 1
            return out
        while True:
            self._skip_ws()
            ch = self._peek()
            if ch is None:
                raise self._error("流式映射缺少 `}`", "补齐右花括号 `}`")
            if ch == '"':
                key_value = self._parse_double_quoted()
            elif ch == "'":
                key_value = self._parse_single_quoted()
            else:
                start = self.pos
                while self.pos < self.length and self.text[self.pos] not in ":}":
                    self.pos += 1
                key_value = self.text[start : self.pos].strip()
                if not key_value:
                    raise self._error("流式映射缺少键名", "写成 `{key: value}`")
            self._skip_ws()
            if self._peek() != ":":
                raise self._error(f"流式映射键 `{key_value}` 后缺少 `:`", "写成 `{key: value}`")
            self.pos += 1
            out[str(key_value)] = self.parse_value()
            self._skip_ws()
            ch = self._peek()
            if ch == ",":
                self.pos += 1
                self._skip_ws()
                if self._peek() == "}":
                    self.pos += 1
                    return out
                continue
            if ch == "}":
                self.pos += 1
                return out
            if ch is None:
                raise self._error("流式映射缺少 `}`", "补齐右花括号 `}`")
            raise self._error(f"流式映射中出现意外字符 {ch!r}", "检查逗号与引号是否成对")

    def _parse_list(self) -> list[Any]:
        self.pos += 1  # consume '['
        out: list[Any] = []
        self._skip_ws()
        if self._peek() == "]":
            self.pos += 1
            return out
        while True:
            out.append(self.parse_value())
            self._skip_ws()
            ch = self._peek()
            if ch == ",":
                self.pos += 1
                self._skip_ws()
                if self._peek() == "]":
                    self.pos += 1
                    return out
                continue
            if ch == "]":
                self.pos += 1
                return out
            if ch is None:
                raise self._error("流式列表缺少 `]`", "补齐右方括号 `]`")
            raise self._error(f"流式列表中出现意外字符 {ch!r}", "检查逗号与引号是否成对")

    def _parse_double_quoted(self) -> str:
        start = self.pos
        self.pos += 1
        while self.pos < self.length:
            ch = self.text[self.pos]
            if ch == "\\":
                self.pos += 2
                continue
            if ch == '"':
                self.pos += 1
                token = self.text[start : self.pos]
                try:
                    value = json.loads(token)
                except json.JSONDecodeError as exc:
                    raise self._error(f"双引号字符串转义无效：{exc.msg}", "用 \\\" \\\\ \\n \\t 等合法转义，或改用单引号") from exc
                if not isinstance(value, str):  # pragma: no cover - defensive
                    return str(value)
                return value
            self.pos += 1
        raise _yaml_error(
            self.source,
            self.line_no,
            "双引号未闭合",
            "补上结束的 `\"`；字符串内含引号时用 `\\\"` 转义，或改用单引号",
        )

    def _parse_single_quoted(self) -> str:
        self.pos += 1
        chars: list[str] = []
        while self.pos < self.length:
            ch = self.text[self.pos]
            if ch == "'":
                if self.pos + 1 < self.length and self.text[self.pos + 1] == "'":
                    chars.append("'")
                    self.pos += 2
                    continue
                self.pos += 1
                return "".join(chars)
            chars.append(ch)
            self.pos += 1
        raise _yaml_error(
            self.source,
            self.line_no,
            "单引号未闭合",
            "补上结束的 `'`；字符串内的单引号写成两个 `''`",
        )


def _parse_scalar_or_flow(text: str, source: str, line_no: int) -> Any:
    stripped = text.strip()
    if stripped == "":
        return None
    first = stripped[0]
    if first in ("{", "["):
        return _FlowParser(stripped, source, line_no).parse()
    if first == '"':
        parser = _FlowParser(stripped, source, line_no)
        value = parser._parse_double_quoted()
        parser._skip_ws()
        if parser.pos < parser.length:
            raise _yaml_error(
                source,
                line_no,
                f"双引号字符串后有多余内容：{stripped[parser.pos:]!r}",
                "去掉多余字符，或把整个值加上引号",
            )
        return value
    if first == "'":
        parser = _FlowParser(stripped, source, line_no)
        value = parser._parse_single_quoted()
        parser._skip_ws()
        if parser.pos < parser.length:
            raise _yaml_error(
                source,
                line_no,
                f"单引号字符串后有多余内容：{stripped[parser.pos:]!r}",
                "去掉多余字符，或把整个值加上引号",
            )
        return value
    if first in ("&", "*"):
        raise _yaml_error(
            source,
            line_no,
            "不支持 YAML 锚点/别名（& / * anchor）",
            "不支持锚点/别名（& / * anchor）：把复用内容直接展开写入，或改用 JSON",
        )
    if first in ("|", ">"):
        raise _yaml_error(
            source,
            line_no,
            "暂不支持块标量（| / >）",
            "改用带引号的单行字符串，换行写成 `\\n` 转义",
        )
    if first in ("!", "%", "@", "`"):
        raise _yaml_error(
            source,
            line_no,
            f"不支持的 YAML 语法 `{first}`",
            "删除标签/指令，或使用由 store 生成的 YAML 子集",
        )
    return _plain_scalar(stripped)


class _Parser:
    def __init__(self, lines: list[_Line], source: str) -> None:
        self.lines = lines
        self.source = source
        self.pos = 0

    def _peek(self) -> _Line | None:
        return self.lines[self.pos] if self.pos < len(self.lines) else None

    def parse_document(self) -> Any:
        first = self._peek()
        if first is None:
            return {}
        if first.text.startswith(("{", "[")):
            value = _parse_scalar_or_flow(first.text, self.source, first.no)
            self.pos += 1
            leftover = self._peek()
            if leftover is not None:
                raise _yaml_error(
                    self.source,
                    leftover.no,
                    "流式写法不能跨多行",
                    "改用块式多行 YAML（每行一个键值）",
                )
            return value
        value = self._parse_block(first.indent)
        leftover = self._peek()
        if leftover is not None:
            raise _yaml_error(
                self.source,
                leftover.no,
                f"多余的缩进或内容：{leftover.text!r}",
                "检查上一行的缩进是否一致（一般 2 个空格一级）",
            )
        return value

    def _parse_block(self, indent: int) -> Any:
        line = self._peek()
        if line is None:
            return None
        if line.indent != indent:
            raise _yaml_error(
                self.source,
                line.no,
                f"缩进不一致：期望 {indent} 个空格，实际 {line.indent} 个",
                "同层级键对齐；嵌套内容比父键多缩进 2 个空格",
            )
        if _is_dash(line.text):
            return self._parse_sequence(indent)
        return self._parse_mapping(indent)

    def _parse_mapping(self, indent: int) -> dict[str, Any]:
        out: dict[str, Any] = {}
        while True:
            line = self._peek()
            if line is None or line.indent < indent:
                break
            if line.indent > indent:
                raise _yaml_error(
                    self.source,
                    line.no,
                    f"缩进不一致：期望 {indent} 个空格，实际 {line.indent} 个",
                    "把该行缩进调整为与同层级键一致，或去掉多余空格",
                )
            if _is_dash(line.text):
                raise _yaml_error(
                    self.source,
                    line.no,
                    "映射中出现了列表项 `-`",
                    "列表项要么缩进在键下面，要么给上面的键加上值",
                )
            key_text, rest = _split_key_value(line.text, self.source, line.no)
            key = _parse_key(key_text, self.source, line.no)
            self.pos += 1
            if rest == "":
                nxt = self._peek()
                if nxt is not None and (nxt.indent > indent or (nxt.indent == indent and _is_dash(nxt.text))):
                    value = self._parse_block(nxt.indent)
                else:
                    value = None
            else:
                value = _parse_scalar_or_flow(rest, self.source, line.no)
            out[key] = value
        return out

    def _parse_sequence(self, indent: int) -> list[Any]:
        items: list[Any] = []
        while True:
            line = self._peek()
            if line is None or line.indent < indent:
                break
            if line.indent > indent:
                raise _yaml_error(
                    self.source,
                    line.no,
                    f"缩进不一致：期望 {indent} 个空格，实际 {line.indent} 个",
                    "列表项以 `- ` 开头并彼此对齐；嵌套内容再缩进 2 个空格",
                )
            if not _is_dash(line.text):
                break
            if line.text == "-":
                self.pos += 1
                nxt = self._peek()
                if nxt is not None and nxt.indent > indent:
                    items.append(self._parse_block(nxt.indent))
                else:
                    items.append(None)
                continue
            after_raw = line.text[1:]
            after = after_raw.lstrip(" ")
            if after.startswith(("{", "[")):
                items.append(_parse_scalar_or_flow(after, self.source, line.no))
                self.pos += 1
                continue
            if _find_key_colon(after) >= 0:
                spaces = 1 + (len(after_raw) - len(after))
                key_col = line.indent + spaces
                self.lines[self.pos] = _Line(indent=key_col, text=after, no=line.no)
                items.append(self._parse_mapping(key_col))
                continue
            items.append(_parse_scalar_or_flow(after, self.source, line.no))
            self.pos += 1
        return items


def parse_yaml_text(text: str, *, source: str = "<yaml>") -> dict[str, Any]:
    """Parse the YAML subset emitted by :func:`dump_yaml` into a dict."""
    if not isinstance(text, str):
        raise RoutineStoreError(
            f"YAML 内容必须是字符串，实际为 {type(text).__name__}",
            field=source,
            hint="传入文本内容（不要传入已解析对象）",
        )
    lines = _tokenize(text, source)
    if not lines:
        raise RoutineStoreError(
            "YAML 内容为空",
            field=source,
            hint="至少写入一个映射，例如 `schema: routine.script/v1`",
        )
    value = _Parser(lines, source).parse_document()
    if not isinstance(value, dict):
        raise RoutineStoreError(
            f"YAML 顶层必须是映射，实际为 {type(value).__name__}",
            field=source,
            hint="顶层写成 `schema: routine.script/v1` 这样的键值对",
        )
    return value


# ---------------------------------------------------------------------------
# file loading
# ---------------------------------------------------------------------------


def parse_mapping_text(text: str, *, source: str = "<yaml>") -> dict[str, Any]:
    """Parse mapping text that may be JSON (``{...}``) or the YAML subset."""
    if isinstance(text, str) and text.lstrip().startswith("{"):
        try:
            data = json.loads(text)
        except json.JSONDecodeError:
            data = None
        if isinstance(data, dict):
            return data
    return parse_yaml_text(text, source=source)


def load_mapping_file(path: str | Path, *, source: str | None = None) -> dict[str, Any]:
    """Read a mapping from a ``.yaml`` / ``.json`` file with structured errors."""
    p = Path(path).expanduser()
    src = source or str(p)
    try:
        text = p.read_text(encoding="utf-8")
    except FileNotFoundError:
        raise RoutineStoreError(
            f"文件不存在：{p}",
            field=src,
            hint="检查路径是否正确；用 `routine list` 查看已有脚本",
        ) from None
    except OSError as exc:
        raise RoutineStoreError(
            f"无法读取文件 {p}：{exc}",
            field=src,
            hint="检查文件权限，或确认文件未被其他程序占用",
        ) from exc
    if p.suffix.lower() == ".json":
        try:
            data = json.loads(text)
        except json.JSONDecodeError as exc:
            raise RoutineStoreError(
                f"JSON 解析失败（{src} 第 {exc.lineno} 行）：{exc.msg}",
                field=f"{src}:{exc.lineno}",
                hint="检查逗号、引号与括号是否配对；或改用 YAML 编辑",
            ) from exc
        if not isinstance(data, dict):
            raise RoutineStoreError(
                f"顶层必须是映射，实际为 {type(data).__name__}（{src}）",
                field=src,
                hint="顶层写成 `{...}` 键值对",
            )
        return data
    return parse_mapping_text(text, source=src)


def load_script_file(path: str | Path, *, source: str | None = None) -> RoutineScript:
    """Load and schema-validate one ``routine.script/v1`` file."""
    p = Path(path).expanduser()
    src = source or str(p)
    payload = load_mapping_file(p, source=src)
    try:
        return parse_script(payload)
    except RoutineSchemaError as exc:
        field = f"{src}:{exc.field}" if exc.field else src
        raise RoutineStoreError(
            f"流程脚本校验失败（{src}）：{exc.message}",
            field=field,
            hint=exc.hint or "按 routine.script/v1 修正字段后重试",
        ) from exc


def load_scripts(directory: str | Path) -> list[RoutineScript]:
    """Load valid ``routine.script/v1`` files from a directory (``*.yaml`` + ``*.json``).

    YAML files take precedence over JSON files with the same id; unreadable/invalid
    files are skipped here (use :class:`RoutineStore` ``scan()`` for the full report).
    """
    root = Path(directory).expanduser()
    if not root.is_dir():
        return []
    found: dict[str, RoutineScript] = {}
    for ext in ("json", "yaml"):
        for path in sorted(root.glob(f"*.{ext}")):
            try:
                script = load_script_file(path)
            except Exception:
                continue
            found[script.id] = script
    return sorted(found.values(), key=lambda s: s.id)


# ---------------------------------------------------------------------------
# RoutineStore
# ---------------------------------------------------------------------------


@dataclass
class StoreScan:
    """Result of scanning a routines directory (valid scripts + per-file errors)."""

    root: str
    scripts: list[RoutineScript] = field(default_factory=list)
    errors: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "root": self.root,
            "scripts": [
                {
                    "id": s.id,
                    "version": s.version,
                    "status": s.status,
                    "triggers": list(s.triggers),
                }
                for s in self.scripts
            ],
            "errors": list(self.errors),
        }


class RoutineStore:
    """Filesystem store for routine scripts (YAML active file + history + revisions)."""

    def __init__(self, root: str | Path, *, default_ext: str = "yaml") -> None:
        if default_ext not in SUPPORTED_EXTENSIONS:
            raise RoutineStoreError(
                f"不支持的扩展名 {default_ext!r}",
                field="default_ext",
                hint="允许值：" + " | ".join(SUPPORTED_EXTENSIONS),
            )
        self.root = Path(root).expanduser()
        self.default_ext = default_ext

    # -- paths ---------------------------------------------------------

    def _source_for(self, path: Path) -> str:
        try:
            return str(path.relative_to(self.root))
        except ValueError:
            return str(path)

    def _active_ext(self, routine_id: str) -> str:
        if (self.root / f"{routine_id}.yaml").is_file():
            return "yaml"
        if (self.root / f"{routine_id}.json").is_file():
            return "json"
        return self.default_ext

    def script_path(self, routine_id: str, *, ext: str | None = None) -> Path:
        rid = validate_routine_id(routine_id)
        ext_name = ext or self._active_ext(rid)
        if ext_name not in SUPPORTED_EXTENSIONS:
            raise RoutineStoreError(
                f"不支持的扩展名 {ext_name!r}",
                field="ext",
                hint="允许值：" + " | ".join(SUPPORTED_EXTENSIONS),
            )
        return self.root / f"{rid}.{ext_name}"

    def history_path(self, routine_id: str, version: int, *, draft: bool = False, ext: str = "yaml") -> Path:
        rid = validate_routine_id(routine_id)
        if isinstance(version, bool) or not isinstance(version, int) or version < 1:
            raise RoutineStoreError(
                f"`version` 必须是 ≥ 1 的整数，实际为 {version!r}",
                field="version",
                hint="版本号从 1 开始单调递增，例如 `version: 1`",
            )
        if ext not in SUPPORTED_EXTENSIONS:
            raise RoutineStoreError(
                f"不支持的扩展名 {ext!r}",
                field="ext",
                hint="允许值：" + " | ".join(SUPPORTED_EXTENSIONS),
            )
        name = f"v{version}.draft.{ext}" if draft else f"v{version}.{ext}"
        return self.root / ".history" / rid / name

    def revisions_path(self, routine_id: str) -> Path:
        rid = validate_routine_id(routine_id)
        return self.root / f"{rid}.revisions.jsonl"

    # -- read ----------------------------------------------------------

    def load(self, routine_id: str, *, version: int | None = None, draft: bool = False) -> RoutineScript:
        rid = validate_routine_id(routine_id)
        if version is None:
            for ext in ("yaml", "json"):
                path = self.root / f"{rid}.{ext}"
                if path.is_file():
                    return load_script_file(path, source=self._source_for(path))
            raise RoutineStoreError(
                f"流程脚本 `{rid}` 不存在",
                field="id",
                hint=f"在 {self.root} 下没有找到 {rid}.yaml / {rid}.json；用 `routine list` 查看已有脚本，或用 `routine compile` 生成草稿",
            )
        if isinstance(version, bool) or not isinstance(version, int) or version < 1:
            raise RoutineStoreError(
                f"`version` 必须是 ≥ 1 的整数，实际为 {version!r}",
                field="version",
                hint="例：`routine show calc-open --version 1`",
            )
        ext_order = [self._active_ext(rid)] + [e for e in SUPPORTED_EXTENSIONS if e != self._active_ext(rid)]
        archive_orders = [True, False] if draft else [False]
        for is_draft in archive_orders:
            for ext in ext_order:
                path = self.history_path(rid, version, draft=is_draft, ext=ext)
                if path.is_file():
                    return load_script_file(path, source=self._source_for(path))
        # the current active file is a valid source for its own version (no upgrade yet)
        for ext in ext_order:
            active_path = self.root / f"{rid}.{ext}"
            if not active_path.is_file():
                continue
            try:
                active_payload = load_mapping_file(active_path, source=self._source_for(active_path))
            except RoutineStoreError:
                continue
            if active_payload.get("version") == version:
                return load_script_file(active_path, source=self._source_for(active_path))
        if not draft and any(
            self.history_path(rid, version, draft=True, ext=ext).is_file() for ext in ext_order
        ):
            raise RoutineStoreError(
                f"未找到归档版本 v{version}（`{rid}` 仅有草稿归档）",
                field="version",
                hint=f"该版本尚未 verified；显式加载草稿：`load('{rid}', version={version}, draft=True)`，或 CLI 加 `--draft`",
            )
        raise RoutineStoreError(
            f"未找到归档版本 v{version}（`{rid}`）",
            field="version",
            hint=f"查看 {self.root / '.history' / rid} 下已归档的版本，或检查版本号是否正确",
        )

    def scan(self) -> StoreScan:
        result = StoreScan(root=str(self.root))
        if not self.root.is_dir():
            return result
        found: dict[str, RoutineScript] = {}
        for ext in ("json", "yaml"):
            for path in sorted(self.root.glob(f"*.{ext}")):
                src = self._source_for(path)
                try:
                    script = load_script_file(path, source=src)
                except RoutineStoreError as exc:
                    result.errors.append(
                        {
                            "path": str(path),
                            "message": exc.message,
                            "field": exc.field,
                            "hint": exc.hint,
                        }
                    )
                    continue
                except Exception as exc:  # pragma: no cover - defensive
                    result.errors.append(
                        {
                            "path": str(path),
                            "message": f"读取失败：{exc}",
                            "field": src,
                            "hint": "检查文件内容是否为 UTF-8 文本；损坏文件可移走后重新 compile",
                        }
                    )
                    continue
                found[script.id] = script
        result.scripts = list(found.values())
        return result

    def list_scripts(self, *, status: str | None = None) -> list[RoutineScript]:
        if status is not None and status not in SCRIPT_STATUSES:
            raise RoutineStoreError(
                f"状态 {status!r} 不受支持",
                field="status",
                hint="允许值：" + " | ".join(SCRIPT_STATUSES),
            )
        scripts = self.scan().scripts
        if status is not None:
            scripts = [s for s in scripts if s.status == status]
        return scripts

    def lint_file(self, path: str | Path) -> LintReport:
        p = Path(path).expanduser()
        script = load_script_file(p, source=self._source_for(p))
        return lint_script(script)

    # -- revisions -----------------------------------------------------

    def append_revision(self, routine_id: str, entry: Mapping[str, Any]) -> Path:
        rid = validate_routine_id(routine_id)
        if not isinstance(entry, Mapping):
            raise RoutineStoreError(
                f"审计条目必须是对象，实际为 {type(entry).__name__}",
                field="entry",
                hint='传入 dict，例如 {"ts": "...", "actor": "cli", "op": "apply", ...}',
            )
        path = self.revisions_path(rid)
        path.parent.mkdir(parents=True, exist_ok=True)
        line = json.dumps(dict(entry), ensure_ascii=False)
        with path.open("a", encoding="utf-8") as handle:
            handle.write(line + "\n")
        return path

    def read_revisions(self, routine_id: str) -> list[dict[str, Any]]:
        path = self.revisions_path(routine_id)
        if not path.is_file():
            return []
        entries: list[dict[str, Any]] = []
        source = self._source_for(path)
        for lineno, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if not raw.strip():
                continue
            try:
                obj = json.loads(raw)
            except json.JSONDecodeError as exc:
                raise RoutineStoreError(
                    f"修订审计日志解析失败（{source} 第 {lineno} 行）：{exc.msg}",
                    field=f"{source}:{lineno}",
                    hint="该文件为只追加 JSONL；修复或移除损坏的那一行后重试",
                ) from exc
            if not isinstance(obj, dict):
                raise RoutineStoreError(
                    f"修订审计日志条目必须是对象（{source} 第 {lineno} 行）",
                    field=f"{source}:{lineno}",
                    hint="每行写一个 JSON 对象，例如 {\"op\": \"apply\", ...}",
                )
            entries.append(obj)
        return entries

    # -- write ---------------------------------------------------------

    def _write_text(self, path: Path, text: str) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
        try:
            tmp.write_text(text, encoding="utf-8")
            os.replace(tmp, path)
        finally:
            try:
                if tmp.exists():
                    tmp.unlink()
            except OSError:  # pragma: no cover - best effort
                pass

    def _dump_for_ext(self, payload: Mapping[str, Any], ext: str) -> str:
        if ext == "json":
            return json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
        return dump_yaml(payload)

    def _validate_for_write(self, payload: Mapping[str, Any]) -> tuple[RoutineScript, LintReport]:
        try:
            parsed = parse_script(payload)
        except RoutineSchemaError as exc:
            raise RoutineStoreError(
                f"流程脚本校验失败：{exc.message}",
                field=exc.field or "script",
                hint=exc.hint or "按 routine.script/v1 修正字段后重试",
            ) from exc
        report = lint_script(parsed)
        secret_errors = [e for e in report.errors if e.code == "SECRET_PLAINTEXT"]
        if secret_errors:
            finding = secret_errors[0]
            raise RoutineStoreError(
                f"明文凭据不能写入 YAML：{finding.message}",
                field=finding.field,
                hint=finding.hint or "用 `secret: true` + `secret_ref` 引用凭据",
            )
        return parsed, report

    def save(
        self,
        script: RoutineScript | Mapping[str, Any],
        *,
        archive: bool = True,
    ) -> dict[str, Any]:
        """Validate and atomically save a script as the active version.

        Rules (spec §7.4):
        * behavioral changes must increment ``version``; comment/formatting-only changes
          (same ``script_sha256``) must keep it;
        * the previous active version is archived to ``.history/<id>/v<N>.<ext>``;
        * drafts (``status != verified``) are archived as ``v<N>.draft.<ext>``;
        * status transitions follow :data:`STATUS_TRANSITIONS`;
        * plaintext credentials are always refused; ``verified`` additionally requires a
          clean lint report.
        """
        payload = script_to_payload(script)
        rid = validate_routine_id(payload.get("id"))
        payload["id"] = rid
        parsed, lint_report = self._validate_for_write(payload)
        status = parsed.status
        version = parsed.version
        target = self.script_path(rid)
        ext = target.suffix.lstrip(".")

        existing_payload: dict[str, Any] | None = None
        existing_sha: str | None = None
        existing_version = 0
        existing_status = ""
        changed = True
        comment_only = False
        archived: list[str] = []
        archive_writes: list[tuple[Path, str]] = []

        if target.is_file():
            existing_payload = load_mapping_file(target, source=self._source_for(target))
            existing_sha = script_sha256(existing_payload)
            raw_version = existing_payload.get("version")
            existing_version = raw_version if isinstance(raw_version, int) and not isinstance(raw_version, bool) else 0
            existing_status = str(existing_payload.get("status") or "draft")
            if status != existing_status:
                validate_status_transition(existing_status, status)
            new_sha = script_sha256(payload)
            if new_sha == existing_sha:
                comment_only = True
                changed = False
                if version != existing_version:
                    raise RoutineStoreError(
                        f"仅注释/排版改动时 `script_sha256` 不变，不需要改变版本号（当前 v{existing_version}，传入 v{version}）",
                        field="version",
                        hint="保持 `version` 不变即可；有行为性改动时才 `version + 1`",
                    )
            else:
                if version <= existing_version:
                    raise RoutineStoreError(
                        f"行为性改动必须递增版本号：当前 v{existing_version}，传入 v{version}",
                        field="version",
                        hint=f"把 `version` 改为 {existing_version + 1}（任何行为性改动必须 `version + 1`）",
                    )
                if archive:
                    old_archive = self.history_path(rid, existing_version, ext=ext)
                    if not old_archive.exists():
                        archive_writes.append((old_archive, self._dump_for_ext(existing_payload, ext)))
        else:
            if status not in ("draft", "verified"):
                raise RoutineStoreError(
                    f"新脚本不能直接以 `{status}` 状态创建",
                    field="status",
                    hint="新脚本从 `draft` 开始（或经门禁发布为 `verified`）；`quarantined` / `retired` 只能由已有脚本迁移",
                )

        # verified scripts must have a clean lint report (also covers secret_ref rules)
        if status == "verified" and lint_report.errors:
            first = lint_report.errors[0]
            extra = f"（另有 {len(lint_report.errors) - 1} 条错误）" if len(lint_report.errors) > 1 else ""
            raise RoutineStoreError(
                f"流程脚本未通过 lint，不能保存为 verified：{first.message}{extra}",
                field=first.field or "steps",
                hint=first.hint or "运行 `routine lint` 查看并修复全部错误",
            )

        text = self._dump_for_ext(payload, ext)
        for path, content in archive_writes:
            self._write_text(path, content)
            archived.append(str(path))
        self._write_text(target, text)

        if status != "verified" and archive:
            draft_archive = self.history_path(rid, version, draft=True, ext=ext)
            if not draft_archive.exists() or changed:
                self._write_text(draft_archive, text)
                if str(draft_archive) not in archived:
                    archived.append(str(draft_archive))

        return {
            "routine_id": rid,
            "version": version,
            "status": status,
            "path": str(target),
            "sha256": script_sha256(payload),
            "archived": archived,
            "changed": changed,
            "comment_only": comment_only,
        }

    def set_status(
        self,
        routine_id: str,
        new_status: str,
        *,
        actor: str = "cli",
        reason: str = "",
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Transition a script's status, validate the machine and append a revision."""
        rid = validate_routine_id(routine_id)
        if new_status not in SCRIPT_STATUSES:
            raise RoutineStoreError(
                f"状态 {new_status!r} 不受支持",
                field="status",
                hint="允许值：" + " | ".join(SCRIPT_STATUSES),
            )
        target = self.script_path(rid)
        if not target.is_file():
            raise RoutineStoreError(
                f"流程脚本 `{rid}` 不存在",
                field="id",
                hint=f"在 {self.root} 下没有找到 {rid}.yaml / {rid}.json；用 `routine list` 查看已有脚本",
            )
        ext = target.suffix.lstrip(".")
        payload = load_mapping_file(target, source=self._source_for(target))
        current_status = str(payload.get("status") or "draft")
        if current_status == new_status:
            raise RoutineStoreError(
                f"流程脚本 `{rid}` 的状态已经是 `{new_status}`",
                field="status",
                hint="无需重复切换；用 `routine show` 查看当前状态与触发词",
            )
        validate_status_transition(current_status, new_status)
        updated = {**payload, "status": new_status}
        parsed, lint_report = self._validate_for_write(updated)
        if new_status == "verified" and lint_report.errors:
            first = lint_report.errors[0]
            raise RoutineStoreError(
                f"流程脚本未通过 lint，不能恢复/设为 verified：{first.message}",
                field=first.field or "steps",
                hint=first.hint or "先修复 lint 错误并跑回归，再重新设为 verified",
            )
        self._write_text(target, self._dump_for_ext(updated, ext))
        op = STATUS_OPS.get(new_status, new_status)
        if new_status == "verified" and current_status == "quarantined":
            op = "reinstate"
        stamp = (now or datetime.now()).strftime("%Y-%m-%d %H:%M:%S")
        entry: dict[str, Any] = {
            "ts": stamp,
            "actor": actor,
            "op": op,
            "routine_id": rid,
            "version": parsed.version,
            "from_status": current_status,
            "to_status": new_status,
            "script_sha256": script_sha256(updated),
        }
        if reason:
            entry["reason"] = reason
        self.append_revision(rid, entry)
        return entry

    def archive_version(
        self,
        script: RoutineScript | Mapping[str, Any],
        *,
        draft: bool = False,
        version: int | None = None,
        ext: str | None = None,
    ) -> Path:
        """Write a script snapshot into ``.history/<id>/`` and return its path."""
        payload = script_to_payload(script)
        rid = validate_routine_id(payload.get("id"))
        payload["id"] = rid
        self._validate_for_write(payload)
        ver = payload.get("version") if version is None else version
        if isinstance(ver, bool) or not isinstance(ver, int):
            raise RoutineStoreError(
                f"`version` 必须是整数，实际为 {ver!r}",
                field="version",
                hint="在脚本中写 `version: 1`，或传入 `version=1`",
            )
        ext_name = ext or self.default_ext
        path = self.history_path(rid, ver, draft=draft, ext=ext_name)
        self._write_text(path, self._dump_for_ext(payload, ext_name))
        return path
