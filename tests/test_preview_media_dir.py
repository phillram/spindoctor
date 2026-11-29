"""`preview --media-dir`: look at a staged batch before it goes in.

`preview` read only HyperSpin's own Media folder, so wheel logos that
`fetch-media --output-dir` had staged couldn't be looked at with SpinDoctor
until they were already on the wheel. `--media-dir` renders from another
Media folder: the staging folder, or the folder that holds its `Media`.
"""
from __future__ import annotations

from click.testing import CliRunner

from spindoctor.cli import cli
from spindoctor.preview import resolve_media_base
from tests.helpers import build_nes_library


def _stage(tmp_path):
    stage = tmp_path / "stage"
    wheel = stage / "Media" / "nes" / "Images" / "Wheel"
    wheel.mkdir(parents=True)
    (wheel / "zelda.png").write_bytes(b"staged logo")
    return stage


def test_media_dir_accepts_the_folder_or_its_media(tmp_path):
    stage = _stage(tmp_path)
    assert resolve_media_base(stage) == stage / "Media"
    assert resolve_media_base(stage / "Media") == stage / "Media"


def test_preview_renders_only_what_the_staged_folder_holds(tmp_path, config_home):
    build_nes_library(tmp_path)          # mario, zelda, contra with live wheels and snaps
    stage = _stage(tmp_path)
    out = tmp_path / "out"

    result = CliRunner().invoke(cli, ["preview", "--system", "nes", "--media-dir", str(stage),
                                      "--output-dir", str(out)])

    assert result.exit_code == 0, result.output
    page = (out / "index.html").read_text(encoding="utf-8")
    assert (stage / "Media" / "nes" / "Images" / "Wheel" / "zelda.png").resolve().as_uri() in page
    assert "Super Mario" not in page and "Contra" not in page     # no staged media
    assert (tmp_path / "hs" / "Media").resolve().as_uri() not in page


def test_without_media_dir_preview_reads_hyperspins_media(tmp_path, config_home):
    build_nes_library(tmp_path)
    out = tmp_path / "out"
    result = CliRunner().invoke(cli, ["preview", "--system", "nes", "--output-dir", str(out)])
    assert result.exit_code == 0, result.output
    page = (out / "index.html").read_text(encoding="utf-8")
    assert "Super Mario" in page and "Contra" in page
