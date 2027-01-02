"""End-to-end smoke test for `spindoctor add-pc-system`.

Uses Click's CliRunner with a temp HOME so all writes (config.json,
HyperSpin XMLs, RocketLauncher INIs, PCLauncher INIs) land under
tmp_path.  Network calls (system-media fetch) are disabled with --no-system-media.
"""
from __future__ import annotations

import pytest
from click.testing import CliRunner

import spindoctor.config as config_mod
import spindoctor.matcher as matcher_mod
import spindoctor.pc_titles as pc_titles_mod
from spindoctor.cli import cli


@pytest.fixture
def cabinet(tmp_path, monkeypatch):
    """Set up a fake HyperSpin/RocketLauncher cabinet under tmp_path."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(config_mod, "CONFIG_DIR", home / ".spindoctor")
    monkeypatch.setattr(
        config_mod, "CONFIG_FILE", home / ".spindoctor" / "config.json",
    )
    monkeypatch.setattr(
        pc_titles_mod, "CACHE_DIR", home / ".spindoctor" / "pc_titles_cache",
    )
    monkeypatch.setattr(
        matcher_mod, "CACHE_DIR", home / ".spindoctor" / "match_cache",
    )
    monkeypatch.setattr(
        matcher_mod, "MEDIA_CACHE_DIR", home / ".spindoctor" / "media_pick_cache",
    )
    config_mod.reset_override_cache()

    roms = tmp_path / "roms"
    hs = tmp_path / "hyperspin"
    rl = tmp_path / "rocketlauncher"
    for d in (roms, hs / "Databases", hs / "Media", rl / "Settings"):
        d.mkdir(parents=True)

    # Drop a few PC games into roms/PC Games/.
    pc_dir = roms / "PC Games"
    pc_dir.mkdir()
    (pc_dir / "Cyberpunk 2077").mkdir()
    (pc_dir / "Cyberpunk 2077" / "bin").mkdir()
    (pc_dir / "Cyberpunk 2077" / "bin" / "launcher.exe").touch()
    (pc_dir / "Hades.lnk").touch()

    cfg = config_mod.Config(
        roms_dir=str(roms),
        hyperspin_dir=str(hs),
        rocketlauncher_dir=str(rl),
        emulators_dir=str(tmp_path / "emulators"),
    )
    config_mod.save_config(cfg)
    yield {"roms": roms, "hs": hs, "rl": rl, "home": home}
    config_mod.reset_override_cache()


def test_add_pc_system_writes_overrides_db_and_pclauncher_inis(
    cabinet, monkeypatch,
):
    # Accept all proposed titles (empty input).
    monkeypatch.setattr("builtins.input", lambda _prompt="": "")

    runner = CliRunner()
    result = runner.invoke(
        cli,
        [
            "add-pc-system", "PC Games",
            "--no-system-media",
            "--no-game-media",
            "--apply",
        ],
        catch_exceptions=False,
    )
    assert result.exit_code == 0, result.output

    # 1. Config gained the override entry with PC defaults.
    cfg = config_mod.load_config()
    entry = cfg.system_overrides["PC Games"]
    assert entry["recursive_scan"] is True
    assert entry["title_strategy"] == "smart"
    assert entry["emulator"] == "PCLauncher"
    assert ".exe" in entry["rom_extensions"]

    # 2. Main Menu got the system tile.
    main_menu = cabinet["hs"] / "Databases" / "Main Menu" / "Main Menu.xml"
    assert main_menu.exists()
    assert "PC Games" in main_menu.read_text(encoding="utf-8")

    # 3. Per-system DB written with the *derived* titles, not filenames.
    sys_db = cabinet["hs"] / "Databases" / "PC Games" / "PC Games.xml"
    assert sys_db.exists()
    body = sys_db.read_text(encoding="utf-8")
    assert 'name="Cyberpunk 2077"' in body
    assert 'name="Hades"' in body
    assert 'name="launcher"' not in body  # bare exe filename must NOT leak

    # 4. PCLauncher INIs written under Modules/PCLauncher/PC Games/.
    pcl_dir = cabinet["rl"] / "Modules" / "PCLauncher" / "PC Games"
    cyber_ini = pcl_dir / "Cyberpunk 2077.ini"
    hades_ini = pcl_dir / "Hades.ini"
    assert cyber_ini.exists()
    assert hades_ini.exists()
    assert "launcher.exe" in cyber_ini.read_text(encoding="utf-8")
    assert "Hades.lnk" in hades_ini.read_text(encoding="utf-8")

    # 5. HyperSpin Settings/<System>.ini written so the wheel opens without
    #    "Cannot find PC Games.ini".
    hs_settings = cabinet["hs"] / "Settings" / "PC Games.ini"
    assert hs_settings.exists(), "HyperSpin Settings INI was not created"
    assert "hyperlaunch=true" in hs_settings.read_text(encoding="utf-8")

    # 6. Console-level default.zip theme installed so games without their own
    #    theme still render.
    default_zip = cabinet["hs"] / "Media" / "PC Games" / "Themes" / "default.zip"
    assert default_zip.exists(), "default console theme was not installed"


def test_add_pc_system_dry_run_writes_nothing(cabinet):
    """Default invocation (no --apply) is a dry-run preview."""
    runner = CliRunner()
    result = runner.invoke(
        cli,
        [
            "add-pc-system", "PC Games",
            "--no-system-media",
            "--no-game-media",
            "--no-rename",
        ],
        catch_exceptions=False,
    )
    assert result.exit_code == 0, result.output

    # No override persisted, no DB, no INIs.
    cfg = config_mod.load_config()
    assert "PC Games" not in cfg.system_overrides
    assert not (cabinet["hs"] / "Databases" / "PC Games" / "PC Games.xml").exists()
    assert not (cabinet["rl"] / "Modules" / "PCLauncher" / "PC Games").exists()


def test_add_pc_system_no_rename_accepts_proposals(cabinet):
    runner = CliRunner()
    result = runner.invoke(
        cli,
        [
            "add-pc-system", "PC Games",
            "--no-system-media",
            "--no-game-media",
            "--no-rename",
            "--apply",
        ],
        catch_exceptions=False,
    )
    assert result.exit_code == 0, result.output

    sys_db = cabinet["hs"] / "Databases" / "PC Games" / "PC Games.xml"
    assert sys_db.exists()
    body = sys_db.read_text(encoding="utf-8")
    assert 'name="Cyberpunk 2077"' in body
    assert 'name="Hades"' in body


def test_add_pc_system_removes_stale_games(cabinet, monkeypatch):
    """Re-running with --remove-missing takes an uninstalled game off the wheel, with its INI."""
    monkeypatch.setattr("builtins.input", lambda _prompt="": "")

    runner = CliRunner()

    # First run: bootstrap with Cyberpunk 2077 + Hades.
    result = runner.invoke(
        cli,
        [
            "add-pc-system", "PC Games",
            "--no-system-media",
            "--no-game-media",
            "--apply",
        ],
        catch_exceptions=False,
    )
    assert result.exit_code == 0, result.output

    pcl_dir = cabinet["rl"] / "Modules" / "PCLauncher" / "PC Games"
    assert (pcl_dir / "Cyberpunk 2077.ini").exists()
    assert (pcl_dir / "Hades.ini").exists()

    # Simulate uninstalling Cyberpunk 2077 by removing its folder.
    import shutil
    shutil.rmtree(cabinet["roms"] / "PC Games" / "Cyberpunk 2077")

    # Second run: should remove Cyberpunk 2077 from the DB and delete its INI.
    result = runner.invoke(
        cli,
        [
            "add-pc-system", "PC Games",
            "--no-system-media",
            "--no-game-media",
            "--no-interactive",
            "--remove-missing",
            "--apply",
        ],
        catch_exceptions=False,
    )
    assert result.exit_code == 0, result.output

    sys_db = cabinet["hs"] / "Databases" / "PC Games" / "PC Games.xml"
    body = sys_db.read_text(encoding="utf-8")
    assert 'name="Cyberpunk 2077"' not in body, "stale XML entry not removed"
    assert 'name="Hades"' in body, "Hades should still be present"

    assert not (pcl_dir / "Cyberpunk 2077.ini").exists(), "stale INI not deleted"
    assert (pcl_dir / "Hades.ini").exists(), "Hades INI should still be present"


@pytest.mark.parametrize("layout", ["flat", "folder"])
@pytest.mark.parametrize("emulator", ["PCLauncher", "pclauncher", "RetroArch", ""])
def test_systems_pc_only_json_uses_configured_emulator(cabinet, layout, emulator):
    import json

    settings = cabinet["rl"] / "Settings"
    if layout == "flat":
        ini = settings / "PC Games.ini"
        section = "Settings"
    else:
        ini = settings / "PC Games" / "Emulators.ini"
        ini.parent.mkdir()
        section = "ROMS"
    ini.write_text(f"[{section}]\nDefault_Emulator={emulator}\n", encoding="utf-8")
    before = {p: p.read_bytes() for p in cabinet["roms"].parent.rglob("*") if p.is_file()}
    result = CliRunner().invoke(cli, ["systems", "--pc-only", "--json"], catch_exceptions=False)
    assert result.exit_code == 0, result.output
    assert json.loads(result.output) == (["PC Games"] if emulator.lower() == "pclauncher" else [])
    assert before == {p: p.read_bytes() for p in cabinet["roms"].parent.rglob("*") if p.is_file()}


def test_systems_json_includes_unconfigured_wheels(cabinet):
    import json

    result = CliRunner().invoke(cli, ["systems", "--json"], catch_exceptions=False)
    assert result.exit_code == 0, result.output
    assert json.loads(result.output) == ["PC Games"]
    result = CliRunner().invoke(cli, ["systems", "--pc-only"], catch_exceptions=False)
    assert result.exit_code == 0
    assert "No systems found" in result.output


def test_systems_pc_only_without_rocketlauncher_does_not_scan_working_directory(cabinet, monkeypatch):
    cfg = config_mod.load_config()
    cfg.rocketlauncher_dir = ""
    config_mod.save_config(cfg)
    monkeypatch.chdir(cabinet["rl"])
    (cabinet["rl"] / "Settings" / "PC Games.ini").write_text(
        "[Settings]\nDefault_Emulator=PCLauncher\n", encoding="utf-8",
    )
    result = CliRunner().invoke(cli, ["systems", "--pc-only", "--json"], catch_exceptions=False)
    assert result.exit_code == 0, result.output
    assert result.output.strip() == "[]"


@pytest.mark.parametrize("layout", ["flat", "folder"])
@pytest.mark.parametrize("apply", [False, True])
def test_add_pc_system_rejects_existing_rom_wheel_without_writes(cabinet, layout, apply):
    settings = cabinet["rl"] / "Settings"
    if layout == "flat":
        ini = settings / "PC Games.ini"
        section = "Settings"
    else:
        ini = settings / "PC Games" / "Emulators.ini"
        ini.parent.mkdir()
        section = "ROMS"
    ini.write_text(f"[{section}]\nDefault_Emulator=RetroArch\n", encoding="utf-8")
    root = cabinet["roms"].parent
    before = {p: p.read_bytes() for p in root.rglob("*") if p.is_file()}
    args = ["add-pc-system", "PC Games", "--no-system-media", "--no-game-media", "--no-interactive"]
    result = CliRunner().invoke(cli, args + (["--apply"] if apply else []), catch_exceptions=False)
    assert result.exit_code == 1, result.output
    assert "isn't a PC system" in result.output
    assert "update-db" in result.output
    assert before == {p: p.read_bytes() for p in root.rglob("*") if p.is_file()}


def test_no_interactive_covers_the_media_fetch_too(cabinet, monkeypatch):
    """``fetch-media`` asks about doubtful matches unless told not to."""
    from spindoctor import scraper
    from spindoctor.scraper import GameMetadata

    class Doubtful:
        def fetch_with_search(self, name, system, threshold=0.8):
            return [GameMetadata(name="Something else", source_id="1", match_score=.3)]

    monkeypatch.setattr(scraper, "build_client", lambda *_a, **_k: Doubtful())
    monkeypatch.setattr("builtins.input", lambda *_a: pytest.fail("--no-interactive must not prompt"))

    result = CliRunner().invoke(cli, ["add-pc-system", "PC Games", "--no-system-media",
                                      "--no-interactive", "--apply"])

    assert result.exit_code == 0, result.output
    assert "Something else (30%)" in result.output


@pytest.mark.parametrize("known", [False, True])
def test_a_new_rom_system_names_the_step_that_is_left(cabinet, known):
    if known:
        (cabinet["rl"] / "Settings" / "NES").mkdir()
        (cabinet["rl"] / "Settings" / "NES" / "Emulators.ini").write_text(
            "[ROMS]\nDefault_Emulator=RetroArch\n", encoding="utf-8")
    result = CliRunner().invoke(
        cli, ["add-system", "NES", "--no-system-media", "--no-game-media", "--apply"], catch_exceptions=False)
    assert result.exit_code == 0
    command = 'spindoctor generate-config --system "NES" --no-main-menu --apply'
    assert (command in result.output and "GUI: Migration > Fix paths" in result.output) is not known


@pytest.mark.parametrize("apply", [[], ["--apply"]])
def test_an_empty_pc_system_names_the_step_that_is_left(cabinet, apply):
    (cabinet["roms"] / "Indie Games").mkdir()
    result = CliRunner().invoke(
        cli, ["add-pc-system", "Indie Games", "--no-system-media", "--no-interactive", *apply], catch_exceptions=False)
    assert "RocketLauncher settings the system needs" in " ".join(result.output.split())
    # Not add-system's: generate-config would make it a RetroArch system in a preview.
    assert "generate-config" not in result.output


@pytest.mark.parametrize("args", [
    ["mainmenu", "add", "Main Menu", "--apply"],
    ["add-system", "main menu", "--no-system-media", "--no-game-media", "--apply"],
    ["add-pc-system", "Main Menu", "--no-system-media", "--no-interactive", "--apply"],
])
def test_the_main_menu_does_not_go_on_itself(cabinet, args):
    menu = cabinet["hs"] / "Databases" / "Main Menu" / "Main Menu.xml"
    menu.parent.mkdir()
    menu.write_text('<menu><game name="NES"/></menu>', encoding="utf-8")
    result = CliRunner().invoke(cli, args)
    assert result.exit_code == 1 and "Main Menu" in result.output
    assert menu.read_text(encoding="utf-8") == '<menu><game name="NES"/></menu>'
