"""``generate-media record --skip-stills``: only games with nothing.

A still in the video's place doesn't count as a video, so ``record`` picks
games that show one too (last).  On a real cabinet a hacks wheel's dry run
planned 581 games where only 1 had nothing and 580 had a still, so every run
had to name its games one by one with ``--game``.
"""
from __future__ import annotations

from pathlib import Path

import pytest
from click.testing import CliRunner

import spindoctor.config as config_mod
from spindoctor import gamecapture, genmedia, media_scan
from spindoctor.cli import cli
from spindoctor.config import save_config

from tests.gametest_helpers import build_cabinet

MP4 = b"\x00\x00\x00\x18ftypisom\x00\x00\x02\x00isomiso2" + b"\x00" * 16
PNG = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x06\x00\x00\x00\x1f\x15\xc4\x89"
JPEG = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00" + b"\x00" * 12


@pytest.fixture
def cfg(tmp_path, monkeypatch):
    """The tester's fake cabinet.  NES: Alpha has a video, Bravo a still,
    Charlie nothing, Missing has no ROM.  MAME: galaga and pacman a still."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(config_mod, "CONFIG_DIR", home)
    monkeypatch.setattr(config_mod, "CONFIG_FILE", home / "config.json")
    monkeypatch.setattr(genmedia, "CONFIG_DIR", home)
    monkeypatch.setattr(media_scan, "MANIFEST_DIR", home / "media_imports")
    config = build_cabinet(tmp_path)
    config.output_dir = str(tmp_path / "out")
    for wheel, name, ext in (("NES", "Alpha", "mp4"), ("NES", "Bravo", "png"),
                             ("MAME", "galaga", "png"), ("MAME", "pacman", "jpg")):
        video = config.media_dir / wheel / "Video"
        video.mkdir(parents=True, exist_ok=True)
        (video / f"{name}.{ext}").write_bytes({"mp4": MP4, "png": PNG, "jpg": JPEG}[ext])
    return config


def _plan(cfg, system="NES", **kwargs):
    return gamecapture.plan_capture(cfg, [genmedia.wheel_state(cfg, system)], **kwargs)


def _games(plan):
    return [g.game for g in plan.plan.games]


# ─── picking ─────────────────────────────────────────────────────────────────

def test_a_game_with_a_still_is_picked_last_and_counted(cfg):
    plan = _plan(cfg)
    assert _games(plan) == ["Charlie", "Missing", "Bravo"]
    assert plan.games == 2 and plan.stills == 1 and plan.left_stills == 0


def test_skip_stills_leaves_games_with_a_still_out(cfg):
    plan = _plan(cfg, skip_stills=True)
    assert _games(plan) == ["Charlie", "Missing"]
    assert plan.games == 1 and plan.stills == 0 and plan.left_stills == 1
    mame = _plan(cfg, "MAME", skip_stills=True)
    assert mame.games == 0 and mame.left_stills == 2


def test_skip_stills_holds_for_named_games_and_with_overwrite(cfg):
    named = _plan(cfg, patterns=["bravo"], skip_stills=True)
    assert named.games == 0 and named.left_stills == 1
    # --overwrite replaces real videos too, but still not a game's still.
    every = _plan(cfg, overwrite=True, skip_stills=True)
    assert "Alpha" in _games(every) and "Bravo" not in _games(every)
    assert every.left_stills == 1


def test_screenshots_never_pick_a_still_so_nothing_is_left_out(cfg):
    for skip in (False, True):
        plan = _plan(cfg, video=False, skip_stills=skip)
        assert _games(plan) == ["Charlie", "Missing"]
        assert plan.stills == 0 and plan.left_stills == 0


def test_only_games_that_will_be_launched_count_as_stills(cfg, tmp_path):
    assert _plan(cfg, count=1).stills == 0          # Charlie: nothing at all comes first
    assert _plan(cfg, count=2).stills == 1
    (cfg.media_dir / "NES" / "Video" / "Charlie.png").write_bytes(PNG)
    (tmp_path / "roms" / "NES" / "Bravo.nes").unlink()     # Bravo can't be launched now
    plan = _plan(cfg)
    assert [(g.game, bool(g.launch)) for g in plan.plan.games] == [
        ("Missing", False), ("Bravo", False), ("Charlie", True)]
    assert plan.stills == 1


def test_a_hidden_game_with_a_still_stays_counted_as_hidden(cfg):
    # The wheel hides games with no wheel picture: Bravo (a still), Charlie, Missing.
    (Path(cfg.hyperspin_dir) / "Settings" / "NES.ini").write_text("[filters]\nwheels_only=true\n", encoding="utf-8")
    plan = _plan(cfg, skip_stills=True)
    assert plan.games == 0 and plan.left_hidden == 3 and plan.left_stills == 0
    shown = _plan(cfg, show_hidden=True)
    assert shown.games == 2 and shown.stills == 1
    shown = _plan(cfg, show_hidden=True, skip_stills=True)
    assert _games(shown) == ["Charlie", "Missing"] and shown.left_hidden == 0 and shown.left_stills == 1


def test_a_plan_without_the_games_state_counts_no_still(cfg):
    plan = _plan(cfg)
    plan.states.clear()                             # as a resumed run's plan can be
    assert plan.stills == 0


# ─── the command ─────────────────────────────────────────────────────────────

def _dry_run(cfg, *args):
    save_config(cfg)
    result = CliRunner().invoke(cli, ["generate-media", "record", *args])
    assert result.exit_code == 0, result.output
    return " ".join(result.output.split())


def test_the_dry_run_says_how_many_only_have_a_still(cfg):
    out = _dry_run(cfg, "-s", "NES")
    assert "2 game(s) to record, 1 can't be launched." in out
    assert "1 of them only has a still; --skip-stills leaves those out." in out
    assert "left out (--skip-stills)" not in out
    assert "2 of them only have a still;" in _dry_run(cfg, "-s", "MAME")


def test_the_dry_run_with_skip_stills_says_how_many_were_left_out(cfg):
    out = _dry_run(cfg, "-s", "NES", "--skip-stills")
    assert "1 game(s) to record, 1 can't be launched." in out
    assert "1 game that only has a still is left out (--skip-stills)." in out
    assert "of them only" not in out
    out = _dry_run(cfg, "-s", "MAME", "--skip-stills")
    assert "0 game(s) to record." in out
    assert "2 games that only have a still are left out (--skip-stills)." in out
    assert "takes over the screen" not in out


def test_screenshots_say_nothing_about_stills(cfg):
    for args in (("--screenshots",), ("--screenshots", "--skip-stills")):
        out = _dry_run(cfg, "-s", "NES", *args)
        assert "1 game(s) to record, 1 can't be launched." in out
        assert "still;" not in out and "(--skip-stills)" not in out


# ─── the GUI ─────────────────────────────────────────────────────────────────

def test_the_gui_checkbox_passes_skip_stills(monkeypatch):
    from tests.test_gui import _genmedia_args, _genmedia_logic_app

    app = _genmedia_logic_app(monkeypatch)
    app._gm_record()
    assert "--skip-stills" not in _genmedia_args(app)
    app._gm_skip_stills_var.set(True)
    app._gm_record()
    assert "--skip-stills" in _genmedia_args(app)
