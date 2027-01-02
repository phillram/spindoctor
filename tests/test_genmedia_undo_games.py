"""``generate-media undo --system --game``: one game's files out of HyperSpin's
media again, from any put-in, and a whole ``undo`` that names files already
taken out by hand.

After a put-in of a whole run, one bad take (an error screen, a black clip, a
first-run menu) could only come out with the whole last put-in, or by hand,
which the put-in's undo record never heard of.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest
from click.testing import CliRunner

import spindoctor.config as config_mod
from spindoctor import genmedia, media_scan
from spindoctor.cli import cli
from spindoctor.config import Config, save_config


@pytest.fixture
def cabinet(tmp_path, monkeypatch) -> Config:
    """An NES wheel: Alpha has a wheel picture and a video, Bravo, Charlie and
    Delta have nothing.  SpinDoctor's own folder is inside *tmp_path*."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(config_mod, "CONFIG_DIR", home)
    monkeypatch.setattr(config_mod, "CONFIG_FILE", home / "config.json")
    monkeypatch.setattr(genmedia, "CONFIG_DIR", home)
    monkeypatch.setattr(media_scan, "MANIFEST_DIR", home / "media_imports")
    cfg = Config(hyperspin_dir=str(tmp_path / "hs"), output_dir=str(tmp_path / "out"))
    _file(cfg.databases_dir / "Main Menu" / "Main Menu.xml", b'<menu><game name="NES"/></menu>')
    rows = "".join(f'<game name="{n}"><description>{n} (USA)</description></game>'
                   for n in ("Alpha", "Bravo", "Charlie", "Delta"))
    _file(cfg.databases_dir / "NES" / "NES.xml", f"<menu>{rows}</menu>".encode())
    _file(Path(cfg.hyperspin_dir) / "Settings" / "NES.ini", b"[filters]\nwheels_only=false\n")
    _file(cfg.media_dir / "NES" / "Images" / "Wheel" / "Alpha.png", b"Alpha's real logo")
    _file(cfg.media_dir / "NES" / "Video" / "Alpha.mp4", b"Alpha's real video")
    save_config(cfg)
    return cfg


def _file(path: Path, data: bytes) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def _run(*args):
    result = CliRunner().invoke(cli, ["generate-media", *args])
    assert result.exception is None or isinstance(result.exception, SystemExit), result.output
    return result


def _put_in(cfg, what, files, overwrite=False):
    """Stage *files* (``(game, title, media, kind, ext, data)``) as one batch
    and put it in: one put-in, one undo record."""
    stage = genmedia.Stage.create(genmedia.stage_root(cfg), what)
    for game, title, media, kind, ext, data in files:
        stage.add(stage.new_item("NES", game, title, media, kind, game, ext), data=data)
    stage.finish()
    result = genmedia.put_in(cfg, stage, genmedia.plan_put_in(cfg, stage, overwrite=overwrite),
                             overwrite=overwrite)
    assert len(result.imported) == len(files), result.skipped
    return stage, result.manifest_path


def _video(cfg, game, ext=".mp4"):
    return cfg.media_dir / "NES" / "Video" / f"{game}{ext}"


def _wheel(cfg, game):
    return cfg.media_dir / "NES" / "Images" / "Wheel" / f"{game}.png"


def _entries(manifest):
    return [e["game"] for e in json.loads(manifest.read_text(encoding="utf-8"))["imports"]]


def test_one_game_comes_out_of_an_earlier_put_in_and_a_later_undo_stays_right(cabinet):
    _a, first = _put_in(cabinet, "recordings", [
        ("Charlie", "Charlie", "video", "recorded", ".mp4", b"an error screen"),
        ("Delta", "Delta", "video", "recorded", ".mp4", b"a good take")])
    _b, last = _put_in(cabinet, "pictures", [("Bravo", "Bravo", "wheel", "copied", ".png", b"Bravo's logo")])

    dry = _run("undo", "-s", "NES", "-g", "Charlie")
    assert dry.exit_code == 0 and "1 file(s) put in for those games" in dry.output
    assert "NES > Charlie" in dry.output and "taken out" in dry.output and "DRY RUN" in dry.output
    assert _video(cabinet, "Charlie").read_bytes() == b"an error screen"

    out = _run("undo", "-s", "NES", "-g", "Charlie", "--apply")
    assert out.exit_code == 0 and "1 file(s) undone" in out.output
    assert not _video(cabinet, "Charlie").exists()
    assert _video(cabinet, "Delta").read_bytes() == b"a good take"
    assert _wheel(cabinet, "Bravo").read_bytes() == b"Bravo's logo"
    assert _entries(first) == ["Delta"] and _entries(last) == ["Bravo"]
    assert sorted(p.name for p in first.parent.iterdir()) == sorted([first.name, last.name])

    # The whole undos that follow take out the rest, and never trip on Charlie.
    assert "1 file(s) undone" in _run("undo", "--apply").output and not _wheel(cabinet, "Bravo").exists()
    whole = _run("undo", "--apply")
    assert whole.exit_code == 0 and "1 file(s) undone" in whole.output and "already gone" not in whole.output
    assert not _video(cabinet, "Delta").exists() and not first.exists()
    assert "Nothing to undo" in _run("undo").output


def test_a_put_in_left_empty_goes_and_its_batch_stays_put_in(cabinet):
    stage, manifest = _put_in(cabinet, "recordings",
                              [("Charlie", "Charlie", "video", "recorded", ".mp4", b"a black clip")])
    assert "1 file(s) undone" in _run("undo", "-s", "NES", "-g", "Charlie", "--apply").output
    assert not manifest.exists() and not _video(cabinet, "Charlie").exists()
    # The bad take stays in staging, and the batch isn't waiting again: put-in
    # --all won't bring it back, but naming it does.
    assert genmedia.Stage.load(stage.folder).put_in_at
    assert stage.target(stage.items[0]).read_bytes() == b"a black clip"
    assert "Nothing is waiting" in _run("put-in", "--all").output
    assert "1 file(s) put in" in _run("put-in", stage.name, "-g", "Charlie", "--apply").output
    assert _video(cabinet, "Charlie").read_bytes() == b"a black clip"


def test_the_file_it_replaced_comes_back(cabinet):
    _s, manifest = _put_in(cabinet, "pictures", [("Alpha", "Alpha", "wheel", "copied", ".png", b"a worse logo"),
                                                 ("Bravo", "Bravo", "wheel", "copied", ".png", b"Bravo's logo")],
                           overwrite=True)
    backups = manifest.with_suffix(".files")
    assert _wheel(cabinet, "Alpha").read_bytes() == b"a worse logo" and len(list(backups.iterdir())) == 1
    dry = _run("undo", "-s", "NES", "-g", "alpha").output
    assert "the file it replaced comes back" in dry
    assert "1 file(s) undone" in _run("undo", "-s", "NES", "-g", "alpha", "--apply").output
    assert _wheel(cabinet, "Alpha").read_bytes() == b"Alpha's real logo"
    assert _entries(manifest) == ["Bravo"] and list(backups.iterdir()) == []
    assert "1 file(s) undone" in _run("undo", "--apply").output
    assert _wheel(cabinet, "Alpha").read_bytes() == b"Alpha's real logo" and not _wheel(cabinet, "Bravo").exists()


def test_the_newest_put_in_of_a_place_comes_out_first(cabinet):
    _a, drawn = _put_in(cabinet, "titles", [("Charlie", "Charlie", "wheel", "drawn", ".png", b"a drawn title")])
    _b, real = _put_in(cabinet, "logos", [("Charlie", "Charlie", "wheel", "copied", ".png", b"a real logo")])
    files = genmedia.find_put_in_files(["NES"], ["Charlie"])
    assert [f.manifest for f in files] == [real]
    _run("undo", "-s", "NES", "-g", "Charlie", "--apply")
    assert _wheel(cabinet, "Charlie").read_bytes() == b"a drawn title"
    assert not real.exists() and _entries(drawn) == ["Charlie"]
    _run("undo", "-s", "NES", "-g", "Charlie", "--apply")
    assert not _wheel(cabinet, "Charlie").exists() and not drawn.exists()
    assert "Nothing to undo for those games" in _run("undo", "-s", "NES", "-g", "Charlie").output


def test_games_are_named_by_name_or_title_with_wildcards_on_their_wheel_only(cabinet):
    _put_in(cabinet, "recordings", [
        ("Charlie", "Charlie's Quest", "video", "recorded", ".mp4", b"a language menu"),
        ("Delta", "Delta", "still", "recorded", ".png", b"a settings screen"),
        ("Bravo", "Bravo", "video", "recorded", ".mp4", b"a good take")])
    files = genmedia.find_put_in_files(["nes"], ["charlie's quest", "D*"])
    assert sorted((f.game, f.title) for f in files) == [("Charlie", "Charlie's Quest"), ("Delta", "Delta")]
    assert all(f.batch.endswith("recordings") and f.when for f in files)
    assert genmedia.find_put_in_files(["SNES"], ["*"]) == []
    out = _run("undo", "-s", "NES", "-g", "Charlie's Quest", "-g", "Delta", "-g", "Zulu", "--apply").output
    assert "No file put in for Zulu on NES" in out and "2 file(s) undone" in out
    assert not _video(cabinet, "Charlie").exists() and not _video(cabinet, "Delta", ".png").exists()
    assert _video(cabinet, "Bravo").read_bytes() == b"a good take"
    nothing = _run("undo", "-s", "SNES", "-g", "Bravo", "--apply")
    assert nothing.exit_code == 0 and "Nothing to undo for those games" in nothing.output
    assert _video(cabinet, "Bravo").exists()


def test_wheel_and_games_go_together(cabinet):
    _put_in(cabinet, "recordings", [("Charlie", "Charlie", "video", "recorded", ".mp4", b"a take")])
    for args in (("-s", "NES"), ("-g", "Charlie")):
        result = _run("undo", *args, "--apply")
        assert result.exit_code == 2 and "together" in result.output
    assert _video(cabinet, "Charlie").exists()


def test_a_file_already_taken_out_by_hand_only_loses_its_record(cabinet):
    _s, manifest = _put_in(cabinet, "recordings", [
        ("Charlie", "Charlie", "video", "recorded", ".mp4", b"an error screen"),
        ("Delta", "Delta", "video", "recorded", ".mp4", b"a good take")])
    _video(cabinet, "Charlie").unlink()
    dry = _run("undo", "-s", "NES", "-g", "Charlie").output
    assert "already gone" in dry and "DRY RUN" in dry
    out = _run("undo", "-s", "NES", "-g", "Charlie", "--apply")
    assert out.exit_code == 0 and "already gone" in out.output and _entries(manifest) == ["Delta"]


def test_a_whole_undo_names_files_already_taken_out_by_hand(cabinet):
    _s, manifest = _put_in(cabinet, "recordings", [
        ("Charlie", "Charlie", "video", "recorded", ".mp4", b"an error screen"),
        ("Delta", "Delta", "video", "recorded", ".mp4", b"a good take"),
        ("Bravo", "Bravo", "video", "recorded", ".mp4", b"another good take")])
    _video(cabinet, "Charlie").unlink()
    dry = _run("undo")
    assert "1 of them is no longer there" in dry.output and "Charlie.mp4" in dry.output
    assert "DRY RUN" in dry.output
    out = _run("undo", "--apply")
    assert out.exit_code == 0 and "already gone" in out.output and "3 file(s) undone" in out.output
    assert not _video(cabinet, "Delta").exists() and not _video(cabinet, "Bravo").exists()
    assert not manifest.exists()


def test_a_place_a_later_import_filled_is_left_alone(cabinet):
    _s, put_in = _put_in(cabinet, "recordings", [("Charlie", "Charlie", "video", "recorded", ".mp4", b"a take")])
    # A video imported over it afterward, with media-scan (not a put-in).
    clip = _file(cabinet.media_dir.parent / "pack" / "Charlie.mp4", b"a scraped video")
    report = media_scan.MediaScanReport(source_dir=clip.parent)
    report.matched.append(media_scan.ScanMatch(
        local=media_scan.LocalMediaFile(clip, "video"), system="NES", game_name="Charlie", score=1.0,
        target_path=_video(cabinet, "Charlie"), bucket="matched"))
    later = media_scan.import_media(report, cabinet, overwrite=True).manifest_path
    dry = _run("undo", "-s", "NES", "-g", "Charlie").output
    assert f"a later import ({later.name})" in dry
    out = _run("undo", "-s", "NES", "-g", "Charlie", "--apply")
    assert out.exit_code == 0 and "0 file(s) undone" in out.output and "left alone" in out.output
    assert _video(cabinet, "Charlie").read_bytes() == b"a scraped video"
    assert _entries(put_in) == ["Charlie"]


def test_a_missing_backup_is_an_error_and_the_record_keeps_the_file(cabinet):
    _s, manifest = _put_in(cabinet, "pictures", [("Alpha", "Alpha", "wheel", "copied", ".png", b"a worse logo")],
                           overwrite=True)
    for backup in manifest.with_suffix(".files").iterdir():
        backup.unlink()
    out = _run("undo", "-s", "NES", "-g", "Alpha", "--apply")
    assert out.exit_code == 1 and "missing import backup" in out.output
    assert _wheel(cabinet, "Alpha").read_bytes() == b"a worse logo" and _entries(manifest) == ["Alpha"]
    assert not list(manifest.parent.glob("undo-*"))


def test_a_record_that_cant_be_saved_keeps_the_backups(cabinet, monkeypatch):
    _s, manifest = _put_in(cabinet, "pictures", [("Alpha", "Alpha", "wheel", "copied", ".png", b"a worse logo"),
                                                 ("Bravo", "Bravo", "wheel", "copied", ".png", b"Bravo's logo")],
                           overwrite=True)

    real = genmedia.checkpoint

    def locked(path, data):
        if path == manifest:
            raise PermissionError(13, "Access is denied")
        return real(path, data)

    monkeypatch.setattr(genmedia, "checkpoint", locked)
    summary = genmedia.undo_put_in_files(genmedia.find_put_in_files(["NES"], ["Alpha"]))
    assert summary["reverted"] == 1 and "Couldn't update the undo record" in summary["errors"][0]
    assert _wheel(cabinet, "Alpha").read_bytes() == b"Alpha's real logo"
    # Still listed with its backup: the whole undo puts the same file back.
    assert _entries(manifest) == ["Alpha", "Bravo"] and len(list(manifest.with_suffix(".files").iterdir())) == 1
    monkeypatch.setattr(genmedia, "checkpoint", real)
    assert genmedia.undo_put_in()[1]["errors"] == []
    assert _wheel(cabinet, "Alpha").read_bytes() == b"Alpha's real logo" and not _wheel(cabinet, "Bravo").exists()


def test_a_file_changed_since_it_was_put_in_is_left_alone(cabinet):
    _s, manifest = _put_in(cabinet, "pictures", [
        ("Alpha", "Alpha", "wheel", "copied", ".png", b"a worse logo"),
        ("Bravo", "Bravo", "wheel", "copied", ".png", b"Bravo's logo"),
        ("Charlie", "Charlie", "wheel", "copied", ".png", b"Charlie's logo")], overwrite=True)
    _wheel(cabinet, "Alpha").write_bytes(b"a logo made by hand")
    _wheel(cabinet, "Bravo").write_bytes(b"another logo made by hand")
    dry = _run("undo", "-s", "NES", "-g", "Alpha").output
    assert "left alone: it was changed or replaced since" in " ".join(dry.split())
    out = " ".join(_run("undo", "-s", "NES", "-g", "Alpha", "--apply").output.split())
    assert "0 file(s) undone" in out and "left alone, as it was changed or replaced" in out
    assert _wheel(cabinet, "Alpha").read_bytes() == b"a logo made by hand"
    (kept,) = [p for p in manifest.parent.rglob("Alpha.png")]       # the one the put-in replaced
    assert kept.read_bytes() == b"Alpha's real logo"
    assert _entries(manifest) == ["Alpha", "Bravo", "Charlie"]

    assert "left alone (changed or replaced since)" in " ".join(_run("undo").output.split())
    whole = " ".join(_run("undo", "--apply").output.split())
    assert "1 file(s) undone" in whole and "left alone, as it was changed or replaced" in whole
    assert _wheel(cabinet, "Bravo").read_bytes() == b"another logo made by hand"
    assert not _wheel(cabinet, "Charlie").exists()
    assert genmedia.last_put_in() is None
    # Taken away by hand, the changed logo makes room for the one the put-in replaced.
    _wheel(cabinet, "Alpha").unlink()
    _run("undo", "-s", "NES", "-g", "Alpha", "--apply")
    assert _wheel(cabinet, "Alpha").read_bytes() == b"Alpha's real logo" and _entries(manifest) == ["Bravo"]
    assert [p for p in manifest.parent.rglob("Alpha.png")] == [kept]
