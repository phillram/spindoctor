"""Tests for spindoctor.health — the `doctor` command's check pipeline.

Each ``check_*`` is exercised in isolation, with disk fixtures that
mirror what a real cabinet would look like in OK / WARN / FAIL states.
Critically, the ``--fix`` path on ``check_match_cache`` is covered: it
mutates files on disk and the previous baseline had no test for it.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from spindoctor import health
from spindoctor.config import Config
from tests.test_videoflags import MAIN, mp4


def _mk_cabinet(tmp_path):
    roms = tmp_path / "roms"
    hs = tmp_path / "hs"
    (roms / "NES").mkdir(parents=True)
    (hs / "Databases" / "NES").mkdir(parents=True)
    (hs / "Media" / "NES").mkdir(parents=True)
    return Config(roms_dir=str(roms), hyperspin_dir=str(hs))


# ─── check_paths ─────────────────────────────────────────────────────────────


def test_check_paths_fails_when_required_missing(tmp_path):
    cfg = Config()
    result = health.check_paths(cfg)
    assert result.status == health.Status.FAIL
    statuses = {c.name: c.status for c in result.children}
    assert statuses["roms_dir"] == health.Status.FAIL
    assert statuses["hyperspin_dir"] == health.Status.FAIL


def test_check_paths_requires_the_folders_setup_requires(tmp_path):
    from spindoctor.cli import _INIT_FIELDS
    from spindoctor.gui import _SETUP_FIELDS

    statuses = {c.name: c.status for c in health.check_paths(_mk_cabinet(tmp_path)).children}
    required = {name for name, status in statuses.items() if status == health.Status.FAIL}
    assert required == {"emulators_dir", "rocketlauncher_dir"}
    assert statuses["ledblinky_dir"] == health.Status.WARN
    for fields in (_INIT_FIELDS, _SETUP_FIELDS):
        assert {f[0] for f in fields if not f[-1]} == required | {"roms_dir", "hyperspin_dir"}


def test_check_paths_ok_when_everything_configured(tmp_path):
    cfg = _mk_cabinet(tmp_path)
    for opt in ("rocketlauncher_dir", "emulators_dir", "ledblinky_dir"):
        d = tmp_path / opt
        d.mkdir()
        setattr(cfg, opt, str(d))
    assert health.check_paths(cfg).status == health.Status.OK


def test_check_paths_flags_file_at_directory_slot(tmp_path):
    cfg = _mk_cabinet(tmp_path)
    bogus = tmp_path / "rocketlauncher.exe"
    bogus.write_bytes(b"x")
    cfg.rocketlauncher_dir = str(bogus)
    result = health.check_paths(cfg)
    detail = {c.name: c for c in result.children}["rocketlauncher_dir"]
    assert detail.status == health.Status.FAIL
    assert "is a file, not a folder" in detail.detail


# ─── check_binaries ──────────────────────────────────────────────────────────


def test_check_binaries_fails_when_mame_path_invalid(tmp_path):
    cfg = _mk_cabinet(tmp_path)
    cfg.mame_executable = str(tmp_path / "missing-mame")
    result = health.check_binaries(cfg)
    by_name = {c.name: c for c in result.children}
    assert by_name["mame_executable"].status == health.Status.FAIL


def test_check_binaries_says_where_a_mame_without_a_folder_is(tmp_path, monkeypatch):
    """It was "does not exist" even when PATH has it, or the Emulators folder."""
    def found(executable="mame.exe"):
        cfg.mame_executable = executable
        return {c.name: c for c in health.check_binaries(cfg).children}["mame_executable"]

    cfg = _mk_cabinet(tmp_path)
    cfg.emulators_dir = str(tmp_path / "Emulators")
    exe = tmp_path / "Emulators" / "MAME" / "mame.exe"
    exe.parent.mkdir(parents=True)
    exe.write_bytes(b"MZ")
    monkeypatch.setattr(health.shutil, "which", lambda name: None)
    for name in ("mame.exe", "mame"):
        check = found(name)
        assert check.status == health.Status.FAIL and f"There is one at {exe}" in check.detail
        assert check.fix == f'spindoctor config set mame_executable "{exe}"'
    exe.unlink()
    assert "There is one" not in found().detail
    monkeypatch.setattr(health.shutil, "which", lambda name: f"/programs/{name}")
    check = found()
    assert check.status == health.Status.OK and "/programs/mame.exe" in check.detail


def test_check_binaries_warns_when_mame_unconfigured(tmp_path):
    cfg = _mk_cabinet(tmp_path)
    by_name = {c.name: c for c in health.check_binaries(cfg).children}
    assert by_name["mame_executable"].status == health.Status.WARN


# ─── check_lxml & soft deps ──────────────────────────────────────────────────


def test_check_lxml_returns_either_ok_or_warn():
    """Status depends on whether lxml is installed in the test env;
    the function itself shouldn't raise either way."""
    result = health.check_lxml()
    assert result.status in (health.Status.OK, health.Status.WARN)


def test_check_archive_support_runs_without_crashing():
    parent = health.check_archive_support()
    assert parent.name == "Archive support"
    assert {c.name for c in parent.children} == {".zip", ".7z", ".rar", ".gz", ".chd"}


def test_check_preview_support_runs_without_crashing():
    result = health.check_preview_support()
    assert result.name == "Preview support"
    assert result.status in (health.Status.OK, health.Status.WARN)


# ─── check_databases ─────────────────────────────────────────────────────────


def test_check_databases_skips_when_hyperspin_missing(tmp_path):
    cfg = Config()
    result = health.check_databases(cfg)
    assert result.status == health.Status.INFO


def test_check_databases_ok_with_valid_xml(tmp_path):
    cfg = _mk_cabinet(tmp_path)
    xml = cfg.databases_dir / "NES" / "NES.xml"
    xml.write_text(
        '<?xml version="1.0"?><menu><game name="Mario"/></menu>',
        encoding="utf-8",
    )
    result = health.check_databases(cfg)
    assert result.status == health.Status.OK
    statuses = {c.name: c.status for c in result.children}
    assert statuses["NES"] == health.Status.OK


def test_check_databases_fails_with_broken_xml(tmp_path):
    cfg = _mk_cabinet(tmp_path)
    xml = cfg.databases_dir / "NES" / "NES.xml"
    xml.write_text("<menu><game", encoding="utf-8")  # truncated
    result = health.check_databases(cfg)
    assert result.status == health.Status.FAIL


def test_check_databases_does_not_crash_on_non_valueerror(tmp_path, monkeypatch):
    """doctor must never crash: a PermissionError/OSError from a locked file
    becomes one FAIL row, not an exception out of the whole command."""
    cfg = _mk_cabinet(tmp_path)
    (cfg.databases_dir / "NES" / "NES.xml").write_text(
        '<menu><game name="Mario"/></menu>', encoding="utf-8")

    def _boom(*a, **k):
        raise PermissionError("file is locked by HyperSpin")

    monkeypatch.setattr(health, "read_games", _boom)
    result = health.check_databases(cfg)  # must not raise
    assert result.status == health.Status.FAIL
    assert "PermissionError" in result.children[0].detail


def test_check_databases_warns_on_empty_db(tmp_path):
    cfg = _mk_cabinet(tmp_path)
    (cfg.databases_dir / "NES" / "NES.xml").write_text(
        "<menu></menu>", encoding="utf-8")  # parses, but zero games
    result = health.check_databases(cfg)
    assert result.status == health.Status.WARN
    assert "empty" in {c.name: c for c in result.children}["NES"].detail


def test_check_match_cache_skips_when_roms_dir_unset(tmp_path, isolated_match_cache):
    cfg = _mk_cabinet(tmp_path)
    cfg.roms_dir = ""
    (isolated_match_cache / "NES.json").write_text('{"Mario": {}}', encoding="utf-8")
    result = health.check_match_cache(cfg, fix=True, fixes_applied=[])
    assert result.status == health.Status.INFO
    # Cache must be untouched (not wiped as "all stale").
    assert (isolated_match_cache / "NES.json").exists()


def test_check_match_cache_case_insensitive_rom_match(tmp_path, isolated_match_cache):
    """A re-cased ROM (mario.zip vs cached 'Mario') is not stale on NTFS."""
    cfg = _mk_cabinet(tmp_path)
    (tmp_path / "roms" / "NES" / "mario.zip").write_bytes(b"x")
    (isolated_match_cache / "NES.json").write_text('{"Mario": {}}', encoding="utf-8")
    result = health.check_match_cache(cfg, fix=False, fixes_applied=[])
    assert result.status == health.Status.OK


# ─── check_match_cache (read + --fix paths) ──────────────────────────────────


@pytest.fixture
def isolated_match_cache(tmp_path, monkeypatch):
    """Point the matcher cache at a tmp dir so writes don't touch ~/."""
    cache = tmp_path / "matcher-cache"
    cache.mkdir()
    from spindoctor import matcher
    monkeypatch.setattr(matcher, "CACHE_DIR", cache)
    return cache


def test_check_match_cache_ok_when_no_cache_dir(tmp_path, monkeypatch):
    from spindoctor import matcher
    monkeypatch.setattr(matcher, "CACHE_DIR", tmp_path / "no-such")
    cfg = _mk_cabinet(tmp_path)
    fixes: list[str] = []
    result = health.check_match_cache(cfg, fix=False, fixes_applied=fixes)
    assert result.status == health.Status.OK
    assert "no cache" in result.detail
    assert fixes == []


def test_check_match_cache_warns_about_stale_entries(tmp_path, isolated_match_cache):
    cfg = _mk_cabinet(tmp_path)
    # Match cache claims three ROMs; only one actually exists on disk.
    (cfg.roms_dir + "/NES" + "/Mario.zip")  # purely to document intent
    rom_dir = tmp_path / "roms" / "NES"
    (rom_dir / "Mario.zip").write_bytes(b"x")
    cache_file = isolated_match_cache / "NES.json"
    cache_file.write_text(json.dumps({
        "Mario": {"matched": True},
        "DeletedGame1": {"matched": True},
        "DeletedGame2": {"matched": True},
    }), encoding="utf-8")
    fixes: list[str] = []
    result = health.check_match_cache(cfg, fix=False, fixes_applied=fixes)
    assert result.status == health.Status.WARN
    assert "2 stale entries" in result.detail
    # Without --fix, the cache file must remain untouched.
    assert set(json.loads(cache_file.read_text())) == {"Mario", "DeletedGame1", "DeletedGame2"}
    assert fixes == []


def test_check_match_cache_fix_prunes_stale_entries(tmp_path, isolated_match_cache):
    cfg = _mk_cabinet(tmp_path)
    rom_dir = tmp_path / "roms" / "NES"
    (rom_dir / "Mario.zip").write_bytes(b"x")
    cache_file = isolated_match_cache / "NES.json"
    cache_file.write_text(json.dumps({
        "Mario": {"m": True},
        "Gone": {"m": True},
    }), encoding="utf-8")
    fixes: list[str] = []
    result = health.check_match_cache(cfg, fix=True, fixes_applied=fixes)
    assert result.status == health.Status.OK
    assert set(json.loads(cache_file.read_text())) == {"Mario"}
    assert any("pruned 1" in m for m in fixes)


def _cabinet_with_roms_elsewhere(tmp_path, *folders):
    """The NES wheel lists Mario; RocketLauncher looks for its ROMs in *folders*."""
    cfg = _mk_cabinet(tmp_path)
    (cfg.databases_dir / "NES" / "NES.xml").write_text(
        '<menu><game name="Mario"><description>Mario</description></game></menu>', encoding="utf-8")
    settings = tmp_path / "RocketLauncher" / "Settings"
    (settings / "NES").mkdir(parents=True)
    (settings / "NES" / "Emulators.ini").write_text(
        f"[ROMS]\nRom_Path={'|'.join(str(f) for f in folders)}\nDefault_Emulator=RetroArch\n", encoding="utf-8")
    (settings / "Global Emulators.ini").write_text("[RetroArch]\nRom_Extension=zip\n", encoding="utf-8")
    cfg.rocketlauncher_dir = str(tmp_path / "RocketLauncher")
    return cfg


def test_match_cache_fix_keeps_choices_for_roms_outside_roms_dir(tmp_path, isolated_match_cache):
    from spindoctor.matcher import SKIP_SENTINEL
    games = tmp_path / "other drive" / "NES"
    games.mkdir(parents=True)
    (games / "Zelda.zip").write_bytes(b"x")
    cfg = _cabinet_with_roms_elsewhere(tmp_path, games)
    cache_file = isolated_match_cache / "NES.json"
    # Mario is on the wheel but has no ROM yet: fetch-meta still uses its choice.
    cache_file.write_text(json.dumps({"Mario": "12", "zelda": SKIP_SENTINEL, "Gone": "7"}), encoding="utf-8")
    result = health.check_match_cache(cfg, fix=True, fixes_applied=[])
    assert json.loads(cache_file.read_text()) == {"Mario": "12", "zelda": SKIP_SENTINEL}
    assert result.status == health.Status.OK and "pruned 1" in result.detail


@pytest.mark.parametrize("gone", ["rom folder", "one of two rom folders", "RocketLauncher", "databases", "database"])
def test_match_cache_fix_keeps_everything_when_a_drive_is_unplugged(tmp_path, isolated_match_cache, gone):
    games, more = tmp_path / "drive" / "NES", tmp_path / "drive 2" / "NES"
    for folder in (games, more):
        folder.mkdir(parents=True)
    cfg = _cabinet_with_roms_elsewhere(tmp_path, games, *([more] if gone == "one of two rom folders" else []))
    if gone == "rom folder":
        games.rmdir()
    elif gone == "one of two rom folders":
        more.rmdir()
    elif gone == "RocketLauncher":
        cfg.rocketlauncher_dir = str(tmp_path / "unplugged")
    elif gone == "databases":
        cfg.hyperspin_dir = str(tmp_path / "unplugged")
    else:
        (cfg.databases_dir / "NES" / "NES.xml").write_bytes(b"<menu><game na")
    cache_file = isolated_match_cache / "NES.json"
    saved = json.dumps({"Zelda": "12", "Tetris": "__skip__"})
    cache_file.write_text(saved, encoding="utf-8")
    fixes: list[str] = []
    result = health.check_match_cache(cfg, fix=True, fixes_applied=fixes)
    assert cache_file.read_text() == saved and fixes == []
    assert result.status == health.Status.INFO and "kept every choice for NES" in result.detail


def test_check_match_cache_reports_unparseable_files(tmp_path, isolated_match_cache):
    cfg = _mk_cabinet(tmp_path)
    bad = isolated_match_cache / "Broken.json"
    bad.write_text("{not json", encoding="utf-8")
    fixes: list[str] = []
    # Corrupt cache files must now surface as WARN so the user knows about them.
    result = health.check_match_cache(cfg, fix=True, fixes_applied=fixes)
    assert result.status == health.Status.WARN
    assert "Broken.json" in result.detail


# ─── check_global_emulators ──────────────────────────────────────────────────


def test_check_global_emulators_skips_without_rocketlauncher(tmp_path):
    cfg = _mk_cabinet(tmp_path)
    result = health.check_global_emulators(cfg, fix=False, fixes_applied=[])
    assert result.status == health.Status.INFO


def test_check_global_emulators_ok_when_file_present(tmp_path):
    cfg = _mk_cabinet(tmp_path)
    rl = tmp_path / "RocketLauncher"
    (rl / "Settings").mkdir(parents=True)
    (rl / "Settings" / "Global Emulators.ini").write_text("[ZSNES]\n", encoding="utf-8")
    cfg.rocketlauncher_dir = str(rl)
    result = health.check_global_emulators(cfg, fix=False, fixes_applied=[])
    assert result.status == health.Status.OK


def test_check_global_emulators_warns_when_missing(tmp_path):
    cfg = _mk_cabinet(tmp_path)
    rl = tmp_path / "RocketLauncher"
    (rl / "Settings").mkdir(parents=True)
    cfg.rocketlauncher_dir = str(rl)
    result = health.check_global_emulators(cfg, fix=False, fixes_applied=[])
    assert result.status == health.Status.WARN


# ─── check_ledblinky ─────────────────────────────────────────────────────────


def test_check_ledblinky_info_when_unconfigured(tmp_path):
    cfg = _mk_cabinet(tmp_path)
    assert health.check_ledblinky(cfg).status == health.Status.INFO


def test_check_ledblinky_warns_on_missing_files(tmp_path):
    cfg = _mk_cabinet(tmp_path)
    led = tmp_path / "led"
    led.mkdir()
    cfg.ledblinky_dir = str(led)
    result = health.check_ledblinky(cfg)
    assert result.status == health.Status.WARN
    from spindoctor.ledblinky import (
        COLOR_RGB_NAME, COLORS_INI_NAME, CONTROLS_INI_NAME,
    )
    statuses = {c.name: c.status for c in result.children}
    assert statuses[CONTROLS_INI_NAME] == health.Status.WARN
    assert statuses[COLORS_INI_NAME] == health.Status.WARN
    assert statuses[COLOR_RGB_NAME] == health.Status.WARN


def _ledblinky_cabinet(tmp_path):
    """Cabinet with a LEDBlinky dir whose three core files all parse OK."""
    cfg = _mk_cabinet(tmp_path)
    led = tmp_path / "led"
    led.mkdir()
    cfg.ledblinky_dir = str(led)
    from spindoctor.ledblinky import (
        COLOR_RGB_NAME, COLORS_INI_NAME, CONTROLS_INI_NAME,
    )
    (led / CONTROLS_INI_NAME).write_text("[pacman]\nP1_JOYSTICK=Red\n", encoding="utf-8")
    (led / COLORS_INI_NAME).write_text("[pacman]\nP1_JOYSTICK=Red\n", encoding="utf-8")
    (led / COLOR_RGB_NAME).write_text("[Colors]\nRed=48,0,0\n", encoding="utf-8")
    return cfg, led


def test_ledblinky_ok_when_no_search_conflicts(tmp_path):
    cfg, led = _ledblinky_cabinet(tmp_path)
    result = health.check_ledblinky(cfg)
    assert result.status == health.Status.OK
    assert _sub(result, "Search/Genre/Favorites").status == health.Status.OK


def test_ledblinky_warns_on_search_menu_crash_hook(tmp_path):
    cfg, led = _ledblinky_cabinet(tmp_path)
    # HyperSpin Search menu Settings.ini carrying a LedBlinky process hook —
    # the documented Search-crash trigger.
    from pathlib import Path
    menu_ini = Path(cfg.hyperspin_dir) / "Menu" / "Search" / "Settings.ini"
    menu_ini.parent.mkdir(parents=True)
    menu_ini.write_text(
        "[Settings]\nStart_Hyperspin_Process=C:\\LEDBlinky\\LEDBlinky.exe\n",
        encoding="utf-8")
    result = health.check_ledblinky(cfg)
    assert result.status == health.Status.WARN
    search = _sub(result, "Search/Genre/Favorites")
    assert search.status == health.Status.WARN
    assert "Search" in search.detail
    assert "ledblinky fix" in search.fix


def test_ledblinky_warns_on_missing_color_rgb(tmp_path):
    cfg, led = _ledblinky_cabinet(tmp_path)
    from spindoctor.ledblinky import COLOR_RGB_NAME
    (led / COLOR_RGB_NAME).unlink()
    result = health.check_ledblinky(cfg)
    assert _sub(result, COLOR_RGB_NAME).status == health.Status.WARN


# ─── check_api_creds ─────────────────────────────────────────────────────────


def test_check_api_creds_info_when_blank(tmp_path):
    cfg = _mk_cabinet(tmp_path)
    parent = health.check_api_creds(cfg)
    statuses = {c.name: c.status for c in parent.children}
    assert statuses["ScreenScraper"] == health.Status.INFO
    assert statuses["TheGamesDB"] == health.Status.INFO


def test_check_api_creds_reports_configured_credentials(tmp_path):
    cfg = _mk_cabinet(tmp_path)
    cfg.screenscraper_user = "u"
    cfg.screenscraper_pass = "p"
    # An issued developer pair: the bundled placeholder is a WARN
    # (tests/test_screenscraper_devid_help.py).
    cfg.screenscraper_devid = "issued-dev-id"
    cfg.screenscraper_devpassword = "issued-dev-password"
    cfg.thegamesdb_key = "abc"
    parent = health.check_api_creds(cfg)
    statuses = {c.name: c.status for c in parent.children}
    assert statuses["ScreenScraper"] == health.Status.OK
    assert statuses["TheGamesDB"] == health.Status.OK


# ─── check_media_skeletons (read + --fix) ────────────────────────────────────


def test_check_media_skeletons_info_when_missing_subfolders(tmp_path):
    cfg = _mk_cabinet(tmp_path)
    fixes: list[str] = []
    result = health.check_media_skeletons(cfg, fix=False, fixes_applied=fixes)
    assert result.status == health.Status.INFO
    assert "subfolders not created" in result.detail
    assert fixes == []


def test_check_media_skeletons_fix_creates_folders(tmp_path):
    cfg = _mk_cabinet(tmp_path)
    fixes: list[str] = []
    result = health.check_media_skeletons(cfg, fix=True, fixes_applied=fixes)
    assert result.status == health.Status.OK
    # Every expected leaf must now exist.
    for parts in (("Images", "Wheel"), ("Images", "Backgrounds"),
                  ("Video",), ("Sound",), ("Themes",)):
        assert (cfg.media_dir / "NES" / "/".join(parts)).exists()
    assert any("media subfolder" in m for m in fixes)


# ─── check_wheel_wiring (read + --fix) ───────────────────────────────────────


def _seed_main_menu(cfg, *names, extra_xml=""):
    """Write Main Menu.xml under the cabinet's hyperspin_dir."""
    mm = cfg.databases_dir / "Main Menu" / "Main Menu.xml"
    mm.parent.mkdir(parents=True, exist_ok=True)
    games = "".join(f'<game name="{n}"/>' for n in names)
    mm.write_text(f"<menu>{games}{extra_xml}</menu>", encoding="utf-8")
    return mm


def _wheel_node(parent, name):
    return next((c for c in parent.children if c.name == name), None)


def _sub(node, name):
    return next((c for c in node.children if c.name == name), None)


def test_wheel_wiring_skips_without_hyperspin(tmp_path):
    cfg = Config()
    result = health.check_wheel_wiring(cfg, fix=False, fixes_applied=[])
    assert result.status == health.Status.INFO


def test_wheel_wiring_info_when_no_main_menu(tmp_path):
    cfg = _mk_cabinet(tmp_path)
    result = health.check_wheel_wiring(cfg, fix=False, fixes_applied=[])
    assert result.status == health.Status.INFO


def test_wheel_wiring_warns_on_missing_settings_ini(tmp_path):
    """The exact bug: a wheel on the Main Menu with no HyperSpin Settings INI."""
    cfg = _mk_cabinet(tmp_path)
    _seed_main_menu(cfg, "Recompiled")
    result = health.check_wheel_wiring(cfg, fix=False, fixes_applied=[])
    assert result.status == health.Status.WARN
    node = _wheel_node(result, "Recompiled")
    ini_check = _sub(node, "HyperSpin settings INI")
    assert ini_check.status == health.Status.WARN
    assert "Cannot find Recompiled.ini" in ini_check.detail
    assert "mainmenu add" in ini_check.fix


def test_wheel_wiring_excludes_search_entry(tmp_path):
    cfg = _mk_cabinet(tmp_path)
    _seed_main_menu(cfg, "Recompiled", extra_xml='<game name="Search" exe="true"/>')
    result = health.check_wheel_wiring(cfg, fix=False, fixes_applied=[])
    assert _wheel_node(result, "Search") is None
    assert _wheel_node(result, "Recompiled") is not None


def test_wheel_wiring_fix_writes_settings_ini_and_theme(tmp_path):
    cfg = _mk_cabinet(tmp_path)
    _seed_main_menu(cfg, "Recompiled")
    fixes: list[str] = []
    result = health.check_wheel_wiring(cfg, fix=True, fixes_applied=fixes)

    ini = cfg.hyperspin_dir + "/Settings/Recompiled.ini"
    from pathlib import Path
    assert Path(ini).exists()
    assert "hyperlaunch=true" in Path(ini).read_text(encoding="utf-8")
    default_zip = Path(cfg.media_dir) / "Recompiled" / "Themes" / "default.zip"
    assert default_zip.exists()
    assert any("Settings/Recompiled.ini" in m for m in fixes)
    # Recompiled is synthetic → emulator sub-check is OK, so the node clears.
    node = _wheel_node(result, "Recompiled")
    assert _sub(node, "HyperSpin settings INI").status == health.Status.OK


def test_wheel_wiring_warns_on_missing_emulator_for_console(tmp_path):
    """A non-synthetic wheel with a Settings INI + theme but no emulator mapping
    still warns, because its games can't launch."""
    cfg = _mk_cabinet(tmp_path)
    rl = tmp_path / "RocketLauncher"
    (rl / "Settings").mkdir(parents=True)
    cfg.rocketlauncher_dir = str(rl)
    _seed_main_menu(cfg, "Dreamcast")
    # Give Dreamcast its Settings INI + theme so only the emulator is missing.
    (cfg.hyperspin_dir + "/Settings")  # noqa
    from pathlib import Path
    ini = Path(cfg.hyperspin_dir) / "Settings" / "Dreamcast.ini"
    ini.parent.mkdir(parents=True, exist_ok=True)
    ini.write_text("[exe info]\nhyperlaunch=true\n", encoding="utf-8")
    theme = Path(cfg.media_dir) / "Dreamcast" / "Themes" / "default.zip"
    theme.parent.mkdir(parents=True, exist_ok=True)
    theme.write_bytes(b"x")
    (cfg.databases_dir / "Dreamcast").mkdir(parents=True, exist_ok=True)
    (cfg.databases_dir / "Dreamcast" / "Dreamcast.xml").write_text(
        "<menu><game name='x'/></menu>", encoding="utf-8")

    node = _wheel_node(
        health.check_wheel_wiring(cfg, fix=False, fixes_applied=[]), "Dreamcast")
    emu = _sub(node, "Emulator")
    assert emu.status == health.Status.WARN
    assert "won't launch" in emu.detail


def test_wheel_wiring_ok_when_emulator_resolves(tmp_path):
    cfg = _mk_cabinet(tmp_path)
    rl = tmp_path / "RocketLauncher"
    (rl / "Settings" / "Dreamcast").mkdir(parents=True)
    (rl / "Settings" / "Dreamcast" / "Emulators.ini").write_text(
        "[ROMS]\nDefault_Emulator=Demul\n", encoding="utf-8")
    (rl / "Settings" / "Global Emulators.ini").write_text(
        "[Demul]\nEmu_Path=..\\Emulators\\Demul\\demul.exe\n", encoding="utf-8")
    # Emu_Path is relative to RL's Settings/ dir → rl/Emulators/Demul/demul.exe.
    (rl / "Emulators" / "Demul").mkdir(parents=True)
    (rl / "Emulators" / "Demul" / "demul.exe").write_bytes(b"MZ")
    cfg.rocketlauncher_dir = str(rl)
    _seed_main_menu(cfg, "Dreamcast")
    from pathlib import Path
    ini = Path(cfg.hyperspin_dir) / "Settings" / "Dreamcast.ini"
    ini.parent.mkdir(parents=True, exist_ok=True)
    ini.write_text("[exe info]\nhyperlaunch=true\n", encoding="utf-8")
    theme = Path(cfg.media_dir) / "Dreamcast" / "Themes" / "default.zip"
    theme.parent.mkdir(parents=True, exist_ok=True)
    theme.write_bytes(b"x")
    (cfg.databases_dir / "Dreamcast").mkdir(parents=True, exist_ok=True)
    (cfg.databases_dir / "Dreamcast" / "Dreamcast.xml").write_text(
        "<menu><game name='x'/></menu>", encoding="utf-8")

    node = _wheel_node(
        health.check_wheel_wiring(cfg, fix=False, fixes_applied=[]), "Dreamcast")
    emu = _sub(node, "Emulator")
    assert emu.status == health.Status.OK
    assert "demul.exe" in emu.detail


@pytest.mark.parametrize("installed", [True, False])
def test_wheel_wiring_finds_emulator_in_the_wheels_own_settings(tmp_path, installed):
    cfg = _mk_cabinet(tmp_path)
    rl = tmp_path / "RocketLauncher"
    (rl / "Settings" / "Dreamcast").mkdir(parents=True)
    (rl / "Settings" / "Dreamcast" / "Emulators.ini").write_text(
        "[ROMS]\nDefault_Emulator=Flycast\n\n[Flycast]\nEmu_Path=..\\Emulators\\Flycast\\flycast.exe\n",
        encoding="utf-8")
    if installed:
        (tmp_path / "Emulators" / "Flycast").mkdir(parents=True)
        (tmp_path / "Emulators" / "Flycast" / "flycast.exe").write_bytes(b"MZ")
    cfg.rocketlauncher_dir = str(rl)
    _seed_main_menu(cfg, "Dreamcast")
    emu = _sub(_wheel_node(health.check_wheel_wiring(cfg, fix=False, fixes_applied=[]), "Dreamcast"), "Emulator")
    assert emu.status == (health.Status.OK if installed else health.Status.WARN)
    assert "flycast.exe" in emu.detail


def test_wheel_wiring_flags_reverse_orphan(tmp_path):
    """A system set up under Databases/ but not on the Main Menu is invisible."""
    cfg = _mk_cabinet(tmp_path)
    _seed_main_menu(cfg, "MAME")
    orphan = cfg.databases_dir / "Neo Geo"
    orphan.mkdir(parents=True)
    (orphan / "Neo Geo.xml").write_text(
        "<menu><game name='x'/></menu>", encoding="utf-8")
    result = health.check_wheel_wiring(cfg, fix=False, fixes_applied=[])
    node = _wheel_node(result, "Neo Geo")
    assert node is not None
    assert node.status == health.Status.WARN
    assert "not on the Main Menu" in node.detail
    assert 'mainmenu add "Neo Geo"' in node.fix


def test_wheel_wiring_warns_when_emulator_exe_missing_on_disk(tmp_path):
    """Emulator is registered in Global Emulators.ini, but its Emu_Path binary
    doesn't exist (stale after uninstall/drive change) → WARN, not a false OK."""
    cfg = _mk_cabinet(tmp_path)
    rl = tmp_path / "RocketLauncher"
    (rl / "Settings" / "Dreamcast").mkdir(parents=True)
    (rl / "Settings" / "Dreamcast" / "Emulators.ini").write_text(
        "[ROMS]\nDefault_Emulator=Demul\n", encoding="utf-8")
    (rl / "Settings" / "Global Emulators.ini").write_text(
        "[Demul]\nEmu_Path=..\\Emulators\\Demul\\demul.exe\n", encoding="utf-8")
    # Note: the demul.exe binary is deliberately NOT created.
    cfg.rocketlauncher_dir = str(rl)
    _seed_main_menu(cfg, "Dreamcast")
    from pathlib import Path
    ini = Path(cfg.hyperspin_dir) / "Settings" / "Dreamcast.ini"
    ini.parent.mkdir(parents=True, exist_ok=True)
    ini.write_text("[exe info]\nhyperlaunch=true\n", encoding="utf-8")
    theme = Path(cfg.media_dir) / "Dreamcast" / "Themes" / "default.zip"
    theme.parent.mkdir(parents=True, exist_ok=True)
    theme.write_bytes(b"x")
    (cfg.databases_dir / "Dreamcast").mkdir(parents=True, exist_ok=True)
    (cfg.databases_dir / "Dreamcast" / "Dreamcast.xml").write_text(
        "<menu><game name='x'/></menu>", encoding="utf-8")

    node = _wheel_node(
        health.check_wheel_wiring(cfg, fix=False, fixes_applied=[]), "Dreamcast")
    emu = _sub(node, "Emulator")
    assert emu.status == health.Status.WARN
    assert "not found on disk" in emu.detail


# ─── check_pc_launchability ──────────────────────────────────────────────────


def _shared_ini(tmp_path, *games, text):
    """A PC wheel whose games are sections of one PCLauncher\\PC Games.ini."""
    cfg, rl = _pc_cabinet(tmp_path, *games)
    ini = rl / "Modules" / "PCLauncher" / "PC Games.ini"
    ini.parent.mkdir(parents=True)
    ini.write_text(text, encoding="utf-8")
    return _wheel_node(health.check_pc_launchability(cfg), "PC Games")


def test_pc_launch_reads_the_wheels_shared_ini(tmp_path):
    (tmp_path / "Utilities").mkdir()
    (tmp_path / "Utilities" / "power.exe").write_bytes(b"MZ")
    node = _shared_ini(tmp_path, "exit", "Steam Game", "Link", text=(
        "[Exit]\nApplication=..\\Utilities\\power.exe\n"   # relative to the RocketLauncher folder
        "[Steam Game]\nSteamID=570\n[Link]\nApplication=steam://rungameid/570\n"))
    assert node.status == health.Status.OK
    assert "3 game(s) OK" in node.detail


def test_pc_launch_flags_what_is_wrong_in_the_shared_ini(tmp_path):
    node = _shared_ini(tmp_path, "exit", "Doom", text="[exit]\nApplication=..\\Utilities\\gone.exe\n")
    missing, stale = _sub(node, "per-game INIs"), _sub(node, "Application paths")
    assert "1/2" in missing.detail and "Doom" in missing.detail
    assert "1/2" in stale.detail and "exit" in stale.detail
    for check in (missing, stale):   # never suggests rewriting the wheel's settings
        assert "PC Games.ini" in check.fix and "spindoctor" not in check.fix


def _pc_cabinet(tmp_path, *games, emulator="PCLauncher"):
    """Cabinet with a 'PC Games' PCLauncher system + a DB listing *games*."""
    cfg = _mk_cabinet(tmp_path)
    rl = tmp_path / "RocketLauncher"
    (rl / "Settings" / "PC Games").mkdir(parents=True)
    (rl / "Settings" / "PC Games" / "Emulators.ini").write_text(
        f"[ROMS]\nDefault_Emulator={emulator}\n", encoding="utf-8")
    cfg.rocketlauncher_dir = str(rl)
    _seed_main_menu(cfg, "PC Games")
    db = cfg.databases_dir / "PC Games"
    db.mkdir(parents=True, exist_ok=True)
    games_xml = "".join(f'<game name="{g}"/>' for g in games)
    (db / "PC Games.xml").write_text(f"<menu>{games_xml}</menu>", encoding="utf-8")
    return cfg, rl


def _write_pcl_ini(rl, system, game, app_path):
    d = rl / "Modules" / "PCLauncher" / system
    d.mkdir(parents=True, exist_ok=True)
    (d / f"{game}.ini").write_text(
        f"[{game}]\nApplication={app_path}\n", encoding="utf-8")


def test_pc_info_when_no_pclauncher_systems(tmp_path):
    # 'PC Games' present but its emulator is MAME, not PCLauncher.
    cfg, rl = _pc_cabinet(tmp_path, "Hades", emulator="MAME")
    assert health.check_pc_launchability(cfg).status == health.Status.INFO


def test_pc_ok_when_ini_and_app_present(tmp_path):
    cfg, rl = _pc_cabinet(tmp_path, "Hades")
    exe = tmp_path / "Games" / "Hades" / "hades.exe"
    exe.parent.mkdir(parents=True)
    exe.write_bytes(b"MZ")
    _write_pcl_ini(rl, "PC Games", "Hades", str(exe))
    result = health.check_pc_launchability(cfg)
    assert result.status == health.Status.OK


def test_pc_fail_when_ini_missing(tmp_path):
    cfg, rl = _pc_cabinet(tmp_path, "Hades")
    # No Modules/PCLauncher/PC Games/Hades.ini written.
    result = health.check_pc_launchability(cfg)
    assert result.status == health.Status.FAIL
    node = _wheel_node(result, "PC Games")
    assert _sub(node, "per-game INIs").status == health.Status.FAIL
    assert "add-pc-system" in _sub(node, "per-game INIs").fix


def test_pc_fail_when_application_path_stale(tmp_path):
    cfg, rl = _pc_cabinet(tmp_path, "Hades")
    _write_pcl_ini(rl, "PC Games", "Hades", str(tmp_path / "gone" / "hades.exe"))
    result = health.check_pc_launchability(cfg)
    assert result.status == health.Status.FAIL
    node = _wheel_node(result, "PC Games")
    assert _sub(node, "Application paths").status == health.Status.FAIL
    # Plain `pc-rename --apply` skips existing INIs, so it can't fix stale ones.
    assert "pc-rename" in _sub(node, "Application paths").fix
    assert "--overwrite-pclauncher --apply" in _sub(node, "Application paths").fix


@pytest.mark.parametrize("settings", [
    "Application=steam://rungameid/1145360",
    "Application=com.epicgames.launcher://apps/Hades?action=launch",
    "Application=shell:AppsFolder\\Example.Hades_0000!Game",
    "Application=..\\Games\\Hades\\hades.exe",
    'Application="..\\Games\\Hades\\hades.exe"',
    "Application=hades.exe\nWorkingFolder=..\\Games\\Hades",
    "Application=old\\hades.exe\nSteamID=1145360",
    "Application=old\\hades.exe\nOriginGame=true",
], ids=["steam", "epic", "store app", "relative", "quoted", "in WorkingFolder", "SteamID", "OriginGame"])
def test_pc_ok_for_every_way_of_naming_a_program(tmp_path, settings):
    cfg, rl = _pc_cabinet(tmp_path, "Hades")
    exe = tmp_path / "Games" / "Hades" / "hades.exe"
    exe.parent.mkdir(parents=True)
    exe.write_bytes(b"MZ")
    ini = rl / "Modules" / "PCLauncher" / "PC Games" / "Hades.ini"
    ini.parent.mkdir(parents=True)
    ini.write_text(f"[Hades]\n{settings}\n", encoding="utf-8")
    node = _wheel_node(health.check_pc_launchability(cfg), "PC Games")
    assert node.status == health.Status.OK, node.children


# ─── check_led_coverage ──────────────────────────────────────────────────────


def test_led_coverage_info_when_unconfigured(tmp_path):
    cfg = _mk_cabinet(tmp_path)  # no ledblinky_dir / mame_executable
    assert health.check_led_coverage(cfg).status == health.Status.INFO


def test_led_coverage_info_when_no_cache(tmp_path, monkeypatch):
    from spindoctor import ledblinky, ledblinky_library
    monkeypatch.setattr(ledblinky, "LISTXML_CACHE_DIR", tmp_path / "empty_cache")
    monkeypatch.setattr(ledblinky_library, "LIBRARY_DIR", tmp_path / "no_library")
    cfg = _mk_cabinet(tmp_path)
    (tmp_path / "led").mkdir()
    cfg.ledblinky_dir = str(tmp_path / "led")
    (tmp_path / "mame.exe").write_bytes(b"MZ")
    cfg.mame_executable = str(tmp_path / "mame.exe")
    result = health.check_led_coverage(cfg)
    assert result.status == health.Status.INFO
    assert "not cached" in result.detail  # never runs -listxml from doctor


def test_led_coverage_warns_on_generatable_games(tmp_path, monkeypatch):
    from spindoctor import ledblinky, ledblinky_library
    cache_dir = tmp_path / "listxml_cache"
    cache_dir.mkdir()
    monkeypatch.setattr(ledblinky, "LISTXML_CACHE_DIR", cache_dir)
    monkeypatch.setattr(ledblinky_library, "LIBRARY_DIR", tmp_path / "no_library")

    cfg = _mk_cabinet(tmp_path)
    led = tmp_path / "led"
    led.mkdir()
    cfg.ledblinky_dir = str(led)
    # pacman is fully covered; galaga has input but no LEDBlinky entry.
    (led / ledblinky.CONTROLS_INI_NAME).write_text("[pacman]\nP1_JOYSTICK=Red\n", encoding="utf-8")
    (led / ledblinky.COLORS_INI_NAME).write_text("[pacman]\nP1_JOYSTICK=Red\n", encoding="utf-8")
    (tmp_path / "mame.exe").write_bytes(b"MZ")
    cfg.mame_executable = str(tmp_path / "mame.exe")
    ledblinky.listxml_cache_path(cfg.mame_executable).write_text(
        "<mame>"
        '<machine name="pacman"><description>Pac</description>'
        '<input players="1"><control type="joy4way" buttons="1"/></input></machine>'
        '<machine name="galaga"><description>Gal</description>'
        '<input players="1"><control type="joy8way" buttons="1"/></input></machine>'
        "</mame>", encoding="utf-8")
    dbdir = cfg.databases_dir / "MAME"
    dbdir.mkdir(parents=True)
    (dbdir / "MAME.xml").write_text(
        '<menu><game name="pacman"/><game name="galaga"/></menu>', encoding="utf-8")

    result = health.check_led_coverage(cfg)
    assert result.status == health.Status.WARN
    assert "could be generated" in result.detail
    assert "generate --apply" in result.fix


# ─── check_lightguns ─────────────────────────────────────────────────────────


def _lightgun_cabinet(tmp_path):
    cfg = _mk_cabinet(tmp_path)
    rl = tmp_path / "RocketLauncher"
    (rl / "Settings").mkdir(parents=True)
    cfg.rocketlauncher_dir = str(rl)
    return cfg, rl


def _write_rl_ini(rl, system, body):
    (rl / "Settings" / f"{system}.ini").write_text(body, encoding="utf-8")


def test_lightguns_info_when_none_marked(tmp_path):
    cfg = _mk_cabinet(tmp_path)
    assert health.check_lightguns(cfg).status == health.Status.INFO


def test_lightguns_fail_when_marked_but_not_wired(tmp_path):
    cfg, rl = _lightgun_cabinet(tmp_path)
    cfg.set_lightgun("Point Blank", True)
    # No RL INI at all for the system → not wired.
    result = health.check_lightguns(cfg)
    assert result.status == health.Status.FAIL
    node = _wheel_node(result, "Point Blank")
    assert node.status == health.Status.FAIL
    assert "no gun" in node.detail
    assert "lightgun configure" in node.fix


def test_lightguns_ok_when_fully_wired(tmp_path):
    cfg, rl = _lightgun_cabinet(tmp_path)
    cfg.set_lightgun("Point Blank", True)
    _write_rl_ini(rl, "Point Blank",
                  "[Point Blank]\n"
                  "Pre_Launch_App=C:\\Tools\\DemulShooter.exe -target demul07a\n"
                  "Post_Launch_App=taskkill /IM DemulShooter.exe\n")
    result = health.check_lightguns(cfg)
    assert result.status == health.Status.OK
    node = _wheel_node(result, "Point Blank")
    assert _sub(node, "target").detail.endswith("demul07a")


def test_lightguns_warn_when_teardown_missing(tmp_path):
    cfg, rl = _lightgun_cabinet(tmp_path)
    cfg.set_lightgun("Point Blank", True)
    _write_rl_ini(rl, "Point Blank",
                  "[Point Blank]\n"
                  "Pre_Launch_App=C:\\Tools\\DemulShooter.exe -target demul\n")
    result = health.check_lightguns(cfg)
    assert result.status == health.Status.WARN
    node = _wheel_node(result, "Point Blank")
    assert _sub(node, "teardown").status == health.Status.WARN


def test_lightguns_name_a_locked_settings_file_and_check_the_rest(tmp_path, monkeypatch):
    cfg, rl = _lightgun_cabinet(tmp_path)
    for system in ("Area 51", "Point Blank"):
        cfg.set_lightgun(system, True)
        _write_rl_ini(rl, system, f"[{system}]\n")
    locked = rl / "Settings" / "Area 51.ini"
    real = Path.read_bytes

    def read_bytes(self):
        if self == locked:
            raise PermissionError(13, "Permission denied", str(self))
        return real(self)

    monkeypatch.setattr(Path, "read_bytes", read_bytes)
    result = health.check_lightguns(cfg)
    assert _wheel_node(result, "Area 51").detail.startswith("unreadable: ")
    assert _wheel_node(result, "Point Blank").status == health.Status.FAIL


def test_lightguns_warn_on_bad_demulshooter_path(tmp_path):
    cfg, rl = _lightgun_cabinet(tmp_path)
    cfg.set_lightgun("Point Blank", True)
    _write_rl_ini(rl, "Point Blank",
                  "[Point Blank]\n"
                  "Pre_Launch_App=C:\\Tools\\DemulShooter.exe -target demul\n"
                  "Post_Launch_App=taskkill /IM DemulShooter.exe\n")
    cfg.demulshooter_path = str(tmp_path / "nope" / "DemulShooter.exe")
    result = health.check_lightguns(cfg)
    assert _sub(result, "demulshooter_path").status == health.Status.WARN


# ─── check_intro_video ───────────────────────────────────────────────────────


def test_intro_video_info_when_unconfigured(tmp_path):
    assert health.check_intro_video(_mk_cabinet(tmp_path)).status == health.Status.INFO


def test_intro_video_warns_on_empty_pool(tmp_path):
    cfg = _mk_cabinet(tmp_path)
    pool = tmp_path / "pool"
    pool.mkdir()
    cfg.intro_randomizer_dir = str(pool)
    result = health.check_intro_video(cfg)
    assert result.status == health.Status.WARN
    assert _sub(result, "pool").status == health.Status.WARN
    assert "silent no-op" in _sub(result, "pool").detail


def test_intro_video_ok_with_videos(tmp_path):
    cfg = _mk_cabinet(tmp_path)
    pool = tmp_path / "pool"
    pool.mkdir()
    (pool / "intro1.mp4").write_bytes(mp4(MAIN))     # H.264 video, AAC sound
    cfg.intro_randomizer_dir = str(pool)
    assert _sub(health.check_intro_video(cfg), "pool").status == health.Status.OK


def test_intro_video_warns_on_missing_target_folder(tmp_path):
    cfg = _mk_cabinet(tmp_path)
    cfg.intro_video_target = str(tmp_path / "nope" / "Intro.mp4")
    assert _sub(health.check_intro_video(cfg), "target").status == health.Status.WARN


def test_intro_video_warns_on_stale_autorun(tmp_path, monkeypatch):
    from spindoctor import introvideo
    pool = tmp_path / "pool"
    pool.mkdir()
    (pool / "intro1.mp4").write_bytes(b"x")
    cfg = _mk_cabinet(tmp_path)
    cfg.intro_randomizer_dir = str(pool)
    monkeypatch.setattr(
        introvideo, "autorun_status",
        lambda: introvideo.AutorunStatus(registered=True, stale=True))
    result = health.check_intro_video(cfg)
    assert _sub(result, "auto-run").status == health.Status.WARN


# ─── check_orphan_media ──────────────────────────────────────────────────────


def test_orphan_media_ok_when_none(tmp_path):
    cfg = _mk_cabinet(tmp_path)
    (cfg.databases_dir / "NES" / "NES.xml").write_text(
        '<menu><game name="mario"/></menu>', encoding="utf-8")
    assert health.check_orphan_media(cfg).status == health.Status.OK


def test_orphan_media_info_when_orphans_present(tmp_path):
    cfg = _mk_cabinet(tmp_path)
    (cfg.databases_dir / "NES" / "NES.xml").write_text(
        '<menu><game name="mario"/></menu>', encoding="utf-8")
    # A theme folder for a game that isn't in the DB or ROMs → orphan.
    (cfg.media_dir / "NES" / "Themes" / "ghost").mkdir(parents=True)
    result = health.check_orphan_media(cfg)
    assert result.status == health.Status.INFO
    assert "orphan media" in result.detail
    assert "find-orphan-media" in result.fix


# ─── run_health_checks orchestration ─────────────────────────────────────────


def test_run_health_checks_emits_all_sections(tmp_path):
    cfg = _mk_cabinet(tmp_path)
    report = health.run_health_checks(cfg, fix=False)
    names = [c.name for c in report.checks]
    assert "Paths" in names
    assert "External binaries" in names
    assert "lxml" in names
    assert "Archive support" in names
    assert "Preview support" in names
    assert "HyperSpin databases" in names
    assert "Wheel wiring" in names
    assert "PC games" in names
    assert "Match cache" in names
    assert "Global Emulators.ini" in names
    assert "Lightguns" in names
    assert "LEDBlinky" in names
    assert "LED coverage" in names
    assert "Intro video" in names
    assert "Orphan media" in names
    assert "Metadata APIs" in names
    assert "Media folders" in names


def test_run_health_checks_never_crashes_on_a_failing_check(tmp_path, monkeypatch):
    """A check that raises must become a FAIL row, not crash the whole run."""
    def _boom(*a, **k):
        raise OSError("drive ejected mid-scan")

    monkeypatch.setattr(health, "check_global_emulators", _boom)
    cfg = _mk_cabinet(tmp_path)
    report = health.run_health_checks(cfg, fix=True)  # must not raise
    crashed = {c.name: c for c in report.checks}["Global Emulators.ini"]
    assert crashed.status == health.Status.FAIL
    assert "check crashed" in crashed.detail
    # Other checks still ran.
    assert "Paths" in [c.name for c in report.checks]


def test_health_report_overall_picks_worst_status():
    rep = health.HealthReport()
    rep.add(health.Check("a", health.Status.OK))
    rep.add(health.Check("b", health.Status.WARN))
    assert rep.overall() == health.Status.WARN
    # FAIL trumps WARN.
    rep.add(health.Check("c", health.Status.FAIL))
    assert rep.overall() == health.Status.FAIL


def test_health_report_overall_visits_nested_children():
    """Worst status can live arbitrarily deep in the children tree."""
    rep = health.HealthReport()
    parent = health.Check("p", health.Status.OK)
    parent.children.append(health.Check("c1", health.Status.OK))
    parent.children.append(health.Check("c2", health.Status.FAIL))
    rep.add(parent)
    assert rep.overall() == health.Status.FAIL


def test_health_report_counts_findings_not_their_headings():
    warn, fail = health.Status.WARN, health.Status.FAIL
    rep = health.HealthReport([
        health.Check("heading", fail, children=[
            health.Check("a", fail), health.Check("b", warn), health.Check("c", fail)]),
        health.Check("on its own", warn),
        health.Check("worse than what is inside", fail, children=[health.Check("d", warn)]),
    ])
    assert (rep.count(fail), rep.count(warn)) == (3, 3)


# ── Emu_Path resolution ───────────────────────────────────────────────────────

def test_emu_path_resolves_ignoring_case_like_windows(tmp_path):
    rl = tmp_path / "RocketLauncher"
    (rl / "Settings").mkdir(parents=True)
    exe = tmp_path / "Emulators" / "Daphne" / "daphne.exe"
    exe.parent.mkdir(parents=True)
    exe.write_bytes(b"MZ")
    candidates = health._resolve_emu_path(r"..\..\Emulators\DAPHNE\Daphne.EXE", rl)
    assert candidates[0].is_file()
    assert candidates[0].samefile(exe)


def test_emu_path_with_no_match_is_left_as_written(tmp_path):
    rl = tmp_path / "RocketLauncher"
    (rl / "Settings").mkdir(parents=True)
    candidates = health._resolve_emu_path(r"..\Emulators\Missing\x.exe", rl)
    assert not any(c.exists() for c in candidates)
    assert candidates[1].name == "x.exe"


def test_every_command_the_advice_names_exists():
    """"doctor --fix" was the advice for five findings; it ended with an error."""
    import ast
    import re

    import click

    from spindoctor import health
    from spindoctor.cli import cli

    tree = ast.parse(Path(health.__file__).read_text(encoding="utf-8"))
    parts = {id(p) for node in ast.walk(tree) if isinstance(node, ast.JoinedStr) for p in node.values}
    texts = []
    for node in ast.walk(tree):
        if isinstance(node, ast.JoinedStr):
            texts.append("".join(p.value if isinstance(p, ast.Constant) else "X" for p in node.values))
        elif isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in parts:
            texts.append(node.value)

    wrong, doctor = [], 0
    for text in texts:
        # "spindoctor <command> ..." and "(or <command> ...)".
        for start, advice in re.findall(r"(\bspindoctor|\(or) ([a-z][^()`,;]*)", text):
            words, command = advice.split("  then  ")[0].replace('"', " ").split(), cli
            if start == "(or" and words[0] not in cli.commands:
                continue            # prose
            while words and isinstance(command, click.Group) and words[0] in command.commands:
                command = command.commands[words.pop(0)]
            options = {o for p in command.params for o in p.opts + p.secondary_opts}
            used = [w.rstrip(".:") for w in words if re.match(r"--?[a-z]", w)]
            if command is cli or any(o not in options for o in used):
                wrong.append(advice)
            doctor += command.name == "doctor"
    assert not wrong
    assert doctor >= 5
