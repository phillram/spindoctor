"""Real media put in over a stand-in takes the stand-in out of its folder's
``spindoctor-placeholders*.json`` (the other entries stay), and an undo puts it
back.  ``generate-media tidy`` takes out entries whose file was replaced some
other way.  On a real cabinet a wheel's list went on naming all 41 drawn titles
after media-scan had put LaunchBox logos over 26 of them."""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
from click.testing import CliRunner

import spindoctor.config as config_mod
from spindoctor import genmedia, media_scan, placeholders
from spindoctor.cli import cli
from spindoctor.config import Config, save_config
from spindoctor.media import MediaDownloader

GAMES = ("Alpha", "Bravo", "Charlie", "Delta")


def _put(path: Path, data: bytes) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def _standin(path: Path, data: bytes, kind: str = "drawn", game: str = "Alpha",
             list_name: str = placeholders.LIST_NAME) -> Path:
    _put(path, data)
    placeholders.record(path.parent, [placeholders.describe(path, kind, game)], list_name)
    return path


def _listed(folder: Path) -> set:
    return set(placeholders.read(folder))


@pytest.fixture
def cabinet(tmp_path, monkeypatch) -> Config:
    """An NES wheel of four games, with SpinDoctor's own folder (and its undo
    records) inside *tmp_path*."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(config_mod, "CONFIG_DIR", home)
    monkeypatch.setattr(config_mod, "CONFIG_FILE", home / "config.json")
    monkeypatch.setattr(genmedia, "CONFIG_DIR", home)
    monkeypatch.setattr(media_scan, "MANIFEST_DIR", home / "media_imports")
    cfg = Config(hyperspin_dir=str(tmp_path / "hs"), output_dir=str(tmp_path / "out"))
    _put(cfg.databases_dir / "Main Menu" / "Main Menu.xml", b'<menu><game name="NES"/></menu>')
    rows = "".join(f'<game name="{n}"><description>{n}</description></game>' for n in GAMES)
    _put(cfg.databases_dir / "NES" / "NES.xml", f"<menu>{rows}</menu>".encode())
    _put(Path(cfg.hyperspin_dir) / "Settings" / "NES.ini", b"[filters]\nwheels_only=false\n[video defaults]\npath=\n")
    save_config(cfg)
    return cfg


def _wheel(cfg: Config) -> Path:
    return cfg.media_dir / "NES" / "Images" / "Wheel"


def _video(cfg: Config) -> Path:
    return cfg.media_dir / "NES" / "Video"


def _drawn(cfg: Config, game: str, data: bytes = b"", list_name: str = placeholders.LIST_NAME) -> Path:
    return _standin(_wheel(cfg) / f"{game}.png", data or f"drawn {game}".encode(), "drawn", game, list_name)


def _import(cfg: Config, pack: Path, action: str = "copy"):
    report = media_scan.match_to_database(media_scan.scan_local_media(pack), "NES", cfg)
    assert [m.bucket for m in report.all()] == ["matched"]
    return media_scan.import_media(report, cfg, action=action)


# ─── media-scan --apply ──────────────────────────────────────────────────────

def test_an_import_over_a_drawn_title_takes_only_its_entry_out(cabinet, tmp_path):
    wheel = _wheel(cabinet)
    for game in ("Alpha", "Bravo", "Charlie"):
        _drawn(cabinet, game)
    before = (wheel / placeholders.LIST_NAME).read_bytes()
    result = _import(cabinet, _put(tmp_path / "pack" / "Wheel" / "Bravo.png", b"a real logo").parent.parent)
    assert (wheel / "Bravo.png").read_bytes() == b"a real logo"
    assert _listed(wheel) == {"alpha.png", "charlie.png"}
    assert placeholders.is_placeholder(wheel / "Alpha.png") and placeholders.is_placeholder(wheel / "Charlie.png")
    # The undo record keeps the entry, and undo puts it back with the drawn title.
    entry = json.loads(result.manifest_path.read_text(encoding="utf-8"))["imports"][0]
    assert [(row["name"], row["list"]) for row in entry["placeholders"]] == [("Bravo.png", placeholders.LIST_NAME)]
    assert media_scan.undo_import(result.manifest_path)["errors"] == []
    assert (wheel / "Bravo.png").read_bytes() == b"drawn Bravo" and placeholders.is_placeholder(wheel / "Bravo.png")
    assert (wheel / placeholders.LIST_NAME).read_bytes() == before


def test_a_real_logo_the_size_of_the_drawn_title_is_real_media(cabinet, tmp_path):
    # Same size as the stand-in: only the list entry going tells them apart.
    drawn = _drawn(cabinet, "Alpha", b"0123456789", list_name="spindoctor-placeholders-20261129.json")
    result = _import(cabinet, _put(tmp_path / "pack" / "Wheel" / "Alpha.png", b"9876543210").parent.parent)
    assert drawn.read_bytes() == b"9876543210" and not placeholders.is_placeholder(drawn)
    assert placeholders.list_files(drawn.parent) == []     # its only entry, so the list goes too
    assert media_scan.undo_import(result.manifest_path)["errors"] == []
    assert [p.name for p in placeholders.list_files(drawn.parent)] == ["spindoctor-placeholders-20261129.json"]
    assert drawn.read_bytes() == b"0123456789" and placeholders.is_placeholder(drawn)


def test_undo_of_several_files_brings_back_a_list_the_import_emptied(cabinet, tmp_path):
    wheel = _wheel(cabinet)
    _drawn(cabinet, "Alpha")
    _drawn(cabinet, "Bravo")
    before = (wheel / placeholders.LIST_NAME).read_bytes()
    pack = tmp_path / "pack"
    _put(pack / "Wheel" / "Alpha.png", b"a real logo")
    _put(pack / "Wheel" / "Bravo.png", b"another real logo")
    report = media_scan.match_to_database(media_scan.scan_local_media(pack), "NES", cabinet)
    result = media_scan.import_media(report, cabinet)
    assert len(result.imported) == 2 and placeholders.list_files(wheel) == []
    assert media_scan.undo_import(result.manifest_path)["errors"] == []
    assert (wheel / placeholders.LIST_NAME).read_bytes() == before


def test_undo_of_an_import_from_an_older_version_leaves_the_lists_alone(cabinet, tmp_path):
    # Older versions left the entry in and wrote no "placeholders" to the undo
    # record; their undo then needs the entry where it is.
    drawn = _drawn(cabinet, "Alpha")
    entry = placeholders.read(drawn.parent)["alpha.png"]
    result = _import(cabinet, _put(tmp_path / "pack" / "Wheel" / "Alpha.png", b"a real logo").parent.parent)
    placeholders.record(drawn.parent, [entry])
    data = json.loads(result.manifest_path.read_text(encoding="utf-8"))
    data["imports"][0].pop("placeholders", None)
    result.manifest_path.write_text(json.dumps(data), encoding="utf-8")
    assert media_scan.undo_import(result.manifest_path)["errors"] == []
    assert drawn.read_bytes() == b"drawn Alpha" and placeholders.is_placeholder(drawn)


@pytest.mark.parametrize("action", ["copy", "move"])
def test_undo_retries_a_placeholder_list_that_could_not_be_restored(cabinet, tmp_path, monkeypatch, action):
    drawn = _drawn(cabinet, "Alpha")
    source = _put(tmp_path / "pack" / "Wheel" / "Alpha.png", b"a real logo")
    result = _import(cabinet, source.parent.parent, action=action)
    real = placeholders._write

    def locked(*args, **kwargs):
        raise PermissionError("stand-in list is locked")

    monkeypatch.setattr(placeholders, "_write", locked)
    summary = media_scan.undo_import(result.manifest_path)
    assert summary["errors"] and drawn.read_bytes() == b"drawn Alpha"
    data = json.loads(result.manifest_path.read_text(encoding="utf-8"))
    assert [entry["game"] for entry in data["imports"]] == ["Alpha"]
    monkeypatch.setattr(placeholders, "_write", real)
    assert media_scan.undo_import(result.manifest_path)["errors"] == []
    assert placeholders.is_placeholder(drawn) and not result.manifest_path.exists()
    assert source.read_bytes() == b"a real logo"


# ─── generate-media put-in ───────────────────────────────────────────────────

def _stage(cfg: Config, game: str, kind: str, data: bytes):
    stage = genmedia.Stage.create(genmedia.stage_root(cfg), kind)
    stage.add(stage.new_item("NES", game, game, "wheel", kind, game, ".png"), data=data)
    stage.finish()
    return stage


def test_put_in_of_a_real_picture_over_a_drawn_title(cabinet):
    wheel = _wheel(cabinet)
    _drawn(cabinet, "Alpha")
    bravo = _drawn(cabinet, "Bravo")
    stage = _stage(cabinet, "Bravo", "copied", b"a logo found on the PC")
    plan = genmedia.plan_put_in(cabinet, stage)
    assert [(p.item.game, p.action) for p in plan] == [("Bravo", "replace")]
    genmedia.put_in(cabinet, stage, plan)
    assert bravo.read_bytes() == b"a logo found on the PC" and _listed(wheel) == {"alpha.png"}
    assert genmedia.undo_put_in()[1]["errors"] == []
    assert placeholders.is_placeholder(bravo) and _listed(wheel) == {"alpha.png", "bravo.png"}


def test_undo_of_a_redrawn_title_lists_the_old_one_again(cabinet):
    old = _drawn(cabinet, "Alpha", b"old drawn title")
    os.utime(old, (1_000_000_000, 1_000_000_000))
    stage = _stage(cabinet, "Alpha", "drawn", b"redrawn, with longer lines")
    genmedia.put_in(cabinet, stage, genmedia.plan_put_in(cabinet, stage))
    assert placeholders.is_placeholder(old) and old.read_bytes() == b"redrawn, with longer lines"
    assert genmedia.undo_put_in()[1]["errors"] == []
    assert old.read_bytes() == b"old drawn title" and placeholders.is_placeholder(old)


def test_undo_of_a_drawn_title_put_in_takes_its_entry_out(cabinet):
    _drawn(cabinet, "Alpha")
    stage = _stage(cabinet, "Delta", "drawn", b"drawn Delta")
    genmedia.put_in(cabinet, stage, genmedia.plan_put_in(cabinet, stage))
    assert _listed(_wheel(cabinet)) == {"alpha.png", "delta.png"}
    assert genmedia.undo_put_in()[1]["errors"] == []
    assert not (_wheel(cabinet) / "Delta.png").exists() and _listed(_wheel(cabinet)) == {"alpha.png"}


# ─── fetch-media and media-add ───────────────────────────────────────────────

class _Response:
    status_code = 200
    headers: dict = {}

    def raise_for_status(self):
        pass

    def iter_content(self, chunk_size):
        yield b"downloaded logo"

    def close(self):
        pass


def test_a_download_over_a_drawn_title_takes_its_entry_out(cabinet, monkeypatch):
    monkeypatch.setattr("spindoctor.media._image_readable", lambda _p: None)  # stand-in bytes, not a picture
    _drawn(cabinet, "Alpha")
    bravo = _drawn(cabinet, "Bravo")
    downloader = MediaDownloader(cabinet)
    downloader.fit_wheels = False
    downloader._session = type("S", (), {"get": staticmethod(lambda *a, **k: _Response())})()
    result = downloader.download("Bravo", "NES", "wheel", "https://example.invalid/logo.png")
    assert result.success and not result.skipped and bravo.read_bytes() == b"downloaded logo"
    assert _listed(_wheel(cabinet)) == {"alpha.png"}


class _Done:
    returncode = 0
    stderr = b""


class _Offline:
    def get(self, url, **_kwargs):
        import requests
        raise requests.ConnectionError(f"offline test session: {url}")


def test_an_hls_video_over_a_placeholder_clip_takes_its_entry_out(cabinet, monkeypatch):
    clip = _standin(_video(cabinet) / "Alpha.mp4", b"no video found", "clip", "Alpha")
    _standin(_video(cabinet) / "Bravo.mp4", b"no video found", "clip", "Bravo")

    def fake_ffmpeg(cmd, capture_output, timeout):
        Path(cmd[-1]).write_bytes(b"a real trailer")
        return _Done()

    monkeypatch.setattr("spindoctor.media._find_ffmpeg", lambda _hint: ("ffmpeg", "ffprobe"))
    monkeypatch.setattr("spindoctor.media.subprocess.run", fake_ffmpeg)
    monkeypatch.setattr("spindoctor.media._probe_hls_duration", lambda path, ffprobe: 60.0)
    monkeypatch.setattr("spindoctor.media._maybe_fix_video_audio", lambda *a, **k: None)
    downloader = MediaDownloader(cabinet)
    downloader._session = _Offline()
    result = downloader.download_to_path(clip, "https://example.invalid/master.m3u8", label="Alpha",
                                         media_type="video")
    assert result.success and not result.skipped and clip.read_bytes() == b"a real trailer"
    assert _listed(_video(cabinet)) == {"bravo.mp4"}


def test_media_add_over_a_placeholder_clip_takes_its_entry_out(cabinet, tmp_path):
    clip = _standin(_video(cabinet) / "Alpha.mp4", b"no video found", "clip", "Alpha")
    _standin(_video(cabinet) / "Bravo.mp4", b"no video found", "clip", "Bravo")
    source = _put(tmp_path / "mine.mp4", b"my own video")
    assert not MediaDownloader(cabinet).add_local_file(source, "Alpha", "NES", "video").skipped
    assert clip.read_bytes() == b"my own video" and _listed(_video(cabinet)) == {"bravo.mp4"}


# ─── the helpers ─────────────────────────────────────────────────────────────

def test_relist_puts_back_only_the_files_own_entries(tmp_path):
    path = _put(tmp_path / "media" / "Alpha.png", b"drawn")
    row = {"name": "Alpha.png", "size": 5, "sha1": "x", "kind": "drawn", "game": "Alpha"}
    placeholders.relist(path, [
        dict(row, list="../elsewhere.json"),                                # not a list name: the usual list
        dict(row, name="Bravo.png", list=placeholders.LIST_NAME),           # another file's
        {"list": placeholders.LIST_NAME},                                   # no entry
    ])
    assert [p.name for p in placeholders.list_files(path.parent)] == [placeholders.LIST_NAME]
    assert set(placeholders.read(path.parent)) == {"alpha.png"} and not (tmp_path / "elsewhere.json").exists()
    placeholders.relist(path, [])
    assert placeholders.list_files(path.parent) == []


def test_tidy_takes_out_entries_whose_file_was_replaced_some_other_way(tmp_path):
    keep = _standin(tmp_path / "Alpha.png", b"drawn alpha", game="Alpha")
    same_size = _standin(tmp_path / "Bravo.png", b"0123456789", game="Bravo")
    same_size.write_bytes(b"9876543210")
    bigger = _standin(tmp_path / "Charlie.png", b"drawn charlie", game="Charlie")
    bigger.write_bytes(b"a real logo, copied in by hand")
    gone = _standin(tmp_path / "Delta.png", b"drawn delta", game="Delta",
                    list_name="spindoctor-placeholders-20261122.json")
    gone.unlink()
    files = {p.name: p.read_bytes() for p in tmp_path.iterdir()}
    assert [e.name for e in placeholders.stale(tmp_path)] == ["Bravo.png", "Charlie.png", "Delta.png"]
    assert [e.name for e in placeholders.stale(tmp_path, ["charlie"])] == ["Charlie.png"]
    assert {p.name: p.read_bytes() for p in tmp_path.iterdir()} == files     # only looked
    assert [e.name for e in placeholders.tidy(tmp_path, ["charlie"])] == ["Charlie.png"]
    assert _listed(tmp_path) == {"alpha.png", "bravo.png", "delta.png"}
    assert [e.name for e in placeholders.tidy(tmp_path)] == ["Bravo.png", "Delta.png"]
    assert _listed(tmp_path) == {"alpha.png"} and placeholders.is_placeholder(keep)
    assert [p.name for p in placeholders.list_files(tmp_path)] == [placeholders.LIST_NAME]
    assert same_size.read_bytes() == b"9876543210" and bigger.exists()
    assert placeholders.tidy(tmp_path) == []


def _run(*args):
    result = CliRunner().invoke(cli, ["generate-media", *args])
    assert result.exception is None or isinstance(result.exception, SystemExit), result.output
    return result


def test_tidy_command(cabinet):
    wheel = _wheel(cabinet)
    _drawn(cabinet, "Alpha")
    bravo = _drawn(cabinet, "Bravo")
    bravo.write_bytes(b"a real logo copied in by hand")
    out = _run("tidy", "--all").output
    assert "NES: 1 no longer placeholders" in out and "Bravo.png" in out and "DRY RUN" in out
    assert _listed(wheel) == {"alpha.png", "bravo.png"}
    assert "No list entries to tidy" in _run("tidy", "-s", "NES", "-g", "alpha", "--apply").output
    assert "NES: 1 taken out of the list" in _run("tidy", "-s", "NES", "--apply").output
    assert _listed(wheel) == {"alpha.png"} and bravo.read_bytes() == b"a real logo copied in by hand"
    assert "No list entries to tidy" in _run("tidy", "--all").output
    assert _run("tidy").exit_code == 1
