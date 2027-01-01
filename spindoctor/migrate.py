"""Migrate a SpinDoctor library to a new drive.

Move (or copy) any combination of the library's top-level directories — ROMs,
HyperSpin (databases + media), Emulators, RocketLauncher, LEDBlinky — to a new
location, optionally filtered to specific systems.

Workflow mirrors :mod:`spindoctor.organize`: build a plan, show it, optionally
apply it. Every applied migration writes a JSON manifest under
``~/.spindoctor/migrations/`` that ``--undo`` can reverse.

Components map to config-field paths:

    roms           → roms_dir
    hyperspin      → hyperspin_dir          (Databases + Media live inside)
    emulators      → emulators_dir
    rocketlauncher → rocketlauncher_dir
    ledblinky      → ledblinky_dir

Aliases (``games`` → roms, ``media``/``data``/``databases`` → hyperspin) are
accepted on the command line for convenience.
"""
from __future__ import annotations

import json
import os
import shutil
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Iterable, Optional

from ._utils import format_bytes, free_bytes  # noqa: F401 — re-export
from .config import CONFIG_DIR, Config, load_config, save_config
from ._utils import copy_tree, dir_size as _dir_size
from ._utils import hash_stream, is_within, move_no_replace, numbered_path_key, unique_path
from ._undo import begin_step, checkpoint, complete_step, finish_undo, undo_entries


COMPONENT_TO_CONFIG_KEY: dict[str, str] = {
    "roms": "roms_dir",
    "hyperspin": "hyperspin_dir",
    "emulators": "emulators_dir",
    "rocketlauncher": "rocketlauncher_dir",
    "ledblinky": "ledblinky_dir",
}

# Other settings that often point into a component's folder.
OTHER_PATH_SETTINGS: dict[str, str] = {
    "MAME program": "mame_executable",
    "DemulShooter program": "demulshooter_path",
    "ffmpeg program": "ffmpeg_path",
    "intro videos": "intro_randomizer_dir",
    "startup video": "intro_video_target",
    "output folder": "output_dir",
    "audit exports": "auto_audit_export_dir",
    "backups": "backup_dir",
    "temporary files": "atomic_tmp_dir",
    "test results": "test_results_dir",
}

# User-facing aliases. Map straight to a canonical component name.
COMPONENT_ALIASES: dict[str, str] = {
    "games": "roms",
    "rom": "roms",
    "media": "hyperspin",
    "data": "hyperspin",
    "databases": "hyperspin",
    "hs": "hyperspin",
    "rl": "rocketlauncher",
    "led": "ledblinky",
    "emulator": "emulators",
    "emu": "emulators",
}

# Default subfolder name to create under the target root for each component.
# "Games" rather than "ROMs" because the same folder also holds non-ROM
# titles (PC games, Steam shortcuts, multi-disc folders, etc.).
COMPONENT_SUBFOLDER: dict[str, str] = {
    "roms": "Games",
    "hyperspin": "HyperSpin",
    "emulators": "Emulators",
    "rocketlauncher": "RocketLauncher",
    "ledblinky": "LEDBlinky",
}

ALL_COMPONENTS = tuple(COMPONENT_TO_CONFIG_KEY.keys())

MIGRATIONS_DIR = CONFIG_DIR / "migrations"
MANIFEST_PREFIX = "migrate-"


# ─── data classes ─────────────────────────────────────────────────────────────


@dataclass
class MigrateMove:
    component: str
    src: str
    dest: str
    config_key: str = ""  # set when this move triggers a config field update
    size_bytes: int = 0


@dataclass
class MigrationPlan:
    target_root: str
    moves: list[MigrateMove] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    # Reasons the whole migration is refused; a refused plan has no moves.
    refused: list[str] = field(default_factory=list)
    config_updates: dict[str, str] = field(default_factory=dict)

    @property
    def empty(self) -> bool:
        return not self.moves

    @property
    def total_bytes(self) -> int:
        return sum(m.size_bytes for m in self.moves)


# ─── component / system resolution ────────────────────────────────────────────


def normalize_components(values: Iterable[str]) -> list[str]:
    """Resolve user-supplied component names (with aliases) to canonical names.

    Accepts ``"all"`` to expand to every component. Raises ``ValueError`` on
    unknown names.
    """
    out: list[str] = []
    seen: set[str] = set()
    for raw in values:
        token = (raw or "").strip().lower()
        if not token:
            continue
        if token == "all":
            for c in ALL_COMPONENTS:
                if c not in seen:
                    out.append(c)
                    seen.add(c)
            continue
        canonical = COMPONENT_ALIASES.get(token, token)
        if canonical not in COMPONENT_TO_CONFIG_KEY:
            raise ValueError(
                f"Unknown component '{raw}'. Valid: "
                f"{', '.join(ALL_COMPONENTS)}, all"
            )
        if canonical not in seen:
            out.append(canonical)
            seen.add(canonical)
    return out


def _resolve_subfolder(component: str, src: Path, preserve_names: bool) -> str:
    """Return the subfolder name to use under the target root for *component*."""
    if preserve_names:
        # Use the original top-level folder name. Fall back to the standardized
        # name when the source path is the filesystem root or otherwise has no
        # usable basename.
        name = src.name
        if name:
            return name
    return COMPONENT_SUBFOLDER[component]



# ─── planning ─────────────────────────────────────────────────────────────────


def plan_migration(
    config: Config,
    target_root: Path,
    components: list[str],
    systems_filter: Optional[list[str]] = None,
    preserve_names: bool = False,
) -> MigrationPlan:
    """Build a plan to move *components* from *config* paths to *target_root*.

    ``systems_filter`` only applies to the ``roms`` component: when set, only
    those system subdirectories are moved (the ``roms_dir`` config is left
    pointing at the original location since the library is being split).

    ``preserve_names`` keeps each component's original top-level folder name
    (e.g. ``D:\\MyArcade\\HS`` lands at ``<target>/HS``). Default behavior
    standardizes the subfolder names (``Games``, ``HyperSpin``, ``Emulators``,
    ``RocketLauncher``, ``LEDBlinky``).

    A component whose folder sits inside another one being moved (Emulators,
    RocketLauncher and LEDBlinky inside the HyperSpin folder is a common
    layout) travels with that folder: it gets no move of its own, only a new
    config path.
    """
    plan = MigrationPlan(target_root=str(target_root))

    if not components:
        plan.notes.append("No components selected.")
        return plan

    # NB: do NOT create target_root here — planning must stay side-effect-free
    # so a dry-run (no --apply) never touches disk. apply_migration creates the
    # target tree per move (dest.parent.mkdir) when the plan is committed.

    # A target inside a component's folder splits the cabinet: that folder
    # can't move into itself, so it stays, while everything else would move
    # into a subfolder of it. With HyperSpin at the cabinet root (a common
    # layout), RocketLauncher and the rest would land inside the cabinet they
    # came from. Refuse the whole migration instead of doing half of it.
    for component in components:
        src_str = getattr(config, COMPONENT_TO_CONFIG_KEY[component], "") or ""
        if src_str and Path(src_str).exists() and is_within(target_root, Path(src_str)):
            plan.refused.append(
                f"{component}: the target {target_root} is inside its folder "
                f"({src_str}). Pick a target outside the cabinet."
            )
    if plan.refused:
        return plan

    chosen_subfolders: dict[str, str] = {}  # tracks collisions in preserve mode

    for component in _outer_folders_first(config, components, bool(systems_filter)):
        config_key = COMPONENT_TO_CONFIG_KEY[component]
        src_str = getattr(config, config_key, "") or ""
        if not src_str:
            plan.skipped.append(f"{component}: not configured ({config_key} is empty)")
            continue

        src = Path(src_str)
        if not src.exists():
            plan.skipped.append(f"{component}: source does not exist ({src})")
            continue

        filtered_roms = component == "roms" and bool(systems_filter)
        if not filtered_roms and _enclosing_move(plan, src):
            continue  # moves with the folder it is in; see _follow_enclosing_moves

        sub = _resolve_subfolder(component, src, preserve_names)
        # Two components landing at the same target subfolder is a hard error
        # (only really possible in --preserve-names mode with weird configs).
        clash = next((c for c, s in chosen_subfolders.items() if s == sub), None)
        if clash:
            plan.skipped.append(
                f"{component}: target subfolder '{sub}' would collide with "
                f"'{clash}' — rename one of the source folders or drop "
                f"--preserve-names"
            )
            continue
        chosen_subfolders[component] = sub

        component_target = target_root / sub
        if is_within(component_target, src):
            plan.skipped.append(f"{component}: destination is inside its source ({src})")
            continue

        if filtered_roms:
            _plan_roms_per_system(plan, src, component_target, systems_filter)
            continue

        if component_target.exists() and any(component_target.iterdir()):
            plan.skipped.append(
                f"{component}: target {component_target} already exists and is "
                f"non-empty"
            )
            continue

        if src.resolve() == component_target.resolve():
            plan.skipped.append(f"{component}: already at {component_target}")
            continue

        plan.moves.append(
            MigrateMove(
                component=component,
                src=str(src),
                dest=str(component_target),
                config_key=config_key,
                size_bytes=_dir_size(src),
            )
        )
        plan.config_updates[config_key] = str(component_target)

    _follow_enclosing_moves(plan, config)
    return plan


def _outer_folders_first(
    config: Config, components: list[str], roms_filtered: bool,
) -> list[str]:
    """Order *components* so a folder is planned before the ones inside it.

    Components that aren't nested keep the order given. A ROMs move limited to
    some systems goes first: those folders have to leave before a folder that
    contains ``roms_dir`` moves.
    """
    sources = {
        c: Path(getattr(config, COMPONENT_TO_CONFIG_KEY[c], "") or "")
        for c in components
        if getattr(config, COMPONENT_TO_CONFIG_KEY[c], "")
    }

    def rank(component: str) -> int:
        if component == "roms" and roms_filtered:
            return -1
        src = sources.get(component)
        if src is None:
            return 0
        return sum(
            1 for other, other_src in sources.items()
            if other != component and other_src != src and is_within(src, other_src)
        )

    return sorted(components, key=rank)


def _enclosing_move(plan: MigrationPlan, path: Path) -> Optional[MigrateMove]:
    """The planned whole-component move whose folder is, or contains, *path*."""
    return next(
        (m for m in plan.moves if m.config_key and is_within(path, Path(m.src))), None,
    )


def _follow_enclosing_moves(plan: MigrationPlan, config: Config) -> None:
    """Repoint every setting whose folder or file travels inside a move.

    Covers components that weren't selected too: moving HyperSpin takes the
    Emulators folder inside it along either way.
    """
    for name, config_key in {**COMPONENT_TO_CONFIG_KEY, **OTHER_PATH_SETTINGS}.items():
        value = getattr(config, config_key, "") or ""
        if not value or config_key in plan.config_updates:
            continue
        move = _enclosing_move(plan, Path(value))
        if move is None:
            continue
        relative = Path(value).resolve().relative_to(Path(move.src).resolve())
        new_path = Path(move.dest) / relative
        plan.config_updates[config_key] = str(new_path)
        plan.notes.append(
            f"{name}: inside the {move.component} folder, so it moves with "
            f"it to {new_path}"
        )


def _plan_roms_per_system(
    plan: MigrationPlan,
    roms_dir: Path,
    component_target: Path,
    systems_filter: list[str],
) -> None:
    requested = {s.strip() for s in systems_filter if s.strip()}
    for system in sorted(requested):
        sys_src = roms_dir / system
        if not sys_src.exists() or not sys_src.is_dir():
            plan.skipped.append(f"roms: system '{system}' not found under {roms_dir}")
            continue
        sys_dest = component_target / system
        if is_within(sys_dest, sys_src):
            plan.skipped.append(f"roms: destination is inside its source ({sys_src})")
            continue
        if sys_dest.exists() and any(sys_dest.iterdir()):
            plan.skipped.append(
                f"roms: target {sys_dest} already exists and is non-empty"
            )
            continue
        plan.moves.append(
            MigrateMove(
                component="roms",
                src=str(sys_src),
                dest=str(sys_dest),
                config_key="",  # split mode — don't touch roms_dir
                size_bytes=_dir_size(sys_src),
            )
        )
    plan.notes.append(
        "ROMs: moving individual systems — roms_dir config is unchanged. "
        "Symlink the moved folders back under the original roms_dir if you "
        "want SpinDoctor to keep finding them in one place."
    )


# ─── apply ────────────────────────────────────────────────────────────────────


def _sha1(path: Path, chunk: int = 1024 * 1024) -> str:
    with path.open("rb") as f:
        return hash_stream(f, chunk=chunk)[0]


def _verify_tree(src: Path, dest: Path) -> list[str]:
    """SHA1-compare every file under *dest* against the matching file under
    *src*. Returns a list of mismatches (empty == all good).

    Note: only invoked in ``--keep-source`` flows where *src* still exists.
    """
    errors: list[str] = []
    if dest.is_file():
        try:
            if _sha1(src) != _sha1(dest):
                errors.append(f"hash mismatch: {dest}")
        except OSError as e:
            errors.append(f"could not hash {dest}: {e}")
        return errors
    for s_file in src.rglob("*"):
        if not s_file.is_file():
            continue
        rel = s_file.relative_to(src)
        d_file = dest / rel
        if not d_file.is_file():
            errors.append(f"missing in destination: {rel}")
            continue
        try:
            if _sha1(s_file) != _sha1(d_file):
                errors.append(f"hash mismatch: {rel}")
        except OSError as e:
            errors.append(f"could not hash {rel}: {e}")
    return errors


def apply_migration(
    plan: MigrationPlan,
    *,
    keep_source: bool = False,
    verify: bool = False,
    update_config: bool = True,
    progress_cb=None,
) -> Path:
    """Execute *plan* and write a manifest. Returns the manifest path.

    ``keep_source`` performs a copy (rather than move) and leaves the original
    in place. ``verify`` SHA1-checks every file post-copy (only meaningful with
    ``keep_source=True``; a regular move deletes the source as it goes).

    ``progress_cb`` is invoked as ``progress_cb(move, status)`` with ``status``
    in ``{"start", "done"}``. May be ``None``.
    """
    if plan.empty:
        return _write_manifest(plan, applied=[], config_before={},
                               keep_source=keep_source)

    # Snapshot config so undo can restore exact prior values.
    cfg_before = load_config().to_dict()

    manifest_path = _write_manifest(plan, [], cfg_before, keep_source)
    data = json.loads(manifest_path.read_text(encoding="utf-8"))
    applied: list[MigrateMove] = []
    current_dest: Optional[Path] = None
    current_src: Optional[Path] = None
    try:
        for move in plan.moves:
            if progress_cb:
                progress_cb(move, "start")

            src = Path(move.src)
            dest = Path(move.dest)
            if is_within(dest, src):
                raise ValueError(f"Migration destination is inside its source: {dest}")
            if dest.exists():
                if dest.is_dir() and not any(dest.iterdir()):
                    dest.rmdir()
                else:
                    raise FileExistsError(f"Destination already exists: {dest}")
            dest.parent.mkdir(parents=True, exist_ok=True)

            current_dest = dest
            current_src = src
            entry = asdict(move)
            begin_step(manifest_path, data, "moves", entry)
            if keep_source:
                if src.is_dir():
                    copy_tree(src, dest)
                else:
                    shutil.copy2(str(src), str(dest))
                if verify:
                    errors = _verify_tree(src, dest)
                    if errors:
                        raise RuntimeError(
                            f"Verification failed for {move.component}: "
                            f"{len(errors)} file(s) differ. First: {errors[0]}"
                        )
            else:
                shutil.move(str(src), str(dest))
            current_dest = None
            current_src = None

            applied.append(move)
            complete_step(manifest_path, data, entry)
            if progress_cb:
                progress_cb(move, "done")
    except BaseException:
        # Any failure mid-move — Ctrl+C, OSError (disk full, permissions),
        # or a verify RuntimeError — can leave a half-copied dest and, in
        # move-mode, destroys source folders as it goes. Persist a partial
        # manifest + config updates for whatever DID complete so `migrate
        # --undo` can still reverse it; without this the finished moves are
        # irreversible. (Previously only KeyboardInterrupt was rescued, so an
        # OSError lost the undo manifest entirely — cf. backup.apply_backup,
        # which already caught BaseException.)
        #
        # Best-effort cleanup of the in-flight dest only — never touch already-
        # applied moves (the user may want to keep them) and never touch the
        # src tree (a moved-and-half-deleted source is the one thing worth NOT
        # making worse). Re-raise after cleanup.
        if current_dest is not None and keep_source:
            try:
                if current_dest.is_dir():
                    shutil.rmtree(str(current_dest), ignore_errors=True)
                elif current_dest.exists():
                    current_dest.unlink()
            except OSError:
                pass
        # For non-keep-source moves we deliberately leave whatever
        # partial state shutil.move left behind — recovering it here
        # is more likely to lose data than help. `_ = current_src`
        # silences the unused-name complaint without forcing a refactor.
        _ = current_src
        # Persist a partial manifest for the moves that DID complete
        # so `migrate --undo` can still reverse them. In move-mode the
        # source folders have been destroyed; without a manifest the
        # only path back is rebuilding by hand. Update config for any
        # completed moves too, otherwise the config still points at the
        # (now-empty) old locations.
        if applied:
            try:
                if (
                    update_config
                    and not keep_source
                    and plan.config_updates
                ):
                    applied_dests = [Path(m.dest) for m in applied]
                    cfg = load_config()
                    for key, new_path in plan.config_updates.items():
                        if any(is_within(Path(new_path), dest) for dest in applied_dests):
                            setattr(cfg, key, new_path)
                    save_config(cfg)
            except OSError as exc:
                import sys
                print(
                    f"WARNING: migration interrupted and config could not be updated "
                    f"({exc}). Config paths may still point at old locations — "
                    "run: spindoctor config show  to verify.",
                    file=sys.stderr,
                )
            # The in-flight move and completed moves were recorded before
            # mutation. Do not replace that journal with only completed work.
        raise

    if update_config and not keep_source and plan.config_updates:
        cfg = load_config()
        for key, new_path in plan.config_updates.items():
            setattr(cfg, key, new_path)
        save_config(cfg)

    return manifest_path


# ─── undo ─────────────────────────────────────────────────────────────────────


def undo_migration(manifest_path: Path) -> dict:
    """Reverse the migration described by *manifest_path*.

    For move-mode migrations: moves each dest back to src and restores the
    pre-migration config snapshot. For keep-source migrations: deletes each
    destination tree, but only while the source still holds everything in it
    (the originals may have been deleted by hand since, or the copy used).

    When something can't be put back, only the paths of the folders that did go
    back are restored: the rest still points at files that are where the
    migration put them.
    """
    data = json.loads(manifest_path.read_text(encoding="utf-8"))
    keep_source = bool(data.get("keep_source", False))
    cfg_before = data.get("config_before") or {}

    summary = {
        "moves_reverted": 0,
        "destinations_removed": 0,
        "errors": [],
        "config_restored": False,
    }
    completed = set()
    moves = [MigrateMove(**m) for m in undo_entries(data, "moves", completed, summary["errors"])]

    if keep_source:
        unfinished = set(data.get("pending", []))
        for move in reversed(moves):
            src = Path(move.src)
            dest = Path(move.dest)
            try:
                if dest.exists():
                    reason = _why_keep_copy(src, dest, partial=move.dest in unfinished)
                    if reason:
                        summary["errors"].append(f"Kept {dest}: {reason}")
                        continue
                if dest.is_dir():
                    shutil.rmtree(dest)
                    summary["destinations_removed"] += 1
                elif dest.exists():
                    dest.unlink()
                    summary["destinations_removed"] += 1
                completed.add(move.dest)
            except OSError as e:
                summary["errors"].append(f"Could not remove {dest}: {e}")
    else:
        for move in reversed(moves):
            src = Path(move.src)
            dest = Path(move.dest)
            try:
                if dest.exists():
                    move_no_replace(dest, src)
                    summary["moves_reverted"] += 1
                    completed.add(move.dest)
                else:
                    summary["errors"].append(f"Missing during undo: {dest}")
            except OSError as e:
                summary["errors"].append(f"Could not undo move {dest} → {src}: {e}")

        # Restore config snapshot if we have one.
        if cfg_before and not summary["errors"]:
            try:
                save_config(Config.from_dict(cfg_before))
                summary["config_restored"] = True
            except (OSError, TypeError, ValueError) as e:
                summary["errors"].append(f"Could not restore config: {e}")
        elif cfg_before and completed:
            try:
                summary["config_restored"] = _restore_reverted_paths(
                    cfg_before, [Path(dest) for dest in completed],
                )
            except OSError as e:
                summary["errors"].append(f"Could not restore config: {e}")

    finish_undo(manifest_path, data, "moves", completed, summary["errors"])

    return summary


# Written by the file manager when a folder is only looked at.
_FOLDER_VIEW_FILES = {"thumbs.db", "desktop.ini", ".ds_store"}
# FAT drives keep dates to two seconds.
_COPY_DATE_SLACK = 2.0


def _same_as_original(original: Path, copy: Path) -> bool:
    """Whether *copy* is still what was copied from *original*.

    A copy keeps the size and date, so only files whose dates differ are read.
    """
    try:
        before, after = original.stat(), copy.stat()
        if before.st_size != after.st_size:
            return False
        return (abs(before.st_mtime - after.st_mtime) <= _COPY_DATE_SLACK
                or _sha1(original) == _sha1(copy))
    except OSError:
        return False


def _why_keep_copy(src: Path, dest: Path, *, partial: bool) -> Optional[str]:
    """Why undo must not delete the copy at *dest*, or None when *src* has all of it.

    A *partial* copy was cut off while it was made, so its files only need an
    original, not the same content.
    """
    if not src.exists():
        return f"the original, {src}, is gone, so this may be the only copy."

    def unreadable(exc: OSError) -> None:
        raise exc

    if dest.is_dir():
        copies = [Path(folder) / name for folder, _dirs, names in os.walk(dest, onerror=unreadable)
                  for name in names if name.lower() not in _FOLDER_VIEW_FILES]
        pairs = [(src / copy.relative_to(dest), copy) for copy in copies]
    else:
        pairs = [(src, dest)]
    only_here = [copy for original, copy in pairs
                 if not (original.is_file() if partial else _same_as_original(original, copy))]
    if not only_here:
        return None
    return (f"{len(only_here)} file(s) in it are missing from {src} or differ there, "
            f"such as {only_here[0]}. Delete the copy by hand if you don't need them.")


def _restore_reverted_paths(cfg_before: dict, reverted: list[Path]) -> bool:
    """Put back the folder and program settings that point into *reverted* destinations.

    Those folders are at their old paths again, so a setting still naming the
    destination would leave SpinDoctor without them. Returns whether any changed.
    """
    cfg = load_config()
    changed = False
    for key, before in cfg_before.items():
        current = getattr(cfg, key, None)
        if (
            isinstance(current, str) and isinstance(before, str)
            and before and current != before and Path(current).is_absolute()
            and any(is_within(Path(current), dest) for dest in reverted)
        ):
            setattr(cfg, key, before)
            changed = True
    if changed:
        save_config(cfg)
    return changed


# ─── manifest helpers ─────────────────────────────────────────────────────────


def _write_manifest(
    plan: MigrationPlan,
    applied: list[MigrateMove],
    config_before: dict,
    keep_source: bool,
) -> Path:
    MIGRATIONS_DIR.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    manifest_path = unique_path(MIGRATIONS_DIR / f"{MANIFEST_PREFIX}{stamp}.json")
    payload = {
        "timestamp": stamp,
        "target_root": plan.target_root,
        "keep_source": keep_source,
        "moves": [asdict(m) for m in applied],
        "config_before": config_before,
    }
    checkpoint(manifest_path, payload)
    return manifest_path


def list_manifests() -> list[Path]:
    """Return migration manifests sorted oldest→newest."""
    if not MIGRATIONS_DIR.exists():
        return []
    return sorted(MIGRATIONS_DIR.glob(f"{MANIFEST_PREFIX}*.json"), key=numbered_path_key)


def find_latest_manifest() -> Optional[Path]:
    manifests = list_manifests()
    return manifests[-1] if manifests else None


# `format_bytes` is re-exported from `spindoctor._utils` via the import
# at the top of this module — see the matching note in `backup.py`.
