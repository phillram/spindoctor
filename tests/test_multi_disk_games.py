"""The disks, sides and tracks of one game are no versions or copies of each other.

``curate`` moves (or deletes) every version of a game but one, so taking "(Disk 2)"
for a second version of "(Disk 1)" left games that stop halfway.
"""
from __future__ import annotations

import pytest

from spindoctor.config import Config, save_config
from spindoctor.curate import curate_system
from spindoctor.dupes import find_duplicates_in_system
from spindoctor.romutils import piece_of_game


@pytest.fixture
def retired(isolated_config, tmp_path):
    """``retired(system, *names)``: what curate would retire among *names*."""
    def run(system, *names):
        folder = tmp_path / "roms" / system
        folder.mkdir(parents=True)
        for name in names:
            (folder / name).write_text("x", encoding="utf-8")
        cfg = Config(roms_dir=str(tmp_path / "roms"))
        save_config(cfg)
        run.dupes = [sorted(p.name for p in g.files) for g in find_duplicates_in_system(system, cfg)]
        return sorted(p.name for g in curate_system(system, cfg, ["USA", "Europe"]) for p in g.retire)
    return run


@pytest.mark.parametrize("names", [
    ("Panzer (USA) (Disc 1).chd", "Panzer (USA) (Disc 2).chd"),
    ("Epic (Europe) (Disk 1).chd", "Epic (Europe) (Disk 2).chd"),
    ("Sorry! (USA) (Side A).chd", "Sorry! (USA) (Side B).chd"),
    ("Lore (USA) (Disk 1 Side A).chd", "Lore (USA) (Disk 1 Side B).chd"),
    ("Baker (USA) (Disk 2) (Case Disk 1).chd", "Baker (USA) (Disk 2) (Case Disk 2).chd"),
    ("Banshee (Europe).cue", "Banshee (Europe) (Track 01).iso", "Banshee (Europe) (Track 02).bin"),
])
def test_no_piece_of_a_game_is_retired(retired, names):
    assert retired("Sega CD", *names) == []
    assert retired.dupes == []


def test_the_same_disc_of_another_region_is_a_version(retired):
    assert retired("Sega CD", "Panzer (USA) (Disc 1).chd", "Panzer (USA) (Disc 2 of 2).chd",
                   "Panzer (Europe) (Disc 1).chd", "Panzer (Europe) (Disc 2).chd") == [
        "Panzer (Europe) (Disc 1).chd", "Panzer (Europe) (Disc 2).chd"]
    assert len(retired.dupes) == 2


def test_tags_that_only_mention_a_disk_are_no_piece(retired):
    assert piece_of_game("Zelda (Japan) (Disk Writer)") == ""
    assert piece_of_game("Zelda (USA)") == ""
    assert retired("nes", "Zelda (USA).nes", "Zelda (Japan) (Disk Writer).nes") == [
        "Zelda (Japan) (Disk Writer).nes"]
