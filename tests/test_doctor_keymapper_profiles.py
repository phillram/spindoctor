"""Tests for the `doctor` **Keymapper profiles** check
(``health.check_keymapper_profiles``) and the profile reader behind it
(``spindoctor.keymapper_profiles``).

RocketLauncher loads the first of ``Profiles\\AHK\\<System>\\<game>.ahk``,
``<System>\\<emulator>.ahk``, ``<System>.ahk`` and ``_Default.ahk``.  A profile
that defines a hotkey twice makes AutoHotkey refuse the whole launch script;
a profile named after no wheel, game or emulator never loads.  Each test builds
a small HyperSpin + RocketLauncher cabinet in a temp dir.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from spindoctor import health
from spindoctor.config import Config
from spindoctor.keymapper_profiles import duplicate_hotkeys, hotkey_definitions

OK = health.Status.OK
INFO = health.Status.INFO
WARN = health.Status.WARN
FAIL = health.Status.FAIL


def _write(path, text=""):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.replace("\n", "\r\n").encode("cp1252"))
    return path


def _cabinet(tmp_path, wheels=None, *, method="Internal", hidden=(), main_menu=True, emulators=None):
    """A cabinet with *wheels* (``{wheel: [games]}``) on the Main Menu, each on
    the emulator *emulators* gives it (default ``<wheel> Emu``), and the AHK
    keymapper set to *method* in ``Global RocketLauncher.ini``."""
    wheels = {"Arcade": ["Pac-Man", "Galaga"]} if wheels is None else wheels
    hs = tmp_path / "Arcade"
    rl = hs / "RocketLauncher"
    if main_menu:
        menu = "".join(f'<game name="{w}" enabled="False"/>' if w in hidden else f'<game name="{w}"/>'
                       for w in wheels)
        _write(hs / "Databases" / "Main Menu" / "Main Menu.xml", f"<menu>{menu}</menu>")
    for wheel, games in wheels.items():
        xml = "".join(f'<game name="{g}"><description>{g}</description></game>' for g in games)
        _write(hs / "Databases" / wheel / f"{wheel}.xml", f"<menu>{xml}</menu>")
        emulator = (emulators or {}).get(wheel, f"{wheel} Emu")
        _write(rl / "Settings" / wheel / "Emulators.ini",
               f"[ROMS]\nRom_Path=..\\Games\\{wheel}\nDefault_Emulator={emulator}\n")
    _write(rl / "Settings" / "RocketLauncher.ini", "[Settings]\nProfiles_Path=.\\Profiles\n")
    _write(rl / "Settings" / "Global RocketLauncher.ini", f"[Keymapper]\nKeymapper_AHK_Method={method}\n")
    (rl / "Profiles" / "AHK").mkdir(parents=True, exist_ok=True)
    return hs, rl


def _profile(rl, name, text="a::b\n"):
    return _write(rl / "Profiles" / "AHK" / name, text)


def _check(hs, rl):
    return health.check_keymapper_profiles(Config(hyperspin_dir=str(hs), rocketlauncher_dir=str(rl)))


def _child(result, name):
    found = [c for c in result.children if c.name.startswith(name)]
    assert found, [c.name for c in result.children]
    return found[0]


# ── the reader: what AutoHotkey counts as the same hotkey ────────────────────
# Each pair was loaded in RocketLauncher's own AutoHotkey.dll (AutoHotkey_H
# 1.1.13): True where it refused the script with "Duplicate hotkey".

@pytest.mark.parametrize("body, refused", [
    ("a::\nreturn\na::\nreturn", True),
    ("~a::\nreturn\na::\nreturn", True),
    ("$a::\nreturn\na::\nreturn", True),
    ("^!a::\nreturn\n!^a::\nreturn", True),
    ("<^a::\nreturn\n^a::\nreturn", False),
    ("*a::\nreturn\na::\nreturn", False),
    ("a::b\na::c", True),
    ("a::b\n*a::\nreturn", True),
    ("a::b\na::\nreturn", False),
    ("a::b\n*a up::\nreturn", True),
    ("a::b\na up::\nreturn", False),
    ("a up::\nreturn\na::\nreturn", False),
    ("#IfWinActive ahk_class X\na::\nreturn\n#IfWinActive\na::\nreturn", False),
    ("#IfWinActive ahk_class X\na::\nreturn\n#IfWinActive ahk_class X\na::\nreturn", True),
    ("#IfWinActive ahk_class X\na::\nreturn\n#IfWinActive ahk_class x\na::\nreturn", False),
    ('#If WinActive("x")\na::\nreturn\n#If WinActive("x")\na::\nreturn', True),
    ("A::\nreturn\na::\nreturn", True),
    ("NumpadEnter::\nreturn\nnumpadenter::\nreturn", True),
    ("Enter::\nreturn\nReturn::\nreturn", False),
    ("vk41::\nreturn\na::\nreturn", False),
    ("a & b::\nreturn\n~a & b::\nreturn", True),
    ("a & b::\nreturn\nb & a::\nreturn", False),
    ("x =\n(\na::b\na::b\n)", False),
    ("/*\na::\n*/\na::\nreturn", False),
])
def test_duplicates_match_what_autohotkey_refuses(body, refused):
    assert bool(duplicate_hotkeys(body)) is refused


def test_a_duplicate_is_listed_once_with_its_lines():
    text = "#MaxHotkeysPerInterval 200\nw::\nreturn\nx::y\nw::\nreturn\nx::z\n"
    found = duplicate_hotkeys(text)
    assert [(d.hotkey, d.lines) for d in found] == [("w", (2, 5)), ("x", (4, 7))]


def test_three_definitions_are_one_finding():
    assert [d.lines for d in duplicate_hotkeys("a::b\na::c\na::d\n")] == [(1, 2, 3)]


@pytest.mark.parametrize("line", [
    'x := "a::b"', "MsgBox, a::b", "::btw::by the way", "; a::b", "Send {a}", "Label:",
])
def test_lines_that_are_not_hotkeys(line):
    assert hotkey_definitions(f"{line}\n{line}\n") == []


def test_a_remap_is_a_wildcard_hotkey_and_its_key_up():
    natures = [d.nature[1] for d in hotkey_definitions("^a::b\n")]
    assert natures == [("key", True, frozenset({"ctrl"}), "a", False),
                       ("key", True, frozenset({"ctrl"}), "a", True)]


# ── the check: hotkeys defined twice ─────────────────────────────────────────

def test_a_duplicate_with_the_internal_method_fails(tmp_path):
    hs, rl = _cabinet(tmp_path)
    path = _profile(rl, "Arcade/Pac-Man.ahk", "a::b\nc::d\na::e\n")
    result = _check(hs, rl)
    assert result.status == FAIL
    node = _child(result, "Arcade\\Pac-Man.ahk")
    assert node.status == FAIL
    assert "a on lines 1 and 3" in node.detail and "Duplicate hotkey" in node.detail
    assert "waits for ever" in node.detail
    assert str(path) in node.fix
    assert result.detail == "1 profile: 1 with a hotkey defined twice"


def test_a_locked_profile_is_named_and_the_rest_are_checked(tmp_path, monkeypatch):
    hs, rl = _cabinet(tmp_path)
    locked = _profile(rl, "Arcade/Galaga.ahk")
    _profile(rl, "Arcade/Pac-Man.ahk", "a::b\na::e\n")
    real = Path.read_bytes

    def read_bytes(self):
        if self == locked:
            raise PermissionError(13, "Permission denied", str(self))
        return real(self)

    monkeypatch.setattr(Path, "read_bytes", read_bytes)
    result = _check(hs, rl)
    assert _child(result, "Galaga.ahk").detail.startswith("unreadable: ")
    assert _child(result, "Arcade\\Pac-Man.ahk").status == FAIL
    assert result.detail == "2 profiles: 1 with a hotkey defined twice; 1 that can't be read"
    # The other check of the same profiles reads on too.
    other = health.check_keymapper_hotkeys(Config(hyperspin_dir=str(hs), rocketlauncher_dir=str(rl)))
    assert other.status == health.Status.OK


def test_a_duplicate_with_the_external_method_warns(tmp_path):
    hs, rl = _cabinet(tmp_path, method="External")
    _profile(rl, "Arcade/Pac-Man.ahk", "a::b\na::c\n")
    node = _child(_check(hs, rl), "Arcade\\Pac-Man.ahk")
    assert node.status == WARN and "AhkLauncher" in node.detail


def test_the_wheels_own_method_wins_over_the_global_one(tmp_path):
    hs, rl = _cabinet(tmp_path, method="External")
    _write(rl / "Settings" / "Arcade" / "RocketLauncher.ini", "[Keymapper]\nKeymapper_AHK_Method=Internal\n")
    _profile(rl, "Arcade.ahk", "a::b\na::c\n")
    assert _child(_check(hs, rl), "Arcade.ahk").status == FAIL


def test_with_the_keymapper_off_the_profiles_are_only_noted(tmp_path):
    hs, rl = _cabinet(tmp_path, method="false")
    _profile(rl, "Arcade/Pac-Man.ahk", "a::b\na::c\n")
    result = _check(hs, rl)
    assert result.status == INFO
    assert "doesn't load now" in _child(result, "Arcade\\Pac-Man.ahk").detail
    off = [c for c in result.children if c.name == "Arcade"][0]
    assert "keymapper is off" in off.detail and "Keymapper_AHK_Method=Internal" in off.fix


def test_a_duplicate_on_a_hidden_wheel_is_info(tmp_path):
    hs, rl = _cabinet(tmp_path, hidden=("Arcade",))
    _profile(rl, "Arcade/Pac-Man.ahk", "a::b\na::c\n")
    result = _check(hs, rl)
    node = _child(result, "Arcade\\Pac-Man.ahk")
    assert node.status == INFO and "hidden" in node.name
    assert result.status == INFO


def test_a_duplicate_in_a_profile_that_never_loads_is_info(tmp_path):
    hs, rl = _cabinet(tmp_path)
    _profile(rl, "Arcade/Dig Dug.ahk", "a::b\na::c\n")
    result = _check(hs, rl)
    assert _child(result, "Arcade\\Dig Dug.ahk").status == INFO
    assert [c.status for c in result.children if c.name == "Arcade"] == [WARN]
    assert result.detail == "1 profile: 1 that never loads"


def test_the_front_end_profile_is_external(tmp_path):
    hs, rl = _cabinet(tmp_path)
    _profile(rl, "HyperSpin.ahk", "a::b\na::c\n")
    assert _child(_check(hs, rl), "HyperSpin.ahk").status == WARN


# ── the check: names that match nothing ──────────────────────────────────────

def test_profiles_named_after_wheels_games_and_emulators_are_fine(tmp_path):
    hs, rl = _cabinet(tmp_path)
    _write(rl / "Settings" / "Arcade" / "Games.ini", "[Galaga]\nEmulator=Other Emu\n")
    for name in ("_Default.ahk", "HyperSpin.ahk", "RocketLauncher.ahk", "Arcade.ahk", "arcade/PAC-MAN.ahk",
                 "Arcade/Arcade Emu.ahk", "Arcade/Other Emu.ahk"):
        _profile(rl, name)
    result = _check(hs, rl)
    assert result.status == OK, [(c.name, c.detail) for c in result.children]
    assert result.detail == "7 profiles: no hotkey defined twice, each named after a wheel, game or emulator"


def test_a_folder_named_after_no_wheel_warns_and_finds_the_renamed_wheel(tmp_path):
    hs, rl = _cabinet(tmp_path, {"Doujin Games": ["Blue Sabers", "Bike Banditz", "AIR Flight"]})
    for game in ("Blue Sabers", "Bike Banditz", "Old Game"):
        _profile(rl, f"Doujin Soft/{game}.ahk")
    result = _check(hs, rl)
    assert result.status == WARN
    node = _child(result, "Doujin Soft\\")
    assert node.status == WARN
    assert "3 profiles in a folder no wheel is named after" in node.detail
    assert "2 of them are named after games on the Doujin Games wheel" in node.detail
    assert node.fix.endswith("Doujin Soft to Doujin Games")
    assert result.detail == "3 profiles: 3 that never load"


def test_a_stray_folder_with_no_wheel_behind_it(tmp_path):
    hs, rl = _cabinet(tmp_path)
    _profile(rl, "Sega Triforce/Mario Kart.ahk")
    node = _child(_check(hs, rl), "Sega Triforce\\")
    assert node.status == WARN and "named after games" not in node.detail
    assert "exactly as the wheel is on the Main Menu" in node.fix


def test_a_top_level_file_named_after_no_wheel(tmp_path):
    hs, rl = _cabinet(tmp_path, {"NEC PC Engine": ["Bonk"]})
    _profile(rl, "NEC PC-Engine.ahk")
    node = _child(_check(hs, rl), "NEC PC-Engine.ahk")
    assert node.status == WARN
    assert 'no wheel is named NEC PC-Engine' in node.detail and '"NEC PC Engine"' in node.detail


def test_a_file_named_after_no_game_or_emulator(tmp_path):
    hs, rl = _cabinet(tmp_path, {"Arcade": ["Street Fighter II (USA)", "Galaga"]})
    _profile(rl, "Arcade/Galaga.ahk")
    _profile(rl, "Arcade/Street Fighter II (US).ahk")
    _profile(rl, "Arcade/Gone Game.ahk")
    node = _child(_check(hs, rl), "Arcade")
    assert node.status == WARN
    assert node.detail.startswith("2 profiles named after no game or emulator on this wheel")
    assert 'Street Fighter II (US).ahk (closest game: "Street Fighter II (USA)")' in node.detail
    assert "Gone Game.ahk" in node.detail and "Galaga.ahk" not in node.detail
    assert "Arcade database" in node.fix


def test_an_emulator_no_game_uses_yet_is_info(tmp_path):
    hs, rl = _cabinet(tmp_path, {"Pinball": ["Table One"]})
    _write(rl / "Settings" / "Pinball" / "Emulators.ini",
           "[ROMS]\nDefault_Emulator=Future Pinball\n\n[Visual Pinball X]\nEmu_Path=vpx.exe\n")
    _profile(rl, "Pinball/Future Pinball.ahk")
    _profile(rl, "Pinball/Visual Pinball X.ahk")
    result = _check(hs, rl)
    assert result.status == INFO
    node = _child(result, "Pinball (emulators no game uses)")
    assert node.status == INFO and "Visual Pinball X.ahk" in node.detail


def test_a_global_emulator_counts_as_waiting_too(tmp_path):
    hs, rl = _cabinet(tmp_path)
    _write(rl / "Settings" / "Global Emulators.ini", "[MAME]\nEmu_Path=mame.exe\n")
    _profile(rl, "Arcade/MAME.ahk")
    assert _child(_check(hs, rl), "Arcade (emulators").status == INFO


def test_games_ini_system_sends_a_game_to_another_folder(tmp_path):
    hs, rl = _cabinet(tmp_path, {"Driving Games": ["Daytona USA", "Outrun"]})
    _write(rl / "Settings" / "Driving Games" / "Games.ini", "[Daytona USA]\nSystem=Sega Model 2\n")
    _write(rl / "Settings" / "Sega Model 2" / "Emulators.ini", "[ROMS]\nDefault_Emulator=Model 2\n")
    _profile(rl, "Sega Model 2/Daytona USA.ahk")
    _profile(rl, "Sega Model 2/Model 2.ahk")
    _profile(rl, "Driving Games/Outrun.ahk")
    _profile(rl, "Driving Games/Daytona USA.ahk")
    result = _check(hs, rl)
    assert [c.name for c in result.children] == ["Driving Games"]
    assert "Daytona USA.ahk" in result.children[0].detail


def test_a_system_only_hidden_wheels_borrow_is_info(tmp_path):
    hs, rl = _cabinet(tmp_path, {"Driving Games": ["Daytona USA"]}, hidden=("Driving Games",))
    _write(rl / "Settings" / "Driving Games" / "Games.ini", "[Daytona USA]\nSystem=Sega Model 2\n")
    _profile(rl, "Sega Model 2/Virtua Racing.ahk")
    node = _child(_check(hs, rl), "Sega Model 2")
    assert node.status == INFO and "hidden" in node.name


def test_files_in_subfolders_are_noted(tmp_path):
    hs, rl = _cabinet(tmp_path)
    _profile(rl, "Arcade/old/Pac-Man.ahk")
    result = _check(hs, rl)
    node = _child(result, "Arcade (subfolders)")
    assert node.status == INFO and "Pac-Man.ahk" in node.detail
    assert result.status == INFO


def test_a_wheel_without_a_database_is_not_judged(tmp_path):
    hs, rl = _cabinet(tmp_path)
    (hs / "Databases" / "Arcade" / "Arcade.xml").unlink()
    _profile(rl, "Arcade/Anything.ahk")
    assert _check(hs, rl).status == OK


def test_profiles_path_is_followed(tmp_path):
    hs, rl = _cabinet(tmp_path)
    _write(rl / "Settings" / "RocketLauncher.ini", "[Settings]\nProfiles_Path=.\\Keymaps\n")
    _write(rl / "Keymaps" / "AHK" / "Arcade" / "Pac-Man.ahk", "a::b\na::c\n")
    assert _child(_check(hs, rl), "Arcade\\Pac-Man.ahk").status == FAIL


def test_without_a_main_menu_only_hotkeys_are_checked(tmp_path):
    hs, rl = _cabinet(tmp_path, main_menu=False)
    _profile(rl, "Nowhere/Nothing.ahk")
    result = _check(hs, rl)
    assert result.status == OK
    assert "names not checked" in result.detail


def test_nothing_to_check(tmp_path):
    hs, rl = _cabinet(tmp_path)
    assert _check(hs, rl).status == INFO
    assert health.check_keymapper_profiles(Config()).status == INFO


def test_run_health_checks_runs_it_after_keymapper_hotkeys(tmp_path):
    hs, rl = _cabinet(tmp_path)
    _profile(rl, "Arcade/Pac-Man.ahk", "a::b\na::c\n")
    checks = health.run_health_checks(Config(hyperspin_dir=str(hs), rocketlauncher_dir=str(rl))).checks
    names = [c.name for c in checks]
    assert names.index("Keymapper profiles") == names.index("Keymapper hotkeys") + 1
    assert checks[names.index("Keymapper profiles")].status == FAIL
