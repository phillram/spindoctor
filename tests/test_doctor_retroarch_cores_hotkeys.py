"""Tests for the `doctor` RetroArch cores and hotkeys check
(``health.check_retroarch_cores_hotkeys``) and its reader, ``spindoctor.retroarch``.

RocketLauncher's RetroArch module gives each game a core (``LibRetro_Core``
in the game's section, then the system's, of the module INIs, else the
module's default) and stops the game when ``cores\\<core>.dll`` isn't beside
``Emu_Path``.  It starts RetroArch with ``config\\<System>.cfg``, else
``config\\<core>.cfg``, else ``retroarch.cfg``; a config from an older
RetroArch lacks the newer hotkeys, which then take RetroArch's factory keys.
Each test builds a small HyperSpin + RocketLauncher cabinet in a temp dir with
a stand-in ``retroarch.exe`` that holds hotkey names as RetroArch's does.
"""
from __future__ import annotations

import pytest

from spindoctor import health, retroarch
from spindoctor.config import Config

OK = health.Status.OK
WARN = health.Status.WARN
INFO = health.Status.INFO

# A RetroArch module as RocketLauncher's RetroArch.ahk 2.4.x writes the parts the check reads.
MODULE = """MEmu := "RetroArch"
MVersion := "2.4.3"
StartModule()
mTypeVar:="
	( LTrim
	Nintendo Entertainment System|LibRetro_NES|nestopia_libretro|nes
	Nintendo Famicom|LibRetro_NFAM|nestopia_libretro
	Nintendo Game Boy|LibRetro_GB|gambatte_libretro|gameboy
	Super Nintendo Entertainment System|LibRetro_SNES|bsnes_balanced_libretro|snes
	)"
retroSystem := mType[systemName].System
retroCore := mType[systemName].Core
configFolder := moduleIni.Read("Settings", "ConfigFolder",emuPath . "\\config",,1)
core := moduleIni.Read(romName . "|" . systemName, "LibRetro_Core",retroCore,,1)
libDll := CheckFile(emuPath . "\\cores\\" . core . ".dll", "Your " . retroID . " dll is set to " . core . " but could not locate this file")
"""

# Hotkey names a current RetroArch holds; an old one has slowmotion and
# netplay_flip_players instead of hold_slowmotion and netplay_game_watch.
CURRENT = ("toggle_fast_forward", "hold_fast_forward", "toggle_slowmotion", "hold_slowmotion", "rewind",
           "pause_toggle", "frame_advance", "reset", "shader_next", "shader_prev", "netplay_game_watch",
           "toggle_fullscreen", "exit_emulator", "enable_hotkey")
OLD = ("toggle_fast_forward", "hold_fast_forward", "slowmotion", "rewind", "pause_toggle", "frame_advance",
       "reset", "shader_next", "shader_prev", "netplay_flip_players", "toggle_fullscreen", "exit_emulator")


def _write(path, data=""):
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(data, str):
        data = data.replace("\n", "\r\n").encode("cp1252")
    path.write_bytes(data)
    return path


def _exe(names=CURRENT):
    """A stand-in retroarch.exe: RetroArch keeps each hotkey's name as a string of its own."""
    return b"MZ" + b"\0" * 64 + b"\0".join(n.encode() for n in names) + b"\0" + b"\0" * 64


def _cfg(**lines):
    """A RetroArch config with every hotkey line *CURRENT* has (all "nul"),
    changed or dropped (value None) by *lines*."""
    values = {f"input_{n}": "nul" for n in CURRENT}
    values.update({"input_player1_start": "r", "input_player1_a": "x", "video_fullscreen": "true"})
    for key, value in lines.items():
        if value is None:
            values.pop(key, None)
        else:
            values[key] = value
    return "".join(f'{k} = "{v}"\n' for k, v in values.items())


def _cabinet(tmp_path, wheels, cores=("nestopia_libretro", "mesen_libretro", "gambatte_libretro"),
             module_ini="", hidden=(), exe=None, configs=None):
    """*wheels* maps a wheel to its games (each gets a ROM file).  Every wheel
    runs the RetroArch emulator through Modules\\RetroArch\\RetroArch.ahk.
    *configs* maps a file name in RetroArch's config folder to its text
    (default: a complete current config per wheel).  Returns ``(config, rl, ra)``."""
    hs = tmp_path / "Arcade"
    rl = hs / "RocketLauncher"
    ra = tmp_path / "Emulators" / "RetroArch"
    menu = "".join(f'<game name="{w}" enabled="False"/>' if w in hidden else f'<game name="{w}"/>' for w in wheels)
    _write(hs / "Databases" / "Main Menu" / "Main Menu.xml", f"<menu>{menu}</menu>")
    for wheel, games in wheels.items():
        entries = "".join(f'<game name="{g}"><description>{g}</description></game>' for g in games)
        _write(hs / "Databases" / wheel / f"{wheel}.xml", f"<menu>{entries}</menu>")
        for game in games:
            _write(tmp_path / "Games" / wheel / f"{game}.zip", b"PK")
        _write(rl / "Settings" / wheel / "Emulators.ini",
               f"[ROMS]\nDefault_Emulator=RetroArch\nRom_Path={tmp_path / 'Games' / wheel}\n")
    _write(rl / "Settings" / "Global Emulators.ini",
           f"[RetroArch]\nEmu_Path={ra / 'retroarch.exe'}\nRom_Extension=zip\n")
    _write(rl / "Modules" / "RetroArch" / "RetroArch.ahk", MODULE)
    if module_ini:
        _write(rl / "Modules" / "RetroArch" / "RetroArch.ini", module_ini)
    _write(ra / "retroarch.exe", _exe() if exe is None else exe)
    for core in cores:
        _write(ra / "cores" / f"{core}.dll", b"MZ")
    if configs is None:
        configs = {f"{w}.cfg": _cfg() for w in wheels}
    (ra / "config").mkdir(parents=True, exist_ok=True)
    for name, text in configs.items():
        _write(ra / "config" / name, text)
    return Config(hyperspin_dir=str(hs), rocketlauncher_dir=str(rl)), rl, ra


def _node(result, start):
    found = [c for c in result.children if c.name.startswith(start)]
    return found[0] if found else None


# ── Cores ─────────────────────────────────────────────────────────────────────

def test_system_core_that_isnt_installed_warns(tmp_path):
    cfg, rl, ra = _cabinet(tmp_path, {"Nintendo Famicom": ["Game A", "Game B"]},
                           module_ini="[Nintendo Famicom]\nLibRetro_Core=quicknes_libretro\n")
    result = health.check_retroarch_cores_hotkeys(cfg)
    assert result.status == WARN
    assert result.detail == "2 games on 1 wheel get a core that isn't installed"
    node = _node(result, "Nintendo Famicom: quicknes_libretro")
    assert node.status == WARN
    ini = rl / "Modules" / "RetroArch" / "RetroArch.ini"
    assert node.detail.startswith(
        f"all 2 games get quicknes_libretro (LibRetro_Core under [Nintendo Famicom] in {ini}), "
        f"which isn't in {ra / 'cores'}: RocketLauncher's RetroArch module stops each one "
        '("Your LibRetro_NFAM dll is set to quicknes_libretro but could not locate this file")')
    assert node.detail.endswith(
        "; closest installed core: nestopia_libretro (the module's default for Nintendo Famicom)")
    assert node.fix == (f"Set LibRetro_Core=nestopia_libretro under [Nintendo Famicom] in {ini}, "
                        f"or put quicknes_libretro.dll in {ra / 'cores'}")


def test_a_games_own_section_counts_and_offers_the_wheels_core(tmp_path):
    cfg, rl, _ra = _cabinet(
        tmp_path, {"Nintendo Game Boy": ["Super Pika Land", "Tetris"]},
        module_ini="[Super Pika Land]\nLibRetro_Core=tgbdual_libretro\n")
    result = health.check_retroarch_cores_hotkeys(cfg)
    assert result.status == WARN
    node = _node(result, "Nintendo Game Boy: tgbdual_libretro")
    assert node.detail.startswith(
        f"1 game (Super Pika Land) gets tgbdual_libretro (LibRetro_Core under [Super Pika Land] in "
        f"{rl / 'Modules' / 'RetroArch' / 'RetroArch.ini'}), which isn't in ")
    assert ": RocketLauncher's RetroArch module stops it (" in node.detail
    assert "closest installed core: gambatte_libretro (what the wheel's other games get)" in node.detail
    assert node.fix.startswith("Set LibRetro_Core=gambatte_libretro under [Super Pika Land] in ")
    assert result.detail == "1 game on 1 wheel gets a core that isn't installed"


def test_a_mixed_wheels_module_copy_offers_no_other_games_core(tmp_path):
    # A copy of the module for a wheel of hacks of several systems: its table's
    # core field is no core, and each game names its own.  Picodrive, what the
    # wheel's Genesis hacks get, is no core for a Game Boy hack.
    cfg, rl, ra = _cabinet(tmp_path, {"Hacked Games": ["Super Pika Land", "Sonic Hack"]},
                           cores=("picodrive_libretro", "mesen_libretro"))
    module_dir = rl / "Modules" / "RetroArch"
    _write(module_dir / "RetroArch (Hacked Games).ahk",
           MODULE.replace("\t)\"", "\tHacked Games|picodrive_libretro|hacked games\n\t)\""))
    _write(module_dir / "RetroArch (Hacked Games).ini",
           "[Hacked Games]\nLibRetro_Core=picodrive_libretro\n[Super Pika Land]\nLibRetro_Core=tgbdual_libretro\n")
    _write(rl / "Settings" / "Hacked Games" / "Emulators.ini",
           f"[ROMS]\nDefault_Emulator=RetroArch (Hacked Games)\nRom_Path={tmp_path / 'Games' / 'Hacked Games'}\n")
    _write(rl / "Settings" / "Global Emulators.ini",
           f"[RetroArch (Hacked Games)]\nEmu_Path={ra / 'retroarch.exe'}\nRom_Extension=zip\n"
           "Module=..\\RetroArch\\RetroArch (Hacked Games).ahk\n")
    result = health.check_retroarch_cores_hotkeys(cfg)
    node = _node(result, "Hacked Games: tgbdual_libretro")
    assert node.status == WARN
    assert '("Your picodrive_libretro dll is set to tgbdual_libretro but could not locate this file")' in node.detail
    assert "closest installed core" not in node.detail
    assert node.fix.startswith("Set LibRetro_Core=<an installed core> under [Super Pika Land] in ")
    assert [c.name for c in result.children] == ["Hacked Games: tgbdual_libretro"]


def test_games_with_sections_of_their_own_are_one_node(tmp_path):
    games = ["Game A", "Game B", "Game C", "Game D", "Game E"]
    sections = "".join(f"[{g}]\nLibRetro_Core=mesen_libretro\n" for g in games[:4])
    cfg, rl, ra = _cabinet(tmp_path, {"Nintendo Famicom": games}, cores=("nestopia_libretro",),
                           module_ini=sections)
    result = health.check_retroarch_cores_hotkeys(cfg)
    assert [c.name for c in result.children] == ["Nintendo Famicom: mesen_libretro"]
    node = result.children[0]
    ini = rl / "Modules" / "RetroArch" / "RetroArch.ini"
    assert node.detail.startswith(
        f"4 games (Game A, Game B, Game C and 1 more) get mesen_libretro (LibRetro_Core under each game's own "
        f"section in {ini})")
    assert node.detail.endswith("; closest installed core: nestopia_libretro (what the wheel's other games get)")
    assert node.fix == (f"Set LibRetro_Core=nestopia_libretro under their sections in {ini}, "
                        f"or put mesen_libretro.dll in {ra / 'cores'}")
    assert result.detail == "4 games on 1 wheel get a core that isn't installed"


def test_missing_default_core_offers_the_same_family(tmp_path):
    cfg, rl, ra = _cabinet(tmp_path, {"Super Nintendo Entertainment System": ["Game A"]},
                           cores=("bsnes_libretro", "snes9x_libretro"))
    result = health.check_retroarch_cores_hotkeys(cfg)
    node = _node(result, "Super Nintendo Entertainment System: bsnes_balanced_libretro")
    assert node.status == WARN
    assert "(the module's default for Super Nintendo Entertainment System)" in node.detail
    assert node.detail.endswith("; closest installed core: bsnes_libretro (same core family)")
    assert node.fix == (f"Put bsnes_balanced_libretro.dll in {ra / 'cores'}, or set LibRetro_Core=bsnes_libretro "
                        f"under [Super Nintendo Entertainment System] in {rl / 'Modules' / 'RetroArch' / 'RetroArch.ini'}")


def test_the_wheels_own_module_ini_comes_before_a_game_section_in_the_modules_ini(tmp_path):
    # RocketLauncher reads Modules\RetroArch\<System>.ini before RetroArch.ini,
    # so the wheel's [<System>] line wins over the game's section further down.
    cfg, rl, _ra = _cabinet(tmp_path, {"Nintendo Famicom": ["Akumajou Special"]},
                            module_ini="[Akumajou Special]\nLibRetro_Core=quicknes_libretro\n")
    _write(rl / "Modules" / "RetroArch" / "Nintendo Famicom.ini", "[Nintendo Famicom]\nLibRetro_Core=mesen_libretro\n")
    result = health.check_retroarch_cores_hotkeys(cfg)
    assert result.status == OK
    assert result.children == []


def test_every_core_installed_is_ok(tmp_path):
    cfg, _rl, _ra = _cabinet(tmp_path, {"Nintendo Famicom": ["Game A"], "Nintendo Game Boy": ["Game B"]},
                             module_ini="[Game A]\nLibRetro_Core=mesen_libretro\n")
    result = health.check_retroarch_cores_hotkeys(cfg)
    assert result.status == OK
    assert result.detail == ("2 RetroArch wheels: every core is installed, and 2 configs leave no hotkey on a "
                             "factory key a panel sends")


def test_a_game_rocketlauncher_cant_find_is_left_to_the_rom_check(tmp_path):
    cfg, _rl, _ra = _cabinet(tmp_path, {"Nintendo Famicom": ["Game A"]},
                             module_ini="[Nintendo Famicom]\nLibRetro_Core=quicknes_libretro\n")
    (tmp_path / "Games" / "Nintendo Famicom" / "Game A.zip").unlink()
    result = health.check_retroarch_cores_hotkeys(cfg)
    assert result.status == INFO
    assert "no Main Menu wheel" in result.detail


def test_hidden_wheel_is_capped_at_info(tmp_path):
    cfg, _rl, _ra = _cabinet(tmp_path, {"Nintendo Famicom": ["Game A"]}, hidden=("Nintendo Famicom",),
                             module_ini="[Nintendo Famicom]\nLibRetro_Core=quicknes_libretro\n")
    result = health.check_retroarch_cores_hotkeys(cfg)
    node = _node(result, "Nintendo Famicom: quicknes_libretro")
    assert node.name.endswith("(hidden on the Main Menu)")
    assert node.status == INFO and result.status == INFO
    assert result.detail == ("1 game on 1 wheel gets a core that isn't installed "
                             "(only on wheels hidden on the Main Menu)")


def test_no_retroarch_wheel_is_info(tmp_path):
    cfg, rl, _ra = _cabinet(tmp_path, {"Nintendo Famicom": ["Game A"]})
    _write(rl / "Modules" / "RetroArch" / "RetroArch.ahk", "MEmu := \"Something else\"\nStartModule()\n")
    result = health.check_retroarch_cores_hotkeys(cfg)
    assert result.status == INFO
    assert result.detail == "no Main Menu wheel starts games through RocketLauncher's RetroArch module"


# ── Hotkeys ───────────────────────────────────────────────────────────────────

def test_old_config_missing_newer_hotkeys_warns(tmp_path):
    # Written by an older RetroArch: input_slowmotion and input_netplay_flip_players,
    # no hold_slowmotion / netplay_game_watch lines.
    old = _cfg(input_hold_slowmotion=None, input_netplay_game_watch=None, input_toggle_slowmotion=None,
               input_slowmotion="nul", input_netplay_flip_players="nul")
    wheel = "Nintendo Entertainment System"
    cfg, _rl, ra = _cabinet(tmp_path, {wheel: ["Game A"]}, configs={f"{wheel}.cfg": old})
    result = health.check_retroarch_cores_hotkeys(cfg)
    assert result.status == WARN
    assert result.detail == "1 config leaves hotkeys on factory keys a panel sends"
    node = _node(result, str(ra / "config" / f"{wheel}.cfg"))
    assert node.status == WARN
    assert node.detail == ("2 hotkeys have no line, so RetroArch gives each its factory key: slow motion (hold) "
                           f"on E, netplay play/watch on I; used by {wheel}")
    assert node.fix.startswith('With RetroArch closed, add input_hold_slowmotion = "nul", '
                               'input_netplay_game_watch = "nul" to it')
    assert node.fix.endswith("docs/cabinet-architecture-reference.md#moving-retroarch-wheels-to-a-current-retroarch")


def test_old_config_under_the_retroarch_that_wrote_it_is_ok(tmp_path):
    old = _cfg(input_hold_slowmotion=None, input_netplay_game_watch=None, input_toggle_slowmotion=None,
               input_slowmotion="nul", input_netplay_flip_players="nul")
    cfg, _rl, _ra = _cabinet(tmp_path, {"Nintendo Famicom": ["Game A"]}, exe=_exe(OLD),
                             configs={"Nintendo Famicom.cfg": old})
    assert health.check_retroarch_cores_hotkeys(cfg).status == OK


def test_hotkeys_waiting_for_an_enable_key_are_ok(tmp_path):
    old = _cfg(input_hold_slowmotion=None, input_enable_hotkey_btn="8")
    cfg, _rl, _ra = _cabinet(tmp_path, {"Nintendo Famicom": ["Game A"]}, configs={"Nintendo Famicom.cfg": old})
    assert health.check_retroarch_cores_hotkeys(cfg).status == OK


def test_a_factory_key_that_isnt_a_letter_counts_when_the_panel_sends_it(tmp_path):
    # Fast forward's factory key is Space: a panel key only where the input map
    # or the config's own player binds use it.
    missing = _cfg(input_toggle_fast_forward=None)
    cfg, _rl, ra = _cabinet(tmp_path, {"Nintendo Famicom": ["Game A"]}, configs={"Nintendo Famicom.cfg": missing})
    assert health.check_retroarch_cores_hotkeys(cfg).status == OK

    lb = _write(tmp_path / "LEDBlinky" / "LEDBlinkyInputMap.xml",
                '<dat><port number="3" label="P1B3" type="R" inputCodes="KEYCODE_SPACE"/></dat>').parent
    cfg.ledblinky_dir = str(lb)
    node = _node(health.check_retroarch_cores_hotkeys(cfg), str(ra / "config"))
    assert node.status == WARN
    assert "fast forward on Space (P1B3)" in node.detail

    cfg.ledblinky_dir = ""
    _write(ra / "config" / "Nintendo Famicom.cfg", missing + 'input_player1_b = "space"\n')
    node = _node(health.check_retroarch_cores_hotkeys(cfg), str(ra / "config"))
    assert "fast forward on Space (player 1 b)" in node.detail


def test_config_pick_order_system_then_core_then_retroarch_cfg(tmp_path):
    old = _cfg(input_rewind=None)
    cfg, _rl, ra = _cabinet(tmp_path, {"Nintendo Famicom": ["Game A"]},
                            configs={"nestopia_libretro.cfg": old, "Some Other System.cfg": _cfg()})
    _write(ra / "retroarch.cfg", _cfg())
    node = _node(health.check_retroarch_cores_hotkeys(cfg), str(ra / "config" / "nestopia_libretro.cfg"))
    assert node is not None and "rewind on R (player 1 start)" in node.detail

    _write(ra / "config" / "Nintendo Famicom.cfg", _cfg())  # the system's own config comes first
    assert health.check_retroarch_cores_hotkeys(cfg).status == OK


def test_config_folder_setting_is_followed(tmp_path):
    cfg, rl, ra = _cabinet(tmp_path, {"Nintendo Famicom": ["Game A"]},
                           module_ini="[Settings]\nConfigFolder=..\\..\\Emulators\\RetroArch\\config\\Wheels\n",
                           configs={"Nintendo Famicom.cfg": _cfg()})
    _write(ra / "config" / "Wheels" / "Nintendo Famicom.cfg", _cfg(input_reset=None))
    node = _node(health.check_retroarch_cores_hotkeys(cfg), str(ra / "config" / "Wheels"))
    assert node is not None and "reset on H" in node.detail


def test_no_config_at_all_starts_with_every_factory_key(tmp_path):
    cfg, _rl, ra = _cabinet(tmp_path, {"Nintendo Famicom": ["Game A"]}, configs={})
    result = health.check_retroarch_cores_hotkeys(cfg)
    node = _node(result, str(ra / "retroarch.cfg"))
    assert node.status == WARN
    assert node.detail.startswith("isn't there, and neither is a <System>.cfg or <core>.cfg in the module's "
                                  "config folder, so RetroArch starts with its factory keys, among them "
                                  "slow motion (hold) on E, netplay play/watch on I, rewind on R")


def test_program_without_hotkey_names_is_info(tmp_path):
    cfg, _rl, ra = _cabinet(tmp_path, {"Nintendo Famicom": ["Game A"]}, exe=b"MZ packed",
                            configs={"Nintendo Famicom.cfg": _cfg(input_rewind=None)})
    result = health.check_retroarch_cores_hotkeys(cfg)
    assert result.status == INFO
    assert result.detail == "1 RetroArch wheel: every core is installed; 1 config not checked"
    node = _node(result, str(ra / "retroarch.exe"))
    assert node.status == INFO and "can't be told" in node.detail


def test_doctor_runs_it_after_mame_driving_keys(tmp_path):
    cfg, _rl, _ra = _cabinet(tmp_path, {"Nintendo Famicom": ["Game A"]},
                             module_ini="[Nintendo Famicom]\nLibRetro_Core=quicknes_libretro\n")
    checks = health.run_health_checks(cfg).checks
    names = [c.name for c in checks]
    assert names.index("RetroArch cores and hotkeys") == names.index("MAME driving keys") + 1
    assert checks[names.index("RetroArch cores and hotkeys")].status == WARN


# ── The reader ────────────────────────────────────────────────────────────────

def test_module_systems_reads_the_table_as_the_module_does(tmp_path):
    module = _write(tmp_path / "RetroArch.ahk", MODULE.replace(
        "\t)\"", "\tHacked Games|picodrive_libretro|hacked games\n\tNo Core|LibRetro_X\n\t)\""))
    systems = retroarch.module_systems(module)
    assert systems["nintendo famicom"] == ("Nintendo Famicom", "LibRetro_NFAM", "nestopia_libretro")
    assert systems["nintendo game boy"] == ("Nintendo Game Boy", "LibRetro_GB", "gambatte_libretro")
    # A copy that puts the core in the ID field gets the third field as its default, as the module does.
    assert systems["hacked games"] == ("Hacked Games", "picodrive_libretro", "hacked games")
    assert "no core" not in systems
    assert retroarch.module_systems(_write(tmp_path / "Other.ahk", "StartModule()\n")) is None


def test_known_hotkeys_reads_names_from_the_program(tmp_path):
    assert retroarch.known_hotkeys(_write(tmp_path / "new.exe", _exe())) >= {"hold_slowmotion", "rewind"}
    old = retroarch.known_hotkeys(_write(tmp_path / "old.exe", _exe(OLD)))
    assert "slowmotion" in old and "hold_slowmotion" not in old
    # A name inside a longer string isn't one of the program's hotkeys.
    assert retroarch.known_hotkeys(_write(tmp_path / "x.exe", b"\0input_rewind_enable\0")) is None
    assert retroarch.known_hotkeys(tmp_path / "missing.exe") is None
    assert retroarch.known_hotkeys(_write(tmp_path / "empty.exe", b"")) is None


@pytest.mark.parametrize("core, installed, preferred, expected", [
    ("quicknes_libretro", ["mesen_libretro", "nestopia_libretro"], [("nestopia_libretro", "default")],
     ("nestopia_libretro", "default")),
    ("bsnes_mercury_balanced_libretro", ["bsnes_libretro", "snes9x_libretro"], [], ("bsnes_libretro", "same core family")),
    ("mupen64plus_libretro", ["mupen64plus_next_libretro"], [], ("mupen64plus_next_libretro", "same core family")),
    ("fb_alpha_libretro", ["fbalpha2012_libretro", "mame_libretro"], [], ("fbalpha2012_libretro", "same core family")),
    ("mednafen_wswan_libretro", ["mednafen_wsawn_libretro"], [], ("mednafen_wsawn_libretro", "closest name")),
    ("4do_libretro", ["opera_libretro", "stella_libretro"], [], ("", "")),
    ("gw_libretro", ["gwenesis_libretro"], [], ("", "")),
    ("tgbdual_libretro", ["gambatte_libretro"], [("tgbdual_libretro", "itself")], ("", "")),
])
def test_closest_core(core, installed, preferred, expected):
    assert retroarch.closest_core(core, installed, preferred) == expected
