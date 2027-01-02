"""One wheel whose database can't be read must not stop commands over every wheel.

An empty or cut-short XML (HyperSpin or a copy interrupted mid-write) made
audit, report, stats, update-db, find-orphan-media, media-scan and preview
over --all stop with a traceback at that wheel.
"""
from __future__ import annotations

import pytest
from click.testing import CliRunner

from spindoctor.cli import cli
from spindoctor.config import save_config
from spindoctor.database import DatabaseParseError, load_database, unreadable_databases
from tests.helpers import build_nes_library


def _library_with_a_broken_wheel(tmp_path):
    cfg = build_nes_library(tmp_path)
    broken_dir = tmp_path / "hs" / "Databases" / "snes"
    broken_dir.mkdir(parents=True)
    (tmp_path / "roms" / "snes").mkdir(parents=True)
    (tmp_path / "roms" / "snes" / "Chrono Trigger.sfc").write_text("rom", encoding="utf-8")
    broken = broken_dir / "snes.xml"
    broken.write_bytes(b"")
    return cfg, broken


def test_an_empty_database_is_a_parse_error(tmp_path, config_home):
    cfg, _broken = _library_with_a_broken_wheel(tmp_path)
    with pytest.raises(DatabaseParseError):
        load_database("snes", cfg.databases_dir)
    assert list(unreadable_databases(["nes", "snes"], cfg.databases_dir)) == ["snes"]


@pytest.mark.parametrize("command", [
    ["audit", "--all"], ["report", "--all"], ["stats"], ["update-db", "--all"],
    ["find-orphan-media", "--all"], ["preview", "--all", "--output-dir", "{tmp}/out"],
])
def test_commands_over_every_wheel_skip_it(tmp_path, config_home, command):
    _library_with_a_broken_wheel(tmp_path)
    args = [a.replace("{tmp}", str(tmp_path)) for a in command]
    result = CliRunner().invoke(cli, args)

    assert "Traceback" not in result.output
    assert result.exception is None or isinstance(result.exception, SystemExit), result.exception
    assert result.exit_code == 0, result.output
    assert "Skipping snes" in result.output


@pytest.mark.parametrize("command", [
    "find-dupes", "find-misplaced", "find-orphan-media", "check-discs", "check-archive-ext", "curate"])
def test_a_scan_that_skipped_a_wheel_is_not_clean(tmp_path, config_home, command):
    cfg, broken = _library_with_a_broken_wheel(tmp_path)
    (tmp_path / "rl").mkdir()
    cfg.rocketlauncher_dir = str(tmp_path / "rl")
    save_config(cfg)
    result = CliRunner().invoke(cli, [command, "--all"])
    assert result.exit_code == 0, result.output
    assert "Clean" not in result.output
    assert "1 wheel(s) weren't" in " ".join(result.output.split())

    broken.write_text('<menu><game name="Chrono Trigger"/></menu>', encoding="utf-8")
    assert "Clean" in CliRunner().invoke(cli, [command, "--all"]).output


def test_update_db_all_apply_leaves_the_broken_list_alone(tmp_path, config_home):
    """Treating it as an empty wheel would rebuild it from the ROM folder."""
    _cfg, broken = _library_with_a_broken_wheel(tmp_path)
    result = CliRunner().invoke(cli, ["update-db", "--all", "--apply"])

    assert result.exit_code == 0, result.output
    assert broken.read_bytes() == b""


def test_one_wheel_command_says_what_is_wrong(tmp_path, config_home):
    _library_with_a_broken_wheel(tmp_path)
    result = CliRunner().invoke(cli, ["audit", "--system", "snes"])

    assert result.exit_code == 1
    assert "can't be read" in result.output
    assert not isinstance(result.exception, DatabaseParseError)
