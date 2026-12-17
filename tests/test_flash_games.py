"""Flash games under RocketLauncher: the `doctor` **EZ Flasher** check
(``health.check_ez_flasher``), and ``test`` with Flash Player Projector.

EZ Flasher (``flasher.exe``) has no Flash player of its own: it shows each game
in Adobe's Flash ActiveX control, which Windows' Flash removal update takes
out.  It then quits at once, and RocketLauncher's EZ Flasher module waits for
its window until it gives up, on every game.  On a real cabinet every game on a
Flash wheel went back to the wheel after about 43 s, with no message; Flash
Player Projector (Adobe's standalone player) needs no ActiveX.

The Projector module loads each game by typing its path into the player's own
"Open" box (``#32770``), which is up for well under a second; ``test`` must not
take that box for an error pop-up.
"""
from __future__ import annotations

import sys
import types
from pathlib import Path

import pytest

from spindoctor import gametest, health
from spindoctor.config import Config

from tests.gametest_helpers import FakeWindows, GameBehaviour, build_cabinet

_PLATFORM = sys.platform
_REAL_REGISTERED = health._flash_activex_registered   # before the fixture below stands in for it
GLOBAL = ("[EZ Flasher]\r\nEmu_Path=..\\Emulators\\EZ Flasher\\flasher.exe\r\nRom_Extension=swf\r\n"
          "Module=EZ Flasher.ahk\r\n\r\n"
          "[Flash Player Projector]\r\nEmu_Path=..\\Emulators\\Flash Player Projector\\flashplayer_17_sa.exe\r\n"
          "Rom_Extension=swf\r\nModule=Flash Player Projector.ahk\r\n\r\n"
          "[MAME]\r\nEmu_Path=..\\Emulators\\MAME\\mame.exe\r\nRom_Extension=zip\r\n")


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _cabinet(tmp_path, default="EZ Flasher", own_sections="", games_ini=None, global_ini=GLOBAL,
             games=("Bloons", "Portal", "The Last Stand"), menu='<game name="Flash Games"/>', wheel="Flash Games"):
    hs, rl = tmp_path / "HyperSpin", tmp_path / "RocketLauncher"
    _write(rl / "Settings" / "Global Emulators.ini", global_ini)
    _write(rl / "Settings" / wheel / "Emulators.ini",
           f"[ROMS]\r\nDefault_Emulator={default}\r\nRom_Path=..\\Games\\{wheel}\r\n\r\n{own_sections}")
    if games_ini is not None:
        _write(rl / "Settings" / wheel / "Games.ini", games_ini)
    _write(hs / "Databases" / wheel / f"{wheel}.xml",
           '<?xml version="1.0"?>\n<menu>\n'
           + "".join(f'  <game name="{g}">\n    <description>{g}</description>\n  </game>\n' for g in games)
           + "</menu>\n")
    _write(hs / "Databases" / "Main Menu" / "Main Menu.xml", f'<?xml version="1.0"?>\n<menu>\n  {menu}\n</menu>\n')
    return Config(hyperspin_dir=str(hs), rocketlauncher_dir=str(rl))


@pytest.fixture(autouse=True)
def _windows_without_flash(monkeypatch):
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(health, "_flash_activex_registered", lambda: False)


def _wheel(result):
    assert len(result.children) == 1
    return result.children[0]


# ─── doctor: EZ Flasher ───────────────────────────────────────────────────────

def test_a_wheel_on_ez_flasher_warns_without_the_activex_control(tmp_path):
    result = health.check_ez_flasher(_cabinet(tmp_path))
    assert result.status == health.Status.WARN
    assert "isn't registered" in result.detail and "1 wheel uses it" in result.detail
    assert "Flash Player Projector" in result.fix and "troubleshooting.md" in result.fix
    node = _wheel(result)
    assert (node.name, node.status) == ("Flash Games", health.Status.WARN)
    assert node.detail == ("EZ Flasher starts all 3 games (Default_Emulator=EZ Flasher), "
                           "and can't start any of them")
    ini = Path(tmp_path / "RocketLauncher" / "Settings" / "Flash Games" / "Emulators.ini")
    assert node.fix == f"Use Flash Player Projector: set Default_Emulator=Flash Player Projector in {ini}"


def test_with_the_activex_control_registered_it_is_fine(tmp_path, monkeypatch):
    monkeypatch.setattr(health, "_flash_activex_registered", lambda: True)
    result = health.check_ez_flasher(_cabinet(tmp_path))
    assert result.status == health.Status.OK
    assert result.detail == "the Flash ActiveX control EZ Flasher needs is registered (1 wheel uses it)"


def test_a_wheel_on_flash_player_projector_is_not_checked(tmp_path):
    result = health.check_ez_flasher(_cabinet(tmp_path, default="Flash Player Projector"))
    assert result.status == health.Status.INFO
    assert result.detail == "no wheel starts games with RocketLauncher's EZ Flasher module"


def test_the_module_is_what_counts_not_the_emulators_name(tmp_path):
    # An emulator of another name that runs the EZ Flasher module, and Module= left out ([EZ Flasher] -> EZ Flasher.ahk).
    custom = GLOBAL + "\r\n[Flash]\r\nEmu_Path=..\\flasher.exe\r\nModule=EZ Flasher.ahk\r\n"
    assert health.check_ez_flasher(_cabinet(tmp_path, default="Flash", global_ini=custom)).status == health.Status.WARN
    bare = GLOBAL.replace("Module=EZ Flasher.ahk\r\n", "")
    assert health.check_ez_flasher(_cabinet(tmp_path / "b", global_ini=bare)).status == health.Status.WARN
    full_path = GLOBAL.replace("Module=EZ Flasher.ahk", 'Module="..\\EZ Flasher\\EZ Flasher.ahk"')
    assert health.check_ez_flasher(_cabinet(tmp_path / "c", global_ini=full_path)).status == health.Status.WARN


def test_the_wheels_own_section_comes_before_the_global_one(tmp_path):
    # Its own [EZ Flasher] runs the Projector's module: nothing to warn about.
    own = "[EZ Flasher]\r\nEmu_Path=..\\flashplayer_17_sa.exe\r\nModule=Flash Player Projector.ahk\r\n"
    assert health.check_ez_flasher(_cabinet(tmp_path, own_sections=own)).status == health.Status.INFO
    # Its own [Flash] runs EZ Flasher's, though the global [Flash] doesn't.
    own = "[Flash]\r\nEmu_Path=..\\flasher.exe\r\nModule=EZ Flasher.ahk\r\n"
    custom = GLOBAL + "\r\n[Flash]\r\nModule=Flash Player Projector.ahk\r\n"
    result = health.check_ez_flasher(_cabinet(tmp_path / "b", default="Flash", own_sections=own, global_ini=custom))
    assert result.status == health.Status.WARN


def test_games_ini_picks_count(tmp_path):
    # The wheel's default is EZ Flasher, but two of its three games pick the Projector.
    games_ini = ("[Bloons]\r\nEmulator=Flash Player Projector\r\nSystem=\r\n\r\n"
                 "[Portal]\r\nEmulator=Flash Player Projector\r\n\r\n[The Last Stand]\r\nSystem=\r\n")
    node = _wheel(health.check_ez_flasher(_cabinet(tmp_path, games_ini=games_ini)))
    assert node.detail.startswith("EZ Flasher starts 1 of 3 games (Default_Emulator=EZ Flasher),")
    # On the Projector, two games pick EZ Flasher through Games.ini.
    games_ini = "[Bloons]\r\nEmulator=EZ Flasher\r\n\r\n[Portal]\r\nEmulator=ez flasher\r\n"
    node = _wheel(health.check_ez_flasher(_cabinet(tmp_path / "b", default="Flash Player Projector",
                                                   games_ini=games_ini)))
    assert node.detail == "EZ Flasher starts 2 games (by Games.ini), and can't start any of them"
    games_ini_path = tmp_path / "b" / "RocketLauncher" / "Settings" / "Flash Games" / "Games.ini"
    assert node.fix == f"Use Flash Player Projector: set their Emulator=Flash Player Projector in {games_ini_path}"


def test_a_wheel_whose_games_all_pick_another_emulator_is_fine(tmp_path):
    games_ini = "".join(f"[{g}]\r\nEmulator=Flash Player Projector\r\n" for g in ("Bloons", "Portal", "The Last Stand"))
    assert health.check_ez_flasher(_cabinet(tmp_path, games_ini=games_ini)).status == health.Status.INFO


def test_a_game_that_borrows_another_wheels_settings(tmp_path):
    # Games.ini System= makes RocketLauncher read the other wheel's Default_Emulator.
    config = _cabinet(tmp_path, default="Flash Player Projector", games_ini="[Bloons]\r\nSystem=Old Flash\r\n")
    _write(Path(config.rocketlauncher_dir) / "Settings" / "Old Flash" / "Emulators.ini",
           "[ROMS]\r\nDefault_Emulator=EZ Flasher\r\nRom_Path=..\\Games\\Old Flash\r\n")
    result = health.check_ez_flasher(config)
    flash = next(c for c in result.children if c.name == "Flash Games")
    assert flash.detail.startswith("EZ Flasher starts 1 game (by Games.ini)")
    # "Old Flash" itself isn't on the Main Menu: noted, not warned.
    old = next(c for c in result.children if c.name.startswith("Old Flash"))
    assert old.status == health.Status.INFO and "not on the Main Menu" in old.name
    assert "its games (Default_Emulator=EZ Flasher)" in old.detail


def test_a_single_game_wheel(tmp_path):
    node = _wheel(health.check_ez_flasher(_cabinet(tmp_path, games=("Bloons",))))
    assert node.detail.startswith("EZ Flasher starts its game (Default_Emulator=EZ Flasher),")


def test_the_fix_names_the_projector_as_written_or_says_to_add_one(tmp_path):
    named = GLOBAL.replace("[Flash Player Projector]", "[Flash Projector 32]")
    node = _wheel(health.check_ez_flasher(_cabinet(tmp_path, global_ini=named)))
    assert "set Default_Emulator=Flash Projector 32 in" in node.fix
    # The wheel's own file is looked at first.
    own = "[Projector (Own)]\r\nEmu_Path=..\\flashplayer_32_sa.exe\r\nModule=Flash Player Projector.ahk\r\n"
    node = _wheel(health.check_ez_flasher(_cabinet(tmp_path / "b", own_sections=own)))
    assert "set Default_Emulator=Projector (Own) in" in node.fix
    # None at all: it says to add one first.
    without = GLOBAL.split("[Flash Player Projector]")[0] + "[MAME]\r\nEmu_Path=..\\mame.exe\r\n"
    node = _wheel(health.check_ez_flasher(_cabinet(tmp_path / "c", global_ini=without)))
    assert "set Default_Emulator=Flash Player Projector in" in node.fix
    assert "first add an emulator for Adobe's standalone flashplayer_*_sa.exe" in node.fix


def test_a_hidden_wheel_is_only_noted(tmp_path):
    result = health.check_ez_flasher(_cabinet(tmp_path, menu='<game name="Flash Games" enabled="False"/>'))
    assert result.status == health.Status.INFO
    assert _wheel(result).name == "Flash Games (wheel hidden or not on the Main Menu)"


def test_without_hyperspin_it_still_finds_the_wheel(tmp_path):
    config = _cabinet(tmp_path)
    config.hyperspin_dir = ""
    node = _wheel(health.check_ez_flasher(config))
    assert node.status == health.Status.WARN
    assert node.detail.startswith("EZ Flasher starts its games (Default_Emulator=EZ Flasher),")


def test_other_systems_and_missing_settings_only_get_info(tmp_path, monkeypatch):
    config = _cabinet(tmp_path)
    monkeypatch.setattr(sys, "platform", "linux")
    assert health.check_ez_flasher(config).status == health.Status.INFO
    assert health.check_ez_flasher(Config()).status == health.Status.INFO
    assert health.check_ez_flasher(Config(rocketlauncher_dir=str(tmp_path / "nowhere"))).status == health.Status.INFO


class _Key:
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _fake_winreg(present):
    """A stand-in ``winreg`` that has the control only in the registry views in
    *present* (64-bit 0x100, 32-bit 0x200), and lists what was opened."""
    opened = []

    def open_key(root, path, reserved=0, access=0):
        view = access & 0x300
        opened.append((root, path, view))
        if view not in present:
            raise OSError(2, "The system cannot find the file specified")
        return _Key()

    mod = types.ModuleType("winreg")
    mod.HKEY_CLASSES_ROOT, mod.KEY_READ, mod.KEY_WOW64_64KEY, mod.KEY_WOW64_32KEY = "HKCR", 0x20019, 0x100, 0x200
    mod.OpenKey = open_key
    return mod, opened


@pytest.mark.parametrize("present, expected, views", [
    ((), False, [0x100, 0x200]),           # gone from both: Windows' Flash removal
    ((0x200,), True, [0x100, 0x200]),      # only the 32-bit control
    ((0x100,), True, [0x100]),             # found in the first view: no second look
])
def test_the_registry_is_read_in_both_views(monkeypatch, present, expected, views):
    mod, opened = _fake_winreg(present)
    monkeypatch.setitem(sys.modules, "winreg", mod)
    assert _REAL_REGISTERED() is expected
    key = r"CLSID\{D27CDB6E-AE6D-11cf-96B8-444553540000}"
    assert opened == [("HKCR", key, view) for view in views]


def test_run_health_checks_includes_it(monkeypatch):
    names = []
    monkeypatch.setattr(health.HealthReport, "add", lambda self, check: names.append(check.name))
    health.run_health_checks(Config())
    assert names.index("EZ Flasher") == names.index("Games unpacked at start") + 1


# ─── test: Flash Player Projector's own Open box ─────────────────────────────

def test_the_projectors_open_box_does_not_fail_a_launch(tmp_path, monkeypatch):
    # The module has the player show its "Open" box and types the game's path
    # into it; it is gone within a second, and the game plays on.
    monkeypatch.setattr(sys, "platform", _PLATFORM)
    cfg = build_cabinet(tmp_path)
    behaviour = GameBehaviour(emulator="flashplayer_17_sa.exe", title="Adobe Flash Player 17",
                              popup=(3, "Open", "#32770", 560, 420), popup_closes_after=1)
    fake = FakeWindows(Path(cfg.rocketlauncher_dir), [behaviour])
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    runner = gametest.Runner(cfg, gametest.RunSettings(game_seconds=5, launch_timeout=20, close_timeout=5), fake,
                             run_dir, gametest.Journal(run_dir / "journal.json", {"current": {}}))
    result = runner.launch(gametest.PlannedGame("NES", "Alpha", "Alpha (USA)", emulator="Nestopia"))
    assert (result.status, result.reason) == ("PASS", "Opened and ran normally")
    assert result.details == ["A dialog box went away after 1 s while the game kept running (not counted): 'Open'"]
