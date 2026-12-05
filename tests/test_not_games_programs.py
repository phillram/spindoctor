"""A PCLauncher entry whose program is never the game itself (an uninstaller,
an installer, a runtime installer, a crash handler) is never launched by
``spindoctor test`` or ``generate-media record``.

On a real cabinet two PC games' ``Application=`` was the game's Inno Setup
``unins000.exe``.  Its "remove completely?" box has Yes as its default
button, so a key the recorder plays (Space, Enter) could uninstall the game.
"""
from __future__ import annotations

from pathlib import Path

import pytest
from click.testing import CliRunner

from spindoctor import audit, gamecapture, gametest, genmedia, media_scan, not_games, rocketlauncher
from spindoctor.cli import cli
from spindoctor.config import save_config
from spindoctor.rl_rom_paths import _RomLookup

from tests.gametest_helpers import FakeWindows, GameBehaviour, build_cabinet

GAMES = r"C:\Games\PC Games"
# (database name, its program; None = in the wheel's own PC Games.ini)
PC_GAMES = [
    ("Bloodrayne Betrayal", GAMES + r"\Bloodrayne Betrayal\unins000.exe"),
    ("Shoot Many Robots", None),
    ("Ape Out", GAMES + r"\Ape Out\UnityCrashHandler64.exe"),
    ("Zeit 2", GAMES + r"\Zeit 2\Support\Setup.exe"),
    ("Magic The Gathering", GAMES + r"\Magic The Gathering\MagicLauncher.exe"),
    ("Installation 01", GAMES + r"\Installation 01\Installation01.exe"),
    ("Doom", GAMES + r"\Doom\doom.exe"),
]
REAL = ["Magic The Gathering", "Installation 01", "Doom"]
UNINSTALLER = ("not a game: it runs an uninstaller (unins000.exe) instead of the game; point it at the "
               'game\'s own program with spindoctor pc-fix-exe "PC Games" "Bloodrayne Betrayal"')


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _cabinet(tmp_path):
    """The tester's fake cabinet, its PC Games wheel holding these games."""
    cfg = build_cabinet(tmp_path)
    hs, rl = Path(cfg.hyperspin_dir), Path(cfg.rocketlauncher_dir)
    _write(hs / "Databases" / "PC Games" / "PC Games.xml",
           '<?xml version="1.0"?>\n<menu>\n' + "".join(
               f'  <game name="{name}">\n    <description>{name}</description>\n'
               f"    <enabled>Yes</enabled>\n  </game>\n" for name, _app in PC_GAMES) + "</menu>\n")
    pclauncher = rl / "Modules" / "PCLauncher"
    for name, app in PC_GAMES:
        if app:   # PCLauncher reads Modules\PCLauncher\<System>\<game>.ini first ...
            _write(pclauncher / "PC Games" / f"{name}.ini", f"[{name}]\nApplication={app}\n")
    # ... then Modules\PCLauncher\<System>.ini.
    _write(pclauncher / "PC Games.ini",
           "[Shoot Many Robots]\nApplication=C:\\Games\\Run N Gun\\Shoot Many Robots\\unins000.exe\n")
    return cfg


@pytest.fixture
def home(tmp_path, monkeypatch, config_home_factory):
    folder = config_home_factory(tmp_path / "home")
    folder.mkdir()
    monkeypatch.setattr(genmedia, "CONFIG_DIR", folder)
    monkeypatch.setattr(media_scan, "MANIFEST_DIR", folder / "media_imports")
    return folder


# ─── the rule ────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("application, kind", [
    (GAMES + r"\Bloodrayne Betrayal\unins000.exe", "an uninstaller"),   # Inno Setup
    ('"C:\\Games\\Cuphead\\unins001.exe"', "an uninstaller"),
    ("Uninstall.exe", "an uninstaller"),
    ("UNINSTAL.EXE", "an uninstaller"),                     # an old 8.3 name
    ("uninstall_remidoki_e.exe", "an uninstaller"),
    ("Setup.exe", "an installer"),
    ("setup_bloodrayne_betrayal_1.0.exe", "an installer"),  # a GOG installer
    ("SetupReg.exe", "an installer"),
    ("SETUP.bat", "an installer"),
    ("setup64.exe", "an installer"),
    ("Installer.exe", "an installer"),
    ("INSTALL.EXE", "an installer"),
    ("InstallEOSServices.bat", "an installer"),
    (r"_CommonRedist\vcredist\2010\vcredist_x64.exe", "a runtime installer"),
    ("VC_redist.x64.exe", "a runtime installer"),
    ("DXSETUP.exe", "a runtime installer"),
    ("dxwebsetup.exe", "a runtime installer"),
    ("dotNetFx40_Full_x86_x64.exe", "a runtime installer"),
    ("redist_x64.exe", "a runtime installer"),
    ("UnityCrashHandler64.exe", "a crash handler"),
    ("crashpad_handler.exe", "a crash handler"),
    (r"Engine\Binaries\Win64\CrashReportClient.exe", "a crash handler"),
])
def test_programs_that_are_never_the_game(application, kind):
    assert not_games.program_kind(application) == kind
    assert not_games.program_reason(application).startswith(f"it runs {kind} (")


@pytest.mark.parametrize("application", [
    r"C:\Games\Magic The Gathering\MagicLauncher.exe",      # a real game's launcher
    "Launcher.exe",
    "OTMD_Launcher.exe",
    "GameSetup.exe",                # "setup" inside a name
    "MyGameInstaller.exe",
    "Installation01.exe",           # "install" starting a longer word
    "INSTALLATION.EXE",
    "Redistricting.exe",
    "Uninvited.exe",
    "RocketLauncherGame.exe",
    r"C:\Games\Setup Wizard\game.exe",   # only the file's name counts
    # Only ranked lower when a program is picked: a game can be started
    # through them, or its own program spelled the same way.
    "updater.exe",
    "helper.exe",
    "chromedriver.exe",
    "PatchQuest.exe",
    "Uplay.exe",
    "steam://rungameid/12345",
    "http://setup.example.com/",
    "",
])
def test_real_games_programs_still_run(application):
    assert not_games.program_kind(application) == ""
    assert not_games.program_reason(application) == ""


def test_the_reason_names_the_command_that_fixes_it():
    app = GAMES + r"\Bloodrayne Betrayal\unins000.exe"
    assert not_games.program_reason(app) == "it runs an uninstaller (unins000.exe) instead of the game"
    assert not_games.program_reason(app, system="PC Games", game="Bloodrayne Betrayal") == (
        UNINSTALLER[len("not a game: "):])
    # The other reasons are unchanged.
    assert not_games.program_reason(r"..\Tools\Restart Cabinet.bat", system="Toolkit", game="x") == (
        'it runs SpinDoctor\'s "Restart Cabinet" helper (Restart Cabinet.bat)')
    assert not_games.program_reason("shutdown.exe", "/r") == "it runs a power action (shutdown.exe /r)"


def test_one_list_of_programs_that_are_never_the_game():
    """The INI writer, audit's scan and the launch guard share one list."""
    for prefix in rocketlauncher.NOT_GAME_PROGRAMS:
        assert prefix in rocketlauncher._EXE_EXCLUSION_PREFIXES, prefix
        assert audit._JUNK_STEM_RE.match(prefix.upper() + "64"), prefix
    assert set(not_games._WHOLE_WORD) <= set(rocketlauncher.NOT_GAME_PROGRAMS)


def test_pc_games_are_told_apart_from_their_uninstallers(tmp_path):
    cfg = _cabinet(tmp_path)
    nag = not_games.NotGames(_RomLookup(Path(cfg.rocketlauncher_dir)))
    why = {name: nag.why("PC Games", name, name) for name, _app in PC_GAMES}
    assert why == {
        "Bloodrayne Betrayal": UNINSTALLER[len("not a game: "):],
        "Shoot Many Robots": ("it runs an uninstaller (unins000.exe) instead of the game; point it at the game's "
                              'own program with spindoctor pc-fix-exe "PC Games" "Shoot Many Robots"'),
        "Ape Out": ("it runs a crash handler (UnityCrashHandler64.exe) instead of the game; point it at the "
                    'game\'s own program with spindoctor pc-fix-exe "PC Games" "Ape Out"'),
        "Zeit 2": ("it runs an installer (Setup.exe) instead of the game; point it at the game's own "
                   'program with spindoctor pc-fix-exe "PC Games" "Zeit 2"'),
        "Magic The Gathering": "", "Installation 01": "", "Doom": "",
    }
    # Another wheel's entry that RocketLauncher starts with PC Games' settings
    # (Games.ini System=) is fixed there.
    _write(Path(cfg.rocketlauncher_dir) / "Settings" / "Favorites" / "Games.ini",
           "[Bloodrayne Betrayal]\nSystem=PC Games\n")
    assert nag.why("Favorites", "Bloodrayne Betrayal", "Bloodrayne Betrayal") == why["Bloodrayne Betrayal"]
    # Only a PCLauncher program counts: a console game named "Setup" is a game.
    assert nag.why("NES", "Setup", "Setup (USA)") == ""


# ─── generate-media record ───────────────────────────────────────────────────

def test_record_plans_none_of_them(tmp_path, home):
    cfg = _cabinet(tmp_path)
    plan = gamecapture.plan_capture(cfg, [genmedia.wheel_state(cfg, "PC Games")])
    assert sorted(g.game for g in plan.plan.games) == sorted(REAL) and plan.games == 3
    assert sorted(title for _wheel, title, _why in plan.not_games) == [
        "Ape Out", "Bloodrayne Betrayal", "Shoot Many Robots", "Zeit 2"]
    # Not when it is named, nor with --overwrite either.
    named = gamecapture.plan_capture(cfg, [genmedia.wheel_state(cfg, "PC Games")],
                                     patterns=["Bloodrayne Betrayal"], overwrite=True)
    assert named.games == 0
    assert [(wheel, title) for wheel, title, _why in named.not_games] == [("PC Games", "Bloodrayne Betrayal")]


def test_the_dry_run_says_it_isnt_a_game_and_how_to_fix_it(tmp_path, home):
    cfg = _cabinet(tmp_path)
    save_config(cfg)
    out = " ".join(CliRunner().invoke(cli, ["generate-media", "record", "-s", "PC Games",
                                            "-g", "Bloodrayne Betrayal", "-v"]).output.split())
    assert "0 game(s) to record." in out
    assert "1 wheel entry isn't a game, so it is never launched." in out
    assert f"PC Games > Bloodrayne Betrayal {UNINSTALLER}" in out


def test_a_recording_planned_by_an_older_version_skips_them_on_resume(tmp_path, home):
    cfg = _cabinet(tmp_path)
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    old = gametest.Plan(games=[gametest.PlannedGame("PC Games", name, name, emulator="PCLauncher")
                               for name, _app in PC_GAMES])
    gametest._write_csv(run_dir / "plan.csv", gametest.PLAN_FIELDS, gametest.plan_rows(old))
    plan = gamecapture.resumed_plan(cfg, run_dir, [genmedia.wheel_state(cfg, "PC Games")])
    assert sorted(g.game for g in plan.plan.to_launch) == sorted(REAL)


# ─── spindoctor test ─────────────────────────────────────────────────────────

def test_the_launch_tester_skips_them(tmp_path):
    cfg = _cabinet(tmp_path)
    plan = gametest.pick_games(cfg, systems=["PC Games"], all_games=True)
    assert sorted(g.game for g in plan.to_launch) == sorted(REAL)
    skipped = {g.game: g.reason for g in plan.games if not g.launch}
    assert skipped["Bloodrayne Betrayal"] == UNINSTALLER
    assert sorted(skipped) == ["Ape Out", "Bloodrayne Betrayal", "Shoot Many Robots", "Zeit 2"]
    for seed in range(5):   # random picks draw only from the games
        picked = gametest.pick_games(cfg, systems=["PC Games"], per_system=3, seed=seed).games
        assert sorted(g.game for g in picked) == sorted(REAL)
    again = gametest.recheck(cfg, [("PC Games", "Bloodrayne Betrayal"), ("PC Games", "Doom")])
    assert [g.game for g in again.to_launch] == ["Doom"]


def test_a_run_never_launches_one_whatever_its_plan_says(tmp_path, home):
    cfg = _cabinet(tmp_path)
    fake = FakeWindows(Path(cfg.rocketlauncher_dir), [GameBehaviour()])
    plan = gametest.Plan(games=[gametest.PlannedGame("PC Games", "Bloodrayne Betrayal", "Bloodrayne Betrayal",
                                                     emulator="PCLauncher"),
                                gametest.PlannedGame("NES", "Alpha")])
    settings = gametest.RunSettings(game_seconds=5, launch_timeout=20, close_timeout=5, cooldown=1)
    summary = gametest.run_plan(cfg, plan, settings, fake)
    assert summary.finished and summary.launched == 1
    assert [args[1:] for args in fake.launches if Path(args[0]).name.lower() == "rocketlauncher.exe"] == [
        ["NES", "Alpha"]]
    rows = {r["Game"]: r for r in gametest.read_csv(summary.run_dir / "results.csv")}
    assert rows["Bloodrayne Betrayal"]["Status"] == "SKIPPED"
    assert rows["Bloodrayne Betrayal"]["Reason"] == UNINSTALLER
