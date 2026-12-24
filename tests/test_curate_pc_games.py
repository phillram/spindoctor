"""``curate`` leaves PC games alone: same-named programs belong to different games."""
from __future__ import annotations

import pytest

from spindoctor.config import Config, save_config
from spindoctor.curate import curate_system


@pytest.mark.parametrize("override, retired", [
    ({"recursive_scan": True, "rom_extensions": [".exe"]}, 0),
    ({"emulator": "PCLauncher", "recursive_scan": True, "rom_extensions": [".exe"]}, 0),
    ({}, 1),   # a console wheel is still curated
])
def test_programs_of_different_pc_games_are_no_versions(isolated_config, tmp_path, override, retired):
    roms = tmp_path / "roms" / "PC Games"
    for name in ("Doom/gzdoom.exe", "Heretic/gzdoom.exe", "Mario (USA).zip", "Mario (Japan).zip"):
        (roms / name).parent.mkdir(parents=True, exist_ok=True)
        (roms / name).write_text("x", encoding="utf-8")
    cfg = Config(roms_dir=str(tmp_path / "roms"), system_overrides={"PC Games": override} if override else {})
    save_config(cfg)
    assert sum(len(g.retire) for g in curate_system("PC Games", cfg)) == retired
