"""Games such as "M.U.L.E.": HyperSpin and RocketLauncher keep the dot (``M.U.L.E..png``).

Dropping it called working media missing, saved new media and PCLauncher INIs under
names nothing looks for, and listed the working files as orphans to delete.
"""
from __future__ import annotations

import pytest

from spindoctor._utils import win_safe_folder, win_safe_stem
from spindoctor.audit import MediaIndex, check_media
from spindoctor.config import Config
from spindoctor.edit import apply_rename, plan_rename
from spindoctor.favorites import _generate_pclauncher_ini
from spindoctor.fileinfo import find_media_file
from spindoctor.media import MediaDownloader
from spindoctor.medialink import plan_mirror, prune_mirrored_media
from spindoctor.orphan_media import find_orphan_media
from spindoctor.preview import _resolve_paths

GAME = "M.U.L.E."


@pytest.mark.parametrize("name, stem", [
    (GAME, GAME), ("What: Bros.", "What Bros."), ("Sample", "Sample"), (" Sample ", "Sample"),
    ("CON", "CON_"), ("CON.", "CON_"), ("..", ""), ("?", ""),
])
def test_the_stem_keeps_a_dot_at_the_end(name, stem):
    assert win_safe_stem(name) == stem
    assert win_safe_folder(name) == stem.rstrip(".")


@pytest.fixture
def library(tmp_path):
    config = Config(roms_dir=str(tmp_path / "roms"), hyperspin_dir=str(tmp_path / "hs"))
    database = config.databases_dir / "Atari" / "Atari.xml"
    database.parent.mkdir(parents=True)
    database.write_text(f'<menu><game name="{GAME}"><description>{GAME}</description></game></menu>', encoding="utf-8")
    (tmp_path / "roms" / "Atari").mkdir(parents=True)
    (tmp_path / "roms" / "Atari" / f"{GAME}.zip").touch()
    media = config.media_dir / "Atari"
    for folder, extension in (("Images/Wheel", ".png"), ("Video", ".mp4")):
        (media / folder).mkdir(parents=True)
        (media / folder / f"{GAME}{extension}").write_bytes(b"media")
    (media / "Themes" / "M.U.L.E").mkdir(parents=True)   # Windows drops a folder's last dot
    return config


def test_working_media_are_found_and_no_orphans(library):
    assert find_orphan_media("Atari", library).orphans == []
    for status in (MediaIndex("Atari", library.media_dir).check(GAME), check_media(GAME, "Atari", library.media_dir)):
        assert status.wheel and status.video and status.theme
    assert find_media_file(GAME, "Atari", "wheel", library.media_dir).exists
    shown = _resolve_paths(library.media_dir / "Atari", GAME)
    assert shown["wheel"].name == "M.U.L.E..png" and shown["theme"].name == "M.U.L.E"


def test_new_media_get_the_name_hyperspin_looks_for(library):
    assert MediaDownloader(library).media_path("Atari", GAME, "wheel").name == "M.U.L.E..png"


def test_a_favorite_gets_the_ini_rocketlauncher_opens(tmp_path):
    ini = _generate_pclauncher_ini(tmp_path, "Favorites", GAME, "Atari", GAME)
    assert ini.name == "M.U.L.E..ini"


def test_favorites_get_the_media(library):
    plan = plan_mirror(library.media_dir, "Atari", "Favorites", GAME)
    assert {"M.U.L.E..png", "M.U.L.E..mp4"} <= {a.dest.name for a in plan.actions}
    prune_mirrored_media(library.media_dir / "Atari", {GAME})
    assert (library.media_dir / "Atari" / "Images" / "Wheel" / "M.U.L.E..png").exists()
    assert (library.media_dir / "Atari" / "Themes" / "M.U.L.E").exists()


@pytest.mark.parametrize("new", ["Sample", "Super Sample Bros."])
def test_rename_takes_the_media_along(isolated_config, library, new):
    apply_rename(plan_rename(library, "Atari", GAME, new), library)
    assert (library.media_dir / "Atari" / "Images" / "Wheel" / f"{new}.png").exists()
    assert find_orphan_media("Atari", library).orphans == []
