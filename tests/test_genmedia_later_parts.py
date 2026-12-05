"""``generate-media``: a later disk, side or tape takes its first part's video.

A game on several disks, sides or tapes is one wheel entry per part ("(Disk
2)", "(Side B)"), and only its first boots into the game.  On a real cabinet
``record`` launched each part on its own: Commodore 64 "Hollywood Squares
(USA) (Side B)" and "Realms of Darkness (USA) (Disk 2) (Adventure 2)" and
Apple II "Under Fire (USA) (Disk 6) (Play)" were recorded as garbage, "FILE
NOT FOUND" and "SYNTAX ERROR".  Like wheel pictures, which reuse the same
game's picture, a later part now gets its first part's video (or still),
copied into staging, so ``put-in`` puts it in and ``undo`` takes it out.

Driven by the launch tester's fake Windows and the recorder tests' fake
ffmpeg, so no program is started and no screen is recorded.
"""
from __future__ import annotations

import csv
import json
import sys
from pathlib import Path

import pytest
from click.testing import CliRunner

import spindoctor.config as config_mod
from spindoctor import clips, gamecapture, gametest, genmedia, media_scan
from spindoctor.cli import cli
from spindoctor.config import save_config

from tests.gametest_helpers import _db, _write, build_cabinet
from tests.test_gamecapture import Desktop, FakeSound, FakeTools

#: Real files' first bytes, so a check of what a file holds sees media.
MP4 = b"\x00\x00\x00\x18ftypisom\x00\x00\x02\x00isomiso2" + b"\x00" * 16
PNG = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x01\x40\x00\x00\x00\xc8\x08\x06\x00\x00\x00" + b"\x00" * 16

C64 = "Commodore 64"
REALMS_1 = "Realms of Darkness (USA) (Disk 1) (Adventure 1)"
REALMS_2 = "Realms of Darkness (USA) (Disk 2) (Adventure 2)"
SQUARES_A = "Hollywood Squares (USA) (Side A)"
SQUARES_B = "Hollywood Squares (USA) (Side B)"
FIRE_1 = "Under Fire (USA) (Disk 1)"
FIRE_6 = "Under Fire (USA) (Disk 6) (Play)"
SINGLE = "Pac-Man (USA)"


# ─── names ───────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("name, base", [
    (REALMS_2, "Realms of Darkness (USA)"),
    (SQUARES_B, "Hollywood Squares (USA)"),
    ("Arthur - The Quest for Excalibur (USA) (Disk 1 Side B)", "Arthur - The Quest for Excalibur (USA)"),
    ("Arthur - The Quest for Excalibur (USA) (Disk 2 Side A)", "Arthur - The Quest for Excalibur (USA)"),
    ("Fire & Forget II - The Death Convoy (Europe) (Disk 1sb)", "Fire & Forget II - The Death Convoy (Europe)"),
    ("Gate, The (USA) (Disk 3) (Save)", "Gate, The (USA)"),
    ("Spy vs Spy (Europe) (Tape 2) (Multi Player)", "Spy vs Spy (Europe)"),
    ("Final Fantasy VII (USA) (Disc 2)", "Final Fantasy VII (USA)"),
    ("Game (Disk2)", "Game"),
    ("Game (Disk 2 of 3) (USA)", "Game"),
    # One piece: no part named.
    (SINGLE, ""),
    ("Hidden, The (USA)", ""),
    ("Side Arms - Hyper Dyne (Japan)", ""),
    ("Some Game (USA) (Side Arms)", ""),
    ("Some Game (USA) (Diskette)", ""),
    ("(Disk 2)", ""),
])
def test_the_whole_game_is_the_name_up_to_its_first_part(name, base):
    assert genmedia.part_base(name) == base


@pytest.mark.parametrize("name, rank", [
    ("A (Disk 1)", (1, 1)), ("A (Side A)", (1, 1)), ("A (Side B)", (1, 2)),
    ("A (Disk 1 Side A)", (1, 1)), ("A (Disk 1 Side B)", (1, 2)), ("A (Disk 2 Side A)", (2, 1)),
    ("A (Disk 1sa)", (1, 1)), ("A (Disk 1sb)", (1, 2)), ("A (Disk 2)", (2, 1)), ("A (Disk 10)", (10, 1)),
    ("A (Disk 3) (Save)", (3, 1)), ("A (Disk 2 of 3)", (2, 1)), ("A (Tape 2)", (2, 1)),
    ("A (Disc 2)", (2, 1)), ("A (Disk B)", (2, 1)), ("A (Disk 1) (Side 2)", (1, 2)), ("A (USA)", (1, 1)),
])
def test_parts_are_ranked_disk_first_then_side(name, rank):
    assert genmedia.part_rank(name) == rank


# ─── the wheel ───────────────────────────────────────────────────────────────

@pytest.fixture
def cfg(tmp_path, monkeypatch):
    """The tester's fake cabinet (build_cabinet), with SpinDoctor's own folder in *tmp_path*."""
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


def _wheel(cfg, games, media=(), ini: str = "") -> Path:
    """A Commodore 64 wheel RocketLauncher can launch, with *games* and
    *media* (file names in its Video folder).  Returns the Video folder."""
    roms = Path(cfg.roms_dir) / C64
    _db(cfg.databases_dir / C64 / f"{C64}.xml", [(g, "Adventure") for g in games])
    for game in games:
        _write(roms / f"{game}.d64", "disk")
    rl = Path(cfg.rocketlauncher_dir)
    _write(rl / "Settings" / C64 / "Emulators.ini",
           f"[ROMS]\nDefault_Emulator=Nestopia\nRom_Path={roms}\n\n"
           f"[Nestopia]\nEmu_Path={Path(cfg.emulators_dir) / 'nestopia.exe'}\nRom_Extension=d64\n")
    if ini:
        _write(Path(cfg.hyperspin_dir) / "Settings" / f"{C64}.ini", ini)
    video = cfg.media_dir / C64 / "Video"
    video.mkdir(parents=True, exist_ok=True)
    for name in media:
        (video / name).write_bytes((MP4 if name.endswith(".mp4") else PNG) + name.encode())
    return video


def _state(cfg):
    return {g.name: g for g in genmedia.wheel_state(cfg, C64).games}


def _from(cfg):
    return {name: source.name for name, source in genmedia.wheel_state(cfg, C64).parts.items()}


def _takes(cfg, name):
    wheel = genmedia.wheel_state(cfg, C64)
    game = next(g for g in wheel.games if g.name == name)
    return genmedia.takes_part_video(game, wheel.from_part(game))


def test_a_later_part_takes_its_first_parts_video_or_still(cfg):
    _wheel(cfg, [REALMS_1, REALMS_2, SQUARES_A, SQUARES_B, FIRE_1, FIRE_6, SINGLE],
           [f"{REALMS_1}.mp4", f"{SQUARES_A}.png"])
    assert _from(cfg) == {REALMS_2: REALMS_1, SQUARES_B: SQUARES_A}
    assert _state(cfg)[REALMS_2].video == "no"           # HyperSpin still shows nothing for it
    assert _takes(cfg, REALMS_2) and _takes(cfg, SQUARES_B)
    # No part of Under Fire has media: nothing changes for it.
    assert not _takes(cfg, FIRE_6) and not _takes(cfg, FIRE_1) and not _takes(cfg, SINGLE)


def test_disk_1_side_a_wins_and_earlier_parts_take_nothing(cfg):
    games = ["Arthur (USA) (Disk 1 Side A)", "Arthur (USA) (Disk 1 Side B)", "Arthur (USA) (Disk 2 Side A)",
             "Arthur (USA) (Disk 3)",
             "Cops (Europe) (Disk 1) (Unl)", "Cops (Europe) (Disk 2) (Unl)", "Cops (Europe) (Disk 3) (Unl)",
             "Jet, The (USA) (Disk 1)", "Jet, The (USA) (Disk 1) (Docs)",
             "Convoy (Europe) (Disk 1sa)", "Convoy (Europe) (Disk 1sb)",
             "Trip (USA) (Disk 1)", "Trip (Europe) (Disk 2)"]
    _wheel(cfg, games, ["Arthur (USA) (Disk 1 Side A).mp4", "Arthur (USA) (Disk 2 Side A).mp4",
                        "Cops (Europe) (Disk 2) (Unl).mp4", "Jet, The (USA) (Disk 1).mp4",
                        "Jet, The (USA) (Disk 1) (Docs).png", "Convoy (Europe) (Disk 1sa).mp4",
                        "Trip (USA) (Disk 1).mp4"])
    links = _from(cfg)
    # Disk 1 / Side A is the one to copy, also over Disk 2's own video.
    assert links["Arthur (USA) (Disk 1 Side B)"] == "Arthur (USA) (Disk 1 Side A)"
    assert links["Arthur (USA) (Disk 2 Side A)"] == "Arthur (USA) (Disk 1 Side A)"
    assert links["Arthur (USA) (Disk 3)"] == "Arthur (USA) (Disk 1 Side A)"
    # Disk 1 without media is no later part of Disk 2: it is recorded as before.
    assert "Cops (Europe) (Disk 1) (Unl)" not in links
    assert links["Cops (Europe) (Disk 3) (Unl)"] == "Cops (Europe) (Disk 2) (Unl)"
    # A docs disk numbered like the first: the plain name is the first.
    assert links["Jet, The (USA) (Disk 1) (Docs)"] == "Jet, The (USA) (Disk 1)"
    assert "Jet, The (USA) (Disk 1)" not in links
    assert links["Convoy (Europe) (Disk 1sb)"] == "Convoy (Europe) (Disk 1sa)"
    # Another region's disk is another game.
    assert "Trip (Europe) (Disk 2)" not in links
    assert not _takes(cfg, "Arthur (USA) (Disk 2 Side A)")   # it has a video
    # Its own still: the first part's video is better than that.
    assert _takes(cfg, "Jet, The (USA) (Disk 1) (Docs)")


def test_what_a_copy_fills():
    first = genmedia.GameState(C64, REALMS_1, "Realms", REALMS_1, video="yes")
    still = genmedia.GameState(C64, REALMS_1, "Realms", REALMS_1, video="still")

    def takes(video, source=first):
        return genmedia.takes_part_video(genmedia.GameState(C64, REALMS_2, "Realms", REALMS_2, video=video), source)

    assert takes("no") and takes("placeholder") and takes("still") and takes("no", still)
    assert not takes("still", still) and not takes("yes") and not takes("parent") and not takes("no", None)


# ─── record's plan ───────────────────────────────────────────────────────────

def _plan(cfg, **kwargs):
    return gamecapture.plan_capture(cfg, [genmedia.wheel_state(cfg, C64)], **kwargs)


def _copies(plan):
    return {c.game.name: (c.source.name, c.file.name, c.media) for c in plan.copies}


def test_record_copies_instead_of_launching_later_parts(cfg):
    _wheel(cfg, [REALMS_1, REALMS_2, SQUARES_A, SQUARES_B, FIRE_1, FIRE_6, SINGLE],
           [f"{REALMS_1}.mp4", f"{SQUARES_A}.png"])
    plan = _plan(cfg)
    assert _copies(plan) == {REALMS_2: (REALMS_1, f"{REALMS_1}.mp4", "video"),
                             SQUARES_B: (SQUARES_A, f"{SQUARES_A}.png", "still")}
    # Side A has only a still, so it is recorded; Under Fire has no media anywhere: every part as before.
    assert sorted(g.game for g in plan.plan.games) == sorted([SQUARES_A, FIRE_1, FIRE_6, SINGLE])
    # --count counts the games launched only.
    plan = _plan(cfg, count=1)
    assert plan.games == 1 and len(plan.copies) == 2
    # --no-copy launches them as before.
    plan = _plan(cfg, copy_parts=False)
    assert not plan.copies and REALMS_2 in {g.game for g in plan.plan.games}
    # Named, a later part still takes the copy.
    plan = _plan(cfg, patterns=["*Disk 2*"])
    assert _copies(plan) == {REALMS_2: (REALMS_1, f"{REALMS_1}.mp4", "video")} and plan.games == 0


def test_screenshots_overwrite_and_a_still_of_its_own(cfg):
    _wheel(cfg, [REALMS_1, REALMS_2, SQUARES_A, SQUARES_B, "Jet (USA) (Disk 1)", "Jet (USA) (Disk 2)"],
           [f"{REALMS_1}.mp4", f"{REALMS_2}.png", f"{SQUARES_A}.png", f"{SQUARES_B}.png",
            "Jet (USA) (Disk 1).mp4", "Jet (USA) (Disk 2).mp4"])
    plan = _plan(cfg)
    # Its own still: the first part's video goes in beside it.  A still where the first part has only a
    # still is left out, rather than launched alone.
    assert _copies(plan) == {REALMS_2: (REALMS_1, f"{REALMS_1}.mp4", "video")}
    assert plan.left_parts == 1 and SQUARES_B not in {g.game for g in plan.plan.games}
    # Screenshots only: a still is all a game needs, so nothing is copied or launched for them.
    plan = _plan(cfg, video=False)
    assert not plan.copies and not plan.left_parts and plan.games == 0
    # --overwrite: the later parts get the first part's media over their own.
    plan = _plan(cfg, overwrite=True)
    assert _copies(plan) == {REALMS_2: (REALMS_1, f"{REALMS_1}.mp4", "video"),
                             SQUARES_B: (SQUARES_A, f"{SQUARES_A}.png", "still"),
                             "Jet (USA) (Disk 2)": ("Jet (USA) (Disk 1)", "Jet (USA) (Disk 1).mp4", "video")}
    assert {g.game for g in plan.plan.games} == {REALMS_1, SQUARES_A, "Jet (USA) (Disk 1)"}


def test_hidden_later_parts_are_left_out_like_any_hidden_game(cfg):
    _wheel(cfg, [REALMS_1, REALMS_2], [f"{REALMS_1}.mp4"], ini="[filters]\nwheels_only=true\n")
    wheel = cfg.media_dir / C64 / "Images" / "Wheel"
    wheel.mkdir(parents=True)
    (wheel / f"{REALMS_1}.png").write_bytes(PNG)
    plan = _plan(cfg)
    assert not plan.copies and plan.left_hidden == 1
    assert _copies(_plan(cfg, show_hidden=True)) == {REALMS_2: (REALMS_1, f"{REALMS_1}.mp4", "video")}


# ─── the command ─────────────────────────────────────────────────────────────

def _flat(text: str) -> str:
    return " ".join(text.split())


def _cli(*args):
    return CliRunner().invoke(cli, ["generate-media", *args])


@pytest.fixture
def desktop(cfg, monkeypatch):
    """The whole command on the fake Windows."""
    from spindoctor import _loopback

    fake = Desktop(Path(cfg.rocketlauncher_dir), [])
    FakeSound.clock = fake
    tools = FakeTools(fake)
    save_config(cfg)
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(gametest, "WindowsPlatform", lambda: fake)
    monkeypatch.setattr(clips, "find_tools", lambda config: tools)
    monkeypatch.setattr(_loopback, "LoopbackRecorder", FakeSound)
    return fake


def test_the_dry_run_names_the_copies_and_makes_nothing(cfg, desktop):
    _wheel(cfg, [REALMS_1, REALMS_2, SQUARES_A, SQUARES_B, SINGLE], [f"{REALMS_1}.mp4", f"{SQUARES_A}.png"])
    result = _cli("record", "-s", C64)
    out = _flat(result.output)
    assert result.exit_code == 0, result.output
    assert "2 game(s) to record." in out
    assert ("2 game(s) are a later disk, side or tape of a game whose first part has a video or still, so that "
            "is copied to them (") in out
    assert ") instead: launched alone, they show little of the game. --no-copy records them." in out
    assert f"{C64} > {REALMS_2} uses {REALMS_1}'s video" in out
    assert f"{C64} > {SQUARES_B} uses {SQUARES_A}'s still" in out
    assert "Nothing was launched." in out and not desktop.launches
    assert not genmedia.list_stages(genmedia.stage_root(cfg))
    out = _flat(_cli("record", "-s", C64, "--no-copy").output)
    assert "4 game(s) to record." in out and "copied" not in out


def test_copies_alone_launch_nothing_and_go_in_and_out_like_anything_made(cfg, monkeypatch):
    video = _wheel(cfg, [REALMS_1, REALMS_2, SQUARES_A, SQUARES_B], [f"{REALMS_1}.mp4", f"{SQUARES_A}.mp4"])
    save_config(cfg)

    def no_launch(*_args, **_kwargs):
        raise AssertionError("copies need no launch")

    monkeypatch.setattr(gametest, "WindowsPlatform", no_launch)
    monkeypatch.setattr(clips, "find_tools", no_launch)
    out = _flat(_cli("record", "-s", C64).output)
    assert "0 game(s) to record." in out and "Nothing was copied." in out
    out = _flat(_cli("record", "-s", C64, "--apply").output)
    assert "2 file(s) made" in out
    stage = genmedia.list_stages(genmedia.stage_root(cfg))[0]
    assert stage.name.endswith("copied videos")
    assert {(i.game, i.media, i.kind, i.note) for i in stage.items} == {
        (REALMS_2, "video", "copied", f"{REALMS_1}'s video"), (SQUARES_B, "video", "copied", f"{SQUARES_A}'s video")}
    review = (stage.folder / genmedia.REVIEW_FILE).read_text(encoding="utf-8")
    assert "video already on the PC" in review and "picture already on the PC" not in review
    # Nothing in HyperSpin's media before put-in; put-in copies them under the later parts' names.
    assert not (video / f"{REALMS_2}.mp4").exists()
    out = _flat(_cli("put-in", "--apply").output)
    assert (video / f"{REALMS_2}.mp4").read_bytes() == (video / f"{REALMS_1}.mp4").read_bytes()
    assert (video / f"{SQUARES_B}.mp4").read_bytes() == (video / f"{SQUARES_A}.mp4").read_bytes()
    assert _state(cfg)[REALMS_2].video == "yes" and not _takes(cfg, REALMS_2)
    assert "0 game(s) to record." in _flat(_cli("record", "-s", C64).output)
    # undo takes them out again; the first parts' own videos stay.
    _cli("undo", "--apply")
    assert not (video / f"{REALMS_2}.mp4").exists() and not (video / f"{SQUARES_B}.mp4").exists()
    assert (video / f"{REALMS_1}.mp4").is_file() and (video / f"{SQUARES_A}.mp4").is_file()


def test_put_in_right_away_with_copies_alone(cfg):
    video = _wheel(cfg, [REALMS_1, REALMS_2], [f"{REALMS_1}.mp4"])
    save_config(cfg)
    out = _flat(_cli("record", "-s", C64, "--apply", "--put-in").output)
    assert "1 file(s) put in" in out and (video / f"{REALMS_2}.mp4").is_file()


def test_a_recording_run_copies_too_into_its_own_batch(cfg, desktop):
    video = _wheel(cfg, [REALMS_1, REALMS_2, FIRE_1, FIRE_6], [f"{REALMS_1}.mp4", f"{REALMS_2}.png"])
    result = _cli("record", "-s", C64, "--wait", "5", "--seconds", "20", "--apply", "--yes")
    out = _flat(result.output)
    assert result.exit_code == 0, result.output
    # Under Fire has no media on any disk, so both are launched; Realms of Darkness' Disk 2 is copied.
    assert len(desktop.launches) == 2 and "2 recorded, 0 still only, 0 with nothing saved." in out
    stage = genmedia.list_stages(genmedia.stage_root(cfg))[0]
    assert {(i.game, i.kind) for i in stage.items} == {(REALMS_2, "copied"), (FIRE_1, "recorded"),
                                                        (FIRE_6, "recorded")}
    assert "3 file(s) made" in out
    # The video goes in beside Disk 2's own still, which HyperSpin then no longer shows.
    plan = {p.item.game: p for p in genmedia.plan_put_in(cfg, stage)}
    assert plan[REALMS_2].action == "new" and plan[REALMS_2].target == video / f"{REALMS_2}.mp4"


# ─── list ────────────────────────────────────────────────────────────────────

def test_list_counts_and_names_them(cfg, tmp_path):
    _wheel(cfg, [REALMS_1, REALMS_2, SQUARES_A, SQUARES_B, FIRE_1, FIRE_6], [f"{REALMS_1}.mp4", f"{SQUARES_A}.png"])
    save_config(cfg)
    result = _cli("list", "-s", C64)
    assert result.exit_code == 0, result.output
    head, row = [line.split() for line in result.output.splitlines()[:2]]
    assert head[-2:] == ["From", "disk"] and row[-1] == "2"
    assert "From disk: no video, but a later disk, side or tape" in _flat(result.output)
    out = _flat(_cli("list", "-s", C64, "--details").output)
    assert f"({REALMS_2}) wheel picture: none; video: none; record copies {REALMS_1}'s video" in out
    assert f"({SQUARES_B}) wheel picture: none; video: none; record copies {SQUARES_A}'s still" in out
    assert "record copies" not in out.split(f"({FIRE_6})")[1].split(C64)[0]
    games = {g["name"]: g for g in json.loads(_cli("list", "-s", C64, "--json").output)[0]["games"]}
    assert games[REALMS_2]["from_part"] == REALMS_1 and games[FIRE_6]["from_part"] == ""
    _cli("list", "-s", C64, "--csv", str(tmp_path / "list.csv"))
    with open(tmp_path / "list.csv", encoding="utf-8") as fh:
        rows = {r["name"]: r for r in csv.DictReader(fh)}
    assert rows[SQUARES_B]["from_part"] == SQUARES_A and rows[FIRE_1]["from_part"] == ""


def test_list_shows_no_column_when_no_wheel_has_any(cfg):
    _wheel(cfg, [FIRE_1, FIRE_6, SINGLE])
    save_config(cfg)
    out = _cli("list", "-s", C64).output
    assert "From disk" not in out


def test_part_copy_uses_a_valid_still_when_another_picture_is_broken(cfg):
    video = _wheel(cfg, [SQUARES_A, SQUARES_B], [f"{SQUARES_A}.jpg"])
    (video / f"{SQUARES_A}.png").write_bytes(b"NOMEDIA")
    plan = _plan(cfg)
    assert _copies(plan) == {SQUARES_B: (SQUARES_A, f"{SQUARES_A}.jpg", "still")}


def test_list_exports_keep_part_sources_and_broken_media(cfg, tmp_path):
    video = _wheel(cfg, [REALMS_1, REALMS_2], [f"{REALMS_1}.mp4"])
    (video / f"{REALMS_2}.mp4").write_bytes(b"NOMEDIA")
    save_config(cfg)
    result = _cli("list", "-s", C64, "--json")
    assert result.exit_code == 0, result.output
    game = next(g for g in json.loads(result.output)[0]["games"] if g["name"] == REALMS_2)
    assert game["from_part"] == REALMS_1
    assert game["bad_files"]["video"] == {"file": f"{REALMS_2}.mp4", "holds": 'text reading "NOMEDIA"'}
    report = tmp_path / "list.csv"
    result = _cli("list", "-s", C64, "--csv", str(report))
    assert result.exit_code == 0, result.output
    with report.open(encoding="utf-8") as fh:
        game = next(row for row in csv.DictReader(fh) if row["name"] == REALMS_2)
    assert game["from_part"] == REALMS_1
    assert game["bad_files"] == f'{REALMS_2}.mp4: text reading "NOMEDIA"'


def test_the_option_is_in_the_help():
    out = _flat(_cli("record", "--help").output)
    assert "--no-copy Launch later disks, sides and tapes too: don't give them a copy of the first part's " \
           "video (or still)." in out
    assert "that is copied to it instead (--no-copy launches it)" in out
