"""Plan / apply / undo round-trips for the drive migration command."""
from __future__ import annotations
from tests.helpers import write_bytes as _write_bytes
from tests.helpers import freeze_time as _freeze_time

from spindoctor import migrate

import json
import os
import shutil
from pathlib import Path

import pytest
from click.testing import CliRunner

import spindoctor.migrate as migrate_mod
from spindoctor.cli import cli
from spindoctor.config import Config, load_config, save_config
from spindoctor.migrate import (
    apply_migration, find_latest_manifest, list_manifests, normalize_components,
    plan_migration, undo_migration,
)


@pytest.fixture
def isolated_config(config_home, monkeypatch):
    monkeypatch.setattr(migrate_mod, "MIGRATIONS_DIR", config_home / "migrations")
    monkeypatch.setattr(migrate_mod, "CONFIG_DIR", config_home)


def _touch(p: Path, content: str = "x") -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(content, encoding="utf-8")


def _seed_library(tmp_path: Path) -> Config:
    roms = tmp_path / "old" / "ROMs"
    hyperspin = tmp_path / "old" / "HyperSpin"
    emulators = tmp_path / "old" / "Emulators"
    _touch(roms / "MAME" / "pacman.zip")
    _touch(roms / "SNES" / "Chrono Trigger.sfc")
    _touch(hyperspin / "Databases" / "MAME" / "MAME.xml", "<menu/>")
    _touch(hyperspin / "Media" / "MAME" / "Images" / "Wheel" / "pacman.png")
    _touch(emulators / "MAME" / "mame.exe")
    cfg = Config()
    cfg.roms_dir = str(roms)
    cfg.hyperspin_dir = str(hyperspin)
    cfg.emulators_dir = str(emulators)
    save_config(cfg)
    return cfg


# ─── normalize_components ─────────────────────────────────────────────────────


def test_normalize_aliases():
    assert normalize_components(["games", "media"]) == ["roms", "hyperspin"]
    assert normalize_components(["all"]) == [
        "roms", "hyperspin", "emulators", "rocketlauncher", "ledblinky",
    ]
    assert normalize_components(["roms", "ROMS", "games"]) == ["roms"]


def test_normalize_unknown():
    with pytest.raises(ValueError):
        normalize_components(["nonsense"])


# ─── plan_migration ───────────────────────────────────────────────────────────


def test_plan_skips_unconfigured_components(isolated_config, tmp_path):
    cfg = _seed_library(tmp_path)
    target = tmp_path / "new"
    plan = plan_migration(cfg, target, ["roms", "hyperspin", "ledblinky"])
    components = {m.component for m in plan.moves}
    assert components == {"roms", "hyperspin"}
    assert any("ledblinky" in s for s in plan.skipped)


def test_plan_migration_does_not_create_target_dir(isolated_config, tmp_path):
    """Planning is a preview — a dry-run must not touch disk.

    plan_migration previously called target_root.mkdir(), so `migrate`
    without `--apply` created the destination folder.
    """
    cfg = _seed_library(tmp_path)
    target = tmp_path / "new-target-does-not-exist"
    plan = plan_migration(cfg, target, ["roms", "hyperspin"])
    assert not plan.empty  # a real plan was produced
    assert not target.exists()  # but nothing was written to disk


def test_plan_full_components_marks_config_updates(isolated_config, tmp_path):
    cfg = _seed_library(tmp_path)
    target = tmp_path / "new"
    plan = plan_migration(cfg, target, ["roms", "hyperspin"])
    assert plan.config_updates["roms_dir"] == str(target / "Games")
    assert plan.config_updates["hyperspin_dir"] == str(target / "HyperSpin")


def test_plan_per_system_filter_does_not_update_config(isolated_config, tmp_path):
    cfg = _seed_library(tmp_path)
    target = tmp_path / "new"
    plan = plan_migration(cfg, target, ["roms"], systems_filter=["MAME"])
    # Single move for the MAME system only.
    assert len(plan.moves) == 1
    assert plan.moves[0].src.endswith("MAME")
    # roms_dir is left alone — user is splitting their library.
    assert "roms_dir" not in plan.config_updates


def test_plan_skips_when_target_exists_and_nonempty(isolated_config, tmp_path):
    cfg = _seed_library(tmp_path)
    target = tmp_path / "new"
    # Pre-populate target Games/ with a stray file.
    _touch(target / "Games" / "stray.txt")
    plan = plan_migration(cfg, target, ["roms"])
    assert plan.empty
    assert any("already exists" in s for s in plan.skipped)


def test_preserve_names_uses_original_basename(isolated_config, tmp_path):
    # Seed a library with non-standard folder names.
    roms = tmp_path / "old" / "MyGames"
    hs = tmp_path / "old" / "HS"
    _touch(roms / "MAME" / "pacman.zip")
    _touch(hs / "Databases" / "MAME" / "MAME.xml", "<menu/>")
    cfg = Config()
    cfg.roms_dir = str(roms)
    cfg.hyperspin_dir = str(hs)
    save_config(cfg)

    target = tmp_path / "new"
    plan = plan_migration(cfg, target, ["roms", "hyperspin"], preserve_names=True)
    dests = {m.component: m.dest for m in plan.moves}
    assert dests["roms"] == str(target / "MyGames")
    assert dests["hyperspin"] == str(target / "HS")
    # Config update map reflects the preserved names.
    assert plan.config_updates["roms_dir"] == str(target / "MyGames")
    assert plan.config_updates["hyperspin_dir"] == str(target / "HS")


def test_preserve_names_collision_is_skipped(isolated_config, tmp_path):
    # Two components pointing at folders with the same basename.
    roms = tmp_path / "drive_a" / "Cab"
    emu = tmp_path / "drive_b" / "Cab"
    _touch(roms / "MAME" / "pacman.zip")
    _touch(emu / "MAME" / "mame.exe")
    cfg = Config()
    cfg.roms_dir = str(roms)
    cfg.emulators_dir = str(emu)
    save_config(cfg)

    target = tmp_path / "new"
    plan = plan_migration(cfg, target, ["roms", "emulators"], preserve_names=True)
    # First wins; second is skipped with a clear message.
    components_moved = [m.component for m in plan.moves]
    assert components_moved == ["roms"]
    assert any("collide" in s for s in plan.skipped)


# ─── apply / undo round trips ─────────────────────────────────────────────────


def test_apply_moves_and_updates_config(isolated_config, tmp_path):
    cfg = _seed_library(tmp_path)
    target = tmp_path / "new"
    plan = plan_migration(cfg, target, ["roms", "hyperspin"])
    manifest = apply_migration(plan)

    # Files are at the new location.
    assert (target / "Games" / "MAME" / "pacman.zip").exists()
    assert (target / "HyperSpin" / "Databases" / "MAME" / "MAME.xml").exists()
    # Originals are gone.
    assert not (tmp_path / "old" / "ROMs").exists()
    assert not (tmp_path / "old" / "HyperSpin").exists()
    # Config now points at the target.
    refreshed = load_config()
    assert refreshed.roms_dir == str(target / "Games")
    assert refreshed.hyperspin_dir == str(target / "HyperSpin")
    # Manifest exists under the migrations dir.
    assert manifest.exists()
    assert manifest in list_manifests()


def test_undo_after_an_interrupted_move_restores_the_reverted_paths(
    isolated_config, tmp_path, monkeypatch,
):
    """ROMs and HyperSpin moved, then Emulators stopped halfway with files in both
    places. Undo leaves Emulators for the owner to sort out, but the settings must
    follow the two folders it did put back."""
    cfg = _seed_library(tmp_path)
    before = (cfg.roms_dir, cfg.hyperspin_dir, cfg.emulators_dir)
    target = tmp_path / "new"
    plan = plan_migration(cfg, target, ["roms", "hyperspin", "emulators"])
    real_move = migrate_mod.shutil.move

    def move(src, dest):
        if src == cfg.emulators_dir:
            _touch(Path(dest) / "MAME" / "half-copied.exe")
            raise OSError("drive unplugged")
        return real_move(src, dest)
    monkeypatch.setattr(migrate_mod.shutil, "move", move)
    with pytest.raises(OSError, match="drive unplugged"):
        apply_migration(plan)
    assert load_config().roms_dir == str(target / "Games")

    summary = undo_migration(find_latest_manifest())

    assert summary["moves_reverted"] == 2
    assert any("requires investigation" in e for e in summary["errors"])
    assert summary["config_restored"] is True
    after = load_config()
    assert (after.roms_dir, after.hyperspin_dir, after.emulators_dir) == before
    assert (Path(after.roms_dir) / "MAME" / "pacman.zip").is_file()


def test_undo_keeps_the_path_of_a_folder_it_could_not_put_back(isolated_config, tmp_path):
    """The old HyperSpin path is taken again, so that move can't be reversed:
    its setting must stay on the folder's current place."""
    cfg = _seed_library(tmp_path)
    cfg.backup_dir = str(Path(cfg.roms_dir) / "backups")
    save_config(cfg)
    target = tmp_path / "new"
    manifest = apply_migration(plan_migration(cfg, target, ["roms", "hyperspin"]))
    _touch(Path(cfg.hyperspin_dir) / "new-file.txt")
    moved = load_config()
    moved.backup_dir = str(Path(moved.roms_dir) / "backups")
    save_config(moved)

    summary = undo_migration(manifest)

    assert summary["errors"]
    after = load_config()
    assert (after.roms_dir, after.backup_dir) == (cfg.roms_dir, cfg.backup_dir)
    assert after.hyperspin_dir == str(target / "HyperSpin")


def test_apply_then_undo_round_trip(isolated_config, tmp_path):
    cfg = _seed_library(tmp_path)
    original_roms = cfg.roms_dir
    target = tmp_path / "new"

    plan = plan_migration(cfg, target, ["roms", "hyperspin"])
    manifest = apply_migration(plan)
    assert (target / "Games" / "MAME" / "pacman.zip").exists()

    summary = undo_migration(manifest)
    assert summary["moves_reverted"] == 2
    assert summary["config_restored"] is True
    assert not manifest.exists()

    # Files are back where they came from.
    assert (Path(original_roms) / "MAME" / "pacman.zip").exists()
    # Config restored to the pre-migration snapshot.
    after = load_config()
    assert after.roms_dir == original_roms


def test_keep_source_copies_without_deleting(isolated_config, tmp_path):
    cfg = _seed_library(tmp_path)
    target = tmp_path / "new"
    plan = plan_migration(cfg, target, ["roms"])
    manifest = apply_migration(plan, keep_source=True, verify=True)

    # Both source and destination exist.
    assert (Path(cfg.roms_dir) / "MAME" / "pacman.zip").exists()
    assert (target / "Games" / "MAME" / "pacman.zip").exists()
    # Config is NOT updated in keep-source mode.
    refreshed = load_config()
    assert refreshed.roms_dir == cfg.roms_dir

    # Undo removes the copy and leaves the source alone.
    summary = undo_migration(manifest)
    assert summary["destinations_removed"] >= 1
    assert (Path(cfg.roms_dir) / "MAME" / "pacman.zip").exists()
    assert not (target / "Games").exists()


def test_per_system_filter_apply(isolated_config, tmp_path):
    cfg = _seed_library(tmp_path)
    target = tmp_path / "new"
    plan = plan_migration(cfg, target, ["roms"], systems_filter=["MAME"])
    apply_migration(plan)

    # MAME moved, SNES untouched.
    assert (target / "Games" / "MAME" / "pacman.zip").exists()
    assert (Path(cfg.roms_dir) / "SNES" / "Chrono Trigger.sfc").exists()
    assert not (Path(cfg.roms_dir) / "MAME").exists()
    # roms_dir config unchanged (split-library mode).
    refreshed = load_config()
    assert refreshed.roms_dir == cfg.roms_dir


def test_find_latest_manifest_returns_newest(isolated_config, tmp_path):
    cfg = _seed_library(tmp_path)
    target = tmp_path / "new"
    plan = plan_migration(cfg, target, ["emulators"])
    manifest = apply_migration(plan)
    latest = find_latest_manifest()
    assert latest == manifest


def test_migration_verification_detects_missing_copy(isolated_config, tmp_path):
    source = tmp_path / "source"
    target = tmp_path / "target"
    _write_bytes(source / "missing.zip")
    target.mkdir()
    assert migrate._verify_tree(source, target)


def test_latest_manifest_uses_numeric_same_second_counter(isolated_config, tmp_path, monkeypatch):
    _freeze_time(monkeypatch, migrate)
    plan = migrate.MigrationPlan(str(tmp_path))
    manifests = [migrate.apply_migration(plan) for _ in range(12)]
    assert migrate.list_manifests() == manifests
    assert migrate.find_latest_manifest() == manifests[-1]


# ─── folders inside other folders ─────────────────────────────────────────────


def _seed_nested_library(tmp_path: Path) -> Config:
    """The layout of a cabinet whose HyperSpin folder holds everything but the ROMs."""
    arcade = tmp_path / "old" / "Arcade"
    roms = tmp_path / "old" / "Games"
    _touch(roms / "MAME" / "pacman.zip")
    _touch(arcade / "HyperSpin.exe")
    _touch(arcade / "Emulators" / "MAME" / "mame.exe")
    _touch(arcade / "RocketLauncher" / "RocketLauncher.exe")
    _touch(arcade / "LEDBlinky" / "LEDBlinky.exe")
    cfg = Config()
    cfg.roms_dir = str(roms)
    cfg.hyperspin_dir = str(arcade)
    cfg.emulators_dir = str(arcade / "Emulators")
    cfg.rocketlauncher_dir = str(arcade / "RocketLauncher")
    cfg.ledblinky_dir = str(arcade / "LEDBlinky")
    save_config(cfg)
    return cfg


_PATH_KEYS = ("roms_dir", "hyperspin_dir", "emulators_dir", "rocketlauncher_dir", "ledblinky_dir")


@pytest.mark.parametrize("include", [
    ["all"],
    ["ledblinky", "emulators", "rocketlauncher", "hyperspin", "roms"],
    ["roms", "hyperspin"],
])
def test_folders_inside_hyperspin_move_with_it(isolated_config, tmp_path, include):
    """Emulators, RocketLauncher and LEDBlinky inside HyperSpin used to be moved
    after it, from paths that had just gone, so the migration stopped halfway."""
    cfg = _seed_nested_library(tmp_path)
    target = tmp_path / "new"
    plan = plan_migration(cfg, target, normalize_components(include))

    assert {m.component for m in plan.moves} == {"roms", "hyperspin"}
    assert not plan.skipped
    apply_migration(plan)

    moved = load_config()
    assert moved.hyperspin_dir == str(target / "HyperSpin")
    assert Path(moved.emulators_dir) == target / "HyperSpin" / "Emulators"
    assert (Path(moved.emulators_dir) / "MAME" / "mame.exe").is_file()
    assert (Path(moved.rocketlauncher_dir) / "RocketLauncher.exe").is_file()
    assert (Path(moved.ledblinky_dir) / "LEDBlinky.exe").is_file()
    assert not Path(cfg.hyperspin_dir).exists()


def test_nested_migration_undo_round_trip(isolated_config, tmp_path):
    cfg = _seed_nested_library(tmp_path)
    before = {k: getattr(cfg, k) for k in _PATH_KEYS}
    manifest = apply_migration(plan_migration(cfg, tmp_path / "new", normalize_components(["all"])))

    summary = undo_migration(manifest)

    assert summary["errors"] == []
    assert {k: getattr(load_config(), k) for k in _PATH_KEYS} == before
    assert (Path(cfg.emulators_dir) / "MAME" / "mame.exe").is_file()


def test_nested_component_moves_alone_when_its_parent_stays(isolated_config, tmp_path):
    cfg = _seed_nested_library(tmp_path)
    plan = plan_migration(cfg, tmp_path / "new", ["emulators"])
    apply_migration(plan)

    assert load_config().emulators_dir == str(tmp_path / "new" / "Emulators")
    assert load_config().hyperspin_dir == cfg.hyperspin_dir


def test_nested_component_is_planned_when_its_parent_is_skipped(isolated_config, tmp_path):
    cfg = _seed_nested_library(tmp_path)
    target = tmp_path / "new"
    _touch(target / "HyperSpin" / "already-here.txt")
    plan = plan_migration(cfg, target, normalize_components(["all"]))

    assert any(s.startswith("hyperspin:") for s in plan.skipped)
    assert {m.component for m in plan.moves} == {"roms", "emulators", "rocketlauncher", "ledblinky"}


def test_two_components_sharing_a_folder_move_once(isolated_config, tmp_path):
    cfg = _seed_nested_library(tmp_path)
    cfg.rocketlauncher_dir = cfg.hyperspin_dir
    save_config(cfg)
    plan = plan_migration(cfg, tmp_path / "new", ["hyperspin", "rocketlauncher"])
    apply_migration(plan)

    assert [m.component for m in plan.moves] == ["hyperspin"]
    assert load_config().rocketlauncher_dir == load_config().hyperspin_dir


def test_chosen_systems_leave_before_the_folder_around_the_roms(isolated_config, tmp_path):
    cfg = _seed_nested_library(tmp_path)
    roms = Path(cfg.hyperspin_dir) / "Games"
    _touch(roms / "MAME" / "pacman.zip")
    _touch(roms / "SNES" / "Chrono Trigger.sfc")
    cfg.roms_dir = str(roms)
    save_config(cfg)
    target = tmp_path / "new"
    apply_migration(plan_migration(cfg, target, ["hyperspin", "roms"], systems_filter=["MAME"]))

    assert (target / "Games" / "MAME" / "pacman.zip").is_file()
    assert Path(load_config().roms_dir) == target / "HyperSpin" / "Games"
    assert (Path(load_config().roms_dir) / "SNES" / "Chrono Trigger.sfc").is_file()


def test_interrupted_migration_repoints_folders_that_moved_with_hyperspin(
    isolated_config, tmp_path, monkeypatch,
):
    """HyperSpin moved, then the ROMs move failed: the settings must follow HyperSpin
    and everything inside it, and leave roms_dir where the ROMs still are."""
    cfg = _seed_nested_library(tmp_path)
    plan = plan_migration(cfg, tmp_path / "new", ["hyperspin", "roms"])
    real_move = migrate_mod.shutil.move

    def move(src, dest):
        if src == cfg.roms_dir:
            raise OSError("disk full")
        return real_move(src, dest)
    monkeypatch.setattr(migrate_mod.shutil, "move", move)

    with pytest.raises(OSError, match="disk full"):
        apply_migration(plan)

    after = load_config()
    assert Path(after.emulators_dir) == tmp_path / "new" / "HyperSpin" / "Emulators"
    assert after.roms_dir == cfg.roms_dir


def test_settings_that_point_into_a_moved_folder_follow_it(isolated_config, tmp_path):
    """The MAME program and the intro videos kept their old, now missing, paths."""
    cfg = _seed_nested_library(tmp_path)
    hyperspin = Path(cfg.hyperspin_dir)
    cfg.mame_executable = str(hyperspin / "Emulators" / "MAME" / "mame64.exe")
    cfg.intro_video_target = str(hyperspin / "Media" / "Frontend" / "Video" / "Intro.mp4")
    cfg.backup_dir = str(tmp_path / "elsewhere" / "backups")
    cfg.ffmpeg_path = "ffmpeg"
    save_config(cfg)
    before = load_config()
    target = tmp_path / "new"

    manifest = apply_migration(plan_migration(cfg, target, ["hyperspin"]))

    moved = load_config()
    new_hyperspin = Path(moved.hyperspin_dir)
    assert Path(moved.mame_executable) == new_hyperspin / "Emulators" / "MAME" / "mame64.exe"
    assert Path(moved.intro_video_target) == new_hyperspin / "Media" / "Frontend" / "Video" / "Intro.mp4"
    assert (moved.backup_dir, moved.ffmpeg_path) == (before.backup_dir, "ffmpeg")

    undo_migration(manifest)
    assert load_config() == before


@pytest.mark.parametrize("include", [["all"], ["roms", "hyperspin"], ["hyperspin"]])
def test_target_inside_the_cabinet_root_is_refused(isolated_config, tmp_path, include):
    """With HyperSpin at the cabinet root, a target inside it used to skip only
    HyperSpin and move everything else into a subfolder of the same cabinet."""
    cfg = _seed_nested_library(tmp_path)
    target = Path(cfg.hyperspin_dir) / "Staging"
    plan = plan_migration(cfg, target, normalize_components(include))

    assert plan.empty
    assert plan.refused and plan.refused[0].startswith("hyperspin:")
    assert not target.exists()


def test_target_inside_the_roms_folder_is_refused(isolated_config, tmp_path):
    cfg = _seed_library(tmp_path)
    plan = plan_migration(cfg, Path(cfg.roms_dir) / "new", normalize_components(["all"]))

    assert plan.empty
    assert [r.split(":")[0] for r in plan.refused] == ["roms"]


def test_target_beside_the_component_folders_is_not_refused(isolated_config, tmp_path):
    cfg = _seed_library(tmp_path)
    plan = plan_migration(cfg, tmp_path / "old" / "Staging", normalize_components(["all"]))

    assert not plan.refused
    assert {m.component for m in plan.moves} == {"roms", "hyperspin", "emulators"}


def test_cli_refuses_a_target_inside_the_cabinet(isolated_config, tmp_path):
    from click.testing import CliRunner

    from spindoctor.cli import cli

    cfg = _seed_nested_library(tmp_path)
    target = Path(cfg.hyperspin_dir) / "Staging"
    result = CliRunner().invoke(cli, ["migrate", "--target", str(target), "--apply"])

    assert result.exit_code == 1
    assert "Refused" in result.output
    assert load_config().rocketlauncher_dir == cfg.rocketlauncher_dir
    assert (Path(cfg.rocketlauncher_dir) / "RocketLauncher.exe").is_file()
    assert not target.exists()


def _copied_library(tmp_path):
    """A ROM folder copied with --keep-source: (original, copy, manifest)."""
    cfg = _seed_library(tmp_path)
    target = tmp_path / "new"
    manifest = apply_migration(plan_migration(cfg, target, ["roms"]), keep_source=True)
    return Path(cfg.roms_dir), target / "Games", manifest


def _originals_deleted(roms, copy):
    shutil.rmtree(roms)


def _original_game_deleted(roms, copy):
    (roms / "MAME" / "pacman.zip").unlink()


def _game_added_to_the_copy(roms, copy):
    _touch(copy / "MAME" / "galaga.zip")


def _copied_game_replaced(roms, copy):
    _touch(copy / "MAME" / "pacman.zip", "y")  # same size
    os.utime(copy / "MAME" / "pacman.zip", (1, 1))


@pytest.mark.parametrize("change", [
    _originals_deleted, _original_game_deleted, _game_added_to_the_copy, _copied_game_replaced,
])
def test_undo_keeps_a_copy_the_original_no_longer_covers(isolated_config, tmp_path, change):
    roms, copy, manifest = _copied_library(tmp_path)
    change(roms, copy)
    held = {p: p.read_bytes() for p in copy.rglob("*") if p.is_file()}

    result = CliRunner().invoke(cli, ["migrate", "--undo", str(manifest)])

    assert result.exit_code == 1, result.output
    assert {p: p.read_bytes() for p in copy.rglob("*") if p.is_file()} == held
    assert manifest.is_file()  # so it can be undone once that is sorted out


def test_undo_deletes_a_copy_with_only_new_dates_or_folder_view_files(isolated_config, tmp_path):
    roms, copy, manifest = _copied_library(tmp_path)
    os.utime(copy / "MAME" / "pacman.zip", (1, 1))
    _touch(copy / "MAME" / "Thumbs.db")

    assert undo_migration(manifest)["errors"] == []
    assert not copy.exists() and (roms / "MAME" / "pacman.zip").is_file()


def test_undo_clears_a_copy_that_was_cut_off(isolated_config, tmp_path):
    """Killed mid-copy, its last file is short, which is no reason to keep it."""
    roms, copy, manifest = _copied_library(tmp_path)
    data = json.loads(manifest.read_text(encoding="utf-8"))
    data["pending"] = [str(copy)]
    manifest.write_text(json.dumps(data), encoding="utf-8")
    (copy / "MAME" / "pacman.zip").write_bytes(b"")

    assert undo_migration(manifest)["errors"] == []
    assert not copy.exists()
