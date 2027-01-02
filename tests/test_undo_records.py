"""``spindoctor undo``: every change that left a record, in one list."""
from __future__ import annotations

import json
from pathlib import Path

import pytest
from click.testing import CliRunner

from spindoctor import curate, edit, media_scan, migrate, play_time_fix, themes, undo_records
from spindoctor.cli import cli
from spindoctor.config import load_config
from tests.helpers import build_nes_library

FOLDERS = ((migrate, "MIGRATIONS_DIR", "migrations"), (curate, "CURATION_DIR", "curation"), (edit, "EDIT_DIR", "edits"),
           (edit, "RENAME_DIR", "renames"), (media_scan, "MANIFEST_DIR", "media_imports"),
           (themes, "THEMES_DIR", "themes"), (play_time_fix, "BACKUPS_DIR", "play-times"))


@pytest.fixture
def cabinet(tmp_path, config_home, monkeypatch):
    for module, name, folder in FOLDERS:
        monkeypatch.setattr(module, name, config_home / folder)
    build_nes_library(tmp_path)
    return tmp_path


def _run(*args, code=0):
    result = CliRunner().invoke(cli, list(args))
    assert result.exit_code == code, result.output
    return result.output


def _files(folder):
    return {str(p.relative_to(folder)): p.read_bytes() for p in folder.rglob("*")
            if p.is_file() and not p.name.startswith("_spindoctor")}


def _listed():
    return json.loads(_run("undo", "--list", "--json"))


def _theme(cabinet, *systems):
    for system in systems:
        art = cabinet / "hs" / "Media" / system / "Images" / "Special A" / "bar.png"
        art.parent.mkdir(parents=True, exist_ok=True)
        art.write_bytes(b"old " + system.encode())
    pack = cabinet / "pack"
    pack.mkdir(exist_ok=True)
    (pack / "bar.png").write_bytes(b"new")
    _run("theme-apply", str(pack), "--apply")


def _rename(cabinet):
    _run("rename", "--system", "nes", "--game", "zelda", "--to", "zelda 2", "--apply")


def _edit(cabinet):
    _run("batch-edit", "--system", "nes", "--set", "genre=Puzzle", "--apply")


def _archive(cabinet):
    for name in ("Orbit (USA)", "Orbit (Japan)"):
        (cabinet / "roms" / "nes" / f"{name}.nes").write_bytes(name.encode())
    _run("curate", "--system", "nes", "--apply")


def _add_media(cabinet):
    pack = cabinet / "art" / "Wheel"
    pack.mkdir(parents=True)
    (pack / "zelda.png").write_bytes(b"logo")
    _run("media-scan", str(cabinet / "art"), "--system", "nes", "--apply")


def _misplaced(cabinet):
    (cabinet / "roms" / "snes").mkdir()
    (cabinet / "roms" / "snes" / "Orbit.nes").write_bytes(b"rom")
    _run("find-misplaced", "--system", "snes", "--apply")


def _layout(cabinet):
    folder = cabinet / "roms" / "Sega Saturn"
    folder.mkdir()
    for disc in (1, 2):
        (folder / f"Orbit (Disc {disc}).iso").write_bytes(b"disc %d" % disc)
    _run("organize", "Sega Saturn", "--no-sort", "--restructure", "--apply")


def _fix_paths(cabinet):
    settings = cabinet / "hs" / "Settings" / "nes.ini"
    settings.parent.mkdir(exist_ok=True)
    settings.write_text("[exe info]\nrompath=D:\\Old\\ROMs\\nes\n", encoding="utf-8")
    _run("fix-paths", "--from", "D:\\Old", "--to", "E:\\New", "--apply")


@pytest.mark.parametrize("make, what, comes_back", [
    (_fix_paths, "Fix paths: D:\\Old to E:\\New", "rompath is D:\\Old\\ROMs\\nes again, not E:\\New"),
    (_rename, "Rename zelda to zelda 2", "The wheel lists zelda again"),
    (_edit, "Edit info, nes", "genre is"),
    (_archive, "Archive extra copies, nes", "back to"),
    (_add_media, "Add media, nes", "Put back the file that was at"),
    (_misplaced, "Move misplaced games", "Orbit.nes"),
    (_layout, "Change folder layout, Sega Saturn", "Orbit (Disc 1).iso"),
    (lambda cabinet: _theme(cabinet, "nes"), "Theme pack, nes", "Put back"),
])
def test_each_kind_of_change_is_listed_previewed_and_undone(cabinet, make, what, comes_back):
    if make is _layout:
        before = {f"Sega Saturn/Orbit (Disc {n}).iso" for n in (1, 2)}
    make(cabinet)
    changed = _files(cabinet / "roms"), _files(cabinet / "hs")
    [record] = _listed()
    assert record["what"].startswith(what)

    preview = _run("undo", record["name"])
    assert comes_back in preview and "DRY RUN" in preview
    assert (_files(cabinet / "roms"), _files(cabinet / "hs")) == changed and _listed() == [record]

    _run("undo", record["name"], "--apply")
    assert (_files(cabinet / "roms"), _files(cabinet / "hs")) != changed
    assert _listed() == []
    if make is _layout:
        assert before <= {name.replace("\\", "/") for name in _files(cabinet / "roms")}


def test_every_folder_layout_can_be_undone_not_only_the_latest(cabinet):
    _layout(cabinet)
    folder = cabinet / "roms" / "Sega Saturn"
    for disc in (1, 2):
        (folder / f"Pixel (Disc {disc}).iso").write_bytes(b"x")
    _run("organize", "Sega Saturn", "--no-sort", "--restructure", "--apply")
    newer, older = sorted(_listed(), key=lambda r: "Orbit" in Path(r["name"]).read_text(encoding="utf-8"))
    _run("undo", older["name"], "--apply")
    assert (folder / "Orbit (Disc 1).iso").is_file() and not (folder / "Pixel (Disc 1).iso").exists()
    assert [r["name"] for r in _listed()] == [newer["name"]]


def test_one_system_of_a_theme_pack_can_be_undone_alone(cabinet):
    _theme(cabinet, "nes", "snes")
    [record] = _listed()
    assert record["systems"] == ["nes", "snes"]
    preview = _run("undo", record["name"], "--system", "NES")
    assert str(cabinet / "hs" / "Media" / "nes") in preview and str(cabinet / "hs" / "Media" / "snes") not in preview
    _run("undo", record["name"], "--system", "NES", "--apply")
    art = [cabinet / "hs" / "Media" / s / "Images" / "Special A" / "bar.png" for s in ("nes", "snes")]
    assert [p.read_bytes() for p in art] == [b"old nes", b"new"]
    assert _listed()[0]["systems"] == ["snes"]
    assert "no part for nes" in _run("undo", record["name"], "--system", "nes", "--apply", code=1)


def test_the_systems_of_one_archive_run_go_together(cabinet, config_home):
    """They were a row each, and undoing one left the others archived."""
    for system in ("nes", "snes"):
        kept = cabinet / "roms" / system / "_retired" / "Orbit.nes"
        kept.parent.mkdir(parents=True)
        kept.write_bytes(b"rom")
        record = config_home / "curation" / f"curate-20260101_10000{len(system)}.json"
        record.parent.mkdir(parents=True, exist_ok=True)
        record.write_text(json.dumps({"timestamp": "20260101_100000", "system": system, "run": "r", "moves": [
            {"src": str(cabinet / "roms" / system / "Orbit.nes"), "dest": str(kept)}]}), encoding="utf-8")
    [run] = _listed()
    assert run["files"] == 2 and sorted(run["systems"]) == ["nes", "snes"]
    (cabinet / "roms" / "nes" / "_retired" / "Orbit.nes").unlink()
    _run("undo", run["name"], "--apply", code=1)        # one can't come back; the other still does
    assert (cabinet / "roms" / "snes" / "Orbit.nes").is_file()


def test_a_damaged_record_is_named_and_hides_no_other(cabinet, config_home):
    _rename(cabinet)
    (config_home / "edits").mkdir()
    (config_home / "edits" / "edit-20260101_100000.json").write_text('{"games": [', encoding="utf-8")
    assert [(r["what"], r["when"]) for r in _listed() if r["damaged"]] == [
        ("Edit info (damaged record)", "2026-01-01 10:00:00")]
    assert [bool(r["damaged"]) for r in _listed()] == [False, True]
    assert "is damaged" in _run("undo", "edits/edit-20260101_100000.json", "--apply", code=1)
    assert "No such undo record" in _run("undo", "renames/gone.json", code=1)


def test_the_roms_drive_can_be_left_out(cabinet):
    """It can be asleep, so the window lists the rest first."""
    _rename(cabinet)
    _misplaced(cabinet)
    roms = load_config().roms_dir
    assert [r.kind for r in undo_records.list_records()] == [undo_records.RENAME]
    assert [r.kind for r in undo_records.list_records(roms, own_folder=False)] == [undo_records.MISPLACED]
