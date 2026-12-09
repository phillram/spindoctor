"""Tests for the `doctor` Bezel window size check (``health.check_bezel_window``).

With a bezel image, RocketLauncher's ``BezelStart()`` turns the module's
``Fullscreen`` off, so the emulator runs in a window.  A module that calls
``BezelStart("fixResMode")`` gets no resize: RocketLauncher centres the window
at the emulator's own size and shrinks the bezel around it.  ZiNc's renderer
draws only 640x480, so a Zinc wheel with bezels on plays in a small window in
the middle of the screen.  Each test builds a small HyperSpin + RocketLauncher
cabinet in a temp dir, laid out like a real one.
"""
from __future__ import annotations

import os
from pathlib import Path, PureWindowsPath

from spindoctor import health
from spindoctor.config import Config

OK = health.Status.OK
WARN = health.Status.WARN
INFO = health.Status.INFO

ZINC = "Zinc"

# The lines of RocketLauncher's stock ZiNc module (2.0.6) that matter here.
ZINC_MODULE = """MEmu := "ZiNc"
StartModule()
BezelGUI()
FadeInStart()
Fullscreen := moduleIni.Read("Settings", "Fullscreen","true",,1)
BezelStart("FixResMode")
"""
FIXRES_MODULE = 'MEmu := "Stella"\nBezelStart("fixResMode")\n'
NORMAL_MODULE = 'MEmu := "Mesen"\nBezelStart()\n'
# Like PCLauncher: the mode comes from a module setting.
CHOOSES_MODULE = 'If (BezelFixedResMode = "true")\n\tBezelStart("fixResMode")\nElse\n\tBezelStart()\n'
COMMENTED_MODULE = ('; BezelStart("fixResMode")\nBezelStart() ; was BezelStart("fixResMode")\n'
                    '/*\nBezelStart("fixResMode")\n*/\n')


def _write(path, text=""):
    path.parent.mkdir(parents=True, exist_ok=True)
    # RocketLauncher's INIs are CRLF files.
    path.write_bytes(text.replace("\n", "\r\n").encode("cp1252"))
    return path


def _module_file(rl, emulator, module):
    """Where RocketLauncher looks for *module* (``Module=``, relative to ``Modules\\<emulator>``)."""
    return Path(os.path.normpath(rl / "Modules" / emulator / Path(*PureWindowsPath(module).parts)))


def _cabinet(tmp_path, games=("sfex", "tekken"), *, system=ZINC, emulator="ZiNc", exe="ZiNc.exe",
             module="ZiNc.ahk", module_text=ZINC_MODULE, wheel_bezel="true", global_bezel="false",
             art="wheel", screen=(236, 0, 1683, 1079), game_options="", games_ini="",
             other_emulators=(), hidden=False, local_section=False, media_path=".\\Media"):
    """A cabinet with one *system* wheel listing *games*, started with *emulator*.

    *wheel_bezel* is ``Bezel_Enabled`` under ``[Bezel]`` in the wheel's
    RocketLauncher.ini (None: no line), *global_bezel* the one in Global
    RocketLauncher.ini.  *art* is "wheel" (the wheel's ``_Default`` bezel with
    *screen* corners), "global" (``Bezels\\_Default``), a game name (only that
    game's bezel folder) or None.  *other_emulators* adds ``(name, module,
    module text, exe)`` entries to Global Emulators.ini."""
    hs = tmp_path / "Arcade"
    rl = hs / "RocketLauncher"
    enabled = ' enabled="False"' if hidden else ""
    _write(hs / "Databases" / "Main Menu" / "Main Menu.xml", f'<menu><game name="{system}"{enabled}/></menu>')
    xml = "".join(f'<game name="{g}"><description>{g}</description></game>' for g in games)
    _write(hs / "Databases" / system / f"{system}.xml", f"<menu>{xml}</menu>")
    section = f"[{emulator}]\nEmu_Path=..\\Emulators\\{emulator}\\{exe}\nRom_Extension=zip\nModule={module}\n"
    _write(rl / "Settings" / system / "Emulators.ini",
           f"[ROMS]\nRom_Path=..\\Games\\{system}\nDefault_Emulator={emulator}\n"
           + (f"\n{section}" if local_section else ""))
    _write(rl / "Settings" / system / "RocketLauncher.ini",
           "[Settings]\nSkipchecks=false\n\n[Bezel]\n"
           + (f"Bezel_Enabled={wheel_bezel}\n" if wheel_bezel is not None else "")
           + "Bezel_Instruction_Cards_Enabled=use_global\n")
    _write(rl / "Settings" / "Global RocketLauncher.ini",
           f"[Settings]\nSkipchecks=false\n\n[Bezel]\nBezel_Enabled={global_bezel}\n")
    _write(rl / "Settings" / "RocketLauncher.ini",
           f"[Settings]\nModules_Path=.\\Modules\nRocketLauncher_Media_Path={media_path}\n")
    global_emus = "" if local_section else section
    for name, mod, text, program in other_emulators:
        global_emus += f"\n[{name}]\nEmu_Path=..\\Emulators\\{name}\\{program}\nRom_Extension=zip\nModule={mod}\n"
        _write(_module_file(rl, name, mod), text)
    _write(rl / "Settings" / "Global Emulators.ini", global_emus)
    if module_text is not None:
        _write(_module_file(rl, emulator, module), module_text)
    if game_options:
        _write(rl / "Settings" / system / "Game Options.ini", game_options)
    if games_ini:
        _write(rl / "Settings" / system / "Games.ini", games_ini)
    media = Path(os.path.normpath(rl / Path(*PureWindowsPath(media_path).parts)))
    x1, y1, x2, y2 = screen
    corners = (f"[General]\nBezel Screen Top Left X Coordinate={x1}\nBezel Screen Top Left Y Coordinate={y1}\n"
               f"Bezel Screen Bottom Right X Coordinate={x2}\nBezel Screen Bottom Right Y Coordinate={y2}\n")
    if art == "wheel":
        folder, stem = media / "Bezels" / system / "_Default", "Bezel"
    elif art == "global":
        folder, stem = media / "Bezels" / "_Default", "Bezel - 80 television"
    elif art:
        folder, stem = media / "Bezels" / system / art, "Bezel"
    if art:
        _write(folder / f"{stem}.png", "PNG")
        _write(folder / f"{stem}.ini", corners)
    return Config(hyperspin_dir=str(hs), rocketlauncher_dir=str(rl), roms_dir=str(tmp_path / "Games"))


def _nodes(cfg):
    result = health.check_bezel_window(cfg)
    return result, {c.name: c for c in result.children}


# ─── ZiNc ────────────────────────────────────────────────────────────────────


def test_zinc_with_bezels_on_is_a_warn(tmp_path):
    cfg = _cabinet(tmp_path)
    result, nodes = _nodes(cfg)
    assert result.status == WARN
    assert result.detail == "1 wheel plays in a small window inside its bezel (Zinc (ZiNc))"
    node = nodes["Zinc (ZiNc)"]
    assert node.status == WARN
    assert "bezels are on for all 2 games, which start with ZiNc" in node.detail
    assert "640x480" in node.detail and "small window in the middle of the screen" in node.detail
    assert "ZiNc.ahk uses fixResMode" in node.detail
    rl_ini = Path(cfg.rocketlauncher_dir) / "Settings" / ZINC / "RocketLauncher.ini"
    assert f"set Bezel_Enabled=false under [Bezel] in {rl_ini}" in node.fix
    assert "FullScreen = 1" in node.fix and "MAME" in node.fix


def test_zinc_is_known_by_its_program_too(tmp_path):
    cfg = _cabinet(tmp_path, emulator="ZiNc (Custom)", module="Custom.ahk", exe="zinc.exe")
    _result, nodes = _nodes(cfg)
    assert nodes["Zinc (ZiNc (Custom))"].status == WARN


def test_zinc_with_bezels_off_is_fine(tmp_path):
    cfg = _cabinet(tmp_path, wheel_bezel="false")
    result, nodes = _nodes(cfg)
    assert result.status == OK and nodes == {}
    assert result.detail == "no wheel on the Main Menu shows a bezel"


def test_use_global_falls_back_to_global_rocketlauncher_ini(tmp_path):
    assert health.check_bezel_window(_cabinet(tmp_path / "a", wheel_bezel="use_global",
                                              global_bezel="true")).status == WARN
    assert health.check_bezel_window(_cabinet(tmp_path / "b", wheel_bezel=None,
                                              global_bezel="true")).status == WARN
    assert health.check_bezel_window(_cabinet(tmp_path / "c", wheel_bezel="use_global",
                                              global_bezel="false")).status == OK


def test_no_bezel_image_means_no_bezel(tmp_path):
    result, nodes = _nodes(_cabinet(tmp_path, art=None))
    assert result.status == OK and nodes == {}
    assert result.detail == "no wheel on the Main Menu shows a bezel"


def test_global_default_bezel_reaches_the_wheel(tmp_path):
    result, _nodes_ = _nodes(_cabinet(tmp_path, art="global"))
    assert result.status == WARN


# ─── other fixResMode modules ────────────────────────────────────────────────


def test_other_fixresmode_module_is_info_with_the_bezel_size(tmp_path):
    cfg = _cabinet(tmp_path, ["Adventure"], system="Atari 2600", emulator="Stella", exe="Stella.exe",
                   module="Stella.ahk", module_text=FIXRES_MODULE)
    result, nodes = _nodes(cfg)
    assert result.status == INFO
    assert result.detail == ("1 wheel shows the game at the emulator's own window size inside the bezel "
                             "(Atari 2600 (Stella))")
    node = nodes["Atari 2600 (Stella)"]
    assert "bezels are on for its game, which starts with Stella: Stella.ahk uses fixResMode" in node.detail
    ini = Path(cfg.rocketlauncher_dir) / "Media" / "Bezels" / "Atari 2600" / "_Default" / "Bezel.ini"
    assert node.fix.startswith(f"Set Stella's own window size to the bezel's screen area, 1447x1079 ({ini})")


def test_global_bezel_size_is_read_from_its_own_ini(tmp_path):
    cfg = _cabinet(tmp_path, system="Atari 2600", emulator="Stella", exe="Stella.exe", module="Stella.ahk",
                   module_text=FIXRES_MODULE, art="global", screen=(320, 60, 1600, 1020))
    _result, nodes = _nodes(cfg)
    assert "1280x960" in nodes["Atari 2600 (Stella)"].fix
    assert "Bezel - 80 television.ini" in nodes["Atari 2600 (Stella)"].fix


def test_normal_module_is_not_reported(tmp_path):
    cfg = _cabinet(tmp_path, system="Nintendo Entertainment System", emulator="Mesen", module="Mesen.ahk",
                   module_text=NORMAL_MODULE)
    result, nodes = _nodes(cfg)
    assert result.status == OK and nodes == {}
    assert result.detail == "1 wheel shows bezels; none around an emulator window RocketLauncher doesn't resize"


def test_module_that_picks_its_mode_by_a_setting_is_not_judged(tmp_path):
    cfg = _cabinet(tmp_path, emulator="PCLauncher", module="PCLauncher.ahk", module_text=CHOOSES_MODULE)
    assert health.check_bezel_window(cfg).children == []


def test_commented_out_calls_are_ignored(tmp_path):
    cfg = _cabinet(tmp_path, emulator="Mesen", module="Mesen.ahk", module_text=COMMENTED_MODULE)
    assert health.check_bezel_window(cfg).children == []


def test_missing_module_file_is_not_a_crash(tmp_path):
    cfg = _cabinet(tmp_path, module_text=None)
    result = health.check_bezel_window(cfg)
    assert result.status == OK and result.children == []


def test_module_path_relative_to_another_folder(tmp_path):
    # An entry that shares a module: Module=..\<folder>\<module>.ahk
    cfg = _cabinet(tmp_path, emulator="ZiNc (Gun)", module="..\\ZiNc\\ZiNc.ahk")
    assert (Path(cfg.rocketlauncher_dir) / "Modules" / "ZiNc" / "ZiNc.ahk").is_file()
    _result, nodes = _nodes(cfg)
    assert nodes["Zinc (ZiNc (Gun))"].status == WARN


def test_wheel_own_emulator_section_wins(tmp_path):
    cfg = _cabinet(tmp_path, local_section=True)
    assert health.check_bezel_window(cfg).status == WARN


# ─── per-game settings ───────────────────────────────────────────────────────


def test_game_options_turn_bezels_on_for_some_games(tmp_path):
    cfg = _cabinet(tmp_path, wheel_bezel="false", game_options="[tekken]\nBezel_Enabled=true\n")
    _result, nodes = _nodes(cfg)
    node = nodes["Zinc (ZiNc)"]
    options = Path(cfg.rocketlauncher_dir) / "Settings" / ZINC / "Game Options.ini"
    assert node.status == WARN
    assert f"bezels are on for 1 of 2 games (Bezel_Enabled=true in their sections of {options})" in node.detail
    assert f"take Bezel_Enabled=true out of those games' sections in {options}" in node.fix


def test_game_options_turn_bezels_off_for_some_games(tmp_path):
    cfg = _cabinet(tmp_path, game_options="[sfex]\nBezel_Enabled=false\n[tekken]\nBezel_Enabled=use_global\n")
    _result, nodes = _nodes(cfg)
    assert "bezels are on for 1 of 2 games, which starts" in nodes["Zinc (ZiNc)"].detail


def test_games_ini_emulator_sends_some_games_elsewhere(tmp_path):
    mesen = ("Mesen", "Mesen.ahk", NORMAL_MODULE, "Mesen.exe")
    cfg = _cabinet(tmp_path, other_emulators=[mesen], games_ini="[sfex]\nEmulator=Mesen\n")
    _result, nodes = _nodes(cfg)
    assert "bezels are on for 1 of 2 games, which starts with ZiNc" in nodes["Zinc (ZiNc)"].detail


def test_games_on_a_normal_emulator_with_their_own_bezels_are_fine(tmp_path):
    # A gun wheel: bezels on through Game Options.ini for games on an emulator RocketLauncher can size.
    mesen = ("Mesen (Gun)", "..\\Mesen\\Mesen.ahk", NORMAL_MODULE, "Mesen.exe")
    cfg = _cabinet(tmp_path, ["Duck Hunt", "Hogan's Alley"], system="Gun Games", emulator="MAME",
                   module="MAME.ahk", module_text=NORMAL_MODULE, wheel_bezel="false",
                   other_emulators=[mesen],
                   games_ini="[Duck Hunt]\nEmulator=Mesen (Gun)\nSystem=Gun Games\n",
                   game_options="[Duck Hunt]\nBezel_Enabled=true\n", art="Duck Hunt")
    result = health.check_bezel_window(cfg)
    assert result.status == OK and result.children == []
    assert result.detail.startswith("1 wheel shows bezels")


def test_a_game_bezel_folder_reaches_only_that_game(tmp_path):
    cfg = _cabinet(tmp_path, art="tekken")
    _result, nodes = _nodes(cfg)
    assert "bezels are on for 1 of 2 games" in nodes["Zinc (ZiNc)"].detail


# ─── setup ───────────────────────────────────────────────────────────────────


def test_media_path_setting_is_followed(tmp_path):
    cfg = _cabinet(tmp_path, media_path="..\\RL Media")
    assert (Path(cfg.hyperspin_dir) / "RL Media" / "Bezels" / ZINC / "_Default" / "Bezel.png").is_file()
    assert health.check_bezel_window(cfg).status == WARN


def test_hidden_wheel_is_skipped(tmp_path):
    result = health.check_bezel_window(_cabinet(tmp_path, hidden=True))
    assert result.status == OK and result.children == []


def test_info_without_rocketlauncher_or_hyperspin_dir(tmp_path):
    cfg = _cabinet(tmp_path)
    cfg.rocketlauncher_dir = ""
    assert health.check_bezel_window(cfg).status == INFO
    cfg = _cabinet(tmp_path / "b")
    cfg.hyperspin_dir = str(tmp_path / "missing")
    assert health.check_bezel_window(cfg).status == INFO


def test_registered_in_doctor(tmp_path):
    cfg = _cabinet(tmp_path)
    names = [c.name for c in health.run_health_checks(cfg).checks]
    assert names.index("Bezel window size") == names.index("DOSBox game configs") + 1
