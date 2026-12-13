"""The System INI line of the synthetic-wheel summaries names the real reason.

``recent rebuild`` without ``--apply`` said "System INI: skipped
(rocketlauncher_dir not set or invalid)" although ``rocketlauncher_dir``
was set and ``--apply`` writes the INI: its dry run never filled in
``system_ini_path``.  ``fav rebuild``'s dry run already names the path it
would write; the Recently Played one now does the same.  ``stats-report
build-wheel --output-dir`` leaves the live RocketLauncher alone on purpose,
so its summary says that instead of blaming the setting.
"""
from __future__ import annotations

from click import unstyle
from click.testing import CliRunner

import pytest

from spindoctor import recent
from spindoctor.config import Config, save_config
from spindoctor.medialink import LinkMode


def _write(path, text=""):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _cabinet(tmp_path, *, with_rl=True):
    """One wheel with one game that RocketLauncher's statistics say was played."""
    hs, rl, roms = tmp_path / "hs", tmp_path / "rl", tmp_path / "roms"
    _write(hs / "Databases" / "Super Nintendo" / "Super Nintendo.xml",
           '<menu><game name="Tetris"><description>Tetris</description></game></menu>')
    _write(hs / "Media" / "Super Nintendo" / "Images" / "Wheel" / "Tetris.png", "w")
    _write(roms / "Super Nintendo" / "Tetris.sfc", "rom")
    _write(rl / "Data" / "Statistics" / "Super Nintendo.ini",
           "[Tetris]\nNumber_of_Times_Played=3\nTotal_Time_Played=600\n"
           "Last_Time_Played=2026-04-27 18:33:12\n")
    return Config(roms_dir=str(roms), hyperspin_dir=str(hs),
                  rocketlauncher_dir=str(rl) if with_rl else "")


@pytest.fixture
def wide_console(monkeypatch):
    # A temp path is longer than Rich's 80 columns, which would cut it short.
    from rich.console import Console

    import spindoctor.cli as cli_mod
    monkeypatch.setattr(cli_mod, "console", Console(soft_wrap=True, width=1000))


def _flat(output):
    return "".join(unstyle(output).split())


@pytest.mark.parametrize("target", ["Recently Played", "Last Played"])
def test_recent_dry_run_names_the_system_ini_it_would_write(config_home, tmp_path, target):
    cfg = _cabinet(tmp_path)
    rl = tmp_path / "rl"
    summary = recent.rebuild(cfg, target_system=target, dry_run=True)
    assert summary.entries == 1
    assert summary.system_ini_path == rl / "Settings" / f"{target}.ini"
    # Still a dry run: nothing written on either side.
    assert not (rl / "Settings").exists()
    assert not (rl / "Modules").exists()
    assert not (tmp_path / "hs" / "Databases" / target).exists()


def test_recent_dry_run_names_the_file_apply_writes(config_home, tmp_path):
    cfg = _cabinet(tmp_path)
    preview = recent.rebuild(cfg, media_mode=LinkMode.COPY, dry_run=True)
    applied = recent.rebuild(cfg, media_mode=LinkMode.COPY)
    assert applied.system_ini_path is not None
    assert applied.system_ini_path.exists()
    assert preview.system_ini_path == applied.system_ini_path


def test_recent_dry_run_still_skips_without_rocketlauncher_dir(config_home, tmp_path):
    cfg = _cabinet(tmp_path, with_rl=False)
    assert recent.rebuild(cfg, dry_run=True).system_ini_path is None


def test_recent_dry_run_skip_launchers_names_no_ini(config_home, tmp_path):
    cfg = _cabinet(tmp_path)
    summary = recent.rebuild(cfg, dry_run=True, skip_launchers=True)
    assert summary.system_ini_path is None
    assert summary.inis_written == 0


def test_recent_rebuild_command_dry_run_shows_the_path(config_home, tmp_path, wide_console):
    from spindoctor.cli import cli

    save_config(_cabinet(tmp_path))
    result = CliRunner().invoke(cli, ["recent", "rebuild"])
    assert result.exit_code == 0, result.output
    flat = _flat(result.output)
    expected = tmp_path / "rl" / "Settings" / "Recently Played.ini"
    assert "SystemINI:" + "".join(str(expected).split()) in flat
    assert "rocketlauncher_dirnotset" not in flat
    assert not expected.exists()


def test_standalone_recent_dry_run_shows_the_path(config_home, tmp_path, capsys):
    save_config(_cabinet(tmp_path))
    assert recent.main(["rebuild"]) == 0
    out = capsys.readouterr().out
    expected = tmp_path / "rl" / "Settings" / "Recently Played.ini"
    assert f"system INI: {expected}" in out
    assert "rocketlauncher_dir not set" not in out
    assert not expected.exists()


def test_most_played_staging_says_why_the_system_ini_is_skipped(config_home, tmp_path,
                                                               wide_console):
    from spindoctor.cli import cli

    save_config(_cabinet(tmp_path))
    staging = tmp_path / "staging"
    result = CliRunner().invoke(
        cli, ["stats-report", "build-wheel", "--output-dir", str(staging),
              "--media-mode", "none", "--apply"],
    )
    assert result.exit_code == 0, result.output
    flat = _flat(result.output)
    assert "SystemINI:skipped(stagingto--output-dir)" in flat
    assert "rocketlauncher_dirnotset" not in flat
    assert not (tmp_path / "rl" / "Settings").exists()
