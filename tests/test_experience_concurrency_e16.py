"""E16: concurrent background extractor + CLI writes must never produce half-written JSON."""
from __future__ import annotations

import json
import subprocess
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

from skydive_agent.context.experience_store import (
    ExperienceCard,
    ExperienceScope,
    ExperienceStats,
    ExperienceStore,
)

EXTRACTOR_WORKER = r'''
import sys
from pathlib import Path
from skydive_agent.context.experience_store import ExperienceStore
from skydive_agent.agent.experience_extractor import ExperienceExtractor, RunSegment
from skydive_agent.types import ActionCommand, ActionResult

path = Path(sys.argv[1])
count = int(sys.argv[2])
for i in range(count):
    store = ExperienceStore.from_file(path)
    extractor = ExperienceExtractor(store)
    cmd = ActionCommand(verb="open_app", args={"text": f"App{i}"}, raw=f'open_app "App{i}"')
    segment = RunSegment(
        goal=f"打开应用{i}",
        actions=[ActionResult(command=cmd, ok=True)],
        task_completed=True,
        final_status="completed",
    )
    result = extractor.extract(segment)
    assert result.recorded, result
'''

CLI_WORKER = r'''
import sys
from pathlib import Path
from skydive_agent.config import ExperienceConfig
from skydive_agent.context.experience_maintenance import edit_experience

path = Path(sys.argv[1])
count = int(sys.argv[2])
for i in range(count):
    edit_experience(
        path,
        "exp_seed",
        {"confidence": 0.5 + (i % 5) * 0.05},
        config=ExperienceConfig(),
        actor="cli",
        lock_timeout_s=10.0,
    )
'''


def _seed_card() -> ExperienceCard:
    stamp = "2026-12-22 10:00:00"
    return ExperienceCard(
        id="exp_seed",
        kind="success_playbook",
        created_at=stamp,
        updated_at=stamp,
        goal_pattern="整理下载目录里的发票",
        aliases=["整理发票"],
        scope=ExperienceScope(apps=["Finder"]),
        playbook=["先列出清单再逐条确认"],
        failure_lesson="",
        do_not=[],
        stats=ExperienceStats(seen=2, success_after_hint=0, contradictions=0, last_used=stamp, last_seen=stamp, confidence=0.6),
        status="active",
        source="human",
    )


def test_e16_concurrent_extractor_and_cli_writes_keep_valid_json(tmp_path: Path):
    path = tmp_path / "runs" / "desktop" / "experiences" / "experiences.json"
    ExperienceStore([_seed_card()], path=path).save()

    read_errors: list[str] = []
    stop_reading = threading.Event()

    def reader() -> None:
        while not stop_reading.is_set():
            try:
                raw = path.read_text(encoding="utf-8")
                if raw.strip():
                    data = json.loads(raw)
                    items = data.get("items") if isinstance(data, dict) else data
                    if not isinstance(items, list) or not items:
                        read_errors.append("parsed snapshot had no items")
            except (FileNotFoundError, PermissionError):
                # transient on Windows while os.replace swaps the file; not a half-written JSON
                pass
            except Exception as exc:  # half-written JSON would show up here
                read_errors.append(f"{type(exc).__name__}: {exc}")
            time.sleep(0.002)

    reader_thread = threading.Thread(target=reader, daemon=True)
    reader_thread.start()
    import os

    env = dict(os.environ)
    env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1] / "src") + os.pathsep + env.get("PYTHONPATH", "")
    try:
        proc_extract = subprocess.Popen([sys.executable, "-c", EXTRACTOR_WORKER, str(path), "12"], cwd=str(Path(__file__).resolve().parents[1]), env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        proc_cli = subprocess.Popen([sys.executable, "-c", CLI_WORKER, str(path), "12"], cwd=str(Path(__file__).resolve().parents[1]), env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        out_e, err_e = proc_extract.communicate(timeout=60)
        out_c, err_c = proc_cli.communicate(timeout=60)
        assert proc_extract.returncode == 0, f"extractor failed: {out_e}\n{err_e}"
        assert proc_cli.returncode == 0, f"cli worker failed: {out_c}\n{err_c}"
    finally:
        stop_reading.set()
        reader_thread.join(timeout=2.0)

    assert read_errors == []
    final = json.loads(path.read_text(encoding="utf-8"))
    items = final.get("items") if isinstance(final, dict) else final
    ids = {item["id"] for item in items}
    assert "exp_seed" in ids
    assert len(items) == 13, f"expected 1 seed + 12 extracted cards, got {len(items)}"
    seed = next(item for item in items if item["id"] == "exp_seed")
    assert seed["stats"]["confidence"] >= 0.5
    audit = path.with_name("experience_events.jsonl")
    if audit.is_file():
        for line in audit.read_text(encoding="utf-8").splitlines():
            if line.strip():
                json.loads(line)
    # .bak snapshot is also valid JSON
    bak = path.with_name(path.name + ".bak")
    if bak.is_file():
        json.loads(bak.read_text(encoding="utf-8"))
