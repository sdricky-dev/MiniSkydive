"""Smoke tests for the PRD-20 `scripts/ops/` wrappers (preflight/backup/diagnostics)."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def _bash() -> str:
    if os.name != "posix":
        pytest.skip("ops bash wrappers are exercised on POSIX hosts")
    bash = shutil.which("bash")
    if bash is None:
        pytest.skip("bash is not available on this host")
    return bash


def _shim(tmp_path: Path) -> Path:
    shim = tmp_path / "skydive-agent"
    shim.write_text(f'#!/bin/sh\nexec "{sys.executable}" -m skydive_agent.cli "$@"\n', encoding="utf-8")
    shim.chmod(0o755)
    return shim


def test_ops_preflight_and_backup_dry_run(tmp_path: Path):
    shim = _shim(tmp_path)
    env = dict(os.environ)
    env["SKYDIVE_BIN"] = str(shim)
    env["PYTHON_BIN"] = sys.executable
    env["PYTHONPATH"] = str(ROOT / "src") + os.pathsep + env.get("PYTHONPATH", "")
    # run from an empty working directory: no config.toml → defaults; doctor only warns
    proc = subprocess.run(
        [_bash(), str(ROOT / "scripts/ops/ops-preflight.sh")],
        cwd=str(tmp_path),
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"
    assert "preflight passed" in proc.stderr

    backup_dir = tmp_path / "backups"
    env["BACKUP_DIR"] = str(backup_dir)
    proc2 = subprocess.run(
        [_bash(), str(ROOT / "scripts/ops/ops-backup.sh"), "--dry-run"],
        cwd=str(tmp_path),
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc2.returncode == 0, f"stdout={proc2.stdout}\nstderr={proc2.stderr}"
    assert "backup dry-run complete" in proc2.stderr
    assert not list(backup_dir.glob("miniskydive-*.tar.gz"))

    # diagnostics wrapper writes a zip and prints its path
    proc3 = subprocess.run(
        [_bash(), str(ROOT / "scripts/ops/ops-diagnostics.sh"), str(tmp_path / "diag.zip")],
        cwd=str(tmp_path),
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc3.returncode == 0, f"stdout={proc3.stdout}\nstderr={proc3.stderr}"
    assert (tmp_path / "diag.zip").is_file()


def test_ops_scripts_are_executable_and_valid_bash():
    scripts = sorted((ROOT / "scripts/ops").glob("*.sh"))
    assert len(scripts) >= 10
    bash = _bash()
    for script in scripts:
        if os.name == "posix":
            assert os.access(script, os.X_OK), script
        proc = subprocess.run([bash, "-n", str(script)], capture_output=True, text=True)
        assert proc.returncode == 0, f"{script}: {proc.stderr}"
