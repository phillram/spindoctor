"""Tests for the `doctor` Games.ini sections check (``health.check_games_ini_sections``).

RocketLauncher reads a game's ``[<game>]`` section in
``Settings\\<System>\\Games.ini`` (``Emulator=``, ``System=``) only under the
game's exact database name, ignoring case.  A section under any other name does
nothing and shows no error: the game starts on the wheel's ``Default_Emulator``.
Each test builds a small HyperSpin + RocketLauncher cabinet in a temp dir:
``Databases\\<wheel>\\<wheel>.xml``, ``Settings\\<wheel>\\Emulators.ini`` with
``[ROMS]`` and the emulators in ``Global Emulators.ini``.
"""
from __future__ import annotations

from xml.sax.saxutils import escape, quoteattr

from spindoctor import health
from spindoctor.config import Config

OK = health.Status.OK
WARN = health.Status.WARN
INFO = health.Status.INFO

NAME = "Games.ini sections"


def _write(path, text=""):
    path.parent.mkdir(parents=True, exist_ok=True)
    # RocketLauncher's INIs are CRLF files.
    path.write_bytes(text.replace("\n", "\r\n").encode("cp1252"))
    return path


_TEMPLATE = (
    "# This file is only used for remapping specific games to other Emulators and/or Systems.\n"
    "# If you don't want your game to use the Default_Emulator, you would set the Emulator key here.\n\n"
)


def _cabinet(tmp_path, wheels, games_ini=None, hidden=(), default="WinVICE", skipchecks=""):
    """A cabinet with *wheels* (``{wheel: [games]}``) on the Main Menu, each set
    up in RocketLauncher on *default*; *games_ini* is ``{wheel: body}``."""
    hs = tmp_path / "Arcade"
    rl = hs / "RocketLauncher"
    roms = tmp_path / "Games"
    menu = "".join(
        f'<game name="{w}" enabled="False"/>' if w in hidden else f'<game name="{w}"/>' for w in wheels
    )
    _write(hs / "Databases" / "Main Menu" / "Main Menu.xml", f"<menu>{menu}</menu>")
    _write(rl / "Settings" / "Global Emulators.ini",
           "[WinVICE]\nEmu_Path=..\\Emulators\\WinVICE\\x64.exe\nRom_Extension=d64|t64\n\n"
           "[WinVICE (Keyboard)]\nEmu_Path=..\\Emulators\\WinVICE\\x64.exe\nRom_Extension=d64|t64\n\n"
           "[XM6]\nEmu_Path=..\\Emulators\\XM6\\xm6g.exe\nRom_Extension=dim|xm6\n")
    for wheel, games in wheels.items():
        xml = "".join(f'<game name={quoteattr(g)}><description>{escape(g)}</description></game>' for g in games)
        _write(hs / "Databases" / wheel / f"{wheel}.xml", f"<menu>{xml}</menu>")
        folder = roms / wheel
        for g in games:
            _write(folder / f"{g.strip()}.d64", "x")
        _write(rl / "Settings" / wheel / "Emulators.ini",
               f"[ROMS]\nRom_Path={folder}\nDefault_Emulator={default}\n")
        if skipchecks:
            _write(rl / "Settings" / wheel / "RocketLauncher.ini", f"[Settings]\nSkipchecks={skipchecks}\n")
        _write(rl / "Settings" / wheel / "Games.ini", _TEMPLATE + (games_ini or {}).get(wheel, ""))
    cfg = Config(hyperspin_dir=str(hs), rocketlauncher_dir=str(rl), roms_dir=str(roms))
    return cfg, rl


def _section(name, emulator="", system=""):
    return f"[{name}]\nEmulator={emulator}\nSystem={system}\n"


def _wheel(result, name):
    found = [c for c in result.children if c.name == name]
    return found[0] if found else None


def _row(node, name):
    rows = [c for c in node.children if c.name == name] if node is not None else []
    return rows[0] if rows else None


# ─── basics ──────────────────────────────────────────────────────────────────


def test_info_without_rocketlauncher_or_hyperspin_dir(tmp_path):
    cfg, _rl = _cabinet(tmp_path, {"Commodore 64": ["Elite (Europe)"]})
    cfg.rocketlauncher_dir = ""
    assert health.check_games_ini_sections(cfg).status == INFO
    cfg, _rl = _cabinet(tmp_path / "b", {"Commodore 64": ["Elite (Europe)"]})
    cfg.hyperspin_dir = str(tmp_path / "missing")
    assert health.check_games_ini_sections(cfg).status == INFO


def test_registered_in_doctor_after_scummvm_game_list(tmp_path):
    cfg, _rl = _cabinet(tmp_path, {"Commodore 64": ["Elite (Europe)"]})
    names = [c.name for c in health.run_health_checks(cfg).checks]
    assert names.index(NAME) == names.index("ScummVM game list") + 1


def test_template_games_ini_with_no_sections_is_ok(tmp_path):
    cfg, _rl = _cabinet(tmp_path, {"Commodore 64": ["Elite (Europe)"]})
    result = health.check_games_ini_sections(cfg)
    assert result.status == OK
    assert result.children == []
    assert result.detail == "no game sections in the wheels' Games.ini"


def test_sections_for_games_on_the_wheel_are_ok(tmp_path):
    cfg, _rl = _cabinet(
        tmp_path, {"Commodore 64": ["Elite (Europe)", "Zork I (USA)"]},
        {"Commodore 64": _section("Elite (Europe)", "WinVICE (Keyboard)")
         # Case is ignored, as the Windows profile API RocketLauncher reads it with ignores it.
         + _section("ZORK I (usa)", "WinVICE (Keyboard)")},
    )
    result = health.check_games_ini_sections(cfg)
    assert result.status == OK
    assert result.children == []
    assert result.detail == "2 sections in 1 wheel's Games.ini, each for a game on its wheel"


# ─── misnamed sections ───────────────────────────────────────────────────────


def test_a_short_name_for_a_game_warns_and_names_the_game(tmp_path):
    # A section under the game's short title: RocketLauncher never reads it, so
    # the game starts on the wheel's default emulator.
    game = "Fairyland Story, The (1991)(SPS)(Craig)"
    cfg, rl = _cabinet(tmp_path, {"Sharp X68000": [game, "Lyeward (1990)"]},
                       {"Sharp X68000": _section("Fairyland Story", "XM6")}, default="WinVICE")
    result = health.check_games_ini_sections(cfg)
    assert result.status == WARN
    node = _wheel(result, "Sharp X68000")
    assert node.status == WARN
    row = _row(node, "Misnamed sections")
    assert row.status == WARN
    assert row.detail.startswith("1 section named like a game on the wheel but not exactly")
    assert "starts on the wheel's Default_Emulator (WinVICE) instead" in row.detail
    assert f'[Fairyland Story] (game: "{game}")' in row.detail
    games_ini = rl / "Settings" / "Sharp X68000" / "Games.ini"
    assert row.fix == (f"In {games_ini}, rename each section to the game's name exactly "
                       "as the wheel's database has it")
    assert _row(node, "Sections with no game") is None
    assert result.detail == "1 section in 1 wheel's Games.ini: 1 misnamed"


def test_region_spacing_and_entity_spellings_are_misnamed(tmp_path):
    games = ["Johnny Reb (Europe)", "Zork II - The Wizard of Frobozz  (USA)",
             "Gomoku Narabe & Reversi (Japan)"]
    body = (_section("Johnny Reb (USA, Europe)", "WinVICE (Keyboard)")
            + _section("Zork II - The Wizard of Frobozz (USA)", "WinVICE (Keyboard)")
            + _section("Gomoku Narabe &amp; Reversi (Japan)", "WinVICE (Keyboard)"))
    cfg, _rl = _cabinet(tmp_path, {"Commodore 64": games}, {"Commodore 64": body})
    row = _row(_wheel(health.check_games_ini_sections(cfg), "Commodore 64"), "Misnamed sections")
    assert row.detail.startswith("3 sections named like a game")
    assert '[Johnny Reb (USA, Europe)] (game: "Johnny Reb (Europe)")' in row.detail
    assert '[Zork II - The Wizard of Frobozz (USA)] (game: "Zork II - The Wizard of Frobozz  (USA)")' in row.detail
    assert '[Gomoku Narabe &amp; Reversi (Japan)] (game: "Gomoku Narabe & Reversi (Japan)")' in row.detail


def test_names_that_differ_in_their_letters_are_other_games(tmp_path):
    # blitz2k is another MAME set than blitz, Dracula (Disk 2) not Dracula II.
    cfg, _rl = _cabinet(
        tmp_path, {"Commodore 64": ["blitz", "Dracula II (Europe)"]},
        {"Commodore 64": _section("blitz2k", "WinVICE (Keyboard)")
         + _section("Dracula (Europe) (Disk 2)", "WinVICE (Keyboard)")},
    )
    node = _wheel(health.check_games_ini_sections(cfg), "Commodore 64")
    assert _row(node, "Misnamed sections") is None
    row = _row(node, "Sections with no game")
    assert row.status == INFO
    assert "2 sections for no game on the wheel" in row.detail


def test_a_game_with_its_own_section_takes_no_misnamed_one(tmp_path):
    # Disk 1 has its section; the disk 2 section is a leftover, not Disk 1's.
    cfg, _rl = _cabinet(
        tmp_path, {"Commodore 64": ["Buck Rogers (USA) (Disk 1)"]},
        {"Commodore 64": _section("Buck Rogers (USA) (Disk 1)", "WinVICE (Keyboard)")
         + _section("Buck Rogers (USA) (Disk 2)", "WinVICE (Keyboard)")},
    )
    node = _wheel(health.check_games_ini_sections(cfg), "Commodore 64")
    assert node.status == INFO
    assert _row(node, "Misnamed sections") is None
    assert "[Buck Rogers (USA) (Disk 2)]" in _row(node, "Sections with no game").detail


def test_a_misnamed_section_that_changes_nothing_is_only_a_leftover(tmp_path):
    # Emulator= is the wheel's default and there is no System=: no harm done.
    cfg, _rl = _cabinet(tmp_path, {"Flash Games": ["Medieval Shark"]},
                        {"Flash Games": _section("Medieval Shark (2009)", "winvice")})
    node = _wheel(health.check_games_ini_sections(cfg), "Flash Games")
    assert node.status == INFO
    assert _row(node, "Misnamed sections") is None


def test_a_misnamed_section_with_only_system_warns(tmp_path):
    cfg, _rl = _cabinet(tmp_path, {"Gun Games": ["Area 51 (USA)"], "Sony Playstation": ["Tekken (USA)"]},
                        {"Gun Games": _section("Area 51 (Europe)", system="Sony Playstation")})
    node = _wheel(health.check_games_ini_sections(cfg), "Gun Games")
    assert '[Area 51 (Europe)] (game: "Area 51 (USA)")' in _row(node, "Misnamed sections").detail


# ─── sections for no game ────────────────────────────────────────────────────


def test_sections_for_removed_games_are_info_with_the_first_few(tmp_path):
    body = "".join(_section(f"Old Game {i}", "WinVICE (Keyboard)") for i in range(1, 6))
    cfg, rl = _cabinet(tmp_path, {"Commodore 64": ["Elite (Europe)"]}, {"Commodore 64": body})
    result = health.check_games_ini_sections(cfg)
    assert result.status == INFO
    row = _row(_wheel(result, "Commodore 64"), "Sections with no game")
    assert row.status == INFO
    assert row.detail == ("5 sections for no game on the wheel (games removed or renamed), so RocketLauncher "
                          "never reads them: [Old Game 1], [Old Game 2], [Old Game 3] and 2 more")
    games_ini = rl / "Settings" / "Commodore 64" / "Games.ini"
    assert row.fix == f"Delete them from {games_ini} if the games are gone (a tidy-up: they change nothing)"
    assert result.detail == "5 sections in 1 wheel's Games.ini: 5 for no game on the wheel"


def test_a_section_for_a_game_on_another_wheel_is_not_read(tmp_path):
    # RocketLauncher reads the Games.ini of the wheel the game is started from.
    cfg, _rl = _cabinet(tmp_path, {"MAME": ["dkong"], "4-Player Games": ["tmnt"]},
                        {"MAME": _section("tmnt", "WinVICE (Keyboard)")})
    result = health.check_games_ini_sections(cfg)
    assert "[tmnt]" in _row(_wheel(result, "MAME"), "Sections with no game").detail
    assert _wheel(result, "4-Player Games") is None


def test_a_settings_folder_with_no_wheel_is_not_read(tmp_path):
    cfg, rl = _cabinet(tmp_path, {"Commodore 64": ["Elite (Europe)"]})
    _write(rl / "Settings" / "Touhou Project" / "Games.ini", _section("2th - Story", "T98-Next"))
    result = health.check_games_ini_sections(cfg)
    assert result.status == OK
    assert result.children == []


def test_a_wheel_with_no_database_is_skipped(tmp_path):
    cfg, rl = _cabinet(tmp_path, {"Commodore 64": ["Elite (Europe)"]},
                       {"Commodore 64": _section("Old Game", "WinVICE (Keyboard)")})
    (rl.parent / "Databases" / "Commodore 64" / "Commodore 64.xml").unlink()
    assert health.check_games_ini_sections(cfg).children == []


# ─── System= and Emulator= ───────────────────────────────────────────────────


def test_system_with_no_settings_warns(tmp_path):
    cfg, rl = _cabinet(
        tmp_path, {"Gun Games": ["Area 51 (USA)", "Time Crisis (USA)", "Point Blank (USA)"],
                   "Sony Playstation": ["Tekken (USA)"]},
        {"Gun Games": _section("Area 51 (USA)", system="Atari Jaguar")
         + _section("Time Crisis (USA)", system="Sony Playstation")
         + _section("Point Blank (USA)", system="Gun Games")},
    )
    result = health.check_games_ini_sections(cfg)
    node = _wheel(result, "Gun Games")
    row = _row(node, "System=")
    assert row.status == WARN
    assert row.detail == ("1 game on the wheel is sent to a system with no RocketLauncher settings, "
                          "so it doesn't start: [Area 51 (USA)] System=Atari Jaguar")
    assert row.fix.startswith(f"In {rl / 'Settings' / 'Gun Games' / 'Games.ini'}, set System=")
    # The Sony Playstation wheel's Games.ini has no sections, so it isn't counted.
    assert result.detail == "3 sections in 1 wheel's Games.ini: 1 sent to a system with no settings"


def test_undefined_emulator_warns_where_rocketlauncher_skips_the_rom_check(tmp_path):
    cfg, rl = _cabinet(tmp_path, {"4-Player Games": ["tmnt", "simpsons"]},
                       {"4-Player Games": _section("tmnt", "MAME (MK+)") + _section("simpsons", "WinVICE")},
                       skipchecks="Rom Only")
    node = _wheel(health.check_games_ini_sections(cfg), "4-Player Games")
    row = _row(node, "Emulator=")
    assert row.status == WARN
    assert row.detail == ("1 game on the wheel names an emulator that neither Emulators.ini nor Global "
                          "Emulators.ini defines, so RocketLauncher stops (\"Could not locate a section "
                          "called [...]\"): [tmnt] Emulator=MAME (MK+)")
    assert str(rl / "Settings" / "Global Emulators.ini") in row.fix


def test_undefined_emulator_is_left_to_rom_paths_where_it_looks_for_the_rom(tmp_path):
    cfg, _rl = _cabinet(tmp_path, {"4-Player Games": ["tmnt"]},
                        {"4-Player Games": _section("tmnt", "MAME (MK+)")})
    assert health.check_games_ini_sections(cfg).children == []
    rom_paths = _wheel(health.check_rom_paths(cfg), "4-Player Games")
    assert any("Could not locate a section called [MAME (MK+)]" in c.detail for c in rom_paths.children)


def test_emulator_defined_in_the_wheels_own_emulators_ini(tmp_path):
    cfg, rl = _cabinet(tmp_path, {"4-Player Games": ["tmnt"]},
                       {"4-Player Games": _section("tmnt", "MAME (MultiPlayer)")}, skipchecks="Rom Only")
    ini = rl / "Settings" / "4-Player Games" / "Emulators.ini"
    _write(ini, ini.read_bytes().decode("cp1252").replace("\r\n", "\n")
           + "\n[MAME (MultiPlayer)]\nEmu_Path=..\\Emulators\\MAME\\mame.exe\nRom_Extension=zip\n")
    assert health.check_games_ini_sections(cfg).children == []


def test_undefined_emulator_in_a_section_for_no_game_is_only_a_leftover(tmp_path):
    cfg, _rl = _cabinet(tmp_path, {"4-Player Games": ["tmnt"]},
                        {"4-Player Games": _section("zookeep", "MAME (Zookeeper)")}, skipchecks="Rom Only")
    node = _wheel(health.check_games_ini_sections(cfg), "4-Player Games")
    assert node.status == INFO
    assert _row(node, "Emulator=") is None
    row = _row(node, "Sections with no game")
    assert row.detail.startswith("1 section for no game on the wheel")
    assert row.detail.endswith("so RocketLauncher never reads it: [zookeep]")
    assert row.fix.startswith("Delete it from ")
    assert row.fix.endswith(" if the game is gone (a tidy-up: it changes nothing)")


# ─── hidden wheels ───────────────────────────────────────────────────────────


def test_hidden_wheel_is_capped_at_info(tmp_path):
    cfg, _rl = _cabinet(tmp_path, {"Sharp X68000": ["Fairyland Story, The (1991)(SPS)(Craig)"]},
                        {"Sharp X68000": _section("Fairyland Story", "XM6")}, hidden=("Sharp X68000",))
    result = health.check_games_ini_sections(cfg)
    assert result.status == INFO
    [node] = result.children
    assert node.name == "Sharp X68000 (hidden on the Main Menu)"
    assert node.status == INFO
    assert _row(node, "Misnamed sections").status == INFO


# ─── the title key ───────────────────────────────────────────────────────────


def test_title_key_ignores_tags_case_punctuation_articles_and_entities():
    key = health._title_key
    assert key("Fairyland Story, The (1991)(SPS)(Craig)") == key("Fairyland Story") == "fairyland story"
    assert key("Johnny Reb (USA, Europe)") == key("Johnny Reb (Europe)")
    assert key("Rainbow Islands - Putty&apos;s Party (Japan)") == key("Rainbow Islands - Putty's Party (Japan)")
    assert key("Gomoku Narabe &amp; Reversi") == key("Gomoku Narabe & Reversi") == key("Gomoku Narabe and Reversi")
    assert key("blitz2k") != key("blitz")
    assert key("Dracula (Europe) (Disk 2)") != key("Dracula II (Europe)")
    assert key("(Disk 2)") == ""
