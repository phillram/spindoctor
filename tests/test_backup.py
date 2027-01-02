"""Plan / apply / restore round-trips for the backup command."""
from __future__ import annotations
from tests.helpers import write_bytes as _write_bytes

from click.testing import CliRunner
from spindoctor import _utils, backup
from spindoctor.cli import cli
from spindoctor import config
import errno
import json
import os
import shutil
import stat

from pathlib import Path

from types import SimpleNamespace

import pytest

import spindoctor.backup as backup_mod
from spindoctor.backup import (
    apply_backup, apply_restore, list_backups,
    normalize_components, plan_backup, plan_restore, read_manifest,
)
from spindoctor.config import Config, save_config


@pytest.fixture
def isolated_config(config_home, monkeypatch):
    config_home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(backup_mod, "CONFIG_DIR", config_home)
    return config_home


def _touch(p: Path, content: str = "x") -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(content, encoding="utf-8")


def _seed_library(tmp_path: Path) -> Config:
    roms = tmp_path / "live" / "ROMs"
    hyperspin = tmp_path / "live" / "HyperSpin"
    emulators = tmp_path / "live" / "Emulators"
    _touch(roms / "MAME" / "pacman.zip", "rom-bytes")
    _touch(roms / "SNES" / "Chrono Trigger.sfc", "rom-bytes-2")
    _touch(hyperspin / "Databases" / "MAME" / "MAME.xml", "<menu/>")
    _touch(hyperspin / "Media" / "MAME" / "Images" / "Wheel" / "pacman.png", "png")
    _touch(emulators / "MAME" / "mame.exe", "exe")
    cfg = Config()
    cfg.roms_dir = str(roms)
    cfg.hyperspin_dir = str(hyperspin)
    cfg.emulators_dir = str(emulators)
    save_config(cfg)
    return cfg


# ─── normalize_components ─────────────────────────────────────────────────────


def test_normalize_simple_aliases():
    assert normalize_components(["games"]) == ["roms"]
    assert normalize_components(["config"]) == ["settings"]


def test_normalize_composite_aliases():
    # `hyperspin` expands to its two components, in order
    assert normalize_components(["hyperspin"]) == ["databases", "media"]


def test_normalize_all():
    result = normalize_components(["all"])
    assert "roms" in result
    assert "databases" in result
    assert "media" in result
    assert "settings" in result
    assert len(result) == len(set(result))  # no dupes


def test_normalize_dedupes_overlap():
    # `media` and `hyperspin` both reference media — the canonical name
    # should appear exactly once.
    result = normalize_components(["media", "hyperspin"])
    assert result.count("media") == 1
    assert result.count("databases") == 1


def test_normalize_unknown():
    with pytest.raises(ValueError):
        normalize_components(["bogus"])


# ─── plan_backup ──────────────────────────────────────────────────────────────


def test_plan_skips_unconfigured(isolated_config, tmp_path):
    cfg = _seed_library(tmp_path)
    target = tmp_path / "backups"
    plan = plan_backup(cfg, target, ["roms", "ledblinky", "rocketlauncher"])
    chosen = {i.component for i in plan.items}
    assert chosen == {"roms"}
    # Two skipped: ledblinky + rocketlauncher (both unset)
    assert len(plan.skipped) == 2
    assert all("not configured" in s for s in plan.skipped)


def test_plan_includes_settings(isolated_config, tmp_path):
    cfg = _seed_library(tmp_path)
    plan = plan_backup(cfg, tmp_path / "backups", ["settings"])
    assert len(plan.items) == 1
    assert plan.items[0].component == "settings"
    # Source is the isolated config dir, which exists
    assert Path(plan.items[0].src).exists()


def test_plan_total_bytes(isolated_config, tmp_path):
    cfg = _seed_library(tmp_path)
    plan = plan_backup(cfg, tmp_path / "backups", ["roms"])
    assert plan.total_bytes > 0


def test_plan_databases_and_media_split(isolated_config, tmp_path):
    cfg = _seed_library(tmp_path)
    plan = plan_backup(cfg, tmp_path / "backups", ["databases", "media"])
    by_name = {i.component: i for i in plan.items}
    assert "databases" in by_name and "media" in by_name
    # destinations live under HyperSpin/{Databases,Media}
    assert Path(by_name["databases"].dest).name == "Databases"
    assert Path(by_name["media"].dest).name == "Media"


# ─── apply_backup ─────────────────────────────────────────────────────────────


def test_apply_writes_files_and_manifest(isolated_config, tmp_path):
    cfg = _seed_library(tmp_path)
    target = tmp_path / "backups"
    plan = plan_backup(cfg, target, ["roms", "databases", "settings"])
    backup_root = apply_backup(plan, cfg)

    assert backup_root.exists()
    assert (backup_root / "manifest.json").exists()
    assert (backup_root / "Games" / "MAME" / "pacman.zip").read_text() == "rom-bytes"
    assert (backup_root / "HyperSpin" / "Databases" / "MAME" / "MAME.xml").exists()
    assert (backup_root / "Settings" / "config.json").exists()

    manifest = read_manifest(backup_root)
    assert manifest["version"] >= 1
    assert {i["component"] for i in manifest["items"]} == {
        "roms", "databases", "settings",
    }
    # config snapshot is recorded
    assert manifest["config_snapshot"]["roms_dir"] == cfg.roms_dir


def test_apply_refuses_existing_destination(isolated_config, tmp_path):
    cfg = _seed_library(tmp_path)
    target = tmp_path / "backups"
    plan = plan_backup(cfg, target, ["roms"])
    # Pre-create the destination subfolder
    Path(plan.items[0].dest).mkdir(parents=True)
    with pytest.raises(FileExistsError):
        apply_backup(plan, cfg)


# ─── list_backups ─────────────────────────────────────────────────────────────


def test_list_backups_also_shows_one_that_was_cut_off(isolated_config, tmp_path):
    cfg = _seed_library(tmp_path)
    target = tmp_path / "backups"

    # Two real backups, with deterministic names so we can assert order.
    p1 = target / "spindoctor-backup-20260101_000000"
    p2 = target / "spindoctor-backup-20260202_000000"
    plan1 = plan_backup(cfg, target, ["roms"], backup_root=p1)
    apply_backup(plan1, cfg)
    plan2 = plan_backup(cfg, target, ["roms"], backup_root=p2)
    # plan2 will fail because the source ROM dir hasn't changed and the
    # subfolder name is "Games" — both backups want to write Games/.
    # That's fine: each backup gets its own root, so destinations don't clash.
    apply_backup(plan2, cfg)

    # And one decoy — a non-backup directory — and a backup without a
    # manifest, which an older SpinDoctor left when it was cut off.
    (target / "random-folder").mkdir()
    bad = target / "spindoctor-backup-99999999_999999"
    bad.mkdir()

    found = list_backups(target)
    assert [b.name for b in found] == [p1.name, p2.name, bad.name]
    assert [backup.describe_backup(b)["status"] for b in found] == ["complete", "complete", "unfinished"]


def test_list_backups_empty_target(tmp_path):
    assert list_backups(tmp_path / "does_not_exist") == []


def test_backups_started_in_the_same_second_get_separate_roots(
    isolated_config, tmp_path, monkeypatch,
):
    """The folder name only has one-second resolution. A second backup in
    the same second used to reuse the first one's folder and overwrite its
    manifest.json, which hid the first backup's components from restore."""
    from datetime import datetime

    class _FrozenDateTime:
        @classmethod
        def now(cls):
            return datetime(2026, 6, 14, 17, 46, 35)

    monkeypatch.setattr(backup_mod, "datetime", _FrozenDateTime)
    cfg = _seed_library(tmp_path)
    target = tmp_path / "backups"

    first = apply_backup(plan_backup(cfg, target, ["roms"]), cfg)
    second = apply_backup(plan_backup(cfg, target, ["databases"]), cfg)

    assert first.name == "spindoctor-backup-20260614_174635"
    assert second.name == "spindoctor-backup-20260614_174635_2"
    assert {i["component"] for i in read_manifest(first)["items"]} == {"roms"}
    assert {i["component"] for i in read_manifest(second)["items"]} == {"databases"}
    assert [b.name for b in list_backups(target)] == [first.name, second.name]


# ─── plan_restore / apply_restore ─────────────────────────────────────────────


def test_restore_round_trip(isolated_config, tmp_path):
    cfg = _seed_library(tmp_path)
    target = tmp_path / "backups"
    plan = plan_backup(cfg, target, ["roms", "databases"])
    backup_root = apply_backup(plan, cfg)

    # Wipe the live library
    import shutil
    shutil.rmtree(cfg.roms_dir)
    shutil.rmtree(Path(cfg.hyperspin_dir) / "Databases")

    rplan = plan_restore(backup_root)
    assert {i.component for i in rplan.items} == {"roms", "databases"}
    apply_restore(rplan)

    assert (Path(cfg.roms_dir) / "MAME" / "pacman.zip").read_text() == "rom-bytes"
    assert (Path(cfg.hyperspin_dir) / "Databases" / "MAME" / "MAME.xml").exists()


def test_restore_filtered_to_settings_only(isolated_config, tmp_path):
    cfg = _seed_library(tmp_path)
    backup_root = apply_backup(
        plan_backup(cfg, tmp_path / "backups", ["roms", "settings"]), cfg,
    )
    rplan = plan_restore(backup_root, components=["settings"])
    assert {i.component for i in rplan.items} == {"settings"}


def test_restore_refuses_unknown_filter(isolated_config, tmp_path):
    cfg = _seed_library(tmp_path)
    backup_root = apply_backup(
        plan_backup(cfg, tmp_path / "backups", ["roms"]), cfg,
    )
    plan = plan_restore(backup_root, components=["bogus"])
    assert plan.empty
    assert any("Unknown component" in s for s in plan.skipped)


def test_restore_refuses_missing_filter(isolated_config, tmp_path):
    cfg = _seed_library(tmp_path)
    backup_root = apply_backup(
        plan_backup(cfg, tmp_path / "backups", ["roms"]), cfg,
    )
    plan = plan_restore(backup_root, components=["emulators"])
    assert plan.empty
    assert any("not present" in s for s in plan.skipped)


def test_restore_refuses_clobber_unless_overwrite(isolated_config, tmp_path):
    cfg = _seed_library(tmp_path)
    backup_root = apply_backup(
        plan_backup(cfg, tmp_path / "backups", ["roms"]), cfg,
    )
    # Live ROMs still exist — restore should refuse.
    rplan = plan_restore(backup_root)
    with pytest.raises(FileExistsError):
        apply_restore(rplan)

    # With overwrite, it succeeds and the file is restored.
    apply_restore(rplan, overwrite=True)
    assert (Path(cfg.roms_dir) / "MAME" / "pacman.zip").exists()


def test_restore_use_current_paths(isolated_config, tmp_path):
    cfg = _seed_library(tmp_path)
    backup_root = apply_backup(
        plan_backup(cfg, tmp_path / "backups", ["roms"]), cfg,
    )

    # Pretend the user re-pointed roms_dir at a new location
    new_roms = tmp_path / "relocated" / "Games"
    cfg.roms_dir = str(new_roms)
    save_config(cfg)

    plan = plan_restore(backup_root, use_current_config=cfg)
    assert plan.items[0].dest == str(new_roms)
    apply_restore(plan)
    assert (new_roms / "MAME" / "pacman.zip").exists()


def test_read_manifest_missing(tmp_path):
    with pytest.raises(FileNotFoundError):
        read_manifest(tmp_path)


def test_read_manifest_malformed(tmp_path):
    (tmp_path / "manifest.json").write_text("{not json", encoding="utf-8")
    with pytest.raises(ValueError):
        read_manifest(tmp_path)


def test_restore_uses_selected_backup_not_original_location(isolated_config, tmp_path):
    src = tmp_path / "live"
    _write_bytes(src / "game.zip")
    cfg = config.Config(roms_dir=str(src))
    original = backup.apply_backup(backup.plan_backup(cfg, tmp_path / "backups", ["roms"]), cfg)
    relocated = tmp_path / "relocated"
    shutil.copytree(original, relocated)
    _write_bytes(original / "Games" / "game.zip", b"stale")
    plan = backup.plan_restore(relocated)
    assert Path(plan.items[0].src) == relocated / "Games"
    shutil.rmtree(src)
    backup.apply_restore(plan)
    assert (src / "game.zip").read_bytes() == b"original"


@pytest.mark.parametrize("component,subfolder", [
    ("roms", "Games"),
    ("databases", "HyperSpin/Databases"),
    ("media", "HyperSpin/Media"),
    ("emulators", "Emulators"),
    ("rocketlauncher", "RocketLauncher"),
    ("ledblinky", "LEDBlinky"),
    ("settings", "Settings"),
])
def test_snapshot_resolver_uses_selected_backup_root(tmp_path, component, subfolder):
    selected = tmp_path / "relocated"
    original = tmp_path / "original" / subfolder
    assert backup.resolve_snapshot_path(selected, component, str(original)) == selected / subfolder
    assert backup.resolve_snapshot_path(selected, component) == selected / subfolder


def test_snapshot_resolver_preserves_unknown_component_fallback(tmp_path):
    recorded = tmp_path / "legacy"
    assert backup.resolve_snapshot_path(tmp_path / "selected", "custom", str(recorded)) == recorded
    assert backup.resolve_snapshot_path(tmp_path / "selected", "custom") is None


def test_restore_reuses_snapshot_resolver(isolated_config, tmp_path, monkeypatch):
    cfg = _seed_library(tmp_path)
    root = apply_backup(plan_backup(cfg, tmp_path / "backups", ["roms"]), cfg)
    selected = tmp_path / "chosen-snapshot"
    _write_bytes(selected / "game.zip", b"selected")
    calls = []

    def resolve(backup_root, component, recorded_dest=""):
        calls.append((backup_root, component))
        return selected

    monkeypatch.setattr(backup, "resolve_snapshot_path", resolve, raising=False)
    plan = plan_restore(root)
    assert calls == [(root, "roms")]
    assert plan.items[0].src == str(selected)


def test_settings_backup_excludes_runtime_lock(isolated_config, tmp_path):
    _write_bytes(backup.CONFIG_DIR / "gui.lock", b"locked")
    _write_bytes(backup.CONFIG_DIR / "spindoctor-path.txt", b"C:/Now/spindoctor.exe")
    _write_bytes(backup.CONFIG_DIR / "history" / "run-20260101_100000_000000.json", b"{}")
    _write_bytes(backup.CONFIG_DIR / "config.json", b"{}")
    cfg = config.Config()
    root = backup.apply_backup(backup.plan_backup(cfg, tmp_path / "backups", ["settings"]), cfg)
    assert not (root / "Settings" / "gui.lock").exists()
    assert not (root / "Settings" / "spindoctor-path.txt").exists()
    assert not (root / "Settings" / "history").exists()
    assert (root / "Settings" / "config.json").exists()


def test_settings_restore_does_not_delete_live_lock(isolated_config, tmp_path, monkeypatch):
    source = tmp_path / "saved"
    _write_bytes(source / "config.json", b'{"new":true}')
    _write_bytes(source / "gui.lock", b"obsolete lock")
    live_lock = _write_bytes(backup.CONFIG_DIR / "gui.lock", b"active lock")
    _write_bytes(source / "spindoctor-path.txt", b"C:/Old/spindoctor.exe")
    live_path = _write_bytes(backup.CONFIG_DIR / "spindoctor-path.txt", b"C:/Now/spindoctor.exe")
    live_run = _write_bytes(backup.CONFIG_DIR / "history" / "run-20260101_100000_000000.json", b"{}")
    _write_bytes(backup.CONFIG_DIR / "config.json", b"{}")
    real_rmtree = shutil.rmtree

    def guarded_rmtree(path, *args, **kwargs):
        assert Path(path) != backup.CONFIG_DIR
        return real_rmtree(path, *args, **kwargs)

    monkeypatch.setattr(shutil, "rmtree", guarded_rmtree)
    plan = backup.RestorePlan(str(tmp_path), [
        backup.RestoreItem("settings", str(source), str(backup.CONFIG_DIR)),
    ])
    assert backup.apply_restore(plan, overwrite=True) == 1
    assert live_lock.read_bytes() == b"active lock"
    assert live_path.read_bytes() == b"C:/Now/spindoctor.exe"
    assert live_run.exists()
    assert json.loads((backup.CONFIG_DIR / "config.json").read_text()) == {"new": True}


def test_backup_apply_rejects_hand_built_nested_plan(isolated_config, tmp_path):
    src = tmp_path / "live"
    _write_bytes(src / "game.zip")
    root = src / "backup"
    plan = backup.BackupPlan(str(root), [
        backup.BackupItem("roms", str(src), str(root / "Games")),
    ])
    with pytest.raises(ValueError, match="inside its source"):
        backup.apply_backup(plan, config.Config())
    assert not root.exists()


def test_restore_rechecks_sources_before_removing_destination(isolated_config, tmp_path):
    live = _write_bytes(tmp_path / "live" / "valuable", b"keep")
    plan = backup.RestorePlan(str(tmp_path / "backup"), [
        backup.RestoreItem("roms", str(tmp_path / "missing"), str(live.parent)),
    ])
    with pytest.raises(FileNotFoundError):
        backup.apply_restore(plan, overwrite=True)
    assert live.read_bytes() == b"keep"


def test_old_backup_settings_locks_are_never_restored(isolated_config, tmp_path):
    saved = tmp_path / "backup"
    _write_bytes(saved / "config.json", b"{}")
    _write_bytes(saved / "gui.lock")
    _write_bytes(saved / "spindoctor-path.txt")
    live = tmp_path / "live"
    plan = backup.RestorePlan(str(saved), [
        backup.RestoreItem("settings", str(saved), str(live)),
    ])
    assert backup.apply_restore(plan) == 1
    assert (live / "config.json").exists()
    assert not (live / "gui.lock").exists()
    assert not (live / "spindoctor-path.txt").exists()


def test_latest_backup_uses_numeric_collision_counter(tmp_path):
    names = ["spindoctor-backup-20261104_120000" + suffix for suffix in ("", "_2", "_9", "_10")]
    for name in names:
        root = tmp_path / name
        root.mkdir()
        (root / "manifest.json").write_text("{}")
    assert [p.name for p in backup.list_backups(tmp_path)] == names


def test_restore_overlap_reports_a_cli_error(tmp_path, monkeypatch):
    source = tmp_path / "saved"
    source.mkdir()
    plan = backup.RestorePlan(str(source), [
        backup.RestoreItem("roms", str(source), str(source / "nested")),
    ])
    monkeypatch.setattr(backup, "plan_restore", lambda *args, **kwargs: plan)
    monkeypatch.setattr(config, "load_config", lambda: config.Config())
    result = CliRunner().invoke(cli, ["backup", "restore", "--backup", str(source), "--apply"])
    assert result.exit_code == 1
    assert "overlap" in result.output
    assert "Aborted" in result.output


def _restore_over_live(tmp_path):
    """A backup of one new file, and a live folder it should replace."""
    saved, live = tmp_path / "backup" / "LEDBlinky", tmp_path / "live" / "LEDBlinky"
    _write_bytes(saved / "Settings.ini", b"saved")
    _write_bytes(live / "Settings.ini", b"current")
    _write_bytes(live / "mine.lwax", b"not in the backup")
    return live, backup.RestorePlan(str(tmp_path / "backup"), [
        backup.RestoreItem("ledblinky", str(saved), str(live)),
    ])


@pytest.mark.parametrize("was_cut_off", [False, True])
def test_failed_restore_puts_the_current_folder_back(isolated_config, tmp_path, monkeypatch, was_cut_off):
    """It was deleted before the copy, so a copy that failed left nothing."""
    live, plan = _restore_over_live(tmp_path)
    if was_cut_off:
        live.rename(live.with_name("LEDBlinky.before-restore"))
    copy_tree = backup.copy_tree

    def broken_copy(src, dest, **kwargs):
        if Path(src) == live:       # the current files, saved first
            return copy_tree(src, dest, **kwargs)
        _write_bytes(Path(dest) / "Settings.ini", b"half")
        raise OSError("the backup drive was unplugged")
    monkeypatch.setattr(backup, "copy_tree", broken_copy)

    with pytest.raises(OSError, match="unplugged"):
        backup.apply_restore(plan, overwrite=True)

    assert (live / "Settings.ini").read_bytes() == b"current"
    assert (live / "mine.lwax").read_bytes() == b"not in the backup"
    assert [p.name for p in live.parent.iterdir()] == ["LEDBlinky"]


@pytest.mark.parametrize("room", [True, False])
def test_overwriting_restore_keeps_files_the_backup_lacks_and_leaves_nothing_behind(
        isolated_config, tmp_path, monkeypatch, room):
    """Without room for both, files are replaced one at a time, read-only ones too."""
    live, plan = _restore_over_live(tmp_path)
    plan.items[0].size_bytes = 105
    _write_bytes(live / "New Theme" / "mine.png", b"added later")
    for folder, date in ((live, 1000), (tmp_path / "backup" / "LEDBlinky", 1001)):   # as a FAT drive rounds it
        os.utime(_write_bytes(folder / "same.mp4", b"x" * 100), (date, date))
    for folder, held in ((live, b"\0" * 9), (tmp_path / "backup" / "LEDBlinky", b"a program")):
        os.utime(_write_bytes(folder / "LED.exe", held), (1000, 1000 + len(held.strip(b"\0")) / 9))
    for name in ("Settings.ini", "same.mp4"):
        os.chmod(live / name, stat.S_IREAD)
    replaced, real_replace = [], backup.copy_replace
    monkeypatch.setattr(backup, "copy_replace",
                        lambda src, dest: (replaced.append(Path(dest).name), real_replace(src, dest)))
    if not room:
        copy_tree = backup.copy_tree

        def only_the_save(src, *args, **kwargs):    # LEDBlinky's current files go to a backup first
            assert Path(src) == live, "there is no room for it"
            return copy_tree(src, *args, **kwargs)
        monkeypatch.setattr(backup, "copy_tree", only_the_save)
    monkeypatch.setattr(backup, "free_bytes", lambda _p: 10**9 if room else 20)
    assert backup.apply_restore(plan, overwrite=True) == 1
    assert _held(live) == {Path("Settings.ini"): b"saved", Path("mine.lwax"): b"not in the backup",
                           Path("New Theme/mine.png"): b"added later", Path("same.mp4"): b"x" * 100,
                           Path("LED.exe"): b"a program"}
    assert [p.name for p in live.parent.iterdir()] == ["LEDBlinky"]
    assert len(plan.notes) == 1 and "before this restore" in plan.notes[0]
    assert sorted(replaced) == ([] if room else ["LED.exe", "Settings.ini"])
    assert bool((live / "Settings.ini").stat().st_mode & stat.S_IWRITE) is room


def test_a_ledblinky_restore_saves_the_current_files_first(isolated_config, tmp_path, monkeypatch):
    """They were replaced, with everything set up since that backup."""
    live, plan = _restore_over_live(tmp_path)
    apply_restore(plan, overwrite=True)
    saved, = list_backups(tmp_path)
    assert _held(saved / "LEDBlinky") == {Path("Settings.ini"): b"current", Path("mine.lwax"): b"not in the backup"}
    assert str(saved) in plan.notes[0]

    # It is a backup like any other: restoring it brings them back.
    apply_restore(plan_restore(saved), overwrite=True)
    assert (live / "Settings.ini").read_bytes() == b"current"


@pytest.mark.parametrize("room_in", ["mine", "live", None])
def test_a_ledblinky_restore_finds_another_place_for_the_current_files(
        isolated_config, tmp_path, monkeypatch, room_in):
    """A backup on a full or read-only drive couldn't be restored at all."""
    live, plan = _restore_over_live(tmp_path)
    save_config(Config(backup_dir=str(tmp_path / "mine")))
    copy_tree = backup.copy_tree

    def full(src, dest, **kwargs):
        if Path(src) != live or (room_in and tmp_path / room_in in Path(dest).parents):
            return copy_tree(src, dest, **kwargs)
        _write_bytes(Path(dest) / "Settings.ini", b"half")
        raise OSError("no room")
    monkeypatch.setattr(backup, "copy_tree", full)
    if room_in:
        apply_restore(plan, overwrite=True)
        saved, = tmp_path.rglob("spindoctor-backup-*")
        assert saved.parent == tmp_path / room_in and str(saved) in plan.notes[0]
        assert (saved / "LEDBlinky" / "mine.lwax").read_bytes() == b"not in the backup"
        assert (live / "Settings.ini").read_bytes() == b"saved"
    else:
        with pytest.raises(ValueError, match="couldn't be saved.*Nothing was changed"):
            apply_restore(plan, overwrite=True)
        assert _held(live) == {Path("Settings.ini"): b"current", Path("mine.lwax"): b"not in the backup"}
        assert not list(tmp_path.rglob("spindoctor-backup-*"))


def test_a_link_to_nothing_does_not_stop_a_ledblinky_restore(isolated_config, tmp_path):
    """There is nothing in it to save."""
    live, plan = _restore_over_live(tmp_path)
    try:
        os.symlink(str(tmp_path / "gone"), str(live / "Old themes"), target_is_directory=True)
    except OSError:
        pytest.skip("links can't be made here")
    assert apply_restore(plan, overwrite=True) == 1
    assert (live / "Settings.ini").read_bytes() == b"saved" and (live / "Old themes").is_symlink()
    assert _held(list_backups(tmp_path)[0] / "LEDBlinky")[Path("Settings.ini")] == b"current"


def test_restore_preview_says_where_the_current_ledblinky_files_go(tmp_path, monkeypatch):
    _live, plan = _restore_over_live(tmp_path)
    monkeypatch.setattr(backup, "plan_restore", lambda *args, **kwargs: plan)
    result = CliRunner().invoke(cli, ["backup", "restore", "--backup", str(tmp_path / "backup"), "--overwrite"])
    flat = " ".join(result.output.split())
    assert "current LEDBlinky files are saved first, as a new backup in" in flat


def _held(folder):
    return {p.relative_to(folder): p.read_bytes() for p in folder.rglob("*") if p.is_file()}


def test_restore_that_cant_fit_leaves_every_folder_alone(isolated_config, tmp_path, monkeypatch):
    """The second folder is the one without room; the first isn't replaced either."""
    live, plan = _restore_over_live(tmp_path)
    plan.items[0].size_bytes = 5
    emulators = tmp_path / "live" / "Emulators"
    _write_bytes(emulators / "mame.exe", b"mine")
    _write_bytes(tmp_path / "backup" / "Emulators" / "mame.exe", b"saved")
    plan.items.append(backup.RestoreItem(
        "emulators", str(tmp_path / "backup" / "Emulators"), str(emulators), 1000))
    before = _held(tmp_path / "live")
    monkeypatch.setattr(backup, "free_bytes", lambda _p: 10)

    with pytest.raises(ValueError, match="Not enough room to restore emulators.*Nothing was changed"):
        backup.apply_restore(plan, overwrite=True)

    assert _held(tmp_path / "live") == before


@pytest.mark.parametrize("leftover", ["LEDBlinky.restoring/intro.mp4", "LEDBlinky/spindoctor-atomic-1.tmp"])
def test_restore_counts_only_on_room_it_gets(isolated_config, tmp_path, monkeypatch, leftover):
    live, plan = _restore_over_live(tmp_path)
    plan.items[0].size_bytes = 1805
    for name in ("intro.mp4", "outro.mp4"):
        _write_bytes(tmp_path / "backup" / "LEDBlinky" / name, b"s" * 900)
        os.link(str(_write_bytes(tmp_path / "other" / name, b"x" * 1000)), str(live / name))
    free = [1000]
    monkeypatch.setattr(backup, "free_bytes", lambda _p: free[0])
    with pytest.raises(ValueError, match="Not enough room"):
        backup.apply_restore(plan, overwrite=True)   # the files have another name that keeps them

    shutil.rmtree(tmp_path / "other")
    assert backup.restore_shortage(plan) == ""
    free[0] = 800
    with pytest.raises(ValueError, match="Not enough room"):
        backup.apply_restore(plan, overwrite=True)   # not even for one of them beside the old one
    assert (live / "intro.mp4").read_bytes() == b"x" * 1000

    # What a cut-off restore left is deleted first.
    left = _write_bytes(live.parent / leftover, b"s" * 900)
    assert backup.apply_restore(plan, overwrite=True) == 1
    assert not left.exists()
    assert (live / "intro.mp4").read_bytes() == b"s" * 900


def test_restore_needs_no_room_for_what_goes_to_another_drive(tmp_path, monkeypatch):
    live, plan = _restore_over_live(tmp_path)
    plan.items[0].size_bytes = 1005
    _write_bytes(tmp_path / "backup" / "LEDBlinky" / "Themes" / "a.lwax", b"s" * 1000)
    (live / "Themes").mkdir()
    monkeypatch.setattr(backup, "free_bytes", lambda _p: 50)
    assert "Not enough room" in backup.restore_shortage(plan)

    real_stat = os.stat

    def two_drives(path, **kwargs):
        info = real_stat(path, **kwargs)
        if Path(path).name != "Themes" or Path(path).parent.parent.name != "live":
            return info
        return SimpleNamespace(**{**{n: getattr(info, n) for n in dir(info) if n.startswith("st_")}, "st_dev": -1})

    monkeypatch.setattr(os, "stat", two_drives)
    assert backup.restore_shortage(plan) == ""


def test_restore_preview_says_when_the_backup_cant_fit(tmp_path, monkeypatch):
    live, plan = _restore_over_live(tmp_path)
    plan.items[0].size_bytes = 1000
    monkeypatch.setattr(backup, "plan_restore", lambda *args, **kwargs: plan)
    monkeypatch.setattr(backup, "free_bytes", lambda _p: 10)
    result = CliRunner().invoke(cli, ["backup", "restore", "--backup", str(tmp_path), "--overwrite"])
    assert result.exit_code == 0, result.output
    assert "Not enough room to restore ledblinky" in result.output


def test_restore_says_when_the_previous_folder_stays_behind(isolated_config, tmp_path, monkeypatch):
    live, plan = _restore_over_live(tmp_path)

    def locked(_path, **_kwargs):
        raise PermissionError("read-only file")
    monkeypatch.setattr(shutil, "rmtree", locked)
    assert backup.apply_restore(plan, overwrite=True) == 1
    assert (live / "Settings.ini").read_bytes() == b"saved"
    # Under the name of what nobody needs: the user's own files were moved out.
    assert "LEDBlinky.restoring" in plan.notes[-1]
    assert (live / "mine.lwax").exists()


# ─── a backup of everything, and what it can't copy ───────────────────────────


def _cabinet(tmp_path, **extra):
    """`_seed_library` with HyperSpin's own files, and a backup folder inside it."""
    cfg = _seed_library(tmp_path)
    hyperspin = Path(cfg.hyperspin_dir)
    _touch(hyperspin / "HyperSpin.exe", "exe")
    _touch(hyperspin / "Settings" / "MAME.ini", "[exe info]")
    _touch(hyperspin / "Backups" / "spindoctor-backup-20200101_000000" / "manifest.json", '{"items": []}')
    cfg.backup_dir = str(hyperspin / "Backups")
    for name, value in extra.items():
        setattr(cfg, name, str(value))
    save_config(cfg)
    return cfg, hyperspin


def _back_up(cfg, *components, target=None):
    target = Path(target or cfg.backup_dir)
    plan = plan_backup(cfg, target, normalize_components(components or ["all"]))
    return apply_backup(plan, cfg), plan


def test_backup_of_everything_has_hyperspin_itself_once(isolated_config, tmp_path):
    cfg, hyperspin = _cabinet(tmp_path)
    root, plan = _back_up(cfg)

    assert set(_held(root / "HyperSpin" / "Program")) == {Path("HyperSpin.exe"), Path("Settings/MAME.ini")}
    assert (root / "HyperSpin" / "Media" / "MAME" / "Images" / "Wheel" / "pacman.png").exists()
    assert [i.size_bytes for i in plan.items if i.component == "hyperspin-app"] == [len("exe[exe info]")]

    # An older SpinDoctor reads `items`. It would swap the whole HyperSpin
    # folder for this part, so it must not find it there.
    saved = json.loads((root / "manifest.json").read_text())
    assert "hyperspin-app" not in [i["component"] for i in saved["items"]]
    assert all(set(i) == {"component", "src", "dest", "size_bytes"} for i in saved["items"])

    shutil.rmtree(hyperspin / "Settings")
    (hyperspin / "HyperSpin.exe").write_text("broken")
    _touch(hyperspin / "Media" / "MAME" / "new.png")
    apply_restore(plan_restore(root, ["hyperspin-app"]), overwrite=True)
    assert (hyperspin / "HyperSpin.exe").read_text() == "exe"
    assert (hyperspin / "Settings" / "MAME.ini").exists()
    assert (hyperspin / "Media" / "MAME" / "new.png").exists()


def test_backup_of_everything_has_what_hyperspin_links_to_once(isolated_config, tmp_path):
    cfg, hyperspin = _cabinet(tmp_path)
    drive = tmp_path / "other drive"
    _touch(drive / "readme.txt")
    (tmp_path / "live" / "ROMs").rename(drive / "ROMs")
    (hyperspin / "Media").rename(drive / "Art")
    _touch(drive / "Art" / "top.png")
    cfg.roms_dir = str(drive / "ROMs")
    try:
        os.symlink(str(drive), str(hyperspin / "Games"), target_is_directory=True)
        os.symlink(str(drive / "Art"), str(hyperspin / "Media"), target_is_directory=True)
        os.symlink(str(drive / "Art" / "MAME"), str(hyperspin / "MAME art"), target_is_directory=True)
    except OSError:
        pytest.skip("links can't be made here")
    root, plan = _back_up(cfg)
    assert plan.problems == []
    assert set(_held(root / "HyperSpin" / "Program")) == {
        Path("HyperSpin.exe"), Path("Settings/MAME.ini"), Path("Games/readme.txt")}
    assert (root / "HyperSpin" / "Media" / "MAME" / "Images" / "Wheel" / "pacman.png").exists()
    assert (root / "Games" / "MAME" / "pacman.zip").exists()
    # A new PC gets the files, but not this link.
    assert [line.split(". ")[0] for line in plan.left_out if line.startswith("The link")] == [
        f"The link {hyperspin / 'MAME art'}, to {drive / 'Art' / 'MAME'}"]


def test_backup_says_when_a_cut_off_restore_still_holds_files(isolated_config, tmp_path):
    cfg, hyperspin = _cabinet(tmp_path)
    emulators = Path(cfg.emulators_dir)
    aside = [emulators.with_name("Emulators.before-restore"), hyperspin / "Media.before-restore"]
    for folder in (*aside, hyperspin / "Media.restoring"):
        _touch(folder / "MAME" / "mine.dat")

    root, plan = _back_up(cfg)
    assert set(_held(root / "HyperSpin" / "Program")) == {Path("HyperSpin.exe"), Path("Settings/MAME.ini")}
    assert sorted(p.split(": a restore")[0] for p in plan.problems) == sorted(map(str, aside))
    assert read_manifest(root)["status"] == "incomplete"


def test_backup_names_the_games_it_leaves_out(isolated_config, tmp_path, monkeypatch):
    rl, elsewhere = tmp_path / "live" / "RocketLauncher", tmp_path / "other drive"
    _touch(rl / "Settings" / "MAME" / "Emulators.ini", f"[ROMS]\nRom_Path={tmp_path / 'live' / 'ROMs' / 'MAME'}\n")
    _touch(rl / "Settings" / "Sega Saturn" / "Emulators.ini", f"[ROMS]\nRom_Path={elsewhere / 'Saturn'}\n")
    _touch(rl / "Modules" / "PCLauncher" / "PC Games.ini",
           f"[Nova Drift]\nApplication={elsewhere / 'Nova Drift' / 'nova.exe'}\n[Web]\nApplication=steam://run/1\n"
           f"[Damaged]\nApplication={elsewhere / 'da'}\0maged{os.sep}game.exe\n")
    _touch(rl / "Settings" / "Damaged" / "Emulators.ini", f"[ROMS]\nRom_Path={elsewhere / 'da'}\0maged\n")
    cfg, _hyperspin = _cabinet(tmp_path, rocketlauncher_dir=rl)

    result = CliRunner().invoke(cli, ["backup", "create", "--target", str(tmp_path / "out"), "--apply"],
                                env={"COLUMNS": "400"})

    assert result.exit_code == 0, result.output
    assert f"ROMs of Sega Saturn: {elsewhere / 'Saturn'}" in result.output
    assert f"PC game: {elsewhere / 'Nova Drift'}" in result.output
    assert "ROMs of MAME" not in result.output
    assert "steam" not in result.output

    partly = plan_backup(cfg, tmp_path / "out", ["databases", "media"])
    assert any("HyperSpin itself" in line for line in partly.left_out)

    def drive_error(*_args):
        raise OSError(errno.EIO, "Input/output error")
    monkeypatch.setattr(Path, "glob", drive_error)   # it is only advice
    assert [i.component for i in plan_backup(cfg, tmp_path / "out", ["roms"]).items] == ["roms"]


def test_backup_copies_the_rest_past_what_it_cant_read(isolated_config, tmp_path, monkeypatch):
    """One such file used to delete the part it was in and stop the backup."""
    cfg = _seed_library(tmp_path)
    roms = Path(cfg.roms_dir)
    try:
        os.symlink(str(tmp_path / "gone"), str(roms / "MAME" / "dead link.zip"))
        os.symlink(str(roms), str(roms / "MAME" / "loop"), target_is_directory=True)
    except OSError:
        pytest.skip("links can't be made here")

    result = CliRunner().invoke(cli, ["backup", "create", "--target", str(tmp_path / "out"),
                                      "--include", "roms,emulators", "--apply"], env={"COLUMNS": "400"})

    assert result.exit_code == 1, result.output
    assert "Backup incomplete" in result.output
    assert "dead link.zip: this link leads to nothing" in result.output
    (root,) = list_backups(tmp_path / "out")
    assert set(_held(root / "Games")) == {Path("MAME/pacman.zip"), Path("SNES/Chrono Trigger.sfc")}
    assert (root / "Emulators" / "MAME" / "mame.exe").exists()
    assert read_manifest(root)["status"] == "incomplete"

    listed = CliRunner().invoke(cli, ["backup", "list", "--target", str(tmp_path / "out"), "--json"])
    assert [b["status"] for b in json.loads(listed.output)] == ["incomplete"]
    shown = CliRunner().invoke(cli, ["backup", "info", "--backup", str(root)], env={"COLUMNS": "400"})
    assert "incomplete" in shown.output and "dead link.zip" in shown.output


@pytest.mark.parametrize("drive_is_gone,half_stays", [(False, False), (True, False), (True, True)])
def test_half_a_file_in_a_backup_never_replaces_the_whole_one(
        isolated_config, tmp_path, monkeypatch, drive_is_gone, half_stays):
    cfg = _seed_library(tmp_path)
    roms = Path(cfg.roms_dir)
    before = _held(roms)
    real_copy, real_unlink = shutil.copy2, os.unlink

    def drive_error(src, dest, **kwargs):
        if str(src).endswith("pacman.zip"):
            Path(dest).write_bytes(b"ro")
            if drive_is_gone:
                os.rename(src, tmp_path / "pacman.zip")
            raise OSError(23, "Data error (cyclic redundancy check)", str(src))
        return real_copy(src, dest, **kwargs)

    def in_use(path, **kwargs):
        if half_stays and "atomic" in str(path):
            raise PermissionError(errno.EACCES, "in use", str(path))
        return real_unlink(path, **kwargs)

    with monkeypatch.context() as patched:
        patched.setattr(shutil, "copy2", drive_error)
        patched.setattr(os, "unlink", in_use)
        root, plan = _back_up(cfg, "roms", target=tmp_path / "out")
    assert not (root / "Games" / "MAME" / "pacman.zip").exists()
    assert len(_held(root / "Games")) == 1 + half_stays
    assert len(plan.problems) == 1
    assert plan.problems[0].endswith("pacman.zip: Data error (cyclic redundancy check)")

    if drive_is_gone:
        (tmp_path / "pacman.zip").rename(roms / "MAME" / "pacman.zip")
    for room in (10**9, 20):   # as a whole, and one at a time
        monkeypatch.setattr(backup, "free_bytes", lambda _p, room=room: room)
        apply_restore(plan_restore(root), overwrite=True)
        assert _held(roms) == before


def test_backup_without_a_drive_is_incomplete(isolated_config, tmp_path):
    cfg = _seed_library(tmp_path)
    shutil.rmtree(cfg.roms_dir)
    result = CliRunner().invoke(cli, ["backup", "create", "--target", str(tmp_path / "out"),
                                      "--include", "roms,databases", "--apply"])
    assert result.exit_code == 1, result.output
    assert "Backup incomplete" in result.output
    (root,) = list_backups(tmp_path / "out")
    assert read_manifest(root)["problems"] == [f"roms: source does not exist ({cfg.roms_dir})"]


def test_backup_that_is_cut_off_is_listed_as_unfinished(isolated_config, tmp_path, monkeypatch):
    cfg = _seed_library(tmp_path)
    real_copy = backup.copy_tree

    def power_cut(src, dest, **kwargs):
        if Path(dest).name == "Emulators":
            raise KeyboardInterrupt
        return real_copy(src, dest, **kwargs)

    monkeypatch.setattr(backup, "copy_tree", power_cut)
    with pytest.raises(KeyboardInterrupt):
        _back_up(cfg, "roms", "emulators", target=tmp_path / "out")
    listed = CliRunner().invoke(cli, ["backup", "list", "--target", str(tmp_path / "out"), "--json"])
    assert [(b.get("status"), b["components"]) for b in json.loads(listed.output)] == [("unfinished", ["roms"])]


@pytest.mark.parametrize("label", ["before/after", 'a<b>c:d"e|f?g*h', "ends with. ", "tab\there"])
def test_label_cant_hide_a_backup(isolated_config, tmp_path, label):
    cfg = _seed_library(tmp_path)
    plan = plan_backup(cfg, tmp_path, ["databases"], label=label)
    root = apply_backup(plan, cfg)
    assert root.parent == tmp_path
    assert not set(root.name) & set('<>:"/\\|?*\t')
    assert root.name[-1] not in ". "   # Windows drops them, so the folder would have another name
    assert list_backups(tmp_path) == [root]


def test_backup_an_old_label_hid_is_listed(tmp_path):
    hidden = tmp_path / "spindoctor-backup-20260101_000000-before" / "after"
    _touch(hidden / "manifest.json", '{"items": []}')
    # An emulator's own manifest.json isn't a backup's.
    cut_off = tmp_path / "spindoctor-backup-20260102_000000"
    _touch(cut_off / "Emulators" / "manifest.json", "{}")
    assert list_backups(tmp_path) == [hidden, cut_off]


@pytest.mark.parametrize("content", ["{not json", "[]", '{"items": null}', '{"items": ["roms"]}'])
def test_one_damaged_backup_doesnt_break_the_list(tmp_path, content):
    _touch(tmp_path / "spindoctor-backup-20260101_000000" / "manifest.json", '{"items": []}')
    _touch(tmp_path / "spindoctor-backup-20260102_000000" / "manifest.json", content)
    result = CliRunner().invoke(cli, ["backup", "list", "--target", str(tmp_path), "--json"])
    assert result.exit_code == 0, result.output
    # The first is from before backups had a status, and can be one that was cut off.
    assert [b["status"] for b in json.loads(result.output)] == ["unchecked", "damaged"]
    shown = CliRunner().invoke(cli, ["backup", "info", "--backup", str(tmp_path / "spindoctor-backup-20260101_000000")])
    assert "unchecked" in shown.output and "An older version of SpinDoctor made it" in " ".join(shown.output.split())


def test_the_list_has_the_note_and_the_folders_that_moved(isolated_config, tmp_path):
    cfg = _seed_library(tmp_path)
    root = apply_backup(plan_backup(cfg, tmp_path / "out", ["roms", "settings"], label="before: the move"), cfg)
    older = tmp_path / "out" / "spindoctor-backup-20200101_000000-weekly"
    _touch(older / "manifest.json", '{"items": []}')
    was = cfg.roms_dir
    cfg.roms_dir = str(tmp_path / "new" / "ROMs")
    save_config(cfg)

    def listed(target):
        result = CliRunner().invoke(cli, ["backup", "list", "--target", str(target), "--json"])
        return [(e["label"], e["moved"], [p["component"] for p in e["parts"]]) for e in json.loads(result.output)]

    mine = ("before: the move", [{"was": was, "now": cfg.roms_dir}], ["roms", "settings"])
    assert listed(tmp_path / "out") == [("weekly", [], []), mine]
    assert listed(root) == [mine]       # the folder of one backup lists that one


def test_a_backup_says_how_large_it_would_be_without_making_it(isolated_config, tmp_path):
    cfg = _seed_library(tmp_path)
    args = ["backup", "create", "--target", str(tmp_path / "out"), "--include", "roms,rocketlauncher", "--json"]
    result = CliRunner().invoke(cli, args + ["--apply"])
    plan = json.loads(result.output)
    assert plan["parts"] == [{"component": "roms", "from": cfg.roms_dir, "size_bytes": 20}]
    assert plan["total_bytes"] == 20 and plan["free_bytes"] > 0
    assert plan["skipped"] and not (tmp_path / "out").exists()


def test_manifest_holds_no_passwords(isolated_config, tmp_path):
    cfg = _seed_library(tmp_path)
    cfg.screenscraper_pass = cfg.screenscraper_devpassword = cfg.thegamesdb_key = "made-up-secret"
    save_config(cfg)
    root, _plan = _back_up(cfg, "settings", target=tmp_path / "out")
    assert "made-up-secret" not in (root / "manifest.json").read_text()
    # A restore needs them, and this is the copy it uses.
    assert "made-up-secret" in (root / "Settings" / "config.json").read_text()


def test_linked_folders_count_in_the_size_of_a_backup(isolated_config, tmp_path):
    cfg = _seed_library(tmp_path)
    _touch(tmp_path / "other drive" / "big.iso", "x" * 5000)
    try:
        os.symlink(str(tmp_path / "other drive"), str(Path(cfg.roms_dir) / "PS2"), target_is_directory=True)
    except OSError:
        pytest.skip("links can't be made here")
    assert plan_backup(cfg, tmp_path / "out", ["roms"]).total_bytes > 5000


# ─── a restore never loses a file ─────────────────────────────────────────────


@pytest.mark.parametrize("dest_exists", [False, True])
def test_next_restore_finishes_one_that_was_cut_off(isolated_config, tmp_path, dest_exists):
    """Power lost just before, or just after, the new folder took its place."""
    live, plan = _restore_over_live(tmp_path)
    aside = live.with_name("LEDBlinky.before-restore")
    live.rename(aside)
    _write_bytes(live.with_name("LEDBlinky.restoring") / "Settings.ini", b"half")
    if dest_exists:
        _write_bytes(live / "Settings.ini", b"saved")

    backup.apply_restore(plan, overwrite=True)
    assert _held(live) == {Path("Settings.ini"): b"saved", Path("mine.lwax"): b"not in the backup"}
    assert [p.name for p in live.parent.iterdir()] == ["LEDBlinky"]
    assert "cut off" in plan.notes[-1]


def test_list_says_when_a_restore_was_cut_off(isolated_config, tmp_path):
    cfg = _seed_library(tmp_path)
    root, _plan = _back_up(cfg, "emulators", target=tmp_path / "out")
    aside = Path(cfg.emulators_dir).with_name("Emulators.before-restore")
    Path(cfg.emulators_dir).rename(aside)

    listed = CliRunner().invoke(cli, ["backup", "list", "--target", str(tmp_path / "out")], env={"COLUMNS": "400"})
    assert "was cut off" in listed.output and str(aside) in listed.output

    # The folder is missing, but it isn't free to take: its files are next to it.
    refused = CliRunner().invoke(cli, ["backup", "restore", "--backup", str(root), "--apply"], env={"COLUMNS": "400"})
    assert refused.exit_code == 1, refused.output
    assert "was cut off" in refused.output
    assert aside.exists()


def test_interrupted_restore_puts_the_current_folder_back(isolated_config, tmp_path, monkeypatch):
    live, plan = _restore_over_live(tmp_path)
    before = _held(live)
    real_rename, calls = os.rename, []

    def stopped(src, dest):
        calls.append(src)
        if len(calls) == 2:   # the folder in use has its other name right now
            raise KeyboardInterrupt
        return real_rename(src, dest)

    monkeypatch.setattr(os, "rename", stopped)
    with pytest.raises(KeyboardInterrupt):
        backup.apply_restore(plan, overwrite=True)
    assert _held(live) == before
    assert [p.name for p in live.parent.iterdir()] == ["LEDBlinky"]


def test_restore_of_a_linked_component_leaves_the_link(isolated_config, tmp_path):
    live, plan = _restore_over_live(tmp_path)
    real = tmp_path / "other drive" / "LED"
    real.parent.mkdir()
    live.rename(real)
    try:
        os.symlink(str(real), str(live), target_is_directory=True)
    except OSError:
        pytest.skip("links can't be made here")
    backup.apply_restore(plan, overwrite=True)
    assert live.is_symlink()
    assert _held(real) == {Path("Settings.ini"): b"saved", Path("mine.lwax"): b"not in the backup"}
    assert [p.name for p in (*live.parent.iterdir(), *real.parent.iterdir())] == ["LEDBlinky", "LED"]


def test_restore_of_a_link_to_a_drive_replaces_the_files_there(isolated_config, tmp_path, monkeypatch):
    """A drive can't get another name, so nothing can take its place."""
    _live, plan = _restore_over_live(tmp_path)
    drive, restored_to = Path(tmp_path.anchor), []
    monkeypatch.setattr(backup, "_real_folder", lambda _dest: drive)
    monkeypatch.setattr(backup, "_replace_files", lambda _item, dest: restored_to.append(str(dest)))
    backup.apply_restore(plan, overwrite=True)
    assert [_utils.plain_path(folder) for folder in restored_to] == [str(drive)]


@pytest.mark.parametrize("seconds_in_use,works", [(0.2, True), (60, False)])
def test_restore_waits_for_a_folder_in_use_before_it_copies_anything(
        isolated_config, tmp_path, monkeypatch, seconds_in_use, works):
    """The copy can take hours, and a program that keeps a file open makes it useless."""
    live, plan = _restore_over_live(tmp_path)
    before = _held(live)
    clock, copied = [0.0], []
    real_rename, real_copy = os.rename, backup.copy_tree

    def in_use(src, dest):
        if clock[0] < seconds_in_use:
            exc = PermissionError(errno.EACCES, "in use", str(src))
            exc.winerror = 32
            raise exc
        return real_rename(src, dest)

    def copy(src, *args, **kwargs):
        if Path(src) != live:       # those are LEDBlinky's current files, saved first
            copied.append(src)
        return real_copy(src, *args, **kwargs)

    monkeypatch.setattr(backup, "time", SimpleNamespace(
        monotonic=lambda: clock[0], sleep=lambda seconds: clock.__setitem__(0, clock[0] + seconds)))
    monkeypatch.setattr(os, "rename", in_use)
    monkeypatch.setattr(backup, "copy_tree", copy)
    if works:
        assert backup.apply_restore(plan, overwrite=True) == 1
    else:
        with pytest.raises(PermissionError):
            backup.apply_restore(plan, overwrite=True)
        assert _held(live) == before
    assert bool(copied) is works


def test_paths_near_the_windows_limit_can_be_backed_up_and_restored(isolated_config, tmp_path, monkeypatch):
    """".before-restore" makes them too long, unless they start with \\\\?\\ ("//" here)."""
    live = tmp_path / "live" / "LEDBlinky"
    deep = live / "Themes"
    for kind in ("both", "mine"):
        _write_bytes(deep / (kind + "x" * (255 - len(str(deep)) - 1 - len(kind))), kind.encode())
    cfg = Config(ledblinky_dir=str(live))
    save_config(cfg)
    if os.name != "nt":
        def limited(real):
            def call(*paths, **kwargs):
                for path in paths:
                    if isinstance(path, (str, Path)) and len(str(path)) > 259 and not str(path).startswith("//"):
                        raise FileNotFoundError(errno.ENOENT, "The system cannot find the path specified", str(path))
                return real(*paths, **kwargs)
            return call

        for module in (_utils, backup):
            monkeypatch.setattr(module, "long_path", lambda path: "//" + os.path.abspath(path).lstrip("/"))
            monkeypatch.setattr(module, "plain_path", lambda text: text.replace("//", "/"))
        for name in ("stat", "lstat", "scandir", "mkdir", "rename", "replace", "chmod", "utime"):
            monkeypatch.setattr(os, name, limited(getattr(os, name)))
        monkeypatch.setattr(shutil, "copy2", limited(shutil.copy2))

    root, plan = _back_up(cfg, "ledblinky", target=tmp_path / "a folder with a longer name than the live one has")
    assert plan.problems == []
    (mine,) = deep.glob("mine*")
    (saved,) = (root / "LEDBlinky" / "Themes").glob("mine*")
    os.unlink(_utils.long_path(saved))
    (both,) = deep.glob("both*")
    both.write_text("changed")

    assert apply_restore(plan_restore(root), overwrite=True) == 1
    assert _held(live) == {both.relative_to(live): b"both", mine.relative_to(live): b"mine"}
    assert [p.name for p in live.parent.iterdir()] == ["LEDBlinky"]


def test_files_to_move_by_hand_get_no_other_advice(isolated_config, tmp_path):
    """The backup has a file where a folder is now, so another restore can't help."""
    cfg = _seed_library(tmp_path)
    emulators = Path(cfg.emulators_dir)
    _touch(emulators / "saves", "one file")
    root, _plan = _back_up(cfg, "emulators", target=tmp_path / "out")
    (emulators / "saves").unlink()
    _touch(emulators / "saves" / "slot1.sav", "mine")

    result = CliRunner().invoke(cli, ["backup", "restore", "--backup", str(root), "--overwrite", "--apply"],
                                env={"COLUMNS": "400"})
    assert result.exit_code == 1, result.output
    aside = emulators.with_name("Emulators.before-restore")
    assert (aside / "saves" / "slot1.sav").read_text() == "mine"
    assert str(aside) in result.output and "Move what you need" in result.output
    assert "was cut off" not in result.output and "The rest of it" not in result.output


def test_files_to_move_by_hand_hide_no_file_that_failed(isolated_config, tmp_path, monkeypatch):
    live, plan = _restore_over_live(tmp_path)
    live.rename(live.with_name("LEDBlinky.before-restore"))
    live.mkdir()
    _write_bytes(live.with_name("LEDBlinky.before-restore") / "Themes", b"a file of mine")
    _write_bytes(tmp_path / "backup" / "LEDBlinky" / "Themes" / "a.lwax", b"a folder in the backup")
    real_copy2 = shutil.copy2

    def unreadable(src, dest, **kwargs):
        if Path(src).name == "a.lwax":
            raise PermissionError(errno.EACCES, "Access is denied")
        return real_copy2(src, dest, **kwargs)
    monkeypatch.setattr(shutil, "copy2", unreadable)
    with pytest.raises(backup.MoveByHand, match="(?s)Move what you need.*a.lwax: Access is denied"):
        apply_restore(plan, overwrite=True)


def test_a_server_that_is_off_stops_only_its_own_part(isolated_config, tmp_path, monkeypatch):
    """Python 3.8 can't follow a path to one."""
    cfg, _hyperspin = _cabinet(tmp_path)
    cfg.roms_dir, real = str(tmp_path / "nas" / "ROMs"), os.path.realpath

    def realpath(path, **kwargs):
        if isinstance(path, str) and "nas" in Path(path).parts:     # Path.resolve() can, and hands over a Path
            raise FileNotFoundError(errno.ENOENT, "The network path was not found", str(path))
        return real(path, **kwargs)
    monkeypatch.setattr(os.path, "realpath", realpath)
    _root, plan = _back_up(cfg)
    assert [p.split(":")[0] for p in plan.problems] == ["roms"]
    assert "hyperspin-app" in [i.component for i in plan.items]


def test_restore_leaves_a_linked_folder_linked(isolated_config, tmp_path):
    live, plan = _restore_over_live(tmp_path)
    _write_bytes(tmp_path / "backup" / "LEDBlinky" / "Themes" / "a.lwax", b"saved")
    real = tmp_path / "other drive"
    _write_bytes(real / "a.lwax", b"current")
    _write_bytes(real / "b.lwax", b"only here")
    try:
        os.symlink(str(real), str(live / "Themes"), target_is_directory=True)
    except OSError:
        pytest.skip("links can't be made here")
    backup.apply_restore(plan, overwrite=True)
    assert (live / "Themes").is_symlink()
    assert _held(real) == {Path("a.lwax"): b"saved", Path("b.lwax"): b"only here"}
    assert (live / "mine.lwax").exists()


@pytest.mark.parametrize("there,drive_is_gone", [(False, False), (False, True), (True, False)])
def test_one_unreadable_file_in_a_backup(isolated_config, tmp_path, monkeypatch, there, drive_is_gone):
    """Nothing is half replaced, but on a new PC the rest comes back."""
    live, plan = _restore_over_live(tmp_path)
    _write_bytes(tmp_path / "backup" / "LEDBlinky" / "bad.lwax", b"can't be read")
    if not there:
        shutil.rmtree(live)
    before = _held(live)
    real_copy = shutil.copy2

    def bad_sector(src, dest, **kwargs):
        if str(src).endswith("bad.lwax"):
            Path(dest).write_bytes(b"can")
            if drive_is_gone:
                os.unlink(src)
            raise OSError(23, "Data error (cyclic redundancy check)", str(src))
        return real_copy(src, dest, **kwargs)

    monkeypatch.setattr(shutil, "copy2", bad_sector)
    with pytest.raises(OSError, match="bad.lwax: Data error") as caught:
        backup.apply_restore(plan, overwrite=True)
    assert isinstance(caught.value, backup.PartlyRestored) is not there
    assert _held(live) == (before if there else {Path("Settings.ini"): b"saved"})
    assert [p.name for p in live.parent.iterdir()] == ["LEDBlinky"]


def test_restore_says_which_parts_are_replaced_when_one_fails(isolated_config, tmp_path, monkeypatch):
    cfg = _seed_library(tmp_path)
    root, _plan = _back_up(cfg, "roms", "databases", "emulators", target=tmp_path / "out")
    (Path(cfg.roms_dir) / "MAME" / "pacman.zip").write_text("newer")
    database = Path(cfg.databases_dir) / "MAME" / "MAME.xml"
    database.write_text("<newer/>")
    real_copy = backup.copy_tree

    def no_databases(src, dest, **kwargs):
        if "Databases" in str(src):
            raise OSError("the backup drive was unplugged")
        return real_copy(src, dest, **kwargs)

    monkeypatch.setattr(backup, "copy_tree", no_databases)
    result = CliRunner().invoke(cli, ["backup", "restore", "--backup", str(root), "--overwrite", "--apply"],
                                env={"COLUMNS": "400"})
    assert result.exit_code == 1, result.output
    assert "Restored 2 component(s): roms, emulators." in result.output
    assert "databases: " in result.output and "Nothing of it was replaced." in result.output
    assert (Path(cfg.roms_dir) / "MAME" / "pacman.zip").read_text() == "rom-bytes"
    assert database.read_text() == "<newer/>"


def test_restore_preview_counts_what_it_replaces_and_keeps(isolated_config, tmp_path):
    cfg = _seed_library(tmp_path)
    root, _plan = _back_up(cfg, "roms", "emulators", target=tmp_path / "out")
    roms = Path(cfg.roms_dir)
    (roms / "MAME" / "pacman.zip").write_text("patched by hand")
    _touch(roms / "MAME" / "galaga.zip")
    args = ["backup", "restore", "--backup", str(root), "--include", "roms", "--overwrite"]

    shown = CliRunner().invoke(cli, args, env={"COLUMNS": "400"})
    assert "roms: replaces 2 file(s), keeps 1 file(s) the backup doesn't have" in shown.output
    assert str(Path("MAME/pacman.zip")) in shown.output

    plan = json.loads(CliRunner().invoke(cli, args + ["--json"]).output)
    assert [(p["component"], p["replaced"], p["changed"], p["kept"]) for p in plan["parts"]] == [("roms", 2, 1, 1)]
    assert plan["not_chosen"] == ["emulators"]
    assert plan["parts"][0]["from"] == str(roms)
    assert (roms / "MAME" / "pacman.zip").read_text() == "patched by hand"


# ─── SpinDoctor's own settings ────────────────────────────────────────────────


def test_restored_settings_keep_folders_that_are_right_now(isolated_config, tmp_path):
    """The drive letters changed since the backup."""
    cfg = _seed_library(tmp_path)
    cfg.ledblinky_dir, cfg.screenscraper_user = str(tmp_path / "old drive" / "LEDBlinky"), "player1"
    save_config(cfg)
    root, _plan = _back_up(cfg, "settings", "roms", target=tmp_path / "out")
    moved = tmp_path / "new drive"
    (tmp_path / "live").rename(moved)
    now = Config()
    now.roms_dir, now.hyperspin_dir = str(moved / "ROMs"), str(moved / "HyperSpin")
    now.emulators_dir = str(moved / "Emulators")
    now.rocketlauncher_dir = str(moved / "RocketLauncher")
    save_config(now)
    Path(cfg.roms_dir).mkdir(parents=True)   # the old one is there again, and it still isn't the one in use

    result = CliRunner().invoke(cli, ["backup", "restore", "--backup", str(root), "--include", "settings",
                                      "--use-current-paths", "--overwrite", "--apply"], env={"COLUMNS": "400"})

    assert result.exit_code == 0, result.output
    after = config.load_config()
    assert (after.roms_dir, after.hyperspin_dir) == (now.roms_dir, now.hyperspin_dir)
    assert after.screenscraper_user == "player1"
    assert after.ledblinky_dir == ""
    assert f"roms_dir stays {now.roms_dir}" in result.output
    assert "ledblinky_dir is left empty" in result.output

    # With the backup's folders, one set since then stays too: the backup has none to put there.
    apply_restore(plan_restore(root, ["settings"]), overwrite=True)
    after = config.load_config()
    assert (after.roms_dir, after.rocketlauncher_dir) == (cfg.roms_dir, now.rocketlauncher_dir)


def test_restored_settings_take_folders_the_restore_brings_back(isolated_config, tmp_path):
    cfg = _seed_library(tmp_path)
    root, _plan = _back_up(cfg, "settings", "roms", target=tmp_path / "out")
    shutil.rmtree(tmp_path / "live")
    save_config(Config())
    os.utime(isolated_config / "config.json", (1, 1))

    apply_restore(plan_restore(root))

    after = config.load_config()
    assert (after.roms_dir, after.hyperspin_dir) == (cfg.roms_dir, "")
    assert (Path(cfg.roms_dir) / "MAME" / "pacman.zip").exists()


def test_restored_settings_dont_name_a_folder_that_couldnt_be_restored(isolated_config, tmp_path, monkeypatch):
    cfg = _seed_library(tmp_path)
    root, _plan = _back_up(cfg, "roms", "settings", target=tmp_path / "out")
    manifest = json.loads((root / "manifest.json").read_text())
    manifest["items"].sort(key=lambda item: item["component"] != "settings")
    (root / "manifest.json").write_text(json.dumps(manifest))
    shutil.rmtree(tmp_path / "live")
    save_config(Config())

    def unplugged(*_args, **_kwargs):
        raise OSError("the backup drive was unplugged")
    monkeypatch.setattr(backup, "copy_tree", unplugged)
    with pytest.raises(OSError, match="unplugged"):
        apply_restore(plan_restore(root), overwrite=True)
    assert config.load_config().roms_dir == ""


def test_full_restore_isnt_stopped_by_spindoctors_own_settings(isolated_config, tmp_path):
    """They always exist, so it could never be done without Overwrite."""
    cfg = _seed_library(tmp_path)
    _touch(isolated_config / "favorites.json", "old")
    _touch(isolated_config / "tags.json", "saved")
    root, _plan = _back_up(cfg, "roms", "settings", target=tmp_path / "out")
    shutil.rmtree(cfg.roms_dir)
    (isolated_config / "favorites.json").write_text("added since the backup")
    os.utime(isolated_config / "favorites.json", (4e9, 4e9))
    (isolated_config / "tags.json").unlink()

    plan = plan_restore(root)
    assert apply_restore(plan) == 2

    assert (isolated_config / "favorites.json").read_text() == "added since the backup"
    assert (isolated_config / "tags.json").read_text() == "saved"
    assert any("favorites.json" in note and "newer" in note for note in plan.notes)


def test_a_restore_that_replaces_folders_can_keep_newer_settings(isolated_config, tmp_path):
    """Favorites added since the backup would be gone, and a restore keeps no copy of them."""
    cfg = _seed_library(tmp_path)
    _touch(isolated_config / "favorites.json", "old")
    root, _plan = _back_up(cfg, "databases", "settings", target=tmp_path / "out")
    database = Path(cfg.hyperspin_dir) / "Databases" / "MAME" / "MAME.xml"
    for path in (database, isolated_config / "favorites.json"):
        path.write_text("changed since the backup")
        os.utime(path, (4e9, 4e9))
    args = ["backup", "restore", "--backup", str(root), "--overwrite"]

    plan = json.loads(CliRunner().invoke(cli, args + ["--keep-newer", "--json"]).output)
    assert plan["newer_settings"] == ["favorites.json"]
    assert {p["component"]: (p["changed"], p["newer"]) for p in plan["parts"]} == {"databases": (1, 0), "settings": (0, 1)}
    replacing = json.loads(CliRunner().invoke(cli, args + ["--json"]).output)
    assert replacing["newer_settings"] == ["favorites.json"]    # they can be named before you choose
    assert replacing["parts"][-1]["changed"] == 1

    result = CliRunner().invoke(cli, args + ["--keep-newer", "--apply"])
    assert result.exit_code == 0, result.output
    assert database.read_text() == "<menu/>"
    assert (isolated_config / "favorites.json").read_text() == "changed since the backup"


def test_damaged_settings_in_a_backup_dont_replace_yours(isolated_config, tmp_path):
    cfg = _seed_library(tmp_path)
    root, _plan = _back_up(cfg, "settings", target=tmp_path / "out")
    (root / "Settings" / "config.json").write_text("{half")
    with pytest.raises(OSError, match="damaged"):
        apply_restore(plan_restore(root), overwrite=True)
    assert config.load_config().roms_dir == cfg.roms_dir


def test_a_part_deleted_from_a_backup_is_noticed(isolated_config, tmp_path):
    cfg, _hyperspin = _cabinet(tmp_path)
    root, _plan = _back_up(cfg, "roms", "emulators", target=tmp_path / "out")
    assert backup.describe_backup(root)["status"] == "complete"
    shutil.rmtree(root / "Games")
    found = backup.describe_backup(root)
    assert found["status"] == "incomplete"
    assert found["problems"] == ["roms: Games is no longer in the backup"]
    output = CliRunner().invoke(cli, ["backup", "info", "--backup", str(root)]).output
    assert "roms: Games is no longer in the backup" in output


def test_restore_preview_names_what_stops_it_and_what_was_not_chosen(isolated_config, tmp_path):
    cfg, _hyperspin = _cabinet(tmp_path)
    root, _plan = _back_up(cfg, "roms", "emulators", target=tmp_path / "out")
    root = root.rename(Path(cfg.emulators_dir) / root.name)
    output = CliRunner().invoke(cli, ["backup", "restore", "--backup", str(root), "--include", "emulators",
                                      "--overwrite"]).output
    assert "In the backup, but not chosen: roms" in output
    assert "Move the backup to another folder first" in output


def test_a_restore_to_other_folders_names_the_files_with_old_paths(isolated_config, tmp_path):
    """Only the folders moved: HyperSpin and RocketLauncher still look on the old drive."""
    rl = tmp_path / "old" / "RocketLauncher"
    cfg, hyperspin = _cabinet(tmp_path, rocketlauncher_dir=rl)
    _touch(hyperspin / "Settings" / "MAME.ini", f"[exe info]\npath={cfg.emulators_dir}\nrompath={cfg.roms_dir}\n")
    _touch(hyperspin / "Settings" / "Elsewhere.ini", "[exe info]\npath=Z:\\Other\n")
    _touch(rl / "Settings" / "MAME" / "Emulators.ini", f"[ROMS]\nRom_Path={Path(cfg.roms_dir) / 'MAME'}\n")
    root, _plan = _back_up(cfg, "hyperspin-app", "rocketlauncher", "roms", target=tmp_path / "out")
    args = ["backup", "restore", "--backup", str(root), "--overwrite", "--apply"]
    assert "old folder" not in CliRunner().invoke(cli, args).output

    old_roms = cfg.roms_dir
    for key, name in (("hyperspin_dir", "HyperSpin"), ("rocketlauncher_dir", "RocketLauncher"), ("roms_dir", "ROMs")):
        setattr(cfg, key, str(tmp_path / "new" / name))
    save_config(cfg)
    result = CliRunner().invoke(cli, [*args, "--use-current-paths"], env={"COLUMNS": "500"})
    assert result.exit_code == 0, result.output
    settings = tmp_path / "new" / "HyperSpin" / "Settings"
    assert f"{settings / 'MAME.ini'}: 1 path(s), such as {old_roms}" in result.output
    assert str(Path("Settings", "MAME", "Emulators.ini")) + ": 1 path(s)" in result.output
    assert "Elsewhere.ini" not in result.output
    assert old_roms in (settings / "MAME.ini").read_text()
