"""Wheel entries that aren't games are never launched by ``spindoctor test``
or ``generate-media record``.

On a real cabinet a dry run of ``generate-media record -s Toolkit`` planned
"3 game(s) to record": Reset Button Lights, Restart Cabinet and Shut Down
Cabinet.  Recording them would have restarted or shut down the PC.
"""
from __future__ import annotations

from pathlib import Path

import pytest
from click.testing import CliRunner

from spindoctor import gamecapture, gametest, genmedia, media_scan, not_games
from spindoctor.cli import cli
from spindoctor.config import save_config
from spindoctor.rl_rom_paths import _RomLookup
from spindoctor.toolkit_helpers import HELPERS

from tests.gametest_helpers import FakeWindows, GameBehaviour, build_cabinet

# (database name, description, its keys in Modules\PCLauncher\Toolkit.ini)
TOOLKIT = [
    # As install-tools --add-to-system writes it: the helper's .bat.
    ("Shut Down Cabinet", "Shut Down Cabinet", {"Application": r"..\Tools\Shut Down Cabinet.bat"}),
    # Hand-made: a power program given what to do.
    ("restart_cabinet", "Restart Cabinet",
     {"Application": r"..\Utilities\Toolkit\cabinet_power.exe", "Parameters": "restart"}),
    # Hand-made, known only by its name.
    ("reset_button_lights", "Reset Button Lights",
     {"Application": r"..\Utilities\Toolkit\reset_button_lights.exe"}),
    # Windows' shutdown.exe, from the entry's own INI.
    ("pc_off", "Goodnight", {}),
    ("solitaire", "Solitaire", {"Application": r"C:\Games\Solitaire\sol.exe"}),
]


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _cabinet(tmp_path):
    """The tester's fake cabinet plus a Toolkit wheel started through PCLauncher."""
    cfg = build_cabinet(tmp_path)
    hs, rl = Path(cfg.hyperspin_dir), Path(cfg.rocketlauncher_dir)
    _write(hs / "Databases" / "Toolkit" / "Toolkit.xml",
           '<?xml version="1.0"?>\n<menu>\n' + "".join(
               f'  <game name="{name}">\n    <description>{title}</description>\n'
               f"    <enabled>Yes</enabled>\n  </game>\n" for name, title, _keys in TOOLKIT) + "</menu>\n")
    _write(rl / "Settings" / "Toolkit" / "Emulators.ini",
           "[ROMS]\nDefault_Emulator=PCLauncher\nRom_Path=\n\n[PCLauncher]\nRom_Extension=\n")
    _write(rl / "Modules" / "PCLauncher" / "Toolkit.ini", "".join(
        f"[{name}]\n" + "".join(f"{key}={value}\n" for key, value in keys.items())
        for name, _title, keys in TOOLKIT if keys))
    # PCLauncher reads Modules\PCLauncher\<System>\<game>.ini first.
    _write(rl / "Modules" / "PCLauncher" / "Toolkit" / "pc_off.ini",
           "[pc_off]\nApplication=C:\\Windows\\System32\\shutdown.exe\nParameters=/s /t 0\n")
    return cfg


@pytest.fixture
def home(tmp_path, monkeypatch, config_home_factory):
    folder = config_home_factory(tmp_path / "home")
    folder.mkdir()
    monkeypatch.setattr(genmedia, "CONFIG_DIR", folder)
    monkeypatch.setattr(media_scan, "MANIFEST_DIR", folder / "media_imports")
    return folder


# ─── the rules ────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("name, title, pclauncher, flagged", [
    ("shutdown_cabinet", "", False, True),          # a helper's name as a section name
    ("ShutDownCabinet", "", False, True),
    ("refresh-all", "", False, True),
    ("x", "Refresh Both", False, True),             # the name older versions wrote
    ("exit", "Exit To Windows", False, True),
    ("x", "Restart PC", False, True),
    ("x", "Power off the cabinet", False, True),
    ("x", "System Shutdown", False, True),
    ("x", "Quit HyperSpin", False, True),
    ("x", "Shutdown", True, True),                  # a power word alone, through PCLauncher
    ("exit", "", True, True),
    ("reboot", "ReBoot (USA)", False, False),       # real games' names elsewhere
    ("exit", "Exit (USA)", False, False),
    ("x", "Shutdown Speedway", True, False),
    ("x", "Turn Off Xbox 360 Controller", True, False),
    ("pacman", "Pac-Man", True, False),
    ("", "", True, False),
])
def test_names_and_titles(name, title, pclauncher, flagged):
    assert bool(not_games.title_reason(name, title, pclauncher=pclauncher)) is flagged


@pytest.mark.parametrize("application, parameters, flagged", [
    (r"..\Tools\Restart Cabinet.bat", "", True),
    (r'"C:\Tools\RestartPC.cmd"', "", True),
    (r"C:\Windows\System32\shutdown.exe", "/r /t 0", True),
    (r"..\Utilities\Toolkit\cabinet_power.exe", "shutdown", True),
    (r"..\Utilities\Toolkit\cabinet_power.exe", "desktop", False),   # left to its title
    (r"C:\Games\Doom\doom.exe", "-norestart", False),
    (r"C:\Games\Doom\doom.exe", "", False),
    ("", "restart", False),
])
def test_programs(application, parameters, flagged):
    assert bool(not_games.program_reason(application, parameters)) is flagged


def test_every_helper_install_tools_writes_is_known():
    for helper in HELPERS:
        assert not_games.title_reason(helper.name), helper.name
        assert not_games.title_reason(helper.key), helper.key
        assert "helper" in not_games.program_reason(f"..\\Tools\\{helper.name}.bat"), helper.name


def test_toolkit_entries_are_told_apart_from_games(tmp_path):
    cfg = _cabinet(tmp_path)
    nag = not_games.NotGames(_RomLookup(Path(cfg.rocketlauncher_dir)))
    assert {name: nag.why("Toolkit", name, title) for name, title, _keys in TOOLKIT} == {
        "Shut Down Cabinet": 'it runs SpinDoctor\'s "Shut Down Cabinet" helper (Shut Down Cabinet.bat)',
        "restart_cabinet": "it runs a power action (cabinet_power.exe restart)",
        "reset_button_lights": 'named like SpinDoctor\'s "Reset Button Lights" helper',
        "pc_off": "it runs a power action (shutdown.exe /s /t 0)",
        "solitaire": "",
    }
    assert nag.why("PC Games", "Doom", "Doom (USA)") == ""
    assert nag.why("NES", "Alpha", "Alpha (USA)") == ""
    # Only through PCLauncher is a power word alone enough.
    assert nag.why("NES", "Reboot", "ReBoot (USA)") == ""
    assert nag.why("Toolkit", "reboot", "Reboot") != ""


# ─── generate-media record ───────────────────────────────────────────────────

def test_record_plans_none_of_them(tmp_path, home):
    cfg = _cabinet(tmp_path)
    plan = gamecapture.plan_capture(cfg, [genmedia.wheel_state(cfg, "Toolkit")])
    assert [g.game for g in plan.plan.games] == ["solitaire"] and plan.games == 1
    assert [title for _wheel, title, _why in plan.not_games] == [
        "Shut Down Cabinet", "Restart Cabinet", "Reset Button Lights", "Goodnight"]
    # Not when they are named, nor with --overwrite or --count either.
    named = gamecapture.plan_capture(cfg, [genmedia.wheel_state(cfg, "Toolkit")], patterns=["*cabinet*"],
                                     overwrite=True, count=5)
    assert named.games == 0 and len(named.not_games) == 2


def test_the_dry_run_says_they_arent_games(tmp_path, home):
    cfg = _cabinet(tmp_path)
    save_config(cfg)
    out = " ".join(CliRunner().invoke(cli, ["generate-media", "record", "-s", "Toolkit"]).output.split())
    assert "1 game(s) to record." in out
    assert "4 wheel entries aren't games, so they are never launched." in out
    assert "Toolkit > Restart Cabinet not a game: it runs a power action (cabinet_power.exe restart)" in out
    assert "Toolkit > Shut Down Cabinet not a game:" in out and "DRY RUN" in out


def test_a_recording_planned_by_an_older_version_skips_them_on_resume(tmp_path, home):
    cfg = _cabinet(tmp_path)
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    old = gametest.Plan(games=[gametest.PlannedGame("Toolkit", name, title, emulator="PCLauncher")
                               for name, title, _keys in TOOLKIT])
    gametest._write_csv(run_dir / "plan.csv", gametest.PLAN_FIELDS, gametest.plan_rows(old))
    plan = gamecapture.resumed_plan(cfg, run_dir, [genmedia.wheel_state(cfg, "Toolkit")])
    assert [g.game for g in plan.plan.to_launch] == ["solitaire"]


# ─── spindoctor test ─────────────────────────────────────────────────────────

def test_the_launch_tester_skips_them_even_on_a_named_wheel(tmp_path):
    cfg = _cabinet(tmp_path)
    plan = gametest.pick_games(cfg, systems=["Toolkit"], all_games=True)
    assert [g.game for g in plan.to_launch] == ["solitaire"]
    assert all(g.reason.startswith("not a game: ") and not g.fix for g in plan.games if g.game != "solitaire")
    for seed in range(5):   # random picks draw only from the games
        assert [g.game for g in gametest.pick_games(cfg, systems=["Toolkit"], per_system=3, seed=seed).games] == [
            "solitaire"]
    again = gametest.recheck(cfg, [("Toolkit", "Shut Down Cabinet"), ("NES", "Alpha")])
    assert [g.game for g in again.to_launch] == ["Alpha"]


def test_a_run_never_launches_one_whatever_its_plan_says(tmp_path, home):
    cfg = _cabinet(tmp_path)
    fake = FakeWindows(Path(cfg.rocketlauncher_dir), [GameBehaviour()])
    plan = gametest.Plan(games=[gametest.PlannedGame("Toolkit", "restart_cabinet", "Restart Cabinet",
                                                     emulator="PCLauncher"),
                                gametest.PlannedGame("NES", "Alpha")])
    settings = gametest.RunSettings(game_seconds=5, launch_timeout=20, close_timeout=5, cooldown=1)
    summary = gametest.run_plan(cfg, plan, settings, fake)
    assert summary.finished and summary.launched == 1
    assert [args[1:] for args in fake.launches if Path(args[0]).name.lower() == "rocketlauncher.exe"] == [
        ["NES", "Alpha"]]
    rows = {r["Game"]: r for r in gametest.read_csv(summary.run_dir / "results.csv")}
    assert rows["restart_cabinet"]["Status"] == "SKIPPED"
    assert rows["restart_cabinet"]["Reason"] == "not a game: it runs a power action (cabinet_power.exe restart)"
