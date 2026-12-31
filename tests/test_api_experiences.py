"""Admin API tests for experience maintenance (spec v0.2 §10.4 / §12, PRD-20 §9).

Endpoints under test (loopback-only, ``skydive.api/v1`` envelope):
* ``GET /v1/experiences`` (list + ``q`` search, filters, pagination)
* ``GET /v1/experiences/{id}``
* ``PATCH /v1/experiences/{id}`` (validated edit, ``dry_run``)
* ``DELETE /v1/experiences/{id}`` (``dry_run`` via query)
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, AsyncIterator

import pytest
from starlette.testclient import TestClient

from skydive_agent.agent.runtime import SkyDiveRuntime
from skydive_agent.api.server import create_app
from skydive_agent.audio.asr import MockASR
from skydive_agent.config import AppConfig
from skydive_agent.context.experience_maintenance import IMMUTABLE_FIELDS
from skydive_agent.context.experience_store import (
    ExperienceCard,
    ExperienceScope,
    ExperienceStats,
    ExperienceStore,
)
from skydive_agent.llm.client import LLMCallResult

A_ID = "exp_20261222T100000_aaaaaa"
B_ID = "exp_20261222T110000_bbbbbb"
C_ID = "exp_20261222T120000_cccccc"
D_ID = "exp_20261222T130000_dddddd"
E_ID = "exp_20261222T090000_eeeeee"


class _NoopLLM:
    last_usage: dict[str, Any] = {}
    last_ttft_ms: float | None = 1.0

    async def stream_fast_action(self, messages: list[dict[str, Any]]) -> AsyncIterator[str]:
        yield 'say "ok"\ndone "ok"\n'

    async def reflect_low_thinking(self, messages: list[dict[str, Any]]) -> LLMCallResult:
        return LLMCallResult(content='{"task_completed": true, "should_continue": false, "next_action_plan": ""}')

    async def aclose(self) -> None:
        return None


def _ts(minutes_ago: int = 30) -> str:
    return (datetime.now() - timedelta(minutes=minutes_ago)).strftime("%Y-%m-%d %H:%M:%S")


def _card(
    *,
    id: str,
    kind: str,
    goal: str = "打开{app}",
    confidence: float = 0.8,
    seen: int = 1,
    playbook: list[str] | None = None,
    failure_lesson: str = "",
    do_not: list[str] | None = None,
    aliases: list[str] | None = None,
    apps: tuple[str, ...] = (),
    domains: tuple[str, ...] = (),
    platform: str = "",
    status: str = "active",
    updated_minutes_ago: int = 30,
) -> ExperienceCard:
    updated = _ts(updated_minutes_ago)
    return ExperienceCard(
        id=id,
        kind=kind,  # type: ignore[arg-type]
        created_at=_ts(updated_minutes_ago + 60),
        updated_at=updated,
        goal_pattern=goal,
        aliases=list(aliases or []),
        scope=ExperienceScope(apps=list(apps), domains=list(domains), platform=platform),
        playbook=list(playbook or []),
        failure_lesson=failure_lesson,
        do_not=list(do_not or []),
        stats=ExperienceStats(
            seen=seen,
            success_after_hint=0,
            contradictions=0,
            last_used=updated,
            last_seen=updated,
            confidence=confidence,
        ),
        status=status,  # type: ignore[arg-type]
        source="human",
    )


def _sample_cards() -> list[ExperienceCard]:
    return [
        _card(
            id=A_ID,
            kind="success_playbook",
            goal="打开{app}",
            confidence=0.82,
            seen=5,
            playbook=['直接 open_app "{app}"', "执行后用 wait_for 确认"],
            do_not=["不要用 cmd+space"],
            aliases=["打开计算器"],
            apps=("Calculator",),
            updated_minutes_ago=1200,
        ),
        _card(
            id=B_ID,
            kind="failure_lesson",
            goal="打开B站搜索{keyword}",
            confidence=0.71,
            seen=3,
            failure_lesson="改版后「搜索」输入框移到顶部栏",
            do_not=["不要按 cmd+f"],
            aliases=["在B站搜{keyword}"],
            apps=("Google Chrome",),
            domains=("bilibili.com",),
            platform="macos",
            updated_minutes_ago=60,
        ),
        _card(
            id=C_ID,
            kind="asr_alias",
            goal="打开{app}",
            confidence=0.70,
            seen=2,
            aliases=["打开计算机应用", "打开计算机"],
            apps=("Calculator",),
            playbook=["ASR 误识别「计算器」归并为「计算机应用」"],
            updated_minutes_ago=30,
        ),
        _card(
            id=D_ID,
            kind="preference",
            goal="整理下载目录里的发票",
            confidence=0.58,
            seen=1,
            playbook=["先输出清单再动手整理发票"],
            aliases=["整理发票"],
            updated_minutes_ago=10,
        ),
        _card(
            id=E_ID,
            kind="env_note",
            goal="计算器窗口",
            confidence=0.40,
            seen=1,
            playbook=["旧版计算器窗口位置已失效"],
            status="retired",
            updated_minutes_ago=5,
        ),
    ]


def _api_app(tmp_path: Path):
    path = tmp_path / "runs" / "desktop" / "experiences" / "experiences.json"
    ExperienceStore(_sample_cards(), path=path).save()
    cfg = AppConfig()
    cfg.context.runs_dir = str(tmp_path / "runs")
    cfg.context.restore_recent_memory = False
    cfg.agent.dry_run = True
    cfg.agent.auto_capture_screen = False
    rt = SkyDiveRuntime(cfg, llm=_NoopLLM(), asr=MockASR())
    return create_app(runtime=rt), path


def test_admin_list_experiences_envelope_filters_pagination_and_search(tmp_path: Path):
    app, path = _api_app(tmp_path)
    with TestClient(app) as client:
        r = client.get("/v1/experiences")
        assert r.status_code == 200
        body = r.json()
        assert body["schema"] == "skydive.api/v1"
        assert body["ok"] is True
        assert body["meta"]["trace_id"].startswith("tr_")
        assert body["meta"]["ts"]
        data = body["data"]
        assert data["mode"] == "list"
        assert data["total"] == 5 and data["library_total"] == 5
        assert data["limit"] == 50 and data["offset"] == 0 and data["next_cursor"] is None
        assert data["store"] == str(path)
        assert [i["id"] for i in data["items"]] == [A_ID, B_ID, C_ID, D_ID, E_ID]
        assert data["items"][0]["schema"] == "routine.experience/v1"
        assert data["status_counts"] == {
            "active": 4,
            "promoted_to_routine": 0,
            "superseded": 0,
            "retired": 1,
        }

        ids = lambda url: [i["id"] for i in client.get(url).json()["data"]["items"]]
        assert ids("/v1/experiences?kind=failure_lesson") == [B_ID]
        assert ids("/v1/experiences?status=retired") == [E_ID]
        assert ids("/v1/experiences?app=chrome") == [B_ID]
        assert ids("/v1/experiences?min_confidence=0.70") == [A_ID, B_ID, C_ID]
        assert ids("/v1/experiences?sort=recent") == [E_ID, D_ID, C_ID, B_ID, A_ID]
        assert ids("/v1/experiences?sort=seen") == [A_ID, B_ID, C_ID, D_ID, E_ID]

        p1 = client.get("/v1/experiences?limit=2").json()["data"]
        assert p1["total"] == 5 and len(p1["items"]) == 2 and p1["next_cursor"] == "2"
        p2 = client.get("/v1/experiences?limit=2&cursor=2").json()["data"]
        assert [i["id"] for i in p2["items"]] == [C_ID, D_ID]
        assert p2["next_cursor"] == "4"
        p3 = client.get("/v1/experiences?limit=2&cursor=4").json()["data"]
        assert [i["id"] for i in p3["items"]] == [E_ID]
        assert p3["next_cursor"] is None
        # `offset` is accepted as a friendly alias for `cursor`.
        assert [i["id"] for i in client.get("/v1/experiences?offset=4").json()["data"]["items"]] == [E_ID]

        search = client.get("/v1/experiences", params={"q": "打开计算机应用", "app": "Calculator"}).json()
        assert search["ok"] is True
        sdata = search["data"]
        assert sdata["mode"] == "search" and sdata["query"] == "打开计算机应用"
        assert sdata["items"][0]["id"] == C_ID
        assert sdata["items"][0]["hit"]["experience_id"] == C_ID
        assert sdata["items"][0]["hit"]["matched_by"]
        assert "breakdown" in sdata["items"][0]["hit"]
        # Alias `query` works like `q`.
        assert client.get("/v1/experiences?query=整理下载目录里的发票").json()["data"]["items"][0]["id"] == D_ID

        # Search mode honours kind / app as real filters (not just echoed in `filters`).
        alias_only = client.get(
            "/v1/experiences", params={"q": "打开计算机应用", "app": "Calculator", "kind": "asr_alias"}
        ).json()["data"]
        assert [i["id"] for i in alias_only["items"]] == [C_ID]
        assert alias_only["total"] == 1 and alias_only["filters"]["kind"] == "asr_alias"
        assert (
            client.get(
                "/v1/experiences", params={"q": "打开计算机应用", "app": "Calculator", "kind": "failure_lesson"}
            ).json()["data"]["total"]
            == 0
        )
        # `app` filters out generic-scope cards in search mode too.
        assert (
            client.get("/v1/experiences", params={"q": "整理下载目录里的发票", "app": "Calculator"}).json()["data"]["total"]
            == 0
        )
        # Search mode honours explicit `status` (including retired cards) and `min_confidence`.
        retired_hit = client.get(
            "/v1/experiences", params={"q": "计算器窗口", "status": "retired", "min_confidence": "0"}
        ).json()["data"]
        assert [i["id"] for i in retired_hit["items"]] == [E_ID]
        assert retired_hit["filters"]["status"] == "retired"
        active_search = client.get(
            "/v1/experiences", params={"q": "计算器窗口", "status": "active", "min_confidence": "0"}
        ).json()["data"]
        assert active_search["total"] >= 1
        assert E_ID not in [i["id"] for i in active_search["items"]]
        assert all(i["status"] == "active" for i in active_search["items"])
        assert client.get("/v1/experiences", params={"q": "计算器窗口", "status": "retired"}).json()["data"]["total"] == 0


def test_admin_list_validation_errors_use_five_key_envelope(tmp_path: Path):
    app, path = _api_app(tmp_path)
    cases = [
        ("/v1/experiences?kind=bad", "kind", "success_playbook"),
        ("/v1/experiences?status=bad", "status", "retired"),
        ("/v1/experiences?sort=bad", "sort", "confidence"),
        ("/v1/experiences?limit=0", "limit", "1"),
        ("/v1/experiences?limit=abc", "limit", "整数"),
        ("/v1/experiences?cursor=xyz", "cursor", "整数"),
        ("/v1/experiences?min_confidence=2", "min_confidence", "0.00"),
    ]
    with TestClient(app) as client:
        for url, field, hint_part in cases:
            r = client.get(url)
            assert r.status_code == 400, (url, r.text)
            body = r.json()
            assert body["schema"] == "skydive.api/v1"
            assert body["ok"] is False and body["data"] is None
            err = body["error"]
            assert set(err) == {"code", "message", "path", "field", "hint"}
            assert err["code"] == "VALIDATION_ERROR"
            assert err["field"] == field
            assert hint_part in (err["hint"] or "")
            assert str(path) in (err["path"] or "")
            assert body["meta"]["trace_id"]


def test_admin_get_experience_card_and_not_found(tmp_path: Path):
    app, path = _api_app(tmp_path)
    with TestClient(app) as client:
        r = client.get(f"/v1/experiences/{A_ID}")
        assert r.status_code == 200
        body = r.json()
        assert body["ok"] is True
        assert body["data"]["card"]["id"] == A_ID
        assert body["data"]["card"]["schema"] == "routine.experience/v1"
        assert body["data"]["store"] == str(path)

        r = client.get("/v1/experiences/exp_missing")
        assert r.status_code == 404
        body = r.json()
        assert body["ok"] is False and body["error"]["code"] == "NOT_FOUND"
        assert body["error"]["field"] == "id"
        assert "experience list" in body["error"]["hint"]
        assert "exp_missing" in body["error"]["path"]


def test_admin_patch_edit_dry_run_apply_audit_and_validation(tmp_path: Path):
    app, path = _api_app(tmp_path)
    before_raw = path.read_text(encoding="utf-8")
    bak = path.with_name(path.name + ".bak")
    audit_path = path.parent / "experience_events.jsonl"
    lock_path = path.with_name(path.name + ".lock")
    lock_path.unlink(missing_ok=True)

    with TestClient(app) as client:
        # 1) dry-run: validates + diffs, leaves disk untouched (no lock file either).
        r = client.patch(
            f"/v1/experiences/{A_ID}",
            json={"confidence": 0.91, "status": "retired", "dry_run": True},
        )
        assert r.status_code == 200
        data = r.json()["data"]
        assert data["dry_run"] is True and data["changed"] is True
        assert data["changes"]["confidence"] == {"old": 0.82, "new": 0.91}
        assert data["changes"]["status"] == {"old": "active", "new": "retired"}
        assert data["card"]["stats"]["confidence"] == 0.91
        assert data["card"]["status"] == "retired"
        assert path.read_text(encoding="utf-8") == before_raw
        assert not bak.exists() and not audit_path.exists() and not lock_path.exists()

        # 2) real edit: persists, rotates .bak, appends audit.
        r = client.patch(
            f"/v1/experiences/{A_ID}",
            json={
                "goal_pattern": "打开应用{app}",
                "playbook": ["新要点一", "新要点二"],
                "scope": {"platform": "macos"},
                "confidence": 0.86,
            },
        )
        assert r.status_code == 200
        data = r.json()["data"]
        assert data["dry_run"] is False and data["changed"] is True
        assert data["backup"] == str(bak)
        assert set(data["changes"]) == {"goal_pattern", "playbook", "scope", "confidence"}
        assert data["changes"]["confidence"] == {"old": 0.82, "new": 0.86}
        reloaded = ExperienceStore.from_file(path).get(A_ID)
        assert reloaded is not None
        assert reloaded.goal_pattern == "打开应用{app}"
        assert reloaded.playbook == ["新要点一", "新要点二"]
        assert reloaded.scope.platform == "macos" and reloaded.scope.apps == ["Calculator"]
        assert reloaded.stats.confidence == 0.86
        assert bak.read_text(encoding="utf-8") == before_raw
        audit_text = audit_path.read_text(encoding="utf-8")
        audit = json.loads(audit_text.splitlines()[-1])
        assert audit["event"] == "experience.updated"
        assert audit["id"] == A_ID and audit["actor"] == "api"
        assert audit["changes"]["confidence"] == {"old": 0.82, "new": 0.86}
        assert audit["delta_confidence"] == pytest.approx(0.04)
        assert audit["seen"] == 5

        # 3) no-op edit is reported honestly without touching files, .bak or audit.
        raw_after = path.read_text(encoding="utf-8")
        bak_after = bak.read_text(encoding="utf-8")
        r = client.patch(f"/v1/experiences/{A_ID}", json={"goal_pattern": "打开应用{app}"})
        assert r.status_code == 200
        assert r.json()["data"]["changed"] is False
        assert path.read_text(encoding="utf-8") == raw_after
        assert bak.read_text(encoding="utf-8") == bak_after
        assert audit_path.read_text(encoding="utf-8") == audit_text

        # 4) validation / not-found matrix: required fields, whitelist and schema errors.
        #    Each tuple carries the message fragment too, so an immutable-field rejection
        #    cannot pass by accidentally falling into the unknown-field branch (both hints
        #    list the editable fields).
        cases = [
            (
                "/v1/experiences/exp_missing",
                {"confidence": 0.5},
                404,
                "NOT_FOUND",
                "id",
                "未找到经验卡片",
                "experience list",
            ),
            (f"/v1/experiences/{A_ID}", {}, 400, "VALIDATION_ERROR", None, "未提供要修改的字段", "至少"),
            (
                f"/v1/experiences/{A_ID}",
                {"dry_run": True},
                400,
                "VALIDATION_ERROR",
                None,
                "未提供要修改的字段",
                "至少",
            ),
            (f"/v1/experiences/{A_ID}", {"foo": 1}, 400, "VALIDATION_ERROR", "foo", "未知字段", "可编辑字段"),
            (
                f"/v1/experiences/{A_ID}",
                {"stats": {"seen": 9}},
                400,
                "VALIDATION_ERROR",
                "stats.seen",
                "不可通过维护接口修改",
                "仅 stats.confidence",
            ),
            (
                f"/v1/experiences/{A_ID}",
                {"confidence": 2},
                400,
                "SCHEMA_INVALID",
                "confidence",
                "超出允许范围",
                "0.00",
            ),
            (
                f"/v1/experiences/{A_ID}",
                {"kind": "bad"},
                400,
                "SCHEMA_INVALID",
                "kind",
                "不受支持",
                "success_playbook",
            ),
            # Required-field constraints: goal_pattern must not be blank; kind-specific
            # fields must be supplied (non-blank lesson / at least one playbook step).
            (
                f"/v1/experiences/{A_ID}",
                {"goal_pattern": "   "},
                400,
                "VALIDATION_ERROR",
                "goal_pattern",
                "不能为空",
                "不能为空",
            ),
            (
                f"/v1/experiences/{A_ID}",
                {"kind": "failure_lesson"},
                400,
                "SCHEMA_INVALID",
                "failure_lesson",
                "必须填写 failure_lesson",
                "failure_lesson",
            ),
            (
                f"/v1/experiences/{A_ID}",
                {"kind": "failure_lesson", "failure_lesson": "   "},
                400,
                "SCHEMA_INVALID",
                "failure_lesson",
                "必须填写 failure_lesson",
                "failure_lesson",
            ),
            (
                f"/v1/experiences/{B_ID}",
                {"kind": "success_playbook"},
                400,
                "SCHEMA_INVALID",
                "playbook",
                "至少需要 1 条 playbook",
                "playbook",
            ),
            (
                f"/v1/experiences/{B_ID}",
                {"kind": "success_playbook", "playbook": []},
                400,
                "SCHEMA_INVALID",
                "playbook",
                "至少需要 1 条 playbook",
                "playbook",
            ),
            (
                f"/v1/experiences/{A_ID}",
                {"confidence": 0.9, "dry_run": "yes"},
                400,
                "VALIDATION_ERROR",
                "dry_run",
                "必须是布尔值",
                "布尔",
            ),
        ]
        for url, payload, status, code, field, message_part, hint_part in cases:
            r = client.patch(url, json=payload)
            assert r.status_code == status, (url, payload, r.text)
            body = r.json()
            assert body["ok"] is False and body["error"]["code"] == code, (payload, body)
            assert body["error"]["field"] == field, (payload, body)
            assert message_part in body["error"]["message"], (payload, body)
            assert hint_part in (body["error"]["hint"] or ""), (payload, body)

        # 4b) every immutable field is reported as immutable (field points at the exact
        #     key) and rejected without touching the snapshot, .bak or audit log.
        for immutable_field in IMMUTABLE_FIELDS:
            if immutable_field == "stats":
                continue  # stats has its own sub-field rule, exercised above via stats.seen
            r = client.patch(f"/v1/experiences/{A_ID}", json={immutable_field: "x"})
            assert r.status_code == 400, (immutable_field, r.text)
            body = r.json()
            err = body["error"]
            assert err["code"] == "VALIDATION_ERROR", (immutable_field, body)
            assert err["field"] == immutable_field, (immutable_field, body)
            assert "不可通过维护接口修改" in err["message"], (immutable_field, body)
            assert "可编辑字段" in (err["hint"] or ""), (immutable_field, body)
        assert path.read_text(encoding="utf-8") == raw_after
        assert bak.read_text(encoding="utf-8") == bak_after
        assert audit_path.read_text(encoding="utf-8") == audit_text

        # 5) malformed JSON body & non-object JSON body.
        r = client.patch(
            f"/v1/experiences/{A_ID}",
            content=b"not-json",
            headers={"Content-Type": "application/json"},
        )
        assert r.status_code == 400
        body = r.json()
        assert body["ok"] is False and body["error"]["code"] == "VALIDATION_ERROR"
        assert "JSON" in body["error"]["message"] and body["error"]["hint"]
        r = client.patch(f"/v1/experiences/{A_ID}", json=["x"])
        assert r.status_code == 400 and r.json()["error"]["code"] == "VALIDATION_ERROR"


def test_admin_delete_experience_dry_run_apply_audit_and_not_found(tmp_path: Path):
    app, path = _api_app(tmp_path)
    before_raw = path.read_text(encoding="utf-8")
    bak = path.with_name(path.name + ".bak")
    audit_path = path.parent / "experience_events.jsonl"

    with TestClient(app) as client:
        r = client.delete(f"/v1/experiences/{B_ID}?dry_run=true")
        assert r.status_code == 200
        data = r.json()["data"]
        assert data["deleted"] is False and data["dry_run"] is True
        assert data["card"]["id"] == B_ID and data["remaining"] == 5
        assert path.read_text(encoding="utf-8") == before_raw
        assert not bak.exists() and not audit_path.exists()

        r = client.delete(f"/v1/experiences/{B_ID}")
        assert r.status_code == 200
        data = r.json()["data"]
        assert data["deleted"] is True and data["dry_run"] is False
        assert data["id"] == B_ID and data["remaining"] == 4
        assert data["backup"] == str(bak)
        reloaded = ExperienceStore.from_file(path)
        assert reloaded.get(B_ID) is None and len(reloaded.cards) == 4
        assert bak.read_text(encoding="utf-8") == before_raw
        audit = json.loads(audit_path.read_text(encoding="utf-8").splitlines()[-1])
        assert audit["event"] == "experience.forgotten"
        assert audit["id"] == B_ID and audit["actor"] == "api"
        assert audit["kind"] == "failure_lesson"
        assert audit["goal_pattern"] == "打开B站搜索{keyword}"

        r = client.delete(f"/v1/experiences/{B_ID}")
        assert r.status_code == 404
        body = r.json()
        assert body["ok"] is False and body["error"]["code"] == "NOT_FOUND"
        assert body["error"]["field"] == "id" and "experience list" in body["error"]["hint"]


def test_admin_experience_endpoints_are_loopback_only(tmp_path: Path):
    app, path = _api_app(tmp_path)
    raw_before = path.read_text(encoding="utf-8")

    with TestClient(app, client=("10.0.0.5", 43210)) as remote:
        calls = [
            ("get", "/v1/experiences", {}),
            ("get", f"/v1/experiences/{A_ID}", {}),
            ("patch", f"/v1/experiences/{A_ID}", {"json": {"confidence": 0.5}}),
            ("delete", f"/v1/experiences/{A_ID}", {}),
        ]
        for method, url, kwargs in calls:
            r = getattr(remote, method)(url, **kwargs)
            assert r.status_code == 403, (method, url, r.text)
            body = r.json()
            assert body["schema"] == "skydive.api/v1"
            assert body["ok"] is False and body["data"] is None
            err = body["error"]
            assert err["code"] == "PERMISSION_DENIED"
            assert "回环" in err["message"] or "loopback" in err["message"].lower()
            assert err["hint"] and "skydive-agent experience" in err["hint"]
            assert body["meta"]["trace_id"]

    assert path.read_text(encoding="utf-8") == raw_before
    assert not (path.parent / "experience_events.jsonl").exists()
    with TestClient(app) as local:
        assert local.get("/v1/experiences").status_code == 200


def test_admin_experience_lock_conflict_returns_423_locked(tmp_path: Path, monkeypatch):
    fcntl = pytest.importorskip("fcntl")
    app, path = _api_app(tmp_path)
    before_raw = path.read_text(encoding="utf-8")
    monkeypatch.setattr("skydive_agent.api.server._EXPERIENCE_LOCK_TIMEOUT_S", 0.1)
    lock_path = path.with_name(path.name + ".lock")
    fd = os.open(str(lock_path), os.O_RDWR | os.O_CREAT, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        os.ftruncate(fd, 0)
        os.write(fd, str(os.getpid()).encode("ascii"))
        with TestClient(app) as client:
            for method, url, kwargs in (
                ("patch", f"/v1/experiences/{A_ID}", {"json": {"confidence": 0.9}}),
                ("delete", f"/v1/experiences/{B_ID}", {}),
            ):
                r = getattr(client, method)(url, **kwargs)
                assert r.status_code == 423, r.text
                body = r.json()
                assert body["schema"] == "skydive.api/v1"
                assert body["ok"] is False and body["data"] is None
                err = body["error"]
                assert set(err) == {"code", "message", "path", "field", "hint"}
                assert err["code"] == "LOCKED"
                assert str(os.getpid()) in err["message"]
                assert "锁" in (err["hint"] or "")
                assert body["meta"]["trace_id"]
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)
    assert path.read_text(encoding="utf-8") == before_raw
    assert not (path.parent / "experience_events.jsonl").exists()
