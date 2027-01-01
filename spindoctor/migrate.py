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
import stat
import sys
from contextlib import suppress
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Iterable, Optional

from ._utils import format_bytes, free_bytes  # noqa: F401 — re-export
from .config import CONFIG_DIR, Config, load_config, refuse_unreadable_config, save_config
from ._utils import copy_tree, dir_size as _dir_size
from ._utils import hash_stream, is_within, numbered_path_key, unique_path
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
    # What applying the plan moved but couldn't delete from its old place.
    leftovers: list[str] = field(default_factory=list)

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


def _files_in(place: Path) -> list[Path]:
    """The files and links in *place*, or *place* itself when it is one."""
    if not place.is_dir():
        return [place] if os.path.lexists(place) else []

    def unreadable(exc: OSError) -> None:
        raise exc

    return [Path(folder) / name for folder, dirs, names in os.walk(place, onerror=unreadable)
            for name in names + [d for d in dirs if os.path.islink(os.path.join(folder, d))]]


def _put_in_place(src: Path, dest: Path) -> bool:
    """Bring everything at *src* to *dest*; True when it was copied, so *src* is still to be deleted.

    It is renamed where that works, else copied and checked. *dest* may already
    hold files an earlier move couldn't delete. A copy that fails is taken away
    again, which leaves *src* as it was.
    """
    if dest.is_dir() and not dest.is_symlink() and not any(dest.iterdir()):
        with suppress(OSError):
            dest.rmdir()
    if not os.path.lexists(dest):
        dest.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.rename(str(src), str(dest))
            return False
        except OSError:
            # Another drive, or a file in it is open.
            if src.is_symlink():
                shutil.move(str(src), str(dest))  # makes the same link there
                return False

    already = set(_files_in(dest))

    def there_already(folder: str, names: list[str]) -> list[str]:
        other = dest / Path(folder).relative_to(src)
        return [name for name in names if other / name in already]

    try:
        if src.is_dir():
            try:
                copy_tree(src, dest, dirs_exist_ok=True, symlinks=True, ignore=there_already)
            except shutil.Error as exc:
                failed = exc.args[0]
                raise OSError(f"{len(failed)} file(s) couldn't be copied, such as {failed[0][0]}: "
                              f"{failed[0][2]}") from exc
        else:
            shutil.copy2(str(src), str(dest))
        differ = _without_a_match(src, dest)
        if differ:
            raise OSError(f"{len(differ)} file(s) changed while they were copied, such as {differ[0]}")
    except BaseException:
        with suppress(OSError):
            for path in _files_in(dest):
                if path not in already:
                    path.unlink()
            if not already:
                shutil.rmtree(str(dest))
        raise
    return True


def _delete_moved(place: Path, now_at: Path) -> Optional[str]:
    """Delete *place*, whose files are all at *now_at* too.

    Goes on past what can't be deleted, and returns a note about that.
    """
    def try_writable(func, path, _exc) -> None:
        # Windows won't delete a read-only file, as copies off a disc often are.
        if os.name == "nt" and func in (os.unlink, os.rmdir):
            with suppress(OSError):
                os.chmod(path, stat.S_IWRITE)
                func(path)

    if place.is_dir() and not place.is_symlink():
        shutil.rmtree(str(place), **{"onexc" if sys.version_info >= (3, 12) else "onerror": try_writable})
    else:
        with suppress(OSError):
            place.unlink()
    if not os.path.lexists(place):
        return None
    left = _files_in(place)
    what = f"{len(left)} file(s) in {place}, such as {left[0]}," if left else f"The empty folder {place}"
    return (f"{what} couldn't be deleted. Everything in it is in {now_at} too, so close "
            f"whatever has it open and delete {place} yourself.")


def _point_settings_at(plan: MigrationPlan, dest: Path) -> None:
    """Save the plan's new paths that lie in *dest*, which is in place now."""
    updates = {key: path for key, path in plan.config_updates.items() if is_within(Path(path), dest)}
    if updates:
        cfg = load_config()
        for key, path in updates.items():
            setattr(cfg, key, path)
        save_config(cfg)


def apply_migration(
    plan: MigrationPlan,
    *,
    keep_source: bool = False,
    verify: bool = False,
    update_config: bool = True,
    progress_cb=None,
) -> Path:
    """Execute *plan* and write a manifest. Returns the manifest path.

    Each folder is in place, and the settings name its new path, before the old
    one is deleted. Files that can't be deleted are listed in ``plan.leftovers``
    and stop nothing.

    ``keep_source`` performs a copy (rather than move) and leaves the original
    in place. ``verify`` SHA1-checks every file post-copy (only meaningful with
    ``keep_source=True``; a regular move deletes the source as it goes).

    ``progress_cb`` is invoked as ``progress_cb(move, status)`` with ``status``
    in ``{"start", "done"}``. May be ``None``.
    """
    if plan.empty:
        return _write_manifest(plan, applied=[], config_before={},
                               keep_source=keep_source)

    if update_config and not keep_source:
        refuse_unreadable_config()
    # Snapshot config so undo can restore exact prior values.
    cfg_before = load_config().to_dict()

    manifest_path = _write_manifest(plan, [], cfg_before, keep_source)
    data = json.loads(manifest_path.read_text(encoding="utf-8"))
    current_copy: Optional[Path] = None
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

            entry = asdict(move)
            begin_step(manifest_path, data, "moves", entry)
            copied = False
            if keep_source:
                current_copy = dest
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
                current_copy = None
            else:
                copied = _put_in_place(src, dest)

            complete_step(manifest_path, data, entry)
            if update_config and not keep_source:
                _point_settings_at(plan, dest)
            if copied:
                leftover = _delete_moved(src, dest)
                if leftover:
                    plan.leftovers.append(leftover)
            if progress_cb:
                progress_cb(move, "done")
    except BaseException:
        # Any failure — Ctrl+C, OSError (disk full, permissions), or a verify
        # RuntimeError. The moves that completed are in the manifest and the
        # settings already, so `migrate --undo` can reverse them, and a move cut
        # off has cleaned up after itself. Only the copy being made is left to
        # clear: never touch finished moves or the source.
        if current_copy is not None:
            try:
                if current_copy.is_dir():
                    shutil.rmtree(str(current_copy), ignore_errors=True)
                elif current_copy.exists():
                    current_copy.unlink()
            except OSError:
                pass
        raise

    return manifest_path


# ─── undo ─────────────────────────────────────────────────────────────────────


def undo_migration(manifest_path: Path) -> dict:
    """Reverse the migration described by *manifest_path*.

    For move-mode migrations: moves each dest back to src, and points the
    settings that name something in it at the old place again. Other settings
    keep their present values. A move that was cut off, or that left files
    behind, can be reversed too, as long as no file differs between the two
    places. For keep-source migrations: deletes each destination tree, but only
    while the source still holds everything in it (the originals may have been
    deleted by hand since, or the copy used).
    """
    data = json.loads(manifest_path.read_text(encoding="utf-8"))
    keep_source = bool(data.get("keep_source", False))
    cfg_before = data.get("config_before") or {}

    summary = {
        "moves_reverted": 0,
        "destinations_removed": 0,
        "errors": [],
        "leftovers": [],
        "config_restored": False,
    }
    completed = set()
    unfinished = set(data.get("pending", []))
    if not keep_source:
        refuse_unreadable_config()
    moves = [MigrateMove(**m) for m in undo_entries(data, "moves", completed, summary["errors"],
                                                    compares=not keep_source)]

    if keep_source:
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
        reverted: list[tuple[Path, Path]] = []
        to_delete: list[tuple[Path, Path]] = []
        for move in reversed(moves):
            src = Path(move.src)
            dest = Path(move.dest)
            try:
                if dest.exists():
                    if _put_back(src, dest, partial=move.dest in unfinished):
                        to_delete.append((dest, src))
                elif not src.exists():
                    summary["errors"].append(f"Missing during undo: {dest}")
                    continue
                # else it is back already, from an undo that was cut off
                summary["moves_reverted"] += 1
                completed.add(move.dest)
                reverted.append((src, dest))
            except OSError as e:
                summary["errors"].append(f"Could not undo move {dest} → {src}: {e}")

        try:
            summary["config_restored"] = _restore_reverted_paths(cfg_before, reverted)
        except OSError as e:
            summary["errors"].append(f"Could not restore config: {e}")
            completed.clear()  # so the next undo does this part again
            to_delete.clear()
        for dest, src in to_delete:
            leftover = _delete_moved(dest, src)
            if leftover:
                summary["leftovers"].append(leftover)

    finish_undo(manifest_path, data, "moves", completed, summary["errors"])

    return summary


# Written by the file manager when a folder is only looked at.
_FOLDER_VIEW_FILES = {"thumbs.db", "desktop.ini", ".ds_store"}
# FAT drives keep dates to two seconds.
_COPY_DATE_SLACK = 2.0


def _same_as_original(original: Path, copy: Path, trust_dates: bool = True) -> bool:
    """Whether *copy* is still what was copied from *original*.

    A copy keeps the size and date, so only files whose dates differ are read
    (every one without *trust_dates*, for files that may not be copies at all).
    """
    try:
        if original.is_symlink() and copy.is_symlink():
            return os.readlink(str(original)) == os.readlink(str(copy))
        before, after = original.stat(), copy.stat()
        if before.st_size != after.st_size or os.path.samestat(before, after):
            return False  # samestat: one file seen through a link, so there is no copy
        return ((trust_dates and abs(before.st_mtime - after.st_mtime) <= _COPY_DATE_SLACK)
                or _sha1(original) == _sha1(copy))
    except OSError:
        return False


def _has_an_original(original: Path, copy: Path) -> bool:
    if original.is_symlink():
        return True
    return original.is_file() and not original.samefile(copy)


def _same_content(original: Path, copy: Path) -> bool:
    return _same_as_original(original, copy, trust_dates=False)


def _same_or_cut_off(original: Path, copy: Path) -> bool:
    """Whether *copy* holds nothing but *original*, or the start of it when the copying was stopped.

    Windows can give a copy its full size first, which leaves zeros at its end.
    """
    if _same_as_original(original, copy):
        return True
    try:
        if original.samefile(copy):
            return False
        with original.open("rb") as whole, copy.open("rb") as part:
            while True:
                piece = part.read(1 << 20)
                if not piece:
                    return True
                expected = whole.read(len(piece))
                if piece != expected:
                    rest = piece[len(os.path.commonprefix([piece, expected])):]
                    while rest and not rest.strip(b"\0"):
                        rest = part.read(1 << 20)
                    return not rest
    except OSError:
        return False


def _without_a_match(tree: Path, other: Path, matches=_same_as_original) -> list[Path]:
    """The files in *tree* that have no match in the same place in *other*."""
    return [path for path in _files_in(tree)
            if path.name.lower() not in _FOLDER_VIEW_FILES
            and not matches(other / path.relative_to(tree), path)]


def _why_keep_copy(src: Path, dest: Path, *, partial: bool) -> Optional[str]:
    """Why undo must not delete the copy at *dest*, or None when *src* has all of it.

    A *partial* copy was cut off while it was made, so its files only need an
    original, not the same content.
    """
    if not src.exists():
        return f"the original, {src}, is gone, so this may be the only copy."
    only_here = _without_a_match(dest, src, _has_an_original if partial else _same_as_original)
    if not only_here:
        return None
    return (f"{len(only_here)} file(s) in it are missing from {src} or differ there, "
            f"such as {only_here[0]}. Delete the copy by hand if you don't need them.")


def _put_back(src: Path, dest: Path, *, partial: bool) -> bool:
    """Return the files a migration moved from *src* to *dest*; True when *dest* is still to be deleted.

    Either place may hold only part of them, when the move was cut off
    (*partial*) or some couldn't be deleted. What both hold has to be the same.
    """
    if src.exists() and src.samefile(dest):
        raise FileExistsError(f"{src} is a link to {dest}. Delete the link, then undo again.")
    if os.path.lexists(src):
        only_at_dest = _without_a_match(dest, src, _same_or_cut_off if partial else _same_content)
        if not only_at_dest:
            return True
        only_at_src = _without_a_match(src, dest, _same_content)
        if only_at_src:
            raise FileExistsError(
                ("Interrupted operation requires investigation: " if partial else "")
                + f"{src} and {dest} each hold a file the other doesn't, or a different one, such as "
                f"{only_at_src[0]} and {only_at_dest[0]}. Sort those out by hand, then undo again.")
    return _put_in_place(dest, src)


def _restore_reverted_paths(cfg_before: dict, reverted: list[tuple[Path, Path]]) -> bool:
    """Point the settings that name something in a *reverted* folder at its old place.

    *reverted* holds (old place, migrated place) pairs. A setting changed since
    the migration follows its folder as well, and one that names another place is
    left alone. Returns whether any changed.
    """
    def follow(value, before):
        if isinstance(value, dict):
            earlier = before if isinstance(before, dict) else {}
            return {key: follow(item, earlier.get(key)) for key, item in value.items()}
        if isinstance(value, list):
            return [follow(item, None) for item in value]
        if not isinstance(value, str) or value == before:
            return value
        named = Path(value)
        for src, dest in reverted:
            # A relative path counts only when it is spelled like dest: any other
            # text would be "in" the folder SpinDoctor happens to run from.
            if (named.is_absolute() or dest in (named, *named.parents)) and is_within(named, dest):
                back = src / named.resolve().relative_to(dest.resolve())
                as_typed = isinstance(before, str) and before and Path(before).resolve() == back.resolve()
                return before if as_typed else str(back)
        return value

    current = load_config().to_dict()
    restored = follow(current, cfg_before)
    if restored == current:
        return False
    save_config(Config.from_dict(restored))
    return True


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
