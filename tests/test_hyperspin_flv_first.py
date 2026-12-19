"""HyperSpin plays a game's ``.flv`` when its Video folder holds both
``<game>.flv`` and ``<game>.mp4``.

Found on a cabinet: ``check-videos`` flagged a Pinball table's 61-second
``.mp4`` (AC-3 sound) as playing silent, but on the wheel the table played
with sound, for about 20 seconds: its 18.6-second ``.flv`` (MP3 sound)
beside it, in HyperSpin 1.5.1.  A HyperSpin forum user who put old ``.flv``
and new ``.mp4`` snaps in one folder found the same (the ``.flv`` files
played).  So whatever judges or measures "the video HyperSpin plays" for a
game reads the ``.flv`` when there is one, and ``check-videos`` / ``doctor``
leave out a video that never plays, saying so.
"""
from __future__ import annotations

import pytest
from click.testing import CliRunner

from spindoctor import fileinfo, genmedia, health, media_scan, preview, videoflags
from spindoctor import idle_tour as it
from spindoctor.cli import cli
from spindoctor.config import Config, save_config
from spindoctor.health import Status, check_black_videos, check_silent_videos
from tests.test_doctor_theme_video_shape import FULL_SCREEN
from tests.test_doctor_theme_video_shape import _cabinet as _theme_cabinet
from tests.test_doctor_theme_video_shape import _flv as _sized_flv
from tests.test_doctor_theme_video_shape import _mp4 as _sized_mp4
from tests.test_doctor_theme_video_shape import _node
from tests.test_toolkit_idle_tour import FakeHyperSpin, _settings
from tests.test_toolkit_idle_tour import _flv as _timed_flv
from tests.test_toolkit_idle_tour import _mp4 as _timed_mp4
from tests.test_videoflags import MAIN, MP3, SET5, _write, flv, mp4, sound


# ─── check-videos and doctor ──────────────────────────────────────────────────

@pytest.fixture
def manifests(monkeypatch, tmp_path):
    monkeypatch.setattr(media_scan, "MANIFEST_DIR", tmp_path / "media_imports")


def _twins(tmp_path):
    """A Pinball wheel whose tables have an ``.mp4``, an ``.flv`` or both."""
    media = tmp_path / "HyperSpin" / "Media"
    pinball = media / "Pinball" / "Video"
    _write(pinball / "Marvel - A-Force.mp4", mp4(MAIN, audio=sound(b"ac-3")))   # silent, but never plays
    _write(pinball / "Marvel - A-Force.flv", flv(MAIN))
    _write(pinball / "Black Knight.mp4", mp4(SET5))                             # black, but never plays
    _write(pinball / "Black Knight.flv", flv(SET5))                             # the one that plays: black
    _write(pinball / "Cosmic Cart.MP4", mp4(MAIN, audio=MP3))                   # no .flv: plays silent
    _write(pinball / "dragon.flv", flv(MAIN))                                   # names match in any case
    _write(pinball / "Dragon.mp4", mp4(MAIN, audio=MP3))
    _write(pinball / "Elvira.mp4", mp4(MAIN))                                   # plays, nothing wrong
    _write(pinball / "Elvira.png", b"\x89PNG\r\n\x1a\n")                        # a still beside it is no video
    return media


def test_a_video_beside_an_flv_of_its_name_is_left_out(tmp_path):
    media = _twins(tmp_path)
    scan = videoflags.find_videos(videoflags.video_folders(media))
    assert [(v.system, v.path.name) for v in scan.unplayed] == [
        ("Pinball", "Black Knight.mp4"),
        ("Pinball", "Dragon.mp4"),
        ("Pinball", "Marvel - A-Force.mp4"),
    ]
    assert scan.read == 5           # the three .flv, Cosmic Cart and Elvira
    assert [v.path.name for v in scan.black] == ["Black Knight.flv"]
    assert [(v.path.name, v.codec) for v in scan.silent] == [("Cosmic Cart.MP4", "MP3")]
    assert [v.path.name for v in videoflags.find_black_videos(videoflags.video_folders(media)).unplayed] == [
        "Black Knight.mp4", "Dragon.mp4", "Marvel - A-Force.mp4"]


def test_check_videos_names_the_videos_it_left_out(tmp_path, config_home, manifests):
    media = _twins(tmp_path)
    save_config(Config(hyperspin_dir=str(media.parent)))
    result = CliRunner().invoke(cli, ["check-videos", "-s", "Pinball"])
    assert result.exit_code == 0, result.output
    assert "5 video(s) read in 1 wheel(s): 1 HyperSpin shows black" in result.output
    assert "1 with sound HyperSpin can't play" in result.output
    assert ("3 video(s) not checked: HyperSpin plays the .flv of the same name instead.\n"
            "  Pinball > Black Knight.mp4\n"
            "  Pinball > Dragon.mp4\n"
            "  Pinball > Marvel - A-Force.mp4\n") in result.output
    assert "Marvel - A-Force.mp4 (AC-3)" not in result.output


def test_check_videos_with_nothing_left_out_says_nothing_of_it(tmp_path, config_home, manifests):
    media = tmp_path / "HyperSpin" / "Media"
    _write(media / "Pinball" / "Video" / "Elvira.mp4", mp4(MAIN))
    save_config(Config(hyperspin_dir=str(media.parent)))
    result = CliRunner().invoke(cli, ["check-videos", "--all"])
    assert result.exit_code == 0, result.output
    assert "not checked" not in result.output


def test_doctor_says_which_videos_it_left_out(tmp_path):
    media = _twins(tmp_path)
    cfg = Config(hyperspin_dir=str(media.parent))
    black = check_black_videos(cfg)
    assert black.status == Status.WARN
    assert black.detail.startswith("1 of 5 videos play black in HyperSpin")
    assert black.detail.endswith("; 3 left out, as HyperSpin plays the .flv of the same name")
    assert black.children[0].detail == "1 black: Black Knight.flv"
    silent = check_silent_videos(cfg)
    assert silent.detail == ("1 of 5 videos play silent in HyperSpin (their sound isn't AAC), on 1 wheel; "
                             "3 left out, as HyperSpin plays the .flv of the same name")
    assert silent.children[0].detail == "1 silent (1 MP3): Cosmic Cart.MP4"


def test_doctor_ok_still_says_which_videos_it_left_out(tmp_path):
    folder = tmp_path / "HyperSpin" / "Media" / "Pinball" / "Video"
    _write(folder / "Marvel - A-Force.mp4", mp4(SET5, audio=sound(b"ac-3")))
    _write(folder / "Marvel - A-Force.flv", flv(MAIN))
    cfg = Config(hyperspin_dir=str(tmp_path / "HyperSpin"))
    black, silent = check_black_videos(cfg), check_silent_videos(cfg)
    assert black.status == silent.status == Status.OK
    assert black.detail == ("1 video read, none with the H.264 flag HyperSpin shows black; "
                            "1 left out, as HyperSpin plays the .flv of the same name")
    assert silent.detail == ("1 video read, none with sound HyperSpin can't play; "
                             "1 left out, as HyperSpin plays the .flv of the same name")


# ─── the theme's video box ────────────────────────────────────────────────────

def test_the_theme_shape_check_reads_the_flv(tmp_path):
    folder = tmp_path / "Video"
    for name in ("Game.mp4", "Game.flv", "Game.png", "Other.mp4", "Other.png", "Still.png"):
        _write(folder / name, b"x")
    assert health._hs_game_videos(folder) == {"game": "Game.flv", "other": "Other.mp4", "still": "Still.png"}
    # A 16:9 .mp4 fills the full-screen box; the 4:3 .flv HyperSpin plays there is stretched.
    cfg, _hs = _theme_cabinet(tmp_path / "cab", {"Pinball": {"box": FULL_SCREEN, "videos": {
        "Table.mp4": _sized_mp4(1920, 1080), "Table.flv": _sized_flv(320, 240)}}})
    node = _node(health.check_theme_video_shape(cfg), "Pinball")
    assert node.status == Status.WARN and "its videos are 4:3" in node.detail
    # theme-fill sizes a game's box for the .flv too: test_theme_fill_video_box.py.


# ─── the idle tour ────────────────────────────────────────────────────────────

def test_the_idle_tour_times_the_flv(tmp_path):
    fake = FakeHyperSpin(tmp_path / "HyperSpin")
    tour = it.Tour(_settings(), fake, [].append, "")
    tour.attach(fake.hyperspin_pid())
    video = fake.folder / "Media" / "Pinball" / "Video"
    _timed_mp4(video / "Marvel - A-Force.mp4", 61.0)
    _timed_flv(video / "Marvel - A-Force.flv", 18.6)
    assert tour.video_seconds("Pinball", "Marvel - A-Force") == 18.6
    _timed_mp4(video / "Elvira.mp4", 45.0)
    assert tour.video_seconds("Pinball", "Elvira") == 45.0
    # A repeat is told by the file that plays: this .flv is a copy of another game's.
    (video / "Copy.flv").write_bytes((video / "Marvel - A-Force.flv").read_bytes())
    assert tour._video_key("Pinball", "Copy") == tour._video_key("Pinball", "Marvel - A-Force")
    assert tour._video_key("Pinball", "Elvira") != tour._video_key("Pinball", "Marvel - A-Force")


# ─── what other commands show as a game's video ───────────────────────────────

def test_inspect_preview_and_main_menu_clips_take_the_flv(tmp_path, config_home):
    media = tmp_path / "HyperSpin" / "Media"
    folder = media / "Pinball" / "Video"
    _write(folder / "Table.mp4", mp4(MAIN))
    _write(folder / "Table.flv", flv(MAIN))
    assert fileinfo.find_media_file("Table", "Pinball", "video", media).path.name == "Table.flv"
    assert preview._resolve_paths(media / "Pinball", "Table")["video"].name == "Table.flv"
    _write(tmp_path / "HyperSpin" / "Databases" / "Pinball" / "Pinball.xml",
           b'<menu><game name="Table"><description>Table</description></game></menu>')
    _write(tmp_path / "HyperSpin" / "Databases" / "Main Menu" / "Main Menu.xml",
           b'<menu><game name="Pinball"/></menu>')
    cfg = Config(hyperspin_dir=str(tmp_path / "HyperSpin"))
    job = genmedia.plan_menu_video(genmedia.wheel_state(cfg, genmedia.MAIN_MENU), genmedia.wheel_state(cfg, "Pinball"))
    assert [p.name for p in job.clips] == ["Table.flv"]
