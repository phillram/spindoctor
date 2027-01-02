"""Orphan-media detection: media files whose game is gone."""
from __future__ import annotations
from tests.helpers import write_bytes as _write_bytes

import json

import pytest
from click.testing import CliRunner

from spindoctor import config
from spindoctor.cli import cli
from spindoctor.config import Config, save_config
from spindoctor.orphan_media import find_orphan_media


def _layout(tmp_path, db_text=None, roms=()):
    """Build a minimal HyperSpin tree with one system."""
    hs = tmp_path / "hs"
    roms_dir = tmp_path / "roms"
    sys_dir = roms_dir / "nes"
    sys_dir.mkdir(parents=True)
    for r in roms:
        (sys_dir / r).touch()

    db_dir = hs / "Databases" / "nes"
    db_dir.mkdir(parents=True)
    (db_dir / "nes.xml").write_text(
        db_text or "<menu></menu>", encoding="utf-8"
    )

    media = hs / "Media" / "nes"
    (media / "Images" / "Wheel").mkdir(parents=True)
    (media / "Video").mkdir(parents=True)
    (media / "Themes").mkdir(parents=True)
    return roms_dir, hs


def _cfg(roms_dir, hs_dir):
    cfg = Config()
    cfg.roms_dir = str(roms_dir)
    cfg.hyperspin_dir = str(hs_dir)
    save_config(cfg)
    return cfg


def test_no_orphans_when_assets_match_games(isolated_config, tmp_path):
    db = "<menu><game name=\"Mario\"><description>Mario</description></game></menu>"
    roms_dir, hs = _layout(tmp_path, db_text=db, roms=["Mario.nes"])
    (hs / "Media" / "nes" / "Images" / "Wheel" / "Mario.png").touch()
    cfg = _cfg(roms_dir, hs)

    report = find_orphan_media("nes", cfg)
    assert report.orphans == []


def test_orphan_wheel_flagged(isolated_config, tmp_path):
    db = "<menu><game name=\"Mario\"><description>Mario</description></game></menu>"
    roms_dir, hs = _layout(tmp_path, db_text=db, roms=["Mario.nes"])
    (hs / "Media" / "nes" / "Images" / "Wheel" / "Zelda.png").touch()
    cfg = _cfg(roms_dir, hs)

    report = find_orphan_media("nes", cfg)
    assert len(report.orphans) == 1
    assert report.orphans[0].stem == "Zelda"
    assert report.orphans[0].media_type == "Wheel"


def test_theme_folder_orphan_flagged(isolated_config, tmp_path):
    db = "<menu><game name=\"Mario\"><description>Mario</description></game></menu>"
    roms_dir, hs = _layout(tmp_path, db_text=db, roms=["Mario.nes"])
    (hs / "Media" / "nes" / "Themes" / "OldGame").mkdir()
    cfg = _cfg(roms_dir, hs)

    report = find_orphan_media("nes", cfg)
    assert any(o.media_type == "Themes" and o.stem == "OldGame"
               for o in report.orphans)


def test_rom_only_game_is_not_orphan(isolated_config, tmp_path):
    """A wheel for a ROM that exists but isn't in the DB still counts."""
    roms_dir, hs = _layout(tmp_path, roms=["Tetris.nes"])
    (hs / "Media" / "nes" / "Images" / "Wheel" / "Tetris.png").touch()
    cfg = _cfg(roms_dir, hs)

    assert find_orphan_media("nes", cfg).orphans == []


def test_orphan_media_keeps_sanitized_names_and_system_assets(isolated_config, tmp_path):
    from spindoctor import orphan_media
    hs = tmp_path / "hs"
    _write_bytes(hs / "Databases" / "PC" / "PC.xml", b'<menu><game name="Game: Test"/></menu>')
    media = hs / "Media" / "PC"
    _write_bytes(media / "Images" / "Wheel" / "Game Test.png")
    _write_bytes(media / "Images" / "Artwork4" / "game test.png")
    _write_bytes(media / "Sound" / "Wheel Click.mp3")
    _write_bytes(media / "Themes" / "default.zip")
    stale = _write_bytes(media / "Themes" / "Removed.zip")
    report = orphan_media.find_orphan_media("PC", config.Config(hyperspin_dir=str(hs)))
    assert [o.path for o in report.orphans] == [stale]


def test_files_still_in_use_are_no_orphans(isolated_config, tmp_path):
    """Deleting can't be undone: hidden games, clones' parents, ROMs in RocketLauncher's
    folders and videos another wheel plays from here all keep their files."""
    hs, rl, elsewhere = tmp_path / "hs", tmp_path / "rl", tmp_path / "elsewhere"
    _write_bytes(hs / "Databases" / "MAME" / "MAME.xml",
                 b'<menu><game name="sfza"><cloneof>sfa</cloneof></game><!-- <game name="hidden"></game> --></menu>')
    _write_bytes(hs / "Databases" / "Fighting Games" / "Fighting Games.xml", b'<menu><game name="tekken"/></menu>')
    videos = hs / "Media" / "MAME" / "Video"
    for name in ("sfza", "sfa", "hidden", "tekken", "unlisted", "gone"):
        _write_bytes(videos / f"{name}.mp4")
    wheel = _write_bytes(hs / "Media" / "MAME" / "Images" / "Wheel" / "tekken.png")   # only videos are borrowed
    _write_bytes(hs / "Settings" / "Fighting Games.ini", f"[video defaults]\npath={videos}\n".encode())
    _write_bytes(elsewhere / "unlisted.zip")
    _write_bytes(rl / "Settings" / "MAME" / "Emulators.ini",
                 f"[ROMS]\nDefault_Emulator=MAME\nRom_Path={elsewhere}\n[MAME]\nRom_Extension=zip\n".encode())
    (tmp_path / "roms").mkdir()
    report = find_orphan_media("MAME", Config(roms_dir=str(tmp_path / "roms"), hyperspin_dir=str(hs),
                                              rocketlauncher_dir=str(rl)))
    assert {o.path for o in report.orphans} == {wheel, videos / "gone.mp4"}


def _run(*args, code=0):
    result = CliRunner().invoke(cli, ["find-orphan-media", *args])
    assert result.exit_code == code, result.output
    return " ".join(result.output.split())


@pytest.mark.parametrize("gone", ["database", "broken database", "ROM folder"])
def test_a_wheel_whose_games_arent_known_is_skipped(isolated_config, tmp_path, gone):
    """With its database or its ROM drive away, every media file of a wheel
    was an orphan, and --apply deleted them all."""
    db = '<menu><game name="Mario"/><game name="No ROM"/></menu>'
    roms_dir, hs = _layout(tmp_path, db_text=db, roms=["Mario.nes", "Unlisted.nes"])
    wheels = [_write_bytes(hs / "Media" / "nes" / "Images" / "Wheel" / f"{name}.png")
              for name in ("Mario", "No ROM", "Unlisted")]
    cfg = _cfg(roms_dir, hs)
    if gone == "ROM folder":
        (roms_dir / "nes").rename(tmp_path / "unplugged")
    elif gone == "database":
        (hs / "Databases" / "nes" / "nes.xml").unlink()
    else:
        (hs / "Databases" / "nes" / "nes.xml").write_text("<menu><game name=", encoding="utf-8")
    report = find_orphan_media("nes", cfg)
    assert report.orphans == [] and report.skipped
    out = _run("--system", "nes", "--apply", code=1)
    assert "Skipping nes: " in out and "Clean" not in out
    assert all(path.is_file() for path in wheels)


def test_videos_stay_when_a_wheel_that_plays_them_has_no_database(isolated_config, tmp_path):
    db = '<menu><game name="Mario"><description>Mario</description></game></menu>'
    roms_dir, hs = _layout(tmp_path, db_text=db, roms=["Mario.nes"])
    videos = hs / "Media" / "nes" / "Video"
    borrowed = _write_bytes(videos / "Tekken.mp4")
    stale = _write_bytes(hs / "Media" / "nes" / "Images" / "Wheel" / "Zelda.png")
    _write_bytes(hs / "Settings" / "Fighting.ini", f"[video defaults]\npath={videos}\n".encode())
    fighting = hs / "Databases" / "Fighting" / "Fighting.xml"
    _write_bytes(fighting, b'<menu><game name="Tekken"/></menu>')
    fighting.unlink()
    report = find_orphan_media("nes", _cfg(roms_dir, hs))
    assert [o.path for o in report.orphans] == [stale] and borrowed.is_file()
    assert "Fighting" in report.videos_skipped


def test_only_the_listed_orphans_are_deleted(isolated_config, tmp_path):
    """The app's list: what was unticked stays, and so does a file whose game is back."""
    db = '<menu><game name="Mario"><description>Mario</description></game></menu>'
    roms_dir, hs = _layout(tmp_path, db_text=db, roms=["Mario.nes"])
    wheels = hs / "Media" / "nes" / "Images" / "Wheel"
    used, ticked, unticked = (_write_bytes(wheels / f"{name}.png") for name in ("Mario", "Orbit", "Rally"))
    _cfg(roms_dir, hs)
    listed, = json.loads(CliRunner().invoke(cli, ["find-orphan-media", "--all", "--json"]).stdout)
    assert listed["system"] == "nes" and [f["path"] for f in listed["files"]] == [str(ticked), str(unticked)]

    picked = tmp_path / "picked.txt"
    picked.write_text(f"{ticked}\n{used}\n", encoding="utf-8")
    _run("--system", "nes", "--files-from", str(picked), "--yes")
    assert ticked.is_file()
    out = _run("--system", "nes", "--files-from", str(picked), "--yes", "--apply", code=1)
    assert not ticked.exists() and used.is_file() and unticked.is_file()
    assert "1 file(s) on the list stay" in out and "Mario.png" in out
