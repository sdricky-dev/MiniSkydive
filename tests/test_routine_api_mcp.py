"""Admin API and MCP tests for routines / proposals / divergences (spec two §11 item 12)."""
from __future__ import annotations

import asyncio
import json
from datetime import datetime
from pathlib import Path
from typing import Any, AsyncIterator

import pytest
from starlette.testclient import TestClient

from skydive_agent.agent.runtime import SkyDiveRuntime
from skydive_agent.api.server import create_app
from skydive_agent.audio.asr import MockASR
from skydive_agent.config import AppConfig
from skydive_agent.mcp_server import SkydiveMCPServer
from skydive_agent.routines import divergence as div
from skydive_agent.routines import regression as reg
from skydive_agent.routines import revision as rev
from skydive_agent.routines.store import RoutineStore, dump_yaml

GOAL = "打开计算器"


class _NoopLLM:
    last_usage: dict[str, Any] = {}
    last_ttft_ms: float | None = 1.0

    async def stream_fast_action(self, messages: list[dict[str, Any]]) -> AsyncIterator[str]:
        yield 'say "ok"\ndone "ok"\n'

    async def reflect_low_thinking(self, messages: list[dict[str, Any]]):
        from skydive_agent.llm.client import LLMCallResult

        return LLMCallResult(content='{"task_completed": true, "should_continue": false, "next_action_plan": ""}')

    async def aclose(self) -> None:
        return None


def _payload(version: int = 1, *, status: str = "verified") -> dict[str, Any]:
    return {
        "schema": "routine.script/v1",
        "id": "calc-open",
        "version": version,
        "status": status,
        "triggers": [GOAL],
        "params": {},
        "steps": [
            {"kind": "action", "action": "open_app", "args": {"text": "计算器"}},
            {"kind": "wait_for", "expect": "app_frontmost", "args": {"app": "Calculator"}, "timeout_ms": 300},
        ],
        "on_failure": {"mode": "escalate"},
    }


def _manifest() -> dict[str, Any]:
    return {
        "initial_frame": {"seq": 1, "width": 1280, "height": 800},
        "frames": [{"seq": 2, "width": 1280, "height": 800}],
        "focus": {"app": "Calculator", "window": {"app": "Calculator", "title": "Calculator", "bounds": [0, 0, 800, 600]}},
        "ocr": {"1": [{"text": "搜索", "bbox": [380, 280, 420, 310], "confidence": 0.99}]},
        "clock": 1000,
    }


def _write_case(root: Path) -> None:
    directory = root / "tests" / "calc-open"
    package_rel = "routines/tests/calc-open/fixtures/happy"
    package = root / "tests" / "calc-open" / "fixtures" / "happy"
    package.mkdir(parents=True, exist_ok=True)
    (package / "manifest.json").write_text(json.dumps(_manifest(), ensure_ascii=False, indent=2), encoding="utf-8")
    directory.mkdir(parents=True, exist_ok=True)
    payload = {
        "schema": reg.CASE_SCHEMA,
        "id": "calc-open__happy",
        "routine_id": "calc-open",
        "kind": "fixture",
        "tags": ["happy"],
        "fixture": {"package": package_rel, "manifest": "manifest.json"},
        "expect": {"final_status": "completed", "llm_calls": 0, "divergences": 0},
    }
    (directory / "happy.yaml").write_text(dump_yaml(payload), encoding="utf-8")


def _app(tmp_path: Path):
    root = tmp_path / "routines"
    store = RoutineStore(root)
    store.save(_payload())
    _write_case(root)
    cfg = AppConfig()
    cfg.routines.dir = str(root)
    cfg.context.runs_dir = str(tmp_path / "runs")
    cfg.context.restore_recent_memory = False
    cfg.agent.dry_run = True
    cfg.agent.auto_capture_screen = False
    rt = SkyDiveRuntime(
        cfg,
        llm=_NoopLLM(),
        asr=MockASR(),
        routine_predicate=lambda expect, args: True,
    )
    return create_app(runtime=rt), rt, root, store


def test_routines_api_list_show_and_errors(tmp_path: Path):
    app, rt, root, store = _app(tmp_path)
    with TestClient(app) as client:
        resp = client.get("/v1/routines")
        assert resp.status_code == 200
        env = resp.json()
        assert env["schema"] == "skydive.api/v1" and env["ok"] is True
        assert [i["id"] for i in env["data"]["items"]] == ["calc-open"]
        assert env["data"]["total"] == 1 and env["data"]["next_cursor"] is None

        resp = client.get("/v1/routines?status=quarantined")
        assert resp.json()["data"]["items"] == []

        resp = client.get("/v1/routines/calc-open")
        assert resp.status_code == 200
        data = resp.json()["data"]
        assert data["script"]["id"] == "calc-open"
        assert data["plan"][0].startswith("open_app")
        assert data["proposals"] == []

        resp = client.get("/v1/routines/missing")
        assert resp.status_code == 404
        err = resp.json()["error"]
        assert err["code"] == "NOT_FOUND" and err["hint"]

        resp = client.get("/v1/routines?limit=0")
        assert resp.status_code == 400 and resp.json()["error"]["code"] == "VALIDATION_ERROR"


def test_routine_run_api_dry_run_and_replay(tmp_path: Path):
    app, rt, root, store = _app(tmp_path)
    with TestClient(app) as client:
        resp = client.post("/v1/routines/calc-open/run", json={"dry_run": True})
        assert resp.status_code == 200
        data = resp.json()["data"]
        assert data["dry_run"] is True and len(data["plan"]) == 2

        resp = client.post("/v1/routines/calc-open/run", json={})
        assert resp.status_code == 200, resp.text
        data = resp.json()["data"]
        assert data["status"] == "completed" and data["llm_calls"] == 0
        assert data["routine_id"] == "calc-open"

        resp = client.post("/v1/routines/calc-open/run", json={"version": "bad"})
        assert resp.status_code == 400 and resp.json()["error"]["field"] == "version"

        # non-loopback clients cannot trigger a run
        with TestClient(app, client=("10.0.0.5", 43210)) as remote:
            resp = remote.post("/v1/routines/calc-open/run", json={"dry_run": True})
            assert resp.status_code == 403
            assert resp.json()["error"]["code"] == "PERMISSION_DENIED"


def test_routine_proposals_api_create_list_and_rollback(tmp_path: Path):
    app, rt, root, store = _app(tmp_path)
    with TestClient(app) as client:
        changes = [{"path": "steps[1].timeout_ms", "op": "replace", "before": 300, "after": 500, "reason": "放宽"}]
        resp = client.post("/v1/routines/calc-open/proposals", json={"changes": changes, "summary": "放宽等待"})
        assert resp.status_code == 201, resp.text
        data = resp.json()["data"]
        pid = data["proposal"]["proposal_id"]
        assert pid == "rev_calc-open_0001" and data["proposal"]["status"] == "open"

        resp = client.get("/v1/routines/calc-open/proposals?status=open")
        assert resp.status_code == 200
        items = resp.json()["data"]["items"]
        assert [i["proposal_id"] for i in items] == [pid]

        resp = client.post("/v1/routines/calc-open/proposals", json={"changes": []})
        assert resp.status_code == 400 and resp.json()["error"]["field"] == "changes"

        # rollback preview → apply without yes → apply with yes
        store.save(_payload(version=2), archive=True)
        resp = client.post("/v1/routines/calc-open/rollback", json={"to": 1})
        assert resp.status_code == 200
        data = resp.json()["data"]
        assert data["dry_run"] is True and data["new_version"] == 3
        assert store.load("calc-open").version == 2

        resp = client.post("/v1/routines/calc-open/rollback", json={"to": 1, "apply": True})
        assert resp.status_code == 409
        assert resp.json()["error"]["code"] == "NEEDS_CONFIRM"
        assert store.load("calc-open").version == 2

        resp = client.post("/v1/routines/calc-open/rollback", json={"to": 1, "apply": True, "yes": True})
        assert resp.status_code == 200, resp.text
        data = resp.json()["data"]
        assert data["applied"] is True and data["new_version"] == 3
        assert store.load("calc-open").version == 3

        # non-loopback clients cannot create proposals or rollback
        with TestClient(app, client=("10.0.0.5", 43210)) as remote:
            assert remote.post("/v1/routines/calc-open/proposals", json={"changes": changes}).status_code == 403
            assert remote.post("/v1/routines/calc-open/rollback", json={"to": 1}).status_code == 403


def test_divergences_api_list_show_and_routine_filter(tmp_path: Path):
    app, rt, root, store = _app(tmp_path)
    session_dir = Path(rt.history.session_dir)
    for divergence_id, routine_id in (("div_api_aaaaaa", "calc-open"), ("div_api_bbbbbb", "other")):
        div.record_failure(
            session_dir,
            run_id="rrun_api",
            session_id="desktop",
            routine_id=routine_id,
            routine_version=1,
            routine_status="verified",
            script_sha256="abc123",
            goal=GOAL,
            failure_code="ASSERT_TIMEOUT",
            step=2,
            step_kind="wait_for",
            message="timeout",
            resolution_path="failed",
            divergence_id=divergence_id,
        )
    with TestClient(app) as client:
        resp = client.get("/v1/divergences")
        assert resp.status_code == 200
        assert resp.json()["data"]["total"] == 2

        resp = client.get("/v1/divergences?routine=calc-open")
        items = resp.json()["data"]["items"]
        assert [i["divergence_id"] for i in items] == ["div_api_aaaaaa"]

        resp = client.get("/v1/routines/calc-open/divergences")
        assert resp.status_code == 200
        items = resp.json()["data"]["items"]
        assert [i["divergence_id"] for i in items] == ["div_api_aaaaaa"]
        assert items[0]["code"] == "ASSERT_TIMEOUT"

        resp = client.get("/v1/divergences/div_api_aaaaaa")
        assert resp.status_code == 200
        assert resp.json()["data"]["record"]["failure"]["code"] == "ASSERT_TIMEOUT"

        resp = client.get("/v1/divergences/div_missing")
        assert resp.status_code == 404 and resp.json()["error"]["code"] == "NOT_FOUND"


def test_mcp_routine_tools(tmp_path: Path):
    root = tmp_path / "routines"
    store = RoutineStore(root)
    store.save(_payload())
    rev.create_proposal(
        root,
        "calc-open",
        changes=[{"path": "steps[1].timeout_ms", "op": "replace", "before": 300, "after": 500}],
    )
    session_dir = tmp_path / "runs" / "desktop"
    div.record_failure(
        session_dir,
        run_id="rrun_mcp",
        session_id="desktop",
        routine_id="calc-open",
        routine_version=1,
        routine_status="verified",
        script_sha256="abc123",
        goal=GOAL,
        failure_code="LOCATE_MISS",
        step=2,
        step_kind="wait_for",
        message="miss",
        resolution_path="failed",
        divergence_id="div_mcp_cccccc",
    )
    server = SkydiveMCPServer(dry_run=True)

    res = asyncio.run(server.handle_tool_call("routine_list", {"routines_dir": str(root)}))
    assert res["isError"] is False
    payload = json.loads(res["content"][0]["text"])
    assert payload["total"] == 1 and payload["items"][0]["id"] == "calc-open"

    res = asyncio.run(server.handle_tool_call("routine_list", {"routines_dir": str(root), "status": "draft"}))
    assert json.loads(res["content"][0]["text"])["items"] == []

    res = asyncio.run(server.handle_tool_call("routine_proposals", {"routines_dir": str(root), "routine_id": "calc-open"}))
    payload = json.loads(res["content"][0]["text"])
    assert payload["total"] == 1 and payload["items"][0]["proposal_id"] == "rev_calc-open_0001"

    res = asyncio.run(
        server.handle_tool_call("routine_proposals", {"routines_dir": str(root), "proposal_id": "rev_calc-open_0001"})
    )
    payload = json.loads(res["content"][0]["text"])
    assert payload["proposal"]["changes"][0]["after"] == 500

    res = asyncio.run(server.handle_tool_call("routine_run", {"routines_dir": str(root), "routine_id": "calc-open"}))
    assert res["isError"] is False
    payload = json.loads(res["content"][0]["text"])
    assert payload["dry_run"] is True and payload["plan"][0].startswith("open_app")

    res = asyncio.run(server.handle_tool_call("routine_run", {"routines_dir": str(root), "routine_id": "missing"}))
    assert res["isError"] is True and "不存在" in res["content"][0]["text"]

    res = asyncio.run(server.handle_tool_call("divergence_list", {"session_dir": str(session_dir)}))
    assert res["isError"] is False
    payload = json.loads(res["content"][0]["text"])
    assert payload["total"] == 1 and payload["items"][0]["divergence_id"] == "div_mcp_cccccc"

    tools = {t["name"] for t in __import__("skydive_agent.mcp_server", fromlist=["TOOLS"]).TOOLS}
    assert {"routine_list", "routine_run", "routine_proposals", "divergence_list"} <= tools
