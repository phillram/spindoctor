"""Cache + manifest inventory and removal."""
from __future__ import annotations
from tests.helpers import write_bytes as _write_bytes

from spindoctor import cleanup
from spindoctor import config

import json
import time
from pathlib import Path

import pytest
from click.testing import CliRunner

import spindoctor.cleanup as cleanup_mod
import spindoctor.config as config_mod
from spindoctor.cleanup import (
    filter_files, FileEntry, prune_empty_dirs, remove, scan,
)
from spindoctor.cli import cli
from spindoctor.config import Config, save_config


@pytest.fixture
def isolated_home(tmp_path, monkeypatch):
    home = tmp_path / "spindoctor_home"
    home.mkdir()
    monkeypatch.setattr(config_mod, "CONFIG_DIR", home)
    monkeypatch.setattr(config_mod, "CONFIG_FILE", home / "config.json")
    monkeypatch.setattr(cleanup_mod, "CONFIG_DIR", home)
    yield home


def _touch(path: Path, content: str = "x", mtime: float | None = None) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    if mtime is not None:
        import os
        os.utime(path, (mtime, mtime))
    return path


def test_scan_empty_layout_returns_zero_counts(isolated_home, tmp_path):
    cfg = Config()
    reports = scan(cfg)
    assert all(r.count == 0 for r in reports.values())
    assert "match-cache" in reports
    assert "metadata-cache" in reports
    assert "db-backups" in reports
    # partial-downloads must also be present and zero when hyperspin_dir is unset.
    assert "partial-downloads" in reports
    assert reports["partial-downloads"].count == 0


def test_scan_finds_match_and_metadata_caches(isolated_home, tmp_path):
    _touch(isolated_home / "match_cache" / "MAME.json", json.dumps({"a": "1"}))
    _touch(isolated_home / "metadata_cache" / "ss" / "MAME" / "pacman.json", "{}")

    cfg = Config()
    reports = scan(cfg)
    assert reports["match-cache"].count == 1
    assert reports["metadata-cache"].count == 1
    assert reports["match-cache"].total_bytes > 0


def test_scan_finds_db_backups_and_restructure_manifests(isolated_home, tmp_path):
    roms = tmp_path / "ROMs"
    hyperspin = tmp_path / "HyperSpin"
    _touch(roms / "MAME" / "_spindoctor-restructure-20260101_010101.json", "{}")
    _touch(roms / "MAME" / "_spindoctor-misplaced-20260101_010101.json", "{}")
    _touch(hyperspin / "Databases" / "MAME" / "MAME.xml.20260101_010101.bak", "<x/>")

    cfg = Config(roms_dir=str(roms), hyperspin_dir=str(hyperspin))
    reports = scan(cfg)
    assert reports["restructure-manifests"].count == 1
    assert reports["misplaced-manifests"].count == 1
    assert reports["db-backups"].count == 1


def test_scan_includes_audit_export_dir(isolated_home, tmp_path):
    exports = tmp_path / "audits"
    _touch(exports / "audit_20260101_010101.csv", "system,games\n")
    cfg = Config(auto_audit_export_dir=str(exports))
    reports = scan(cfg)
    assert reports["audit-exports"].count == 1


def test_safe_flag_categories(isolated_home):
    cfg = Config()
    reports = scan(cfg)
    safe = {k: r.safe for k, r in reports.items()}
    # caches and audit exports rebuild themselves; backups/manifests do not.
    assert safe["match-cache"] is False     # some of it was chosen by hand
    assert safe["metadata-cache"] is True
    assert safe["audit-exports"] is True
    assert safe["partial-downloads"] is True
    assert safe["db-backups"] is False
    assert safe["migration-manifests"] is False
    assert safe["restructure-manifests"] is False


def test_the_undo_records_of_fixed_paths_are_listed_with_those_of_moves(isolated_home):
    folder = cleanup_mod.CONFIG_DIR / "migrations"
    _touch(folder / "migrate-20270101-100000.json", "{}")
    _touch(folder / "fix-paths-20270101-110000.json", "{}")
    assert scan(Config())["migration-manifests"].count == 2


def test_cleanup_safety_flags_agree_across_cli_and_gui(isolated_home):
    from spindoctor.gui import _CLEANUP_CATEGORIES, _HAND_MADE_CATEGORIES
    reports = scan(Config())
    assert set(reports) == set(cleanup_mod.CATEGORY_KEYS)
    assert {key for key, report in reports.items() if report.safe} == set(cleanup_mod.SAFE_CATEGORY_KEYS)
    for key, _label, safe in _CLEANUP_CATEGORIES:
        assert reports[key].safe == (safe and key not in _HAND_MADE_CATEGORIES)


def test_scan_finds_partial_download_sidecars(isolated_home, tmp_path):
    hyperspin = tmp_path / "HyperSpin"
    media = hyperspin / "Media"
    _touch(media / "MAME" / "Images" / "Wheel" / "1942.png.part", "abc")
    _touch(media / "SNES" / "Video" / "Super Mario World.mp4.part", "xy")
    _touch(media / "MAME" / "Images" / "Wheel" / "complete.png", "real")

    cfg = Config(hyperspin_dir=str(hyperspin))
    reports = scan(cfg)
    partials = reports["partial-downloads"]
    assert partials.count == 2
    assert partials.total_bytes == 5
    names = {f.path.name for f in partials.files}
    assert names == {"1942.png.part", "Super Mario World.mp4.part"}


def test_filter_files_older_than(isolated_home, tmp_path):
    now = 1_700_000_000.0
    old = FileEntry(tmp_path / "old.json", 100, now - 40 * 86400)
    fresh = FileEntry(tmp_path / "fresh.json", 100, now - 1 * 86400)
    selected = filter_files([old, fresh], older_than_days=30, now=now)
    assert selected == [old]


def test_filter_files_keep_recent(isolated_home, tmp_path):
    files = [
        FileEntry(tmp_path / f"f{i}.json", 10, 1_000_000 + i)
        for i in range(5)
    ]
    # Keep 2 newest (f4, f3) → delete the other 3 (f2, f1, f0)
    selected = filter_files(files, keep_recent=2)
    deleted_names = {f.path.name for f in selected}
    assert deleted_names == {"f2.json", "f1.json", "f0.json"}


def test_remove_dry_run_does_not_delete(isolated_home, tmp_path):
    p = _touch(tmp_path / "x.json", "data")
    entry = FileEntry(p, p.stat().st_size, p.stat().st_mtime)
    result = remove([entry], dry_run=True)
    assert result.count_removed == 1
    assert result.bytes_freed == 4
    assert p.exists()


def test_remove_actually_deletes(isolated_home, tmp_path):
    p = _touch(tmp_path / "x.json", "data")
    entry = FileEntry(p, p.stat().st_size, p.stat().st_mtime)
    result = remove([entry], dry_run=False)
    assert result.count_removed == 1
    assert result.bytes_freed == 4
    assert not p.exists()
    assert result.failed == []


def test_remove_handles_missing_file(isolated_home, tmp_path):
    p = tmp_path / "ghost.json"
    entry = FileEntry(p, 100, time.time())
    result = remove([entry], dry_run=False)
    assert result.count_removed == 0
    assert result.failed == []


def test_prune_empty_dirs_collapses_now_empty_tree(isolated_home, tmp_path):
    nested = tmp_path / "a" / "b" / "c"
    nested.mkdir(parents=True)
    n = prune_empty_dirs([tmp_path / "a"])
    assert n >= 3
    assert not (tmp_path / "a").exists()


def test_prune_empty_dirs_leaves_non_empty(isolated_home, tmp_path):
    keep = tmp_path / "a" / "b" / "file.txt"
    _touch(keep, "x")
    prune_empty_dirs([tmp_path / "a"])
    assert keep.exists()


def test_scan_filters_by_keys(isolated_home):
    _touch(isolated_home / "match_cache" / "MAME.json", "{}")
    _touch(isolated_home / "metadata_cache" / "x.json", "{}")
    cfg = Config()
    reports = scan(cfg, keys=["match-cache"])
    assert list(reports.keys()) == ["match-cache"]


def test_cleanup_does_not_mark_misplaced_undo_safe(isolated_home):
    assert not cleanup.scan(config.Config(), ["misplaced-manifests"])["misplaced-manifests"].safe


def test_filtered_cleanup_does_not_scan_other_categories(isolated_home, monkeypatch):
    def fail(*args, **kwargs):
        pytest.fail("unselected cache category was scanned")
    monkeypatch.setattr(cleanup, "_scan_glob", fail)
    assert cleanup.scan(config.Config(), []) == {}


def test_cleanup_includes_partial_identity_sidecars(isolated_home, tmp_path):
    hs = tmp_path / "hs"
    folder = hs / "Media" / "PC" / "Images" / "Wheel"
    part = _write_bytes(folder / "game.png.part")
    identity = _write_bytes(folder / "game.png.part.json", b"{}")
    orphan_identity = _write_bytes(folder / "other.png.part.json", b"{}")
    _write_bytes(folder / "game.png.part.bak")
    reports = cleanup.scan(config.Config(hyperspin_dir=str(hs)), ["partial-downloads"])
    assert {entry.path for entry in reports["partial-downloads"].files} == {
        part, identity, orphan_identity,
    }


@pytest.mark.parametrize("shared_scan", [False, True])
def test_atomic_cleanup_preserves_unowned_and_legacy_temps(isolated_home, tmp_path, shared_scan):
    hs = tmp_path / "hs"
    scratch = tmp_path / "shared-scratch"
    roots = [scratch, hs / "Databases" / "NES", isolated_home]
    owned = []
    unowned = []
    for folder in roots:
        owned.append(_write_bytes(folder / "spindoctor-atomic-abcdefgh.tmp", b"interrupted"))
        unowned.extend([
            _write_bytes(folder / "other-app.tmp", b"valuable"),
            _write_bytes(folder / "tmpabcdefgh.tmp", b"legacy or unrelated"),
        ])
    keys = ["stale-atomic-writes"]
    if shared_scan:
        keys.append("db-backups")
    cfg = Config(hyperspin_dir=str(hs), atomic_tmp_dir=str(scratch))
    report = scan(cfg, keys)["stale-atomic-writes"]
    assert report.safe
    assert {entry.path for entry in report.files} == set(owned)
    result = remove(report.files, dry_run=False)
    assert result.count_removed == 3
    assert all(not path.exists() for path in owned)
    assert all(path.read_bytes() in (b"valuable", b"legacy or unrelated") for path in unowned)


def test_keep_recent_keeps_the_newest_backups_of_each_file(isolated_home, tmp_path):
    """--keep-recent 2 kept the two newest database backups of the whole
    cabinet, and deleted every other system's only one."""
    databases = tmp_path / "HyperSpin" / "Databases"
    names = [("MAME", "MAME.xml.20260101_010101.bak"), ("MAME", "MAME.xml.20260102_010101.bak"),
             ("MAME", "MAME.xml.20260102_010101_2.bak"), ("MAME", "Genre.20260101_010101.bak"),
             ("NES", "NES.20250101_010101.bak"), ("SNES", "SNES.xml.bak"), ("SNES", "Hacks.xml.bak")]
    for n, (system, name) in enumerate(names):
        _touch(databases / system / name, mtime=1_700_000_000 + n)
    save_config(Config(hyperspin_dir=str(tmp_path / "HyperSpin")))
    result = CliRunner().invoke(cli, ["cleanup", "run", "--include", "db-backups", "--keep-recent", "2",
                                      "--apply", "--yes"])
    assert result.exit_code == 0, result.output
    assert {name for _s, name in names} - {p.name for p in databases.rglob("*.bak")} == {
        "MAME.xml.20260101_010101.bak"}


def test_prune_empty_dirs_only_takes_spindoctors_own_folders(isolated_home, tmp_path):
    """It removed every empty folder below where a category's files were: new
    wheels' empty media and ROM folders went with a half-finished download."""
    roms, media = tmp_path / "ROMs", tmp_path / "HyperSpin" / "Media"
    for folder in (roms / "New System", media / "New System" / "Images" / "Wheel"):
        folder.mkdir(parents=True)
    _touch(roms / "MAME" / "_spindoctor-restructure-20260101_010101.json", "{}")
    _touch(media / "NES" / "Video" / "Mario.mp4.part")
    cached = _touch(isolated_home / "metadata_cache" / "ss" / "MAME" / "pacman.json", "{}")
    save_config(Config(roms_dir=str(roms), hyperspin_dir=str(tmp_path / "HyperSpin")))
    result = CliRunner().invoke(cli, [
        "cleanup", "run", "--include", "partial-downloads", "--include", "restructure-manifests",
        "--include", "metadata-cache", "--prune-empty-dirs", "--apply", "--yes"])
    assert result.exit_code == 0, result.output
    assert (roms / "New System").is_dir() and (media / "New System" / "Images" / "Wheel").is_dir()
    assert (media / "NES" / "Video").is_dir() and not any((media / "NES" / "Video").iterdir())
    assert not cached.parent.exists()


def test_only_dated_backups_are_offered_and_never_the_one_in_use(isolated_home, tmp_path):
    """`ledblinky profiles` reads the first copy of Controls.ini, and a MAME.bak
    without a date is somebody's own."""
    databases = tmp_path / "HyperSpin" / "Databases" / "MAME"
    lights = tmp_path / "LEDBlinky"
    databases.mkdir(parents=True)
    lights.mkdir()
    for name in ("MAME.bak", "MAME.xml.bak", "MAME.20260102_030405.bak", "MAME.20260102_030405_2.bak"):
        (databases / name).write_text("x", encoding="utf-8")
    (lights / "controls.ini").write_text("[rally]\n", encoding="utf-8")
    for name in ("controls.ini.20250102_030405.bak", "controls.ini.20260102_030405.bak", "colors.bak"):
        (lights / name).write_text("[rally]\nP1NumButtons=2\n", encoding="utf-8")
    config = Config(hyperspin_dir=str(tmp_path / "HyperSpin"), ledblinky_dir=str(lights))
    reports = scan(config, ["db-backups", "ledblinky-backups"])
    assert sorted(f.path.name for f in reports["db-backups"].files) == [
        "MAME.20260102_030405.bak", "MAME.20260102_030405_2.bak"]
    assert [f.path.name for f in reports["ledblinky-backups"].files] == ["controls.ini.20260102_030405.bak"]


def test_listing_the_categories_does_not_search_the_cabinet(isolated_home, tmp_path, monkeypatch):
    save_config(Config(roms_dir=str(tmp_path / "Games"), hyperspin_dir=str(tmp_path / "HyperSpin")))
    for folder in ("Games", "HyperSpin/Databases", "HyperSpin/Media"):
        (tmp_path / folder).mkdir(parents=True)
    searched = []
    monkeypatch.setattr(Path, "rglob", lambda self, pattern: searched.append(self) or iter(()))
    result = CliRunner().invoke(cli, ["cleanup", "categories"])
    assert result.exit_code == 0 and "db-backups" in result.output
    assert not [p for p in searched if tmp_path / "Games" == p or tmp_path / "HyperSpin" in p.parents]


def test_copies_in_the_backup_folder_are_found_without_touching_full_backups(isolated_home, tmp_path):
    """Nothing cleaned up the backup folder, which every edit fills when it is set."""
    backups, lights = tmp_path / "Backups", tmp_path / "LEDBlinky"
    _touch(lights / "controls.ini")
    wanted = [_touch(backups / name) for name in (
        "HyperSpin/MAME.20260102_030405.bak", "RocketLauncher/Settings/MAME/Emulators.20260102_030405.bak",
        "Emulators/retroarch/retroarch.cfg.20260102_030405.bak", "LEDBlinky/controls.ini.20260102_030405.bak")]
    for name in ("HyperSpin/mine.bak", "spindoctor-backup-20260102_030405/databases/MAME.20250102_030405.bak"):
        _touch(backups / name)
    _touch(backups / "LEDBlinky" / "controls.ini.20250102_030405.bak", "[rally]\nP1NumButtons=2\n")   # in use
    found = scan(Config(backup_dir=str(backups), ledblinky_dir=str(lights)), ["backup-folder"])["backup-folder"]
    assert sorted(f.path for f in found.files) == sorted(wanted) and not found.safe

    # The cabinet itself can be in there: its own copies count once, as what they are.
    live = _touch(backups / "HyperSpin" / "Databases" / "MAME" / "MAME.20260102_030405.bak")
    reports = scan(Config(backup_dir=str(backups), hyperspin_dir=str(backups / "HyperSpin")))
    assert [f.path for f in reports["db-backups"].files] == [live]
    assert not [f for f in reports["backup-folder"].files if f.path.parent.name in ("HyperSpin", "MAME") and
                "HyperSpin" in f.path.parts]


def test_the_audit_counts_what_a_run_would_remove(isolated_home, tmp_path):
    databases = tmp_path / "HyperSpin" / "Databases" / "MAME"
    for days in (1, 40, 50, 60):
        _touch(databases / f"MAME.202601{days:02}_030405.bak", "12345", time.time() - days * 86400)
    save_config(Config(hyperspin_dir=str(tmp_path / "HyperSpin")))

    def counted(*options):
        result = CliRunner().invoke(cli, ["cleanup", "audit", "-c", "db-backups", "--json", *options])
        report, = json.loads(result.output)
        return report["files"], report["bytes"]

    assert counted() == (4, 20)
    assert counted("--older-than", "30") == (3, 15)
    assert counted("--older-than", "30", "--keep-recent", "2") == (1, 5)
