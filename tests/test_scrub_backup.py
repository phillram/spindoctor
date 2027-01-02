"""Tests for scrub --backup-dir, scrub-restore, and --hs-favorites CLI commands."""
from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest
from click.testing import CliRunner

from spindoctor.cli import cli


# ─── helpers ─────────────────────────────────────────────────────────────────

def _make_stat_file(rl: Path, layout: str, system: str = "MAME") -> Path:
    """Write a fake Statistics.ini in the requested layout."""
    if layout == "classic":
        p = rl / "Settings" / "Global Statistics" / f"{system}.ini"
    elif layout == "legacy":
        p = rl / "Settings" / system / "Statistics.ini"
    else:  # newer
        p = rl / "Data" / "Statistics" / f"{system}.ini"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(f"[{system}]\nTimesPlayed=7\n", encoding="utf-8")
    return p


def _cfg_path(tmp_path: Path) -> Path:
    return tmp_path / ".spindoctor" / "config.json"


def _write_cfg(tmp_path: Path, rl_dir: str, hs_dir: str) -> None:
    p = _cfg_path(tmp_path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(
        json.dumps({"rocketlauncher_dir": rl_dir, "hyperspin_dir": hs_dir}),
        encoding="utf-8",
    )


# ─── _collect_stat_files ─────────────────────────────────────────────────────

def test_collect_stat_files_includes_global_aggregate(tmp_path):
    from spindoctor.cli import _collect_stat_files
    rl = tmp_path / "rl"
    # Global Statistics.ini must be included so scrub clears it — otherwise
    # the refresh fallback reads stale data from it after per-system files
    # are deleted, repopulating Most Played / Recently Played with old games.
    agg = rl / "Data" / "Statistics" / "Global Statistics.ini"
    agg.parent.mkdir(parents=True, exist_ok=True)
    agg.write_text("[Global]\nTotal=99\n", encoding="utf-8")
    result = _collect_stat_files(rl)
    assert agg in result


def test_collect_stat_files_all_three_layouts(tmp_path):
    from spindoctor.cli import _collect_stat_files
    rl = tmp_path / "rl"
    f1 = _make_stat_file(rl, "classic", "MAME")
    f2 = _make_stat_file(rl, "legacy", "Zinc")
    f3 = _make_stat_file(rl, "newer", "Dreamcast")
    result = _collect_stat_files(rl)
    assert f1 in result
    assert f2 in result
    assert f3 in result


# ─── _scrub_backup ────────────────────────────────────────────────────────────

def test_scrub_backup_stats_copies_files(tmp_path, monkeypatch):
    from spindoctor.cli import _scrub_backup
    from spindoctor.config import Config

    rl = tmp_path / "rl"
    stat_file = _make_stat_file(rl, "classic", "MAME")

    config = Config(rocketlauncher_dir=str(rl), hyperspin_dir=str(tmp_path / "hs"))
    # Patch FAVORITES_FILE to a non-existent path so only stats are backed up
    monkeypatch.setattr("spindoctor.favorites.FAVORITES_FILE", tmp_path / "nonexistent.json")

    backup_dir = tmp_path / "backups"
    folder, manifest = _scrub_backup(backup_dir, do_favorites=False, do_stats=True, config=config)

    assert folder.exists()
    assert (folder / "manifest.json").exists()
    assert len(manifest) == 1
    assert manifest[0]["original"] == str(stat_file)
    backed_up = folder / manifest[0]["backup"]
    assert backed_up.exists()
    assert backed_up.read_text() == stat_file.read_text()


def test_scrub_backup_favorites_copies_file(tmp_path, monkeypatch):
    from spindoctor.cli import _scrub_backup
    from spindoctor.config import Config

    fav_file = tmp_path / "favorites.json"
    fav_file.write_text('{"entries": [], "target_system": "Favorites"}', encoding="utf-8")
    monkeypatch.setattr("spindoctor.favorites.FAVORITES_FILE", fav_file)
    monkeypatch.setattr("spindoctor.cli.FAVORITES_FILE", fav_file, raising=False)

    config = Config(rocketlauncher_dir="", hyperspin_dir="")
    backup_dir = tmp_path / "backups"
    folder, manifest = _scrub_backup(backup_dir, do_favorites=True, do_stats=False, config=config)

    assert len(manifest) == 1
    assert (folder / "favorites.json").exists()


def test_scrub_backup_creates_manifest_json(tmp_path, monkeypatch):
    from spindoctor.cli import _scrub_backup
    from spindoctor.config import Config

    monkeypatch.setattr("spindoctor.favorites.FAVORITES_FILE", tmp_path / "nope.json")
    config = Config(rocketlauncher_dir="", hyperspin_dir="")
    folder, _ = _scrub_backup(tmp_path / "bk", False, False, config)

    manifest_path = folder / "manifest.json"
    assert manifest_path.exists()
    data = json.loads(manifest_path.read_text())
    assert "created" in data
    assert "files" in data


# ─── CLI: scrub --backup-dir (dry-run) ───────────────────────────────────────

def test_scrub_preview_makes_no_backup_folder(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(
        "spindoctor.config.CONFIG_FILE", tmp_path / ".spindoctor" / "config.json"
    )
    rl = tmp_path / "rl"
    _make_stat_file(rl, "classic", "MAME")
    _write_cfg(tmp_path, str(rl), str(tmp_path / "hs"))
    backup_dir = tmp_path / "backups"

    result = CliRunner().invoke(cli, ["scrub", "--stats", "--backup-dir", str(backup_dir)])
    assert result.exit_code == 0
    assert "DRY RUN" in result.output
    assert "Would back up 1 file(s)" in result.output
    assert not backup_dir.exists()


# ─── CLI: scrub --stats with actual files (regression: is_relative_to Python 3.8) ──

def test_scrub_stats_dry_run_lists_files(tmp_path, monkeypatch):
    """Dry-run scrub --stats must list found files without crashing.

    Regression test for Python 3.8 incompatibility: Path.is_relative_to() was
    added in 3.9.  The file-listing loop in scrub_cmd previously called
    f.is_relative_to(rl) and crashed with AttributeError on the cabinet's
    Python 3.8 build.  This test exercises that exact code path by ensuring at
    least one Statistics.ini exists, so the loop is entered.  It must pass on
    Python 3.8 (ubuntu-latest × 3.8 in CI).
    """
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(
        "spindoctor.config.CONFIG_FILE", tmp_path / ".spindoctor" / "config.json"
    )
    rl = tmp_path / "rl"
    stat_file = _make_stat_file(rl, "classic", "MAME")
    _write_cfg(tmp_path, str(rl), str(tmp_path / "hs"))

    runner = CliRunner()
    result = runner.invoke(cli, ["scrub", "--stats"])
    assert result.exit_code == 0, result.output
    # The filename must appear somewhere in the output (Rich may wrap it)
    flat = result.output.replace("\n", "")
    assert stat_file.name in flat
    # File was NOT deleted (dry-run)
    assert stat_file.exists()


def test_scrub_stats_apply_deletes_files(tmp_path, monkeypatch):
    """scrub --stats --apply deletes Statistics.ini files and reports them.

    Also a regression guard for the is_relative_to Python 3.8 crash: apply
    mode goes through the same listing loop before unlinking, so this ensures
    both the display path and the delete path work under Python 3.8.
    """
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(
        "spindoctor.config.CONFIG_FILE", tmp_path / ".spindoctor" / "config.json"
    )
    monkeypatch.setattr("spindoctor.favorites.FAVORITES_FILE", tmp_path / "nope.json")
    rl = tmp_path / "rl"
    stat_file = _make_stat_file(rl, "classic", "MAME")
    _write_cfg(tmp_path, str(rl), str(tmp_path / "hs"))

    runner = CliRunner()
    result = runner.invoke(cli, ["scrub", "--stats", "--apply"])
    assert result.exit_code == 0, result.output
    flat = result.output.replace("\n", "")
    assert stat_file.name in flat
    # File must be gone after --apply
    assert not stat_file.exists()
    assert "not modified" not in flat


# ─── CLI: scrub-restore ───────────────────────────────────────────────────────

def test_scrub_restore_dry_run_lists_files(tmp_path):
    """Dry-run restore prints files without touching them."""
    # Create a minimal backup folder
    backup = tmp_path / "scrub-20260101-120000"
    backup.mkdir()
    target = tmp_path / "restored_favorites.json"
    (backup / "favorites.json").write_text('{"entries": []}', encoding="utf-8")
    manifest = {
        "created": "20260101-120000",
        "files": [{"original": str(target), "backup": "favorites.json"}],
    }
    (backup / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

    runner = CliRunner()
    result = runner.invoke(cli, ["scrub-restore", str(backup)])
    assert result.exit_code == 0
    # Rich may hard-wrap long paths at character boundaries (not word boundaries),
    # e.g. "restored_favorites.json" → "restore\nd_favorites.json".
    # Strip newlines (not join-with-space) so the filename reassembles correctly.
    flat = result.output.replace("\n", "")
    assert "DRY RUN" in flat
    assert target.name in flat          # at minimum the filename appears
    # File was NOT written (dry-run)
    assert not target.exists()


def test_scrub_restore_apply_writes_files(tmp_path):
    """--apply copies files back to original locations."""
    backup = tmp_path / "scrub-20260101-120000"
    backup.mkdir()
    target = tmp_path / "favorites.json"
    (backup / "favorites.json").write_text('{"entries": []}', encoding="utf-8")
    manifest = {
        "created": "20260101-120000",
        "files": [{"original": str(target), "backup": "favorites.json"}],
    }
    (backup / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

    runner = CliRunner()
    result = runner.invoke(cli, ["scrub-restore", str(backup), "--apply"])
    assert result.exit_code == 0
    assert target.exists()
    assert target.read_text() == '{"entries": []}'


def test_scrub_restore_that_misses_a_file_restores_the_rest_and_fails(tmp_path):
    backup = tmp_path / "scrub-20260101-120000"
    backup.mkdir()
    (backup / "b.json").write_text("b", encoding="utf-8")
    (backup / "manifest.json").write_text(json.dumps({"files": [
        {"original": str(tmp_path / "a.json"), "backup": "a.json"},   # not in the backup any more
        {"original": str(tmp_path / "b.json"), "backup": "b.json"},
    ]}), encoding="utf-8")

    result = CliRunner().invoke(cli, ["scrub-restore", str(backup), "--apply"])
    assert result.exit_code == 1 and "1 error(s)" in result.output
    assert (tmp_path / "b.json").read_text(encoding="utf-8") == "b"


def test_scrub_restore_missing_manifest_exits(tmp_path):
    """scrub-restore fails clearly when manifest.json is missing."""
    backup = tmp_path / "not-a-backup"
    backup.mkdir()

    runner = CliRunner()
    result = runner.invoke(cli, ["scrub-restore", str(backup)])
    assert result.exit_code != 0
    assert "manifest.json" in result.output.lower() or "manifest" in result.output


def test_scrub_restore_empty_manifest(tmp_path):
    """scrub-restore handles an empty files list gracefully."""
    backup = tmp_path / "scrub-empty"
    backup.mkdir()
    (backup / "manifest.json").write_text(
        json.dumps({"created": "20260101-000000", "files": []}),
        encoding="utf-8",
    )

    runner = CliRunner()
    result = runner.invoke(cli, ["scrub-restore", str(backup), "--apply"])
    assert result.exit_code == 0
    assert "nothing" in result.output.lower() or "0" in result.output


# ─── collect_native_fav_files ─────────────────────────────────────────────────

def _build_hs_layout(tmp_path: Path):
    """Create a minimal HyperSpin + RocketLauncher layout with per-system fav files."""
    hs = tmp_path / "hs"
    rl = tmp_path / "rl"
    roms = tmp_path / "roms"
    for d in (hs, rl, roms):
        d.mkdir()
    # Config
    cfg_file = tmp_path / ".spindoctor" / "config.json"
    cfg_file.parent.mkdir()
    cfg_file.write_text(
        json.dumps({
            "hyperspin_dir": str(hs),
            "rocketlauncher_dir": str(rl),
            "roms_dir": str(roms),
        }),
        encoding="utf-8",
    )
    # Main Menu.xml so get_systems can enumerate systems
    mm = hs / "Databases" / "Main Menu"
    mm.mkdir(parents=True)
    (mm / "Main Menu.xml").write_text(
        '<menu><game name="Super Nintendo"/><game name="MAME"/></menu>',
        encoding="utf-8",
    )
    return hs, rl, cfg_file


def _write_fav_files(hs: Path, sys_name: str, ini=False, txt=False, xml_fav=False):
    sys_dir = hs / "Databases" / sys_name
    sys_dir.mkdir(parents=True, exist_ok=True)
    # Base XML is always needed
    fav_attr = ' favorite="1"' if xml_fav else ''
    (sys_dir / f"{sys_name}.xml").write_text(
        f'<menu><game name="Kirby"{fav_attr}><description>Kirby</description></game></menu>',
        encoding="utf-8",
    )
    if ini:
        (sys_dir / f"{sys_name}_Favorites.ini").write_text("Kirby\n", encoding="utf-8")
    if txt:
        (sys_dir / "favorites.txt").write_text("Kirby\n", encoding="utf-8")


def test_collect_native_fav_files_finds_ini(tmp_path, monkeypatch):
    from spindoctor.favorites import collect_native_fav_files
    from spindoctor.config import Config
    hs, rl, cfg_file = _build_hs_layout(tmp_path)
    _write_fav_files(hs, "Super Nintendo", ini=True)
    monkeypatch.setattr("spindoctor.config.CONFIG_FILE", cfg_file)
    cfg = Config(hyperspin_dir=str(hs), rocketlauncher_dir=str(rl))
    ini_files, txt_files, xml_files = collect_native_fav_files(cfg)
    assert any("Super Nintendo_Favorites.ini" in str(f) for f in ini_files)
    assert txt_files == []
    assert xml_files == []


def test_collect_native_fav_files_finds_txt(tmp_path, monkeypatch):
    from spindoctor.favorites import collect_native_fav_files
    from spindoctor.config import Config
    hs, rl, cfg_file = _build_hs_layout(tmp_path)
    _write_fav_files(hs, "Super Nintendo", txt=True)
    monkeypatch.setattr("spindoctor.config.CONFIG_FILE", cfg_file)
    cfg = Config(hyperspin_dir=str(hs), rocketlauncher_dir=str(rl))
    ini_files, txt_files, xml_files = collect_native_fav_files(cfg)
    assert ini_files == []
    assert any("favorites.txt" in str(f) for f in txt_files)
    assert xml_files == []


def test_collect_native_fav_files_finds_xml_with_favorite_attr(tmp_path, monkeypatch):
    from spindoctor.favorites import collect_native_fav_files
    from spindoctor.config import Config
    hs, rl, cfg_file = _build_hs_layout(tmp_path)
    _write_fav_files(hs, "Super Nintendo", xml_fav=True)
    monkeypatch.setattr("spindoctor.config.CONFIG_FILE", cfg_file)
    cfg = Config(hyperspin_dir=str(hs), rocketlauncher_dir=str(rl))
    ini_files, txt_files, xml_files = collect_native_fav_files(cfg)
    assert ini_files == []
    assert txt_files == []
    assert any("Super Nintendo.xml" in str(f) for f in xml_files)


def test_collect_native_fav_files_skips_xml_without_favorite(tmp_path, monkeypatch):
    from spindoctor.favorites import collect_native_fav_files
    from spindoctor.config import Config
    hs, rl, cfg_file = _build_hs_layout(tmp_path)
    _write_fav_files(hs, "Super Nintendo", xml_fav=False)
    monkeypatch.setattr("spindoctor.config.CONFIG_FILE", cfg_file)
    cfg = Config(hyperspin_dir=str(hs), rocketlauncher_dir=str(rl))
    ini_files, txt_files, xml_files = collect_native_fav_files(cfg)
    assert xml_files == []


# ─── clear_native_favorites ───────────────────────────────────────────────────

def test_clear_native_favorites_dry_run_does_not_delete(tmp_path, monkeypatch):
    from spindoctor.favorites import clear_native_favorites
    from spindoctor.config import Config
    hs, rl, cfg_file = _build_hs_layout(tmp_path)
    _write_fav_files(hs, "Super Nintendo", ini=True, txt=True, xml_fav=True)
    monkeypatch.setattr("spindoctor.config.CONFIG_FILE", cfg_file)
    cfg = Config(hyperspin_dir=str(hs), rocketlauncher_dir=str(rl))
    summary = clear_native_favorites(cfg, dry_run=True)
    # Counts what would be removed
    assert summary.ini_cleared == 1
    assert summary.txt_cleared == 1
    assert summary.xml_cleared == 1
    assert summary.xml_games_cleared == 1
    # Files untouched
    assert (hs / "Databases" / "Super Nintendo" / "Super Nintendo_Favorites.ini").exists()
    assert (hs / "Databases" / "Super Nintendo" / "favorites.txt").exists()
    xml_content = (hs / "Databases" / "Super Nintendo" / "Super Nintendo.xml").read_text()
    assert 'favorite="1"' in xml_content


def test_clear_native_favorites_apply_deletes_flat_files(tmp_path, monkeypatch):
    from spindoctor.favorites import clear_native_favorites
    from spindoctor.config import Config
    hs, rl, cfg_file = _build_hs_layout(tmp_path)
    _write_fav_files(hs, "Super Nintendo", ini=True, txt=True)
    monkeypatch.setattr("spindoctor.config.CONFIG_FILE", cfg_file)
    cfg = Config(hyperspin_dir=str(hs), rocketlauncher_dir=str(rl))
    summary = clear_native_favorites(cfg, dry_run=False)
    assert summary.ini_cleared == 1
    assert summary.txt_cleared == 1
    assert not (hs / "Databases" / "Super Nintendo" / "Super Nintendo_Favorites.ini").exists()
    assert not (hs / "Databases" / "Super Nintendo" / "favorites.txt").exists()


def test_clear_native_favorites_apply_strips_xml_attribute(tmp_path, monkeypatch):
    from spindoctor.favorites import clear_native_favorites
    from spindoctor.config import Config
    hs, rl, cfg_file = _build_hs_layout(tmp_path)
    _write_fav_files(hs, "Super Nintendo", xml_fav=True)
    monkeypatch.setattr("spindoctor.config.CONFIG_FILE", cfg_file)
    cfg = Config(hyperspin_dir=str(hs), rocketlauncher_dir=str(rl))
    summary = clear_native_favorites(cfg, dry_run=False)
    assert summary.xml_cleared == 1
    assert summary.xml_games_cleared == 1
    xml_content = (hs / "Databases" / "Super Nintendo" / "Super Nintendo.xml").read_text()
    assert 'favorite="1"' not in xml_content
    # Other content preserved
    assert "Kirby" in xml_content


# ─── CLI: scrub --hs-favorites ────────────────────────────────────────────────

def test_scrub_hs_favorites_dry_run(tmp_path, monkeypatch):
    """--hs-favorites dry-run prints files without touching them."""
    hs, rl, cfg_file = _build_hs_layout(tmp_path)
    _write_fav_files(hs, "Super Nintendo", ini=True, xml_fav=True)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr("spindoctor.config.CONFIG_FILE", cfg_file)

    runner = CliRunner()
    result = runner.invoke(cli, ["scrub", "--hs-favorites"])
    assert result.exit_code == 0, result.output
    assert "DRY RUN" in result.output
    # Files not deleted
    assert (hs / "Databases" / "Super Nintendo" / "Super Nintendo_Favorites.ini").exists()
    xml_content = (hs / "Databases" / "Super Nintendo" / "Super Nintendo.xml").read_text()
    assert 'favorite="1"' in xml_content


def test_scrub_hs_favorites_apply(tmp_path, monkeypatch):
    """--hs-favorites --apply removes ini and strips XML."""
    hs, rl, cfg_file = _build_hs_layout(tmp_path)
    _write_fav_files(hs, "Super Nintendo", ini=True, xml_fav=True)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr("spindoctor.config.CONFIG_FILE", cfg_file)
    monkeypatch.setattr("spindoctor.favorites.FAVORITES_FILE", tmp_path / "fav.json")

    runner = CliRunner()
    result = runner.invoke(cli, ["scrub", "--hs-favorites", "--apply"])
    assert result.exit_code == 0, result.output
    assert not (hs / "Databases" / "Super Nintendo" / "Super Nintendo_Favorites.ini").exists()
    xml_content = (hs / "Databases" / "Super Nintendo" / "Super Nintendo.xml").read_text()
    assert 'favorite="1"' not in xml_content


def test_scrub_hs_favorites_backup_includes_files(tmp_path, monkeypatch):
    """--hs-favorites --backup-dir copies ini + XML before deleting."""
    hs, rl, cfg_file = _build_hs_layout(tmp_path)
    _write_fav_files(hs, "Super Nintendo", ini=True, xml_fav=True)
    backup_dir = tmp_path / "backups"
    backup_dir.mkdir()
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr("spindoctor.config.CONFIG_FILE", cfg_file)
    monkeypatch.setattr("spindoctor.favorites.FAVORITES_FILE", tmp_path / "fav.json")

    runner = CliRunner()
    result = runner.invoke(
        cli, ["scrub", "--hs-favorites", "--backup-dir", str(backup_dir), "--apply"]
    )
    assert result.exit_code == 0, result.output
    # A scrub-<timestamp> folder was created
    scrub_dirs = list(backup_dir.iterdir())
    assert len(scrub_dirs) == 1
    scrub_folder = scrub_dirs[0]
    manifest = json.loads((scrub_folder / "manifest.json").read_text())
    backed_names = [Path(e["backup"]).name for e in manifest["files"]]
    assert "Super Nintendo_Favorites.ini" in backed_names
    assert "Super Nintendo.xml" in backed_names


# ─── a scrub and its restore, on a cabinet with its three wheels ─────────────

@pytest.fixture
def cabinet(tmp_path, monkeypatch):
    """Favorites, Recently Played and Most Played built, with a theme of the
    user's own in each, and play statistics for one console."""
    from spindoctor import favorites as fav
    from spindoctor.one_launch import BEGIN, END

    hs, rl, cfg_file = _build_hs_layout(tmp_path)
    monkeypatch.setattr("spindoctor.config.CONFIG_FILE", cfg_file)
    store = cfg_file.parent / "favorites.json"
    store.write_text(json.dumps({"target_system": "Favorites", "entries": [{
        "system": "Super Nintendo", "rom_name": "Kirby", "display_name": "Kirby",
        "added": "2026-01-01T00:00:00"}]}), encoding="utf-8")
    monkeypatch.setattr(fav, "FAVORITES_FILE", store)
    monkeypatch.setattr(fav.load_store, "__defaults__", (store,))
    monkeypatch.setattr(fav.save_store, "__defaults__", (store, None))
    monkeypatch.setattr("spindoctor.statsclear.rocketlauncher_running", lambda: False)
    for wheel in ("Favorites", "Recently Played", "Most Played"):
        for path, text in (
            (hs / "Databases" / wheel / f"{wheel}.xml", f"<menu><game name='{wheel} game'/></menu>"),
            (hs / "Media" / wheel / "Themes" / "default.zip", f"{wheel} theme"),
            (rl / "Modules" / "PCLauncher" / wheel / "Kirby.ini", "[Kirby]\n"),
            (rl / "Settings" / wheel / "Games.ini",
             f"[Mine]\nSystem=\n\n{BEGIN}\n[Kirby]\nSystem=Super Nintendo\n{END}\n"),
        ):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
    _write_fav_files(hs, "Super Nintendo", ini=True, txt=True, xml_fav=True)
    _make_stat_file(rl, "newer", "Super Nintendo")
    return tmp_path


def _files(root: Path) -> dict:
    return {str(p.relative_to(root)): p.read_bytes() for p in sorted(root.rglob("*"))
            if p.is_file() and "backups" not in p.parts and not p.name.endswith(".bak")}


def _scrub(cabinet, *args):
    result = CliRunner().invoke(
        cli, ["scrub", *args, "--backup-dir", str(cabinet / "backups"), "--apply"])
    assert result.exit_code == 0, result.output
    return next((cabinet / "backups").glob("scrub-*"))


def test_restore_puts_back_everything_a_scrub_deleted(cabinet):
    before = _files(cabinet)
    folder = _scrub(cabinet, "--favorites", "--stats", "--hs-favorites")
    assert str(Path("hs/Media/Most Played/Themes/default.zip")) not in _files(cabinet)

    result = CliRunner().invoke(cli, ["scrub-restore", str(folder), "--apply"])
    assert result.exit_code == 0, result.output
    assert _files(cabinet) == before


def test_restore_copies_newer_statistics_before_it_replaces_them(cabinet):
    folder = _scrub(cabinet, "--stats")
    stats = cabinet / "rl" / "Data" / "Statistics" / "Super Nintendo.ini"
    stats.write_text("[Kirby]\nNumber_of_Times_Played=99\n", encoding="utf-8")
    newer = stats.read_bytes()

    preview = CliRunner().invoke(cli, ["scrub-restore", str(folder)])
    assert "1 file(s) changed since the backup" in " ".join(preview.output.split())
    assert stats.read_bytes() == newer and len(list((cabinet / "backups").iterdir())) == 1

    result = CliRunner().invoke(cli, ["scrub-restore", str(folder), "--apply"])
    assert result.exit_code == 0, result.output
    assert b"TimesPlayed=7" in stats.read_bytes()
    kept = next((cabinet / "backups").glob("before-restore-*"))
    result = CliRunner().invoke(cli, ["scrub-restore", str(kept), "--apply"])
    assert result.exit_code == 0, result.output
    assert stats.read_bytes() == newer


def test_restore_puts_back_the_favorite_marks_and_keeps_later_edits(cabinet):
    folder = _scrub(cabinet, "--hs-favorites")
    wheel = cabinet / "hs" / "Databases" / "Super Nintendo"
    edited = ('<menu><!-- mine --><game name="Kirby" index="a"><description>Kirby 2</description></game>'
              '<game name="F-Zero"/></menu>')
    (wheel / "Super Nintendo.xml").write_text(edited, encoding="utf-8")
    (wheel / "favorites.txt").write_bytes(b"F-Zero\r\n")

    result = CliRunner().invoke(cli, ["scrub-restore", str(folder), "--apply"])
    assert result.exit_code == 0, result.output
    assert (wheel / "Super Nintendo.xml").read_text(encoding="utf-8") == edited.replace(
        'name="Kirby"', 'name="Kirby" favorite="1"')
    assert (wheel / "favorites.txt").read_bytes() == b"F-Zero\r\nKirby\r\n"
    assert (wheel / "Super Nintendo_Favorites.ini").exists()


def test_restore_takes_the_newest_backup_in_the_folder_and_names_it(cabinet):
    backups = cabinet / "backups"
    for stamp, text in (("20260101_120000", "old"), ("20260102_120000", "new"), ("20260103_120000", None)):
        (backups / f"scrub-{stamp}").mkdir(parents=True)
        if text:
            (backups / f"scrub-{stamp}" / "a.txt").write_text(text, encoding="utf-8")
            (backups / f"scrub-{stamp}" / "manifest.json").write_text(json.dumps(
                {"files": [{"original": str(cabinet / "a.txt"), "backup": "a.txt"}]}), encoding="utf-8")

    result = CliRunner().invoke(cli, ["scrub-restore", str(backups), "--apply"])
    assert result.exit_code == 0, result.output
    assert "scrub-20260102_120000" in result.output.replace("\n", "")
    assert (cabinet / "a.txt").read_text(encoding="utf-8") == "new"


@pytest.mark.parametrize("busy", ["game", "launch test"])
def test_a_full_scrub_is_refused_while_a_game_or_launch_test_runs(cabinet, monkeypatch, busy):
    from spindoctor import _testrun

    if busy == "game":
        monkeypatch.setattr("spindoctor.statsclear.rocketlauncher_running", lambda: True)
    else:
        def refuse(what):
            raise _testrun.ActiveRunError(f"A launch test is running; can't {what}.")
        monkeypatch.setattr(_testrun, "refuse_during_test_run", refuse)
    before = _files(cabinet)
    result = CliRunner().invoke(cli, ["scrub", "--backup-dir", str(cabinet / "backups"), "--apply"])
    assert result.exit_code == 1 and "Not changed" in result.output
    assert _files(cabinet) == before and not (cabinet / "backups").exists()


@pytest.mark.parametrize("fails", ["at the start", "halfway"])
def test_nothing_is_scrubbed_when_the_backup_cant_be_made(cabinet, monkeypatch, fails):
    if fails == "at the start":
        (cabinet / "backups").write_text("a file, not a folder", encoding="utf-8")
    before = _files(cabinet)
    if fails == "halfway":
        real, copied = shutil.copy2, []

        def copy2(src, dst):
            if copied:
                raise OSError(28, "No space left on device")
            copied.append(dst)
            return real(src, dst)

        monkeypatch.setattr(shutil, "copy2", copy2)
    result = CliRunner().invoke(
        cli, ["scrub", "--backup-dir", str(cabinet / "backups" / "here"), "--apply"])
    assert result.exit_code == 1 and "Not changed" in result.output
    assert _files(cabinet) == before
    assert not list(cabinet.glob("backups/here/*"))     # no half-made backup


# ─── fav clear, recent clear, stats-report clear-wheel ───────────────────────

CLEARS = [(["fav", "clear"], "Favorites"), (["recent", "clear"], "Recently Played"),
          (["stats-report", "clear-wheel"], "Most Played")]


def _clear(args, standalone, capsys):
    """(exit code, output) of the command, or of the program the login refresh has for it."""
    if not standalone:
        result = CliRunner().invoke(cli, args, env={"COLUMNS": "400"})
        return result.exit_code, result.output
    from spindoctor import favorites, playtime, recent
    main = {"fav": favorites, "recent": recent, "stats-report": playtime}[args[0]].main
    code = main(args[1:])
    said = capsys.readouterr()
    return code, said.out + said.err


@pytest.mark.parametrize("standalone", [False, True])
@pytest.mark.parametrize("args, wheel", CLEARS)
def test_clearing_one_wheel_can_be_undone(cabinet, monkeypatch, capsys, args, wheel, standalone):
    monkeypatch.setattr("spindoctor.config.CONFIG_DIR", cabinet / ".spindoctor")
    backups = cabinet / ".spindoctor" / "backups"
    before = _files(cabinet)

    code, said = _clear(args, standalone, capsys)
    assert code == 0 and "Would back up" in said and str(backups) in said
    assert _files(cabinet) == before and not backups.exists()

    code, said = _clear([*args, "--apply"], standalone, capsys)
    assert code == 0, said
    assert str(Path("hs/Media") / wheel / "Themes" / "default.zip") not in _files(cabinet)
    folder = next(backups.iterdir())
    assert f'scrub-restore "{folder}"' in said
    result = CliRunner().invoke(cli, ["scrub-restore", str(folder), "--apply"])
    assert result.exit_code == 0, result.output
    assert _files(cabinet) == before


@pytest.mark.parametrize("standalone", [False, True])
@pytest.mark.parametrize("args, wheel", CLEARS)
def test_a_wheel_stays_when_its_backup_cant_be_made(cabinet, monkeypatch, capsys, args, wheel, standalone):
    monkeypatch.setattr("spindoctor.config.CONFIG_DIR", cabinet / ".spindoctor")
    (cabinet / ".spindoctor" / "backups").write_text("a file, not a folder", encoding="utf-8")
    before = _files(cabinet)
    code, said = _clear([*args, "--apply"], standalone, capsys)
    assert code == 1 and "Not changed" in said
    assert _files(cabinet) == before


def test_clearing_a_wheel_says_when_backups_are_off(cabinet, monkeypatch, capsys):
    from spindoctor.config import load_config, save_config

    config = load_config()
    config.backup_before_modify = False
    save_config(config)
    monkeypatch.setattr("spindoctor.config.CONFIG_DIR", cabinet / ".spindoctor")
    code, said = _clear(["recent", "clear", "--apply"], False, capsys)
    assert code == 0 and "can't be undone" in said
    assert not (cabinet / ".spindoctor" / "backups").exists()
