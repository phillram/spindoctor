"""The ``add-system`` preview says whether the wheel is on the Main Menu already."""
from __future__ import annotations

import pytest
from click.testing import CliRunner

from spindoctor.cli import cli
from spindoctor.config import Config, save_config


@pytest.mark.parametrize("staged", [False, True])
@pytest.mark.parametrize("system, listed", [("NES", True), ("SNES", False)])
def test_preview_adds_only_a_wheel_that_is_missing(isolated_config, tmp_path, system, listed, staged):
    menu = tmp_path / "hs" / "Databases" / "Main Menu" / "Main Menu.xml"
    menu.parent.mkdir(parents=True)
    menu.write_text('<menu><game name="NES"/></menu>', encoding="utf-8")
    (tmp_path / "roms").mkdir()
    save_config(Config(roms_dir=str(tmp_path / "roms"), hyperspin_dir=str(tmp_path / "hs")))
    args = ["add-system", system, "--no-system-media", "--no-game-media"]
    if staged:
        args += ["--output-dir", str(tmp_path / "stage")]
    out = " ".join(CliRunner().invoke(cli, args, catch_exceptions=False).output.split())
    assert ("already present in" in out) is listed
    assert (f"would add '{system}' to" in out) is not listed
