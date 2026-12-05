"""Media files that hold no picture or video: a scraper's ``NOMEDIA`` text
named ``<game>.mp4``, an empty file, a few bytes.

HyperSpin goes by the name, finds the file and shows nothing, so
generate-media must count such a game as missing its media, put-in must be
able to replace the file, and doctor must name it.  Files of another kind
than their name (an MP4 named .flv, a JPEG named .png) show, and still count.
"""
from __future__ import annotations

import json
import os
import socket
from pathlib import Path

import pytest
from click.testing import CliRunner

from spindoctor import gamecapture, genmedia, health, media_scan, mediafiles
from spindoctor.cli import cli
from spindoctor.config import Config, save_config
from spindoctor.health import Status

from tests.gametest_helpers import build_cabinet

MP4 = b"\x00\x00\x00\x18ftypisom\x00\x00\x02\x00isomiso2" + b"\x00" * 16
FLV = b"FLV\x01\x05\x00\x00\x00\x09" + b"\x00" * 23
PNG = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x06\x00\x00\x00\x1f\x15\xc4\x89"
JPEG = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00" + b"\x00" * 12
GIF = b"GIF89a\x01\x00\x01\x00\x80\x00\x00" + b"\x00" * 20
SWF = b"CWS\x0a" + b"\x00" * 30
NOMEDIA = b"NOMEDIA"


@pytest.fixture(autouse=True)
def _offline(monkeypatch):
    def refuse(*_args, **_kwargs):
        raise AssertionError("used the network")

    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)


@pytest.fixture
def home(tmp_path, monkeypatch, config_home_factory):
    folder = config_home_factory(tmp_path / "home")
    folder.mkdir()
    monkeypatch.setattr(genmedia, "CONFIG_DIR", folder)
    monkeypatch.setattr(media_scan, "MANIFEST_DIR", folder / "media_imports")
    return folder


def _put(path: Path, data: bytes) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


# ─── what a file holds ───────────────────────────────────────────────────────

@pytest.mark.parametrize("name, data, problem", [
    ("CORE (Europe).mp4", NOMEDIA, 'text reading "NOMEDIA"'),
    ("DragonFire (USA).png", NOMEDIA, 'text reading "NOMEDIA"'),
    ("Page.mp4", b"\xef\xbb\xbf\r\n<!DOCTYPE html><html><head><title>404</title>",
     'text reading "<!DOCTYPE html><html><he..."'),
    ("Blank.png", b"   \r\n\r\n", "blank text"),
    ("Return Fire (USA).png", b"", "empty (0 bytes)"),
    ("Short.flv", b"FLV\x01", "only 4 bytes"),
    ("Noise.mp4", bytes(range(200, 256)), "not a video (its first bytes are no video's or picture's)"),
    ("Noise.png", bytes(range(200, 256)), "not a picture (its first bytes are no video's or picture's)"),
    ("Picture.mp4", PNG, "a PNG picture, not a video"),
    ("Video.png", MP4, "an MP4 video, not a picture"),
])
def test_a_file_that_holds_no_video_or_picture(tmp_path, name, data, problem):
    found = mediafiles.check_file(_put(tmp_path / name, data))
    assert found.problem == problem and not found.counts and not found.note
    assert found.size == len(data)


@pytest.mark.parametrize("name, data, kind, note", [
    ("Alpha.mp4", MP4, "mp4", ""),
    ("Alpha.m4v", MP4, "mp4", ""),
    ("Alpha.flv", FLV, "flv", ""),
    ("Alpha.png", PNG, "png", ""),
    ("Alpha.jpg", JPEG, "jpeg", ""),
    ("Alpha.swf", SWF, "swf", ""),
    ("Doom 3 BFG Edition.flv", MP4, "mp4", "an MP4 video named .flv"),
    ("Sorobang (Japan).png", JPEG, "jpeg", "a JPEG picture named .png"),
    ("pm2000.png", GIF, "gif", "a GIF picture named .png"),
    ("Astro Battle (USA).jpg", PNG, "png", "a PNG picture named .jpg"),
    ("Wheel.swf", PNG, "png", "a PNG picture named .swf"),        # Flash loads pictures too
    ("Old.mp4", b"RIFF\x00\x10\x00\x00AVI LIST" + b"\x00" * 20, "avi", "an AVI video named .mp4"),
    ("Moov.mov", b"\x00\x00\x00\x08wide\x00\x00\x00\x00mdat" + b"\x00" * 20, "mp4", ""),
])
def test_a_file_that_holds_one_counts(tmp_path, name, data, kind, note):
    found = mediafiles.check_file(_put(tmp_path / name, data))
    assert found.counts and found.kind == kind and found.note == note


def test_a_bmp_is_told_from_text_by_its_own_size(tmp_path):
    bmp = b"BM" + (40).to_bytes(4, "little") + b"\x00" * 34
    assert mediafiles.check_file(_put(tmp_path / "a.bmp", bmp)).kind == "bmp"
    assert mediafiles.kind_of(b"BMW is a car maker, not a picture", 33) == "text"


def test_only_the_first_bytes_are_read(tmp_path, monkeypatch):
    path = _put(tmp_path / "Big.mp4", MP4 + b"\x00" * 100_000)
    asked = []

    class Watched:
        def __init__(self, file, mode="r"):
            self.handle = open(file, mode)

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            self.handle.close()

        def read(self, n=-1):
            asked.append(n)
            return self.handle.read(n)

    monkeypatch.setattr(mediafiles, "open", Watched, raising=False)
    assert mediafiles.check_file(path).counts
    assert asked == [mediafiles.HEAD_BYTES]


def test_other_files_and_unreadable_ones_count(tmp_path):
    assert mediafiles.check_file(_put(tmp_path / "Theme.zip", NOMEDIA)).counts      # not judged
    assert mediafiles.check_file(_put(tmp_path / "Sound.mp3", NOMEDIA)).counts
    gone = mediafiles.check_file(tmp_path / "Gone.mp4")
    assert gone.kind == "unreadable" and gone.counts


# ─── generate-media ──────────────────────────────────────────────────────────

def _wheel(cfg: Config, system: str, games, ini: str = "") -> None:
    rows = "".join(f'<game name="{n}"><description>{n}</description>{extra}</game>' for n, extra in games)
    _put(cfg.databases_dir / system / f"{system}.xml", f"<menu>{rows}</menu>".encode())
    if ini:
        _put(Path(cfg.hyperspin_dir) / "Settings" / f"{system}.ini", ini.encode())


@pytest.fixture
def cabinet(tmp_path, home) -> Config:
    """C64: Core's video is NOMEDIA text, Dragon's still and wheel are, Flash's
    video is an MP4 named .flv, Grid has a real video beside a NOMEDIA still,
    Kid is Grid's clone with a NOMEDIA still of its own, Pixel has no video."""
    cfg = Config(hyperspin_dir=str(tmp_path / "hs"), output_dir=str(tmp_path / "out"))
    _put(cfg.databases_dir / "Main Menu" / "Main Menu.xml", b'<menu><game name="C64"/></menu>')
    _wheel(cfg, "C64", [("Core", ""), ("Dragon", ""), ("Flash", ""), ("Grid", ""), ("Kid", "<cloneof>Grid</cloneof>"),
                        ("Pixel", "")], "[themes]\nuse_parent_vids=true\n")
    media = cfg.media_dir / "C64"
    for game in ("Core", "Flash", "Grid", "Kid", "Pixel"):
        _put(media / "Images" / "Wheel" / f"{game}.png", PNG)
    _put(media / "Images" / "Wheel" / "Dragon.png", NOMEDIA)
    _put(media / "Video" / "Core.mp4", NOMEDIA)
    _put(media / "Video" / "Dragon.png", NOMEDIA)
    _put(media / "Video" / "Flash.flv", MP4)
    _put(media / "Video" / "Grid.mp4", MP4)
    _put(media / "Video" / "Grid.png", NOMEDIA)
    _put(media / "Video" / "Kid.png", NOMEDIA)
    save_config(cfg)
    return cfg


def _games(cfg, system="C64"):
    return {g.name: g for g in genmedia.wheel_state(cfg, system).games}


def test_a_file_that_holds_nothing_isnt_the_games_media(cabinet):
    games = _games(cabinet)
    assert {n: (g.wheel, g.video) for n, g in games.items()} == {
        "Core": ("yes", "broken"), "Dragon": ("broken", "broken"), "Flash": ("yes", "yes"),
        "Grid": ("yes", "yes"), "Kid": ("yes", "broken"), "Pixel": ("yes", "no")}
    assert games["Core"].broken == {"video": ("Core.mp4", 'text reading "NOMEDIA"')}
    assert games["Dragon"].broken == {"wheel": ("Dragon.png", 'text reading "NOMEDIA"'),
                                      "video": ("Dragon.png", 'text reading "NOMEDIA"')}
    # A clone's own file is shown before its parent's video, even when it holds nothing.
    assert games["Kid"].broken["video"][0] == "Kid.png"


def test_a_video_file_holding_nothing_is_shown_before_a_real_still(cabinet):
    _put(cabinet.media_dir / "C64" / "Video" / "Core.png", PNG)
    assert _games(cabinet)["Core"].video == "broken"
    os.remove(cabinet.media_dir / "C64" / "Video" / "Core.mp4")
    assert _games(cabinet)["Core"].video == "still"


def test_an_empty_file_holds_no_video_either(cabinet):
    # HyperSpin finds a 0-byte <game>.mp4 by name and plays nothing: it hides
    # the game's own still and its parent's video, so neither counts.
    video = cabinet.media_dir / "C64" / "Video"
    _put(video / "Core.mp4", b"")
    _put(video / "Core.png", PNG)
    _put(video / "Kid.mp4", b"")
    (video / "Kid.png").unlink()
    _put(cabinet.media_dir / "C64" / "Images" / "Wheel" / "Pixel.png", b"")
    games = _games(cabinet)
    for name in ("Core", "Kid"):
        assert games[name].video == "broken"
        assert games[name].broken["video"] == (f"{name}.mp4", "empty (0 bytes)")
        assert gamecapture.wants(games[name], video=True) and gamecapture.wants(games[name], video=False)
    assert games["Pixel"].wheel == "broken"
    assert games["Pixel"].broken["wheel"] == ("Pixel.png", "empty (0 bytes)")
    out = " ".join(_run("list", "-s", "C64", "--details").split())
    assert "C64 > Core (Core) video: Core.mp4 holds none (empty (0 bytes))" in out
    assert "C64 > Pixel (Pixel) wheel picture: Pixel.png holds none (empty (0 bytes))" in out
    # A still would be shown after the empty video, so it waits; the empty
    # wheel picture is replaced under its own name.
    assert genmedia.plan_put_in(cabinet, _staged(cabinet, "Core", "still", ".png", PNG))[0].action == "skip"
    [plan] = genmedia.plan_put_in(cabinet, _staged(cabinet, "Pixel", "wheel", ".png", PNG + b"drawn", kind="drawn"))
    assert plan.action == "replace" and "Pixel.png, which holds no picture (empty (0 bytes)" in plan.why


def test_record_and_placeholders_take_those_games(cabinet):
    state = genmedia.wheel_state(cabinet, "C64")
    for video in (True, False):
        assert [g.name for g in state.games if gamecapture.wants(g, video)] == ["Core", "Dragon", "Kid", "Pixel"]
    assert [g.name for g in genmedia.plan_placeholders(state)] == ["Core", "Dragon", "Kid", "Pixel"]
    jobs, _hidden = genmedia.plan_wheel_pictures(state)
    assert [j.game.name for j in jobs] == ["Dragon"]


def _staged(cfg, game, media, ext, data, kind="recorded"):
    stage = genmedia.Stage.create(genmedia.stage_root(cfg), "recordings")
    stage.add(stage.new_item("C64", game, game, media, kind, game, ext), data=data)
    stage.finish()
    return stage


def test_put_in_replaces_the_file_and_undo_brings_it_back(cabinet):
    target = cabinet.media_dir / "C64" / "Video" / "Core.mp4"
    stage = _staged(cabinet, "Core", "video", ".mp4", MP4 + b"recorded")
    [plan] = genmedia.plan_put_in(cabinet, stage)
    assert plan.action == "replace" and plan.target == target
    assert plan.why == 'replaces Core.mp4, which holds no video (text reading "NOMEDIA"; kept for undo)'
    result = genmedia.put_in(cabinet, stage, [plan])
    assert result.imported and target.read_bytes() == MP4 + b"recorded"
    assert _games(cabinet)["Core"].video == "yes"
    assert genmedia.undo_put_in()[1]["errors"] == []
    assert target.read_bytes() == NOMEDIA


def test_a_placeholder_or_drawn_title_replaces_such_a_file_too(cabinet):
    clip = _staged(cabinet, "Core", "video", ".mp4", MP4 + b"No video found", kind="clip")
    assert genmedia.plan_put_in(cabinet, clip)[0].action == "replace"
    wheel = _staged(cabinet, "Dragon", "wheel", ".png", PNG + b"drawn", kind="drawn")
    [plan] = genmedia.plan_put_in(cabinet, wheel)
    assert plan.action == "replace" and "Dragon.png, which holds no picture" in plan.why
    genmedia.put_in(cabinet, wheel, [plan])
    assert _games(cabinet)["Dragon"].wheel == "drawn"


def test_a_video_goes_in_beside_such_a_still_but_not_over_another_name(cabinet):
    stage = _staged(cabinet, "Dragon", "video", ".mp4", MP4 + b"recorded")
    [plan] = genmedia.plan_put_in(cabinet, stage)
    assert plan.action == "new" and plan.why == 'plays instead of Dragon.png, which holds no picture (text reading "NOMEDIA")'
    genmedia.put_in(cabinet, stage, [plan])
    assert _games(cabinet)["Dragon"].video == "yes"
    # A still would be shown after the empty-handed video, so it waits.
    stage = _staged(cabinet, "Core", "still", ".png", PNG + b"screenshot")
    [plan] = genmedia.plan_put_in(cabinet, stage)
    assert plan.action == "skip" and plan.why.startswith('Core.mp4 there holds no video (text reading "NOMEDIA") '
                                                         "and would still be shown: move it out of ")


def test_media_scan_replaces_such_a_file_without_overwrite(cabinet, tmp_path):
    pack = _put(tmp_path / "pack" / "Videos" / "Core.mp4", MP4 + b"from a pack")
    report = media_scan.match_to_database(media_scan.scan_local_media(pack.parent.parent), "C64", cabinet)
    assert [m.bucket for m in report.all()] == ["matched"]
    result = media_scan.import_media(report, cabinet, manifest_dir=tmp_path / "manifests")
    assert (cabinet.media_dir / "C64" / "Video" / "Core.mp4").read_bytes() == MP4 + b"from a pack"
    assert media_scan.undo_import(result.manifest_path)["errors"] == []
    assert (cabinet.media_dir / "C64" / "Video" / "Core.mp4").read_bytes() == NOMEDIA


def test_a_main_menu_video_never_takes_such_a_clip(cabinet):
    _put(cabinet.media_dir / "C64" / "Video" / "Pixel.mp4", NOMEDIA)      # looked at first
    _put(cabinet.media_dir / "C64" / "Video" / "Pixel.flv", MP4)
    menu = genmedia.wheel_state(cabinet, genmedia.MAIN_MENU)
    job = genmedia.plan_menu_video(menu, genmedia.wheel_state(cabinet, "C64"))
    assert [p.name for p in job.clips] == ["Flash.flv", "Grid.mp4", "Pixel.flv"]


def test_a_wheel_picture_holding_nothing_is_never_reused(cabinet):
    _wheel(cabinet, "C64", [("Dragon", ""), ("Dragon II", "<cloneof>Dragon</cloneof>")])
    clone = _games(cabinet)["Dragon II"]
    assert genmedia.LocalPictures(cabinet, ["C64"]).find(clone) == (None, "")
    _put(cabinet.media_dir / "C64" / "Images" / "Wheel" / "Dragon.png", PNG)
    picture, where = genmedia.LocalPictures(cabinet, ["C64"]).find(clone)
    assert picture.name == "Dragon.png" and where == "its parent's, Dragon"


def _run(*args):
    result = CliRunner().invoke(cli, ["generate-media", *args])
    assert result.exception is None or isinstance(result.exception, SystemExit), result.output
    return result.output


def test_list_counts_and_names_them(cabinet, tmp_path):
    out = _run("list", "-s", "C64", "--details", "--csv", str(tmp_path / "gaps.csv"))
    assert "Bad pic" in out and "Bad video" in out and "holds no picture or video" in out
    assert 'C64 > Core (Core) video: Core.mp4 holds none (text reading "NOMEDIA")' in " ".join(out.split())
    rows = (tmp_path / "gaps.csv").read_text(encoding="utf-8").splitlines()
    assert rows[0].endswith(",bad_files") and any('Core.mp4: text reading ""NOMEDIA""' in r for r in rows)
    data = json.loads(_run("list", "-s", "C64", "--json"))
    games = {g["name"]: g for g in data[0]["games"]}
    assert games["Dragon"]["bad_files"]["wheel"] == {"file": "Dragon.png", "holds": 'text reading "NOMEDIA"'}
    assert games["Flash"]["bad_files"] == {}


def test_the_record_dry_run_names_the_file(tmp_path, home):
    cfg = build_cabinet(tmp_path)
    cfg.output_dir = str(tmp_path / "out")
    save_config(cfg)
    video = cfg.media_dir / "NES" / "Video"
    _put(video / "Alpha.mp4", NOMEDIA)
    _put(video / "Bravo.mp4", MP4)
    plan = gamecapture.plan_capture(cfg, [genmedia.wheel_state(cfg, "NES")])
    assert [g.game for g in plan.plan.games] == ["Alpha", "Charlie", "Missing"]
    out = " ".join(CliRunner().invoke(cli, ["generate-media", "record", "-s", "NES"]).output.split())
    assert 'Alpha Alpha.mp4 there holds no video or picture (text reading "NOMEDIA")' in out
    assert "1 of them has a file where the video goes that holds no video or picture" in out


# ─── doctor ──────────────────────────────────────────────────────────────────

def test_doctor_lists_every_such_file_and_counts_the_other_kinds(cabinet):
    media = cabinet.media_dir
    _put(media / "C64" / "Images" / "Artwork4" / "Return Fire.png", b"")
    _put(media / "C64" / "Images" / "Backgrounds" / "Core.jpg", PNG)
    _put(media / "C64" / "Images" / "Backgrounds" / "Dragon.jpg", PNG)
    _put(media / "Frontend" / "Images" / "Scanlines" / "rgb.png", PNG)
    _put(media / "Main Menu" / "Video" / "C64.mp4", MP4)
    check = health.check_media_file_contents(cabinet)
    assert check.status == Status.WARN
    assert check.detail == "6 of 17 media files hold no picture or video, on 1 wheel, so HyperSpin shows nothing there"
    [wheel, other] = check.children
    assert wheel.name == "C64" and wheel.status == Status.WARN
    assert wheel.detail.startswith("6 files with no picture or video in them: ")
    assert "Images\\Artwork4\\Return Fire.png: empty (0 bytes)" in wheel.detail
    assert 'Video\\Core.mp4: text reading "NOMEDIA"' in wheel.detail
    assert wheel.fix.startswith("move them out of ")
    assert other.status == Status.INFO and other.detail == (
        "3 files named as another kind of picture or video, which HyperSpin shows all the same: "
        "2 in Backgrounds (a PNG picture named .jpg); 1 in Video (an MP4 video named .flv, C64\\Flash.flv)")


def test_doctor_names_at_most_ten_files_a_wheel(cabinet):
    for n in range(12):
        _put(cabinet.media_dir / "C64" / "Images" / "Artwork1" / f"Game {n:02d}.png", NOMEDIA)
    [wheel] = [c for c in health.check_media_file_contents(cabinet).children if c.name == "C64"]
    assert wheel.detail.startswith("17 files ") and wheel.detail.count("NOMEDIA") == 10
    assert wheel.detail.endswith("; and 7 more")


def test_doctor_is_ok_when_every_file_holds_media(tmp_path, home):
    cfg = Config(hyperspin_dir=str(tmp_path / "hs"))
    _put(cfg.media_dir / "NES" / "Video" / "Alpha.mp4", MP4)
    _put(cfg.media_dir / "NES" / "Images" / "Wheel" / "Alpha.png", PNG)
    check = health.check_media_file_contents(cfg)
    assert (check.status, check.detail, check.children) == (Status.OK, "each of 2 media files holds a picture or video", [])
    assert health.check_media_file_contents(Config()).status == Status.INFO
    assert "Media file contents" in [c.name for c in health.run_health_checks(cfg).checks]
