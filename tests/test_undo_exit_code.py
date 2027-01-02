"""What the undo commands have in common: which run they take, and how they end.

An undo that couldn't put everything back must not look like a success.

The errors were printed, but the command still ended with exit code 0, so the
GUI showed the run as OK.
"""
from __future__ import annotations

import pytest
from click.testing import CliRunner

from spindoctor import cli as cli_mod
from spindoctor import curate, edit, media_scan, migrate, misplaced, organize, themes
from spindoctor.config import Config

UNDO = {
    "find-misplaced": (["find-misplaced", "--undo"], misplaced, "undo_moves",
                       "find_latest_misplaced_manifest", {"reverted": 1}),
    "curate": (["curate", "--undo"], curate, "undo_curation", "find_latest_manifest", {"reverted": 1}),
    "media-scan": (["media-scan", "--undo"], media_scan, "undo_import", "find_latest_manifest", {"reverted": 1}),
    "theme-apply": (["theme-apply", "--undo", "latest"], themes, "undo_plan", "find_latest_manifest",
                    {"restored": 1}),
    "organize": (["organize", "nes", "--no-sort", "--undo"], organize, "undo_restructure",
                 "find_latest_manifest", {"moves_reverted": 1, "creates_removed": 0}),
    "migrate": (["migrate", "--undo", "latest"], migrate, "undo_migration", "find_latest_manifest",
                {"moves_reverted": 1, "destinations_removed": 0, "config_restored": False}),
}


@pytest.fixture
def cabinet(tmp_path, monkeypatch):
    cfg = Config(roms_dir=str(tmp_path / "roms"), hyperspin_dir=str(tmp_path / "hs"))
    (tmp_path / "roms" / "nes").mkdir(parents=True)
    (tmp_path / "hs").mkdir()
    for name in ("_cfg", "_checked_cfg"):
        monkeypatch.setattr(cli_mod, name, lambda: cfg)
    return tmp_path


@pytest.mark.parametrize("errors,code", [([], 0), (["a.nes: missing during undo"], 1)])
@pytest.mark.parametrize("command", UNDO)
def test_undo_exit_code_says_whether_everything_went_back(cabinet, monkeypatch, command, errors, code):
    args, module, undo, latest, summary = UNDO[command]
    manifest = cabinet / "run.json"
    manifest.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(module, latest, lambda *a, **k: manifest)
    monkeypatch.setattr(module, undo, lambda *a, **k: {**summary, "errors": errors})

    result = CliRunner().invoke(cli_mod.cli, args)

    assert result.exit_code == code, result.output
    assert all(error in result.output for error in errors)


@pytest.mark.parametrize("command", ["rename", "clone"])
@pytest.mark.parametrize("note,code", [("moved back", 0), ("undo failed: in use", 1)])
def test_rename_undo_exit_code(cabinet, monkeypatch, command, note, code):
    manifest = cabinet / "rename.json"
    manifest.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(edit, "undo_rename", lambda *a: [
        edit.FileChange(kind="rom", src=None, dest=None, note=note)])

    result = CliRunner().invoke(cli_mod.cli, [command, "--undo", str(manifest)])

    assert result.exit_code == code, result.output


NAMED = {"find-misplaced": "moves", "media-scan": "imports"}


@pytest.mark.parametrize("command", NAMED)
def test_undo_takes_the_run_it_is_given(cabinet, monkeypatch, command):
    """--undo alone takes the newest run, which may not be the one meant."""
    _args, module, undo, latest, summary = UNDO[command]
    older, newest = cabinet / "roms" / "older.json", cabinet / "roms" / "newest.json"
    for path in (older, newest):
        path.write_text("{}", encoding="utf-8")
    undone = []
    monkeypatch.setattr(media_scan, "MANIFEST_DIR", cabinet / "roms")
    monkeypatch.setattr(module, latest, lambda *a, **k: newest)
    monkeypatch.setattr(module, undo, lambda path: undone.append(path) or {**summary, "errors": []})

    for args in (["--manifest", str(older)], ["--manifest", "older.json"], []):
        result = CliRunner().invoke(cli_mod.cli, [command, "--undo", *args])
        assert result.exit_code == 0, result.output
    assert undone == [older, older, newest]
    assert CliRunner().invoke(cli_mod.cli, [command, "--manifest", str(older)]).exit_code == 2


@pytest.mark.parametrize("record", ['{"swaps": [{"targ', '{"%s": [{"nothing": 1}]}'])
@pytest.mark.parametrize("args,key", [
    (["find-misplaced", "--undo", "--manifest"], "moves"),
    (["media-scan", "--undo", "--manifest"], "imports"),
    (["theme-apply", "--undo"], "swaps"),
    (["batch-edit", "--undo"], "games"),
    (["rename", "--undo"], "moves"),
    (["clone", "--undo"], "moves"),
], ids=lambda value: value[0] if isinstance(value, list) else "")
def test_undo_says_a_record_is_damaged(cabinet, args, key, record):
    path = cabinet / "record.json"
    path.write_text(record.replace("%s", key), encoding="utf-8")

    result = CliRunner().invoke(cli_mod.cli, [*args, str(path)])

    assert result.exit_code == 1 and isinstance(result.exception, SystemExit), repr(result.exception)
    assert "damaged" in result.output and path.exists()


@pytest.mark.parametrize("command", NAMED)
def test_undo_says_a_record_is_gone(cabinet, command):
    result = CliRunner().invoke(cli_mod.cli, [command, "--undo", "--manifest", str(cabinet / "gone.json")])
    assert result.exit_code == 1 and "its record is deleted" in result.output
