"""Tests for RoutineStore: YAML read/write, version archive, revisions and status machine.

Spec references: failure-injection revision §7.4 / §8.1 (``routines/<id>.yaml``,
``.history/``, ``revisions.jsonl``, ``script_sha256``, status machine), state-machine
spec §10.3 (plaintext credentials never hit YAML), PRD-00 FR-203.

The project has no PyYAML dependency, so the YAML subset parser/emitter must round-trip
routine scripts on its own.
"""
from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

import pytest

from skydive_agent.routines.matcher import RoutineRouter
from skydive_agent.routines.schema import RoutineSchemaError, parse_script
from skydive_agent.routines.store import (
    STATUS_TRANSITIONS,
    RoutineStore,
    RoutineStoreError,
    can_transition,
    dump_yaml,
    load_script_file,
    load_scripts,
    parse_yaml_text,
    script_sha256,
    script_sha256_from_text,
    validate_status_transition,
)

NOW = datetime(2026, 12, 29, 12, 0, 0)

FULL = {
    "schema": "routine.script/v1",
    "id": "bilibili-search-play",
    "version": 2,
    "status": "verified",
    "triggers": ['打开"B站"搜索{keyword}', "bilibili 搜索 {keyword}"],
    "params": {
        "keyword": {"type": "string", "required": True},
        "n": {"type": "int", "required": False, "default": 2},
    },
    "steps": [
        {"kind": "action", "action": "open_url", "args": {"url": "https://www.bilibili.com"}},
        {
            "kind": "wait_for",
            "expect": "text_appears",
            "args": {"text": "搜索", "note": "hello: world # not a comment"},
            "timeout_ms": 8000,
        },
        {
            "kind": "if",
            "condition": {"kind": "text_appears", "text": "登录"},
            "then": [
                {"kind": "action", "action": "click", "args": {"anchor": "登录"}},
                {
                    "kind": "loop",
                    "max_iterations": 3,
                    "steps": [{"kind": "action", "action": "press", "args": {"key": "enter"}}],
                },
            ],
            "else": [],
        },
        {"kind": "call", "routine": "other-routine", "args": {"keyword": "{keyword}"}},
    ],
    "on_failure": {"mode": "escalate", "max_llm_fallbacks": 1},
    "mode": "task",
    "tricky": {
        "empty_list": [],
        "empty_map": {},
        "yes_string": "true",
        "number_string": "123",
        "multiline": "line1\nline2",
        "has_tab": "a\tb",
        "leading_dash": "- dash",
        "quote": "it's \"quoted\"",
    },
}


def _minimal(**overrides):
    payload = {
        "schema": "routine.script/v1",
        "id": "calc-open",
        "version": 1,
        "status": "draft",
        "triggers": ["打开计算器"],
        "params": {},
        "steps": [{"kind": "action", "action": "open_app", "args": {"text": "计算器"}}],
        "on_failure": {"mode": "escalate"},
    }
    payload.update(overrides)
    return payload


# ---------------------------------------------------------------------------
# YAML read/write (no PyYAML required)
# ---------------------------------------------------------------------------


def test_yaml_roundtrip_full_script_without_pyyaml(tmp_path: Path):
    text = dump_yaml(FULL)
    assert "schema: routine.script/v1" in text
    assert not text.lstrip().startswith("{")

    parsed = parse_yaml_text(text)
    assert parsed == FULL

    store = RoutineStore(tmp_path / "routines")
    info = store.save(FULL)
    script_file = Path(info["path"])
    assert script_file.suffix == ".yaml"
    assert script_file.is_file()
    assert script_file.read_text(encoding="utf-8") == text
    assert store.load(FULL["id"]).raw == FULL

    # runner's load_scripts reads the YAML without PyYAML
    loaded = load_scripts(tmp_path / "routines")
    assert [s.id for s in loaded] == [FULL["id"]]
    assert loaded[0].version == 2


def test_parse_yaml_supports_comments_flow_and_scalars():
    text = "\n".join(
        [
            "# leading comment",
            "---",
            "name: demo",
            "enabled: true",
            "count: 3",
            "ratio: 0.5",
            "negative: -7",
            "nothing: null",
            "tilde: ~",
            "quoted: \"value with # hash and: colon\"",
            "single: 'it''s fine'",
            "plain_url: https://example.com/path?q=1",
            "triggers: [a, \"b c\", 'd''e']",  # inline comment after flow
            "params:",
            "  keyword: {type: string, required: true, default: 2}",
            "nested:",
            "  list:",
            "    - one",
            "    - two",
            "  map:",
            "    inner: [1, 2]",
            "same_indent_list:",
            "- x",
            "- y",
            "...",
        ]
    )
    parsed = parse_yaml_text(text)
    assert parsed["name"] == "demo"
    assert parsed["enabled"] is True
    assert parsed["count"] == 3
    assert parsed["ratio"] == 0.5
    assert parsed["negative"] == -7
    assert parsed["nothing"] is None
    assert parsed["tilde"] is None
    assert parsed["quoted"] == "value with # hash and: colon"
    assert parsed["single"] == "it's fine"
    assert parsed["plain_url"] == "https://example.com/path?q=1"
    assert parsed["triggers"] == ["a", "b c", "d'e"]
    assert parsed["params"]["keyword"] == {"type": "string", "required": True, "default": 2}
    assert parsed["nested"]["list"] == ["one", "two"]
    assert parsed["nested"]["map"]["inner"] == [1, 2]
    assert parsed["same_indent_list"] == ["x", "y"]


def test_yaml_emitter_quotes_ambiguous_scalars_and_roundtrips_them(tmp_path: Path):
    payload = {
        "schema": "routine.script/v1",
        "id": "quoting",
        "version": 1,
        "status": "draft",
        "triggers": ["打开计算器"],
        "steps": [{"kind": "action", "action": "type", "args": {"text": "x: y # z"}}],
        "strings": ["true", "123", "0.5", "null", "~", "", " padded ", "- item", "{brace}", "[bracket]"],
    }
    assert parse_yaml_text(dump_yaml(payload)) == payload


def test_parse_yaml_errors_carry_three_elements():
    with pytest.raises(RoutineStoreError) as excinfo:
        parse_yaml_text("schema: routine.script/v1\n  bad: indent\n", source="bad.yaml")
    err = excinfo.value
    assert "bad.yaml" in err.message and "2" in err.message
    assert err.field == "bad.yaml:2"
    assert err.hint

    with pytest.raises(RoutineStoreError) as excinfo:
        parse_yaml_text("name: \"unterminated\n", source="bad.yaml")
    err = excinfo.value
    assert err.field == "bad.yaml:1"
    assert "引号" in err.hint

    with pytest.raises(RoutineStoreError) as excinfo:
        parse_yaml_text("a: &anchor 1\n", source="bad.yaml")
    err = excinfo.value
    assert err.field == "bad.yaml:1"
    assert "anchor" in err.hint.lower() or "别名" in err.hint

    with pytest.raises(RoutineStoreError) as excinfo:
        parse_yaml_text("just a line without colon\n", source="bad.yaml")
    err = excinfo.value
    assert err.field == "bad.yaml:1"
    assert "冒号" in err.hint

    with pytest.raises(RoutineStoreError):
        parse_yaml_text("a: [1, 2\n", source="bad.yaml")


def test_load_script_file_wraps_schema_errors_with_source(tmp_path: Path):
    path = tmp_path / "broken.yaml"
    path.write_text(
        dump_yaml(
            {
                "schema": "routine.script/v1",
                "id": "broken",
                "version": 1,
                "status": "draft",
                "triggers": ["ok trigger"],  # short trigger is lint, not schema
                "steps": [{"kind": "no_such_kind"}],
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(RoutineStoreError) as excinfo:
        load_script_file(path)
    err = excinfo.value
    assert "broken.yaml" in err.message
    assert err.field.endswith("broken.yaml:steps[0].kind")
    assert err.hint


# ---------------------------------------------------------------------------
# script_sha256 canonicalization
# ---------------------------------------------------------------------------


def test_script_sha256_is_canonical_and_ignores_comments_and_formatting():
    a = "\n".join(
        [
            "# comment",
            "schema: routine.script/v1",
            "id: calc-open",
            "version: 1",
            "status: draft",
            "triggers: [打开计算器]",
            "steps:",
            "  - kind: action",
            "    action: open_app",
            "    args: {text: 计算器}",
        ]
    )
    b = "\n".join(
        [
            "steps: [{kind: action, action: open_app, args: {text: 计算器}}]",
            "triggers: ['打开计算器']",
            "status: draft",
            "version: 1",
            "id: calc-open",
            "schema: routine.script/v1",
            "# another comment",
        ]
    )
    assert script_sha256_from_text(a) == script_sha256_from_text(b)
    assert script_sha256({"a": 1, "b": 2}) == script_sha256({"b": 2, "a": 1})
    changed = parse_yaml_text(a)
    changed["version"] = 2
    assert script_sha256(changed) != script_sha256_from_text(a)


# ---------------------------------------------------------------------------
# status state machine
# ---------------------------------------------------------------------------


def test_status_transitions_match_the_spec():
    assert set(STATUS_TRANSITIONS) == {"draft", "verified", "quarantined", "retired"}
    for current in ("draft", "verified", "quarantined"):
        assert can_transition(current, "retired") is True
        assert can_transition(current, current) is True
    assert can_transition("draft", "verified") is True
    assert can_transition("draft", "quarantined") is False
    assert can_transition("verified", "quarantined") is True
    assert can_transition("quarantined", "verified") is True
    assert can_transition("verified", "draft") is False
    assert can_transition("retired", "verified") is False
    assert can_transition("retired", "draft") is False

    validate_status_transition("draft", "verified")
    with pytest.raises(RoutineStoreError) as excinfo:
        validate_status_transition("retired", "verified")
    err = excinfo.value
    assert err.field == "status"
    assert "retired" in err.message
    assert err.hint


# ---------------------------------------------------------------------------
# RoutineStore: save / load / archive / revisions
# ---------------------------------------------------------------------------


def test_store_save_enforces_version_increment_and_archives(tmp_path: Path):
    root = tmp_path / "routines"
    store = RoutineStore(root)
    rid = "calc-open"

    first = store.save(_minimal())
    assert Path(first["path"]) == root / f"{rid}.yaml"
    assert first["sha256"] == script_sha256(_minimal())
    assert first["changed"] is True
    assert first["comment_only"] is False
    assert (root / ".history" / rid / "v1.draft.yaml").is_file()
    assert not list(root.glob(".*.tmp"))

    # unchanged content with same version is a comment/formatting-only rewrite
    same = store.save(_minimal())
    assert same["changed"] is False
    assert same["comment_only"] is True
    assert Path(same["path"]).is_file()

    # behavioral change without bumping version is rejected
    with pytest.raises(RoutineStoreError) as excinfo:
        store.save(_minimal(triggers=["打开新的计算器"]))
    err = excinfo.value
    assert err.field == "version"
    assert "version + 1" in err.hint
    assert store.load(rid).triggers == ["打开计算器"]

    # version 2 archives the old active version and the new draft
    changed = store.save(_minimal(version=2, triggers=["打开新的计算器"]))
    assert changed["changed"] is True
    assert changed["archived"]
    assert (root / ".history" / rid / "v1.yaml").is_file()
    assert (root / ".history" / rid / "v2.draft.yaml").is_file()
    assert store.load(rid).version == 2
    assert store.load(rid, version=1).triggers == ["打开计算器"]

    # downgrade / same-version edit after v2 rejected
    with pytest.raises(RoutineStoreError) as excinfo:
        store.save(_minimal(version=1, triggers=["又一个触发词"]))
    assert excinfo.value.field == "version"
    with pytest.raises(RoutineStoreError) as excinfo:
        store.save(_minimal(version=2, triggers=["又一个触发词"]))
    assert excinfo.value.field == "version"

    # missing version archive has a helpful error
    with pytest.raises(RoutineStoreError) as excinfo:
        store.load(rid, version=9)
    assert "9" in excinfo.value.message
    assert excinfo.value.hint


def test_store_refuses_plaintext_secrets_and_writes_nothing(tmp_path: Path):
    root = tmp_path / "routines"
    store = RoutineStore(root)
    payload = _minimal(
        id="secret-routine",
        steps=[
            {
                "kind": "action",
                "action": "type",
                "args": {"text": "mypassword123", "secret": True},
            }
        ],
    )
    with pytest.raises(RoutineStoreError) as excinfo:
        store.save(payload)
    err = excinfo.value
    assert "明文" in err.message or "凭据" in err.message
    assert "secret_ref" in err.hint
    assert err.field.endswith("args.secret_ref")
    assert not list(root.glob("*.yaml"))

    # a secret-looking value under a normal arg key is refused too
    payload2 = _minimal(
        id="secret-routine-2",
        steps=[{"kind": "action", "action": "type", "args": {"text": "my-api-token"}}],
    )
    with pytest.raises(RoutineStoreError) as excinfo:
        store.save(payload2)
    assert excinfo.value.field.endswith("args.text")
    assert not (root / "secret-routine-2.yaml").exists()


def test_store_verified_requires_clean_lint(tmp_path: Path):
    root = tmp_path / "routines"
    store = RoutineStore(root)
    rid = "short-trigger"

    # draft with a lint error is allowed (editing surface), verified is not
    draft = store.save(_minimal(id=rid, triggers=["ab"]))
    assert draft["status"] == "draft"
    with pytest.raises(RoutineStoreError) as excinfo:
        store.save(_minimal(id=rid, version=2, status="verified", triggers=["ab"]))
    err = excinfo.value
    assert "lint" in err.message.lower()
    assert err.field == "triggers[0]"
    assert err.hint
    assert store.load(rid).version == 1

    # a new verified script is validated the same way
    with pytest.raises(RoutineStoreError):
        store.save(_minimal(id="new-bad-verified", status="verified", triggers=["ab"]))

    # valid verified script passes
    verified = store.save(_minimal(id="good-verified", status="verified"))
    assert verified["status"] == "verified"
    assert not (root / ".history" / "good-verified" / "v1.draft.yaml").exists()


def test_store_status_machine_records_revisions(tmp_path: Path):
    root = tmp_path / "routines"
    store = RoutineStore(root)
    rid = "calc-open"
    store.save(_minimal())

    entry = store.set_status(rid, "verified", actor="human:ricky", now=NOW)
    assert entry["op"] == "verify"
    assert entry["actor"] == "human:ricky"
    assert entry["from_status"] == "draft"
    assert entry["to_status"] == "verified"
    assert entry["version"] == 1
    assert entry["script_sha256"] == script_sha256(_minimal(status="verified"))
    assert store.load(rid).status == "verified"

    with pytest.raises(RoutineStoreError) as excinfo:
        store.set_status(rid, "verified")
    assert "已经" in excinfo.value.message
    assert excinfo.value.field == "status"

    with pytest.raises(RoutineStoreError) as excinfo:
        store.set_status(rid, "draft")
    assert excinfo.value.field == "status"
    assert excinfo.value.hint

    q = store.set_status(rid, "quarantined", actor="runtime", reason="3 consecutive failures", now=NOW)
    assert q["op"] == "quarantine"
    assert q["reason"] == "3 consecutive failures"
    assert store.load(rid).status == "quarantined"

    back = store.set_status(rid, "verified", actor="cli", now=NOW)
    assert back["op"] == "reinstate"
    assert store.load(rid).status == "verified"

    retired = store.set_status(rid, "retired", actor="cli", now=NOW)
    assert retired["op"] == "retire"
    with pytest.raises(RoutineStoreError):
        store.set_status(rid, "verified")

    entries = store.read_revisions(rid)
    assert [e["op"] for e in entries] == ["verify", "quarantine", "reinstate", "retire"]
    assert (root / f"{rid}.revisions.jsonl").is_file()

    # append_revision / read_revisions roundtrip and corrupt-line reporting
    store.append_revision(rid, {"ts": "2026-12-29 12:00:00", "actor": "cli", "op": "note", "routine_id": rid})
    assert store.read_revisions(rid)[-1]["op"] == "note"
    with (root / f"{rid}.revisions.jsonl").open("a", encoding="utf-8") as fh:
        fh.write("{not json\n")
    with pytest.raises(RoutineStoreError) as excinfo:
        store.read_revisions(rid)
    assert "revisions" in excinfo.value.message
    assert excinfo.value.field.endswith(".revisions.jsonl:6")
    assert excinfo.value.hint


def test_store_reinstating_quarantined_script_rechecks_lint(tmp_path: Path):
    root = tmp_path / "routines"
    root.mkdir(parents=True, exist_ok=True)
    store = RoutineStore(root)
    rid = "lint-broken"
    (root / f"{rid}.yaml").write_text(
        dump_yaml(_minimal(id=rid, triggers=["ab"], status="quarantined")), encoding="utf-8"
    )
    with pytest.raises(RoutineStoreError) as excinfo:
        store.set_status(rid, "verified", actor="human:ricky", now=NOW)
    err = excinfo.value
    assert err.field == "triggers[0]"
    assert err.hint
    assert store.load(rid).status == "quarantined"


def test_store_save_validates_status_transition_on_existing_script(tmp_path: Path):
    root = tmp_path / "routines"
    store = RoutineStore(root)
    rid = "calc-open"
    store.save(_minimal(status="verified"))
    with pytest.raises(RoutineStoreError) as excinfo:
        # status change without transition draft <- verified
        store.save(_minimal(version=2, status="draft", triggers=["打开另一个计算器"]))
    err = excinfo.value
    assert err.field == "status"
    assert err.hint
    assert store.load(rid).status == "verified"


def test_store_scan_and_list_report_invalid_files(tmp_path: Path):
    root = tmp_path / "routines"
    store = RoutineStore(root)
    store.save(_minimal(id="a-one", status="verified"))
    store.save(_minimal(id="b-two", status="draft"))
    (root / "broken.yaml").write_text("id: [unclosed\n", encoding="utf-8")
    (root / "legacy.json").write_text(json.dumps(_minimal(id="c-json", status="verified")), encoding="utf-8")
    # same id YAML + JSON: YAML wins
    (root / "c-json.yaml").write_text(dump_yaml(_minimal(id="c-json", version=3, status="verified")), encoding="utf-8")

    scan = store.scan()
    ids = sorted(s.id for s in scan.scripts)
    assert ids == ["a-one", "b-two", "c-json"]
    assert next(s for s in scan.scripts if s.id == "c-json").version == 3
    assert len(scan.errors) == 1
    bad = scan.errors[0]
    assert bad["path"].endswith("broken.yaml")
    assert bad["message"]
    assert bad["field"].startswith("broken.yaml")
    assert bad["hint"]

    verified = store.list_scripts(status="verified")
    assert sorted(s.id for s in verified) == ["a-one", "c-json"]
    drafts = store.list_scripts(status="draft")
    assert [s.id for s in drafts] == ["b-two"]


def test_store_imports_compiler_json_and_keeps_file_format(tmp_path: Path):
    root = tmp_path / "routines"
    store = RoutineStore(root)
    rid = "legacy-json"
    # write a raw JSON active script (as RoutineCompiler.publish_result does)
    root.mkdir(parents=True, exist_ok=True)
    (root / f"{rid}.json").write_text(json.dumps(_minimal(id=rid, status="verified"), ensure_ascii=False), encoding="utf-8")

    loaded = store.load(rid)
    assert loaded.status == "verified"
    assert store.script_path(rid) == root / f"{rid}.json"

    info = store.save(_minimal(id=rid, version=2, status="verified", triggers=["打开另一个计算器"]))
    assert Path(info["path"]) == root / f"{rid}.json"
    assert (root / ".history" / rid / "v1.json").is_file()
    assert store.load(rid, version=1).version == 1


def test_store_rejects_unsafe_routine_ids(tmp_path: Path):
    root = tmp_path / "routines"
    store = RoutineStore(root)
    for bad in ("../evil", "a/b", "", ".hidden"):
        with pytest.raises(RoutineStoreError) as excinfo:
            store.script_path(bad)
        err = excinfo.value
        assert err.field == "id"
        assert err.hint
    with pytest.raises(RoutineStoreError):
        store.save(_minimal(id="../evil"))
    assert not (tmp_path / "evil.yaml").exists()


def test_store_lint_file_returns_report(tmp_path: Path):
    root = tmp_path / "routines"
    store = RoutineStore(root)
    store.save(_minimal(id="lint-me", triggers=["ab"]))
    report = store.lint_file(root / "lint-me.yaml")
    assert report.ok is False
    assert report.errors[0].code == "TRIGGER_TOO_SHORT"

    with pytest.raises(RoutineStoreError):
        store.lint_file(root / "missing.yaml")


def test_router_ignores_draft_and_quarantined_yaml_scripts(tmp_path: Path):
    root = tmp_path / "routines"
    store = RoutineStore(root)
    store.save(_minimal(id="calc-open", status="verified"))
    store.save(_minimal(id="calc-draft", triggers=["打开草稿计算器"], status="draft"))
    store.set_status("calc-open", "quarantined", actor="runtime", now=NOW)

    scripts = load_scripts(root)
    router = RoutineRouter(scripts)
    assert router.match("打开计算器") is None
    assert router.match("打开草稿计算器") is None

    store.set_status("calc-open", "verified", actor="cli", now=NOW)
    router = RoutineRouter(load_scripts(root))
    match = router.match("打开计算器")
    assert match is not None
    assert match.routine_id == "calc-open"


def test_store_root_and_paths_are_stable(tmp_path: Path):
    store = RoutineStore(tmp_path / "routines")
    assert store.script_path("x") == tmp_path / "routines" / "x.yaml"
    assert store.history_path("x", 2) == tmp_path / "routines" / ".history" / "x" / "v2.yaml"
    assert store.history_path("x", 2, draft=True, ext="json") == (
        tmp_path / "routines" / ".history" / "x" / "v2.draft.json"
    )
    assert store.revisions_path("x") == tmp_path / "routines" / "x.revisions.jsonl"


def test_store_load_version_falls_back_to_active_and_hints_draft_only(tmp_path: Path):
    root = tmp_path / "routines"
    store = RoutineStore(root)
    rid = "calc-open"
    store.save(_minimal(status="verified"))
    # active file is a valid source for its own version
    assert store.load(rid, version=1).status == "verified"

    # draft-only archive is refused without draft=True and explained clearly
    store2 = RoutineStore(tmp_path / "routines2")
    store2.save(_minimal(id="draft-only", status="draft"))
    (tmp_path / "routines2" / "draft-only.yaml").unlink()
    with pytest.raises(RoutineStoreError) as excinfo:
        store2.load("draft-only", version=1)
    err = excinfo.value
    assert "草稿归档" in err.message
    assert "draft=True" in err.hint
    assert store2.load("draft-only", version=1, draft=True).status == "draft"


def test_archive_version_validates_payload_and_refuses_secrets(tmp_path: Path):
    store = RoutineStore(tmp_path / "routines")
    path = store.archive_version(_minimal(status="draft"))
    assert path == tmp_path / "routines" / ".history" / "calc-open" / "v1.yaml"
    assert store.load("calc-open", version=1).id == "calc-open"

    secret_payload = _minimal(
        id="secret-archive",
        steps=[{"kind": "action", "action": "type", "args": {"text": "mypassword123", "secret": True}}],
    )
    with pytest.raises(RoutineStoreError):
        store.archive_version(secret_payload)
    assert not (tmp_path / "routines" / ".history" / "secret-archive").exists()
