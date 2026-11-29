"""`update-db --game`: add (or remove) only the named ROMs.

Plain `update-db` adds an entry for every ROM file without one. On a
real cabinet that also brings back every file kept off a wheel on purpose:
a multi-disc game's Disc 2, a light-gun game listed on the gun wheel
instead. `--game` (repeatable) limits the sync to the files named.
"""
from __future__ import annotations

from pathlib import Path

from click import unstyle
from click.testing import CliRunner

from spindoctor.cli import cli
from spindoctor.config import save_config
from spindoctor.database import HyperspinDatabase
from tests.helpers import build_nes_library


def _library(tmp_path):
    cfg = build_nes_library(tmp_path)
    roms = Path(cfg.roms_dir) / "nes"
    for stem in ("Metroid (USA)", "Metroid (USA) (Disc 2)", "Kirby's Adventure (USA)"):
        (roms / f"{stem}.nes").write_text("rom", encoding="utf-8")
    xml = Path(cfg.hyperspin_dir) / "Databases" / "nes" / "nes.xml"
    return cfg, xml


def _names(xml):
    return set(HyperspinDatabase("nes", xml).games())


def _run(*args):
    return CliRunner().invoke(cli, ["update-db", "--system", "nes", *args])


def test_only_the_named_rom_is_added(tmp_path, config_home):
    _cfg, xml = _library(tmp_path)

    result = _run("--game", "Metroid (USA)", "--apply")

    assert result.exit_code == 0, result.output
    assert _names(xml) == {"mario", "zelda", "contra", "Metroid (USA)"}


def test_names_match_whatever_their_case_and_can_repeat(tmp_path, config_home):
    _cfg, xml = _library(tmp_path)

    result = _run("-g", "metroid (usa)", "-g", "KIRBY'S ADVENTURE (USA)", "--apply")

    assert result.exit_code == 0, result.output
    assert _names(xml) == {"mario", "zelda", "contra", "Metroid (USA)",
                           "Kirby's Adventure (USA)"}


def test_dry_run_lists_only_the_named_rom(tmp_path, config_home):
    _cfg, xml = _library(tmp_path)
    before = xml.read_bytes()

    result = _run("--game", "Metroid (USA)")

    assert result.exit_code == 0, result.output
    out = unstyle(result.output)
    assert "+ Metroid (USA) " in out
    assert "Disc 2" not in out and "Kirby" not in out
    assert xml.read_bytes() == before


def test_a_listed_game_is_reported_and_nothing_is_written(tmp_path, config_home):
    _cfg, xml = _library(tmp_path)
    before = xml.read_bytes()

    result = _run("--game", "zelda", "--apply")

    assert result.exit_code == 0, result.output
    assert "zelda: already listed" in unstyle(result.output)
    assert xml.read_bytes() == before


def test_a_name_with_no_rom_file_fails_after_adding_the_others(tmp_path, config_home):
    _cfg, xml = _library(tmp_path)

    result = _run("-g", "Metroid (USA)", "-g", "Metroid (USA).nes", "--apply")

    assert result.exit_code == 1
    out = unstyle(result.output)
    assert "Metroid (USA).nes: no ROM file by that name" in out
    assert "1 --game name(s) matched no ROM file" in out
    assert "Metroid (USA)" in _names(xml)


def test_game_needs_one_system(tmp_path, config_home):
    _library(tmp_path)

    for args in (["update-db", "--game", "zelda"],
                 ["update-db", "--all", "--game", "zelda"]):
        result = CliRunner().invoke(cli, args)
        assert result.exit_code == 1
        assert "--game requires --system" in unstyle(result.output)


def test_remove_orphans_with_game_removes_only_the_named_entry(tmp_path, config_home):
    cfg, xml = _library(tmp_path)
    roms = Path(cfg.roms_dir) / "nes"
    (roms / "zelda.nes").unlink()
    (roms / "contra.nes").unlink()

    result = _run("--game", "zelda", "--no-add-missing", "--remove-orphans", "--apply")

    assert result.exit_code == 0, result.output
    assert _names(xml) == {"mario", "contra"}


def test_an_orphan_named_without_remove_orphans_is_reported(tmp_path, config_home):
    cfg, xml = _library(tmp_path)
    (Path(cfg.roms_dir) / "nes" / "zelda.nes").unlink()

    result = _run("--game", "zelda")

    assert result.exit_code == 0, result.output
    assert "zelda: listed, but its ROM file is missing" in unstyle(result.output)


def test_without_game_every_missing_rom_is_still_added(tmp_path, config_home):
    _cfg, xml = _library(tmp_path)

    result = _run("--apply")

    assert result.exit_code == 0, result.output
    assert {"Metroid (USA)", "Metroid (USA) (Disc 2)",
            "Kirby's Adventure (USA)"} <= _names(xml)


def test_a_named_ignored_rom_is_reported_not_rejected(tmp_path, config_home):
    cfg, xml = _library(tmp_path)
    cfg.add_ignore("Metroid (USA)", "nes")
    save_config(cfg)
    before = xml.read_bytes()

    result = _run("--game", "metroid (usa)", "--apply")

    assert result.exit_code == 0, result.output
    assert "Metroid (USA): on the ignore list, left out" in unstyle(result.output)
    assert xml.read_bytes() == before
