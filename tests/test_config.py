"""Tests for spindoctor.config.

Exercises the dataclass-level helpers (is_valid, is_ignored, add_ignore,
remove_ignore, set_lightgun, lightgun_systems) and the
module-level functions (load_config, save_config, get_system_overrides,
reset_override_cache, get_rom_extensions, get_systems).

These used to be exercised only as side effects of other tests; pinning
them here guards against regressions that previously only surfaced as
mysterious failures deep inside scrape/match loops.
"""
from __future__ import annotations

import json
import re

import pytest
from click.testing import CliRunner

from spindoctor import config as config_mod
from spindoctor import self_doctor
from spindoctor.cli import cli
from spindoctor.config import Config, load_config, save_config


# ─── is_valid ────────────────────────────────────────────────────────────────


def test_is_valid_reports_missing_roms_and_hyperspin_dirs():
    cfg = Config()
    ok, errors = cfg.is_valid()
    assert ok is False
    assert any("roms_dir" in e for e in errors)
    assert any("hyperspin_dir" in e for e in errors)


def test_is_valid_reports_missing_directories_on_disk(tmp_path):
    cfg = Config(roms_dir=str(tmp_path / "nope"), hyperspin_dir=str(tmp_path / "nada"))
    ok, errors = cfg.is_valid()
    assert ok is False
    assert any("does not exist" in e for e in errors)


def test_is_valid_passes_when_both_dirs_exist(tmp_path):
    (tmp_path / "roms").mkdir()
    (tmp_path / "hs").mkdir()
    cfg = Config(roms_dir=str(tmp_path / "roms"), hyperspin_dir=str(tmp_path / "hs"))
    ok, errors = cfg.is_valid()
    assert ok is True
    assert errors == []


@pytest.mark.parametrize("key,value,problem", [
    ("roms_dir", "file", "is a file, not a folder"),
    ("roms_dir", "", "is not set"),
    ("rocketlauncher_dir", "", "is not set"),
    ("hyperspin_dir", "Games", "has no Databases folder"),
    ("emulators_dir", "Gone", "does not exist"),
    ("mame_executable", "Games", "is a folder, not a file"),
    ("mame_executable", None, "is not a program on PATH"),
    ("backup_dir", "file", "is a file, not a folder"),
    ("backup_dir", "Gone", ""),                 # made by the first backup
    ("intro_video_target", "Intro.mp4", ""),    # made by the first swap
    ("intro_video_target", "Gone/Intro.mp4", "does not exist"),
    ("ledblinky_dir", "", ""),
])
def test_setup_checks_what_each_path_should_be(tmp_path, key, value, problem):
    (tmp_path / "Games").mkdir()
    (tmp_path / "file").write_text("x")
    path = "no-such-mame.exe" if value is None else str(tmp_path / value) if value else ""
    found = Config(**{key: path}).path_problem(key)
    assert found.startswith(problem) and bool(found) is bool(problem)


# ─── ignore lists ────────────────────────────────────────────────────────────


def test_ignore_list_for_a_system_has_the_global_entries(config_home):
    save_config(Config(ignore_lists={"_global": ["BIOS"], "NES": ["Rally"], "MAME": ["Orbit"]}))
    output = CliRunner().invoke(cli, ["ignore", "list", "--system", "nes"]).output
    assert "BIOS" in output and "Rally" in output and "Orbit" not in output


def test_several_games_leave_the_ignore_list_at_once(config_home):
    save_config(Config(ignore_lists={"NES": ["Rally", "Orbit v1.zip", "Comet"]}))
    result = CliRunner().invoke(cli, ["ignore", "remove", "Rally", "Orbit v1.zip", "--system", "NES"])
    assert result.exit_code == 0 and load_config().ignore_lists["NES"] == ["Comet"]


def test_is_ignored_checks_global_and_system_lists():
    cfg = Config(ignore_lists={
        "_global": ["protected.dat"],
        "NES": ["beta.nes"],
    })
    assert cfg.is_ignored("protected.dat", "NES") is True
    assert cfg.is_ignored("beta.nes", "NES") is True
    assert cfg.is_ignored("beta.nes", "SNES") is False
    assert cfg.is_ignored("clean.nes", "NES") is False


def test_add_ignore_is_idempotent():
    cfg = Config()
    cfg.add_ignore("alpha", "NES")
    cfg.add_ignore("alpha", "NES")  # second call must not duplicate
    cfg.add_ignore("beta", "NES")
    assert cfg.ignore_lists["NES"] == ["alpha", "beta"]


def test_remove_ignore_returns_false_when_missing():
    cfg = Config()
    cfg.add_ignore("alpha", "NES")
    assert cfg.remove_ignore("alpha", "NES") is True
    assert cfg.remove_ignore("alpha", "NES") is False  # already gone


# ─── lightgun helpers ────────────────────────────────────────────────────────


def test_lightgun_helpers_toggle_overrides():
    cfg = Config()
    assert cfg.lightgun_systems() == []
    cfg.set_lightgun("Sinden", True)
    assert "Sinden" in cfg.lightgun_systems()
    cfg.set_lightgun("Sinden", False)
    # Toggling off removes the whole override entry if nothing else is set.
    assert cfg.lightgun_systems() == []
    assert "Sinden" not in cfg.system_overrides


def test_lightgun_off_preserves_other_override_keys():
    cfg = Config(system_overrides={"Sinden": {"emulator": "Sinden.exe", "lightgun": True}})
    cfg.set_lightgun("Sinden", False)
    assert cfg.system_overrides["Sinden"] == {"emulator": "Sinden.exe"}


# ─── serialization ───────────────────────────────────────────────────────────


def test_from_dict_filters_unknown_keys():
    cfg = Config.from_dict({"roms_dir": "/tmp/x", "_unknown_key": True})
    assert cfg.roms_dir == "/tmp/x"
    assert not hasattr(cfg, "_unknown_key")


def test_from_dict_accepts_retired_gui_system_selection():
    cfg = Config.from_dict({
        "gui_last_systems": {"Games": "NES"},
        "gui_last_active_page": "Games",
        "system_overrides": {"NES": {"rom_path": "/games/nes"}},
    })
    saved = cfg.to_dict()
    assert "gui_last_systems" not in saved
    assert saved["gui_last_active_page"] == "Games"
    assert saved["system_overrides"] == {"NES": {"rom_path": "/games/nes"}}


def test_to_dict_round_trip():
    cfg = Config(roms_dir="/r", hyperspin_dir="/h", match_threshold=0.42)
    rebuilt = Config.from_dict(cfg.to_dict())
    assert rebuilt.roms_dir == "/r"
    assert rebuilt.hyperspin_dir == "/h"
    assert rebuilt.match_threshold == pytest.approx(0.42)


# ─── load_config / save_config ───────────────────────────────────────────────


@pytest.fixture
def isolated_config(config_home_factory, tmp_path):
    """These tests consume the config file, not its containing directory."""
    return config_home_factory(tmp_path / ".spindoctor") / "config.json"


def test_load_config_returns_defaults_when_missing(isolated_config):
    cfg = config_mod.load_config()
    assert cfg.roms_dir == ""
    assert cfg.match_threshold == 0.80


def test_save_then_load_round_trip(isolated_config):
    config_mod.save_config(Config(roms_dir="/x", match_threshold=0.5))
    cfg = config_mod.load_config()
    assert cfg.roms_dir == "/x"
    assert cfg.match_threshold == pytest.approx(0.5)


def test_a_save_keeps_settings_spindoctor_does_not_know(isolated_config):
    isolated_config.parent.mkdir(parents=True)
    isolated_config.write_text('{"roms_dir": "D:/ROMs", "my_note": {"cabinet": 1}}', encoding="utf-8")

    result = CliRunner().invoke(cli, ["config", "set", "match_threshold", "0.9"])

    assert result.exit_code == 0, result.output
    saved = json.loads(isolated_config.read_text(encoding="utf-8"))
    assert (saved["my_note"], saved["roms_dir"], saved["match_threshold"]) == ({"cabinet": 1}, "D:/ROMs", 0.9)


@pytest.mark.parametrize("typed, saved", [
    ('"D:\\My Games"', "D:\\My Games"),        # Windows' "Copy as path"
    ('D:\\My Games"', "D:\\My Games"),         # what a command prompt makes of "D:\My Games\"
    ("'\\\\NAS\\Games'", "\\\\NAS\\Games"),
    ("", ""),
])
def test_config_set_saves_a_path_without_its_quotes(isolated_config, typed, saved):
    config_mod.save_config(Config(roms_dir="C:\\Old"))
    result = CliRunner().invoke(cli, ["config", "set", "roms_dir", typed])
    assert result.exit_code == 0, result.output
    assert config_mod.load_config().roms_dir == saved


@pytest.mark.parametrize("key, typed", [
    *[(key, typed) for key in ("roms_dir", "mame_executable") for typed in (".\\Games", "D:Games")],
    ("roms_dir", "Games"), ("demulshooter_path", "DemulShooter.exe"),
])
def test_config_set_refuses_a_path_that_depends_on_the_current_folder(isolated_config, key, typed):
    config_mod.save_config(Config(**{key: "C:\\Old"}))
    result = CliRunner().invoke(cli, ["config", "set", key, typed])
    assert result.exit_code == 1 and "isn't a full path" in " ".join(result.output.split())
    assert getattr(config_mod.load_config(), key) == "C:\\Old"


@pytest.mark.parametrize("key, typed", [("mame_executable", '"mame.exe"'), ("ffmpeg_path", "ffmpeg")])
def test_config_set_saves_a_program_looked_for_on_path_by_its_name(isolated_config, key, typed):
    result = CliRunner().invoke(cli, ["config", "set", key, typed])
    assert result.exit_code == 0, result.output
    assert getattr(config_mod.load_config(), key) == typed.strip('"')


def test_a_folder_that_needs_a_login_is_reported_not_raised(monkeypatch):
    def exists(_self):
        raise PermissionError(13, "The user name or password is incorrect")
    monkeypatch.setattr(config_mod.Path, "exists", exists)
    ok, errors = Config(roms_dir="/nas/Games", hyperspin_dir="/nas/HyperSpin").is_valid()
    assert not ok and len(errors) == 2
    assert errors[0].startswith("roms_dir can't be opened: /nas/Games (The user name")


def test_load_config_handles_corrupt_json(isolated_config, capsys):
    """A garbled file must produce defaults, a stderr warning, and a backup."""
    isolated_config.parent.mkdir(parents=True, exist_ok=True)
    isolated_config.write_text("{not valid json", encoding="utf-8")
    cfg = config_mod.load_config()
    assert cfg.roms_dir == ""  # fell through to defaults
    captured = capsys.readouterr()
    assert "unreadable" in captured.err
    # Backup file was created next to the original.
    backups = list(isolated_config.parent.glob("config.corrupt-*.json"))
    assert len(backups) == 1


_ONE_COMMA_MISSING = '{\n  "roms_dir": "D:/ROMs"\n  "hyperspin_dir": "D:/HyperSpin"\n}\n'


@pytest.mark.parametrize("args", [
    ["config", "set", "match_threshold", "0.9"],
    ["config", "init"],
    ["ignore", "add", "--system", "MAME", "pacman"],
    ["ignore", "clear", "--yes"],
])
def test_a_typo_in_config_json_never_loses_the_settings(isolated_config, args):
    isolated_config.parent.mkdir(parents=True)
    isolated_config.write_text(_ONE_COMMA_MISSING, encoding="utf-8")

    for _ in range(2):
        result = CliRunner().invoke(cli, args, input="\n" * 20)
        assert result.exit_code == 1, result.output
        assert "line 3, column 3" in result.output
        assert isolated_config.read_text(encoding="utf-8") == _ONE_COMMA_MISSING
    # One copy of it is enough, however many commands run.
    assert len(list(isolated_config.parent.glob("config.corrupt-*.json"))) == 1


def test_defaults_standing_in_for_an_unreadable_file_are_not_saved_later(isolated_config):
    """The file may be fixed, or deleted, between the load and the save."""
    isolated_config.parent.mkdir(parents=True)
    isolated_config.write_text(_ONE_COMMA_MISSING, encoding="utf-8")
    cfg = config_mod.load_config()
    isolated_config.write_text('{"roms_dir": "D:/ROMs"}', encoding="utf-8")

    with pytest.raises(config_mod.ConfigUnreadableError):
        config_mod.save_config(cfg)
    assert config_mod.load_config().roms_dir == "D:/ROMs"


@pytest.mark.parametrize("command", [["config", "show"], ["doctor"], ["self-doctor"]])
def test_commands_say_where_config_json_goes_wrong(isolated_config, monkeypatch, command):
    monkeypatch.setattr(self_doctor, "CONFIG_DIR", isolated_config.parent)
    isolated_config.parent.mkdir(parents=True)
    isolated_config.write_text(_ONE_COMMA_MISSING, encoding="utf-8")
    result = CliRunner().invoke(cli, command, env={"COLUMNS": "400"})
    assert result.exit_code != 0, result.output
    # In the report itself, besides the warning every command prints.
    # A long path in front of it can put the words on two lines of a tree or table.
    unwrapped = re.sub(r"[\s│├└─]+", "", result.output)
    assert unwrapped.count("line3,column3") >= 2
    assert "roms_dir is not set" not in result.output


@pytest.mark.parametrize("key", ["screenscraper_pass", "screenscraper_devpassword", "thegamesdb_key"])
def test_config_commands_never_print_a_password_or_key(isolated_config, key):
    runner = CliRunner()
    saved = runner.invoke(cli, ["config", "set", key, "hunter2-secret"])
    shown = runner.invoke(cli, ["config", "show"])
    assert getattr(config_mod.load_config(), key) == "hunter2-secret"
    assert saved.exit_code == shown.exit_code == 0
    assert "hunter2" not in saved.output + shown.output
    assert "***" in saved.output and "***" in shown.output


def test_load_config_handles_wrong_type(isolated_config):
    """A JSON file whose top level isn't an object must not crash."""
    isolated_config.parent.mkdir(parents=True, exist_ok=True)
    isolated_config.write_text("[1, 2, 3]", encoding="utf-8")
    cfg = config_mod.load_config()
    assert cfg.roms_dir == ""  # defaults


# ─── config set bounds validation ────────────────────────────────────────────


@pytest.mark.parametrize("key,bad_value", [
    ("match_threshold", "99.0"),       # 0.0–1.0
    ("match_threshold", "-0.5"),
    ("max_concurrent_downloads", "0"), # 1–64
    ("max_concurrent_downloads", "-5"),
    ("max_concurrent_downloads", "100"),
    ("metadata_cache_ttl_days", "-1"), # 0–3650
])
def test_config_set_rejects_out_of_range_value(isolated_config, key, bad_value):
    """Regression: out-of-range numeric values used to be accepted at write
    time and only surfaced as a confusing failure deep inside a download
    or match loop later. The CLI must fail at set time with a clear error.
    """
    from click.testing import CliRunner

    from spindoctor.cli import cli

    runner = CliRunner()
    # `--` so Click doesn't try to parse a leading-dash value as a flag.
    result = runner.invoke(cli, ["config", "set", "--", key, bad_value])
    assert result.exit_code != 0
    assert "Out of range" in result.output or "out of range" in result.output.lower()


def test_config_set_accepts_in_range_value(isolated_config):
    """Sanity check: legal values still pass the new bounds check."""
    from click.testing import CliRunner

    from spindoctor.cli import cli

    runner = CliRunner()
    result = runner.invoke(cli, ["config", "set", "match_threshold", "0.75"])
    assert result.exit_code == 0
    assert config_mod.load_config().match_threshold == pytest.approx(0.75)


@pytest.mark.parametrize("typed,saved", [
    ("on", True), ("ON", True), ("Yes", True), ("true", True), (" 1 ", True),
    ("off", False), ("No", False), ("FALSE", False), ("0", False),
    ("onn", None), ("", None), ("2", None),
])
def test_config_set_takes_a_yes_or_a_no_and_nothing_else(isolated_config, typed, saved):
    """"on" used to turn automatic backups off, as did any typo."""
    before = saved is False     # so that a wrong answer shows
    config_mod.save_config(Config(backup_before_modify=before))
    result = CliRunner().invoke(cli, ["config", "set", "backup_before_modify", typed])
    assert (result.exit_code == 0) is (saved is not None), result.output
    assert config_mod.load_config().backup_before_modify is (before if saved is None else saved)


def test_config_set_help_names_every_setting_it_can_save():
    shown = CliRunner().invoke(cli, ["config", "set", "--help"]).output
    missing = [name for name in Config.__dataclass_fields__
               if not isinstance(getattr(Config(), name), dict) and not name.startswith("gui_")
               and not re.search(rf"^ +{name}( |$)", shown, re.M)]
    assert not missing


def test_settings_as_json_say_what_each_one_does_and_hide_passwords(isolated_config):
    config_mod.save_config(Config(screenscraper_pass="hunter2", thegamesdb_key="k3y", test_game_seconds=45,
                                  region_preferences=["Japan"]))
    output = CliRunner().invoke(cli, ["config", "show", "--json"]).output
    found = {entry["key"]: entry for entry in json.loads(output)}
    assert "hunter2" not in output and "k3y" not in output
    assert found["screenscraper_pass"]["value"] == "***" and found["screenscraper_devpassword"]["value"] == ""
    assert (found["test_game_seconds"]["value"], found["test_game_seconds"]["default"]) == (45, 20)
    assert found["region_preferences"]["value"] == ["Japan"]
    kinds = {key: found[key]["kind"] for key in ("roms_dir", "ffmpeg_path", "test_cleanup", "backup_before_modify",
                                                 "match_threshold", "default_metadata_source", "test_skip_systems")}
    assert kinds == {"roms_dir": "folder", "ffmpeg_path": "file", "test_cleanup": "choice",
                     "backup_before_modify": "on/off", "match_threshold": "number",
                     "default_metadata_source": "text", "test_skip_systems": "list"}
    assert all(entry["name"] and entry["about"] for entry in found.values())


# ─── config set on list and mapping settings ─────────────────────────────────


@pytest.mark.parametrize("value,expected", [
    ("USA,Japan", ["USA", "Japan"]),
    (" USA , World ,Japan ", ["USA", "World", "Japan"]),
    ('["Europe", "USA"]', ["Europe", "USA"]),
    ("", []),
])
def test_config_set_saves_list_settings_as_lists(isolated_config, value, expected):
    """Regression: list settings were saved as the raw string, so anything
    iterating region_preferences got single characters."""
    from click.testing import CliRunner

    from spindoctor.cli import cli

    result = CliRunner().invoke(cli, ["config", "set", "region_preferences", value])
    assert result.exit_code == 0, result.output
    assert config_mod.load_config().region_preferences == expected


@pytest.mark.parametrize("value", ['["USA", 3]', '[1, 2]', "[USA"])
def test_config_set_rejects_malformed_list(isolated_config, value):
    from click.testing import CliRunner

    from spindoctor.cli import cli

    before = config_mod.load_config().region_preferences
    result = CliRunner().invoke(cli, ["config", "set", "region_preferences", value])
    assert result.exit_code != 0
    assert "Invalid value" in result.output
    assert config_mod.load_config().region_preferences == before


def test_config_set_refuses_mapping_settings(isolated_config):
    from click.testing import CliRunner

    from spindoctor.cli import cli

    config_mod.save_config(Config(system_overrides={"NES": {"emulator": "fceux"}}))
    result = CliRunner().invoke(cli, ["config", "set", "system_overrides", "oops"])
    assert result.exit_code != 0
    assert config_mod.load_config().system_overrides == {"NES": {"emulator": "fceux"}}


# ─── system override cache ───────────────────────────────────────────────────


def test_get_system_overrides_caches_until_reset(isolated_config):
    config_mod.save_config(Config(system_overrides={"NES": {"emulator": "fceux"}}))
    # First call populates the cache from disk.
    first = config_mod.get_system_overrides()
    assert first == {"NES": {"emulator": "fceux"}}
    # Hand-edit the file behind our back — the cache should still return
    # the old value until reset_override_cache() runs.
    isolated_config.write_text(json.dumps({"system_overrides": {}}), encoding="utf-8")
    assert config_mod.get_system_overrides() == {"NES": {"emulator": "fceux"}}
    config_mod.reset_override_cache()
    assert config_mod.get_system_overrides() == {}


def test_save_config_clears_override_cache(isolated_config):
    config_mod.save_config(Config(system_overrides={"NES": {"emulator": "old"}}))
    assert config_mod.get_system_overrides()["NES"]["emulator"] == "old"
    # Saving a new config should invalidate the cache automatically.
    config_mod.save_config(Config(system_overrides={"NES": {"emulator": "new"}}))
    assert config_mod.get_system_overrides()["NES"]["emulator"] == "new"


# ─── get_rom_extensions ──────────────────────────────────────────────────────


def test_systems_spindoctor_doesnt_name_get_es_des_extensions(isolated_config):
    # Real cabinet wheels that used to fall back to the generic guess.
    assert ".sfc" in config_mod.get_rom_extensions("Nintendo Super Famicom")
    assert ".dim" in config_mod.get_rom_extensions("Sharp x68000")
    assert ".a52" in config_mod.get_rom_extensions("Atari 5200")
    assert ".mgt" in config_mod.get_rom_extensions("MGT Sam Coupe")
    assert ".wad" in config_mod.get_rom_extensions("Doom")


def test_spindoctors_own_table_wins_over_es_de(isolated_config):
    # ES-DE's Game Boy entry also lists Super Game Boy files (.sfc); ours doesn't.
    assert config_mod.get_rom_extensions("Nintendo Game Boy") == [".gb", ".zip", ".7z"]
    assert config_mod.get_rom_extensions("Sega Saturn") == config_mod.ROM_EXTENSIONS["saturn"]


def test_es_de_names_match_whole_words_only(isolated_config):
    # "electron" (Acorn Electron) is inside "Electronic", but not a word of it.
    assert config_mod.get_rom_extensions("Handheld Electronic") == config_mod.ROM_EXTENSIONS["default"]


def test_get_rom_extensions_exact_lookup(isolated_config):
    assert config_mod.get_rom_extensions("NES")[:1] == [".nes"]
    assert config_mod.get_rom_extensions("SNES")[:1] == [".sfc"]


def test_get_rom_extensions_partial_match_prefers_longest_key(isolated_config):
    """`Sega Genesis` must match `genesis`, not `nes`."""
    # `nes` is a substring of `genesis` — partial matching must pick
    # the longer key first or this regresses.
    exts = config_mod.get_rom_extensions("Sega Genesis")
    assert ".md" in exts and ".smd" in exts
    assert exts != config_mod.get_rom_extensions("NES")


def test_get_rom_extensions_short_abbrev_prefers_specific_key(isolated_config):
    """A short folder name ("ST") must not be swallowed by an unrelated long
    key that merely contains those letters ("st" inside "...system")."""
    exts = config_mod.get_rom_extensions("ST")  # Atari ST
    assert ".st" in exts
    assert exts != config_mod.get_rom_extensions("SNES")


def test_get_rom_extensions_uses_override_with_or_without_dot(isolated_config):
    config_mod.save_config(Config(system_overrides={
        "PS7": {"rom_extensions": [".ps7", "iso"]}
    }))
    assert config_mod.get_rom_extensions("PS7") == [".ps7", ".iso"]


# ─── get_systems ─────────────────────────────────────────────────────────────


def test_get_systems_unions_roms_and_databases(tmp_path):
    roms = tmp_path / "roms"
    hs = tmp_path / "hs"
    (roms / "NES").mkdir(parents=True)
    (roms / "SNES").mkdir()
    (hs / "Databases" / "NES").mkdir(parents=True)
    (hs / "Databases" / "Genesis").mkdir()
    cfg = Config(roms_dir=str(roms), hyperspin_dir=str(hs))
    assert config_mod.get_systems(cfg) == ["Genesis", "NES", "SNES"]


def test_get_systems_ignores_missing_paths(tmp_path):
    cfg = Config(roms_dir=str(tmp_path / "no"), hyperspin_dir=str(tmp_path / "nope"))
    assert config_mod.get_systems(cfg) == []


def test_get_systems_does_not_scan_cwd_when_unconfigured(tmp_path, monkeypatch):
    """An unconfigured Config must not scan folders in the current directory
    (Path("") resolves to "." — a real CWD-relative scan)."""
    (tmp_path / "NotASystem").mkdir()
    (tmp_path / "Databases" / "AlsoNot").mkdir(parents=True)
    monkeypatch.chdir(tmp_path)
    assert config_mod.get_systems(Config()) == []


# ─── first-run wizard flag ───────────────────────────────────────────────────


def test_gui_geometry_round_trips(isolated_config):
    """Persisted window geometry / last-active page survive a save+load
    cycle so the next launch can restore them."""
    config_mod.save_config(Config(
        gui_window_geometry="1280x800+100+50",
        gui_last_active_page="Games",
    ))
    cfg = config_mod.load_config()
    assert cfg.gui_window_geometry == "1280x800+100+50"
    assert cfg.gui_last_active_page == "Games"


def test_gui_geometry_defaults():
    """Fresh configs default to no saved geometry (empty string) and a
    blank last page ('don't restore anything')."""
    cfg = Config()
    assert cfg.gui_window_geometry == ""
    assert cfg.gui_last_active_page == ""


# ─── atomic save_config ───────────────────────────────────────────────────────


def test_save_config_crash_leaves_original_intact(isolated_config, monkeypatch):
    """If os.replace raises mid-write (e.g. disk full), the pre-existing
    config.json must survive bit-identical — the atomic-write contract.

    Previously save_config used a direct open(..., 'w') so a crash would
    leave a truncated file; the fix writes to a .tmp then os.replace()."""
    import os

    config_mod.save_config(Config(roms_dir="/roms", hyperspin_dir="/hs"))

    def boom(src, dst):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(os, "replace", boom)

    with pytest.raises(OSError):
        config_mod.save_config(Config(roms_dir="/corrupted", hyperspin_dir="/bad"))

    cfg = config_mod.load_config()
    assert cfg.roms_dir == "/roms"
    assert cfg.hyperspin_dir == "/hs"



# ─── get_rom_extensions ──────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "system,expected_first",
    [
        # Canonical HyperSpin database folder names (long form) must resolve
        # to their real extensions, not fall through to the default list —
        # otherwise unzipped .nes/.sfc/.z64 ROMs are missed by audit.
        ("Nintendo Entertainment System", ".nes"),
        ("Super Nintendo Entertainment System", ".sfc"),
        ("Super Nintendo", ".sfc"),
        ("Nintendo 64", ".z64"),
        ("Nintendo Game Boy", ".gb"),
        ("Nintendo Game Boy Color", ".gbc"),
        ("Nintendo Game Boy Advance", ".gba"),
        # Short aliases keep working.
        ("NES", ".nes"),
        ("SNES", ".sfc"),
    ],
)
def test_get_rom_extensions_canonical_system_names(system, expected_first):
    exts = config_mod.get_rom_extensions(system)
    assert expected_first in exts, f"{system!r} → {exts}"


def test_get_rom_extensions_unknown_falls_back_to_default():
    exts = config_mod.get_rom_extensions("Totally Made Up System")
    assert exts == config_mod.ROM_EXTENSIONS["default"]
    # Default list covers common archives and disc image formats.
    assert ".zip" in exts
    assert ".7z" in exts
    assert ".iso" in exts
    assert ".chd" in exts


def test_config_invalid_encoding_is_recovered_without_losing_original(config_home):
    config_home.mkdir(parents=True)
    original = b'{"roms_dir":"\xff"}'
    config_mod.CONFIG_FILE.write_bytes(original)
    assert isinstance(config_mod.load_config(), config_mod.Config)
    assert config_mod.CONFIG_FILE.read_bytes() == original
    assert list(config_mod.CONFIG_DIR.glob("*.corrupt-*.json"))


def test_config_read_failure_propagates_without_using_defaults(tmp_path, monkeypatch):
    path = tmp_path / "config.json"
    path.write_text('{"roms_dir":"important"}')
    monkeypatch.setattr(config_mod, "CONFIG_FILE", path)

    def denied(*args, **kwargs):
        raise PermissionError("sharing violation")

    monkeypatch.setattr("builtins.open", denied)
    with pytest.raises(PermissionError, match="sharing violation"):
        config_mod.load_config()
    assert path.read_bytes() == b'{"roms_dir":"important"}'
