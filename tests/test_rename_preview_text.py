"""The plan ``rename`` and ``clone`` print shows names, not Rich markup."""
from __future__ import annotations

import pytest
from click.testing import CliRunner

from spindoctor.cli import cli
from spindoctor.config import Config, save_config


@pytest.mark.parametrize("verb", ["rename", "clone"])
def test_the_database_row_shows_a_dash_and_the_whole_name(isolated_config, tmp_path, verb):
    old, new = "Mario [b1]", "Mario [red]"
    database = tmp_path / "hs" / "Databases" / "NES" / "NES.xml"
    database.parent.mkdir(parents=True)
    database.write_text(f'<menu><game name="{old}"><description>{old}</description></game></menu>', encoding="utf-8")
    (tmp_path / "roms" / "NES").mkdir(parents=True)
    (tmp_path / "roms" / "NES" / f"{old}.nes").touch()
    save_config(Config(roms_dir=str(tmp_path / "roms"), hyperspin_dir=str(tmp_path / "hs")))
    result = CliRunner().invoke(cli, [verb, "-s", "NES", "--game", old, "--to", new], catch_exceptions=False)
    assert result.exit_code == 0, result.output
    row, = [line for line in result.output.splitlines() if line.split()[:1] == ["db"]]
    assert "[dim]" not in row and row.count("—") == 2
    # A narrow console wraps the note, so compare without the blanks.
    assert f"{verb} {old!r} -> {new!r}".replace(" ", "") in "".join(result.output.split())
