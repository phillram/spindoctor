"""Backup and restore a SpinDoctor library.

Copy any combination of the library's top-level directories — ROMs, HyperSpin
Databases, HyperSpin Media, HyperSpin itself, Emulators, RocketLauncher,
LEDBlinky — and the SpinDoctor settings folder (``~/.spindoctor/``) into a
dated backup directory on a different drive. Each backup is self-describing via
a ``manifest.json`` that ``restore`` can replay.

Component map:

    roms           → roms_dir                       (subfolder: Games)
    databases      → <hyperspin_dir>/Databases/     (subfolder: HyperSpin/Databases)
    media          → <hyperspin_dir>/Media/         (subfolder: HyperSpin/Media)
    hyperspin-app  → the rest of <hyperspin_dir>    (subfolder: HyperSpin/Program)
    emulators      → emulators_dir                  (subfolder: Emulators)
    rocketlauncher → rocketlauncher_dir             (subfolder: RocketLauncher)
    ledblinky      → ledblinky_dir                  (subfolder: LEDBlinky)
    settings       → ~/.spindoctor/                 (subfolder: Settings)

User-friendly aliases (``games``, ``hyperspin``, ``hs``, ``rl``, ``led``,
``config`` …) are accepted on the command line and resolved to canonical
component names.

A restore never leaves a folder half made. The new copy is built beside it as
``<name>.restoring``; the folder in use is then renamed to
``<name>.before-restore`` and the copy takes its place; last, the files the
backup doesn't have are moved over from ``<name>.before-restore``, and that is
deleted. So nothing in a ``.restoring`` folder is needed, and one called
``.before-restore`` holds files of the user's. Folders that can't be swapped
(SpinDoctor's settings, HyperSpin itself, a folder with linked folders in it, a
drive without room for both) have their files replaced one at a time.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import stat
import sys
import time
from contextlib import suppress
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path
from typing import Iterable, Optional

from . import run_history
from ._runtime import EXE_PATH_FILE
from ._utils import atomic_write_bytes, copy_replace, copy_tree, dir_size as _dir_size

# Byte-formatting and free-space helpers live in `_utils` so they can
# be shared across backup / migrate / cleanup without three copies of
# the same 6-line loop. Re-exported here so callers like
# `from .backup import format_bytes` keep working unchanged.
from ._utils import format_bytes, free_bytes  # noqa: F401 — re-export
from ._utils import ATOMIC_TMP_PREFIX, export_safe_stem, is_linked, is_within, long_path, numbered_path_key
from ._utils import discard, plain_path, same_contents, unique_path
from .config import CONFIG_DIR, CONFIG_FILE, SECRET_SETTINGS, Config


BACKUP_DIR_PREFIX = "spindoctor-backup-"
MANIFEST_FILENAME = "manifest.json"
MANIFEST_VERSION = 1
# In the settings folder, but true only on this PC right now: the running GUI's
# lock, and where SpinDoctor was last opened from (an old one would send the
# cabinet helpers to the wrong place). History is what ran here, and the app is
# writing it during a restore. Never backed up or restored.
_THIS_PC_ONLY = shutil.ignore_patterns("*.lock", EXE_PATH_FILE, run_history.FOLDER)
# At the top of a drive: Windows' own, never part of a library.
_DRIVE_ONLY = ("$recycle.bin", "system volume information", "pagefile.sys", "hiberfil.sys", "swapfile.sys")

HYPERSPIN_APP = "hyperspin-app"
RESTORING = ".restoring"
BEFORE_RESTORE = ".before-restore"
# What a backup can be, as `backup list` shows it.
COMPLETE, INCOMPLETE, UNFINISHED, DAMAGED = "complete", "incomplete", "unfinished", "damaged"
UNCHECKED = "unchecked"
STATUS_NOTES = {
    COMPLETE: "",
    INCOMPLETE: "Some files are missing from it.",
    UNFINISHED: "It was cut off, or is still being made. Only the parts it lists are whole.",
    UNCHECKED: "An older version of SpinDoctor made it, and didn't note whether everything was copied.",
}


def sidecar_pattern(path: Path):
    """Match both historical stem backups and LEDBlinky's full-name backups."""
    names = "|".join(re.escape(n) for n in dict.fromkeys((path.stem, path.name)))
    return re.compile(rf"^(?:{names})\.(\d{{8}}_\d{{6}})(?:_(\d+))?\.bak$", re.I)


def _file_kind(path: Path) -> str:
    """``"xml"`` or ``"ini"``, by how the file starts; ``""`` when that doesn't tell."""
    try:
        with open(path, "rb") as stream:
            start = stream.read(4096)
    except OSError:
        return ""
    # A comment tells nothing: RocketLauncher's tools leave "<!--…-->" in INI files too.
    start = re.sub(rb"^(?:[\s\xef\xbb\xbf\xff\xfe]|<!--.*?-->)+", b"", start.replace(b"\0", b""), flags=re.S)
    if re.match(rb"<[?!A-Za-z]", start):
        return "xml"
    return "ini" if start.startswith((b"[", b";")) else ""


def is_sidecar_of(path: Path, copy: Path) -> bool:
    """Whether *copy* is a ``.bak`` copy of *path*, by its name and contents.

    Many copies leave the extension out, so ``MAME.<date>.bak`` can be of
    ``MAME.xml``, the game list, or of ``MAME.ini``, the wheel's settings."""
    if not sidecar_pattern(path).fullmatch(copy.name):
        return False
    if copy.name.lower().startswith(path.name.lower() + "."):
        return True
    other = {".xml": "ini", ".ini": "xml"}.get(path.suffix.lower())
    return other is None or _file_kind(copy) != other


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

        def inside(*roots: str) -> bool:
            return any(root and is_within(path, Path(root)) for root in roots)

        # Some writers only keep the name of the file's folder: generate-config
        # for the Main Menu, and those that edit an emulator's settings. Not
        # looked at for other files: both HyperSpin and RocketLauncher can have
        # a Settings/MAME.ini.
        databases = str(config.databases_dir) if config.hyperspin_dir else ""
        if inside(config.rocketlauncher_dir, databases):
            folders.append(Path(config.backup_dir) / "RocketLauncher" / path.parent.name)
        if inside(config.emulators_dir) or not inside(config.hyperspin_dir, config.ledblinky_dir):
            folders.append(Path(config.backup_dir) / "Emulators" / path.parent.name)
    pattern = sidecar_pattern(path)
    matches: dict[Path, tuple[str, int]] = {}
    for folder in dict.fromkeys(folders):
        if not folder.is_dir():
            continue
        for candidate in folder.iterdir():
            match = pattern.fullmatch(candidate.name)
            if match and candidate.is_file() and is_sidecar_of(path, candidate):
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


def _resolve_hyperspin_app(cfg: Config) -> str:
    return cfg.hyperspin_dir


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
    HYPERSPIN_APP: ComponentSpec(
        name=HYPERSPIN_APP,
        subfolder="HyperSpin/Program",
        description="HyperSpin itself (HyperSpin.exe, Settings, everything but Databases and Media)",
        source_resolver=_resolve_hyperspin_app,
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
    # Folders in src that aren't copied: they belong to another component.
    without: list[str] = field(default_factory=list)


@dataclass
class BackupPlan:
    backup_root: str
    items: list[BackupItem] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    # Why the backup lacks something it should have: known from the start (a
    # folder that isn't there), or found while copying.
    problems: list[str] = field(default_factory=list)
    # What the library uses that the chosen components don't hold.
    left_out: list[str] = field(default_factory=list)
    label: str = ""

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
    original: str = ""  # where it was when the backup was made


@dataclass
class RestorePlan:
    backup_root: str
    items: list[RestoreItem] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    use_current_paths: bool = False
    status: str = COMPLETE
    problems: list[str] = field(default_factory=list)   # the backup's own
    not_chosen: list[str] = field(default_factory=list)  # in the backup, but not asked for
    # Filled in by apply_restore.
    restored: list[str] = field(default_factory=list)
    failed: list[tuple[str, Exception]] = field(default_factory=list)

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
    # A "/" in it would make a folder in a folder, which no list shows.
    label = re.sub(r"[\x00-\x1f]", "_", label.strip()) if label else ""
    suffix = f"-{export_safe_stem(label)}" if label else ""
    # A second backup started in the same second must not merge into (and
    # overwrite the manifest of) the first one's folder.
    return unique_path(target / f"{BACKUP_DIR_PREFIX}{stamp}{suffix}")


def _key(path) -> str:
    return os.path.normcase(os.path.abspath(path))


def _real_path(path) -> str:
    """``os.path.realpath``. Python 3.8 can't follow a path on a server that is off."""
    try:
        return os.path.realpath(path)
    except OSError:
        return os.path.abspath(path)


def _is_half_copy(name: str) -> bool:
    """Half a file, from a copy that was cut off, or failed and couldn't be deleted."""
    return name.startswith(ATOMIC_TMP_PREFIX) and name.endswith(".tmp")


def not_copied(component: str, without: Iterable[str] = (), links: Optional[dict] = None):
    """An *ignore* for :func:`copy_tree`: what isn't copied of *component*, on
    purpose. *without* names folders it leaves out, also where a link leads to
    one, or into one: *links* then gets that link, and where it leads."""
    without = list(without)
    elsewhere = tuple(os.path.join(os.path.normcase(_real_path(p)), "") for p in without)
    # A link that is itself the folder of a part comes back with that part.
    parts = {os.path.normcase(os.path.join(_real_path(os.path.dirname(p)), os.path.basename(p))) for p in without}

    def is_elsewhere(path: str) -> bool:
        real = str(_real_folder(Path(path)))
        if not os.path.join(os.path.normcase(real), "").startswith(elsewhere) or not os.path.isdir(real):
            return False
        if links is not None and os.path.normcase(path) not in (os.path.normcase(real), *parts):
            links[path] = real
        return True

    def ignore(folder, names):
        skip = set(_THIS_PC_ONLY(folder, names)) if component == "settings" else set()
        skip.update(filter(_is_half_copy, names))
        of_windows = [n for n in names if n.lower() in _DRIVE_ONLY]
        if of_windows or component == HYPERSPIN_APP:
            folder = _real_path(folder)
        if os.path.dirname(folder) == folder:
            skip.update(of_windows)
        if component == HYPERSPIN_APP:
            skip.update(n for n in names if n.lower().startswith(BACKUP_DIR_PREFIX)
                        or is_elsewhere(os.path.join(folder, n)))
        return skip

    return ignore


def _in_other_components(hyperspin: Path, config: Config) -> list[str]:
    """Folders that other components back up, and what cut-off restores of them left."""
    sources = [spec.source_resolver(config) for name, spec in COMPONENTS.items() if name != HYPERSPIN_APP]
    sources = [s for s in sources if s and not is_within(hyperspin, Path(s))]
    return sources + [str(old) for s in sources for suffix in (RESTORING, BEFORE_RESTORE)
                      for old in _leftovers(Path(s), suffix)]


def _games_elsewhere(config: Config, items: list[BackupItem]) -> list[str]:
    """ROM folders RocketLauncher reads, and PC games it starts, that are in no
    component's folder. *items* is what the backup holds."""
    from .rl_rom_paths import _resolve_rom_path, _RomLookup
    from .rocketlauncher import _read_rl_ini

    def real(path) -> str:
        return os.path.join(os.path.normcase(os.path.realpath(path)), "")

    roots = [(real(i.src), [real(p) for p in i.without]) for i in items]
    roots += [(real(source), []) for source in (spec.source_resolver(config) for name, spec in
                                                COMPONENTS.items() if name != HYPERSPIN_APP) if source]
    windows = os.environ.get("SystemRoot", "")

    def elsewhere(folder) -> bool:
        try:
            where = real(folder)
        except (OSError, ValueError):   # not a path: a damaged file
            return False
        if windows and where.startswith(real(windows)):
            return False
        return not any(where.startswith(root) and not where.startswith(tuple(without))
                       for root, without in roots)

    rl_dir = Path(config.rocketlauncher_dir)
    look = _RomLookup(rl_dir)
    wheels: dict[str, list[str]] = {}
    with suppress(OSError):
        names = {p.name if p.is_dir() else p.stem for p in look.settings_dir.iterdir()
                 if p.is_dir() or p.suffix.lower() == ".ini"}
        for name in sorted(names):
            found = look.system(name)
            for element in (found[2][found[1]].get("rom_path", "").split("|") if found else ()):
                folder = _resolve_rom_path(element.strip(), rl_dir) if element.strip() else None
                if folder is not None and elsewhere(folder):
                    wheels.setdefault(str(folder), []).append(name)
    games: set[str] = set()
    module = rl_dir / "Modules" / "PCLauncher"
    for ini in (*module.glob("*.ini"), *module.glob("*/*.ini")):
        for section in _read_rl_ini(ini).values():
            program = (section.get("application") or section.get("applicationpath") or "").strip('"')
            if program and Path(program).is_absolute():
                games.add(str(Path(program).parent))
    return ([f"ROMs of {', '.join(names)}: {folder}" for folder, names in sorted(wheels.items())]
            + [f"PC game: {folder}" for folder in sorted(games) if elsewhere(folder)])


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
    plan = BackupPlan(backup_root=str(backup_root), label=(label or "").strip())

    if not components:
        plan.notes.append("No components selected.")
        return plan

    def miss(problem: str) -> None:
        plan.skipped.append(problem)
        plan.problems.append(problem)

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
        for old in _leftovers(src, BEFORE_RESTORE):
            miss(f"{old}: a restore that was cut off left it, and it can hold files of yours that are "
                 "nowhere else. Restore that part again (in a command, with --overwrite) to put them back, or "
                 "move them yourself, then back up again.")
        if not src.exists():
            miss(f"{comp}: source does not exist ({src})")
            continue

        without: list[str] = []
        if comp == HYPERSPIN_APP:
            without = _in_other_components(src, config)
            if is_within(backup_root, src):
                without.append(str(backup_root))
            plan.left_out += [f"Earlier backups: {folder}" for folder in
                              dict.fromkeys(str(Path(f)) for f in (target, config.backup_dir) if f)
                              if is_within(Path(folder), src) and list_backups(Path(folder))]
        elif is_within(backup_root, src):
            miss(f"{comp}: backup destination is inside its source ({src})")
            continue
        links: dict = {}
        plan.items.append(
            BackupItem(
                component=comp,
                src=str(src),
                dest=str(backup_root / spec.subfolder),
                size_bytes=_dir_size(src, follow_links=True, ignore=not_copied(comp, without, links)),
                without=without,
            )
        )
        plan.left_out += [f"The link {link}, to {real}. That folder belongs to another part. On a new PC, "
                          "make the link again." for link, real in sorted(links.items())]

    chosen = {item.component for item in plan.items}
    if HYPERSPIN_APP not in components and chosen & {"databases", "media"}:
        plan.left_out.insert(0, f"HyperSpin itself (HyperSpin.exe, Settings): {config.hyperspin_dir}. "
                                "It is part of a backup of everything.")
    if "roms" in chosen and config.rocketlauncher_dir:
        # Advice only, from files of any age and make: it never stops a backup.
        with suppress(OSError, ValueError):
            plan.left_out += _games_elsewhere(config, plan.items)
    return plan


# ─── apply backup ─────────────────────────────────────────────────────────────


def _reason(why) -> str:
    """An OS error as it reads without its number and file."""
    return re.sub(r"^\[[^\]]*\] (.*?)(?:: ['\"].*)?$", r"\1", str(why), flags=re.S)


_LEADS_NOWHERE = "this link leads to nothing"


def _files_not_copied(error: shutil.Error) -> list[tuple[str, str]]:
    """What *error*, from :func:`copy_tree`, couldn't copy, and why."""
    def broken_link(path) -> bool:
        return os.path.islink(path) and not os.path.exists(path)

    return [(source, _LEADS_NOWHERE if broken_link(source) else _reason(why))
            for source, _copy, why in error.args[0]]


def _copy_component(item: BackupItem) -> tuple[bool, list[str]]:
    """Copy *item* into the backup, past what can't be read.

    Returns whether anything of it is in the backup, and what isn't."""
    src, dest = Path(item.src), Path(item.dest)
    try:
        dest.parent.mkdir(parents=True, exist_ok=True)
        if src.is_dir():
            copy_tree(src, dest, ignore=not_copied(item.component, item.without), sturdy=True)
        else:
            shutil.copy2(str(src), str(dest))
    except shutil.Error as exc:
        return True, [f"{item.component}: {source}: {why}" for source, why in _files_not_copied(exc)]
    except OSError as exc:
        with suppress(OSError):
            _remove(dest)
        return False, [f"{item.component}: nothing of it was copied: {_reason(exc)}"]
    return True, []


def apply_backup(
    plan: BackupPlan,
    config: Config,
    *,
    progress_cb=None,
) -> Path:
    """Execute *plan*, writing manifest. Returns the backup root path.

    What can't be copied doesn't stop the rest: it is added to
    ``plan.problems``, and the manifest marks the backup incomplete.
    """
    backup_root = Path(plan.backup_root)
    for item in plan.items:
        src, dest = Path(item.src), Path(item.dest)
        if item.component != HYPERSPIN_APP and (is_within(backup_root, src) or is_within(dest, src)):
            raise ValueError(f"Backup destination is inside its source: {dest}")
        if dest.exists():
            # Refuse to overwrite an existing component subfolder — manifests
            # become ambiguous. Caller should choose a different target.
            raise FileExistsError(
                f"Backup destination already exists: {dest}"
            )
    backup_root.mkdir(parents=True, exist_ok=True)

    completed: list[BackupItem] = []
    # From the start, and after each component: a backup that is cut off is
    # then listed as unfinished, and what it has whole can be restored.
    _write_manifest(backup_root, plan, completed, config, UNFINISHED)
    for item in plan.items:
        if progress_cb:
            progress_cb(item, "start")
        try:
            copied, problems = _copy_component(item)
        except BaseException:
            # Ctrl+C: sweep the half-written component so the backup root only
            # contains whole ones.
            with suppress(OSError):
                _remove(Path(item.dest))
            raise
        plan.problems += problems
        if copied:
            completed.append(item)
        _write_manifest(backup_root, plan, completed, config, UNFINISHED)
        if progress_cb:
            progress_cb(item, "done")

    _write_manifest(backup_root, plan, completed, config, INCOMPLETE if plan.problems else COMPLETE)
    return backup_root


# ─── manifest ─────────────────────────────────────────────────────────────────


def _write_manifest(
    backup_root: Path,
    plan: BackupPlan,
    completed: list[BackupItem],
    config: Config,
    status: str,
) -> Path:
    manifest_path = backup_root / MANIFEST_FILENAME

    def record(item: BackupItem) -> dict:
        return {"component": item.component, "src": item.src, "dest": item.dest,
                "size_bytes": item.size_bytes}

    payload = {
        "version": MANIFEST_VERSION,
        "timestamp": datetime.now().isoformat(timespec="seconds"),
        "status": status,
        "label": plan.label,
        "backup_root": str(backup_root),
        "items": [record(i) for i in completed if i.component != HYPERSPIN_APP],
        "problems": plan.problems,
        "left_out": plan.left_out,
        "config_snapshot": {k: v for k, v in config.to_dict().items() if k not in SECRET_SETTINGS},
    }
    for item in completed:
        if item.component == HYPERSPIN_APP:
            # Not among the items: an older SpinDoctor would replace the whole
            # HyperSpin folder with it, and delete Media and Databases.
            payload["hyperspin_app"] = {**record(item), "without": item.without}
    atomic_write_bytes(manifest_path, json.dumps(payload, indent=2).encode("utf-8"))
    return manifest_path


def read_manifest(backup_root: Path) -> dict:
    """Read the manifest from *backup_root*. Raises ``FileNotFoundError`` /
    ``ValueError`` on missing or malformed manifests."""
    manifest_path = backup_root / MANIFEST_FILENAME
    if not manifest_path.exists():
        raise FileNotFoundError(
            f"No manifest at {manifest_path} — not a SpinDoctor backup, or one "
            "that was cut off before it was finished?"
        )
    try:
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
    except ValueError as e:
        raise ValueError(f"Malformed manifest at {manifest_path}: {e}") from e
    items = data.get("items") if isinstance(data, dict) else None
    if not isinstance(items, list) or not all(
            isinstance(i, dict) and isinstance(i.get("component"), str) for i in items):
        raise ValueError(f"Malformed manifest at {manifest_path}: it doesn't say what the backup holds")
    app = data.get("hyperspin_app")
    if isinstance(app, dict):
        items.append({**app, "component": HYPERSPIN_APP})
    for item in items:
        if not isinstance(item.get("size_bytes"), int):
            item["size_bytes"] = 0
    for key in ("problems", "left_out"):
        value = data.get(key)
        data[key] = [str(v) for v in value] if isinstance(value, list) else []
    if data.get("status") not in (COMPLETE, INCOMPLETE, UNFINISHED):
        data["status"] = UNCHECKED   # made before there was one, maybe cut off
    gone = [f"{name}: {COMPONENTS[name].subfolder} is no longer in the backup"
            for name in (item["component"] for item in items)
            if name in COMPONENTS and not (backup_root / COMPONENTS[name].subfolder).exists()]
    if gone:
        data["problems"] = gone + data["problems"]
        if data["status"] != UNFINISHED:
            data["status"] = INCOMPLETE
    return data


def describe_backup(backup_root: Path, config: Optional[Config] = None) -> dict:
    """What a list shows of one backup. One that can't be read is described too.

    With a *config*, ``moved`` has the folders that it names and that are
    another one now."""
    names = backup_root.parts
    first = next((i for i, n in enumerate(names) if n.startswith(BACKUP_DIR_PREFIX)), len(names) - 1)
    name = str(Path(*names[first:]))
    label = re.fullmatch(rf"{re.escape(BACKUP_DIR_PREFIX)}\d{{8}}_\d{{6}}(?:_\d+)?(?:-(.*))?", name, re.S)
    found = {"name": name, "path": str(backup_root), "status": DAMAGED, "status_note": "",
             "label": (label.group(1) or "") if label else "", "timestamp": "", "components": [], "parts": [],
             "moved": [], "size_bytes": 0, "problems": [], "left_out": []}
    try:
        data = read_manifest(backup_root)
    except FileNotFoundError:
        return {**found, "status": UNFINISHED,
                "problems": ["It was cut off before it was finished, so it can't be restored."]}
    except (OSError, ValueError) as exc:
        return {**found, "problems": [str(exc)]}
    if isinstance(data.get("label"), str) and data["label"]:
        found["label"] = data["label"]      # as it was typed: the folder's name can't have every character
    if config is not None:
        places = {i["component"]: COMPONENTS[i["component"]].source_resolver(config)
                  for i in data["items"] if i["component"] in COMPONENTS and i["component"] != "settings"}
        found["moved"] = [{"was": was, "now": now} for was, now in _moved_since(data, config, places)]
    return {**found, "status": data["status"], "status_note": STATUS_NOTES[data["status"]],
            "timestamp": str(data.get("timestamp") or ""),
            "components": [i["component"] for i in data["items"]],
            "parts": [{"component": i["component"], "from": str(i.get("src") or ""), "size_bytes": i["size_bytes"]}
                      for i in data["items"]],
            "size_bytes": sum(i["size_bytes"] for i in data["items"]), "problems": data["problems"],
            "left_out": data["left_out"]}


def list_backups(target: Path) -> list[Path]:
    """List backup directories under *target*, sorted oldest→newest, with those
    that are unfinished or damaged."""
    if not target.exists() or not target.is_dir():
        return []
    out: list[Path] = []
    own = {spec.subfolder.split("/")[0].lower() for spec in COMPONENTS.values()}
    for child in sorted(target.iterdir(), key=numbered_path_key):
        if not child.is_dir():
            continue
        if not child.name.startswith(BACKUP_DIR_PREFIX):
            continue
        if not (child / MANIFEST_FILENAME).exists():
            # A "/" in a label used to put the backup in a folder of its own.
            inner = [m.parent for depth in ("*", "*/*") for m in child.glob(f"{depth}/{MANIFEST_FILENAME}")
                     if m.relative_to(child).parts[0].lower() not in own]
            if inner:
                out += sorted(inner)
                continue
        out.append(child)
    return out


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
    plan = RestorePlan(backup_root=str(backup_root), use_current_paths=use_current_config is not None,
                       status=manifest["status"], problems=manifest["problems"])

    if components:
        try:
            wanted = set(normalize_components(components))
        except ValueError as e:
            plan.skipped.append(str(e))
            return plan
    else:
        wanted = None

    for raw in manifest["items"]:
        item = BackupItem(component=raw["component"], src=str(raw.get("src") or ""),
                          dest=str(raw.get("dest") or ""))
        if wanted is not None and item.component not in wanted:
            plan.not_chosen.append(item.component)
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
                original=item.src,
            )
        )
    # Last: which folders SpinDoctor can use depends on what is restored before.
    plan.items.sort(key=lambda item: item.component == "settings")

    if wanted is not None:
        recorded = {raw["component"] for raw in manifest["items"]}
        for missing in sorted(wanted - recorded):
            plan.skipped.append(
                f"{missing}: not present in this backup"
            )

    return plan


# ─── what a restore would change ──────────────────────────────────────────────


@dataclass
class RestoreEffect:
    """What restoring one component does to the files that are there now."""
    replaced: int = 0
    # Replaced files that aren't the same as the backup's, as paths below the folder.
    changed: list[str] = field(default_factory=list)
    kept: int = 0        # files the backup doesn't have, which stay
    newer: list[str] = field(default_factory=list)  # files that stay because they are newer
    linked: bool = False  # a linked folder is in the way, so the folder can't be swapped


def _same_file(a: os.stat_result, b: os.stat_result) -> bool:
    # FAT drives keep times to two seconds.
    return a.st_size == b.st_size and abs(a.st_mtime - b.st_mtime) <= 2


def _count_files(folder: str) -> int:
    return sum(len(files) for _here, _folders, files in os.walk(folder))


def restore_effect(item: RestoreItem, *, overwrite: bool = True) -> RestoreEffect:
    """Compare *item*'s files in the backup with those where they go."""
    effect = RestoreEffect()
    if os.path.isfile(item.src):
        effect.replaced = int(os.path.isfile(item.dest))
        return effect
    ignore = not_copied(item.component)
    keep_newer = item.component == "settings" and not overwrite
    pending = [(long_path(item.src), long_path(item.dest), "")]
    while pending:
        saved_in, live_in, below = pending.pop()
        try:
            with os.scandir(live_in) as entries:
                live = list(entries)
            with os.scandir(saved_in) as entries:
                saved = {os.path.normcase(e.name): e for e in entries}
        except OSError:
            continue
        skip = ignore(live_in, [e.name for e in live])
        for entry in live:
            if entry.name in skip:
                continue
            twin = saved.get(os.path.normcase(entry.name))
            try:
                is_dir = entry.is_dir()
                if twin is None or is_dir != twin.is_dir():
                    # The rest of HyperSpin's folder is other components'.
                    if item.component != HYPERSPIN_APP or below:
                        effect.kept += _count_files(entry.path) if is_dir else 1
                elif is_dir:
                    effect.linked = effect.linked or is_linked(entry)
                    pending.append((twin.path, entry.path, f"{below}{entry.name}{os.sep}"))
                else:
                    now, was = entry.stat(), twin.stat()
                    if keep_newer and now.st_mtime > was.st_mtime + 2:
                        effect.newer.append(below + entry.name)
                        continue
                    effect.replaced += 1
                    if not _same_file(now, was):
                        effect.changed.append(below + entry.name)
            except OSError:
                effect.replaced += 1
    return effect


# Settings that name a folder or a program on this PC.
_PATH_SETTINGS = tuple(name for name in Config.__dataclass_fields__
                       if name.endswith(("_dir", "_path", "_executable", "_target")))


def _config_to_restore(plan: RestorePlan, item: RestoreItem) -> tuple[Optional[dict], list[str]]:
    """The backup's ``config.json`` with folders that are right on this PC, and
    what was decided about them. None when the file can be copied as it is."""
    try:
        saved = json.loads((Path(item.src) / CONFIG_FILE.name).read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return None, []
    except ValueError as exc:
        raise ValueError(f"{CONFIG_FILE.name} in the backup is damaged: {exc}") from exc
    if not isinstance(saved, dict):
        raise ValueError(f"{CONFIG_FILE.name} in the backup is damaged")
    try:
        current = json.loads((Path(item.dest) / CONFIG_FILE.name).read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        current = {}
    if not isinstance(current, dict):
        current = {}

    tried = [*plan.restored, *(component for component, _exc in plan.failed)]

    def will_exist(path: str) -> bool:
        if os.path.exists(path):
            return True
        for other in plan.items:
            if other.component in tried:
                continue
            if is_within(Path(other.dest), Path(path)):
                return True
            if is_within(Path(path), Path(other.dest)):
                return os.path.exists(os.path.join(other.src, os.path.relpath(path, other.dest)))
        return False

    notes = []
    for name in _PATH_SETTINGS:
        was, now = str(saved.get(name) or ""), str(current.get(name) or "")
        if os.path.normcase(was) == os.path.normcase(now):
            continue
        if now and not was:
            notes.append(f"{name} stays {now} (the backup has none)")
        elif plan.use_current_paths and now:
            notes.append(f"{name} stays {now} (the backup has {was})")
        elif os.path.isabs(was) and not will_exist(was):
            notes.append(f"{name} " + (f"stays {now}" if now else "is left empty")
                         + f": {was}, from the backup, doesn't exist")
        else:
            continue
        saved[name] = now
    return (saved if notes else None), notes


def settings_kept(plan: RestorePlan, *, overwrite: bool = True) -> list[str]:
    """Which of SpinDoctor's folder settings *plan* leaves as they are, and why."""
    for item in plan.items:
        if item.component == "settings" and Path(item.src).is_dir():
            if not overwrite and CONFIG_FILE.name in restore_effect(item, overwrite=False).newer:
                return []
            with suppress(OSError, ValueError):
                return _config_to_restore(plan, item)[1]
    return []


def moved_folders(plan: RestorePlan, config: Config) -> list[str]:
    """Components *plan* restores to another folder than the settings name now."""
    moved = []
    for item in plan.items:
        spec = COMPONENTS.get(item.component)
        current = spec.source_resolver(config) if spec else ""
        if current and _key(current) != _key(item.dest):
            moved.append(f"{item.component}: {item.dest} (the settings have {current})")
    return moved


def folders_since_backup(plan: RestorePlan, config: Config) -> list[tuple[str, str]]:
    """(folder when the backup was made, folder now) for each one that changed since,
    those inside another first."""
    return _moved_since(read_manifest(Path(plan.backup_root)), config,
                        {item.component: item.dest for item in plan.items if item.component != "settings"})


def _moved_since(manifest: dict, config: Config, dests: "dict[str, str]") -> list[tuple[str, str]]:
    """:func:`folders_since_backup`, with the folder of each component now in *dests*."""
    then = manifest.get("config_snapshot")
    places = [(str((then if isinstance(then, dict) else {}).get(key) or ""), getattr(config, key) or "")
              for key in ("roms_dir", "hyperspin_dir", "emulators_dir", "rocketlauncher_dir", "ledblinky_dir")]
    places += [(str(raw.get("src") or ""), dests[raw["component"]])
               for raw in manifest["items"] if raw["component"] in dests]
    return sorted({(old, new) for old, new in places if old and new and _key(old) != _key(new)},
                  key=lambda place: -len(place[0]))


def overlap(item: RestoreItem) -> str:
    """Why *item* can't be restored from where the backup is, or ""."""
    src, dest = Path(item.src), Path(item.dest)
    if item.component == HYPERSPIN_APP or not (is_within(src, dest) or is_within(dest, src)):
        return ""
    return (f"{item.component}: the backup and the folder it restores to overlap ({src} and {dest}). "
            "Move the backup to another folder first.")


def _real_folder(dest: Path) -> Path:
    """Where *dest* leads when it is a link, so that a restore leaves the link."""
    with suppress(OSError):
        info = os.lstat(dest)
        if stat.S_ISLNK(info.st_mode) or (getattr(info, "st_file_attributes", 0)
                                          & stat.FILE_ATTRIBUTE_REPARSE_POINT):
            return Path(_real_path(dest))
    return dest


def _leftovers(dest: Path, suffix: str) -> list[Path]:
    """Folders that a cut-off restore of *dest* left beside it, newest first."""
    dest = _real_folder(dest)
    name = re.compile(re.escape(dest.name) + r"(?:_\d+)?" + re.escape(suffix), re.I)
    try:
        found = [dest.parent / n for n in os.listdir(dest.parent) if name.fullmatch(n)] if dest.name else []
    except OSError:
        return []
    return sorted(found, key=numbered_path_key, reverse=True)


def cut_off_restores(folders: Iterable[str]) -> list[str]:
    """What restores that were cut off left beside any of *folders*, and what to do."""
    found = []
    for dest in (Path(f) for f in dict.fromkeys(folders) if f):
        for old in _leftovers(dest, BEFORE_RESTORE):
            found.append(
                f"A restore of {dest} was cut off. Your files from before it are in {old}"
                + (", and some are only there" if dest.exists() else "")
                + ". Restore that part (in a command, with --overwrite) to put them back. It names any it can't."
            )
        for scratch in _leftovers(dest, RESTORING):
            found.append(
                f"{scratch} is left from a restore that was cut off. Nothing in it is needed: "
                "the next restore of that part deletes it, or you can."
            )
    return found


def configured_folders(config: Config) -> list[str]:
    """Where each component that is swapped as a whole is now."""
    return [spec.source_resolver(config) for name, spec in COMPONENTS.items()
            if name not in (HYPERSPIN_APP, "settings")]


def is_in_the_way(item: RestoreItem) -> bool:
    """Whether restoring *item* replaces something, so it needs ``overwrite``.

    SpinDoctor's own settings are always there and are merged, so they never do."""
    if item.component == "settings":
        return False
    dest = Path(item.dest)
    if item.component == HYPERSPIN_APP:
        return any(os.path.lexists(dest / name) for name in os.listdir(item.src))
    if dest.is_dir():
        return any(dest.iterdir()) or bool(_leftovers(dest, BEFORE_RESTORE))
    return dest.exists() or bool(_leftovers(dest, BEFORE_RESTORE))


# ─── apply restore ────────────────────────────────────────────────────────────


def _remove(path: Path) -> None:
    """Delete a file or a folder, read-only files too. Raises when something stays."""
    def try_writable(func, name, _exc) -> None:
        # Windows won't delete a read-only file, as copies off a disc often are.
        if os.name == "nt" and func in (os.unlink, os.rmdir):
            with suppress(OSError):
                os.chmod(name, stat.S_IWRITE)
                func(name)

    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(long_path(path), **{"onexc" if sys.version_info >= (3, 12) else "onerror": try_writable})
        if os.path.lexists(path):
            raise OSError(f"{path} couldn't all be deleted")
    else:
        path.unlink(missing_ok=True)


def _rename_folder(src: Path, dest: Path, seconds: float = 2.0) -> None:
    """Windows refuses to while a program has a file in it open, and for a
    moment after the files were written, while a virus scanner reads them."""
    until = time.monotonic() + seconds
    while True:
        try:
            os.rename(src, dest)
            return
        except OSError as exc:
            if getattr(exc, "winerror", None) not in (5, 32) or time.monotonic() >= until:
                raise
        time.sleep(0.2)


def _room_needed(item: RestoreItem) -> int:
    # Files take a little more of a drive than their size.
    return item.size_bytes + item.size_bytes // 100


def _half_copies(folder: str) -> list[os.DirEntry]:
    with os.scandir(folder) as entries:
        return [e for e in entries if _is_half_copy(e.name) and e.is_file(follow_symlinks=False)]


def _delete_half_copies(item: RestoreItem) -> None:
    """Delete what a restore that replaced *item*'s files one at a time left when
    it was cut off. It can be as large as the largest file."""
    pending = [(long_path(item.src), long_path(item.dest))]
    while pending:
        here, there = pending.pop()
        with suppress(OSError):
            for half in _half_copies(there):
                discard(half.path)
            with os.scandir(here) as entries:
                pending += [(e.path, os.path.join(there, e.name)) for e in entries if e.is_dir()]


def _room_spared(item: RestoreItem) -> tuple[int, int]:
    """Bytes of *item* that replacing the files one at a time needs no room for,
    and the most that one replaced file gives back only once its copy is made.

    The first is what is the same already or goes to another drive through a
    linked folder, and what the replaced files give back of the room their
    copies take, as does what a cut-off restore left (:func:`_delete_half_copies`).
    A file that has another name somewhere else (a hard link) gives back nothing.
    """
    spared = most = 0
    names_left: dict[tuple[int, int], int] = {}
    try:
        drive = os.stat(item.dest).st_dev
    except OSError:
        return 0, 0
    pending = [(long_path(item.src), long_path(item.dest))]
    while pending:
        here, there = pending.pop()
        try:
            if os.stat(there).st_dev != drive:
                spared += _dir_size(Path(here))
                continue
            spared += sum(half.stat().st_size for half in _half_copies(there))
            with os.scandir(here) as entries:
                saved = list(entries)
        except OSError:
            continue
        for entry in saved:
            place = os.path.join(there, entry.name)
            try:
                if entry.is_dir():
                    pending.append((entry.path, place))
                    continue
                info, new = os.stat(place), entry.stat()
                if _same_file(info, new):
                    spared += info.st_size
                    continue
            except OSError:
                continue
            if info.st_nlink > 1:
                file_id = (info.st_dev, info.st_ino)
                names_left[file_id] = names_left.get(file_id, info.st_nlink) - 1
                if names_left[file_id]:
                    continue
            # No more than the copy takes: a smaller one can be replaced last.
            given_back = min(info.st_size, new.st_size)
            spared += given_back
            most = max(most, given_back)
    return spared, most


def restore_shortage(plan: RestorePlan) -> str:
    """Why *plan* can't fit, even when it replaces files one at a time; "" when it can."""
    drives: dict[int, list[RestoreItem]] = {}
    for item in plan.items:
        folder = _real_folder(Path(item.dest)).parent
        while not folder.exists() and folder != folder.parent:
            folder = folder.parent
        try:
            drives.setdefault(os.stat(folder).st_dev, []).append(item)
        except OSError:
            continue  # a drive that isn't there: the restore itself says so
    for items in drives.values():
        free = free_bytes(_real_folder(Path(items[0].dest)).parent)
        # 0 also means the free space isn't known. Trying is safe then: the
        # current folder is kept until the backup is in place.
        if not free or sum(_room_needed(item) for item in items) <= free:
            continue
        free += sum(_dir_size(scratch) for item in items for scratch in _leftovers(Path(item.dest), RESTORING))
        for item in items:
            spared, most = _room_spared(item)
            # For a moment the largest file is there twice.
            needed = _room_needed(item) + most
            if free + spared < needed:
                return (
                    f"Not enough room to restore {item.component}: it needs "
                    f"{format_bytes(needed)}, and there would be only "
                    f"{format_bytes(free + spared)} for it"
                    + (f", even as it replaces the files in {item.dest}" if spared else "")
                    + ". Free some space on that drive, or restore fewer components."
                )
            free += spared - _room_needed(item)
    return ""


class PartlyRestored(OSError):
    """Some of a component is restored, and some isn't. Any other error means none is."""


class MoveByHand(PartlyRestored):
    """All of it is restored, but files of the user's are left that need a choice."""


def _failures(component: str, failed: list[tuple[str, str]]) -> str:
    some = "; ".join(f"{path}: {_reason(why)}" for path, why in failed[:5])
    more = f"; and {len(failed) - 5} more" if len(failed) > 5 else ""
    return f"{len(failed)} file(s) of {component} couldn't be restored: {some}{more}."


def _replace_file(src: str, dest: str) -> None:
    """:func:`copy_replace`, also over a read-only file, which stays read-only."""
    mode = os.stat(dest).st_mode if os.path.isfile(dest) and not os.access(dest, os.W_OK) else None
    if mode is not None:
        os.chmod(dest, stat.S_IMODE(mode) | stat.S_IWRITE)
    try:
        copy_replace(Path(src), Path(dest))
    finally:
        if mode is not None:
            os.chmod(dest, stat.S_IMODE(mode))


def _replace_files(item: RestoreItem, dest: Path, *, keep_newer: bool = False,
                   leave: tuple = ()) -> list[str]:
    """Put *item*'s files over those in *dest*, each in one step, past what fails.

    Returns the files left alone because they are newer. Raises ``OSError`` at
    the end when some couldn't be replaced. *leave* names files at the top."""
    ignore = not_copied(item.component)
    failed: list[tuple[str, str]] = []
    newer: list[str] = []
    pending = [(item.src, os.fspath(dest), "")]
    while pending:
        here, there, below = pending.pop()
        try:
            os.makedirs(there, exist_ok=True)
            with os.scandir(here) as entries:
                saved = list(entries)
        except OSError as exc:
            failed.append((there, str(exc)))
            continue
        skip = ignore(here, [e.name for e in saved]).union(() if below else leave)
        for entry in saved:
            if entry.name in skip:
                continue
            place = os.path.join(there, entry.name)
            try:
                if entry.is_dir():
                    pending.append((entry.path, place, f"{below}{entry.name}{os.sep}"))
                    continue
                if os.path.exists(place):
                    now, was = os.stat(place), os.stat(entry.path)
                    if _same_file(now, was) and (now.st_mtime == was.st_mtime or same_contents(entry.path, place)):
                        continue
                    if keep_newer and now.st_mtime > was.st_mtime + 2:
                        newer.append(below + entry.name)
                        continue
                _replace_file(entry.path, place)
            except OSError as exc:
                failed.append((place, str(exc)))
    if failed:
        raise PartlyRestored(_failures(item.component, failed))
    return newer


def _restore_settings(plan: RestorePlan, item: RestoreItem, *, overwrite: bool) -> None:
    """Merge the backup's settings into the folder in use.

    The running GUI holds gui.lock open there, so the folder itself stays."""
    dest = Path(item.dest)
    name = CONFIG_FILE.name
    config, kept, damaged = None, [], None
    if overwrite or name not in restore_effect(item, overwrite=False).newer:
        try:
            config, kept = _config_to_restore(plan, item)
        except ValueError as exc:
            damaged = exc
    if config is not None:
        dest.mkdir(parents=True, exist_ok=True)
        atomic_write_bytes(dest / name, json.dumps(config, indent=2).encode("utf-8"))
        plan.notes += [f"SpinDoctor's settings: {line}." for line in kept]
    newer = _replace_files(item, dest, keep_newer=not overwrite, leave=(name,) if config or damaged else ())
    if damaged:
        raise PartlyRestored(f"{damaged}. Yours was left alone.")
    if newer:
        plan.notes.append(
            f"{len(newer)} of SpinDoctor's own files are newer than the backup's and were left alone: "
            f"{', '.join(newer[:10])}{' and more' if len(newer) > 10 else ''}. "
            "To replace them too, restore them again and don't keep newer files "
            "(--overwrite without --keep-newer)."
        )


def _move_others(old: str, new: str, saved: str) -> list[str]:
    """Move what is in *old* and not in *new* there; *saved* is the backup *new*
    was made from. Returns what has to stay: a file that *new* has another copy
    of, though the backup has none, or that can't be moved."""
    stay: list[str] = []
    with os.scandir(old) as entries:
        here = list(entries)
    for entry in here:
        place, twin = os.path.join(new, entry.name), os.path.join(saved, entry.name)
        try:
            if not os.path.lexists(place):
                os.rename(entry.path, place)
            elif entry.is_dir() and os.path.isdir(place) and not is_linked(entry):
                stay += _move_others(entry.path, place, twin)
            elif entry.is_dir() or not (os.path.isfile(twin) or _same_file(entry.stat(), os.stat(place))):
                stay.append(entry.path)
        except OSError:
            stay.append(entry.path)
    return stay


def _plainly(exc: Exception) -> Exception:
    """*exc* with its paths as the user knows them, see :func:`long_path`."""
    exc.args = tuple(plain_path(arg) if isinstance(arg, str) else arg for arg in exc.args)
    for name in ("filename", "filename2"):
        if isinstance(getattr(exc, name, None), str):
            setattr(exc, name, plain_path(getattr(exc, name)))
    return exc


def _swap_in(plan: RestorePlan, item: RestoreItem, dest: Path) -> None:
    """Restore a whole folder: see the top of this module for the steps."""
    src = Path(item.src)
    dest.parent.mkdir(parents=True, exist_ok=True)
    old = _leftovers(dest, BEFORE_RESTORE)
    was_cut_off = bool(old)
    if old and not os.path.lexists(dest):
        _rename_folder(old.pop(0), dest)
    empty = dest.is_dir() and not any(dest.iterdir())
    there = dest.exists() and not empty
    failed: list[tuple[str, str]] = []
    free = free_bytes(dest.parent)
    if there and (0 < free < _room_needed(item) or restore_effect(item).linked):
        _replace_files(item, dest)
    else:
        scratch = unique_path(dest.with_name(dest.name + RESTORING))
        aside = unique_path(dest.with_name(dest.name + BEFORE_RESTORE))
        try:
            if there:
                # Tried before the copy, which can take hours: see _rename_folder.
                _rename_folder(dest, aside)
                _rename_folder(aside, dest, seconds=30)
            try:
                copy_tree(src, scratch, ignore=not_copied(item.component), sturdy=True)
            except shutil.Error as exc:
                failed = _files_not_copied(exc)
                if failed and there:
                    raise OSError(_failures(item.component, failed) + " If they can't be read, take them "
                                  "out of the backup and restore again: that restores the others.") from exc
            if there:
                _rename_folder(dest, aside)
            elif empty:
                dest.rmdir()
            _rename_folder(scratch, dest, seconds=30)
        except BaseException:
            if there and not os.path.lexists(dest):
                with suppress(OSError):
                    _rename_folder(aside, dest, seconds=30)
            with suppress(OSError):
                _remove(scratch)
            raise
        if there:
            old.insert(0, aside)

    stuck = []
    for folder in old:
        stay = _move_others(str(folder), str(dest), str(src)) if folder.is_dir() else []
        if stay:
            stuck.append(f"{len(stay)} file(s) in {folder} have another copy in {dest} or couldn't be moved, "
                         f"such as {stay[0]}. Move what you need, then delete that folder.")
            continue
        # Under this name it can be deleted whenever this is cut off.
        trash = unique_path(dest.with_name(dest.name + RESTORING))
        with suppress(OSError):
            _rename_folder(folder, trash)
            folder = trash
        try:
            _remove(folder)
        except OSError:
            plan.notes.append(
                f"The previous {item.component} files couldn't all be deleted; "
                f"delete this folder yourself: {folder}"
            )
    if stuck:
        raise MoveByHand(f"{item.component} is restored, but "
                         + " ".join(stuck + ([_failures(item.component, failed)] if failed else [])))
    if failed:
        raise PartlyRestored(_failures(item.component, failed))
    if was_cut_off:
        plan.notes.append(f"An earlier restore of {dest} was cut off. What it had moved aside is back.")


def saved_before_restore(plan: RestorePlan) -> list[RestoreItem]:
    """The items whose current files a restore saves as a backup of their own
    first: LEDBlinky's folder holds colors and signed animations made by hand."""
    return [item for item in plan.items
            if item.component == "ledblinky" and Path(item.dest).is_dir() and any(Path(item.dest).iterdir())]


def _save_current(plan: RestorePlan, item: RestoreItem) -> Path:
    """Save what *item* is about to replace: next to the backup being restored,
    or, when that folder is full or read-only, in the backup folder or beside
    the folder itself."""
    from .config import load_config

    spec = COMPONENTS[item.component]
    own = load_config().backup_dir
    failed = []
    for folder in dict.fromkeys([Path(plan.backup_root).parent, *([Path(own)] if own else []), Path(item.dest).parent]):
        root = _new_backup_root(folder, "before-restore")
        current = BackupPlan(str(root), [BackupItem(
            item.component, item.dest, str(root / spec.subfolder), _dir_size(Path(item.dest)))])
        try:
            apply_backup(current, Config(ledblinky_dir=item.dest))
            lost = [p for p in current.problems if not p.endswith(_LEADS_NOWHERE)]
            if lost:
                raise OSError("; ".join(lost[:5]))
            return root
        except (OSError, ValueError) as exc:
            shutil.rmtree(root, ignore_errors=True)
            failed.append(f"{folder} ({exc})")
    raise ValueError(f"The current files in {item.dest} couldn't be saved first, in any of these folders: "
                     f"{', '.join(failed)}. Nothing was changed.")


def apply_restore(
    plan: RestorePlan,
    *,
    overwrite: bool = False,
    keep_newer: bool = False,
    progress_cb=None,
) -> int:
    """Execute *plan*. Returns the number of components restored.

    By default refuses to clobber an existing destination that is non-empty;
    pass ``overwrite=True`` to put the backup's files in it. Files the backup
    doesn't have stay. A component that fails doesn't stop the next: what was
    and wasn't restored is in ``plan.restored`` and ``plan.failed``, and the
    first failure is raised at the end. A backup that can't fit is refused
    before anything is touched. Settings are always merged, preserving the
    running application's directory and live locks; without *overwrite*, or with
    *keep_newer*, files that are newer than the backup's stay (see
    ``plan.notes``). LEDBlinky's
    current files are saved as a backup first (:func:`saved_before_restore`),
    named in ``plan.notes``.
    """
    for item in plan.items:
        src, dest = Path(item.src), Path(item.dest)
        if not src.exists():
            raise FileNotFoundError(f"Restore source no longer exists: {src}")
        if overlap(item):
            raise ValueError(overlap(item))
        if not overwrite and is_in_the_way(item):
            raise FileExistsError(
                f"Destination already exists (pass --overwrite to "
                f"replace its files): {dest}"
            )
    shortage = restore_shortage(plan)
    if shortage:
        raise ValueError(f"{shortage} Nothing was changed.")
    if overwrite:
        for item in saved_before_restore(plan):
            saved = _save_current(plan, item)
            plan.notes.append(f"The {COMPONENTS[item.component].subfolder} files from before this restore "
                              f"are saved in {saved}")
    for item in plan.items:
        for scratch in _leftovers(Path(item.dest), RESTORING):
            with suppress(OSError):
                _remove(scratch)
        if item.component != "settings":    # the running app saves its own files there
            _delete_half_copies(item)
    for item in plan.items:
        if progress_cb:
            progress_cb(item, "start")
        src, dest = Path(item.src), Path(item.dest)
        if item.component != "settings":
            dest = _real_folder(dest)
        # ".restoring" and ".before-restore" make every path in them longer.
        item = replace(item, src=long_path(src), dest=long_path(dest))
        dest = Path(item.dest)
        try:
            if src.is_file():
                dest.parent.mkdir(parents=True, exist_ok=True)
                copy_replace(src, dest)
            elif item.component == "settings":
                _restore_settings(plan, item, overwrite=overwrite and not keep_newer)
            elif item.component == HYPERSPIN_APP or not dest.name:
                _replace_files(item, dest)
            else:
                _swap_in(plan, item, dest)
        except (OSError, ValueError) as exc:
            plan.failed.append((item.component, _plainly(exc)))
            continue
        finally:
            plan.notes = [plain_path(note) for note in plan.notes]
        plan.restored.append(item.component)
        if progress_cb:
            progress_cb(item, "done")
    if plan.failed:
        raise plan.failed[0][1]
    return len(plan.restored)
