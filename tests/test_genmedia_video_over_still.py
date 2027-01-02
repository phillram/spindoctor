"""``generate-media put-in`` of a video for a game that has a still.

A game's video place (``Media\\<System>\\Video``) can hold a still,
``<game>.png``, that HyperSpin shows where the video would play.  A video
recorded for such a game went in as ``<game>.mp4`` *beside* the still, with
or without ``--overwrite``: the plan called it a new file, ``--overwrite``
only replaced media of the same name, and put-in took out only SpinDoctor's
own stand-ins under another extension.  So two files stood in one place, and
``--overwrite`` didn't do what its help says ("also replace media the games
already have ... the old files are kept, and undo puts them back").

Now, with ``--overwrite``, the video replaces the still: the still is kept in
the put-in's undo record, and ``generate-media undo`` (all of it, or the one
game) puts it back.  Without ``--overwrite`` the still stays, and the dry run
and the summary say so.
"""
from __future__ import annotations

import json
import os
import shutil
from pathlib import Path

import pytest
from click.testing import CliRunner

from spindoctor import genmedia, media_scan
from spindoctor.cli import cli
from spindoctor.config import Config, save_config

#: How an MP4 video, a PNG and a JPEG picture start: generate-media reads the
#: first bytes of media files (spindoctor.mediafiles).
MP4 = b"\x00\x00\x00\x18ftypisom\x00\x00\x02\x00isomiso2" + b"\x00" * 16
PNG = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x06\x00\x00\x00\x1f\x15\xc4\x89"
JPEG = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00" + b"\x00" * 12
STILL = PNG + b"the game's own screenshot"


def _file(path: Path, data: bytes) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


@pytest.fixture
def cabinet(tmp_path, monkeypatch, config_home_factory) -> Config:
    """An NES wheel: Alpha has a video, Bravo a still (``Bravo.png``), Charlie
    nothing.  SpinDoctor's own folder is inside *tmp_path*."""
    home = config_home_factory(tmp_path / "home")
    home.mkdir()
    monkeypatch.setattr(genmedia, "CONFIG_DIR", home)
    monkeypatch.setattr(media_scan, "MANIFEST_DIR", home / "media_imports")
    cfg = Config(hyperspin_dir=str(tmp_path / "hs"), output_dir=str(tmp_path / "out"))
    _file(cfg.databases_dir / "Main Menu" / "Main Menu.xml", b'<menu><game name="NES"/></menu>')
    rows = "".join(f'<game name="{n}"><description>{n} (USA)</description></game>'
                   for n in ("Alpha", "Bravo", "Charlie"))
    _file(cfg.databases_dir / "NES" / "NES.xml", f"<menu>{rows}</menu>".encode())
    _file(Path(cfg.hyperspin_dir) / "Settings" / "NES.ini", b"[filters]\nwheels_only=false\n")
    _file(cfg.media_dir / "NES" / "Video" / "Alpha.mp4", MP4 + b"Alpha's video")
    _file(cfg.media_dir / "NES" / "Video" / "Bravo.png", STILL)
    save_config(cfg)
    return cfg


def _video(cfg: Config) -> Path:
    return cfg.media_dir / "NES" / "Video"


def _games(cfg: Config) -> dict:
    return {g.name: g for g in genmedia.wheel_state(cfg, "NES").games}


def _recorded(cfg: Config, *games: str, name: str = "recordings", kind: str = "recorded"):
    """A batch with a recorded video for each of *games*."""
    stage = genmedia.Stage.create(genmedia.stage_root(cfg), name)
    for game in games:
        stage.add(stage.new_item("NES", game, f"{game} (USA)", "video", kind, game, ".mp4"),
                  data=MP4 + f"{game} recorded".encode())
    stage.finish()
    return stage


def _run(*args):
    result = CliRunner().invoke(cli, ["generate-media", *args])
    assert result.exception is None or isinstance(result.exception, SystemExit), result.output
    return result


def _files(folder: Path) -> dict:
    return {p.name: p.read_bytes() for p in sorted(folder.iterdir()) if p.is_file()}


# ─── the plan ────────────────────────────────────────────────────────────────

def test_the_game_names_its_still(cabinet):
    _file(_video(cabinet) / "Bravo.jpg", JPEG)
    games = _games(cabinet)
    assert games["Bravo"].video == "still" and games["Bravo"].stills == ["Bravo.jpg", "Bravo.png"]
    assert games["Alpha"].stills == [] and games["Charlie"].stills == []


def test_without_overwrite_the_plan_says_the_still_stays(cabinet):
    [plan] = genmedia.plan_put_in(cabinet, _recorded(cabinet, "Bravo"))
    assert plan.action == "new" and plan.target == _video(cabinet) / "Bravo.mp4"
    assert plan.why == "its still Bravo.png stays beside it (--overwrite replaces it)"
    assert plan.stills == [_video(cabinet) / "Bravo.png"]


def test_with_overwrite_the_video_replaces_the_still(cabinet):
    [plan] = genmedia.plan_put_in(cabinet, _recorded(cabinet, "Bravo"), overwrite=True)
    assert plan.action == "replace" and plan.target == _video(cabinet) / "Bravo.mp4"
    assert plan.why == "replaces its still Bravo.png (kept for undo)"
    assert plan.stills == [_video(cabinet) / "Bravo.png"]


def test_two_stills_are_named_together(cabinet):
    _file(_video(cabinet) / "Bravo.jpg", JPEG)
    stage = _recorded(cabinet, "Bravo")
    assert genmedia.plan_put_in(cabinet, stage)[0].why == (
        "its stills Bravo.jpg and Bravo.png stay beside it (--overwrite replaces them)")
    assert genmedia.plan_put_in(cabinet, stage, overwrite=True)[0].why == (
        "replaces its stills Bravo.jpg and Bravo.png (kept for undo)")


def test_games_without_a_still_are_planned_as_before(cabinet):
    stage = _recorded(cabinet, "Alpha", "Charlie")
    assert [(p.action, p.why, p.stills) for p in genmedia.plan_put_in(cabinet, stage)] == [
        ("skip", "it has a video now", []), ("new", "", [])]
    plan = genmedia.plan_put_in(cabinet, stage, overwrite=True)
    assert [(p.action, p.stills) for p in plan] == [("replace", []), ("new", [])]


def test_a_placeholder_clip_never_replaces_a_still_even_with_overwrite(cabinet):
    [plan] = genmedia.plan_put_in(cabinet, _recorded(cabinet, "Bravo", kind="clip"), overwrite=True)
    assert plan.action == "skip" and plan.why == "it has a still picture now"


# ─── putting in and undo ─────────────────────────────────────────────────────

def test_without_overwrite_the_still_stays_beside_the_video(cabinet):
    stage = _recorded(cabinet, "Bravo")
    result = genmedia.put_in(cabinet, stage, genmedia.plan_put_in(cabinet, stage))
    assert len(result.imported) == 1 and result.also_replaced == []
    assert _files(_video(cabinet))["Bravo.png"] == STILL and (_video(cabinet) / "Bravo.mp4").is_file()


def test_with_overwrite_the_still_goes_and_undo_brings_it_back(cabinet):
    stage = _recorded(cabinet, "Bravo")
    before = _files(_video(cabinet))
    result = genmedia.put_in(cabinet, stage, genmedia.plan_put_in(cabinet, stage, overwrite=True), overwrite=True)
    still = _video(cabinet) / "Bravo.png"
    assert [target for _source, target in result.imported] == [_video(cabinet) / "Bravo.mp4"]
    assert result.also_replaced == [still] and result.left_beside == []
    assert not still.exists() and (_video(cabinet) / "Bravo.mp4").read_bytes() == MP4 + b"Bravo recorded"
    assert _games(cabinet)["Bravo"].video == "yes"
    [entry] = json.loads(result.manifest_path.read_text(encoding="utf-8"))["imports"]
    assert [r["path"] for r in entry["also_replaced"]] == [str(still)]
    assert Path(entry["also_replaced"][0]["backup"]).read_bytes() == STILL
    manifest, summary = genmedia.undo_put_in()
    assert summary == {"reverted": 1, "errors": []} and not manifest.exists()
    assert _files(_video(cabinet)) == before and _games(cabinet)["Bravo"].video == "still"
    assert not manifest.with_suffix(".files").exists()


def test_a_new_still_keeps_the_old_one_in_the_undo_record(cabinet):
    """The old still was only in the .kept folder after that undo."""
    stage = _recorded(cabinet, "Bravo")
    genmedia.put_in(cabinet, stage, genmedia.plan_put_in(cabinet, stage, overwrite=True), overwrite=True)
    still = _file(_video(cabinet) / "Bravo.png", PNG + b"my own")
    manifest, summary = genmedia.undo_put_in()
    assert len(summary["notes"]) == 1 and not (_video(cabinet) / "Bravo.mp4").exists()
    assert still.read_bytes() == PNG + b"my own"
    assert genmedia.last_put_in() is None and media_scan.find_latest_manifest() is None
    still.unlink()
    assert genmedia.undo_put_in() == (manifest, {"reverted": 1, "errors": []})
    assert still.read_bytes() == STILL and not manifest.exists()


def test_both_stills_go_and_come_back(cabinet):
    _file(_video(cabinet) / "Bravo.jpg", JPEG)
    stage = _recorded(cabinet, "Bravo")
    before = _files(_video(cabinet))
    genmedia.put_in(cabinet, stage, genmedia.plan_put_in(cabinet, stage, overwrite=True), overwrite=True)
    assert sorted(p.name for p in _video(cabinet).iterdir() if p.stem == "Bravo") == ["Bravo.mp4"]
    assert genmedia.undo_put_in()[1]["errors"] == []
    assert _files(_video(cabinet)) == before


def test_a_plan_with_overwrite_needs_overwrite_to_take_the_still_out(cabinet):
    """import_media replaces real media only with *overwrite*, a still too."""
    stage = _recorded(cabinet, "Bravo")
    result = genmedia.put_in(cabinet, stage, genmedia.plan_put_in(cabinet, stage, overwrite=True))
    assert len(result.imported) == 1 and result.also_replaced == []
    assert _files(_video(cabinet))["Bravo.png"] == STILL


def test_put_in_all_with_overwrite_takes_the_still_out_and_one_undo_puts_it_back(cabinet):
    old = _recorded(cabinet, "Bravo", "Charlie", name="first take")
    new = _recorded(cabinet, "Bravo", name="second take")
    new.data["made"] = "2099-01-01T00:00:00"     # newer, so its video wins the place
    new.save()
    before = _files(_video(cabinet))
    plans = genmedia.plan_put_in_all(cabinet, [new, old], overwrite=True)
    got = {(s.name, p.item.game): (p.action, p.why) for s, plan in plans for p in plan}
    assert got[(new.name, "Bravo")] == ("replace", "replaces its still Bravo.png (kept for undo)")
    assert got[(old.name, "Bravo")] == ("skip", f"the one from {new.name} goes in")
    result = genmedia.put_in_many(cabinet, plans, source_dir=genmedia.stage_root(cabinet),
                                  label="generate-media: 2 batches", mark_all=True, overwrite=True)
    assert result.also_replaced == [_video(cabinet) / "Bravo.png"]
    assert sorted(_files(_video(cabinet))) == ["Alpha.mp4", "Bravo.mp4", "Charlie.mp4"]
    assert genmedia.undo_put_in()[1]["errors"] == []
    assert _files(_video(cabinet)) == before


def test_undoing_one_game_brings_its_still_back(cabinet):
    stage = _recorded(cabinet, "Bravo", "Charlie")
    genmedia.put_in(cabinet, stage, genmedia.plan_put_in(cabinet, stage, overwrite=True), overwrite=True)
    [bravo] = genmedia.find_put_in_files(["NES"], ["Bravo"])
    assert bravo.also_replaced == [_video(cabinet) / "Bravo.png"] and bravo.backup is None
    summary = genmedia.undo_put_in_files([bravo])
    assert summary["errors"] == [] and summary["reverted"] == 1
    assert summary["restored"] == [_video(cabinet) / "Bravo.png"]
    assert _files(_video(cabinet))["Bravo.png"] == STILL and not (_video(cabinet) / "Bravo.mp4").exists()
    assert (_video(cabinet) / "Charlie.mp4").is_file()       # the rest of the put-in stays in
    [manifest] = media_scan.list_manifests()
    [entry] = json.loads(manifest.read_text(encoding="utf-8"))["imports"]
    assert entry["game"] == "Charlie"
    assert sorted(p.name for p in manifest.with_suffix(".files").iterdir()) == []   # Bravo's backup went
    assert genmedia.undo_put_in()[1]["errors"] == []
    assert sorted(_files(_video(cabinet))) == ["Alpha.mp4", "Bravo.png"]


def test_a_still_that_cant_be_backed_up_keeps_the_video_out(cabinet, monkeypatch):
    stage = _recorded(cabinet, "Bravo")
    real = shutil.copy2

    def copy2(src, dst, **kwargs):
        if Path(src).name == "Bravo.png":
            raise PermissionError(13, "Access is denied", str(src))
        return real(src, dst, **kwargs)

    monkeypatch.setattr(media_scan.shutil, "copy2", copy2)
    result = genmedia.put_in(cabinet, stage, genmedia.plan_put_in(cabinet, stage, overwrite=True), overwrite=True)
    assert result.imported == [] and "backup failed" in result.skipped[0][1]
    assert sorted(_files(_video(cabinet))) == ["Alpha.mp4", "Bravo.png"]


def test_a_still_that_cant_be_taken_out_stays_beside_the_video(cabinet, monkeypatch):
    stage = _recorded(cabinet, "Bravo")
    real = Path.unlink

    def unlink(self, *args, **kwargs):
        if self.name == "Bravo.png":
            raise PermissionError(13, "Access is denied", str(self))
        return real(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", unlink)
    result = genmedia.put_in(cabinet, stage, genmedia.plan_put_in(cabinet, stage, overwrite=True), overwrite=True)
    monkeypatch.setattr(Path, "unlink", real)
    still = _video(cabinet) / "Bravo.png"
    assert len(result.imported) == 1 and result.also_replaced == []
    assert [(p, "Access is denied" in why) for p, why in result.left_beside] == [(still, True)]
    [entry] = json.loads(result.manifest_path.read_text(encoding="utf-8"))["imports"]
    assert entry["also_replaced"] == []                     # undo has nothing to put back
    assert not any(result.manifest_path.with_suffix(".files").iterdir())
    assert genmedia.undo_put_in()[1]["errors"] == []
    assert sorted(_files(_video(cabinet))) == ["Alpha.mp4", "Bravo.png"] and still.read_bytes() == STILL


def test_an_interrupted_put_in_is_undone_with_the_still(cabinet, monkeypatch):
    """Stopped after the video went in but before the record said so: the
    entry is still pending, and undo takes the video out and puts the still back."""
    stage = _recorded(cabinet, "Bravo")
    monkeypatch.setattr(media_scan, "complete_step", lambda *_a, **_k: None)
    result = genmedia.put_in(cabinet, stage, genmedia.plan_put_in(cabinet, stage, overwrite=True), overwrite=True)
    assert json.loads(result.manifest_path.read_text(encoding="utf-8"))["pending"]
    assert media_scan.undo_import(result.manifest_path)["errors"] == []
    assert sorted(_files(_video(cabinet))) == ["Alpha.mp4", "Bravo.png"]
    assert _files(_video(cabinet))["Bravo.png"] == STILL


class _Montage:
    """clips.Tools that writes a few bytes instead of running ffmpeg."""

    def make_montage(self, clips, out: Path, *, seconds=7.5, start=8.0, size=(640, 480)) -> Path:
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(MP4 + b"montage of " + b", ".join(c.stem.encode() for c in clips))
        return out


def test_a_main_menu_video_with_overwrite_replaces_the_wheels_still(cabinet):
    still = _file(cabinet.media_dir / genmedia.MAIN_MENU / "Video" / "NES.png", STILL)
    menu, nes = genmedia.wheel_state(cabinet, genmedia.MAIN_MENU), genmedia.wheel_state(cabinet, "NES")
    assert genmedia.plan_menu_video(menu, nes).why == "the Main Menu has a video for it already"
    stage = genmedia.Stage.create(genmedia.stage_root(cabinet), "menu video")
    genmedia.make_menu_video(stage, genmedia.plan_menu_video(menu, nes, overwrite=True), tools=_Montage())
    stage.finish()
    [plan] = genmedia.plan_put_in(cabinet, stage, overwrite=True)
    assert plan.action == "replace" and plan.stills == [still]
    genmedia.put_in(cabinet, stage, [plan], overwrite=True)
    assert not still.exists() and (still.parent / "NES.mp4").is_file()
    assert genmedia.undo_put_in()[1]["errors"] == []
    assert still.read_bytes() == STILL and not (still.parent / "NES.mp4").exists()


def test_media_scan_takes_nothing_else_out_without_overwrite(cabinet, tmp_path):
    source = _file(tmp_path / "pack" / "Bravo.mp4", MP4 + b"from a pack")
    still = _video(cabinet) / "Bravo.png"
    report = media_scan.MediaScanReport(source_dir=source.parent, matched=[media_scan.ScanMatch(
        local=media_scan.LocalMediaFile(source, "video"), system="NES", game_name="Bravo", score=1.0,
        target_path=_video(cabinet) / "Bravo.mp4", bucket="matched", also_replaces=(still,))])
    result = media_scan.import_media(report, cabinet, manifest_dir=tmp_path / "manifests")
    assert len(result.imported) == 1 and result.also_replaced == [] and still.read_bytes() == STILL
    [entry] = json.loads(result.manifest_path.read_text(encoding="utf-8"))["imports"]
    assert "also_replaced" not in entry


# ─── what the command says ───────────────────────────────────────────────────

def _snapshot(cfg: Config) -> list:
    root = Path(cfg.hyperspin_dir)
    return sorted((str(p), p.stat().st_mtime_ns) for p in root.rglob("*") if p.is_file())


def test_the_dry_run_says_the_still_stays_and_changes_nothing(cabinet):
    stage = _recorded(cabinet, "Bravo", "Charlie")
    before = _snapshot(cabinet)
    out = " ".join(_run("put-in", stage.name).output.split())
    assert "2 file(s) to put in, 0 left out." in out
    assert "(its still Bravo.png stays beside it (--overwrite replaces it))" in out
    assert ("1 video(s) go in beside a still the game has, which stays there. "
            "With --overwrite the video replaces it (kept for undo).") in out
    assert "DRY RUN" in out
    out = " ".join(_run("put-in", stage.name, "--overwrite").output.split())
    assert "(replaces its still Bravo.png (kept for undo))" in out
    assert "1 video(s) replace a still the game has (kept for undo)." in out
    assert _snapshot(cabinet) == before


def test_a_long_dry_run_names_the_games_whose_still_stays(cabinet):
    names = [f"Game {n:02}" for n in range(1, 23)]
    rows = "".join(f'<game name="{n}"><description>{n}</description></game>' for n in ["Bravo", *names])
    _file(cabinet.databases_dir / "NES" / "NES.xml", f"<menu>{rows}</menu>".encode())
    stage = _recorded(cabinet, "Bravo", *names)
    out = _run("put-in", stage.name).output
    assert "23 file(s) to put in" in out and "→" not in out      # too many to list each
    assert "1 video(s) go in beside a still" in out and "NES > Bravo (USA): Bravo.png" in out


def test_put_in_without_overwrite_says_the_still_stayed(cabinet):
    stage = _recorded(cabinet, "Bravo")
    out = " ".join(_run("put-in", stage.name, "--apply").output.split())
    assert "1 file(s) put in." in out
    assert ("1 video(s) went in beside a still the game has, which stayed there. To replace those stills: "
            "spindoctor generate-media undo --apply, then put in again with --overwrite.") in out
    assert "NES > Bravo (USA): Bravo.png" in out
    assert (_video(cabinet) / "Bravo.png").is_file()


def test_put_in_with_overwrite_says_the_still_went_and_undo_puts_it_back(cabinet):
    stage = _recorded(cabinet, "Bravo")
    before = _files(_video(cabinet))
    out = " ".join(_run("put-in", stage.name, "--overwrite", "--apply").output.split())
    assert "1 file(s) put in." in out
    assert "1 still(s) taken out for the videos that replace them (kept: undo puts them back)." in out
    assert not (_video(cabinet) / "Bravo.png").exists()
    assert "1 file(s) undone" in _run("undo", "--apply").output
    assert _files(_video(cabinet)) == before


def test_put_in_all_says_it_too(cabinet):
    _recorded(cabinet, "Bravo")
    out = " ".join(_run("put-in", "--all").output.split())
    assert "1 video(s) go in beside a still the game has, which stays there." in out
    assert "NES > Bravo (USA): Bravo.png" in out
    out = " ".join(_run("put-in", "--all", "--overwrite", "--apply").output.split())
    assert "1 still(s) taken out for the videos that replace them" in out
    assert not (_video(cabinet) / "Bravo.png").exists()


def test_undo_of_one_game_says_its_still_comes_back(cabinet):
    stage = _recorded(cabinet, "Bravo")
    _run("put-in", stage.name, "--overwrite", "--apply")
    out = " ".join(_run("undo", "-s", "NES", "-g", "Bravo").output.split())
    assert "taken out, and Bravo.png comes back" in out and "DRY RUN" in out
    assert "1 file(s) undone" in _run("undo", "-s", "NES", "-g", "Bravo", "--apply").output
    assert _files(_video(cabinet))["Bravo.png"] == STILL


def test_undo_names_a_video_taken_out_by_hand_whose_still_comes_back(cabinet):
    stage = _recorded(cabinet, "Bravo")
    _run("put-in", stage.name, "--overwrite", "--apply")
    os.remove(_video(cabinet) / "Bravo.mp4")
    out = " ".join(_run("undo").output.split())
    assert "already gone:" in out and "(the file it replaced comes back)" in out
    _run("undo", "--apply")
    assert _files(_video(cabinet))["Bravo.png"] == STILL
