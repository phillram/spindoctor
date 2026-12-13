"""Tests for the `doctor` Games unpacked at start check (``health.check_unpack_at_start``).

With ``7z_Enabled=true`` RocketLauncher tries the 7z_Extensions (zip, 7z, rar…)
in front of a wheel's Rom_Extension, and a module that calls ``7z()`` has it
unpack the archive into ``7z_Extract_Path`` before the emulator starts.  When
the module also calls ``7zCleanUp()``, the unpacked game is deleted again
(``7z_Delete_Temp=true``, or all but the newest ``7z_Games_to_Keep``), so a
disc game waits for the unpack at every start.  Each test builds a small
HyperSpin + RocketLauncher cabinet in a temp dir, laid out like a real one,
with zips of zeros standing in for the games; the size lines are scaled down.
"""
from __future__ import annotations

import os
import zipfile
from pathlib import Path, PureWindowsPath

import pytest

from spindoctor import health
from spindoctor.config import Config

OK = health.Status.OK
WARN = health.Status.WARN
INFO = health.Status.INFO

PS2 = "Sony PlayStation 2"
NOTHING = "no big game on the Main Menu's wheels is unpacked at every start"

# The lines of a stock RocketLauncher module that matter here.
CLEANUP_MODULE = """MEmu := "PCSX2"
StartModule()
7z(romPath, romName, romExtension, sevenZExtractPath)
Run(executable . " " . romPath . "\\" . romName . romExtension, emuPath)
WinWaitClose("ahk_class wxWindowNR")
7zCleanUp()
ExitModule()
"""
NO_7Z_MODULE = 'MEmu := "PCSX2"\nStartModule()\nRun(executable . " " . romName, emuPath)\nExitModule()\n'
NO_CLEANUP_MODULE = CLEANUP_MODULE.replace("7zCleanUp()\n", "")
COMMENTED_MODULE = CLEANUP_MODULE.replace(
    "7z(romPath,", "; 7z(romPath,", 1) + "/*\n7z(romPath, romName, romExtension, sevenZExtractPath)\n*/\n"
# Like DOSBox: the module keeps every unpacked game itself.
OWN_KEEP_MODULE = 'sevenZGamesToKeep := ""\n' + CLEANUP_MODULE
# Like Cxbx-Reloaded and Azahar: the clean-up hangs on a module setting.
CONDITIONAL_MODULE = CLEANUP_MODULE.replace(
    "7zCleanUp()\n", 'If (keepUnpacked != "true")\n\t7zCleanUp()\n')


@pytest.fixture(autouse=True)
def _small_sizes(monkeypatch):
    """Games of 1,000 bytes are listed and 5,000 make a WARN; every archive is opened."""
    monkeypatch.setattr(health, "_UNPACK_LIST_BYTES", 1000)
    monkeypatch.setattr(health, "_UNPACK_WARN_BYTES", 5000)
    monkeypatch.setattr(health, "_UNPACK_PEEK_BYTES", 0)


def _write(path, text=""):
    path.parent.mkdir(parents=True, exist_ok=True)
    # RocketLauncher's INIs are CRLF files.
    path.write_bytes(text.replace("\n", "\r\n").encode("cp1252"))
    return path


def _zip(path, files):
    """A zip at *path* holding *files* (``{name: bytes}``) of zeros."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, size in files.items():
            zf.writestr(name, b"\0" * size)
    return path


def _module_file(rl, emulator, module):
    """Where RocketLauncher looks for *module* (``Module=``, relative to ``Modules\\<emulator>``)."""
    return Path(os.path.normpath(rl / "Modules" / emulator / Path(*PureWindowsPath(module).parts)))


def _cabinet(tmp_path, games=("Big Game",), *, system=PS2, emulator="PCSX2", module_text=CLEANUP_MODULE,
             rom_ext="zip|iso", seven_z="true", delete_temp="true", keep="1", wheel_7z="", hidden=False,
             games_ini="", other_emulators=()):
    """A cabinet with one *system* wheel listing *games*, started with *emulator*.

    *seven_z*, *delete_temp* and ``7z_Extract_Path=..\\cache`` are in Global
    RocketLauncher.ini (the wheel's own file says ``use_global``, plus any
    *wheel_7z* lines), *keep* is ``7z_Games_to_Keep`` in Settings\\RocketLauncher.ini.
    *other_emulators* adds ``(name, module text)`` emulators to Global Emulators.ini.
    The games' archives go in ``Games\\<system>``: see :func:`_roms`."""
    hs = tmp_path / "Arcade"
    rl = hs / "RocketLauncher"
    enabled = ' enabled="False"' if hidden else ""
    _write(hs / "Databases" / "Main Menu" / "Main Menu.xml", f'<menu><game name="{system}"{enabled}/></menu>')
    xml = "".join(f'<game name="{g}"><description>{g}</description></game>' for g in games)
    _write(hs / "Databases" / system / f"{system}.xml", f"<menu>{xml}</menu>")
    _write(rl / "Settings" / system / "Emulators.ini",
           f"[ROMS]\nRom_Path=..\\Games\\{system}\nDefault_Emulator={emulator}\n")
    own = {"7z_Enabled": "use_global", "7z_Extract_Path": "use_global", "7z_Delete_Temp": "use_global"}
    own.update(line.split("=", 1) for line in wheel_7z.splitlines())
    _write(rl / "Settings" / system / "RocketLauncher.ini",
           "[Settings]\nSkipchecks=false\n\n[7z]\n" + "".join(f"{k}={v}\n" for k, v in own.items()))
    _write(rl / "Settings" / "Global RocketLauncher.ini",
           f"[Settings]\nSkipchecks=false\n\n[7z]\n7z_Enabled={seven_z}\n7z_Extract_Path=..\\cache\n"
           f"7z_Attach_System_Name=false\n7z_Delete_Temp={delete_temp}\n")
    _write(rl / "Settings" / "RocketLauncher.ini",
           f"[Settings]\nModules_Path=.\\Modules\n\n[7z]\n7z_Games_to_Keep={keep}\n7z_Delete_per_System=false\n")
    emus = ""
    for name, text in ((emulator, module_text), *other_emulators):
        emus += f"[{name}]\nEmu_Path=..\\Emulators\\{name}\\{name}.exe\nRom_Extension={rom_ext}\nModule={name}.ahk\n\n"
        if text is not None:
            _write(_module_file(rl, name, f"{name}.ahk"), text)
    _write(rl / "Settings" / "Global Emulators.ini", emus)
    if games_ini:
        _write(rl / "Settings" / system / "Games.ini", games_ini)
    (hs / "Games" / system).mkdir(parents=True, exist_ok=True)
    return Config(hyperspin_dir=str(hs), rocketlauncher_dir=str(rl), roms_dir=str(hs / "Games"))


def _roms(cfg, system=PS2):
    return Path(cfg.hyperspin_dir) / "Games" / system


def _cache(cfg):
    return Path(cfg.hyperspin_dir) / "cache"


def _settings(cfg):
    return Path(cfg.rocketlauncher_dir) / "Settings"


def _iso(cfg, game="Big Game", size=6000, system=PS2):
    """*game*'s zip holding one .iso of *size* bytes."""
    return _zip(_roms(cfg, system) / f"{game}.zip", {f"{game}.iso": size})


def _cd(cfg, game="Big Game", size=6000, system=PS2):
    """*game*'s zip holding a .cue and its track."""
    return _zip(_roms(cfg, system) / f"{game}.zip", {f"{game}.cue": 100, f"{game} (Track 1).bin": size})


def _run(cfg):
    return health.check_unpack_at_start(cfg)


def _only(result):
    """The one emulator finding under the one wheel."""
    (node,) = result.children
    (child,) = node.children
    return child


# ─── what's listed ───────────────────────────────────────────────────────────


def test_big_cd_game_unpacked_every_start_is_a_warn(tmp_path):
    cfg = _cabinet(tmp_path)
    _cd(cfg)
    result = _run(cfg)
    assert result.name == "Games unpacked at start"
    assert result.status == WARN
    assert result.detail == f"1 wheel waits for RocketLauncher to unpack big games at every start ({PS2})"
    (node,) = result.children
    assert node.name == PS2 and node.status == WARN
    assert node.detail == "1 big game unpacked at every start"
    child = _only(result)
    assert child.name == "PCSX2" and child.status == WARN
    assert child.detail.startswith(
        f"1 game is unpacked into {_cache(cfg)} at every start, about 1 s "
        "(7z_Games_to_Keep=1 keeps only the newest unpacked game): Big Game (")
    emus = _settings(cfg) / "Global Emulators.ini"
    assert child.fix == (
        "Make a .chd of the CD game (chdman createcd -i <its .cue> -o <game>.chd), named as the archive is "
        "(PCSX2 1.7 and later read .chd, and every version reads .iso). "
        f"Add chd to Rom_Extension in [PCSX2] in {emus}. "
        "Then move the archive out of Rom_Path: RocketLauncher tries .zip first, so an archive keeps winning "
        "while it's there")


def test_small_games_are_not_listed(tmp_path):
    cfg = _cabinet(tmp_path)
    _cd(cfg, size=500)
    result = _run(cfg)
    assert result.status == OK
    assert result.detail == NOTHING
    assert result.children == []


def test_a_game_under_the_warn_line_is_info(tmp_path):
    cfg = _cabinet(tmp_path)
    _iso(cfg, size=2000)
    result = _run(cfg)
    assert result.status == INFO
    assert _only(result).status == INFO


def test_several_games_biggest_first(tmp_path):
    cfg = _cabinet(tmp_path, games=("Alpha", "Bravo", "Charlie"))
    _iso(cfg, "Alpha", 2000)
    _iso(cfg, "Bravo", 9000)
    _iso(cfg, "Charlie", 500)  # too small to list
    result = _run(cfg)
    child = _only(result)
    assert child.detail.index("Bravo") < child.detail.index("Alpha")
    assert "Charlie" not in child.detail
    assert child.detail.startswith("2 games are unpacked into ")
    assert result.children[0].detail == "2 big games unpacked at every start"
    assert child.fix.startswith("Unpack the .iso of the 2 games beside each archive, named as the archive is")
    assert "Then move each archive out of Rom_Path" in child.fix


def test_waits_are_from_the_unpacked_size():
    game = health._UnpackGame("x", "x", Path("x.zip"), 2_684_354_560, True, "image", "iso", "")
    assert health._unpack_wait(game) == 45
    assert health._human_size(2_684_354_560) == "2.5 GB"
    assert health._human_size(300 * 1024 ** 2) == "300 MB"


# ─── when RocketLauncher keeps the unpacked game ─────────────────────────────


def test_7z_off_is_ok(tmp_path):
    cfg = _cabinet(tmp_path, seven_z="false")
    _cd(cfg)
    assert _run(cfg).detail == NOTHING


def test_7z_off_for_the_wheel_is_ok(tmp_path):
    cfg = _cabinet(tmp_path, wheel_7z="7z_Enabled=false")
    _cd(cfg)
    assert _run(cfg).status == OK


def test_module_that_never_calls_7z_is_ok(tmp_path):
    # The archive goes to the emulator as it is.
    cfg = _cabinet(tmp_path, module_text=NO_7Z_MODULE)
    _cd(cfg)
    assert _run(cfg).status == OK


def test_commented_out_7z_call_is_ignored(tmp_path):
    cfg = _cabinet(tmp_path, module_text=COMMENTED_MODULE)
    _cd(cfg)
    assert _run(cfg).status == OK


def test_module_without_cleanup_keeps_them(tmp_path):
    cfg = _cabinet(tmp_path, module_text=NO_CLEANUP_MODULE)
    _cd(cfg)
    assert _run(cfg).status == OK


def test_no_keep_count_and_delete_temp_false_is_ok(tmp_path):
    cfg = _cabinet(tmp_path, keep="", delete_temp="false")
    _cd(cfg)
    assert _run(cfg).status == OK


def test_delete_temp_true_is_the_reason_without_a_keep_count(tmp_path):
    cfg = _cabinet(tmp_path, keep="")
    _cd(cfg)
    assert "(7z_Delete_Temp=true deletes each one when the game closes)" in _only(_run(cfg)).detail


@pytest.mark.parametrize("keep, why", [
    ("0", "7z_Games_to_Keep=0 deletes every unpacked game"),
    ("3", "7z_Games_to_Keep=3 keeps only the 3 newest unpacked games"),
])
def test_keep_count_is_the_reason(tmp_path, keep, why):
    cfg = _cabinet(tmp_path, keep=keep, delete_temp="false")
    _cd(cfg)
    assert f"({why})" in _only(_run(cfg)).detail


def test_module_keep_count_wins(tmp_path):
    # Like DOSBox's module: sevenZGamesToKeep := "" keeps every unpacked game.
    cfg = _cabinet(tmp_path, module_text=OWN_KEEP_MODULE, delete_temp="false")
    _cd(cfg)
    assert _run(cfg).status == OK
    cfg = _cabinet(tmp_path / "b", module_text='sevenZGamesToKeep := 0\n' + CLEANUP_MODULE, keep="")
    _cd(cfg)
    assert "(the module's sevenZGamesToKeep=0 deletes every unpacked game)" in _only(_run(cfg)).detail


def test_games_already_unpacked_are_not_listed(tmp_path):
    cfg = _cabinet(tmp_path, games=("Alpha", "Bravo"), module_text=CONDITIONAL_MODULE)
    _iso(cfg, "Alpha")
    _iso(cfg, "Bravo")
    (_cache(cfg) / "Alpha").mkdir(parents=True)
    child = _only(_run(cfg))
    assert child.detail.startswith("1 game is unpacked into ")
    assert "Bravo" in child.detail and "Alpha" not in child.detail


def test_more_kept_than_the_cleanup_keeps_means_the_module_skips_it(tmp_path):
    # Like Cxbx-Reloaded with KeepUnpacked=true: 7zCleanUp() is never reached.
    cfg = _cabinet(tmp_path, games=("Alpha", "Bravo", "Charlie"), module_text=CONDITIONAL_MODULE)
    for game in ("Alpha", "Bravo", "Charlie"):
        _iso(cfg, game)
    (_cache(cfg) / "Alpha").mkdir(parents=True)
    (_cache(cfg) / "Bravo").mkdir(parents=True)
    assert _run(cfg).status == OK


def test_extract_folder_with_the_system_name(tmp_path):
    cfg = _cabinet(tmp_path, games=("Alpha", "Bravo", "Charlie"), wheel_7z="7z_Attach_System_Name=true")
    for game in ("Alpha", "Bravo", "Charlie"):
        _iso(cfg, game)
    (_cache(cfg) / PS2 / "Alpha").mkdir(parents=True)
    child = _only(_run(cfg))
    assert f"unpacked into {_cache(cfg) / PS2} at every start" in child.detail
    assert "Alpha" not in child.detail


# ─── the fix, by what's inside and what the emulator reads ──────────────────


def test_iso_image_is_unpacked_beside_the_archive(tmp_path):
    cfg = _cabinet(tmp_path)
    _zip(_roms(cfg) / "Big Game.zip", {"Big Game.iso": 6000, "readme.txt": 10})
    fix = _only(_run(cfg)).fix
    assert fix.startswith("Unpack the .iso of the game beside its archive, named as the archive is (PCSX2")
    assert "Add" not in fix  # iso is in Rom_Extension already
    assert "Then move the archive out of Rom_Path: RocketLauncher tries .zip first" in fix


def test_missing_extension_is_named(tmp_path):
    cfg = _cabinet(tmp_path, rom_ext="zip")
    _iso(cfg)
    assert f"Add iso to Rom_Extension in [PCSX2] in {_settings(cfg) / 'Global Emulators.ini'}" in _only(_run(cfg)).fix


def test_no_move_when_the_new_file_comes_first(tmp_path):
    # Rom_Extension lists zip itself, after iso and chd, so RL keeps that order.
    cfg = _cabinet(tmp_path, rom_ext="chd|iso|zip")
    _cd(cfg)
    fix = _only(_run(cfg)).fix
    assert "Add" not in fix and "Then move" not in fix


def test_unpacked_copy_beside_the_archive_is_never_reached(tmp_path):
    cfg = _cabinet(tmp_path)
    _iso(cfg)
    _write(_roms(cfg) / "Big Game.iso", "ISO")
    child = _only(_run(cfg))
    assert ("; 1 already has an unpacked copy (.iso) beside the archive, which RocketLauncher never reaches: "
            "Big Game") in child.detail
    assert "Then move the archive out of Rom_Path" in child.fix


def test_emulator_that_cant_read_chd_gets_the_cue_and_tracks(tmp_path):
    cfg = _cabinet(tmp_path, system="Sega Saturn", emulator="SSF", rom_ext="zip|cue")
    _cd(cfg, system="Sega Saturn")
    child = _only(_run(cfg))
    assert child.name == "SSF"
    assert child.fix.startswith(
        "Unpack the CD game's .cue and track files beside its archive, named as the archive is "
        "(SSF mounts discs through a virtual drive and can't read .chd). Then move the archive out of Rom_Path")
    assert "chdman" not in child.fix and "Add" not in child.fix


def test_retroarch_depends_on_the_core(tmp_path):
    cfg = _cabinet(tmp_path, system="Sega CD", emulator="RetroArch", rom_ext="zip|cue")
    _cd(cfg, system="Sega CD")
    fix = _only(_run(cfg)).fix
    assert fix.startswith(
        "Make a .chd of the CD game (chdman createcd -i <its .cue> -o <game>.chd) if RetroArch reads .chd, "
        "else unpack its .cue and track files beside its archive, named as the archive is "
        "(most RetroArch disc cores read .chd")
    assert "Add chd to Rom_Extension in [RetroArch] in " in fix and " if you make .chd files" in fix


def test_clonecd_game_is_unpacked(tmp_path):
    cfg = _cabinet(tmp_path, system="NEC PC Engine-CD", emulator="RetroArch", rom_ext="zip|ccd")
    _zip(_roms(cfg, "NEC PC Engine-CD") / "Big Game.zip",
         {"Big Game.ccd": 10, "Big Game.img": 6000, "Big Game.sub": 100})
    assert _only(_run(cfg)).fix.startswith(
        "Unpack the CloneCD game's .ccd, .img and .sub beside its archive (chdman can't read .ccd)")


def test_unreadable_archive_is_judged_by_its_own_size(tmp_path):
    cfg = _cabinet(tmp_path)
    _write(_roms(cfg) / "Big Game.zip", "not a zip " * 300)
    child = _only(_run(cfg))
    assert child.status == INFO
    assert "at least 1 s" in child.detail and "Big Game (archive " in child.detail
    assert child.fix.startswith("Unpack the game beside its archive, in a form PCSX2 reads, named as the archive is")
    assert "Then move the archive out of Rom_Path" in child.fix


def test_7z_archive_is_read_with_py7zr(tmp_path):
    py7zr = pytest.importorskip("py7zr")
    cfg = _cabinet(tmp_path)
    with py7zr.SevenZipFile(_roms(cfg) / "Big Game.7z", "w") as sz:
        sz.writestr(b"\0" * 6000, "Big Game.iso")
    child = _only(_run(cfg))
    assert child.status == WARN and "about 1 s" in child.detail
    assert "RocketLauncher tries .7z first" in child.fix


def test_mugen_builds_are_kept_unpacked(tmp_path):
    cfg = _cabinet(tmp_path, system="Mugen", emulator="MUGEN", rom_ext="zip")
    _zip(_roms(cfg, "Mugen") / "Big Game.zip", {"Big Game/mugen.exe": 3000, "Big Game/data/system.def": 3000})
    child = _only(_run(cfg))
    own = _settings(cfg) / "Mugen" / "RocketLauncher.ini"
    assert child.fix == (
        f"Keep it unpacked: under [7z] in {own}, set 7z_Delete_Temp=false; point 7z_Extract_Path at a folder "
        "of the wheel's own, on a drive with room for all of them; set sevenZGamesToKeep := \"\" in MUGEN.ahk "
        f"before it calls 7zCleanUp(), as 7z_Games_to_Keep=1 in {_settings(cfg) / 'RocketLauncher.ini'} "
        "deletes all but the newest. RocketLauncher then unpacks each game once and starts it from there while "
        "the folder's size matches the archive's (7z()'s seventh argument, AllowLargerFolders, lets the folder "
        "grow)")


def test_keep_fix_names_only_what_is_left(tmp_path):
    cfg = _cabinet(tmp_path, system="Mugen", emulator="MUGEN", rom_ext="zip",
                   wheel_7z="7z_Delete_Temp=false\n7z_Extract_Path=..\\Mugen Games")
    _zip(_roms(cfg, "Mugen") / "Big Game.zip", {"Big Game/mugen.exe": 6000})
    assert _only(_run(cfg)).fix.startswith('Keep it unpacked: set sevenZGamesToKeep := "" in MUGEN.ahk before')


def test_game_folder_with_a_program_is_kept_unpacked(tmp_path):
    cfg = _cabinet(tmp_path, system="Microsoft Xbox 360", emulator="Xenia", rom_ext="zip|xex")
    _zip(_roms(cfg, "Microsoft Xbox 360") / "Big Game.zip", {"Big Game/default.xex": 6000, "Big Game/start.bat": 10})
    fix = _only(_run(cfg)).fix
    assert fix.startswith("For the game folder: keep it unpacked: under [7z] in ")
    assert "Then move" not in fix


# ─── archives RocketLauncher never starts ────────────────────────────────────


def test_archive_beside_a_file_started_first_is_never_used(tmp_path):
    cfg = _cabinet(tmp_path, rom_ext="gz|zip")
    _write(_roms(cfg) / "Big Game.gz", "GZ")
    _iso(cfg)
    result = _run(cfg)
    assert result.status == INFO
    assert result.detail == "1 wheel has archives RocketLauncher never starts"
    (node,) = result.children
    assert node.detail == "1 archive never started"
    (spare,) = node.children
    assert spare.name == "Archives never started" and spare.status == INFO
    assert spare.detail.startswith(
        "1 archive (0 MB) sits in Rom_Path beside a file of the same game that RocketLauncher starts first (.gz): "
        "Big Game.zip")
    assert spare.fix.startswith("Check that no other wheel starts them")


def test_files_in_7z_extensions_that_are_not_archives_are_not_spares(tmp_path):
    # OpenBOR's 7z_Extensions lists txt.
    cfg = _cabinet(tmp_path, system="OpenBOR", emulator="OpenBOR", rom_ext="pak",
                   wheel_7z="7z_Extensions=zip|txt")
    _zip(_roms(cfg, "OpenBOR") / "Big Game.zip", {"Big Game.pak": 10})
    _write(_roms(cfg, "OpenBOR") / "Big Game.txt", "notes")
    assert _run(cfg).status == OK


# ─── wheels, emulators and modules ───────────────────────────────────────────


def test_games_ini_emulator_is_its_own_finding(tmp_path):
    cfg = _cabinet(tmp_path, ("Alpha", "Bravo"), system="Sega Saturn", emulator="Mednafen", rom_ext="zip|cue",
                   games_ini="[Bravo]\nEmulator=SSF\n", other_emulators=(("SSF", CLEANUP_MODULE),))
    _cd(cfg, "Alpha", system="Sega Saturn")
    _cd(cfg, "Bravo", system="Sega Saturn")
    (node,) = _run(cfg).children
    assert sorted(c.name for c in node.children) == ["Mednafen", "SSF"]
    assert node.detail == "2 big games unpacked at every start"
    found = {c.name: c for c in node.children}
    assert "Alpha" in found["Mednafen"].detail and "Bravo" in found["SSF"].detail
    assert "(Mednafen can't read .chd)" in found["Mednafen"].fix


def test_game_module_of_its_own_counts(tmp_path):
    cfg = _cabinet(tmp_path, games=("Alpha", "Bravo"))
    _iso(cfg, "Alpha")
    _iso(cfg, "Bravo")
    _write(Path(cfg.rocketlauncher_dir) / "Modules" / "Game Modules" / "Alpha" / "Alpha.ahk", NO_7Z_MODULE)
    detail = _only(_run(cfg)).detail
    assert "Bravo" in detail and "Alpha" not in detail


def test_hidden_wheel_is_capped_at_info(tmp_path):
    cfg = _cabinet(tmp_path, hidden=True)
    _cd(cfg)
    result = _run(cfg)
    assert result.status == INFO
    (node,) = result.children
    assert node.name == f"{PS2} (hidden on the Main Menu)"
    assert node.status == INFO and node.children[0].status == INFO


def test_ahk_comments_are_dropped():
    code = health._ahk_code('; 7z(a)\nx := 1 ; 7z(b)\n/*\n7z(c)\n*/\nRun("a;b")\n')
    assert "7z(" not in code
    assert 'run("a;b")' in code


@pytest.mark.parametrize("files, kind", [
    ([("Game/game.exe", 10), ("Game/data.bin", 9000)], ("program", "")),
    ([("Game.cue", 10), ("Game (Track 1).bin", 9000), ("Game (Track 2).bin", 900)], ("cd", "cue")),
    ([("Game.gdi", 10), ("track01.bin", 900), ("track03.bin", 9000)], ("cd", "gdi")),
    ([("Game.ccd", 10), ("Game.img", 9000), ("Game.sub", 100)], ("ccd", "ccd")),
    ([("Game.iso", 9000), ("readme.txt", 10)], ("image", "iso")),
    ([("Game.cdi", 9000)], ("image", "cdi")),
    ([("a.dat", 5000), ("b.dat", 5000)], ("", "")),
])
def test_what_an_archive_holds(files, kind):
    assert health._unpack_kind(files) == kind


def test_skips_without_hyperspin_or_rocketlauncher(tmp_path):
    cfg = _cabinet(tmp_path)
    cfg.rocketlauncher_dir = ""
    assert _run(cfg).status == INFO
    cfg = _cabinet(tmp_path / "b")
    cfg.hyperspin_dir = str(tmp_path / "missing")
    assert _run(cfg).status == INFO


def test_registered_in_doctor(tmp_path):
    cfg = _cabinet(tmp_path)
    names = [c.name for c in health.run_health_checks(cfg).checks]
    assert names.index("Games unpacked at start") == names.index("Bezel window size") + 1
