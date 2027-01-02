"""find-global cross-system search command."""
from __future__ import annotations

from pathlib import Path

import pytest
from click import unstyle
from click.testing import CliRunner

import spindoctor.config as config_mod
from spindoctor.cli import cli


SAMPLE_DB = """<?xml version="1.0"?>
<menu>
  <header>
    <listname>{system}</listname>
    <listversion>2.0</listversion>
  </header>
{games}
</menu>
"""


def _game(name: str, description: str = "") -> str:
    desc = description or name
    return (
        f'  <game name="{name}">\n'
        f'    <description>{desc}</description>\n'
        f'    <enabled>Yes</enabled>\n'
        f'  </game>'
    )


def _write_db(databases_dir: Path, system: str, entries: list[str]) -> None:
    sys_dir = databases_dir / system
    sys_dir.mkdir(parents=True, exist_ok=True)
    body = SAMPLE_DB.format(
        system=system,
        games="\n".join(_game(*e if isinstance(e, tuple) else (e,))
                        for e in entries),
    )
    (sys_dir / f"{system}.xml").write_text(body, encoding="utf-8")


@pytest.fixture
def cabinet(tmp_path, config_home_factory):
    home = tmp_path / "home"
    home.mkdir()
    config_home_factory(home / ".spindoctor")

    roms = tmp_path / "roms"
    hs = tmp_path / "hyperspin"
    (hs / "Databases").mkdir(parents=True)
    (hs / "Media").mkdir(parents=True)

    for sys_name in ("MAME", "Sega Naomi", "Sega Dreamcast"):
        (roms / sys_name).mkdir(parents=True)
        (hs / "Databases" / sys_name).mkdir()

    _write_db(hs / "Databases", "MAME", [
        ("hotd", "House of the Dead"),
        ("pacman", "Pac-Man"),
        ("pacplus", "Pac-Man Plus"),
    ])
    _write_db(hs / "Databases", "Sega Naomi", [
        ("hotd2", "House of the Dead 2"),
        ("crazytaxi", "Crazy Taxi"),
    ])
    _write_db(hs / "Databases", "Sega Dreamcast", [
        ("hotd2dc", "House of the Dead 2 (Dreamcast)"),
    ])

    cfg = config_mod.Config(
        roms_dir=str(roms),
        hyperspin_dir=str(hs),
    )
    config_mod.save_config(cfg)
    return tmp_path


def test_find_global_returns_matches_across_systems(cabinet):
    runner = CliRunner()
    res = runner.invoke(cli, ["find-global", "house of the dead"])
    assert res.exit_code == 0, res.output
    # All three systems carry a House of the Dead title.
    assert "MAME" in res.output
    assert "Sega Naomi" in res.output
    assert "Sega Dreamcast" in res.output
    assert "3 match" in unstyle(res.output)


def test_find_global_substring_match(cabinet):
    runner = CliRunner()
    res = runner.invoke(cli, ["find-global", "pac"])
    assert res.exit_code == 0, res.output
    assert "Pac-Man" in res.output
    assert "Pac-Man Plus" in res.output
    assert "pacman" in res.output
    assert "pacplus" in res.output
    assert "2 match" in unstyle(res.output)


def test_find_global_no_matches(cabinet):
    runner = CliRunner()
    res = runner.invoke(cli, ["find-global", "metal slug"])
    assert res.exit_code == 0
    assert "No matches" in res.output


def test_find_global_counts_what_it_does_not_list(cabinet):
    """It stopped at --limit in each system and gave that as the total."""
    for limit, listed in (("1", 1), ("2", 2)):
        out = unstyle(CliRunner().invoke(cli, ["find-global", "pac", "--limit", limit]).output)
        assert "2 match" in out and sum(name in out for name in ("pacman", "pacplus")) == listed
        assert ("Only the first 1 are listed for MAME (2)." in out) is (listed < 2)


def test_find_global_takes_any_text(cabinet):
    for query in ("[/x]", "pac[bold]"):
        res = CliRunner().invoke(cli, ["find-global", query])
        assert res.exit_code == 0 and f"No matches for '{query}'" in unstyle(res.output)


def test_find_global_exact_flag(cabinet):
    runner = CliRunner()
    substring = runner.invoke(cli, ["find-global", "Pac-Man"])
    assert substring.exit_code == 0, substring.output
    assert "2 match" in unstyle(substring.output)
    assert "Pac-Man Plus" in substring.output
    assert "pacman" in substring.output and "pacplus" in substring.output
    res = runner.invoke(cli, ["find-global", "Pac-Man", "--exact"])
    assert res.exit_code == 0, res.output
    assert "1 match" in unstyle(res.output)
    assert "Pac-Man" in res.output
    assert "pacman" in res.output
    assert "Pac-Man Plus" not in res.output
    assert "pacplus" not in res.output
