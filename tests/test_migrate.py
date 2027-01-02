"""Plan / apply / undo round-trips for the drive migration command."""
from __future__ import annotations
from tests.helpers import write_bytes as _write_bytes
from tests.helpers import freeze_time as _freeze_time

from spindoctor import fix_paths, migrate

import errno
import json
import os
import shlex
import shutil
from contextlib import suppress
from pathlib import Path

import pytest
from click.testing import CliRunner

import spindoctor.migrate as migrate_mod
from spindoctor.cli import cli
from spindoctor.config import Config, load_config, save_config
from tests.harness.cabinet import build_cabinet, write_config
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


def test_choosing_every_system_moves_the_whole_folder(isolated_config, tmp_path):
    """Each system was moved on its own, and the settings kept naming the emptied folder."""
    cfg = _seed_library(tmp_path)
    target = tmp_path / "new"
    plan = plan_migration(cfg, target, ["roms"], systems_filter=["mame", "SNES"])
    apply_migration(plan)

    assert load_config().roms_dir == str(target / "Games")
    assert (target / "Games" / "SNES" / "Chrono Trigger.sfc").is_file()


@pytest.mark.parametrize("apply", [[], ["--apply"]])
def test_moving_only_some_systems_is_refused(isolated_config, tmp_path, apply):
    """SpinDoctor looks in one games folder, so the moved systems disappeared from it."""
    _seed_library(tmp_path)
    before = _held(tmp_path)
    result = _migrate("--target", str(tmp_path / "new"), "--systems", "MAME", *apply)

    assert result.exit_code == 1, result.output
    assert "one games folder" in result.output
    assert _held(tmp_path) == before


@pytest.mark.parametrize("apply", [[], ["--apply"]])
def test_a_target_folder_with_files_stops_the_whole_run(isolated_config, tmp_path, apply):
    """Only that folder was skipped: the rest moved, and the run said it was complete."""
    cfg = _seed_library(tmp_path)
    taken = tmp_path / "new" / "HyperSpin"
    _touch(taken / "stray.txt")
    assert plan_migration(cfg, tmp_path / "new", ["roms", "hyperspin"]).empty
    before = _held(tmp_path)
    result = _migrate("--target", str(tmp_path / "new"), *apply)

    assert result.exit_code == 1, result.output
    assert str(taken) in result.output
    assert _held(tmp_path) == before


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


def _on_another_drive(monkeypatch):
    """Make the target another drive, where a folder can't just be renamed."""
    def rename(src, dest):
        raise OSError(errno.EXDEV, "Invalid cross-device link", src)
    monkeypatch.setattr(os, "rename", rename)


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
    real_rename = os.rename

    def rename(src, dest):
        if src == cfg.emulators_dir:
            _touch(Path(dest) / "MAME" / "half-copied.exe")
            raise KeyboardInterrupt
        return real_rename(src, dest)
    monkeypatch.setattr(os, "rename", rename)
    with pytest.raises(KeyboardInterrupt):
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
    cfg.roms_dir += os.sep
    save_config(cfg)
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


def test_chosen_systems_can_be_copied(isolated_config, tmp_path):
    cfg = _seed_library(tmp_path)
    before = _held(tmp_path / "old")
    plan = plan_migration(cfg, tmp_path / "new", ["roms"], systems_filter=["MAME"], keep_source=True)
    manifest = apply_migration(plan, keep_source=True)
    assert f"copied the games of MAME to {tmp_path / 'new'}" in migrate.describe_manifest(manifest)

    assert list(_held(tmp_path / "new")) == [tmp_path / "new" / "Games" / "MAME" / "pacman.zip"]
    assert _held(tmp_path / "old") == before
    assert load_config() == cfg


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


def test_two_components_sharing_a_folder_move_once(isolated_config, tmp_path):
    cfg = _seed_nested_library(tmp_path)
    cfg.rocketlauncher_dir = cfg.hyperspin_dir
    save_config(cfg)
    plan = plan_migration(cfg, tmp_path / "new", ["hyperspin", "rocketlauncher"])
    apply_migration(plan)

    assert [m.component for m in plan.moves] == ["hyperspin"]
    assert load_config().rocketlauncher_dir == load_config().hyperspin_dir


def test_interrupted_migration_repoints_folders_that_moved_with_hyperspin(
    isolated_config, tmp_path, monkeypatch,
):
    """HyperSpin moved, then the ROMs move failed: the settings must follow HyperSpin
    and everything inside it, and leave roms_dir where the ROMs still are."""
    cfg = _seed_nested_library(tmp_path)
    roms, hyperspin = Path(cfg.roms_dir), Path(cfg.hyperspin_dir)
    cfg.system_overrides = {"Both": {"rom_path": f"{roms / 'MAME'}|{hyperspin / 'Emulators' / 'MAME'}"}}
    save_config(cfg)
    plan = plan_migration(cfg, tmp_path / "new", ["hyperspin", "roms"])
    _on_another_drive(monkeypatch)
    real_copy = migrate_mod.copy_tree

    def copy(src, dest, **kwargs):
        if src == Path(cfg.roms_dir):
            raise OSError("disk full")
        return real_copy(src, dest, **kwargs)
    monkeypatch.setattr(migrate_mod, "copy_tree", copy)

    with pytest.raises(OSError, match="disk full"):
        apply_migration(plan)

    after = load_config()
    assert Path(after.emulators_dir) == tmp_path / "new" / "HyperSpin" / "Emulators"
    assert after.roms_dir == cfg.roms_dir
    assert after.system_overrides == {"Both": {"rom_path": f"{roms / 'MAME'}|{Path(after.emulators_dir) / 'MAME'}"}}


@pytest.mark.parametrize("another_drive", [False, True])
def test_a_linked_folder_inside_a_moved_one_goes_along(isolated_config, tmp_path, monkeypatch, another_drive):
    """It was taken for a folder outside, so the run looked for it at a place that had just gone."""
    cfg = _seed_nested_library(tmp_path)
    hyperspin, emulators = Path(cfg.hyperspin_dir), Path(cfg.emulators_dir)
    roms = hyperspin / "Games"
    other, shortcut = tmp_path / "other drive", tmp_path / "shortcut"
    for real in (other / "Games", other / "Emulators", hyperspin / "PC"):
        _touch(real / "file.bin")
    shutil.rmtree(emulators)
    try:
        for link, real in ((roms, other / "Games"), (emulators, other / "Emulators"), (shortcut, hyperspin)):
            os.symlink(str(real), str(link), target_is_directory=True)
    except OSError:
        pytest.skip("directory symlinks unavailable")
    cfg.roms_dir = str(roms)
    cfg.mame_executable = str(emulators / "file.bin")
    cfg.system_overrides = {"PS2": {"rom_path": str(roms / "PS2")}, "PC": {"rom_path": str(shortcut / "PC")}}
    save_config(cfg)
    if another_drive:
        _on_another_drive(monkeypatch)

    result = _migrate("--target", str(tmp_path / "new"), "--apply")

    assert result.exit_code == 0, result.output
    moved, arcade = load_config(), tmp_path / "new" / "HyperSpin"
    assert (Path(moved.roms_dir), Path(moved.emulators_dir)) == (arcade / "Games", arcade / "Emulators")
    assert Path(moved.mame_executable) == arcade / "Emulators" / "file.bin"
    assert Path(moved.mame_executable).is_file()
    assert moved.system_overrides == {
        "PS2": {"rom_path": str(arcade / "Games" / "PS2")}, "PC": {"rom_path": str(arcade / "PC")}}
    assert _migrate("--undo", "latest").exit_code == 0
    assert load_config() == cfg


def test_a_move_names_the_links_it_left_dead(isolated_config, tmp_path):
    cfg = _seed_library(tmp_path)
    roms = Path(cfg.roms_dir)
    try:
        os.symlink(str(roms / "MAME"), str(roms / "Arcade"), target_is_directory=True)
        os.symlink("MAME", str(roms / "Same folder"), target_is_directory=True)
        os.symlink(str(tmp_path), str(roms / "Elsewhere"), target_is_directory=True)
    except OSError:
        pytest.skip("directory symlinks unavailable")

    output = _migrate("--target", str(tmp_path / "new"), "--include", "roms", "--apply").output

    games = tmp_path / "new" / "Games"
    assert "These links still lead to the old folder" in output
    assert f"{games / 'Arcade'} → {games / 'MAME'}" in output
    assert "Same folder" not in output and "Elsewhere" not in output


def test_a_copy_says_how_to_switch_to_it(isolated_config, tmp_path):
    """The one command it gives switches SpinDoctor and the copied settings files, and undo takes that back first."""
    cab = _cabinet_with_old_paths(tmp_path)
    before = _ini_files(tmp_path / "old")
    config = load_config()
    args = ("--target", str(tmp_path / "new"), "--apply")
    output = _migrate(*args, "--keep-source").output
    assert _ini_files(tmp_path / "old") == before and load_config() == config
    line = next(line.strip() for line in output.splitlines() if "spindoctor fix-paths" in line)

    assert CliRunner().invoke(cli, shlex.split(line)[1:]).exit_code == 0

    assert load_config().roms_dir == str(tmp_path / "new" / "Games")
    assert _ini_files(tmp_path / "old") == before
    copied = _ini_files(tmp_path / "new")
    assert not [path for path, raw in copied.items() if str(cab.roms).encode() in raw]
    assert str(tmp_path / "new" / "Emulators").encode() in copied[
        Path("RocketLauncher", "Settings", "Global Emulators.ini")]
    kept = _migrate("--undo", "latest")
    fixed = next((tmp_path / "spindoctor_home" / "migrations").glob("fix-paths-*.json"))
    assert kept.exit_code == 1 and f"fix-paths --undo {fixed.name}" in kept.output
    assert _migrate("--undo", fixed.name).exit_code == 0
    assert _migrate("--undo", "latest").exit_code == 0
    assert load_config() == config and not (tmp_path / "new" / "Games").exists()


def test_moved_folders_that_the_settings_dont_follow_say_how_to_set_them(isolated_config, tmp_path):
    _seed_library(tmp_path)
    args = ("--target", str(tmp_path / "new"), "--include", "roms,hyperspin", "--apply")
    output = _migrate(*args, "--no-update-config").output
    for key, name in (("roms_dir", "Games"), ("hyperspin_dir", "HyperSpin")):
        assert f'spindoctor config set {key} "{tmp_path / "new" / name}"' in output
    _migrate("--undo", "latest")
    assert "config set" not in _migrate(*args).output


def test_verify_on_a_move_says_it_does_nothing_and_verbose_shows_its_tag(isolated_config, tmp_path):
    cfg = _seed_library(tmp_path)
    args = ("--target", str(tmp_path / "new"), "--include", "roms", "--verify", "--verbose", "--apply")
    copied = _migrate(*args, "--keep-source").output
    assert "--verify only checks copies" not in copied
    assert f"[verbose] copying {cfg.roms_dir}" in copied
    _migrate("--undo", "latest")
    assert "--verify only checks copies" in _migrate(*args).output


def test_systems_takes_a_name_with_a_comma(isolated_config, tmp_path):
    cfg = _seed_library(tmp_path)
    _touch(Path(cfg.roms_dir) / "Dot, Dash" / "game.zip")
    _touch(Path(cfg.roms_dir) / "NES" / "game.zip")
    result = _migrate("--target", str(tmp_path / "new"), "--include", "roms", "--keep-source", "--apply",
                      "--systems", "Dot, Dash", "--systems", "MAME,SNES")
    assert result.exit_code == 0, result.output
    assert {p.name for p in (tmp_path / "new" / "Games").iterdir()} == {"Dot, Dash", "MAME", "SNES"}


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


def _held(*folders):
    return {p: p.read_bytes() for folder in folders for p in folder.rglob("*") if p.is_file()}


def _in_use(monkeypatch, name):
    """A program has the file open, so it can be read but not deleted."""
    real_unlink = os.unlink

    def unlink(path, *args, **kwargs):
        if Path(path).name == name:
            raise PermissionError(errno.EACCES, "in use", str(path))
        return real_unlink(path, *args, **kwargs)
    monkeypatch.setattr(os, "unlink", unlink)


def _migrate(*args):
    return CliRunner().invoke(cli, ["migrate", *args], env={"COLUMNS": "500"})


def test_a_file_in_use_doesnt_stop_a_move_to_another_drive(isolated_config, tmp_path, monkeypatch):
    cfg = _seed_library(tmp_path)
    old, target = tmp_path / "old", tmp_path / "new"
    before = _held(old)
    _on_another_drive(monkeypatch)

    with monkeypatch.context() as patch:
        _in_use(patch, "pacman.zip")
        result = _migrate("--target", str(target), "--include", "roms,emulators", "--apply")
    assert result.exit_code == 0, result.output
    in_use = Path(cfg.roms_dir) / "MAME" / "pacman.zip"
    assert f"1 file(s) in {cfg.roms_dir}, such as {in_use}, couldn't be deleted" in result.output
    assert _held(Path(cfg.roms_dir)) == {in_use: b"x"}
    assert (target / "Games" / "MAME" / "pacman.zip").is_file()
    assert (target / "Emulators" / "MAME" / "mame.exe").is_file()
    assert load_config().roms_dir == str(target / "Games")

    result = _migrate("--undo", "latest")
    assert result.exit_code == 0, result.output
    assert _held(old) == before
    assert _held(target) == {}
    assert load_config() == cfg
    assert list_manifests() == []


def test_undo_leaves_behind_only_what_it_cant_delete(isolated_config, tmp_path, monkeypatch):
    cfg = _seed_library(tmp_path)
    before = _held(tmp_path / "old")
    _on_another_drive(monkeypatch)
    apply_migration(plan_migration(cfg, tmp_path / "new", ["roms"]))
    _in_use(monkeypatch, "pacman.zip")

    result = _migrate("--undo", "latest")
    assert result.exit_code == 0, result.output
    in_use = tmp_path / "new" / "Games" / "MAME" / "pacman.zip"
    assert str(in_use) in result.output
    assert _held(tmp_path / "old") == before
    assert _held(tmp_path / "new") == {in_use: b"x"}
    assert load_config() == cfg


def test_a_failed_copy_to_another_drive_leaves_the_library_where_it_was(
    isolated_config, tmp_path, monkeypatch,
):
    cfg = _seed_library(tmp_path)
    before = _held(tmp_path / "old")
    _on_another_drive(monkeypatch)
    real_copy = shutil.copy2

    def copy(src, dest, **kwargs):
        if Path(src).name == "pacman.zip":
            Path(dest).write_bytes(b"")
            raise OSError(errno.ENOSPC, "No space left on device", str(src))
        return real_copy(src, dest, **kwargs)
    monkeypatch.setattr(shutil, "copy2", copy)

    result = _migrate("--target", str(tmp_path / "new"), "--include", "roms", "--apply")
    assert result.exit_code == 1
    assert "pacman.zip" in result.output
    assert _held(tmp_path / "old") == before
    assert not (tmp_path / "new" / "Games").exists()
    assert load_config() == cfg
    assert "Nothing was moved" in result.output
    assert list_manifests() == []


@pytest.mark.parametrize("stopped", ["copying", "deleting"])
def test_undo_finishes_a_move_an_older_version_left_halfway(isolated_config, tmp_path, stopped):
    """Its record says the move never ended, and both folders hold files."""
    cfg = _seed_library(tmp_path)
    roms, moved = Path(cfg.roms_dir), tmp_path / "new" / "Games"
    before = _held(roms)
    manifest = apply_migration(plan_migration(cfg, tmp_path / "new", ["roms"]), update_config=False)
    data = json.loads(manifest.read_text(encoding="utf-8"))
    data["pending"] = [str(moved)]
    manifest.write_text(json.dumps(data), encoding="utf-8")
    if stopped == "copying":
        shutil.copytree(moved, roms)
        (moved / "MAME" / "pacman.zip").write_bytes(b"")
        (moved / "SNES" / "Chrono Trigger.sfc").unlink()
    else:
        _touch(roms / "MAME" / "pacman.zip")

    assert undo_migration(manifest)["errors"] == []
    assert _held(roms) == before
    assert not moved.exists() and not manifest.exists()


def test_undo_keeps_settings_changed_since_the_migration(isolated_config, tmp_path):
    cfg = _seed_library(tmp_path)
    apply_migration(plan_migration(cfg, tmp_path / "new", ["roms", "emulators"]))
    now = load_config()
    now.match_threshold = 0.5
    now.add_ignore("pacman", "MAME")
    now.mame_executable = str(tmp_path / "new" / "Emulators" / "MAME" / "mame.exe")
    now.hyperspin_dir = str(tmp_path / "elsewhere")
    save_config(now)

    assert _migrate("--undo", "latest").exit_code == 0

    after = load_config()
    assert (after.roms_dir, after.emulators_dir) == (cfg.roms_dir, cfg.emulators_dir)
    assert Path(after.mame_executable) == Path(cfg.emulators_dir) / "MAME" / "mame.exe"
    assert after.hyperspin_dir == str(tmp_path / "elsewhere")
    assert after.match_threshold == 0.5
    assert after.is_ignored("pacman", "MAME")


def test_undo_restores_paths_migrated_to_a_relative_target(isolated_config, tmp_path, monkeypatch):
    cfg = _seed_library(tmp_path)
    monkeypatch.chdir(tmp_path)
    undo_migration(apply_migration(plan_migration(cfg, Path("new"), ["roms"])))
    assert load_config() == cfg


@pytest.mark.parametrize("undo", [False, True])
def test_migration_stops_before_moving_when_config_json_cant_be_read(isolated_config, tmp_path, undo):
    """The new paths couldn't be saved in it."""
    from spindoctor import config

    cfg = _seed_library(tmp_path)
    plan = plan_migration(cfg, tmp_path / "new", ["roms"])
    manifest = apply_migration(plan) if undo else None
    config.CONFIG_FILE.write_text("{oops", encoding="utf-8")
    before = _held(tmp_path / "old", tmp_path / "new")
    with pytest.raises(config.ConfigUnreadableError):
        undo_migration(manifest) if undo else apply_migration(plan)
    assert _held(tmp_path / "old", tmp_path / "new") == before


# ─── undo that can't be finished ──────────────────────────────────────────────


def test_undo_stops_when_the_drive_isnt_there(isolated_config, tmp_path):
    """With anything left at the old place, undo took that for the library: it pointed
    the settings there and deleted its record."""
    cfg = _seed_library(tmp_path)
    target = tmp_path / "new"
    apply_migration(plan_migration(cfg, target, ["roms", "emulators"]))
    _touch(Path(cfg.roms_dir) / "MAME" / "notes.txt", "left behind")
    target.rename(tmp_path / "unplugged")
    before = _held(tmp_path)

    result = _migrate("--undo", "latest")

    assert result.exit_code == 1, result.output
    assert str(target) in result.output and "Nothing was undone" in result.output
    assert _held(tmp_path) == before  # the settings and the record too


@pytest.mark.parametrize("emptied", [False, True])
def test_undo_goes_on_past_a_folder_that_is_gone(isolated_config, tmp_path, emptied):
    """One folder deleted since kept all the others on the new drive for good."""
    cfg = _seed_library(tmp_path)
    games = tmp_path / "new" / "Games"
    manifest = apply_migration(plan_migration(cfg, tmp_path / "new", ["roms", "emulators"]))
    _touch(Path(cfg.roms_dir) / "MAME" / "notes.txt", "left behind")
    shutil.rmtree(games)
    if emptied:
        games.mkdir()

    result = _migrate("--undo", "latest")

    assert result.exit_code == 1, result.output
    assert f"{games} can't be found" in result.output and str(manifest) in result.output
    assert (Path(cfg.emulators_dir) / "MAME" / "mame.exe").is_file()
    assert (load_config().emulators_dir, load_config().roms_dir) == (cfg.emulators_dir, str(games))
    assert [m["dest"] for m in json.loads(manifest.read_text(encoding="utf-8"))["moves"]] == [str(games)]


def test_undo_puts_back_a_folder_it_cant_look_into(isolated_config, tmp_path):
    """It ended in a traceback, every time."""
    cfg = _seed_library(tmp_path)
    manifest = apply_migration(plan_migration(cfg, tmp_path / "new", ["emulators"]))
    (tmp_path / "new" / "Emulators" / "MAME").chmod(0)
    try:
        assert undo_migration(manifest)["errors"] == []
    finally:
        for folder in tmp_path.glob("*/Emulators/MAME"):
            folder.chmod(0o755)
    assert load_config() == cfg


def test_undo_of_a_copy_stops_when_its_drive_is_missing(isolated_config, tmp_path, monkeypatch):
    _roms, copy, manifest = _copied_library(tmp_path)
    copy.parent.rename(tmp_path / "unplugged")
    monkeypatch.setattr(migrate_mod, "_on_a_missing_drive", lambda path: True)

    assert str(copy) in undo_migration(manifest)["errors"][0]
    assert manifest.is_file()


def _settings_locked(*args):
    raise OSError("config.json is in use")


def _killed(*args):
    raise SystemExit


def _killed_while_deleting(place, now_at):
    for path in _held(place):
        path.unlink()
    raise SystemExit


@pytest.mark.parametrize("step,stopped", [
    ("_restore_reverted_paths", _settings_locked), ("_restore_reverted_paths", _killed),
    ("_delete_moved", _killed_while_deleting),
])
def test_undo_cut_off_after_a_folder_went_back_can_be_finished(
    isolated_config, tmp_path, monkeypatch, step, stopped,
):
    cfg = _seed_library(tmp_path)
    before = _held(tmp_path / "old")
    _on_another_drive(monkeypatch)
    manifest = apply_migration(plan_migration(cfg, tmp_path / "new", ["roms", "emulators"]))
    moved = _held(tmp_path / "new")
    with monkeypatch.context() as patch:
        patch.setattr(migrate_mod, step, stopped)
        try:
            assert undo_migration(manifest)["errors"]
        except SystemExit:
            pass
    if step == "_restore_reverted_paths":
        assert _held(tmp_path / "new") == moved  # which the settings still name
    for folder in (cfg.roms_dir, cfg.emulators_dir):
        _touch(Path(folder) / "MAME" / "added since.txt")

    assert undo_migration(manifest)["errors"] == []
    assert load_config() == cfg
    assert before.items() <= _held(tmp_path / "old").items()
    assert not _held(tmp_path / "new") and not manifest.exists()


def test_undo_cut_off_in_the_middle_of_a_file_can_be_finished(isolated_config, tmp_path, monkeypatch):
    """The half file counted as one of the user's, to be sorted out by hand."""
    cfg = _seed_library(tmp_path)
    rom = Path(cfg.roms_dir) / "MAME" / "pacman.zip"
    _touch(rom, "all of the game")
    before = _held(tmp_path / "old")
    manifest = apply_migration(plan_migration(cfg, tmp_path / "new", ["roms"]))
    record = []

    def killed(_src, _dest):
        record.append(manifest.read_bytes())
        raise OSError("killed")
    with monkeypatch.context() as patch:
        patch.setattr(migrate_mod, "_put_in_place", killed)
        undo_migration(manifest)
    manifest.write_bytes(record[0])     # as it was at that moment
    _touch(rom, "all of")

    assert undo_migration(manifest)["errors"] == []
    assert _held(tmp_path / "old") == before
    assert load_config() == cfg


def test_undo_never_takes_a_file_of_yours_for_half_a_file(isolated_config, tmp_path):
    """Made at the old place since the move, it was deleted when it was the start of the moved one."""
    cfg = _seed_library(tmp_path)
    notes = Path(cfg.roms_dir) / "MAME" / "favorites.txt"
    _touch(notes, "pacman\ngalaga\n")
    manifest = apply_migration(plan_migration(cfg, tmp_path / "new", ["roms"]))
    _touch(notes, "pacman\n")
    before = _held(tmp_path / "old", tmp_path / "new")
    for _try in range(2):
        assert "each hold a file the other doesn't" in undo_migration(manifest)["errors"][0]
        assert _held(tmp_path / "old", tmp_path / "new") == before


def test_undo_keeps_a_copy_the_settings_use(isolated_config, tmp_path):
    roms, copy, _manifest = _copied_library(tmp_path)
    now = load_config()
    now.roms_dir = str(copy)
    now.system_overrides = {"MAME": {"rom_path": str(copy / "MAME")}}
    save_config(now)
    before = _held(tmp_path)

    result = _migrate("--undo", "latest")

    assert result.exit_code == 1, result.output
    assert f'config set roms_dir "{roms}"' in result.output
    assert f'config system set "MAME" --rom-path "{roms / "MAME"}"' in result.output
    assert _held(tmp_path) == before


def test_undo_keeps_copied_systems_the_settings_use(isolated_config, tmp_path):
    """The settings name the folder the copies are in, not the copies, so they were deleted."""
    cfg = _seed_library(tmp_path)
    games = tmp_path / "new" / "Games"
    apply_migration(plan_migration(cfg, tmp_path / "new", ["roms"], ["MAME"], keep_source=True), keep_source=True)
    now = load_config()
    now.roms_dir = str(games)
    now.system_overrides = {"Arcade": {"rom_path": f"{tmp_path / 'other'}|{games}"}}
    save_config(now)
    before = _held(tmp_path)

    result = _migrate("--undo", "latest")

    assert result.exit_code == 1, result.output
    assert f'config set roms_dir "{cfg.roms_dir}"' in result.output
    assert 'config system set "Arcade" --rom-path ""' in result.output
    assert _held(tmp_path) == before

    cfg.backup_dir = str(tmp_path / "new")  # holds the copies too, but doesn't use them
    save_config(cfg)
    assert _migrate("--undo", "latest").exit_code == 0
    assert not games.joinpath("MAME").exists()


# ─── which run undo reverses ──────────────────────────────────────────────────


def test_undo_finds_a_run_by_its_file_name(isolated_config, tmp_path):
    """The Migration page's list sends bare file names."""
    cfg = _seed_library(tmp_path)
    manifest = apply_migration(plan_migration(cfg, tmp_path / "new", ["roms"]))

    listed = json.loads(_migrate("--list-manifests", "--json").output)
    assert [(run["name"], run["run"].split(", ")[1]) for run in listed] == [
        (manifest.name, f"moved Games to {tmp_path / 'new'}")]

    result = _migrate("--undo", manifest.name)

    assert result.exit_code == 0, result.output
    assert f"moved Games to {tmp_path / 'new'}" in result.output
    assert load_config() == cfg


def _stopped_run(tmp_path, cfg):
    """A move to another drive that was killed while it copied the ROMs."""
    manifest = apply_migration(plan_migration(cfg, tmp_path / "new", ["roms"]), keep_source=True)
    data = json.loads(manifest.read_text(encoding="utf-8"))
    data.update(keep_source=False, pending=[str(tmp_path / "new" / "Games")])
    manifest.write_text(json.dumps(data), encoding="utf-8")
    (tmp_path / "new" / "Games" / "MAME" / "pacman.zip").write_bytes(b"")
    return manifest


def test_what_a_stopped_run_left_is_explained(isolated_config, tmp_path):
    """The next run said "Nothing to migrate" in green."""
    cfg = _seed_library(tmp_path)
    manifest = _stopped_run(tmp_path, cfg)
    again = ["--target", str(tmp_path / "new"), "--include", "roms", "--apply"]

    result = _migrate(*again)
    assert result.exit_code == 1, result.output
    assert "stopped" in result.output and f"--undo {manifest.name}" in result.output

    assert _migrate("--undo", manifest.name).exit_code == 0
    assert _migrate(*again).exit_code == 0
    assert load_config().roms_dir == str(tmp_path / "new" / "Games")


def test_undoing_a_run_that_moved_nothing_says_so(isolated_config, tmp_path):
    cfg = _seed_library(tmp_path)
    older = apply_migration(plan_migration(cfg, tmp_path / "new", ["emulators"]))
    newer = _stopped_run(tmp_path, load_config())
    shutil.rmtree(tmp_path / "new" / "Games")
    _touch(Path(cfg.roms_dir) / "SNES" / "added since.sfc")

    result = _migrate("--undo", "latest")

    assert result.exit_code == 0, result.output
    assert newer.name in result.output and "moved nothing" in result.output
    assert list_manifests() == [older]


def test_a_failed_move_says_how_to_go_on(isolated_config, tmp_path, monkeypatch):
    """Emulators moved, then the ROMs failed: undo reverses it, and so does a second try finish it."""
    cfg = _seed_library(tmp_path)
    real_rename = os.rename

    def rename(src, dest):
        if src == cfg.roms_dir:
            raise OSError(errno.EXDEV, "Invalid cross-device link", src)
        return real_rename(src, dest)

    def no_space(*args, **kwargs):
        raise OSError(errno.ENOSPC, "No space left on device")
    args = ["--target", str(tmp_path / "new"), "--include", "emulators,roms", "--apply"]
    with monkeypatch.context() as patch:
        patch.setattr(os, "rename", rename)
        patch.setattr(migrate_mod, "copy_tree", no_space)
        result = _migrate(*args)
    assert result.exit_code == 1, result.output
    assert f"--undo {find_latest_manifest().name}" in result.output

    assert _migrate(*args).exit_code == 0
    assert (load_config().roms_dir, load_config().emulators_dir) == (
        str(tmp_path / "new" / "Games"), str(tmp_path / "new" / "Emulators"))


# ─── settings that name a moved folder ────────────────────────────────────────


def test_a_systems_own_rom_folder_follows_the_move(isolated_config, tmp_path):
    """generate-config wrote the old folder back into RocketLauncher."""
    cfg = _seed_library(tmp_path)
    roms = Path(cfg.roms_dir)
    cfg.system_overrides = {"MAME": {"rom_path": f"{tmp_path / 'other'}|{roms / 'MAME'}", "layout": "flat"},
                            "SNES": {"rom_path": "..\\Games\\SNES"}}
    save_config(cfg)
    games = tmp_path / "new" / "Games"

    result = _migrate("--target", str(tmp_path / "new"), "--include", "roms", "--apply")

    assert result.exit_code == 0, result.output
    assert load_config().system_overrides == {
        "MAME": {"rom_path": f"{tmp_path / 'other'}|{games / 'MAME'}", "layout": "flat"},
        "SNES": {"rom_path": "..\\Games\\SNES"}}
    assert str(games / "MAME") in result.output
    assert _migrate("--undo", "latest").exit_code == 0
    assert load_config() == cfg


def _cabinet_with_old_paths(tmp_path):
    cab = build_cabinet(tmp_path / "old")
    write_config(cab, system_overrides={"PC Games": {"rom_extensions": [".exe"], "recursive_scan": True}})
    pc = cab.rocketlauncher / "Modules" / "PCLauncher"
    _touch(cab.roms / "PC Games" / "Space Garden" / "Space Garden.exe")
    _touch(pc / "PC Games" / "Space Garden.ini",
           f"[Space Garden]\nApplication={cab.roms / 'PC Games' / 'Space Garden' / 'Space Garden.exe'}\n")
    _touch(pc / "My PC" / "Beta.ini", f"[Beta]\nApplication={cab.emulators / 'Beta' / 'b.exe'}\n")
    _touch(cab.roms / "Arcade PC" / "Alpha" / "a.exe")
    _touch(pc / "Arcade PC.ini", f"[Alpha]\nApplication={cab.roms / 'Arcade PC' / 'Alpha' / 'a.exe'}\n")
    _touch(pc / "Favorites" / "pacman.ini", f"[pacman]\nApplication={cab.rocketlauncher / 'RocketLauncher.exe'}\n")
    _touch(cab.rocketlauncher / "Settings" / "MAME" / "Emulators.ini",
           f"[ROMS]\nRom_Path={cab.roms / 'MAME'}\n[MAME]\nEmu_Path=..\\Emus\\MAME\\mame.exe\n")
    _touch(cab.rocketlauncher / "Settings" / "Elsewhere.ini", f"[Settings]\nRom_Path={tmp_path / 'other'}\n")
    _touch(cab.hyperspin / "Settings" / "MAME.ini", f"[exe info]\nrompath={cab.roms / 'MAME'}\n"
           # Two moved folders in one value, not in the capitals the folders have.
           f'parameters="{str(cab.emulators).upper()}" -rompath {str(cab.roms).lower()}\n')
    return cab


def _ini_files(folder):
    return {path.relative_to(folder): path.read_bytes() for path in folder.rglob("*.ini")
            if "Backups" not in path.parts}


@pytest.mark.parametrize("another_drive", [False, True])
def test_a_move_changes_the_paths_in_settings_files_and_undo_takes_that_back(
        isolated_config, tmp_path, monkeypatch, another_drive):
    """RocketLauncher kept the old folders after a move, so no game started."""
    _cabinet_with_old_paths(tmp_path)
    before = _ini_files(tmp_path / "old")
    if another_drive:
        _on_another_drive(monkeypatch)

    result = _migrate("--target", str(tmp_path / "new"), "--apply")

    assert result.exit_code == 0, result.output
    assert "still name" not in result.output
    new = tmp_path / "new"
    settings, pc = new / "RocketLauncher" / "Settings", new / "RocketLauncher" / "Modules" / "PCLauncher"
    for ini, folder in {
        settings / "Global Emulators.ini": new / "Emulators",
        settings / "MAME" / "Emulators.ini": new / "Games" / "MAME",
        settings / "Sony PlayStation" / "Emulators.ini": new / "Games" / "Sony PlayStation",
        pc / "PC Games" / "Space Garden.ini": new / "Games" / "PC Games" / "Space Garden" / "Space Garden.exe",
        pc / "Arcade PC.ini": new / "Games" / "Arcade PC" / "Alpha" / "a.exe",
        pc / "My PC" / "Beta.ini": new / "Emulators" / "Beta" / "b.exe",
        pc / "Favorites" / "pacman.ini": new / "RocketLauncher" / "RocketLauncher.exe",
        new / "HyperSpin" / "Settings" / "MAME.ini": new / "Games" / "MAME",
    }.items():
        assert str(folder) in ini.read_text(encoding="utf-8"), ini
    after = _ini_files(new)
    assert not [name for name, raw in after.items() if str(tmp_path / "old" / "ROMs").encode() in raw]
    assert after[Path("RocketLauncher", "Settings", "Elsewhere.ini")] == before[
        Path("RocketLauncher", "Settings", "Elsewhere.ini")]
    backup = next((tmp_path / "old" / "Backups").glob("old-paths-*"))
    changed = {name for name in before if after[name] != before[name]}
    assert changed and changed == {path.relative_to(backup) for path in backup.rglob("*.ini")}
    assert all((backup / name).read_bytes() == before[name] for name in changed)

    undone = _migrate("--undo", "latest")

    assert undone.exit_code == 0, undone.output
    assert _ini_files(tmp_path / "old") == before
    assert not (new / "RocketLauncher").exists()


def test_the_preview_of_a_move_lists_paths_and_what_stays_behind(isolated_config, tmp_path):
    cab = _cabinet_with_old_paths(tmp_path)
    (cab.root / "Old flyers").mkdir()
    before = _held(tmp_path)

    output = _migrate("--target", str(tmp_path / "new"), "--include", "roms,hyperspin,emulators,ledblinky").output

    assert _held(tmp_path) == before
    emulators = cab.rocketlauncher / "Settings" / "Global Emulators.ini"
    assert f"{emulators}: {cab.emulators}" in output and f"→ {tmp_path / 'new' / 'Emulators'}" in output
    stays = output[output.index("Stays where it is"):]
    assert f"backups: {cab.root / 'Backups'}" in stays
    assert f"RocketLauncher: {cab.rocketlauncher}" in stays
    assert f"ROMs of Elsewhere: {tmp_path / 'other'}" in stays
    assert "Old flyers" in stays and str(cab.roms) not in stays


def test_a_settings_file_in_use_doesnt_stop_the_move(isolated_config, tmp_path, monkeypatch):
    cab = _cabinet_with_old_paths(tmp_path)
    write = fix_paths.atomic_write_bytes

    def in_use(path, data):
        if path.name == "Global Emulators.ini":
            raise PermissionError(errno.EACCES, "in use", str(path))
        write(path, data)
    with monkeypatch.context() as patch:
        patch.setattr(fix_paths, "atomic_write_bytes", in_use)
        result = _migrate("--target", str(tmp_path / "new"), "--apply")

    assert result.exit_code == 1
    assert not cab.roms.exists() and load_config().roms_dir == str(tmp_path / "new" / "Games")
    ini = tmp_path / "new" / "RocketLauncher" / "Settings" / "Global Emulators.ini"
    assert str(cab.emulators) in ini.read_text(encoding="utf-8")
    listed = result.output[result.output.index("still name"):]
    assert os.path.join("Settings", "Global Emulators.ini") in listed and "Sony PlayStation" not in listed
    command = next(line.strip() for line in listed.splitlines() if "spindoctor fix-paths" in line).split(" (in")[0]
    assert CliRunner().invoke(cli, shlex.split(command)[1:]).exit_code == 0
    assert str(tmp_path / "new" / "Emulators") in ini.read_text(encoding="utf-8")


def test_a_move_that_stops_halfway_keeps_every_path_right(isolated_config, tmp_path, monkeypatch):
    """Emulators moved and the ROMs didn't: RocketLauncher has to find both, before and after undo."""
    cab = _cabinet_with_old_paths(tmp_path)
    before = _ini_files(tmp_path / "old")
    real_put = migrate_mod._put_in_place

    def put(src, dest):
        if src == cab.roms:
            raise OSError(errno.ENOSPC, "No space left on device")
        return real_put(src, dest)
    with monkeypatch.context() as patch:
        patch.setattr(migrate_mod, "_put_in_place", put)
        result = _migrate("--target", str(tmp_path / "new"), "--include", "emulators,roms", "--apply")

    assert result.exit_code == 1
    settings = cab.rocketlauncher / "Settings"
    assert str(tmp_path / "new" / "Emulators") in (settings / "Global Emulators.ini").read_text(encoding="utf-8")
    assert f"Rom_Path={cab.roms / 'MAME'}" in (settings / "MAME" / "Emulators.ini").read_text(encoding="utf-8")
    assert _migrate("--undo", "latest").exit_code == 0
    assert _ini_files(tmp_path / "old") == before


def test_an_undo_that_stops_halfway_keeps_every_path_right(isolated_config, tmp_path):
    """The games can't go back, so RocketLauncher has to keep finding them in the new place."""
    cab = _cabinet_with_old_paths(tmp_path)
    before = _ini_files(tmp_path / "old")
    assert _migrate("--target", str(tmp_path / "new"), "--apply").exit_code == 0
    in_the_way = _write_bytes(cab.roms / "MAME" / "mine.zip", b"somebody's own")
    settings = cab.rocketlauncher / "Settings"

    assert _migrate("--undo", "latest").exit_code == 1

    games = tmp_path / "new" / "Games"
    assert games.is_dir() and load_config().roms_dir == str(games)
    assert f"Rom_Path={games / 'MAME'}" in (settings / "MAME" / "Emulators.ini").read_text(encoding="utf-8")
    assert str(cab.emulators) in (settings / "Global Emulators.ini").read_text(encoding="utf-8")
    in_the_way.unlink()
    assert _migrate("--undo", "latest").exit_code == 0
    assert _ini_files(tmp_path / "old") == before and load_config().roms_dir == str(cab.roms)


def test_tools_inside_the_hyperspin_folder_keep_their_paths_right(isolated_config, tmp_path):
    """One move takes them all, and only the games folder gets another name."""
    cab = build_cabinet(tmp_path / "old", integrated=True)
    write_config(cab)
    before, config = _ini_files(tmp_path / "old"), load_config()

    assert _migrate("--target", str(tmp_path / "new"), "--apply").exit_code == 0

    after = _ini_files(tmp_path / "new")
    assert not [name for name, raw in after.items() if str(tmp_path / "old").encode() in raw]
    assert sum(raw != before.get(name.relative_to("HyperSpin")) for name, raw in after.items()) > 3
    assert _migrate("--undo", "latest").exit_code == 0
    assert _ini_files(tmp_path / "old") == before and load_config() == config


def test_undo_changes_paths_that_were_set_after_the_move(isolated_config, tmp_path):
    cab = _cabinet_with_old_paths(tmp_path)
    assert _migrate("--target", str(tmp_path / "new"), "--apply").exit_code == 0
    added = Path("Modules", "PCLauncher", "PC Games", "Tiny Racer.ini")
    _touch(tmp_path / "new" / "RocketLauncher" / added,
           f"[Tiny Racer]\nApplication={tmp_path / 'new' / 'Games' / 'PC Games' / 't.exe'}\n")

    result = _migrate("--undo", "latest")

    assert result.exit_code == 0, result.output
    assert f"Application={cab.roms / 'PC Games' / 't.exe'}" in (
        cab.rocketlauncher / added).read_text(encoding="utf-8")
    assert "still name" not in result.output


def test_undo_lists_the_settings_it_couldnt_change(isolated_config, tmp_path, monkeypatch):
    _cabinet_with_old_paths(tmp_path)
    assert _migrate("--target", str(tmp_path / "new"), "--apply").exit_code == 0

    def in_use(path, data):
        raise PermissionError(errno.EACCES, "in use", str(path))
    monkeypatch.setattr(fix_paths, "atomic_write_bytes", in_use)
    result = _migrate("--undo", "latest")

    assert result.exit_code == 1, result.output
    listed = result.output[result.output.index("still name"):]
    assert os.path.join("Settings", "MAME", "Emulators.ini") in listed
    assert os.path.join("HyperSpin", "Settings", "MAME.ini") in listed


def test_a_relative_path_that_the_move_breaks_is_changed(isolated_config, tmp_path):
    """The move names the folder Emulators, and RocketLauncher still looked in Emus."""
    cab = build_cabinet(tmp_path / "old")
    emus = cab.root / "Emus"
    cab.emulators.rename(emus)
    write_config(cab, emulators_dir=str(emus))
    ini = Path("Settings", "Global Emulators.ini")
    text = "[MAME]\nEmu_Path=..\\{}\\MAME\\mame.exe\n[HyperSpin]\nEmu_Path=..\\HyperSpin\\HyperSpin.exe\n"
    _touch(cab.rocketlauncher / ini, text.format("Emus"))

    preview = _migrate("--target", str(tmp_path / "new"))
    assert "..\\Emus\\MAME\\mame.exe → ..\\Emulators\\MAME\\mame.exe" in preview.output
    result = _migrate("--target", str(tmp_path / "new"), "--apply")

    assert result.exit_code == 0 and "still name" not in result.output
    moved = tmp_path / "new" / "RocketLauncher" / ini
    assert moved.read_text(encoding="utf-8") == text.format("Emulators")
    assert _migrate("--undo", "latest").exit_code == 0
    assert (cab.rocketlauncher / ini).read_text(encoding="utf-8") == text.format("Emus")


def test_looking_for_old_paths_follows_links_only_where_the_text_differs(isolated_config, tmp_path, monkeypatch):
    """It did so for every path and every moved folder: seconds on a big cabinet,
    and much longer with a server that is off."""
    cab = _cabinet_with_old_paths(tmp_path)
    games = cab.rocketlauncher / "Modules" / "PCLauncher" / "My PC"
    for number in range(100):
        _touch(games / f"Game {number}.ini", f"[Game]\nApplication={tmp_path / 'gone' / f'{number}.exe'}\n")
    with suppress(OSError):  # links unavailable
        os.symlink(str(tmp_path / "gone"), str(tmp_path / "shortcut"), target_is_directory=True)
        _touch(games / "Linked.ini", f"[Game]\nApplication={tmp_path / 'shortcut' / 'linked.exe'}\n")
    followed = []
    resolve = Path.resolve
    monkeypatch.setattr(Path, "resolve", lambda path, *args: followed.append(path) or resolve(path, *args))

    found = migrate.find_old_paths(str(cab.rocketlauncher), [(str(tmp_path / "gone"), str(tmp_path / "new"))])

    headings = {fix.split(" --")[0]: lines for fix, lines in found.items()}
    assert "100 file(s)" in headings["spindoctor fix-paths"][0]
    if (games / "Linked.ini").exists():     # its text names another folder, so only a person can change it
        assert "linked.exe" in headings[migrate_mod._BY_HAND][0]
    assert len(followed) < 100


# ─── the target ───────────────────────────────────────────────────────────────


@pytest.mark.parametrize("same_drive,code", [(True, 0), (False, 1)])
def test_only_a_move_to_another_drive_needs_free_space(isolated_config, tmp_path, monkeypatch, same_drive, code):
    _seed_library(tmp_path)
    monkeypatch.setattr(migrate_mod, "free_bytes", lambda path: 1)
    monkeypatch.setattr(migrate_mod, "_on_the_same_drive", lambda src, dest: same_drive)

    result = _migrate("--target", str(tmp_path / "new"), "--include", "roms", "--apply")

    assert result.exit_code == code, result.output
    assert (tmp_path / "new" / "Games").exists() is same_drive


def test_a_folder_that_cant_be_renamed_is_copied_only_when_it_fits(isolated_config, tmp_path, monkeypatch):
    """A file in it was open, so the move that needed no space copied it all after all."""
    _seed_library(tmp_path)
    before = _held(tmp_path)
    monkeypatch.setattr(migrate_mod, "free_bytes", lambda path: 1)
    _on_another_drive(monkeypatch)
    monkeypatch.setattr(migrate_mod, "copy_tree", lambda *args, **kwargs: pytest.fail("copied"))

    result = _migrate("--target", str(tmp_path / "new"), "--include", "roms", "--apply")

    assert result.exit_code == 1, result.output
    assert "no room to copy it" in result.output and "Close any program" in result.output
    assert _held(tmp_path) == before


@pytest.mark.parametrize("typed,meant", [
    ("E:", "E:\\"), ("e:NewCab", "e:\\NewCab"), ("E:\\", "E:\\"), ("E:/NewCab", "E:/NewCab"), ("NewCab", "NewCab"),
])
def test_a_bare_drive_means_its_root(typed, meant):
    """Windows reads E:Games as a folder in whatever folder is current on E:."""
    assert migrate_mod.target_folder(typed) == Path(meant)
