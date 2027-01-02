"""Tests for `scripts/upstream_sync.py` (upstream merge capability for this fork).

Covers the parts that decide whether a sync is safe:
* remote identity parsing (never push to upstream);
* ahead/behind accounting and pending-commit listing;
* **conflict pre-check** without touching the working tree;
* merge aborting with actionable guidance when conflicts exist;
* dry-run leaving the repository untouched;
* `init` being idempotent;
* CLI envelopes / exit codes (0 ok, 2 usage, 3 needs human).
"""
from __future__ import annotations

import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "upstream_sync.py"


def _load_module():
    spec = importlib.util.spec_from_file_location("upstream_sync", _SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["upstream_sync"] = module
    spec.loader.exec_module(module)
    return module


sync_mod = _load_module()


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def _git(repo: Path, *args: str, check: bool = True) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(repo),
        capture_output=True,
        text=True,
        check=False,
    )
    if check and proc.returncode != 0:
        raise AssertionError(f"git {' '.join(args)} failed: {proc.stderr or proc.stdout}")
    return proc.stdout.strip()


def _init_repo(path: Path, *, branch: str = "main") -> Path:
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-q")
    _git(path, "symbolic-ref", "HEAD", f"refs/heads/{branch}")
    _git(path, "config", "user.email", "sync@example.com")
    _git(path, "config", "user.name", "Sync Test")
    _git(path, "config", "commit.gpgsign", "false")
    return path


def _clone(bare: Path, dest: Path) -> Path:
    """克隆一个裸仓库（保留共同祖先，便于制造快进提交）。"""
    proc = subprocess.run(
        ["git", "clone", "-q", str(bare), str(dest)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout
    _git(dest, "config", "user.email", "sync@example.com")
    _git(dest, "config", "user.name", "Sync Test")
    _git(dest, "config", "commit.gpgsign", "false")
    return dest


def _init_bare(path: Path, *, branch: str = "main") -> Path:
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-q", "--bare")
    _git(path, "symbolic-ref", "HEAD", f"refs/heads/{branch}")
    return path


def _commit(repo: Path, name: str, content: str, *, message: str = "change") -> None:
    (repo / name).write_text(content, encoding="utf-8")
    _git(repo, "add", name)
    _git(repo, "commit", "-q", "-m", message)


@pytest.fixture()
def workspace(tmp_path: Path) -> dict:
    """一个带 origin/upstream 远程的最小仓库对。"""
    upstream_bare = _init_bare(tmp_path / "MiG-NJU" / "MiniSkydive.git")
    origin_bare = _init_bare(tmp_path / "origin.git")
    work = _init_repo(tmp_path / "work")
    _commit(work, "README.md", "base\n")
    _git(work, "remote", "add", "origin", str(origin_bare))
    _git(work, "remote", "add", "upstream", str(upstream_bare))
    _git(work, "push", "-q", "origin", "main")
    _git(work, "push", "-q", "upstream", "main")
    _git(work, "fetch", "-q", "upstream", "main")
    _git(work, "fetch", "-q", "origin", "main")
    return {
        "work": work,
        "upstream_bare": upstream_bare,
        "origin_bare": origin_bare,
        "origin_url": str(origin_bare),
        "upstream_url": str(upstream_bare),
    }


def _run(args: list, capsys) -> tuple:
    code = sync_mod.main(args)
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def _json_payload(out: str) -> dict:
    return json.loads(out)


# ---------------------------------------------------------------------------
# pure helpers
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "url,expected",
    [
        ("https://github.com/MiG-NJU/MiniSkydive.git", "MiG-NJU/MiniSkydive"),
        ("https://github.com/MiG-NJU/MiniSkydive", "MiG-NJU/MiniSkydive"),
        ("git@github.com:MiG-NJU/MiniSkydive.git", "MiG-NJU/MiniSkydive"),
        ("https://user@github.com/sdricky-dev/MiniSkydive.git", "sdricky-dev/MiniSkydive"),
        # Windows 本地路径（测试里用裸仓库模拟远程）：反斜杠也必须能解析。
        (r"C:\Users\runneradmin\AppData\Local\Temp\MiG-NJU\MiniSkydive.git", "MiG-NJU/MiniSkydive"),
    ],
)
def test_owner_repo_from_url(url: str, expected: str) -> None:
    assert sync_mod._owner_repo_from_url(url) == expected


def test_pid_alive_does_not_kill_the_holder() -> None:
    """Windows 上 os.kill(pid, 0) 会真的终止进程——必须走 ctypes 查句柄。"""
    assert sync_mod._pid_alive(os.getpid()) is True
    assert sync_mod._pid_alive(2 ** 30) is False


def test_palette_is_inert_when_disabled() -> None:
    palette = sync_mod.Palette(False)
    assert palette.red("boom") == "boom"
    assert palette.green("ok") == "ok"


# ---------------------------------------------------------------------------
# check
# ---------------------------------------------------------------------------


def test_check_reports_up_to_date_repository(workspace: dict, capsys) -> None:
    code, out, _ = _run(
        ["--repo-path", str(workspace["work"]), "check", "--json", "--color", "never"],
        capsys,
    )
    assert code == sync_mod.EXIT_OK
    envelope = _json_payload(out)
    assert envelope["schema"] == sync_mod.SCRIPT_SCHEMA
    assert envelope["ok"] is True
    data = envelope["data"]
    assert data["behind"] == 0 and data["ahead"] == 0
    assert data["up_to_date"] is True
    assert data["conflicts"] == []
    assert envelope["meta"]["command"] == "check"
    assert envelope["meta"]["trace_id"].startswith("tr_")


def test_check_lists_pending_upstream_commits(workspace: dict, capsys) -> None:
    other = _clone(workspace["upstream_bare"], workspace["work"].parent / "other")
    _commit(other, "upstream.txt", "upstream change\n", message="upstream: add file")
    _git(other, "push", "-q", str(workspace["upstream_bare"]), "main")
    _git(other, "fetch", "-q", str(workspace["upstream_bare"]), "main")

    code, out, _ = _run(
        ["--repo-path", str(workspace["work"]), "check", "--json", "--color", "never"],
        capsys,
    )
    assert code == sync_mod.EXIT_OK
    data = _json_payload(out)["data"]
    assert data["behind"] == 1
    assert data["up_to_date"] is False
    assert len(data["pending_commits"]) == 1
    assert data["pending_commits"][0]["subject"] == "upstream: add file"
    assert "upstream.txt" in data["changed_files"]


def test_check_previews_conflicts_without_touching_worktree(workspace: dict, capsys) -> None:
    work = workspace["work"]
    _commit(work, "shared.txt", "local version\n", message="local: edit shared file")
    _git(work, "push", "-q", "origin", "main")

    other = _clone(workspace["upstream_bare"], work.parent / "other")
    _commit(other, "shared.txt", "upstream version\n", message="upstream: edit shared file")
    _git(other, "push", "-q", str(workspace["upstream_bare"]), "main")
    _git(other, "fetch", "-q", str(workspace["upstream_bare"]), "main")

    before = _git(work, "status", "--porcelain")
    code, out, _ = _run(
        ["--repo-path", str(work), "check", "--json", "--color", "never"],
        capsys,
    )
    assert code == sync_mod.EXIT_OK
    data = _json_payload(out)["data"]
    assert data["has_conflicts"] is True
    assert "shared.txt" in data["conflicts"]
    # The pre-check must not modify the working tree.
    assert _git(work, "status", "--porcelain") == before


# ---------------------------------------------------------------------------
# merge
# ---------------------------------------------------------------------------


def test_merge_dry_run_leaves_repository_untouched(workspace: dict, capsys) -> None:
    work = workspace["work"]
    other = _clone(workspace["upstream_bare"], work.parent / "other")
    _commit(other, "upstream.txt", "new\n", message="upstream: add file")
    _git(other, "push", "-q", str(workspace["upstream_bare"]), "main")

    before_head = _git(work, "rev-parse", "HEAD")
    before_branches = _git(work, "branch", "--list")
    code, out, _ = _run(
        ["--repo-path", str(work), "merge", "--dry-run", "--json", "--color", "never"],
        capsys,
    )
    assert code == sync_mod.EXIT_OK
    data = _json_payload(out)["data"]
    assert data["dry_run"] is True and data["merged"] is False
    assert _git(work, "rev-parse", "HEAD") == before_head
    assert _git(work, "branch", "--list") == before_branches


def test_merge_creates_sync_branch_and_leaves_origin_untouched(workspace: dict, capsys) -> None:
    work = workspace["work"]
    other = _clone(workspace["upstream_bare"], work.parent / "other")
    _commit(other, "upstream.txt", "new\n", message="upstream: add file")
    _git(other, "push", "-q", str(workspace["upstream_bare"]), "main")

    origin_before = _git(workspace["origin_bare"], "rev-parse", "main")
    code, out, _ = _run(
        ["--repo-path", str(work), "merge", "--json", "--color", "never"],
        capsys,
    )
    assert code == sync_mod.EXIT_OK
    data = _json_payload(out)["data"]
    assert data["merged"] is True
    assert data["destination"] == sync_mod.DEFAULT_SYNC_BRANCH
    assert _git(work, "branch", "--list", "sync/upstream")
    assert (work / "upstream.txt").exists()
    # The shared target branch must not move until the change is pushed.
    assert _git(workspace["origin_bare"], "rev-parse", "main") == origin_before


def test_merge_aborts_on_conflict_and_explains_next_steps(workspace: dict, capsys) -> None:
    work = workspace["work"]
    _commit(work, "shared.txt", "local version\n", message="local: edit shared file")
    _git(work, "push", "-q", "origin", "main")

    other = _clone(workspace["upstream_bare"], work.parent / "other")
    _commit(other, "shared.txt", "upstream version\n", message="upstream: edit shared file")
    _git(other, "push", "-q", str(workspace["upstream_bare"]), "main")

    before_head = _git(work, "rev-parse", "HEAD")
    code, out, err = _run(
        ["--repo-path", str(work), "merge", "--json", "--color", "never"],
        capsys,
    )
    assert code == sync_mod.EXIT_NEEDS_HUMAN
    envelope = _json_payload(out)
    assert envelope["ok"] is False
    assert envelope["error"]["code"] == "CONFLICT"
    assert "shared.txt" in envelope["error"]["hint"]
    # The abort must leave the repository exactly as it was.
    assert _git(work, "rev-parse", "HEAD") == before_head
    assert _git(work, "status", "--porcelain") == ""


def test_merge_rejects_stale_local_target(workspace: dict, capsys) -> None:
    work = workspace["work"]
    other = _clone(workspace["upstream_bare"], work.parent / "other")
    _commit(other, "upstream.txt", "new\n", message="upstream: add file")
    _git(other, "push", "-q", str(workspace["origin_bare"]), "main")
    _git(work, "fetch", "-q", "origin", "main")

    code, out, _ = _run(
        ["--repo-path", str(work), "merge", "--json", "--color", "never"],
        capsys,
    )
    assert code == sync_mod.EXIT_NEEDS_HUMAN
    envelope = _json_payload(out)
    assert envelope["error"]["code"] == "STALE_TARGET"
    assert "git pull --ff-only" in envelope["error"]["hint"]


# ---------------------------------------------------------------------------
# push / init / doctor
# ---------------------------------------------------------------------------


def test_push_refuses_to_target_upstream(workspace: dict, capsys) -> None:
    code, out, _ = _run(
        [
            "--repo-path",
            str(workspace["work"]),
            "push",
            "--remote",
            "upstream",
            "--json",
            "--color",
            "never",
        ],
        capsys,
    )
    assert code == sync_mod.EXIT_USAGE
    envelope = _json_payload(out)
    assert envelope["error"]["code"] == "USAGE_ERROR"
    assert "upstream" in envelope["error"]["message"]


def test_push_dry_run_reports_without_pushing(workspace: dict, capsys) -> None:
    work = workspace["work"]
    origin_before = _git(workspace["origin_bare"], "rev-parse", "main")
    code, out, _ = _run(
        ["--repo-path", str(work), "push", "--dry-run", "--json", "--color", "never"],
        capsys,
    )
    assert code == sync_mod.EXIT_OK
    data = _json_payload(out)["data"]
    assert data["dry_run"] is True and data["pushed"] is False
    assert _git(workspace["origin_bare"], "rev-parse", "main") == origin_before


def test_init_configures_upstream_remote_idempotently(tmp_path: Path, capsys) -> None:
    work = _init_repo(tmp_path / "solo")
    _git(work, "remote", "add", "origin", str(tmp_path / "origin.git"))

    code, out, _ = _run(
        ["--repo-path", str(work), "init", "--json", "--color", "never"],
        capsys,
    )
    assert code == sync_mod.EXIT_OK
    data = _json_payload(out)["data"]
    assert data["upstream"] == sync_mod.DEFAULT_UPSTREAM
    remotes = _git(work, "remote", "-v")
    assert "upstream" in remotes
    assert "MiG-NJU/MiniSkydive" in remotes

    code, out, _ = _run(
        ["--repo-path", str(work), "init", "--json", "--color", "never"],
        capsys,
    )
    assert code == sync_mod.EXIT_OK
    remote_lines = [line for line in _git(work, "remote", "-v").splitlines() if line.startswith("upstream\t")]
    assert len(remote_lines) == 2  # fetch + push 各一行；重复 init 不应再新增远程


def test_doctor_reports_each_check(workspace: dict, capsys) -> None:
    code, out, _ = _run(
        ["--repo-path", str(workspace["work"]), "doctor", "--json", "--color", "never"],
        capsys,
    )
    assert code == sync_mod.EXIT_OK
    data = _json_payload(out)["data"]
    ids = {item["id"] for item in data["checks"]}
    # 检查项集合必须稳定（跨平台、跨环境一致），便于脚本化断言。
    assert ids == {
        "git",
        "origin_remote",
        "upstream_remote",
        "upstream_push_guard",
        "gh_cli",
        "worktree",
        "current_branch",
        "upstream_state",
        "conflict_precheck",
    }
    assert data["summary"]["errors"] == 0


def test_doctor_without_upstream_remote_still_reports_every_check(tmp_path: Path, capsys) -> None:
    work = _init_repo(tmp_path / "solo")
    _git(work, "remote", "add", "origin", str(tmp_path / "origin.git"))
    # 故意不提交：仓库处于 unborn HEAD，doctor 也要能正常给出全部检查项。

    code, out, _ = _run(
        ["--repo-path", str(work), "doctor", "--json", "--color", "never"],
        capsys,
    )
    assert code == sync_mod.EXIT_OK, out
    data = _json_payload(out)["data"]
    ids = {item["id"] for item in data["checks"]}
    assert "upstream_state" in ids and "conflict_precheck" in ids
    upstream_state = next(item for item in data["checks"] if item["id"] == "upstream_state")
    assert upstream_state["status"] == "warn"
    assert "init" in upstream_state["hint"]
    # 缺少上游远程是"需要处理"，但不是脚本崩溃。
    assert data["summary"]["errors"] >= 1


def test_unknown_command_is_a_usage_error(capsys) -> None:
    with pytest.raises(SystemExit) as excinfo:
        sync_mod.main(["definitely-not-a-command"])
    assert excinfo.value.code == sync_mod.EXIT_USAGE


# ---------------------------------------------------------------------------
# sync（复合路径：merge → push → pr）
# ---------------------------------------------------------------------------


def _push_upstream_commit(workspace: dict, name: str, content: str, message: str) -> None:
    other = _clone(workspace["upstream_bare"], workspace["work"].parent / "other")
    _commit(other, name, content, message=message)
    _git(other, "push", "-q", str(workspace["upstream_bare"]), "main")


def test_sync_dry_run_exercises_full_path_without_side_effects(workspace: dict, capsys) -> None:
    """演练必须真的走到 merge / push / pr 三段的代码路径（只报告，不动仓库）。"""
    work = workspace["work"]
    _push_upstream_commit(workspace, "upstream.txt", "new\n", "upstream: add file")
    head_before = _git(work, "rev-parse", "HEAD")
    branches_before = _git(work, "branch", "--list")
    origin_before = _git(workspace["origin_bare"], "rev-parse", "main")

    code, out, _ = _run(
        ["--repo-path", str(work), "sync", "--dry-run", "--json", "--color", "never"],
        capsys,
    )
    assert code == sync_mod.EXIT_OK, out
    data = _json_payload(out)["data"]
    assert data["outcome"] == "dry_run"
    assert data["state"]["behind"] == 1
    assert data["merge"]["dry_run"] is True
    assert data["push"]["dry_run"] is True
    assert data["pr"]["dry_run"] is True
    assert data["pr"]["head"] == sync_mod.DEFAULT_SYNC_BRANCH
    assert "upstream: add file" in data["pr"]["body"]
    # 演练不得改动任何引用或工作区。
    assert _git(work, "rev-parse", "HEAD") == head_before
    assert _git(work, "branch", "--list") == branches_before
    assert _git(workspace["origin_bare"], "rev-parse", "main") == origin_before


def test_sync_direct_merges_and_pushes_to_origin(workspace: dict, capsys) -> None:
    work = workspace["work"]
    _push_upstream_commit(workspace, "upstream.txt", "new\n", "upstream: add file")

    code, out, _ = _run(
        [
            "--repo-path",
            str(work),
            "sync",
            "--direct",
            "--yes",
            "--json",
            "--color",
            "never",
        ],
        capsys,
    )
    assert code == sync_mod.EXIT_OK, out
    data = _json_payload(out)["data"]
    assert data["outcome"] == "synced"
    assert data["merge"]["merged"] is True
    assert data["push"]["pushed"] is True
    assert data["push"]["branch"] == "main"
    assert _git(work, "rev-parse", "HEAD") == _git(workspace["origin_bare"], "rev-parse", "main")
    assert _git(workspace["origin_bare"], "show", "main:upstream.txt") == "new"


def test_sync_no_fetch_uses_the_existing_upstream_ref(workspace: dict, capsys) -> None:
    """CI 已预先 fetch 时，--no-fetch 应直接使用本地 upstream/main，不再访问网络。"""
    work = workspace["work"]
    _push_upstream_commit(workspace, "upstream.txt", "new\n", "upstream: add file")
    _git(work, "fetch", "-q", "upstream", "main")

    code, out, _ = _run(
        [
            "--repo-path",
            str(work),
            "sync",
            "--no-fetch",
            "--dry-run",
            "--json",
            "--color",
            "never",
        ],
        capsys,
    )
    assert code == sync_mod.EXIT_OK, out
    data = _json_payload(out)["data"]
    assert data["state"]["behind"] == 1
    assert data["outcome"] == "dry_run"


def test_workflow_schedule_uses_explicit_sync_mode() -> None:
    """定时触发（inputs.mode 为空）必须显式按 sync 处理，不能靠隐式比较。"""
    workflow = (
        Path(__file__).resolve().parents[1] / ".github" / "workflows" / "upstream-sync.yml"
    ).read_text(encoding="utf-8")
    assert "github.event_name == 'schedule'" in workflow
    assert "SYNC_MODE == 'sync'" in workflow
    assert "inputs.mode != 'check'" not in workflow
    assert "sync --yes" in workflow


def test_no_subcommand_prints_help(capsys) -> None:
    assert sync_mod.main([]) == sync_mod.EXIT_USAGE
    out = capsys.readouterr().out
    assert "upstream_sync.py" in out
    assert "doctor" in out


# ---------------------------------------------------------------------------
# report 子命令：渲染 GitHub Summary 报告
# ---------------------------------------------------------------------------


def _bash() -> str:
    """返回可用的 bash 路径；不可用时跳过（Windows runner 上的 bash 可能是未装的 WSL 存根）。"""
    if os.name != "posix":
        pytest.skip("bash 语法校验只在 POSIX 宿主上执行")
    bash = shutil.which("bash")
    if bash is None:
        pytest.skip("bash is not available on this host")
    return bash


def _write_envelope(path: Path, data: dict, *, ok: bool = True) -> Path:
    payload = {
        "schema": "skydive.sync/v1",
        "ok": ok,
        "data": data,
        "meta": {"command": "check", "ts": "2027-01-02 10:00:00", "trace_id": "tr_test", "elapsed_ms": 1.0},
    }
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return path


def test_report_renders_conflicts_with_next_steps(tmp_path: Path, capsys) -> None:
    """冲突报告要写清冲突文件、影响面与可复制的处理步骤。"""
    envelope = _write_envelope(
        tmp_path / "check.json",
        {
            "target_branch": "main",
            "upstream_ref": "upstream/main",
            "behind": 82,
            "changed_file_count": 72,
            "conflicts": ["src/a.py", "src/b.py"],
        },
    )
    assert sync_mod.main(["report", "--input", str(envelope)]) == sync_mod.EXIT_OK
    out = capsys.readouterr().out
    assert "### ⚠ 上游合并存在冲突，需要人工处理" in out
    assert "`src/a.py`" in out
    assert "`src/b.py`" in out
    assert "82" in out
    assert "72" in out
    # 下一步必须是可复制执行的命令
    assert "git checkout -b sync/manual && git merge upstream/main" in out
    assert "pytest -q" in out


def test_report_output_is_plain_markdown_without_ansi(tmp_path: Path, capsys) -> None:
    """报告要原样写进 $GITHUB_STEP_SUMMARY，不能带 ANSI 颜色序列。"""
    envelope = _write_envelope(
        tmp_path / "check.json",
        {"target_branch": "main", "upstream_ref": "upstream/main", "behind": 1, "conflicts": ["x.py"]},
    )
    assert sync_mod.main(["report", "--input", str(envelope), "--color", "always"]) == sync_mod.EXIT_OK
    out = capsys.readouterr().out
    assert "\x1b[" not in out


def test_report_rejects_missing_input_file(tmp_path: Path, capsys) -> None:
    assert sync_mod.main(["report", "--input", str(tmp_path / "nope.json")]) == sync_mod.EXIT_FAIL
    err = capsys.readouterr().err
    assert "NOT_FOUND" in err
    assert "check --json" in err


def test_report_rejects_truncated_json(tmp_path: Path, capsys) -> None:
    """半截 JSON（CI 里被截断的输出）必须报错而不是静默生成空报告。"""
    broken = tmp_path / "check.json"
    broken.write_text('{"schema": "skydive.sync/v1", "data": {"behind": 1', encoding="utf-8")
    assert sync_mod.main(["report", "--input", str(broken)]) == sync_mod.EXIT_FAIL
    err = capsys.readouterr().err
    assert "INVALID_JSON" in err


def test_report_requires_input_argument(capsys) -> None:
    assert sync_mod.main(["report"]) == sync_mod.EXIT_FAIL
    err = capsys.readouterr().err
    assert "MISSING_INPUT" in err
    assert "--input" in err


def test_report_surfaces_failed_envelope_reason(tmp_path: Path, capsys) -> None:
    """失败信封要报出真正的原因，而不是笼统的"缺少 data 字段"。"""
    envelope = tmp_path / "check.json"
    envelope.write_text(
        json.dumps(
            {
                "schema": "skydive.sync/v1",
                "ok": False,
                "data": None,
                "error": {"code": "CONFLICT", "message": "合并上游会产生 3 个冲突文件", "hint": "先解决冲突"},
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    # CONFLICT 映射到"需人工处理"退出码，与脚本既有语义一致。
    assert sync_mod.main(["report", "--input", str(envelope)]) == sync_mod.EXIT_NEEDS_HUMAN
    err = capsys.readouterr().err
    assert "CONFLICT" in err
    assert "3 个冲突文件" in err
    assert "先解决冲突" in err
    assert "MISSING_DATA" not in err


def test_report_writes_to_github_step_summary(tmp_path: Path) -> None:
    """端到端：报告内容确实能落进 $GITHUB_STEP_SUMMARY 文件。"""
    bash = _bash()
    envelope = _write_envelope(
        tmp_path / "check.json",
        {
            "target_branch": "main",
            "upstream_ref": "upstream/main",
            "behind": 82,
            "changed_file_count": 72,
            "conflicts": ["src/skydive_agent/config.py"],
        },
    )
    summary = tmp_path / "step_summary.md"
    script = f'python3 "{_SCRIPT}" report --input "{envelope}" | tee -a "{summary}"'
    proc = subprocess.run([bash, "-c", script], capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr
    text = summary.read_text(encoding="utf-8")
    assert "上游合并存在冲突" in text
    assert "src/skydive_agent/config.py" in text


def test_conflict_step_uses_tee_and_keeps_failure_exit_code(tmp_path: Path) -> None:
    """冲突步骤用 tee 同时写 Summary 与日志，且仍以退出码 1 让作业失败。

    ``set -o pipefail`` 下管道退出码取自左端命令，因此 ``exit 1`` 的语义不变。
    """
    bash = _bash()
    envelope = _write_envelope(
        tmp_path / "check.json",
        {"target_branch": "main", "upstream_ref": "upstream/main", "behind": 1, "conflicts": ["x.py"]},
    )
    summary = tmp_path / "step_summary.md"
    script = (
        "set -euo pipefail\n"
        f'python3 "{_SCRIPT}" report --input "{envelope}" | tee -a "{summary}"\n'
        "exit 1"
    )
    proc = subprocess.run([bash, "-c", script], capture_output=True, text=True)
    assert proc.returncode == 1, proc.stderr
    assert "上游合并存在冲突" in summary.read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# workflow 语法护栏：所有 run 块必须能被 bash 解析
# ---------------------------------------------------------------------------


def _workflow_run_blocks(workflow_text: str) -> list:
    """从 workflow YAML 里抽出所有 ``run: |`` 块（按 YAML 块标量规则去掉公共缩进）。"""
    lines = workflow_text.splitlines()
    blocks: list = []
    index = 0
    while index < len(lines):
        if re.match(r"^\s*run:\s*\|\s*$", lines[index]):
            indent = len(lines[index]) - len(lines[index].lstrip())
            index += 1
            body: list = []
            while index < len(lines) and (
                not lines[index].strip()
                or (len(lines[index]) - len(lines[index].lstrip())) > indent
            ):
                body.append(lines[index])
                index += 1
            if body:
                base = min((len(line) - len(line.lstrip())) for line in body if line.strip())
                blocks.append("\n".join(line[base:] if line.strip() else line for line in body))
            continue
        index += 1
    return blocks


def test_workflow_run_blocks_are_valid_bash() -> None:
    """每个 run 块都要通过 ``bash -n``。

    回归护栏：冲突报告步骤曾用缩进的 heredoc 终止符，导致整段脚本解析失败，
    冲突信息从未写进 job summary，CI 只留下一句语法错误。
    """
    bash = _bash()
    workflow_path = (
        Path(__file__).resolve().parents[1] / ".github" / "workflows" / "upstream-sync.yml"
    )
    blocks = _workflow_run_blocks(workflow_path.read_text(encoding="utf-8"))
    assert blocks, "未从 workflow 中解析出任何 run 块"
    for number, script in enumerate(blocks, start=1):
        proc = subprocess.run([bash, "-n"], input=script, capture_output=True, text=True)
        assert proc.returncode == 0, f"第 {number} 个 run 块 bash 语法错误：{proc.stderr.strip()}"


def test_workflow_conflict_step_has_no_inline_heredoc() -> None:
    """冲突报告步骤不应再内嵌 heredoc——报告内容改由 report 子命令生成。"""
    workflow = (
        Path(__file__).resolve().parents[1] / ".github" / "workflows" / "upstream-sync.yml"
    ).read_text(encoding="utf-8")
    assert "upstream_sync.py report --input check.json" in workflow
    assert "<<'PY'" not in workflow
    assert "<<\"PY\"" not in workflow
