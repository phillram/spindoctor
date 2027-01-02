"""`audit` finds ROM files where RocketLauncher looks for them.

``audit_system`` used to look only in ``<roms_dir>/<System>`` with SpinDoctor's
own per-system extension guess, while RocketLauncher launches each game from
the wheel's ``Rom_Path`` (``|``-separated, relative entries resolved from the
RocketLauncher folder) with its ``Rom_Extension`` list.  Each test builds a
small HyperSpin + RocketLauncher tree in a temp dir.
"""
from __future__ import annotations

import csv
import importlib
import os

import pytest
from click.testing import CliRunner

from spindoctor import audit
from spindoctor.audit import audit_system, scan_roms
from spindoctor.cli import cli
from spindoctor.config import Config, save_config


pytestmark = pytest.mark.usefixtures("isolated_config")


def _write(path, text=""):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _touch(folder, *names):
    for name in names:
        _write(folder / name, "rom")


def _cabinet(tmp_path, wheels):
    """HyperSpin + RocketLauncher dirs; *wheels* maps wheel name -> DB game names.
    ROMs go under ``<tmp>/Games``, which is also ``roms_dir``."""
    hs = tmp_path / "HyperSpin"
    rl = tmp_path / "RocketLauncher"
    roms = tmp_path / "Games"
    (rl / "Settings").mkdir(parents=True)
    roms.mkdir()
    for wheel, games in wheels.items():
        xml = "".join(f'<game name="{g}"/>' for g in games)
        _write(hs / "Databases" / wheel / f"{wheel}.xml", f"<menu>{xml}</menu>")
    cfg = Config(roms_dir=str(roms), hyperspin_dir=str(hs), rocketlauncher_dir=str(rl))
    return cfg, rl, roms


def _emulators_ini(rl, system, rom_path, emulator="Emu", extra="", rom_ext=None):
    """Folder-layout ``Settings/<System>/Emulators.ini``; *rom_ext* goes in an
    ``[<emulator>]`` section, where RocketLauncher reads it."""
    if rom_ext is not None:
        extra += f"\n[{emulator}]\nRom_Extension={rom_ext}\n"
    return _write(
        rl / "Settings" / system / "Emulators.ini",
        f"[ROMS]\nDefault_Emulator={emulator}\nRom_Path={rom_path}\n{extra}",
    )


def _audit(cfg, system, **kwargs):
    return audit_system(system, cfg, check_media_flag=False, check_mame_controls=False, **kwargs)


def _names(entries):
    return sorted(e.rom_name for e in entries)


# ─── where the ROMs are ──────────────────────────────────────────────────────


def test_rom_path_pointing_at_a_roms_subfolder(tmp_path):
    """Dreamcast keeps every game in <System>\\roms; the old scan listed only
    <roms_dir>\\Sega Dreamcast and reported 0 ROMs."""
    games = ["Crazy Taxi (USA)", "Jet Grind Radio (USA)", "Shenmue (USA) (Disc 1)"]
    cfg, rl, roms = _cabinet(tmp_path, {"Sega Dreamcast": games})
    dc = roms / "Sega Dreamcast"
    _touch(dc / "roms", *(g + ".cdi" for g in games), "Homebrew Demo.cdi", "readme.txt")
    _touch(dc / "BIOS", "dc_boot.bin")
    _emulators_ini(rl, "Sega Dreamcast", dc / "roms", emulator="NullDC")
    _write(rl / "Settings" / "Global Emulators.ini", "[NullDC]\nRom_Extension=gdi|cdi|chd\n")

    result = _audit(cfg, "Sega Dreamcast")
    assert result.total_roms == 4
    assert result.roms_in_db == 3
    assert result.db_entries_no_rom == 0
    assert _names(result.roms_only) == ["Homebrew Demo"]
    taxi = next(e for e in result.entries if e.rom_name == "Crazy Taxi (USA)")
    assert taxi.rom_path == dc / "roms" / "Crazy Taxi (USA).cdi"
    # scan_roms() itself still means <roms_dir>/<System>, for its other callers.
    assert scan_roms("Sega Dreamcast", roms) == {}


def test_multi_path_rom_path_searches_every_folder(tmp_path):
    games = ["Ape Escape (USA)", "Final Fantasy VII (USA) (Disc 1)", "Point Blank (USA)"]
    cfg, rl, roms = _cabinet(tmp_path, {"Sony Playstation": games})
    psx = roms / "Sony Playstation"
    _touch(psx, "Ape Escape (USA).chd")
    _touch(psx / "MultiDisc", "Final Fantasy VII (USA) (Disc 1).chd")
    _touch(psx / "_Gun Games", "Point Blank (USA).chd")
    _emulators_ini(
        rl, "Sony Playstation", f"{psx}|{psx / 'MultiDisc'}|{psx / '_Gun Games'}",
        rom_ext="chd|cue",
    )

    result = _audit(cfg, "Sony Playstation")
    assert result.roms_in_db == 3
    assert result.db_entries_no_rom == 0
    assert result.roms_not_in_db == 0


def test_relative_rom_path_resolves_from_rocketlauncher_dir(tmp_path):
    """``..\\Games\\NES`` resolves from the RocketLauncher folder, and the folder
    isn't named after the wheel, so <roms_dir>\\<System> doesn't even exist."""
    games = ["Contra (USA)", "Metroid (USA)"]
    cfg, rl, roms = _cabinet(tmp_path, {"Nintendo Entertainment System": games})
    _touch(roms / "NES", "Contra (USA).nes", "Metroid (USA).zip")
    _emulators_ini(
        rl, "Nintendo Entertainment System", "..\\Games\\NES", rom_ext="nes|zip",
    )

    result = _audit(cfg, "Nintendo Entertainment System")
    assert result.roms_in_db == 2
    assert result.db_entries_no_rom == 0


def test_game_in_its_own_named_folder(tmp_path):
    """RocketLauncher also launches <path>\\<name>\\<name>.<ext>."""
    cfg, rl, roms = _cabinet(tmp_path, {"Apple II": ["Oregon Trail", "Karateka"]})
    a2 = roms / "Apple II"
    _touch(a2, "Karateka.dsk")
    _touch(a2 / "Oregon Trail", "Oregon Trail.dsk", "Oregon Trail (Side B).dsk")
    _touch(a2 / "Lode Runner", "LODE RUNNER.DSK")  # a game folder the DB doesn't list
    _touch(a2 / "Utilities", "copy2plus.dsk")      # no Utilities.dsk inside: not a game
    _emulators_ini(rl, "Apple II", a2, rom_ext="dsk|zip")

    result = _audit(cfg, "Apple II")
    assert result.roms_in_db == 2
    assert result.db_entries_no_rom == 0
    assert _names(result.roms_only) == ["Lode Runner"]
    trail = next(e for e in result.entries if e.rom_name == "Oregon Trail")
    assert trail.rom_path == a2 / "Oregon Trail" / "Oregon Trail.dsk"


def test_rom_extension_comes_from_rocketlauncher(tmp_path):
    """RocketLauncher's Rom_Extension decides what's a ROM, not SpinDoctor's
    per-system guess: a .pbp it launches counts, a stray .bin it won't doesn't."""
    games = ["Ape Escape (USA)", "Crash Bandicoot (USA)"]
    cfg, rl, roms = _cabinet(tmp_path, {"Sony Playstation": games})
    psx = roms / "Sony Playstation"
    _touch(psx, "Ape Escape (USA).pbp", "Crash Bandicoot (USA).cue",
           "Crash Bandicoot (USA).bin", "Stray Track (USA).bin")
    _emulators_ini(rl, "Sony Playstation", psx, emulator="ePSXe")
    _write(rl / "Settings" / "Global Emulators.ini", "[ePSXe]\nRom_Extension=pbp|cue\n")

    result = _audit(cfg, "Sony Playstation")
    assert result.roms_in_db == 2
    assert result.roms_only == []


def test_rom_match_extension_finds_any_file_in_the_game_folder(tmp_path):
    cfg, rl, roms = _cabinet(tmp_path, {"SNES CD": ["Secret of Mana (Proto)"]})
    snes_cd = roms / "SNES CD"
    _touch(snes_cd / "Secret of Mana (Proto)" / "tracks", "disc.cue")
    _emulators_ini(rl, "SNES CD", snes_cd, rom_ext="cue|chd")
    _write(rl / "Settings" / "SNES CD" / "RocketLauncher.ini",
           "[Settings]\nRom_Match_Extension=true\n")

    result = _audit(cfg, "SNES CD")
    assert result.roms_in_db == 1
    [entry] = result.matched
    assert entry.rom_path == snes_cd / "Secret of Mana (Proto)" / "tracks" / "disc.cue"


def test_games_ini_system_override(tmp_path):
    """A mixed wheel sends games elsewhere with Games.ini: System= uses that
    system's Rom_Path, Emulator= that emulator's Rom_Extension."""
    cfg, rl, roms = _cabinet(tmp_path, {
        "Driving Games": ["outrun", "daytona", "initd"],
        "Sega Model 2": ["daytona", "srallyc"],
    })
    mame = roms / "MAME"
    model2 = roms / "Sega Model 2"
    _touch(mame, "outrun.zip", "initd.dat")
    _touch(model2, "daytona.zip", "srallyc.zip")
    _emulators_ini(rl, "Driving Games", mame, emulator="MAME")
    _emulators_ini(rl, "Sega Model 2", model2, emulator="Model 2")
    _write(
        rl / "Settings" / "Global Emulators.ini",
        "[MAME]\nRom_Extension=zip|7z\n[Model 2]\nRom_Extension=zip\n"
        "[Demul]\nRom_Extension=dat|zip\n",
    )
    _write(
        rl / "Settings" / "Driving Games" / "Games.ini",
        "<!--Paste alternateemulator Output Below Here-->\n"
        "[daytona]\nEmulator=Model 2\nSystem=Sega Model 2\n"
        "[initd]\nEmulator=Demul\n",
    )

    result = _audit(cfg, "Driving Games")
    assert result.roms_in_db == 3
    assert result.db_entries_no_rom == 0
    # Sega Model 2's other games are that wheel's business, not this one's.
    assert _names(result.entries) == ["daytona", "initd", "outrun"]


@pytest.mark.parametrize("override", ["Emulator=Other", "System=Model 2"])
@pytest.mark.parametrize("override_rom_exists", [False, True])
def test_override_takes_precedence_over_a_default_folder_match(
    tmp_path, override, override_rom_exists,
):
    cfg, rl, roms = _cabinet(tmp_path, {"Driving Games": ["daytona"]})
    default = roms / "Arcade"
    other = roms / "Model 2"
    _touch(default, "daytona.zip")
    _emulators_ini(rl, "Driving Games", default, rom_ext="zip")
    _emulators_ini(rl, "Model 2", other, rom_ext="dat")
    _write(rl / "Settings" / "Global Emulators.ini", "[Other]\nRom_Extension=dat\n")
    _write(rl / "Settings" / "Driving Games" / "Games.ini", f"[daytona]\n{override}\n")
    target = default if override.startswith("Emulator=") else other
    if override_rom_exists:
        _touch(target, "daytona.dat")

    result = _audit(cfg, "Driving Games")
    [entry] = result.entries
    assert entry.rom_exists == override_rom_exists
    assert entry.rom_path == (target / "daytona.dat" if override_rom_exists else None)


@pytest.mark.parametrize("fallback_reason", ["no extensions", "blank Rom_Path"])
def test_fallback_still_finds_games_with_valid_overrides(tmp_path, fallback_reason):
    cfg, rl, roms = _cabinet(tmp_path, {"Driving Games": ["daytona"]})
    target = roms / "Arcade"
    _touch(target, "daytona.dat")
    if fallback_reason == "no extensions":
        _emulators_ini(rl, "Driving Games", target, rom_ext="")
        override = "Emulator=Other"
        _write(rl / "Settings" / "Global Emulators.ini", "[Other]\nRom_Extension=dat\n")
    else:
        _emulators_ini(rl, "Driving Games", "", rom_ext="zip")
        _emulators_ini(rl, "Model 2", target, rom_ext="dat")
        override = "System=Model 2"
    _write(rl / "Settings" / "Driving Games" / "Games.ini", f"[daytona]\n{override}\n")

    result = _audit(cfg, "Driving Games")
    [entry] = result.matched
    assert entry.rom_path == target / "daytona.dat"


def test_system_override_uses_that_systems_rom_match_extension(tmp_path):
    """With System=, RL reads the other system's RocketLauncher.ini too, so its
    Rom_Match_Extension decides, not the wheel's."""
    cfg, rl, roms = _cabinet(tmp_path, {"Driving Games": ["srally2"]})
    mame = roms / "MAME"
    model2 = roms / "Sega Model 2"
    _touch(model2 / "srally2" / "disk", "track1.zip")
    _emulators_ini(rl, "Driving Games", mame, emulator="MAME", rom_ext="zip")
    _emulators_ini(rl, "Sega Model 2", model2, emulator="Model 2", rom_ext="zip")
    _write(rl / "Settings" / "Driving Games" / "Games.ini", "[srally2]\nSystem=Sega Model 2\n")
    _write(rl / "Settings" / "Sega Model 2" / "RocketLauncher.ini",
           "[Settings]\nRom_Match_Extension=true\n")

    result = _audit(cfg, "Driving Games")
    assert result.roms_in_db == 1
    [entry] = result.matched
    assert entry.rom_path == model2 / "srally2" / "disk" / "track1.zip"


def test_name_with_trailing_space_is_looked_up_as_written(tmp_path):
    """load_database strips names, but RL launches the XML name as written:
    "Super Hack - Type V2 " is Super Hack - Type V2 .nes, not a ROM missing
    from the database plus a database game with no ROM."""
    cfg, rl, roms = _cabinet(tmp_path, {"NES Hacks": ["Super Hack - Type V2 ", "Plain Hack"]})
    hacks = roms / "Hacks"
    _touch(hacks, "Super Hack - Type V2 .nes", "Plain Hack.nes")
    _emulators_ini(rl, "NES Hacks", hacks, rom_ext="nes")

    result = _audit(cfg, "NES Hacks")
    assert result.roms_in_db == 2
    assert result.roms_only == []
    assert result.db_only == []
    hack = next(e for e in result.entries if e.rom_name == "Super Hack - Type V2")
    assert hack.rom_path == hacks / "Super Hack - Type V2 .nes"


@pytest.mark.parametrize("raw_rom_exists", [False, True])
def test_raw_xml_name_wins_when_a_stripped_name_rom_also_exists(tmp_path, raw_rom_exists):
    cfg, rl, roms = _cabinet(tmp_path, {"NES Hacks": ["Super Hack "]})
    hacks = roms / "Hacks"
    _touch(hacks, "Super Hack.nes")
    if raw_rom_exists:
        _touch(hacks, "Super Hack .nes")
    _emulators_ini(rl, "NES Hacks", hacks, rom_ext="nes")

    result = _audit(cfg, "NES Hacks")
    [entry] = result.entries
    assert entry.rom_exists == raw_rom_exists
    assert entry.rom_path == (hacks / "Super Hack .nes" if raw_rom_exists else None)
    assert result.roms_only == []


# ─── a folder several wheels share ───────────────────────────────────────────


def _shared_mame_cabinet(tmp_path):
    """Three wheels with Rom_Path pointing at one MAME folder."""
    cfg, rl, roms = _cabinet(tmp_path, {
        "MAME": ["1942", "sf2", "xmen"],
        "Fighting Games": ["sf2", "mk2"],
        "4-Player Games": ["xmen", "xmenxbox"],
    })
    mame = roms / "MAME"
    _touch(mame, "1942.zip", "sf2.zip", "xmen.zip", "pacman.zip", "galaga.zip", "xmenxbox.txt")
    for wheel in ("MAME", "Fighting Games", "4-Player Games"):
        _emulators_ini(rl, wheel, mame, emulator="MAME")
    _write(rl / "Settings" / "Global Emulators.ini", "[MAME]\nRom_Extension=zip|7z|txt\n")
    return cfg, mame


def test_shared_folder_only_supplies_the_wheels_own_games(tmp_path):
    cfg, mame = _shared_mame_cabinet(tmp_path)
    index = audit.RomPathIndex(cfg)

    fighting = _audit(cfg, "Fighting Games", rom_index=index)
    assert fighting.total_roms == 1
    assert fighting.roms_in_db == 1
    assert _names(fighting.db_only) == ["mk2"]
    # Not "ROMs not in DB: 5" for every other game in the MAME folder.
    assert fighting.roms_only == []
    assert fighting.fuzzy_matches == []
    assert list(fighting.shared_rom_folders) == [str(mame)]
    assert sorted(fighting.shared_rom_folders[str(mame)]) == ["4-Player Games", "MAME"]

    # An alternate name's empty .txt placeholder is its ROM (txt is in Rom_Extension).
    four = _audit(cfg, "4-Player Games", rom_index=index)
    assert four.roms_in_db == 2
    assert four.roms_only == []

    # The wheel the folder is named after still gets the full listing.
    full = _audit(cfg, "MAME", rom_index=index)
    assert full.shared_rom_folders == {}
    assert _names(full.roms_only) == ["galaga", "pacman", "xmenxbox"]


def test_one_index_lists_a_shared_folder_once(tmp_path, monkeypatch):
    cfg, mame = _shared_mame_cabinet(tmp_path)
    listed = []
    real_scandir = os.scandir

    def counting_scandir(path="."):
        listed.append(os.path.normcase(str(path)))
        return real_scandir(path)

    monkeypatch.setattr(os, "scandir", counting_scandir)
    index = audit.RomPathIndex(cfg)
    for wheel in ("MAME", "Fighting Games", "4-Player Games"):
        _audit(cfg, wheel, rom_index=index)
    assert listed.count(os.path.normcase(str(mame))) == 1


def test_shared_folder_paths_with_parent_components_are_equivalent(tmp_path):
    cfg, mame = _shared_mame_cabinet(tmp_path)
    rl = tmp_path / "RocketLauncher"
    _emulators_ini(rl, "Fighting Games", mame / ".." / "MAME", emulator="MAME")

    result = _audit(cfg, "Fighting Games")
    assert _names(result.matched) == ["sf2"]
    assert result.roms_only == []
    assert list(result.shared_rom_folders) == [str(mame)]


def test_audit_command_reports_the_shared_folder(tmp_path):
    """Console row and CSV: the shared folder's other ROMs aren't rows."""
    cfg, _mame = _shared_mame_cabinet(tmp_path)
    save_config(cfg)
    report = tmp_path / "audit.csv"

    result = CliRunner().invoke(
        cli, ["audit", "--system", "Fighting Games", "--no-media", "--report", str(report)],
    )
    assert result.exit_code == 0, result.output
    assert "Shared ROM folder" in result.output
    with open(report, newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    assert {r["rom_name"]: r["rom_exists"] for r in rows} == {"mk2": "False", "sf2": "True"}


@pytest.mark.parametrize("legacy_rom", [False, True])
@pytest.mark.parametrize("actual_rom", [False, True])
def test_detailed_audit_shows_the_rom_that_was_found(tmp_path, monkeypatch, legacy_rom, actual_rom):
    cfg, rl, roms = _cabinet(tmp_path, {"NES": ["Contra"]})
    actual = roms / "NES" / "roms"
    actual.mkdir(parents=True)
    if actual_rom:
        _touch(actual, "Contra.nes")
    if legacy_rom:
        _touch(roms / "NES", "Contra.zip")
    _emulators_ini(rl, "NES", actual, rom_ext="nes")
    save_config(cfg)
    reports = []
    cli_mod = importlib.import_module("spindoctor.cli")
    monkeypatch.setattr(cli_mod, "_print_game_detail", reports.append)

    result = CliRunner().invoke(cli, ["audit", "--system", "NES", "--no-media", "--detailed"])

    assert result.exit_code == 0, result.output
    [report] = reports
    if actual_rom:
        assert report.rom.path == actual / "Contra.nes"
        assert report.rom.exists
    else:
        assert report.rom is None


def test_update_db_preserves_shared_games_and_does_not_import_other_wheels(tmp_path):
    from spindoctor.database import load_database

    cfg, _mame = _shared_mame_cabinet(tmp_path)
    save_config(cfg)
    result = CliRunner().invoke(cli, [
        "update-db", "--system", "Fighting Games", "--add-missing", "--remove-orphans", "--apply",
    ])

    assert result.exit_code == 0, result.output
    assert set(load_database("Fighting Games", cfg.databases_dir).games()) == {"sf2"}


def test_stats_uses_rocketlauncher_shared_folder_results(tmp_path):
    from spindoctor.stats import collect_stats

    cfg, _mame = _shared_mame_cabinet(tmp_path)
    report = collect_stats(["Fighting Games", "4-Player Games"], cfg)
    fighting, four = report.per_system
    assert (fighting.total_roms, fighting.matched) == (1, 1)
    assert (four.total_roms, four.matched) == (2, 2)


# ─── unchanged without RocketLauncher settings ───────────────────────────────


def _dreamcast_split(tmp_path):
    """One game in <roms_dir>\\Sega Dreamcast, the other in its roms\\ folder."""
    games = ["Crazy Taxi (USA)", "Jet Grind Radio (USA)"]
    cfg, rl, roms = _cabinet(tmp_path, {"Sega Dreamcast": games})
    dc = roms / "Sega Dreamcast"
    _touch(dc, "Crazy Taxi (USA).cdi")
    _touch(dc / "roms", "Jet Grind Radio (USA).cdi")
    return cfg, rl, dc


def test_without_rocketlauncher_audit_scans_roms_dir(tmp_path):
    cfg, rl, dc = _dreamcast_split(tmp_path)
    _emulators_ini(rl, "Sega Dreamcast", dc / "roms")
    cfg.rocketlauncher_dir = ""

    result = _audit(cfg, "Sega Dreamcast")
    assert _names(result.matched) == ["Crazy Taxi (USA)"]
    assert _names(result.db_only) == ["Jet Grind Radio (USA)"]


@pytest.mark.parametrize("settings", ["no settings file", "blank Rom_Path"])
def test_system_without_a_rom_path_scans_roms_dir(tmp_path, settings):
    cfg, rl, dc = _dreamcast_split(tmp_path)
    if settings == "blank Rom_Path":
        _emulators_ini(rl, "Sega Dreamcast", "")

    result = _audit(cfg, "Sega Dreamcast")
    assert _names(result.matched) == ["Crazy Taxi (USA)"]
    assert _names(result.db_only) == ["Jet Grind Radio (USA)"]


def test_recursive_scan_pc_library_keeps_spindoctor_scan(tmp_path):
    """A PC library set up with recursive_scan is audited by its install
    folders, not by its PCLauncher placeholder-INI Rom_Path."""
    cfg, rl, roms = _cabinet(tmp_path, {"PC Games": ["Hades", "Celeste"]})
    _touch(roms / "PC Games" / "Hades", "Hades.exe")
    _touch(roms / "PC Games" / "Celeste", "Celeste.exe")
    pcl = rl / "Modules" / "PCLauncher" / "PC Games"
    _touch(pcl, "Hades.ini")
    _emulators_ini(rl, "PC Games", pcl, emulator="PCLauncher", rom_ext="ini")
    cfg.system_overrides = {"PC Games": {"rom_extensions": [".exe"], "recursive_scan": True}}
    save_config(cfg)

    result = _audit(cfg, "PC Games")
    assert result.roms_in_db == 2
    assert result.db_entries_no_rom == 0


def test_no_extension_to_try_keeps_spindoctor_scan(tmp_path):
    """When RocketLauncher has no extension to try (here the emulator sets no
    Rom_Extension, so RL stops before looking), the audit keeps scanning
    <roms_dir>\\<System> rather than reporting every game missing."""
    cfg, rl, roms = _cabinet(tmp_path, {"Nintendo Entertainment System": ["Contra (USA)"]})
    _touch(roms / "Nintendo Entertainment System", "Contra (USA).nes")
    _emulators_ini(rl, "Nintendo Entertainment System", roms / "NES (unused)", emulator="Nestopia")
    _write(rl / "Settings" / "Global Emulators.ini", "[Nestopia]\nEmu_Path=..\\Emulators\\nestopia.exe\n")

    result = _audit(cfg, "Nintendo Entertainment System")
    assert _names(result.matched) == ["Contra (USA)"]


def test_add_system_builds_the_database_from_rocketlaunchers_extensions(tmp_path):
    """The cabinet's NES ROMs are .rar files, which only RocketLauncher's
    Rom_Extension lists; add-system said "No ROMs found" while update-db
    and audit saw them."""
    system = "Nintendo Entertainment System"
    cfg, rl, roms = _cabinet(tmp_path, {system: ["Kept"]})
    folder = roms / system
    _touch(folder, "Kept.rar", "Contra (USA).rar", "Zelda (USA).nes")
    _emulators_ini(rl, system, folder, rom_ext="rar|nes")
    save_config(cfg)

    result = CliRunner().invoke(cli, [
        "add-system", system, "--no-menu", "--no-system-media", "--no-game-media",
    ])

    assert result.exit_code == 0, result.output
    assert "No ROMs found" not in result.output
    assert "would add stub: Contra (USA)" in result.output
    assert "would add stub: Zelda (USA)" in result.output
    assert "would add stub: Kept" not in result.output


def test_ledblinky_all_roms_counts_rocketlaunchers_extensions(tmp_path):
    from spindoctor.cli import _ledblinky_targets

    cfg, rl, roms = _cabinet(tmp_path, {"MAME": []})
    _touch(roms / "MAME", "sf2.rar", "mk2.zip")
    _emulators_ini(rl, "MAME", roms / "MAME", rom_ext="rar|zip")
    names, scope, _listxml, label, _empty = _ledblinky_targets(cfg, "MAME", all_roms=True)
    assert {"sf2", "mk2"} <= {n.lower() for n in names}
    assert scope is None
    assert label.startswith("2 ROM files")


def _update_db(cfg, *args):
    from spindoctor.database import load_database

    save_config(cfg)
    result = CliRunner().invoke(cli, ["update-db", *args])
    games = {p.name: sorted(load_database(p.name, cfg.databases_dir).games())
             for p in cfg.databases_dir.iterdir()}
    return result.exit_code, " ".join(result.output.split()), games


@pytest.mark.parametrize("apply", [[], ["--apply"]])
def test_remove_orphans_waits_for_a_rom_folder_that_is_not_there(tmp_path, apply):
    """With its drive unplugged, every game of the wheel looks deleted."""
    cfg, rl, roms = _cabinet(tmp_path, {"NES": ["Contra", "Zelda"], "SNES": ["Gone", "Mario"]})
    _touch(roms / "NES", "Contra.nes", "New.nes")   # one of the wheel's two folders
    _touch(roms / "SNES", "Mario.sfc")
    unplugged = tmp_path / "usb" / "NES"
    _emulators_ini(rl, "NES", f"{roms / 'NES'}|{unplugged}", rom_ext="nes")
    _emulators_ini(rl, "SNES", roms / "SNES", rom_ext="sfc")

    code, said, games = _update_db(cfg, "--all", "--remove-orphans", *apply)

    assert code == 1
    assert str(unplugged) in said and "kept in 1 system(s): NES" in said
    # The other wheel, and adding, go ahead.
    assert games == ({"NES": ["Contra", "New", "Zelda"], "SNES": ["Mario"]} if apply
                     else {"NES": ["Contra", "Zelda"], "SNES": ["Gone", "Mario"]})

    unplugged.mkdir(parents=True)
    code, _said, games = _update_db(cfg, "--all", "--remove-orphans", "--apply")
    assert code == 0
    assert games == {"NES": ["Contra", "New"], "SNES": ["Mario"]}


def test_remove_orphans_waits_for_the_folder_of_a_borrowed_system(tmp_path):
    cfg, rl, roms = _cabinet(tmp_path, {"Fighting": ["sf2", "gone"]})
    (roms / "Fighting").mkdir()
    _emulators_ini(rl, "Fighting", roms / "Fighting", rom_ext="zip")
    _emulators_ini(rl, "MAME", tmp_path / "usb" / "MAME", rom_ext="zip")
    _write(rl / "Settings" / "Fighting" / "Games.ini", "[sf2]\nSystem=MAME\n")
    code, _said, games = _update_db(cfg, "--system", "Fighting", "--remove-orphans", "--apply")
    assert (code, games) == (1, {"Fighting": ["gone", "sf2"]})


@pytest.mark.parametrize("missing", ["roms", "rocketlauncher"])
def test_remove_orphans_waits_without_rocketlauncher_settings(tmp_path, missing):
    cfg, rl, roms = _cabinet(tmp_path, {"NES": ["Contra"]})
    if missing == "rocketlauncher":   # its settings may say the games are somewhere else
        (roms / "NES").mkdir()
        cfg.rocketlauncher_dir = str(tmp_path / "usb" / "RocketLauncher")
    code, _said, games = _update_db(cfg, "--system", "NES", "--remove-orphans", "--apply")
    assert (code, games) == (1, {"NES": ["Contra"]})


# ─── update-db --remove-orphans and games PCLauncher starts ──────────────────


def _pc_wheel(tmp_path, games, settings, wheel="PC Tools", **wheels):
    """A PC wheel whose ``Rom_Path`` folder is there but holds no ROM files, as
    when every game is a section of ``PCLauncher/<wheel>.ini`` (*settings*)."""
    cfg, rl, roms = _cabinet(tmp_path, {wheel: games, **wheels})
    (roms / wheel).mkdir()
    _emulators_ini(rl, wheel, roms / wheel, emulator="PCLauncher")
    _write(rl / "Modules" / "PCLauncher" / f"{wheel}.ini", settings)
    return cfg, rl, roms


def test_remove_orphans_keeps_games_set_up_in_the_wheels_own_ini(tmp_path):
    program = _write(tmp_path / "Tools" / "power.exe")
    cfg, _rl, _roms = _pc_wheel(
        tmp_path, ["restart", "relative", "steam", "moved", "removed", "blank"],
        f"[Restart]\nApplication={program}\nParameters=restart\n"
        "[relative]\nApplication=..\\Tools\\power.exe\n"
        "[steam]\nSteamID=400\n"
        "[moved]\nApplication=..\\Tools\\old.exe\n"
        "[blank]\nApplication=\n")
    code, said, games = _update_db(cfg, "--all", "--remove-orphans")
    assert code == 0
    assert "kept 4 game(s)" in said
    assert "isn't there: moved." in said   # its entry stays, but it can't start
    assert len(games["PC Tools"]) == 6

    code, _said, games = _update_db(cfg, "--all", "--remove-orphans", "--apply")
    assert (code, games) == (0, {"PC Tools": ["moved", "relative", "restart", "steam"]})


def test_remove_orphans_follows_games_ini_to_pclauncher(tmp_path):
    """One game of a MAME wheel starts through a PC wheel's settings, another
    through PCLauncher itself; a game sent to another MAME build still needs its ROM."""
    cfg, rl, roms = _pc_wheel(
        tmp_path, ["borrowed"], "[borrowed]\nApplication=E:\\Games\\b.exe\n", wheel="Type X",
        CAVE=["borrowed", "direct", "build", "gone"])
    (roms / "MAME").mkdir()
    _emulators_ini(rl, "CAVE", roms / "MAME", emulator="MAME", rom_ext="zip")
    _write(rl / "Modules" / "PCLauncher" / "CAVE.ini",
           "[direct]\nSteamID=400\n[build]\nSteamID=400\n[gone]\nSteamID=400\n")
    _write(rl / "Modules" / "MAME" / "CAVE.ini", "[gone]\nApplication=E:\\Games\\g.exe\n")
    _write(rl / "Settings" / "CAVE" / "Games.ini",
           "[borrowed]\nSystem=Type X\n[direct]\nEmulator=PCLauncher\n[build]\nEmulator=MAME 2\n")
    code, _said, games = _update_db(cfg, "--all", "--remove-orphans", "--apply")
    assert (code, games) == (0, {"CAVE": ["borrowed", "direct"], "Type X": ["borrowed"]})


def test_remove_orphans_keeps_games_whose_settings_cant_be_read(tmp_path):
    """An INI another program has locked reads as an empty one."""
    cfg, rl, _roms = _pc_wheel(tmp_path, ["restart"], "")
    ini = rl / "Modules" / "PCLauncher" / "PC Tools.ini"
    ini.unlink()
    ini.mkdir()   # can't be opened, on any OS
    code, _said, games = _update_db(cfg, "--all", "--remove-orphans", "--apply")
    assert (code, games) == (0, {"PC Tools": ["restart"]})


def test_a_missing_rom_folder_is_no_error_when_pclauncher_starts_every_game(tmp_path):
    cfg, _rl, roms = _pc_wheel(tmp_path, ["one"], "[one]\nSteamID=400\n")
    (roms / "PC Tools").rmdir()
    code, _said, games = _update_db(cfg, "--all", "--remove-orphans", "--apply")
    assert (code, games) == (0, {"PC Tools": ["one"]})


@pytest.mark.parametrize("remove", [[], ["--remove-orphans", "--apply"]])
def test_a_named_game_pclauncher_starts_is_not_called_missing(tmp_path, remove):
    cfg, _rl, _roms = _pc_wheel(tmp_path, ["one", "two"], "[one]\nSteamID=400\n")
    code, said, games = _update_db(cfg, "--system", "PC Tools", "--game", "ONE", *remove)
    assert (code, games) == (0, {"PC Tools": ["one", "two"]})
    assert "one: already listed" in said and "missing" not in said
