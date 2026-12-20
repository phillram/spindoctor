"""`doctor` **ServoStik** (``health.check_servostik``): a ServoStik that
LEDBlinky and RocketLauncher both switch between 4-way and 8-way.

LEDBlinky switches an Ultimarc ServoStik at game start with ``[JDR]
UseServoStik=1`` in its ``Settings.ini``, from each game's primary control (4-way
for a 2-way or 4-way joystick, 8-way for the rest).  RocketLauncher switches it
with ``[Ultimarc] ServoStik_Enabled`` 4 or 8, or auto through a module that does
it itself (the MAME module, from MAME's own data), per wheel or per game in
``Game Options.ini``, and again as a game exits with ``ServoStik_Exit_Mode``.
With both on they race at every launch; on a real cabinet LEDBlinky's switch
was turned off and RocketLauncher kept it.
"""
from __future__ import annotations

from pathlib import Path

from spindoctor import health, ledblinky
from spindoctor.config import Config

GLOBAL_EMUS = ("[MAME]\r\nEmu_Path=..\\Emulators\\MAME\\mame.exe\r\nRom_Extension=zip\r\nModule=MAME.ahk\r\n\r\n"
               "[RetroArch]\r\nEmu_Path=..\\Emulators\\RetroArch\\retroarch.exe\r\nRom_Extension=zip\r\n"
               "Module=RetroArch.ahk\r\n")
MAME_MODULE = ('If (servoStikEnabled = "auto") {\r\n'
               '\tServoStik(If ListXMLObject["Ways"].Value <= 4 ? 4 : 8)\r\n}\r\n')


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _group(game: str, control: str) -> str:
    return (f'    <controlGroup groupName="{game}" numPlayers="2">\n      <player number="0">\n'
            f'        <control name="{control}" voice="" primaryControl="1" alwaysActive="0" color="" />\n'
            '        <control name="UI_CANCEL" voice="" alwaysActive="1" color="Plum" />\n'
            '      </player>\n    </controlGroup>\n')


def _cabinet(tmp_path, wheels=None, servostik="1", global_ultimarc="ServoStik_Enabled=8\r\nServoStik_Exit_Mode=false",
             xml_sections=None, hidden=(), menu=None, game_options=None, controls_ini=None, led=True):
    """A cabinet.  *wheels*: name -> (default emulator, own [Ultimarc] lines or None, games)."""
    wheels = wheels if wheels is not None else {"Arcade Classics": ("MAME", None, ["pacman", "sf2"])}
    hs, rl, lb = tmp_path / "HyperSpin", tmp_path / "RocketLauncher", tmp_path / "LEDBlinky"
    settings = rl / "Settings"
    _write(settings / "Global Emulators.ini", GLOBAL_EMUS)
    _write(settings / "Global RocketLauncher.ini", f"[Settings]\r\nLogging_Level=3\r\n\r\n[Ultimarc]\r\n{global_ultimarc}\r\n")
    _write(rl / "Modules" / "MAME" / "MAME.ahk", MAME_MODULE)
    _write(rl / "Modules" / "RetroArch" / "RetroArch.ahk", "; RetroArch module: no ServoStik calls\r\n")
    for name, (emu, own, games) in wheels.items():
        _write(settings / name / "Emulators.ini", f"[ROMS]\r\nDefault_Emulator={emu}\r\nRom_Path=..\\Games\\{name}\r\n")
        if own is not None:
            _write(settings / name / "RocketLauncher.ini", f"[Ultimarc]\r\n{own}\r\n")
        _write(hs / "Databases" / name / f"{name}.xml",
               '<?xml version="1.0"?>\n<menu>\n'
               + "".join(f'  <game name="{g}">\n    <description>{g}</description>\n  </game>\n' for g in games)
               + "</menu>\n")
    for name, text in (game_options or {}).items():
        _write(settings / name / "Game Options.ini", text)
    rows = []
    for w in (menu if menu is not None else list(wheels)):
        flag = ' enabled="False"' if w in hidden else ""
        rows.append(f'  <game name="{w}"{flag}/>\n')
    _write(hs / "Databases" / "Main Menu" / "Main Menu.xml", '<?xml version="1.0"?>\n<menu>\n' + "".join(rows) + "</menu>\n")
    if led:
        _write(lb / "Settings.ini", f"[VersionInfo]\r\nMajor=8\r\n\r\n[JDR]\r\nUseGPWiz49=0\r\nUseServoStik={servostik}\r\n")
        sections = xml_sections if xml_sections is not None else {}
        _write(lb / "LEDBlinkyControls.xml",
               '<?xml version="1.0"?>\n<dat>\n'
               + "".join(f'  <emulator emuname="{emu}" emuDesc="">\n{body}  </emulator>\n'
                         for emu, body in sections.items())
               + "</dat>\n")
        if controls_ini is not None:
            _write(lb / "controls.ini", controls_ini)
    return Config(hyperspin_dir=str(hs), rocketlauncher_dir=str(rl), ledblinky_dir=str(lb) if led else "")


def _settings(tmp_path) -> Path:
    return tmp_path / "RocketLauncher" / "Settings"


# ─── both on ──────────────────────────────────────────────────────────────────

def test_rocketlauncher_on_auto_with_the_mame_module_is_kept(tmp_path):
    cfg = _cabinet(tmp_path, wheels={"MAME": ("MAME", "ServoStik_Enabled=auto\r\nServoStik_Exit_Mode=use_global",
                                              ["pacman", "sf2"])},
                   xml_sections={"MAME": _group("tapper", "CONTROL_JOY4WAY")})
    result = health.check_servostik(cfg)
    assert result.status == health.Status.WARN
    assert result.detail == (
        "LEDBlinky ([JDR] UseServoStik=1) and RocketLauncher both switch the ServoStik between 4-way and 8-way "
        "as games start, on 1 wheel: they race, and the stick can end in the wrong mode. Keep RocketLauncher's: "
        "it is on auto for MAME, where the emulator's module sets each game's mode from the game's own data "
        "(MAME's, for the MAME module)")
    assert result.fix == (f"Set UseServoStik=0 under [JDR] in {tmp_path / 'LEDBlinky' / 'Settings.ini'}, "
                          "with LEDBlinky and HyperSpin closed")
    [node] = result.children
    assert (node.name, node.status, node.fix) == ("MAME", health.Status.WARN, None)
    assert node.detail == ("RocketLauncher: auto (the module sets each game's mode); LEDBlinky: 4-way for 1 game "
                           "its controls data marks 2-way or 4-way, 8-way for the rest")


def test_ledblinky_is_kept_where_it_knows_the_4_way_games_and_rocketlauncher_sets_one_mode(tmp_path):
    cfg = _cabinet(tmp_path, global_ultimarc="ServoStik_Enabled=8\r\nServoStik_Exit_Mode=8",
                   xml_sections={"Arcade_Classics": _group("DEFAULT", "CONTROL_JOY8WAY")
                                 + _group("pacman", "CONTROL_JOY4WAY") + _group("sf2", "CONTROL_JOY8WAY")})
    result = health.check_servostik(cfg)
    assert result.status == health.Status.WARN
    assert result.detail.endswith("Keep LEDBlinky's: its controls data marks 2-way and 4-way games on "
                                  "Arcade Classics, where RocketLauncher sets one mode for every game")
    assert result.fix == "Turn RocketLauncher's switching off, as each wheel below says"
    [node] = result.children
    assert node.name == "Global RocketLauncher.ini (1 wheel)"
    assert node.detail == ("Arcade Classics takes its values. RocketLauncher: 8-way at every launch, 8-way when a "
                           "game exits; LEDBlinky: 4-way for 1 game its controls data marks 2-way or 4-way, "
                           "8-way for the rest")
    glob = _settings(tmp_path) / "Global RocketLauncher.ini"
    assert node.fix == f"set ServoStik_Enabled=false and ServoStik_Exit_Mode=false under [Ultimarc] in {glob}"


def test_ledblinky_knowing_no_4_way_game_keeps_rocketlauncher(tmp_path):
    cfg = _cabinet(tmp_path, xml_sections={"Arcade_Classics": _group("pacman", "CONTROL_JOY8WAY")})
    result = health.check_servostik(cfg)
    assert result.status == health.Status.WARN
    assert result.detail.endswith("Keep RocketLauncher's: LEDBlinky's controls data marks no game 2-way or 4-way "
                                  "on these wheels, so it would set 8-way for every game")
    assert "UseServoStik=0" in result.fix
    [node] = result.children
    assert node.detail.endswith("LEDBlinky: 8-way for every game (its controls data marks none 2-way or 4-way)")


def test_a_4_way_wheel_ledblinky_knows_nothing_about_keeps_rocketlauncher(tmp_path):
    wheels = {"Arcade Classics": ("MAME", None, ["pacman"]),
              "Maze Games": ("RetroArch", "ServoStik_Enabled=4", ["Maze"])}
    cfg = _cabinet(tmp_path, wheels=wheels,
                   xml_sections={"Arcade_Classics": _group("pacman", "CONTROL_JOY2WAY")})
    result = health.check_servostik(cfg)
    assert result.detail.endswith("Keep RocketLauncher's: it sets 4-way for Maze Games, where LEDBlinky's controls "
                                  "data marks no game 2-way or 4-way, so LEDBlinky would set 8-way")
    names = [c.name for c in result.children]
    assert names == ["Global RocketLauncher.ini (1 wheel)", "Maze Games"]
    assert result.children[1].detail.startswith("RocketLauncher: 4-way at every launch; ")


def test_a_wheels_own_value_and_its_games_get_their_own_fix(tmp_path):
    wheels = {"Arcade Classics": ("MAME", "ServoStik_Enabled=8\r\nServoStik_Exit_Mode=8", ["pacman"]),
              "Shooters": ("RetroArch", "ServoStik_Enabled=use_global", ["Raiden"])}
    options = {"Shooters": "[Raiden]\r\nServoStik_Enabled=8\r\n[Other]\r\nBezel_Enabled=false\r\n"}
    cfg = _cabinet(tmp_path, wheels=wheels, global_ultimarc="ServoStik_Enabled=false", game_options=options,
                   xml_sections={"Arcade_Classics": _group("pacman", "CONTROL_JOY4WAY"),
                                 "Shooters": _group("Raiden", "CONTROL_JOY4WAY")})
    result = health.check_servostik(cfg)
    assert "Keep LEDBlinky's" in result.detail
    own, per_game = result.children
    ini = _settings(tmp_path) / "Arcade Classics" / "RocketLauncher.ini"
    assert own.name == "Arcade Classics"
    assert own.fix == f"set ServoStik_Enabled=false and ServoStik_Exit_Mode=false under [Ultimarc] in {ini}"
    assert per_game.name == "Shooters"
    assert per_game.detail.startswith("RocketLauncher: 1 game set in Game Options.ini; ")
    assert per_game.fix == ("set ServoStik_Enabled=false for its 1 game in "
                            f"{_settings(tmp_path) / 'Shooters' / 'Game Options.ini'}")


def test_a_hidden_wheel_is_info_and_does_not_decide(tmp_path):
    wheels = {"Arcade Classics": ("MAME", None, ["pacman"]),
              "Old MAME": ("MAME", "ServoStik_Enabled=auto", ["pacman"])}
    cfg = _cabinet(tmp_path, wheels=wheels, hidden=("Old MAME",),
                   xml_sections={"Arcade_Classics": _group("pacman", "CONTROL_JOY4WAY")})
    result = health.check_servostik(cfg)
    assert result.status == health.Status.WARN
    assert "Keep LEDBlinky's" in result.detail and "on 1 wheel:" in result.detail
    hidden = result.children[1]
    assert hidden.name == "Old MAME (wheel hidden or not on the Main Menu)"
    assert hidden.status == health.Status.INFO


def test_only_hidden_wheels_make_it_info(tmp_path):
    cfg = _cabinet(tmp_path, menu=["Arcade Classics"], hidden=("Arcade Classics",))
    result = health.check_servostik(cfg)
    assert result.status == health.Status.INFO
    assert result.children[0].status == health.Status.INFO


# ─── how RocketLauncher's settings are read ──────────────────────────────────

def test_auto_on_a_module_that_never_switches_the_stick_is_not_rocketlauncher_switching(tmp_path):
    cfg = _cabinet(tmp_path, wheels={"Consoles": ("RetroArch", "ServoStik_Enabled=auto", ["Game"])},
                   global_ultimarc="ServoStik_Enabled=false\r\nServoStik_Exit_Mode=false")
    result = health.check_servostik(cfg)
    assert result.status == health.Status.INFO
    assert result.detail == ("LEDBlinky alone switches the ServoStik as games start ([JDR] UseServoStik=1): 4-way "
                             "for games its controls data marks 2-way or 4-way, 8-way for the rest")


def test_a_settings_folder_without_emulator_settings_is_skipped(tmp_path):
    cfg = _cabinet(tmp_path, servostik="0", menu=["Arcade Classics", "Leftovers"])
    _write(_settings(tmp_path) / "Leftovers" / "RocketLauncher.ini", "[Ultimarc]\r\nServoStik_Enabled=4\r\n")
    result = health.check_servostik(cfg)
    assert "Leftovers" not in result.detail
    assert "8-way at every launch on 1 wheel (Arcade Classics)" in result.detail


def test_rocketlauncher_alone_is_info(tmp_path):
    wheels = {"Arcade Classics": ("MAME", None, ["pacman"]),
              "MAME": ("MAME", "ServoStik_Enabled=auto", ["sf2"])}
    cfg = _cabinet(tmp_path, wheels=wheels, servostik="0",
                   global_ultimarc="ServoStik_Enabled=8\r\nServoStik_Exit_Mode=8")
    result = health.check_servostik(cfg)
    assert result.status == health.Status.INFO
    assert result.detail == ("RocketLauncher alone switches the ServoStik: auto on 1 wheel (MAME); 8-way at every "
                             "launch on 1 wheel (Arcade Classics); 8-way when a game exits")
    assert result.children == []


def test_neither_switching_it_is_ok(tmp_path):
    cfg = _cabinet(tmp_path, servostik="0", global_ultimarc="ServoStik_Enabled=false\r\nServoStik_Exit_Mode=false")
    result = health.check_servostik(cfg)
    assert result.status == health.Status.OK
    assert result.detail == "neither LEDBlinky nor RocketLauncher switches a ServoStik as games start"


def test_an_exit_mode_alone_does_not_race_with_ledblinky_at_launch(tmp_path):
    # ServoStik_Exit_Mode switches the stick only as a game exits, after LEDBlinky set it for the game.
    cfg = _cabinet(tmp_path, servostik="0", global_ultimarc="ServoStik_Enabled=false\r\nServoStik_Exit_Mode=8")
    result = health.check_servostik(cfg)
    assert result.status == health.Status.OK
    assert result.detail == ("neither LEDBlinky nor RocketLauncher switches a ServoStik as games start "
                             "(RocketLauncher sets it 8-way when a game exits)")
    led = health.check_servostik(_cabinet(tmp_path / "b", global_ultimarc="ServoStik_Enabled=false\r\nServoStik_Exit_Mode=8"))
    assert led.status == health.Status.INFO
    assert led.detail.startswith("LEDBlinky alone switches the ServoStik as games start")
    assert led.detail.endswith("(RocketLauncher sets it 8-way when a game exits)")


def test_without_ledblinky_or_rocketlauncher_it_says_what_it_could_not_read(tmp_path):
    assert health.check_servostik(Config()).status == health.Status.INFO
    cfg = _cabinet(tmp_path, led=False)
    result = health.check_servostik(cfg)
    assert result.status == health.Status.INFO
    assert result.detail.endswith("(ledblinky_dir not configured, so LEDBlinky's own switch wasn't read)")
    led_only = Config(ledblinky_dir=str(tmp_path / "LEDBlinky"))
    _write(Path(led_only.ledblinky_dir) / "Settings.ini", "[JDR]\r\nUseServoStik=1\r\n")
    result = health.check_servostik(led_only)
    assert result.status == health.Status.INFO
    assert result.detail.endswith("(rocketlauncher_dir not configured, so RocketLauncher's wasn't read)")


# ─── what LEDBlinky knows ─────────────────────────────────────────────────────

def test_four_way_games_come_from_the_wheels_section_and_mame_controls_ini(tmp_path):
    wheels = {"Arcade Classics": ("MAME", None, ["pacman"]), "MAME": ("MAME", None, ["dkong", "sf2", "qbert"]),
              "Tiger Game.com": ("RetroArch", None, ["Lights Out"])}
    controls = ("[dkong]\nP1NumButtons=1\nP1Controls=4-way Joystick+joy4way\n"
                "[sf2]\nP1Controls=8-way Joystick+joy8way\n"
                "[qbert]\nP1Controls=4-way Joystick (diagonal)+joy4way\n")
    cfg = _cabinet(tmp_path, wheels=wheels, controls_ini=controls,
                   xml_sections={"Arcade_Classics": _group("DEFAULT", "CONTROL_JOY4WAY")
                                 + _group("pacman", "CONTROL_JOY2WAY") + _group("Pong", "CONTROL_DIAL"),
                                 "MAME": _group("qbert", "CONTROL_JOY8WAY"),
                                 "Tiger_Game": _group("Lights_Out", "CONTROL_JOY4WAY")})
    found = ledblinky.servostik_four_way_games(cfg, list(wheels))
    # MAME's own group for qbert (8-way) wins over controls.ini; DEFAULT groups don't count.
    assert found == {"Arcade Classics": ["pacman"], "MAME": ["dkong"], "Tiger Game.com": ["Lights_Out"]}


def test_four_way_games_without_ledblinky_files(tmp_path):
    assert ledblinky.servostik_four_way_games(Config(), ["MAME"]) == {"MAME": []}
    assert ledblinky.servostik_four_way_games(Config(ledblinky_dir=str(tmp_path)), ["MAME"]) == {"MAME": []}


def test_run_health_checks_runs_it_after_led_coverage(monkeypatch):
    names = []
    monkeypatch.setattr(health.HealthReport, "add", lambda self, check: names.append(check.name))
    health.run_health_checks(Config())
    assert names.index("ServoStik") == names.index("LED coverage") + 1
