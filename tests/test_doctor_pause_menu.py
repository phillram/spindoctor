"""Tests for the `doctor` Pause menu check (``health.check_pause_menu``).

RocketLauncher's Pause menu has two items that can do the wrong thing:

* **Change Disc** lists a game's discs when its name has ``(Disc``, ``(Disk``,
  ``(Side`` … and two or more such files are there.  Picking one runs the
  module's ``MultiGame:`` step, and RocketLauncher adds an empty one to a module
  that has none, so on a real cabinet picking Disk 2 of an Atari ST game (Hatari)
  closed the menu and changed nothing.
* **Load State** sends the emulator's ``Pause_Load_State_Keys``.  When those are
  its ``Pause_Save_State_Keys`` (Kat5200's section had Shift for both on a real
  cabinet), Load State saves over the slot.

Each test builds a small HyperSpin + RocketLauncher cabinet in a temp dir: an
"Atari ST" wheel on Hatari (games in ``<tmp>\\Games\\Atari ST``), Pause on
globally, and Change Disc on through ``Global Pause.ini``.
"""
from __future__ import annotations

from spindoctor import health
from spindoctor.config import Config

OK = health.Status.OK
WARN = health.Status.WARN
INFO = health.Status.INFO

HATARI = ("MEmu := \"Hatari\"\n;----\nStartModule()\nRun(executable)\nExitModule()\nReturn\n\n"
          "CloseProcess:\n\tWinClose(\"ahk_exe hatari.exe\")\nReturn\n")
MULTIGAME = "\nMultiGame:\n\tSend, {F12}\nReturn\n"
GAME = "Chuck Rock (Europe) (Disk 1)"
SHIFT = "+{1}|+{2}|+{3}"
ALT = "!{1}|!{2}|!{3}"


def _write(path, text=""):
    path.parent.mkdir(parents=True, exist_ok=True)
    # RocketLauncher's INIs and modules are CRLF files.
    path.write_bytes(text.replace("\n", "\r\n").encode("cp1252"))
    return path


def _cabinet(tmp_path, games=(GAME,), files=(f"{GAME}.st", "Chuck Rock (Europe) (Disk 2).st"),
             module=HATARI, system_pause=None, global_pause="[General Options]\nChangeDisc_Menu_Enabled=true\n",
             system_rl=None, emulators="", hidden=False, games_ini="", other_wheels=None):
    """An "Atari ST" wheel listing *games* on Hatari, with *files* in its ROM folder.

    *system_pause* / *system_rl* are the wheel's own ``Pause.ini`` /
    ``RocketLauncher.ini`` (None: no file); *emulators* is added to
    ``Global Emulators.ini``; *other_wheels* maps more wheels to their games."""
    hs, rl = tmp_path / "Arcade", tmp_path / "Arcade" / "RocketLauncher"
    wheels = {"Atari ST": games, **(other_wheels or {})}
    menu = "".join(f'<game name="{w}" enabled="False"/>' if hidden and w == "Atari ST"
                   else f'<game name="{w}"/>' for w in wheels)
    _write(hs / "Databases" / "Main Menu" / "Main Menu.xml", f"<menu>{menu}</menu>")
    for wheel, names in wheels.items():
        xml = "".join(f'<game name="{g}"><description>{g}</description></game>' for g in names)
        _write(hs / "Databases" / wheel / f"{wheel}.xml", f"<menu>{xml}</menu>")
    folder = tmp_path / "Games" / "Atari ST"
    folder.mkdir(parents=True, exist_ok=True)
    for name in files:
        _write(folder / name)
    _write(rl / "Settings" / "Global Emulators.ini",
           "[Hatari]\nEmu_Path=..\\Emulators\\Hatari\\hatari.exe\nRom_Extension=st|msa|zip\n\n" + emulators)
    _write(rl / "Settings" / "Atari ST" / "Emulators.ini",
           f"[ROMS]\nDefault_Emulator=Hatari\nRom_Path={folder}\n")
    _write(rl / "Settings" / "Global RocketLauncher.ini", "[Pause]\nPause_Enabled=true\n")
    _write(rl / "Settings" / "Global Pause.ini", global_pause)
    if system_pause is not None:
        _write(rl / "Settings" / "Atari ST" / "Pause.ini", system_pause)
    if system_rl is not None:
        _write(rl / "Settings" / "Atari ST" / "RocketLauncher.ini", system_rl)
    if games_ini:
        _write(rl / "Settings" / "Atari ST" / "Games.ini", games_ini)
    _write(rl / "Modules" / "Hatari" / "Hatari.ahk", module)
    return Config(hyperspin_dir=str(hs), rocketlauncher_dir=str(rl))


def _only(result):
    assert len(result.children) == 1, [c.name for c in result.children]
    return result.children[0]


# ─── Change Disc ──────────────────────────────────────────────────────────────

def test_change_disc_on_a_module_without_a_disc_step_warns(tmp_path):
    config = _cabinet(tmp_path)
    result = health.check_pause_menu(config)
    assert (result.status, result.detail) == (WARN, "Change Disc does nothing on 1 wheel")
    node = _only(result)
    assert (node.name, node.status) == ("Change Disc: Atari ST", WARN)
    assert node.detail == (f"1 entry for multi-disc games ({GAME}) offers Change Disc, but Hatari.ahk "
                           "has no MultiGame step, so picking a disc does nothing")
    rl = tmp_path / "Arcade" / "RocketLauncher"
    assert node.fix == ("Set ChangeDisc_Menu_Enabled=false under [General Options] in "
                        f"{rl / 'Settings' / 'Atari ST' / 'Pause.ini'}, or add a MultiGame step that "
                        f"changes the disc to {rl / 'Modules' / 'Hatari' / 'Hatari.ahk'}")


def test_a_module_with_a_multigame_step_is_fine(tmp_path):
    result = health.check_pause_menu(_cabinet(tmp_path, module=HATARI + MULTIGAME))
    assert (result.status, result.children) == (OK, [])
    assert result.detail == "no Change Disc without a disc step, and no Load State keys that save"
    # Any capitals, as AutoHotkey reads labels.
    assert health.check_pause_menu(_cabinet(tmp_path / "b", module=HATARI + "\nmultigame:\nReturn\n")).status == OK


def test_multigame_in_a_comment_is_not_a_step(tmp_path):
    module = HATARI + "\n; MultiGame: not supported, use Hatari's F12 menu\n/*\nMultiGame:\nReturn\n*/\n"
    assert health.check_pause_menu(_cabinet(tmp_path, module=module)).status == WARN


def test_change_disc_switched_off_is_fine(tmp_path):
    # The wheel's own Pause.ini, as on a real cabinet after the fix.
    off = "[General Options]\nChangeDisc_Menu_Enabled=false\n"
    assert health.check_pause_menu(_cabinet(tmp_path / "a", system_pause=off)).status == OK
    # Off globally, and the wheel's own file defers to it.
    use_global = "[General Options]\nChangeDisc_Menu_Enabled=use_global\n"
    assert health.check_pause_menu(_cabinet(tmp_path / "b", global_pause=off, system_pause=use_global)).status == OK
    # Not in the menu's item list.
    items = "[Main Menu Appearance Options]\nMain_Menu_Items=Controller|Save State|Load State|Artwork\n"
    assert health.check_pause_menu(_cabinet(tmp_path / "c", system_pause=items)).status == OK
    # Pause itself off for the wheel.
    no_pause = "[Pause]\nPause_Enabled=false\n"
    assert health.check_pause_menu(_cabinet(tmp_path / "d", system_rl=no_pause)).status == OK


def test_the_wheels_own_setting_wins_over_global_off(tmp_path):
    off = "[General Options]\nChangeDisc_Menu_Enabled=false\n"
    on = "[General Options]\nChangeDisc_Menu_Enabled=True\n"
    assert health.check_pause_menu(_cabinet(tmp_path, global_pause=off, system_pause=on)).status == WARN
    # Nothing in Global Pause.ini: RocketLauncher's default is on.
    assert health.check_pause_menu(_cabinet(tmp_path / "b", global_pause="")).status == WARN


def test_one_disc_on_disk_is_not_offered(tmp_path):
    assert health.check_pause_menu(_cabinet(tmp_path, files=(f"{GAME}.st",))).status == OK
    # Disk 2 in another format: RocketLauncher only lists files with the started one's extension.
    other = (f"{GAME}.st", "Chuck Rock (Europe) (Disk 2).msa")
    assert health.check_pause_menu(_cabinet(tmp_path / "b", files=other)).status == OK
    # The game's file isn't there at all: the ROM paths check reports that.
    assert health.check_pause_menu(_cabinet(tmp_path / "c", files=())).status == OK


def test_disc_names_rocketlauncher_does_not_read(tmp_path):
    # RocketLauncher's test is case-sensitive: "(disk 1)" never gets Change Disc.
    files = ("Chuck Rock (Europe) (disk 1).st", "Chuck Rock (Europe) (disk 2).st")
    result = health.check_pause_menu(_cabinet(tmp_path, games=("Chuck Rock (Europe) (disk 1)",), files=files))
    assert result.status == OK


def test_every_listed_disc_counts_and_sides_too(tmp_path):
    games = (GAME, "Chuck Rock (Europe) (Disk 2)", "Exodus (Side A)", "Exodus (Side B) (Game)")
    files = (f"{GAME}.st", "Chuck Rock (Europe) (Disk 2).st", "Exodus (Side A).st", "Exodus (Side B) (Game).st")
    node = _only(health.check_pause_menu(_cabinet(tmp_path, games=games, files=files)))
    assert node.detail.startswith("4 entries for multi-disc games (Chuck Rock (Europe) (Disk 1), "
                                  "Chuck Rock (Europe) (Disk 2), Exodus (Side A) and 1 more) offer Change Disc")


def test_a_game_that_borrows_another_systems_settings(tmp_path):
    # Games.ini System= makes RocketLauncher read Atari ST's settings, its Pause.ini included.
    games_ini = f"[{GAME}]\nSystem=Atari ST\n"
    config = _cabinet(tmp_path, other_wheels={"Mixed": (GAME,)})
    _write(tmp_path / "Arcade" / "RocketLauncher" / "Settings" / "Mixed" / "Games.ini", games_ini)
    _write(tmp_path / "Arcade" / "RocketLauncher" / "Settings" / "Mixed" / "Emulators.ini",
           "[ROMS]\nDefault_Emulator=MAME\nRom_Path=..\\Games\\Mixed\n")
    node = _only(health.check_pause_menu(config))
    assert node.name == "Change Disc: Atari ST, Mixed"
    assert "Settings" in node.fix and "Atari ST" in node.fix and "Pause.ini" in node.fix


def test_a_hidden_wheel_is_only_noted(tmp_path):
    result = health.check_pause_menu(_cabinet(tmp_path, hidden=True))
    assert result.status == INFO
    assert _only(result).name == "Change Disc: Atari ST (hidden on the Main Menu)"


# ─── Load State keys ──────────────────────────────────────────────────────────

def _keys(save, load, name="Kat5200"):
    return (f"[{name}]\nEmu_Path=..\\Emulators\\Kat5200\\kat5200.exe\nRom_Extension=a52\n"
            f"Pause_Save_State_Keys={save}\nPause_Load_State_Keys={load}\n\n")


def _on_kat5200(tmp_path, save, load, **kwargs):
    """The Atari ST wheel started with Kat5200 instead (Change Disc has nothing to list)."""
    config = _cabinet(tmp_path, games=("Pac-Man (USA)",), files=(), emulators=_keys(save, load), **kwargs)
    _write(tmp_path / "Arcade" / "RocketLauncher" / "Settings" / "Atari ST" / "Emulators.ini",
           "[ROMS]\nDefault_Emulator=Kat5200\nRom_Path=..\\Games\n")
    return config


def test_load_keys_that_are_the_save_keys_warn(tmp_path):
    result = health.check_pause_menu(_on_kat5200(tmp_path, SHIFT, SHIFT))
    assert (result.status, result.detail) == (WARN, "Load State saves for 1 emulator")
    node = _only(result)
    ini = tmp_path / "Arcade" / "RocketLauncher" / "Settings" / "Global Emulators.ini"
    assert (node.name, node.status) == (f"Load State keys: [Kat5200] in {ini}", WARN)
    assert node.detail == ("Pause_Load_State_Keys is the same as Pause_Save_State_Keys, "
                           "so Load State saves over the slot (Atari ST)")
    assert node.fix == (f"Under [Kat5200] in {ini}, set Pause_Load_State_Keys to the keys Kat5200 "
                        "loads a state with, one entry per slot separated by |")


def test_different_load_keys_are_fine(tmp_path):
    assert health.check_pause_menu(_on_kat5200(tmp_path, SHIFT, ALT)).status == OK
    # Unset or blank keys: nothing to send.
    assert health.check_pause_menu(_on_kat5200(tmp_path / "b", "", "")).status == OK
    assert health.check_pause_menu(_on_kat5200(tmp_path / "c", "{F5}", "")).status == OK


def test_one_load_slot_that_sends_a_save_slots_keys(tmp_path):
    node = _only(health.check_pause_menu(_on_kat5200(tmp_path, SHIFT, "!{1}|+{2}|!{3}")))
    assert node.detail.startswith("load slot 2 sends a save slot's keys (+{2}), so Load State saves")
    node = _only(health.check_pause_menu(_on_kat5200(tmp_path / "b", SHIFT, "+{3}|+{1}|!{3}")))
    assert node.detail.startswith("load slots 1, 2 send a save slot's keys (+{3})")


def test_the_wheels_own_section_comes_first(tmp_path):
    config = _on_kat5200(tmp_path, SHIFT, SHIFT)
    own = tmp_path / "Arcade" / "RocketLauncher" / "Settings" / "Atari ST" / "Emulators.ini"
    _write(own, "[ROMS]\nDefault_Emulator=Kat5200\nRom_Path=..\\Games\n\n" + _keys(SHIFT, ALT, name="kat5200"))
    assert health.check_pause_menu(config).status == OK
    _write(own, "[ROMS]\nDefault_Emulator=Kat5200\nRom_Path=..\\Games\n\n" + _keys("{F5}", "{F5}"))
    node = _only(health.check_pause_menu(config))
    assert node.name == f"Load State keys: [Kat5200] in {own}"


def test_sections_no_wheel_uses_are_not_read(tmp_path):
    # RocketLauncherUI's template section has the same text in both keys.
    template = _keys("Read_Guide_To_Use_These", "Read_Guide_To_Use_These", name="ExampleEmu")
    config = _cabinet(tmp_path, emulators=template, module=HATARI + MULTIGAME)
    assert health.check_pause_menu(config).status == OK


def test_games_ini_emulator_picks_count(tmp_path):
    games_ini = "[Pac-Man (USA)]\nEmulator=Kat5200\n"
    config = _cabinet(tmp_path, games=("Pac-Man (USA)",), files=(), emulators=_keys(SHIFT, SHIFT),
                      games_ini=games_ini)
    assert _only(health.check_pause_menu(config)).status == WARN


def test_a_module_with_its_own_load_steps_is_fine(tmp_path):
    config = _on_kat5200(tmp_path, SHIFT, SHIFT)
    _write(tmp_path / "Arcade" / "RocketLauncher" / "Modules" / "Kat5200" / "Kat5200.ahk",
           HATARI + "\nLoadStateSlot1:\n\tSend, !1\nReturn\n")
    assert health.check_pause_menu(config).status == OK


def test_load_state_off_is_only_noted(tmp_path):
    no_pause = "[Pause]\nPause_Enabled=false\n"
    node = _only(health.check_pause_menu(_on_kat5200(tmp_path, SHIFT, SHIFT, system_rl=no_pause)))
    assert node.status == INFO
    assert node.detail.endswith("(Atari ST); Pause's Load State is off on those wheels")
    menu_off = "[General Options]\nSaveandLoad_Menu_Enabled=false\n"
    assert _only(health.check_pause_menu(_on_kat5200(tmp_path / "b", SHIFT, SHIFT,
                                                     system_pause=menu_off))).status == INFO
    node = _only(health.check_pause_menu(_on_kat5200(tmp_path / "c", SHIFT, SHIFT, hidden=True)))
    assert node.status == INFO
    assert node.detail.endswith("; only wheels hidden on the Main Menu use it")


# ─── settings missing, and where doctor runs it ───────────────────────────────

def test_without_settings_it_is_skipped(tmp_path):
    assert health.check_pause_menu(Config()).status == INFO
    assert health.check_pause_menu(Config(hyperspin_dir=str(tmp_path))).status == INFO
    result = health.check_pause_menu(Config(hyperspin_dir=str(tmp_path), rocketlauncher_dir=str(tmp_path / "x")))
    assert result.status == INFO and "rocketlauncher_dir" in result.detail


def test_run_health_checks_includes_it(monkeypatch):
    names = []
    monkeypatch.setattr(health.HealthReport, "add", lambda self, check: names.append(check.name))
    health.run_health_checks(Config())
    assert names.index("Pause menu") == names.index("Vectrex overlays") + 1
