"""Videos for the helpers `install-tools --add-to-system` adds.

Every wheel helper has ``spindoctor/assets/toolkit_<key>.mp4``, and the Toolkit
wheel has ``video_Toolkit.mp4`` for the main menu.  install-tools copies them
where the wheel has no video or still; uninstall-tools removes them only while
they're still SpinDoctor's own.  Cabinets are built under tmp_path.
"""
from __future__ import annotations

from pathlib import Path

import pytest
from click import unstyle
from click.testing import CliRunner

import spindoctor.config as config_mod
from spindoctor import toolkit_helpers as th
from spindoctor.cli import cli
from spindoctor.config import Config

ASSETS = Path(__file__).resolve().parent.parent / "spindoctor" / "assets"
MENU_VIDEO = ASSETS / "video_Toolkit.mp4"


@pytest.mark.parametrize(
    "path", [ASSETS / f"toolkit_{h.key}.mp4" for h in th.WHEEL_HELPERS] + [MENU_VIDEO],
    ids=lambda p: p.stem)
def test_every_video_plays_on_windows_7(path):
    """H.264 Main profile, level 4.0 at most, no B-frames, AAC (docs/synthetic-wheel-media.md)."""
    assert path.is_file(), f"no video: {path.name}"
    data = path.read_bytes()
    at = data.find(b"avcC")
    assert at > 0, "not H.264"
    profile, compat, level = data[at + 5], data[at + 6], data[at + 7]
    assert profile == 77, f"profile_idc {profile}, must be 77 (Main)"
    assert level <= 40, f"level {level / 10}, must be 4.0 at most"
    assert not compat & 0x04, "constraint_set5 is set: HyperSpin shows the video black"
    header = data[:data.find(b"mdat")]
    assert b"avcC" in header, "the index isn't at the front (-movflags +faststart)"
    assert b"ctts" not in header, "it has B-frames (-bf 0)"
    assert b"mp4a" in header, "no AAC sound"


def test_no_video_without_a_wheel_helper():
    keys = {h.key for h in th.WHEEL_HELPERS}
    assert [p.name for p in ASSETS.glob("toolkit_*.mp4") if p.stem[len("toolkit_"):] not in keys] == []


@pytest.fixture
def cabinet(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(config_mod, "CONFIG_DIR", home / ".spindoctor")
    monkeypatch.setattr(config_mod, "CONFIG_FILE", home / ".spindoctor" / "config.json")
    config_mod.reset_override_cache()
    hs, rl = tmp_path / "hyperspin", tmp_path / "rocketlauncher"
    (rl / "Settings").mkdir(parents=True)
    for system in ("Toolkit", "Tools"):
        (hs / "Databases" / system).mkdir(parents=True)
        (hs / "Databases" / system / f"{system}.xml").write_text(
            '<?xml version="1.0" encoding="UTF-8"?>\n<menu></menu>\n', encoding="utf-8")
    config_mod.save_config(Config(roms_dir=str(tmp_path), hyperspin_dir=str(hs),
                                  rocketlauncher_dir=str(rl), emulators_dir=str(tmp_path)))
    yield hs / "Media"
    config_mod.reset_override_cache()


def _run(command, *args, system="Toolkit"):
    result = CliRunner().invoke(cli, [command, "--add-to-system", system, *args], catch_exceptions=False)
    assert result.exit_code == 0, result.output
    return unstyle(result.output)


def test_install_adds_the_entries_videos_and_the_main_menus(cabinet):
    out = _run("install-tools", "--tool", "shut-down-cabinet,refresh-all", "--apply")
    video = cabinet / "Toolkit" / "Video"
    assert sorted(p.name for p in video.iterdir()) == ["Refresh All.mp4", "Shut Down Cabinet.mp4"]
    assert (video / "Refresh All.mp4").read_bytes() == (ASSETS / "toolkit_refresh-all.mp4").read_bytes()
    assert (cabinet / "Main Menu" / "Video" / "Toolkit.mp4").read_bytes() == MENU_VIDEO.read_bytes()
    assert "added videos for 2 entry(ies)" in out
    assert "added the main menu video" in out


@pytest.mark.parametrize("ext", [".mp4", ".flv", ".png"])
def test_install_keeps_the_wheels_own_video_or_still(cabinet, ext):
    own = [cabinet / "Toolkit" / "Video" / f"Restart Cabinet{ext}",
           cabinet / "Main Menu" / "Video" / f"Toolkit{ext}"]
    for path in own:
        path.parent.mkdir(parents=True)
        path.write_bytes(b"the cabinet's own")
    out = _run("install-tools", "--tool", "restart-cabinet", "--apply")
    for path in own:
        assert [p.name for p in path.parent.iterdir()] == [path.name]
        assert path.read_bytes() == b"the cabinet's own"
    assert "kept the video or still already there" in out


def test_a_wheel_with_another_name_gets_no_main_menu_video(cabinet):
    _run("install-tools", "--tool", "restart-cabinet", "--apply", system="Tools")
    assert (cabinet / "Tools" / "Video" / "Restart Cabinet.mp4").is_file()
    assert not (cabinet / "Main Menu" / "Video").exists()


def test_dry_run_writes_no_video(cabinet):
    assert "videos" in _run("install-tools", "--tool", "restart-cabinet")
    assert not cabinet.exists()


def test_uninstall_removes_only_spindoctors_own_videos(cabinet):
    _run("install-tools", "--tool", "restart-cabinet,exit-to-windows", "--apply")
    video, menu = cabinet / "Toolkit" / "Video", cabinet / "Main Menu" / "Video" / "Toolkit.mp4"
    (video / "Exit To Windows.mp4").write_bytes(b"replaced by hand")
    assert "2 of SpinDoctor's video(s)" in _run("uninstall-tools")
    assert menu.is_file() and (video / "Restart Cabinet.mp4").is_file()  # a dry run removes nothing
    _run("uninstall-tools", "--apply")
    assert [p.name for p in video.iterdir()] == ["Exit To Windows.mp4"]
    assert not menu.exists()


def test_the_main_menu_video_stays_while_a_helper_is_left(cabinet):
    _run("install-tools", "--tool", "restart-cabinet,exit-to-windows", "--apply")
    menu = cabinet / "Main Menu" / "Video" / "Toolkit.mp4"
    _run("uninstall-tools", "--tool", "restart-cabinet", "--apply")
    assert menu.is_file()
    _run("uninstall-tools", "--tool", "exit-to-windows", "--apply")
    assert not menu.exists()
