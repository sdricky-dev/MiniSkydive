"""Tests for the `[routines]` config section (spec v0.1 §12, code change list row 13)."""
from __future__ import annotations

from pathlib import Path

from skydive_agent.config import AppConfig, RoutinesConfig, load_config


def test_routines_config_defaults_match_the_spec():
    cfg = RoutinesConfig()
    assert cfg.enabled is True
    assert cfg.dir == "routines"
    assert cfg.suppress_partial_during_replay is True
    assert cfg.max_wall_ms == 120000
    assert cfg.max_llm_fallbacks == 1
    assert cfg.allow_destructive_auto is False
    assert cfg.ocr_cache is True


def test_app_config_carries_a_routines_section():
    cfg = AppConfig()
    assert isinstance(cfg.routines, RoutinesConfig)


def test_load_config_applies_the_routines_section(tmp_path: Path):
    path = tmp_path / "config.toml"
    path.write_text(
        "\n".join(
            [
                "[routines]",
                "enabled = false",
                'dir = "custom-routines"',
                "suppress_partial_during_replay = false",
                "max_wall_ms = 45000",
                "max_llm_fallbacks = 2",
                "allow_destructive_auto = true",
                "ocr_cache = false",
            ]
        ),
        encoding="utf-8",
    )
    cfg = load_config(path)
    assert cfg.routines.enabled is False
    assert cfg.routines.dir == "custom-routines"
    assert cfg.routines.suppress_partial_during_replay is False
    assert cfg.routines.max_wall_ms == 45000
    assert cfg.routines.max_llm_fallbacks == 2
    assert cfg.routines.allow_destructive_auto is True
    assert cfg.routines.ocr_cache is False


def test_repo_config_toml_declares_the_routines_section():
    repo_cfg = Path(__file__).resolve().parents[1] / "config.toml"
    text = repo_cfg.read_text(encoding="utf-8")
    assert "[routines]" in text
    cfg = load_config(repo_cfg)
    assert cfg.routines.enabled is True
    assert cfg.routines.max_llm_fallbacks == 1
    assert cfg.routines.allow_destructive_auto is False
