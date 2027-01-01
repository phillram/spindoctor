"""Backup and restore a SpinDoctor library.

Copy any combination of the library's top-level directories — ROMs, HyperSpin
Databases, HyperSpin Media, Emulators, RocketLauncher, LEDBlinky — and the
SpinDoctor settings folder (``~/.spindoctor/``) into a dated backup directory
on a different drive. Each backup is self-describing via a ``manifest.json``
that ``restore`` can replay.

Component map:

    roms           → roms_dir                       (subfolder: Games)
    databases      → <hyperspin_dir>/Databases/     (subfolder: HyperSpin/Databases)
    media          → <hyperspin_dir>/Media/         (subfolder: HyperSpin/Media)
    emulators      → emulators_dir                  (subfolder: Emulators)
    rocketlauncher → rocketlauncher_dir             (subfolder: RocketLauncher)
    ledblinky      → ledblinky_dir                  (subfolder: LEDBlinky)
    settings       → ~/.spindoctor/                 (subfolder: Settings)

User-friendly aliases (``games``, ``hyperspin``, ``hs``, ``rl``, ``led``,
``config`` …) are accepted on the command line and resolved to canonical
component names.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import stat
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Iterable, Optional

from ._runtime import EXE_PATH_FILE
from ._utils import copy_tree, dir_size as _dir_size

# Byte-formatting and free-space helpers live in `_utils` so they can
# be shared across backup / migrate / cleanup without three copies of
# the same 6-line loop. Re-exported here so callers like
# `from .backup import format_bytes` keep working unchanged.
from ._utils import format_bytes, free_bytes  # noqa: F401 — re-export
from ._utils import is_within, numbered_path_key, unique_path
from .config import CONFIG_DIR, Config


BACKUP_DIR_PREFIX = "spindoctor-backup-"
MANIFEST_FILENAME = "manifest.json"
MANIFEST_VERSION = 1
# In the settings folder, but true only on this PC right now: the running GUI's
# lock, and where SpinDoctor was last opened from (an old one would send the
# cabinet helpers to the wrong place). Never backed up or restored.
_THIS_PC_ONLY = shutil.ignore_patterns("*.lock", EXE_PATH_FILE)


def sidecar_pattern(path: Path):
    """Match both historical stem backups and LEDBlinky's full-name backups."""
    names = "|".join(re.escape(n) for n in dict.fromkeys((path.stem, path.name)))
    return re.compile(rf"^(?:{names})\.(\d{{8}}_\d{{6}})(?:_(\d+))?\.bak$", re.I)


def find_sidecars(path: Path, config: Optional[Config] = None) -> list[Path]:
    """Discover file backups beside the target and in its configured backup tree."""
    folders = [path.parent]
    if config is not None and config.backup_dir:
        # Mirrors the writers: HyperSpin and LEDBlinky backups are flat,
        # RocketLauncher backups keep the file's folder below its root.
        for attr, component, nested in (("hyperspin_dir", "HyperSpin", False),
                                        ("rocketlauncher_dir", "RocketLauncher", True),
                                        ("ledblinky_dir", "LEDBlinky", False)):
            root = getattr(config, attr, "")
            if root and is_within(path, Path(root)):
                base = Path(config.backup_dir) / component
                if nested:
                    base = base / path.resolve().relative_to(Path(root).resolve()).parent
                folders.append(base)
    pattern = sidecar_pattern(path)
    matches: dict[Path, tuple[str, int]] = {}
    for folder in dict.fromkeys(folders):
        if not folder.is_dir():
            continue
        for candidate in folder.iterdir():
            match = pattern.fullmatch(candidate.name)
            if match and candidate.is_file():
                matches[candidate] = (match.group(1), int(match.group(2) or 1))
    return sorted(matches, key=lambda p: (matches[p], str(p)), reverse=True)


# ─── component definitions ────────────────────────────────────────────────────


@dataclass(frozen=True)
class ComponentSpec:
    """Describes one logical thing that can be backed up/restored.

    ``source_resolver`` returns the on-disk path the component lives at given a
    :class:`Config`. ``subfolder`` is the relative path used inside the backup
    directory (forward-slash separated; converted to a Path on use).
    """
    name: str
    subfolder: str
    description: str
    source_resolver: callable  # type: ignore[assignment]


def _resolve_databases(cfg: Config) -> str:
    return str(cfg.databases_dir) if cfg.hyperspin_dir else ""


def _resolve_media(cfg: Config) -> str:
    return str(cfg.media_dir) if cfg.hyperspin_dir else ""


def _resolve_settings(_cfg: Config) -> str:
    # Always use the canonical SpinDoctor config dir.
    return str(CONFIG_DIR)


COMPONENTS: dict[str, ComponentSpec] = {
    "roms": ComponentSpec(
        name="roms",
        subfolder="Games",
        description="ROM / game files",
        source_resolver=lambda c: c.roms_dir,
    ),
    "databases": ComponentSpec(
        name="databases",
        subfolder="HyperSpin/Databases",
        description="HyperSpin database XMLs",
        source_resolver=_resolve_databases,
    ),
    "media": ComponentSpec(
        name="media",
        subfolder="HyperSpin/Media",
        description="HyperSpin media (wheels, snaps, video, themes)",
        source_resolver=_resolve_media,
    ),
    "emulators": ComponentSpec(
        name="emulators",
        subfolder="Emulators",
        description="Emulator binaries",
        source_resolver=lambda c: c.emulators_dir,
    ),
    "rocketlauncher": ComponentSpec(
        name="rocketlauncher",
        subfolder="RocketLauncher",
        description="RocketLauncher install (settings, modules)",
        source_resolver=lambda c: c.rocketlauncher_dir,
    ),
    "ledblinky": ComponentSpec(
        name="ledblinky",
        subfolder="LEDBlinky",
        description="LEDBlinky install (controls.ini, colors.ini)",
        source_resolver=lambda c: c.ledblinky_dir,
    ),
    "settings": ComponentSpec(
        name="settings",
        subfolder="Settings",
        description="SpinDoctor config & state (~/.spindoctor/)",
        source_resolver=_resolve_settings,
    ),
}

ALL_COMPONENTS = tuple(COMPONENTS.keys())

COMPONENT_ALIASES: dict[str, list[str]] = {
    # single-target aliases
    "games": ["roms"],
    "rom": ["roms"],
    "data": ["databases"],
    "db": ["databases"],
    "databases": ["databases"],
    "emu": ["emulators"],
    "emulator": ["emulators"],
    "rl": ["rocketlauncher"],
    "led": ["ledblinky"],
    "config": ["settings"],
    # composite aliases — expand to multiple canonical components
    "hyperspin": ["databases", "media"],
    "hs": ["databases", "media"],
}


# ─── data classes ─────────────────────────────────────────────────────────────


@dataclass
class BackupItem:
    component: str
    src: str
    dest: str
    size_bytes: int = 0


@dataclass
class BackupPlan:
    backup_root: str
    items: list[BackupItem] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    @property
    def empty(self) -> bool:
        return not self.items

    @property
    def total_bytes(self) -> int:
        return sum(i.size_bytes for i in self.items)


@dataclass
class RestoreItem:
    component: str
    src: str          # path inside the backup
    dest: str         # path on disk to restore to
    size_bytes: int = 0


@dataclass
class RestorePlan:
    backup_root: str
    items: list[RestoreItem] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    @property
    def empty(self) -> bool:
        return not self.items

    @property
    def total_bytes(self) -> int:
        return sum(i.size_bytes for i in self.items)


# ─── component resolution ─────────────────────────────────────────────────────


def normalize_components(values: Iterable[str]) -> list[str]:
    """Resolve user-supplied component names (with aliases) to canonical names.

    Accepts ``"all"`` to expand to every component. Raises ``ValueError`` on
    unknown names. Order is preserved; duplicates collapsed.
    """
    out: list[str] = []
    seen: set[str] = set()

    def _add(canonical: str) -> None:
        if canonical not in seen:
            out.append(canonical)
            seen.add(canonical)

    for raw in values:
        token = (raw or "").strip().lower()
        if not token:
            continue
        if token == "all":
            for c in ALL_COMPONENTS:
                _add(c)
            continue
        if token in COMPONENTS:
            _add(token)
            continue
        expanded = COMPONENT_ALIASES.get(token)
        if expanded is None:
            raise ValueError(
                f"Unknown component '{raw}'. Valid: "
                f"{', '.join(ALL_COMPONENTS)}, all, "
                f"{', '.join(sorted(COMPONENT_ALIASES))}"
            )
        for c in expanded:
            _add(c)
    return out


# `free_bytes` and `format_bytes` live in `spindoctor._utils` — see the
# import at the top of this module. They used to be defined here as
# part of three copy-paste pairs (backup / migrate / cleanup); the
# shared helper deduplicates them without churning call sites.


# ─── planning ─────────────────────────────────────────────────────────────────


def _new_backup_root(target: Path, label: Optional[str] = None) -> Path:
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    suffix = f"-{label}" if label else ""
    # A second backup started in the same second must not merge into (and
    # overwrite the manifest of) the first one's folder.
    return unique_path(target / f"{BACKUP_DIR_PREFIX}{stamp}{suffix}")


def plan_backup(
    config: Config,
    target: Path,
    components: list[str],
    *,
    label: Optional[str] = None,
    backup_root: Optional[Path] = None,
) -> BackupPlan:
    """Plan a backup of *components* from *config* paths into *target*.

    Returns a :class:`BackupPlan`. ``label`` (optional) is appended to the
    auto-generated backup folder name. Pass ``backup_root`` to override the
    auto-generated dated folder name entirely (used in tests).
    """
    if backup_root is None:
        backup_root = _new_backup_root(target, label)
    plan = BackupPlan(backup_root=str(backup_root))

    if not components:
        plan.notes.append("No components selected.")
        return plan

    for comp in components:
        spec = COMPONENTS.get(comp)
        if spec is None:
            plan.skipped.append(f"{comp}: unknown component")
            continue
        src_str = spec.source_resolver(config) or ""
        if not src_str:
            plan.skipped.append(
                f"{comp}: not configured ({spec.description})"
            )
            continue
        src = Path(src_str)
        if not src.exists():
            plan.skipped.append(f"{comp}: source does not exist ({src})")
            continue

        dest = backup_root / spec.subfolder
        if is_within(backup_root, src):
            plan.skipped.append(f"{comp}: backup destination is inside its source ({src})")
            continue
        plan.items.append(
            BackupItem(
                component=comp,
                src=str(src),
                dest=str(dest),
                size_bytes=_dir_size(src),
            )
        )

    return plan


# ─── apply backup ─────────────────────────────────────────────────────────────


def apply_backup(
    plan: BackupPlan,
    config: Config,
    *,
    progress_cb=None,
) -> Path:
    """Execute *plan*, writing manifest. Returns the backup root path."""
    backup_root = Path(plan.backup_root)
    for item in plan.items:
        src, dest = Path(item.src), Path(item.dest)
        if is_within(backup_root, src) or is_within(dest, src):
            raise ValueError(f"Backup destination is inside its source: {dest}")
    backup_root.mkdir(parents=True, exist_ok=True)

    completed: list[BackupItem] = []
    current_dest: Optional[Path] = None
    try:
        for item in plan.items:
            if progress_cb:
                progress_cb(item, "start")

            src = Path(item.src)
            dest = Path(item.dest)
            dest.parent.mkdir(parents=True, exist_ok=True)

            if dest.exists():
                # Refuse to overwrite an existing component subfolder — manifests
                # become ambiguous. Caller should choose a different target.
                raise FileExistsError(
                    f"Backup destination already exists: {dest}"
                )

            current_dest = dest
            if src.is_dir():
                copy_tree(src, dest,
                          ignore=_THIS_PC_ONLY if item.component == "settings" else None)
            else:
                shutil.copy2(str(src), str(dest))
            current_dest = None

            completed.append(item)
            if progress_cb:
                progress_cb(item, "done")
    except BaseException:
        # Ctrl+C, OSError (full disk, permissions), or any other failure
        # mid-copy leaves the in-flight component half-written.
        # Sweep it so the backup root only contains whole components.
        if current_dest is not None:
            try:
                if current_dest.is_dir():
                    shutil.rmtree(str(current_dest), ignore_errors=True)
                elif current_dest.exists():
                    current_dest.unlink()
            except OSError:
                pass
        # Persist a manifest for whatever DID complete so `list_backups`
        # can see it and `restore` can replay it. Without this the
        # finished components are invisible (list_backups filters on
        # manifest.json existing) and effectively orphaned.
        if completed:
            try:
                _write_manifest(backup_root, plan, completed, config)
            except OSError as exc:
                import sys
                print(
                    f"WARNING: backup interrupted and manifest could not be written "
                    f"({exc}). The {len(completed)} completed component(s) are in "
                    f"{backup_root} but `spindoctor backup list` will not show them "
                    "and `backup restore` cannot replay them without a manifest.",
                    file=sys.stderr,
                )
        raise

    _write_manifest(backup_root, plan, completed, config)
    return backup_root


# ─── manifest ─────────────────────────────────────────────────────────────────


def _write_manifest(
    backup_root: Path,
    plan: BackupPlan,
    completed: list[BackupItem],
    config: Config,
) -> Path:
    manifest_path = backup_root / MANIFEST_FILENAME
    payload = {
        "version": MANIFEST_VERSION,
        "timestamp": datetime.now().isoformat(timespec="seconds"),
        "backup_root": str(backup_root),
        "items": [asdict(i) for i in completed],
        "config_snapshot": config.to_dict(),
    }
    manifest_path.write_text(
        json.dumps(payload, indent=2), encoding="utf-8"
    )
    return manifest_path


def read_manifest(backup_root: Path) -> dict:
    """Read the manifest from *backup_root*. Raises ``FileNotFoundError`` /
    ``ValueError`` on missing or malformed manifests."""
    manifest_path = backup_root / MANIFEST_FILENAME
    if not manifest_path.exists():
        raise FileNotFoundError(
            f"No manifest at {manifest_path} — not a SpinDoctor backup?"
        )
    try:
        return json.loads(manifest_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as e:
        raise ValueError(f"Malformed manifest at {manifest_path}: {e}") from e


def list_backups(target: Path) -> list[Path]:
    """List backup directories under *target*, sorted oldest→newest."""
    if not target.exists() or not target.is_dir():
        return []
    out: list[Path] = []
    for child in target.iterdir():
        if not child.is_dir():
            continue
        if not child.name.startswith(BACKUP_DIR_PREFIX):
            continue
        if (child / MANIFEST_FILENAME).exists():
            out.append(child)
    return sorted(out, key=numbered_path_key)


# ─── restore ──────────────────────────────────────────────────────────────────


def resolve_snapshot_path(
    backup_root: Path, component: str, recorded_dest: str = "",
) -> Optional[Path]:
    """Locate a component in the selected, possibly relocated backup.

    Version 1 stores canonical subfolders for all known components. Only
    unknown legacy components fall back to their recorded destination.
    An absent unknown destination is not the current working directory.
    """
    spec = COMPONENTS.get(component)
    if spec is not None:
        return backup_root / spec.subfolder
    return Path(recorded_dest) if recorded_dest else None


def plan_restore(
    backup_root: Path,
    components: Optional[list[str]] = None,
    *,
    use_current_config: Optional[Config] = None,
) -> RestorePlan:
    """Plan a restore from *backup_root*.

    ``components`` filters which items to restore (None = all items in the
    manifest). ``use_current_config`` reroutes destinations to the current
    config's paths — useful when the original drive letters have changed since
    the backup was taken. When None, items are restored to the exact paths
    recorded in the manifest.
    """
    manifest = read_manifest(backup_root)
    plan = RestorePlan(backup_root=str(backup_root))

    if components:
        try:
            wanted = set(normalize_components(components))
        except ValueError as e:
            plan.skipped.append(str(e))
            return plan
    else:
        wanted = None

    for raw in manifest.get("items", []):
        item = BackupItem(**raw)
        if wanted is not None and item.component not in wanted:
            continue
        spec = COMPONENTS.get(item.component)
        backup_path = resolve_snapshot_path(backup_root, item.component, item.dest)
        if backup_path is None or not backup_path.exists():
            plan.skipped.append(
                f"{item.component}: missing in backup ({backup_path})"
            )
            continue

        if use_current_config is not None and spec is not None:
            current = spec.source_resolver(use_current_config) or ""
            target_path = current or item.src
        else:
            target_path = item.src

        plan.items.append(
            RestoreItem(
                component=item.component,
                src=str(backup_path),
                dest=str(target_path),
                size_bytes=_dir_size(backup_path),
            )
        )

    if wanted is not None:
        recorded = {raw["component"] for raw in manifest.get("items", [])}
        for missing in sorted(wanted - recorded):
            plan.skipped.append(
                f"{missing}: not present in this backup"
            )

    return plan


def _remove(path: Path) -> None:
    if path.is_dir():
        shutil.rmtree(path)
    else:
        path.unlink(missing_ok=True)


def _freed_by_deleting(path: Path) -> int:
    """Bytes that deleting *path* gives back.

    What a link in it points at stays, and so does a file that has another name
    somewhere else (a hard link).
    """
    freed = 0
    names_left: dict[tuple[int, int], int] = {}
    pending = [str(path)]
    while pending:
        here = pending.pop()
        try:
            info = os.lstat(here)
            if getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                continue
            if stat.S_ISDIR(info.st_mode):
                pending.extend(os.path.join(here, name) for name in os.listdir(here))
                continue
        except OSError:
            continue
        if not stat.S_ISREG(info.st_mode):
            continue
        if info.st_nlink > 1:
            file_id = (info.st_dev, info.st_ino)
            names_left[file_id] = names_left.get(file_id, info.st_nlink) - 1
            if names_left[file_id]:
                continue
        freed += info.st_size
    return freed


def _room_needed(item: RestoreItem) -> int:
    # Files take a little more of a drive than their size.
    return item.size_bytes + item.size_bytes // 100


def restore_shortage(plan: RestorePlan) -> str:
    """Why *plan* can't fit, even once the folders it replaces are deleted; "" when it can."""
    drives: dict[int, list[RestoreItem]] = {}
    for item in plan.items:
        folder = Path(item.dest).parent
        while not folder.exists() and folder != folder.parent:
            folder = folder.parent
        try:
            drives.setdefault(os.stat(folder).st_dev, []).append(item)
        except OSError:
            continue  # a drive that isn't there: the restore itself says so
    for items in drives.values():
        free = free_bytes(Path(items[0].dest).parent)
        # 0 also means the free space isn't known. Trying is safe then: the
        # current folder is kept until the backup is in place.
        if not free or sum(_room_needed(item) for item in items) <= free:
            continue
        for item in items:
            freed = 0 if item.component == "settings" else _freed_by_deleting(Path(item.dest))
            if free + freed < _room_needed(item):
                return (
                    f"Not enough room to restore {item.component}: it needs "
                    f"{format_bytes(_room_needed(item))}, and there would be only "
                    f"{format_bytes(free + freed)} for it"
                    + (f", even after deleting {item.dest}" if freed else "")
                    + ". Free some space on that drive, or restore fewer components."
                )
            free += freed - _room_needed(item)
    return ""


def apply_restore(
    plan: RestorePlan,
    *,
    overwrite: bool = False,
    progress_cb=None,
) -> int:
    """Execute *plan*. Returns the number of components restored.

    By default refuses to clobber an existing destination that is non-empty;
    pass ``overwrite=True`` to replace it. The current folder is moved aside
    first and comes back if the restore fails; it is deleted once the backup is
    in place (listed in ``plan.notes`` if that fails). Only a drive without room
    for both has it deleted before, and a backup that can't fit even then is
    refused before anything is touched. Settings are merged instead, preserving
    the running application's directory and live locks.
    """
    for item in plan.items:
        src, dest = Path(item.src), Path(item.dest)
        if not src.exists():
            raise FileNotFoundError(f"Restore source no longer exists: {src}")
        if is_within(src, dest) or is_within(dest, src):
            raise ValueError(f"Restore source and destination overlap: {src} and {dest}")
    shortage = restore_shortage(plan)
    if shortage:
        raise ValueError(f"{shortage} Nothing was changed.")
    restored = 0
    for item in plan.items:
        if progress_cb:
            progress_cb(item, "start")

        src = Path(item.src)
        dest = Path(item.dest)

        if item.component == "settings" and src.is_dir() and dest.is_dir() and overwrite:
            # The running GUI holds gui.lock open. Never remove its directory,
            # and never copy a lock from an older backup over the live lock.
            copy_tree(src, dest, dirs_exist_ok=True, ignore=_THIS_PC_ONLY)
            restored += 1
            if progress_cb:
                progress_cb(item, "done")
            continue

        aside: Optional[Path] = None
        if dest.exists():
            is_empty_dir = dest.is_dir() and not any(dest.iterdir())
            if not is_empty_dir:
                if not overwrite:
                    raise FileExistsError(
                        f"Destination already exists (pass --overwrite to "
                        f"replace it): {dest}"
                    )
                # Windows refuses this while a program has a file in it open, so
                # that stops the restore before anything is lost.
                aside = unique_path(dest.with_name(f"{dest.name}.before-restore"))
                dest.rename(aside)
            else:
                # Empty directory — copytree refuses to write into an existing
                # directory, so remove it and let copytree recreate it.
                dest.rmdir()

        try:
            if aside is not None:
                free = free_bytes(dest.parent)
                if free < _room_needed(item) <= free + _freed_by_deleting(aside):
                    # No room for both: the space has to be freed first.
                    _remove(aside)
                    aside = None
            dest.parent.mkdir(parents=True, exist_ok=True)
            if src.is_dir():
                copy_tree(src, dest,
                          ignore=_THIS_PC_ONLY if item.component == "settings" else None)
            else:
                shutil.copy2(str(src), str(dest))
        except BaseException:
            if aside is not None:
                _remove(dest)
                aside.rename(dest)
            raise
        if aside is not None:
            try:
                _remove(aside)
            except OSError:
                plan.notes.append(
                    f"The previous {item.component} files couldn't all be deleted; "
                    f"delete this folder yourself: {aside}"
                )

        restored += 1
        if progress_cb:
            progress_cb(item, "done")

    return restored
