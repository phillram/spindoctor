"""``generate-media record --size``: the box each recorded clip and still is
fitted into.

It was always 640x480, though a game is recorded up to 1280 wide, so a 16:9
game came out 640x360: soft in a theme whose 16:9 video box covers half a
1920x1080 screen or more.  ``--size 1280x720`` keeps more of the take; the
clip keeps the game's shape as before, and the default stays 640x480.

Driven by the launch tester's fake Windows and the recorder tests' fake
ffmpeg, so no program is started and no screen is recorded.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest
from click.testing import CliRunner

import spindoctor.config as config_mod
from spindoctor import clips, gamecapture, gametest, genmedia, media_scan
from spindoctor.cli import cli
from spindoctor.config import save_config

from tests.gametest_helpers import GameBehaviour, build_cabinet
from tests.test_gamecapture import MOVING, Desktop, FakeSound, FakeTools

#: A 4:3 game in the middle of a 1280x720 take (MOVING), and a 16:9 one filling it.
FOUR_THREE = MOVING
WIDE = dict(MOVING, crop=None)


class Tools(FakeTools):
    """The recorder tests' fake ffmpeg, which also keeps what each still was asked for."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.stills: list = []

    def make_still(self, take, out, **kwargs):
        self.stills.append(kwargs)
        return super().make_still(take, out, **kwargs)


@pytest.fixture
def cfg(tmp_path, monkeypatch):
    """The tester's fake cabinet: NES has Alpha, Bravo and Charlie to record."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(config_mod, "CONFIG_DIR", home)
    monkeypatch.setattr(config_mod, "CONFIG_FILE", home / "config.json")
    monkeypatch.setattr(genmedia, "CONFIG_DIR", home)
    monkeypatch.setattr(media_scan, "MANIFEST_DIR", home / "media_imports")
    monkeypatch.setattr(FakeSound, "made", [])
    config = build_cabinet(tmp_path)
    config.output_dir = str(tmp_path / "out")
    return config


def _desktop(cfg, *behaviours, analyzes=()):
    fake = Desktop(Path(cfg.rocketlauncher_dir), list(behaviours))
    FakeSound.clock = fake
    return fake, Tools(fake, *analyzes)


def _record(cfg, fake, tools, **capture):
    plan = gamecapture.plan_capture(cfg, [genmedia.wheel_state(cfg, "NES")])
    stage = genmedia.Stage.create(genmedia.stage_root(cfg), "recordings")
    settings = gamecapture.CaptureSettings(**{"wait": 5, "settle": 10, "seconds": 20, **capture})
    results: list = []
    done = gamecapture.record(
        cfg, plan, settings, stage, fake, tools, sound_factory=FakeSound, cleanup="off",
        on_result=lambda n, total, item, result, left: results.append((item.game, result.status, result.reason)))
    return done, stage, results


def _not_starting() -> GameBehaviour:
    """Nothing opens: the game didn't start."""
    return GameBehaviour(window_after=None, emulator="")


def _flat(text: str) -> str:
    """*text* on one line, as Rich's wrapping doesn't matter here."""
    return " ".join(text.split())


# ─── the run ─────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("game, size, made", [
    (FOUR_THREE, None, (640, 480)),             # as before
    (WIDE, None, (640, 360)),                   # as before: soft in a large 16:9 box
    (FOUR_THREE, (1280, 720), (960, 720)),      # keeps its shape
    (WIDE, (1280, 720), (1280, 720)),
    (WIDE, (960, 720), (960, 540)),
    (FOUR_THREE, (320, 240), (320, 240)),
])
def test_each_clip_fits_inside_the_size_keeping_its_shape(cfg, game, size, made):
    fake, tools = _desktop(cfg, analyzes=[clips.Analysis(**game)] * 3)
    done, stage, results = _record(cfg, fake, tools, **({"size": size} if size else {}))
    assert [s for _g, s, _r in results] == ["PASS", "PASS", "PASS"] and done.run.finished
    assert [c["size"] for c in tools.clips] == [made] * 3
    assert len(stage.items) == 3


def test_a_still_fits_inside_it_too(cfg):
    """A take that stands still becomes a still, at the same size a clip would have."""
    fake, tools = _desktop(cfg, analyzes=[clips.Analysis(**dict(WIDE, frozen=34.0)),
                                          clips.Analysis(**dict(FOUR_THREE, frozen=34.0))])
    _done, _stage, results = _record(cfg, fake, tools, size=(1280, 720))
    assert [s for _g, s, _r in results] == ["WARN", "WARN", "PASS"]
    assert [s["size"] for s in tools.stills] == [(1280, 720), (960, 720)]
    assert [c["size"] for c in tools.clips] == [(960, 720)]


def test_640x480_is_the_default():
    assert gamecapture.CaptureSettings().size == clips.CLIP_SIZE == (640, 480)


def test_a_run_keeps_its_size_for_resume(cfg):
    fake, tools = _desktop(cfg, _not_starting())
    done, _stage, _results = _record(cfg, fake, tools, size=(1280, 720), stop_after_failures=1)
    assert done.halted
    _run_dir, info = gamecapture.unfinished_run(cfg)
    assert info["capture"]["size"] == [1280, 720]       # saved in run.json
    assert gamecapture.resumed_settings(info).size == (1280, 720)


@pytest.mark.parametrize("saved", [
    "missing", None, [1281, 720], [1280, 962], [1282, 720], [158, 120], [160, 118], [640], [640, 480, 1],
    "1280x720", {"width": 1280}, [True, False],
])
def test_older_runs_and_odd_sizes_carry_on_at_640x480(saved):
    capture = {"seconds": 20} if saved == "missing" else {"seconds": 20, "size": saved}
    assert gamecapture.resumed_settings({"capture": capture}).size == (640, 480)


@pytest.mark.parametrize("saved, size", [([1280, 720], (1280, 720)), ([160, 120], (160, 120)),
                                         ([1280, 960], (1280, 960)), ((960, 720), (960, 720))])
def test_a_saved_size_carries_on(saved, size):
    assert gamecapture.resumed_settings({"capture": {"size": saved}}).size == size


# ─── the command ─────────────────────────────────────────────────────────────

def _cli(*args):
    return CliRunner().invoke(cli, ["generate-media", "record", *args])


@pytest.fixture
def desktop(cfg, monkeypatch):
    """The whole command on the fake Windows."""
    from spindoctor import _loopback

    fake, tools = _desktop(cfg)
    save_config(cfg)
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(gametest, "WindowsPlatform", lambda: fake)
    monkeypatch.setattr(clips, "find_tools", lambda config: tools)
    monkeypatch.setattr(_loopback, "LoopbackRecorder", FakeSound)
    return fake, tools


def test_the_command_records_at_the_size_given(desktop):
    fake, tools = desktop
    result = _cli("-s", "NES", "--wait", "5", "--seconds", "20", "--size", "1280x720", "--apply", "--yes")
    out = _flat(result.output)
    assert result.exit_code == 0, result.output
    assert "Each video and still fits inside 1280x720, keeping the game's shape (--size)." in out
    assert [c["size"] for c in tools.clips] == [(960, 720)] * 3 and len(fake.launches) == 3


def test_the_plan_says_the_size_only_when_it_isnt_the_default(desktop):
    assert "--size" not in _flat(_cli("-s", "NES").output)
    assert "--size" not in _flat(_cli("-s", "NES", "--size", "640x480").output)
    assert "Each still fits inside 1280x720" in _flat(_cli("-s", "NES", "--screenshots", "--size", "1280x720").output)


def test_resume_carries_on_at_the_runs_size(desktop):
    fake, tools = desktop
    fake.behaviours = [_not_starting()]
    out = _flat(_cli("-s", "NES", "--wait", "5", "--seconds", "20", "--size", "1280x720",
                     "--stop-after-failures", "1", "--apply", "--yes").output)
    assert "Stopped early" in out and tools.clips == []
    out = _flat(_cli("--resume", "--apply", "--yes").output)       # no --size: the run's own
    assert "2 game(s) left" in out and "fits inside 1280x720" in out
    assert [c["size"] for c in tools.clips] == [(960, 720)] * 2


@pytest.mark.parametrize("size, why", [
    ("1920x1080", "use at most 1280x960: a game is recorded at most 1280 wide"),
    ("1280x962", "use at most 1280x960"),
    ("1281x720", "use even numbers from 160x120 to 3840x2160"),
    ("100x100", "use even numbers from 160x120 to 3840x2160"),
    ("big", "use WIDTHxHEIGHT"),
])
def test_sizes_it_cant_make_are_refused_before_anything_launches(desktop, size, why):
    fake, _tools = desktop
    result = _cli("-s", "NES", "--size", size, "--apply", "--yes")
    assert result.exit_code == 2 and why in _flat(result.output) and fake.launches == []


def test_the_option_is_in_the_help():
    out = _flat(_cli("--help").output)
    assert "--size WIDTHxHEIGHT The box each clip and still is fitted into, keeping the game's shape" in out
    assert "--resume keeps the run's own." in out
    assert 'spindoctor generate-media record -s "PC Games" --size 1280x720 --apply' in out
