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
import re
import shutil
import stat
import sys
from contextlib import suppress
from dataclasses import asdict, dataclass, field
from datetime import datetime
from functools import lru_cache
from pathlib import Path
from typing import Callable, Iterable, Iterator, Optional

from ._utils import format_bytes, free_bytes  # noqa: F401 — re-export
from .config import CONFIG_DIR, Config, load_config, refuse_unreadable_config, save_config
from ._utils import copy_tree, dir_size as _dir_size
from ._utils import hash_stream, is_linked, is_within, numbered_path_key, plain_path, unique_path
from ._undo import begin_step, checkpoint, complete_step, finish_undo, undo_entries
from . import fix_paths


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
    # Systems with a ROM folder setting of their own that moves too: {system: new value}.
    rom_path_updates: dict[str, str] = field(default_factory=dict)
    # The record of a run that failed after it had changed something.
    record: Optional[Path] = None
    # What applying the plan moved but couldn't delete from its old place.
    leftovers: list[str] = field(default_factory=list)
    # How many paths in settings files it changed, and the files it couldn't change.
    paths_changed: int = 0
    paths_failed: list[str] = field(default_factory=list)
    # The settings files as they were.
    paths_backup: Optional[Path] = None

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


def target_folder(typed: str) -> Path:
    """The target root the user typed, with ``E:`` and ``E:NewCab`` read as on the root of E:.

    Windows takes ``E:Games`` for a folder inside whichever one is current on that drive.
    """
    return Path(re.sub(r"^([A-Za-z]:)(?![\\/])", r"\1\\", typed.strip().strip('"').strip())).expanduser()


def _on_the_same_drive(src: Path, dest: Path) -> bool:
    """Whether *src* can be renamed to *dest*, which doesn't exist yet."""
    while not dest.exists() and dest != dest.parent:
        dest = dest.parent
    try:
        return os.stat(str(src)).st_dev == os.stat(str(dest)).st_dev
    except OSError:
        return False


def space_needed(plan: "MigrationPlan", keep_source: bool) -> int:
    """How many bytes *plan* writes: a move within one drive only renames the folder."""
    return sum(m.size_bytes for m in plan.moves
               if keep_source or not _on_the_same_drive(Path(m.src), Path(m.dest)))


# ─── planning ─────────────────────────────────────────────────────────────────


def plan_migration(
    config: Config,
    target_root: Path,
    components: list[str],
    systems_filter: Optional[list[str]] = None,
    preserve_names: bool = False,
    keep_source: bool = False,
) -> MigrationPlan:
    """Build a plan to move *components* from *config* paths to *target_root*.

    ``systems_filter`` only applies to the ``roms`` component. Naming every
    system there is the same as naming none. Naming some is only possible for
    a copy (*keep_source*): SpinDoctor looks for every system in ``roms_dir``,
    so the ones moved out of it would disappear.

    A target folder that already holds files refuses the whole plan.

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

    if systems_filter and "roms" in components:
        if _names_every_system(config, systems_filter):
            systems_filter = None
        elif not keep_source:
            plan.refused.append(
                "roms: SpinDoctor looks for every system in one games folder, so the systems you "
                "chose would disappear from it. Choose no systems to move the whole games folder, "
                "or copy the chosen ones instead of moving them."
            )
            return plan

    chosen_subfolders: dict[str, str] = {}  # tracks collisions in preserve mode

    for component in _outer_folders_first(config, components):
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
        if src.resolve() == component_target.resolve():
            plan.skipped.append(f"{component}: already at {component_target}")
            continue
        if is_within(component_target, src):
            plan.skipped.append(f"{component}: destination is inside its source ({src})")
            continue

        if filtered_roms:
            _plan_roms_per_system(plan, src, component_target, systems_filter)
            continue

        if _taken(component_target):
            plan.refused.append(_why_taken(component, component_target))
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

    if plan.refused:
        plan.moves.clear()
        return plan
    _follow_enclosing_moves(plan, config)
    _follow_system_rom_paths(plan, config)
    return plan


def _names_every_system(config: Config, systems: list[str]) -> bool:
    roms = Path(config.roms_dir) if config.roms_dir else None
    if roms is None or not roms.is_dir():
        return False
    there = {p.name.casefold() for p in roms.iterdir() if p.is_dir()}
    return bool(there) and there <= {s.strip().casefold() for s in systems}


def _taken(folder: Path) -> bool:
    return folder.exists() and (not folder.is_dir() or any(folder.iterdir()))


def _why_taken(component: str, folder: Path) -> str:
    reason = f"{component}: {folder} already holds files. "
    for record in reversed(list_manifests()):
        data = _read_record(record)
        if any(is_within(Path(m.get("dest", "")), folder) for m in data.get("moves", [])):
            return reason + (f"They are from this run: {describe_manifest(record)}. Undo that run first: "
                             f"spindoctor migrate --undo {record.name}")
    return reason + "Move them away, or pick another target."


def _outer_folders_first(config: Config, components: list[str]) -> list[str]:
    """Order *components* so a folder is planned before the ones inside it.

    Components that aren't nested keep the order given.
    """
    sources = {
        c: Path(getattr(config, COMPONENT_TO_CONFIG_KEY[c], "") or "")
        for c in components
        if getattr(config, COMPONENT_TO_CONFIG_KEY[c], "")
    }

    def rank(component: str) -> int:
        src = sources.get(component)
        if src is None:
            return 0
        return sum(
            1 for other, other_src in sources.items()
            if other != component and other_src != src
            and (is_within(src, other_src) or _is_written_in(src, other_src))
        )

    return sorted(components, key=rank)


def _is_written_in(path: Path, folder: Path) -> bool:
    return folder in (path, *path.parents)


def _carried(path: Path, moves: list[tuple[Path, Path]]) -> Optional[tuple[int, Path]]:
    """Which of *moves*, (old place, new place) pairs, takes *path* along, and where it is then.

    Links are followed first. But a link in a moved folder leads out of it and still
    moves with it, so after that the paths count as they are written.
    """
    for read in (Path.resolve, Path):
        named = read(Path(os.path.abspath(path)))
        for number, (old, new) in enumerate(moves):
            with suppress(ValueError):
                return number, new / named.relative_to(read(Path(os.path.abspath(old))))
    return None


def _enclosing_move(plan: MigrationPlan, path: Path) -> Optional[tuple[MigrateMove, Path]]:
    """The planned whole-component move that takes *path* along, and where it is then."""
    whole = [m for m in plan.moves if m.config_key]
    found = _carried(path, [(Path(m.src), Path(m.dest)) for m in whole])
    return (whole[found[0]], found[1]) if found else None


def _follow_enclosing_moves(plan: MigrationPlan, config: Config) -> None:
    """Repoint every setting whose folder or file travels inside a move.

    Covers components that weren't selected too: moving HyperSpin takes the
    Emulators folder inside it along either way.
    """
    for name, config_key in {**COMPONENT_TO_CONFIG_KEY, **OTHER_PATH_SETTINGS}.items():
        value = getattr(config, config_key, "") or ""
        if not value or config_key in plan.config_updates:
            continue
        found = _enclosing_move(plan, Path(value))
        if found is None:
            continue
        move, new_path = found
        plan.config_updates[config_key] = str(new_path)
        plan.notes.append(
            f"{name}: inside the {move.component} folder, so it moves with "
            f"it to {new_path}"
        )


def _map_rom_path(value: str, follow) -> str:
    """A ``rom_path`` setting with each of its ``|``-separated folders passed through *follow*."""
    return "|".join(follow(part) for part in value.split("|"))


def _follow_system_rom_paths(plan: MigrationPlan, config: Config) -> None:
    """Repoint each system's own ROM folder setting that lies inside a move."""
    def follow(part: str) -> str:
        folder = Path(part.strip())
        found = _enclosing_move(plan, folder) if folder.is_absolute() else None
        return str(found[1]) if found else part

    for system, override in config.system_overrides.items():
        value = override.get("rom_path") if isinstance(override, dict) else None
        if isinstance(value, str) and value:
            moved = _map_rom_path(value, follow)
            if moved != value:
                plan.rom_path_updates[system] = moved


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
        if _taken(sys_dest):
            plan.refused.append(_why_taken("roms", sys_dest))
            continue
        plan.moves.append(
            MigrateMove(
                component="roms",
                src=str(sys_src),
                dest=str(sys_dest),
                config_key="",
                size_bytes=_dir_size(sys_src),
            )
        )


def stays_behind(plan: MigrationPlan, config: Config) -> list[str]:
    """What the library uses, or has beside it, that *plan* doesn't take along."""
    from .backup import BackupItem, _games_elsewhere

    going = [(Path(m.src), Path(m.dest)) for m in plan.moves]
    found = [f"{COMPONENT_SUBFOLDER[name]}: {folder}" for name, key in COMPONENT_TO_CONFIG_KEY.items()
             for folder in [getattr(config, key)]
             if folder and os.path.exists(folder) and not _carried(Path(folder), going)]
    found += [f"{name}: {value}" for name, key in OTHER_PATH_SETTINGS.items()
              for value in [getattr(config, key)]
              if value and os.path.exists(value) and not _carried(Path(value), going)]
    if config.rocketlauncher_dir:
        known = [*(m.src for m in plan.moves), config.hyperspin_dir]
        found += _games_elsewhere(config, [BackupItem("", folder, "") for folder in known if folder])
    used = [Path(line.split(": ", 1)[1]) for line in found]
    for parent in dict.fromkeys(src.parent for src, _dest in going):
        if parent == parent.parent:
            continue        # a whole drive, with everything else that is on it
        with suppress(OSError):
            others = sorted(p.name for p in parent.iterdir()
                            if not _carried(p, going) and not any(is_within(path, p) for path in used)
                            and p.name.lower() not in _FOLDER_VIEW_FILES)
            if others:
                more = f", and {len(others) - 5} more" if len(others) > 5 else ""
                found.append(f"Also in {parent}: {', '.join(others[:5])}{more}")
    return found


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


def _holds_a_file(place: Path) -> bool:
    """Whether *place* is or holds a file. A folder that can't be read counts as one that does."""
    if not os.path.isdir(place):
        return os.path.lexists(place)
    unreadable: list[OSError] = []
    for folder, dirs, names in os.walk(place, onerror=unreadable.append):
        if names or any(os.path.islink(os.path.join(folder, d)) for d in dirs):
            return True
    return bool(unreadable)


def _put_in_place(src: Path, dest: Path) -> bool:
    """Bring everything at *src* to *dest*; True when it was copied, so *src* is still to be deleted.

    It is renamed where that works, else copied, if there is room, and checked.
    *dest* may already hold files an earlier move couldn't delete. A copy that
    fails is taken away again, which leaves *src* as it was.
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

    # A move that only had to rename the folder was planned without this check.
    needed, free = _dir_size(src, ignore=there_already), free_bytes(dest)
    if needed and 0 < free <= needed:
        close = "Close any program that has a file in it open, or free" if _on_the_same_drive(src, dest) else "Free"
        raise OSError(f"{src} couldn't just be renamed, and there is no room to copy it. That needs "
                      f"{format_bytes(needed)}, and {dest.parent} has {format_bytes(free)} free. "
                      f"{close} up some space, then try again.")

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


# ─── paths in settings files ──────────────────────────────────────────────────


def _spellings(moved: list[tuple[str, str]]) -> list[tuple[str, str]]:
    """*moved* with each old folder as it is written and, where a link leads to it, as it really is.

    A folder that is a link itself moves as one, and what it leads to stays.
    """
    pairs = []
    for old, new in moved:
        written = Path(os.path.abspath(old))
        pairs.append((str(written), os.path.abspath(new)))
        with suppress(OSError, RuntimeError):
            pairs.append((str(written.parent.resolve() / written.name), os.path.abspath(new)))
    return list(dict.fromkeys(pairs))


def paths_to_change(config: Config, moved: list[tuple[str, str]], *, relative: bool = True) -> fix_paths.PathPlan:
    """The paths in settings files that *moved*, (old place, new place) pairs, makes wrong.

    *config* holds the folders from before the move, which may be done or not.
    """
    return fix_paths.plan_paths(config, _spellings(moved), moving=True, relative=relative)


class _PathChanges:
    """Keeps the settings files right while folders move, and the record able to take that back."""

    def __init__(self, plan: MigrationPlan, config: Config):
        """Backs up every file the whole move changes. Raises ``OSError`` when that fails."""
        moves = [(m.src, m.dest) for m in plan.moves]
        whole = paths_to_change(config, moves)
        plan.paths_backup = fix_paths.back_up(whole, config)
        plan.paths_failed = whole.unread
        self._plan, self._config = plan, config
        self._ends_up = fix_paths.path_mapper(_spellings(moves))
        self._kept = {self._ends_up(file) for file in whole.files}

    def follow(self, record: Path, data: dict, *, relative: bool) -> None:
        """Change what names the old places of the finished moves.

        *relative* paths wait until nothing moves any more: the next move can make one right again.
        """
        found = paths_to_change(self._config, _finished(data), relative=relative)
        changes = [change for change in found.changes if self._ends_up(change.file) in self._kept]
        if changes:
            data.setdefault("path_changes", []).extend(change._asdict() for change in changes)
            checkpoint(record, data)
        done, failed = fix_paths.change_files(changes)
        self._plan.paths_changed += done
        self._plan.paths_failed = found.unread + failed


def _finished(data: dict) -> list[tuple[str, str]]:
    return [(m["src"], m["dest"]) for m in data.get("moves", []) if m["dest"] not in data.get("pending", [])]


def _take_back_path_changes(data: dict) -> tuple[int, list[str]]:
    """Give the settings files the values from before the run, wherever those files are now."""
    moves = [(m["src"], m["dest"]) for m in data.get("moves", [])]
    there, back = fix_paths.path_mapper(moves), fix_paths.path_mapper([(new, old) for old, new in moves])

    def places(file: str) -> list[str]:
        return [place for place in dict.fromkeys((there(file), file, back(file))) if os.path.isfile(place)]

    # A value that names two moved folders changed once for each. Whichever of
    # those values the file has now, it goes back to the first.
    entries, first = [], {}
    for entry in data.get("path_changes", []):
        value = (there(entry["file"]), entry.get("line"), entry.get("section"), entry["key"])
        before = first.get(value, {})
        first[value] = dict(entry, old=before["old"] if before.get("new") == entry["old"] else entry["old"])
        entries.append(first[value])
    return fix_paths.change_files(fix_paths.reversed_changes(entries, places))


def _follow_undone_moves(config: Config, data: dict, reverted: list[tuple[str, str]]) -> tuple[int, list[str]]:
    """Make the settings files name where each folder is after an undo, which may not have moved all of them.

    *config* is from before the undo, and *reverted* holds (migrated place, old place) pairs.
    """
    stayed = [(old, new) for old, new in _finished(data) if (new, old) not in reverted]
    found = paths_to_change(config, [*reverted, *stayed])
    try:
        fix_paths.back_up(found, config)
    except OSError as exc:
        return 0, [f"The settings files couldn't be backed up, so they weren't changed: {exc}"] if found.changes else []
    return fix_paths.change_files(found.changes)


def _point_settings_at(plan: MigrationPlan, dest: Path) -> None:
    """Save the plan's new paths that lie in *dest*, which is in place now."""
    updates = {key: path for key, path in plan.config_updates.items() if _is_written_in(Path(path), dest)}
    if not updates and not plan.rom_path_updates:
        return
    cfg = load_config()
    for key, path in updates.items():
        setattr(cfg, key, path)
    for system, moved in plan.rom_path_updates.items():
        override = cfg.system_overrides.get(system) or {}
        now, new = str(override.get("rom_path") or "").split("|"), moved.split("|")
        if len(now) == len(new):
            override["rom_path"] = "|".join(
                path if _is_written_in(Path(path), dest) else old for old, path in zip(now, new))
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

    Each folder is in place, and SpinDoctor's settings and the settings files of
    HyperSpin, RocketLauncher, and LEDBlinky name its new path, before the old
    one is deleted. Files that can't be deleted are listed in ``plan.leftovers``,
    and settings files that can't be changed in ``plan.paths_failed``. Neither
    stops the move.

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
    config = load_config()
    cfg_before = config.to_dict()
    paths = None if keep_source else _PathChanges(plan, config)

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
            if paths:
                paths.follow(manifest_path, data, relative=False)
            if copied:
                leftover = _delete_moved(src, dest)
                if leftover:
                    plan.leftovers.append(leftover)
            if progress_cb:
                progress_cb(move, "done")
        if paths:
            paths.follow(manifest_path, data, relative=True)
    except BaseException as exc:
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
        if isinstance(exc, (Exception, KeyboardInterrupt)) and _moved_nothing(data):
            # A record that undoes nothing would pass for the latest migration.
            with suppress(OSError):
                manifest_path.unlink()
            if plan.paths_backup:
                shutil.rmtree(str(plan.paths_backup), ignore_errors=True)
        else:
            plan.record = manifest_path
            if paths:
                with suppress(Exception):       # what went wrong first is what to report
                    paths.follow(manifest_path, data, relative=True)
        raise

    return manifest_path


# ─── undo ─────────────────────────────────────────────────────────────────────


def undo_migration(manifest_path: Path) -> dict:
    """Reverse the migration described by *manifest_path*.

    For move-mode migrations: moves each dest back to src, and points the
    settings that name something in it at the old place again, in SpinDoctor and
    in the settings files of the other programs. Other settings keep their
    present values. A move that was cut off, or that left files
    behind, can be reversed too, as long as no file differs between the two
    places. For keep-source migrations: deletes each destination tree, but only
    while the source still holds everything in it (the originals may have been
    deleted by hand since, or the copy used).

    Changes nothing and keeps the record when the folder it was all moved to is
    missing, such as on a drive that isn't connected, and when the settings use a
    copy. When only some of what was moved is missing, the rest is undone.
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
        "moved_nothing": _moved_nothing(data),
        "reverted": [],  # (where it was migrated to, where it is again)
        "paths_changed": 0,
        "paths_failed": [],
    }
    completed = set()
    unfinished = set(data.get("pending", []))
    if not keep_source:
        refuse_unreadable_config()
    summary["errors"] += _why_undo_cant_start(data, keep_source)
    if not summary["errors"] and keep_source:
        summary["errors"] += _settings_in_a_copy(data, cfg_before)
    if summary["errors"]:
        return summary
    missing = [] if keep_source else _missing(data)
    summary["errors"] += [
        f"{dest} can't be found, so it wasn't undone. Put it back there and undo again. If it is gone "
        f"for good, delete {manifest_path} once the rest is undone." for dest in missing]
    found = {**data, "moves": [m for m in data.get("moves", []) if m["dest"] not in missing]}
    moves = [MigrateMove(**m) for m in undo_entries(found, "moves", completed, summary["errors"],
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
                summary["reverted"].append((str(dest), str(src)))
            except OSError as e:
                summary["errors"].append(f"Could not remove {dest}: {e}")
    else:
        reverted: list[tuple[Path, Path]] = []
        to_delete: list[tuple[Path, Path]] = []
        config = load_config()
        # First, because a file that is in both places has to be the same in both.
        summary["paths_changed"], summary["paths_failed"] = _take_back_path_changes(data)
        half_back = data.setdefault("half_back", [])    # what an undo was copying when it was cut off

        def note_copying(dest: str, now: bool) -> None:
            half_back[:] = [d for d in half_back if d != dest] + [dest] * now
            checkpoint(manifest_path, data)

        for move in reversed(moves):
            src = Path(move.src)
            dest = Path(move.dest)
            try:
                if dest.exists():
                    if move.dest not in data.setdefault("undoing", []):
                        data["undoing"].append(move.dest)
                        checkpoint(manifest_path, data)
                    if _put_back(src, dest, partial=move.dest in unfinished, cut_off=move.dest in half_back,
                                 copying=lambda now, dest=move.dest: note_copying(dest, now)):
                        to_delete.append((dest, src))
                elif not src.exists():
                    summary["errors"].append(f"Missing during undo: {dest}")
                    continue
                # else it is back already, from an undo that was cut off
                summary["moves_reverted"] += 1
                completed.add(move.dest)
                reverted.append((src, dest))
                summary["reverted"].append((str(dest), str(src)))
            except OSError as e:
                summary["errors"].append(f"Could not undo move {dest} → {src}: {e}")

        try:
            summary["config_restored"] = _restore_reverted_paths(cfg_before, reverted)
        except OSError as e:
            summary["errors"].append(f"Could not restore config: {e}")
            completed.clear()  # so the next undo does this part again
            to_delete.clear()
        changed, failed = _follow_undone_moves(config, data, summary["reverted"])
        summary["paths_changed"] += changed
        summary["paths_failed"] += failed
        for dest, src in to_delete:
            leftover = _delete_moved(dest, src)
            if leftover:
                summary["leftovers"].append(leftover)

    finish_undo(manifest_path, data, "moves", completed, summary["errors"])

    return summary


def _on_a_missing_drive(path: Path) -> bool:
    return bool(path.anchor) and not Path(path.anchor).exists()


def _why_undo_cant_start(data: dict, keep_source: bool) -> list[str]:
    """Why nothing may be undone: the drive or folder everything was migrated to isn't there."""
    moves = data.get("moves", [])
    if keep_source:
        # A copy that was deleted by hand needs no undo.
        missing = [m["dest"] for m in moves if _on_a_missing_drive(Path(m["dest"]))]
    else:
        root = data.get("target_root")
        missing = [root] if moves and root and not os.path.lexists(root) else []
    if not missing:
        return []
    return [f"Nothing was undone, because this can't be found: {', '.join(missing)}. "
            "Connect the drive it is on, or put the files back there, then undo again."]


def _missing(data: dict) -> list[str]:
    """The new places of what is neither there nor back at the old one."""
    started = data.get("pending", []) + data.get("undoing", [])

    def is_missing(src: str, dest: str, size: int) -> bool:
        if _holds_a_file(Path(dest)) or (not size and os.path.lexists(dest)):
            return False
        # Not moved yet, or back already from an undo that was cut off.
        return not os.path.lexists(src) or (dest not in started and _dir_size(Path(src)) != size)

    return [m["dest"] for m in data.get("moves", []) if is_missing(m["src"], m["dest"], m.get("size_bytes", 0))]


def _settings_in_a_copy(data: dict, cfg_before: dict) -> list[str]:
    """What to do about the settings that name something in a copy undo would delete."""
    places = [(Path(m["src"]), Path(m["dest"])) for m in data.get("moves", [])
              if Path(m["src"]).exists() and Path(m["dest"]).exists()]
    current = load_config().to_dict()
    switched = _follow_back(current, cfg_before, places)

    # Systems copied one by one are used through the folder they are in. Any other
    # setting, such as the backup folder, can name that one without using them.
    def without_a_copy(value: str, before: Optional[str]) -> str:
        folders = [Path(part.strip()) for part in value.split("|")]
        holds_one = any(f.is_absolute() and is_within(dest, f) for f in folders for _src, dest in places)
        return (before or "") if holds_one else value

    switched["roms_dir"] = without_a_copy(switched["roms_dir"], cfg_before.get("roms_dir"))
    for system, override in switched["system_overrides"].items():
        if isinstance(override, dict) and isinstance(override.get("rom_path"), str):
            before = (cfg_before.get("system_overrides") or {}).get(system) or {}
            override["rom_path"] = without_a_copy(override["rom_path"], before.get("rom_path"))
    todo = [f'spindoctor config set {key} "{switched[key]}"' for key, value in current.items()
            if isinstance(value, str) and switched[key] != value]
    for system, override in current.get("system_overrides", {}).items():
        back = switched["system_overrides"][system]
        if back != override:
            todo.append(f'spindoctor config system set "{system}" --rom-path "{back.get("rom_path", "")}"')
    if not todo:
        return []
    fixed = next((run for run in reversed(fix_paths.list_records())
                  if any(is_within(Path(new), dest) or is_within(dest, Path(new)) for _src, dest in places
                         for _old, new in _read_record(run).get("paths", []))), None)
    if fixed:
        return ["Nothing was undone, because SpinDoctor is using this copy. Undo this run first, then undo again: "
                f"{describe_manifest(fixed)} (spindoctor fix-paths --undo {fixed.name})"]
    return ["Nothing was undone, because SpinDoctor is using this copy. Switch these settings back to "
            "the originals, in Setup or with these commands, then undo again:"] + todo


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


def _put_back(src: Path, dest: Path, *, partial: bool, cut_off: bool, copying: Callable[[bool], None]) -> bool:
    """Return the files a migration moved from *src* to *dest*; True when *dest* is still to be deleted.

    Either place may hold only part of them, when the move was cut off
    (*partial*), an undo was (*cut_off*), or some couldn't be deleted. What both
    hold has to be the same. *copying* records whether files are on their way:
    only then can half a file at *src* be this undo's, and not the user's own.
    """
    if src.exists() and src.samefile(dest):
        raise FileExistsError(f"{src} is a link to {dest}. Delete the link, then undo again.")
    if os.path.lexists(src):
        for path in _without_a_match(src, dest) if cut_off else ():
            if _same_or_cut_off(dest / path.relative_to(src), path):
                path.unlink()  # dest has all of it
        only_at_dest = _without_a_match(dest, src, _same_or_cut_off if partial else _same_content)
        if not only_at_dest:
            return True
        only_at_src = _without_a_match(src, dest, _same_content)
        if only_at_src:
            raise FileExistsError(
                ("Interrupted operation requires investigation: " if partial else "")
                + f"{src} and {dest} each hold a file the other doesn't, or a different one, such as "
                f"{only_at_src[0]} and {only_at_dest[0]}. Sort those out by hand, then undo again.")
    copying(True)
    try:
        return _put_in_place(dest, src)
    finally:
        copying(False)      # a copy that failed is taken away again


def _follow_back(current: dict, cfg_before: dict, reverted: list[tuple[Path, Path]]) -> dict:
    """*current* settings, with the ones that name something in a *reverted* folder at its old place.

    *reverted* holds (old place, migrated place) pairs. A setting changed since
    the migration follows its folder as well, and one that names another place is
    left alone.
    """
    def follow(value, before):
        if isinstance(value, dict):
            earlier = before if isinstance(before, dict) else {}
            return {key: follow(item, earlier.get(key)) for key, item in value.items()}
        if isinstance(value, list):
            return [follow(item, None) for item in value]
        if not isinstance(value, str) or value == before:
            return value
        if "|" in value:
            earlier = before.split("|") if isinstance(before, str) else []
            parts = value.split("|")
            return "|".join(follow(*pair) for pair in zip(
                parts, earlier if len(earlier) == len(parts) else [None] * len(parts)))
        named = Path(value)
        # A relative path counts only when it is spelled like dest: any other
        # text would be "in" the folder SpinDoctor happens to run from.
        found = _carried(named, [(dest, src) for src, dest in reverted
                                 if named.is_absolute() or _is_written_in(named, dest)])
        if found is None:
            return value
        as_typed = isinstance(before, str) and before and Path(before).resolve() == found[1].resolve()
        return before if as_typed else str(found[1])

    return follow(current, cfg_before)


def _restore_reverted_paths(cfg_before: dict, reverted: list[tuple[Path, Path]]) -> bool:
    """Save the settings :func:`_follow_back` gives. Returns whether any changed."""
    current = load_config().to_dict()
    restored = _follow_back(current, cfg_before, reverted)
    if restored == current:
        return False
    save_config(Config.from_dict(restored))
    return True


def hyperspin_old_paths(hyperspin_dir: str, moved: list[tuple[str, str]]) -> list[str]:
    """HyperSpin's settings files that name a *moved* folder at its old place.

    *moved* holds (old place, new place) pairs, and *hyperspin_dir* is where
    HyperSpin was before the move, or is now. Only reads.
    """
    from .rocketlauncher import _is_in, _read_rl_ini

    if not hyperspin_dir:
        return []
    settings = Path(hyperspin_dir, "Settings")
    for old, new in moved:
        if _is_written_in(settings, Path(old)):
            settings = Path(new, settings.relative_to(old))
            break
    listed = []
    for ini in sorted(settings.glob("*.ini")):
        paths = [value.strip().strip('"') for values in _read_rl_ini(ini).values() for value in values.values()]
        paths = [path for path in paths if path and any(_is_in(path, old) for old, _new in moved)]
        if paths:
            listed.append(f"{ini}: {len(paths)} path(s), such as {paths[0]}")
    return listed


def links_to_old_places(moved: list[tuple[str, str]]) -> list[tuple[str, str]]:
    """Links in the *moved* folders, (old place, new place) pairs, that still lead to an old
    place, and where each should lead now. Only reads."""
    found = []
    folders = [new for _old, new in moved]
    while folders:
        try:
            with os.scandir(folders.pop()) as entries:
                here = list(entries)
        except OSError:
            continue
        for entry in here:
            with suppress(OSError):
                if not is_linked(entry):
                    if entry.is_dir(follow_symlinks=False):
                        folders.append(entry.path)
                    continue
                target = Path(plain_path(os.readlink(entry.path)))
                for old, new in moved:
                    if _is_written_in(target, Path(old)):
                        found.append((entry.path, str(Path(new, target.relative_to(old)))))
                        break
    return found


# ─── RocketLauncher settings that name a moved folder ─────────────────────────


_BY_HAND = "Change these in RocketLauncherUI:"


def find_old_paths(rl_dir: str, moved: list[tuple[str, str]]) -> dict[str, list[str]]:
    """RocketLauncher's settings files that name a *moved* folder at its old place.

    *moved* holds (old place, new place) pairs, and *rl_dir* is where
    RocketLauncher was before the move. Returns ``{what fixes them: files}``.
    Only reads.
    """
    from .rocketlauncher import _is_absolute_path, _read_rl_ini

    def written(path) -> str:
        return os.path.join(os.path.abspath(path), "")

    def resolved(path: str) -> str:
        with suppress(OSError, RuntimeError):
            path = Path(path).resolve()
        return written(path)

    places = [(os.path.normcase(folder), new) for old, new in moved
              for folder in dict.fromkeys((written(old), resolved(old)))]
    connected = lru_cache(maxsize=None)(os.path.exists)

    def spellings(path: str) -> Iterator[str]:
        yield written(path)
        # Following links is slow, and waits for every path on a server that is off.
        if connected(Path(written(path)).anchor):
            yield resolved(path)

    def now_at(path: str) -> str:
        with suppress(OSError, ValueError):  # a value Windows can't read as a path, such as a web address
            for named in spellings(path):
                for old, new in places:
                    if os.path.normcase(named).startswith(old):
                        return str(Path(new, named[len(old):]))
        return path

    def old_paths(ini: Path) -> list[tuple[Path, str]]:
        """(*ini*, path) for each path in it that leads to a folder's old place."""
        found = []
        for values in _read_rl_ini(ini).values():
            for value in values.values():
                for path in (part.strip().strip('"') for part in value.split("|")):
                    if _is_absolute_path(path):
                        if now_at(path) != path:
                            found.append((ini, path))
                    elif "\\" in path or "/" in path:
                        # From the RocketLauncher folder, which may have moved as well.
                        before, now = (os.path.normpath(os.path.join(folder, path.replace("\\", os.sep)))
                                       for folder in (rl_dir, str(rl)))
                        if now_at(before) != now and not os.path.exists(now) and os.path.exists(now_at(before)):
                            found.append((ini, path))
        return found

    if not rl_dir or not Path(now_at(rl_dir)).is_dir():
        return {}
    rl = Path(now_at(rl_dir))
    renamed = fix_paths.path_mapper(moved)
    fix = fix_paths.fix_command(moved) + ' --apply (in the GUI: Migration, "Fix paths") fixes:'
    groups: dict[str, list[str]] = {}

    def add(place: Path, found: list[tuple[Path, str]]) -> None:
        for heading, full in ((fix, True), (_BY_HAND, False)):
            paths = [item for item in found if (renamed(item[1]) != item[1]) is full]
            if paths:
                what = f"{len(paths)} path(s)" if place.is_file() else f"{len({ini for ini, _path in paths})} file(s)"
                groups.setdefault(heading, []).append(f"{place.relative_to(rl)}: {what}, such as {paths[0][1]}")

    settings, modules = rl / "Settings", rl / "Modules" / "PCLauncher"
    for ini in [*sorted(settings.glob("*.ini")), *sorted(settings.glob("*/*.ini")), *sorted(modules.glob("*.ini"))]:
        add(ini, old_paths(ini))
    for folder in sorted(p for p in modules.glob("*") if p.is_dir()):
        add(folder, [item for ini in sorted(folder.glob("*.ini")) for item in old_paths(ini)])
    return groups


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


def list_runs() -> list[Path]:
    """The records of migrations and of ``fix-paths`` runs, oldest first."""
    return sorted(list_manifests() + fix_paths.list_records(),
                  key=lambda path: numbered_path_key(path.with_name(path.name.rsplit("-", 1)[-1])))


def find_latest_manifest() -> Optional[Path]:
    manifests = list_manifests()
    return manifests[-1] if manifests else None


def find_manifest(typed: str) -> Optional[Path]:
    """The record meant by ``latest``, a path, or a bare file name from the list."""
    if typed == "latest":
        return find_latest_manifest()
    return next((p for p in (Path(typed), MIGRATIONS_DIR / typed) if p.is_file()), None)


def _read_record(manifest_path: Path) -> dict:
    try:
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _moved_nothing(data: dict) -> bool:
    """Whether a run failed or was stopped before it changed anything."""
    return all(
        m["dest"] in data.get("pending", []) and os.path.lexists(m["src"])
        and not os.path.lexists(m["dest"]) and Path(m["dest"]).parent.exists()
        for m in data.get("moves", []))


def _listed(names: list[str]) -> str:
    if len(names) < 3:
        return " and ".join(names)
    return ", ".join(names[:-1]) + ", and " + names[-1]


def describe_manifest(manifest_path: Path) -> str:
    """Which run a record is of: when, what, and where to."""
    data = _read_record(manifest_path)
    try:
        when = datetime.strptime(data.get("timestamp", ""), "%Y%m%d_%H%M%S").strftime("%Y-%m-%d %H:%M, ")
    except (TypeError, ValueError):
        when = ""
    if data.get("paths"):
        pairs = [f"{old} to {new}" for old, new in data["paths"]]
        return f"{when}changed paths from {_listed(pairs) if len(pairs) < 3 else f'{pairs[0]} and {len(pairs) - 1} more'}"
    target = data.get("target_root", "")
    verb = "copied" if data.get("keep_source") else "moved"
    if _moved_nothing(data):
        return f"{when}{verb} nothing" + (f" to {target}" if target else "")
    systems = [Path(m["src"]).name for m in data["moves"] if m.get("component") == "roms" and not m.get("config_key")]
    names = list(dict.fromkeys(COMPONENT_SUBFOLDER.get(m.get("component", ""), m["src"])
                               for m in data["moves"] if m.get("config_key") or m.get("component") != "roms"))
    if systems:
        names.append(f"the games of {_listed(systems) if len(systems) <= 3 else f'{len(systems)} systems'}")
    what = _listed(names)
    stopped = " (stopped before it finished)" if data.get("pending") else ""
    return f"{when}{verb} {what} to {target}{stopped}"


# `format_bytes` is re-exported from `spindoctor._utils` via the import
# at the top of this module — see the matching note in `backup.py`.
