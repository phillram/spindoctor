"""Cache and ephemeral-file inventory + cleanup.

SpinDoctor scatters caches, undo manifests, database backups, and a few
temp directories across ``~/.spindoctor/``, the ROMs tree, the HyperSpin
tree, and ``/tmp``. This module catalogs those locations as named
*categories*, scans them on demand, and removes selected entries.

Each category declares whether it is *safe* to delete by default. Caches
(API responses, MAME's game list) are safe — re-running the relevant
command rebuilds them. Undo manifests and DB backups are flagged unsafe
because deleting them removes a recovery option, and match decisions
because some were made by hand.

The module is pure: it does not print, prompt, or touch the network. The
CLI in :mod:`spindoctor.cli` formats reports and confirms before calling
:func:`remove`.
"""
from __future__ import annotations

import os
import re
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterable, Optional

from ._utils import ATOMIC_TMP_PREFIX, format_bytes as _format_bytes
from .config import CONFIG_DIR, Config

# Public re-export — historical callers say `from .cleanup import format_size`.
# Keep that surface stable; the implementation now lives in `_utils.format_bytes`.
format_size = _format_bytes
_ATOMIC_TMP_PATTERN = ATOMIC_TMP_PREFIX + "*.tmp"


# ─── data model ───────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class FileEntry:
    path: Path
    size: int
    mtime: float


@dataclass
class CategoryReport:
    key: str
    label: str
    description: str
    location: str
    safe: bool
    files: list[FileEntry] = field(default_factory=list)
    note: str = ""
    # Whether SpinDoctor made the folder at *location* for these files alone,
    # so --prune-empty-dirs may remove it. Never one of the user's folders.
    own_folder: bool = False

    @property
    def count(self) -> int:
        return len(self.files)

    @property
    def total_bytes(self) -> int:
        return sum(f.size for f in self.files)

    @property
    def oldest_mtime(self) -> Optional[float]:
        return min((f.mtime for f in self.files), default=None)

    @property
    def newest_mtime(self) -> Optional[float]:
        return max((f.mtime for f in self.files), default=None)


# ─── category definitions ─────────────────────────────────────────────────────

# Each spec is a callable that returns (label, description, location_str,
# safe, files, note) given the current config. We keep the discovery
# logic here rather than scattering it through the CLI so that audit and
# run see the exact same view of disk.

_CategoryFn = Callable[[Config], CategoryReport]


def _scan_glob(directory: Path, pattern: str, recursive: bool = False) -> list[FileEntry]:
    if not directory.exists():
        return []
    iterator = directory.rglob(pattern) if recursive else directory.glob(pattern)
    out: list[FileEntry] = []
    for p in iterator:
        if not p.is_file():
            continue
        try:
            stat = p.stat()
        except OSError:
            continue
        out.append(FileEntry(p, stat.st_size, stat.st_mtime))
    return out


def _match_cache(config: Config) -> CategoryReport:
    d = CONFIG_DIR / "match_cache"
    return CategoryReport(
        key="match-cache",
        own_folder=True,
        label="Metadata match decisions",
        description="Which online game each of yours was matched to, your own choices and skips included.",
        location=str(d),
        safe=False,
        files=_scan_glob(d, "*.json"),
        note="Choices you made by hand are not rebuilt: you are asked again.",
    )


def _media_pick_cache(config: Config) -> CategoryReport:
    d = CONFIG_DIR / "media_pick_cache"
    return CategoryReport(
        key="media-pick-cache",
        own_folder=True,
        label="Media picker decisions",
        description="Which picture or video was chosen for each game, your own choices included.",
        location=str(d),
        safe=False,
        files=_scan_glob(d, "*.json"),
        note="Choices you made by hand are not rebuilt: you are asked again.",
    )


def _pc_titles_cache(config: Config) -> CategoryReport:
    d = CONFIG_DIR / "pc_titles_cache"
    return CategoryReport(
        key="pc-titles-cache",
        own_folder=True,
        label="PC/Steam title confirmations",
        description="The titles you confirmed for PC/Windows/Steam games.",
        location=str(d),
        safe=False,
        files=_scan_glob(d, "*.json"),
        note="Choices you made by hand are not rebuilt: you are asked again.",
    )


def _metadata_cache(config: Config) -> CategoryReport:
    d = CONFIG_DIR / "metadata_cache"
    return CategoryReport(
        key="metadata-cache",
        own_folder=True,
        label="Scraper API responses",
        description="ScreenScraper / TheGamesDB JSON responses. TTL governed by `metadata_cache_ttl_days`.",
        location=str(d),
        safe=True,
        files=_scan_glob(d, "*.json", recursive=True),
    )


def _listxml_cache(config: Config) -> CategoryReport:
    d = CONFIG_DIR / "mame_listxml_cache"
    return CategoryReport(
        key="listxml-cache",
        own_folder=True,
        label="MAME -listxml cache",
        description="Parsed MAME listxml output. Re-generated on next LEDBlinky/MAME run.",
        location=str(d),
        safe=True,
        files=_scan_glob(d, "*", recursive=True),
    )


def _preview_temp(config: Config) -> CategoryReport:
    d = Path(tempfile.gettempdir()) / "spindoctor_preview"
    return CategoryReport(
        key="preview-temp",
        own_folder=True,
        label="Media preview thumbnails",
        description="Temporary preview images written during interactive media picking.",
        location=str(d),
        safe=True,
        files=_scan_glob(d, "*", recursive=True),
    )


def _partial_downloads(config: Config, *, scan_files=None) -> CategoryReport:
    base = config.media_dir if config.hyperspin_dir else None
    files: list[FileEntry] = []
    if base and base.exists():
        files = [entry for entry in (scan_files or _scan_glob)(base, "*.part*", recursive=True)
                 if entry.path.name.lower().endswith((".part", ".part.json"))]
    return CategoryReport(
        key="partial-downloads",
        label="Interrupted media downloads",
        description=(
            "Partial `.part` files and their `.part.json` identity records left "
            "behind by interrupted `fetch-media` downloads. Matching partials "
            "can resume via HTTP Range; older files without identity restart. "
            "Safe to delete — deletion just forces a full "
            "re-download next time."
        ),
        location=str(base) if base else "<hyperspin_dir not set>",
        safe=True,
        files=files,
    )


def _migration_manifests(config: Config) -> CategoryReport:
    d = CONFIG_DIR / "migrations"
    return CategoryReport(
        key="migration-manifests",
        own_folder=True,
        label="Migration undo manifests",
        description="Manifests for `migrate --apply` and `fix-paths --apply`. Required to run their `--undo`.",
        location=str(d),
        safe=False,
        files=_scan_glob(d, "migrate-*.json") + _scan_glob(d, "fix-paths-*.json"),
        note="Removing these makes past migrations and path fixes un-undoable.",
    )


def _restructure_manifests(config: Config, *, scan_files=None) -> CategoryReport:
    base = Path(config.roms_dir) if config.roms_dir else None
    files: list[FileEntry] = []
    if base and base.exists():
        files = (scan_files or _scan_glob)(base, "_spindoctor-restructure-*.json", recursive=True)
    return CategoryReport(
        key="restructure-manifests",
        label="Restructure undo manifests",
        description="Manifests for `organize --apply`. Required to run `organize --undo`.",
        location=str(base) if base else "<roms_dir not set>",
        safe=False,
        files=files,
        note="Removing these makes past restructures un-undoable.",
    )


def _misplaced_manifests(config: Config, *, scan_files=None) -> CategoryReport:
    base = Path(config.roms_dir) if config.roms_dir else None
    files: list[FileEntry] = []
    if base and base.exists():
        files = (scan_files or _scan_glob)(base, "_spindoctor-misplaced-*.json", recursive=True)
    return CategoryReport(
        key="misplaced-manifests",
        label="Misplaced-ROM undo manifests",
        description="Undo records for `find-misplaced --apply`.",
        location=str(base) if base else "<roms_dir not set>",
        safe=False,
        files=files,
        note="Removing these makes past misplaced-ROM moves un-undoable.",
    )


def _own_backups(files: list[FileEntry]) -> list[FileEntry]:
    """The ones SpinDoctor made, which have a date in their name. A ``MAME.bak``
    is somebody's own copy."""
    return [f for f in files if _NAME_DATE.search(f.path.name)]


def _db_backups(config: Config, *, scan_files=None) -> CategoryReport:
    base = config.databases_dir if config.hyperspin_dir else None
    files: list[FileEntry] = []
    if base and base.exists():
        files = _own_backups((scan_files or _scan_glob)(base, "*.bak", recursive=True))
    return CategoryReport(
        key="db-backups",
        label="HyperSpin XML database backups",
        description="Timestamped `.bak` snapshots written before XML edits.",
        location=str(base) if base else "<hyperspin_dir not set>",
        safe=False,
        files=files,
        note="Each backup is a recovery point for one edit. Use --keep-recent to thin.",
    )


def _ledblinky_backups(config: Config, *, scan_files=None) -> CategoryReport:
    base = Path(config.ledblinky_dir) if config.ledblinky_dir else None
    files: list[FileEntry] = []
    if base and base.exists():
        from .ledblinky_library import find_community_controls

        # `ledblinky profiles` reads button layouts from this one.
        in_use = find_community_controls(base, config)
        files = [f for f in _own_backups((scan_files or _scan_glob)(base, "*.bak", recursive=True))
                 if f.path != in_use]
    return CategoryReport(
        key="ledblinky-backups",
        label="LEDBlinky file backups",
        description="Timestamped `.bak` snapshots beside LEDBlinky XML/INI files.",
        location=str(base) if base else "<ledblinky_dir not set>",
        safe=False,
        files=files,
        note="Each backup is a recovery point. Use --keep-recent to thin.",
    )


# Where SpinDoctor puts its copies inside the backup folder, and whether it keeps
# folders of the original below it. Nothing else in there is looked at: a full
# backup holds copies of the cabinet's own .bak files, and needs them.
_BACKUP_SUBFOLDERS = (("HyperSpin", False), ("RocketLauncher", True), ("LEDBlinky", False), ("Emulators", True))


def _backup_folder(config: Config) -> CategoryReport:
    base = Path(config.backup_dir) if config.backup_dir else None
    files: list[FileEntry] = []
    if base and base.exists():
        from .ledblinky_library import find_community_controls

        live = {_path_key(Path(folder)) for folder in (
            config.hyperspin_dir, config.rocketlauncher_dir, config.ledblinky_dir, config.emulators_dir) if folder}
        in_use = find_community_controls(Path(config.ledblinky_dir), config) if config.ledblinky_dir else None
        for name, nested in _BACKUP_SUBFOLDERS:
            if _path_key(base / name) not in live:      # the backup folder can hold the cabinet itself
                files += [f for f in _own_backups(_scan_glob(base / name, "*.bak", recursive=nested))
                          if f.path != in_use]
    return CategoryReport(
        key="backup-folder",
        label="Copies in your backup folder",
        description="Timestamped `.bak` copies of game lists and settings files in `backup_dir`. "
                    "Full backups there are left alone.",
        location=str(base) if base else "<backup_dir not set>",
        safe=False,
        files=files,
        note="Each copy is a recovery point for one edit. Use --keep-recent to thin.",
    )


def _path_key(path: Path) -> str:
    return os.path.normcase(os.path.abspath(path))


def _audit_exports(config: Config) -> CategoryReport:
    base = Path(config.auto_audit_export_dir) if config.auto_audit_export_dir else None
    files: list[FileEntry] = []
    if base and base.exists():
        files = _scan_glob(base, "audit_*.csv")
    return CategoryReport(
        key="audit-exports",
        label="Auto-audit CSV exports",
        description="CSV reports auto-written after write operations when configured.",
        location=str(base) if base else "<auto_audit_export_dir not set>",
        safe=True,
        files=files,
    )


def _stale_atomic_writes(config: Config, *, scan_files=None) -> CategoryReport:
    """Recognizable SpinDoctor temps left by interrupted atomic writes.

    SpinDoctor writes all HyperSpin XML and JSON store files via a
    temp-file + ``os.replace()`` rename.  Under normal operation the
    ``.tmp`` file lives for milliseconds; after a forced shutdown it is
    left behind.  It contains the new (possibly partial) content that was
    never swapped in — the live ``.xml`` is intact. Only newly prefixed
    files establish ownership; generic legacy ``*.tmp`` files are preserved.
    As with other cleanup categories, do not run this alongside a writer.

    Scans (in order of priority):
    1. ``config.atomic_tmp_dir`` — the user-configured scratch folder, if set.
       This is where ALL temp files land when the option is configured.
    2. ``<HyperSpin>/Databases/`` (recursive) — the default fallback location
       when ``atomic_tmp_dir`` is blank, or for any write whose target is on
       a different drive from ``atomic_tmp_dir``.
    3. ``~/.spindoctor/`` (non-recursive) — JSON store write path.
    """
    files: list[FileEntry] = []
    location_parts: list[str] = []

    # 1. User-configured scratch directory (may hold ALL the temps when set)
    configured_tmp = getattr(config, "atomic_tmp_dir", "") or ""
    if configured_tmp:
        p = Path(configured_tmp)
        if p.exists():
            files += (scan_files or _scan_glob)(p, _ATOMIC_TMP_PATTERN, recursive=False)
        location_parts.append(str(p))

    # 2. Default fallback: Databases tree (recursive)
    db_base = config.databases_dir if config.hyperspin_dir else None
    if db_base and Path(db_base).exists():
        files += (scan_files or _scan_glob)(Path(db_base), _ATOMIC_TMP_PATTERN, recursive=True)
    if db_base:
        location_parts.append(str(db_base))

    # 3. Config dir (JSON store write path, non-recursive)
    if CONFIG_DIR.exists():
        files += (scan_files or _scan_glob)(CONFIG_DIR, _ATOMIC_TMP_PATTERN, recursive=False)
    location_parts.append(str(CONFIG_DIR))

    note = "Generic legacy *.tmp files are preserved; their ownership is unknown."
    if configured_tmp:
        note = (
            f"atomic_tmp_dir is set to {configured_tmp!r} — temp files normally "
            "land there. The Databases/ scan still catches any fallback writes "
            "on a different drive. Generic legacy *.tmp files are preserved."
        )

    return CategoryReport(
        key="stale-atomic-writes",
        label="Interrupted XML/JSON write temps",
        description=(
            "``spindoctor-atomic-*.tmp`` files left behind when an atomic write was "
            "interrupted (power cut, forced shutdown) before the rename "
            "completed. The real ``.xml``/``.json`` is intact. "
            "Do not clean while another operation is writing."
        ),
        location=", ".join(location_parts),
        safe=True,
        files=files,
        note=note,
    )


_CATEGORY_FNS: dict[str, _CategoryFn] = {
    "match-cache": _match_cache,
    "media-pick-cache": _media_pick_cache,
    "pc-titles-cache": _pc_titles_cache,
    "metadata-cache": _metadata_cache,
    "listxml-cache": _listxml_cache,
    "preview-temp": _preview_temp,
    "partial-downloads": _partial_downloads,
    "stale-atomic-writes": _stale_atomic_writes,
    "audit-exports": _audit_exports,
    "misplaced-manifests": _misplaced_manifests,
    "migration-manifests": _migration_manifests,
    "restructure-manifests": _restructure_manifests,
    "db-backups": _db_backups,
    "ledblinky-backups": _ledblinky_backups,
    "backup-folder": _backup_folder,
}


CATEGORY_KEYS: tuple[str, ...] = tuple(_CATEGORY_FNS)
SAFE_CATEGORY_KEYS = tuple(k for k in CATEGORY_KEYS if k not in {
    "match-cache", "media-pick-cache", "pc-titles-cache",
    "misplaced-manifests", "migration-manifests", "restructure-manifests", "db-backups", "ledblinky-backups",
    "backup-folder",
})


# ─── public API ───────────────────────────────────────────────────────────────


def _shared_recursive_scanner(config: Config, wanted: set):
    """Walk each root once when several selected categories glob the same tree."""
    scan_requests = (
        ("partial-downloads", config.media_dir if config.hyperspin_dir else None, "*.part*"),
        ("restructure-manifests", Path(config.roms_dir) if config.roms_dir else None,
         "_spindoctor-restructure-*.json"),
        ("misplaced-manifests", Path(config.roms_dir) if config.roms_dir else None,
         "_spindoctor-misplaced-*.json"),
        ("db-backups", config.databases_dir if config.hyperspin_dir else None, "*.bak"),
        ("ledblinky-backups", Path(config.ledblinky_dir) if config.ledblinky_dir else None, "*.bak"),
        ("stale-atomic-writes", config.databases_dir if config.hyperspin_dir else None,
         _ATOMIC_TMP_PATTERN),
    )
    patterns: dict[Path, set[str]] = {}
    for key, directory, pattern in scan_requests:
        if key in wanted and directory is not None:
            patterns.setdefault(directory, set()).add(pattern)
    cache: dict[Path, dict[str, list[FileEntry]]] = {}

    def scan_files(directory: Path, pattern: str, recursive: bool = False):
        requested = patterns.get(directory, set())
        if not recursive or pattern not in requested or len(requested) < 2:
            return _scan_glob(directory, pattern, recursive=recursive)
        if directory not in cache:
            grouped: dict[str, list[FileEntry]] = {p: [] for p in requested}
            # Keep only selected categories' matches, not every ROM or XML.
            for path in directory.rglob("*"):
                matches = [p for p in requested if path.match(p)]
                if not matches or not path.is_file():
                    continue
                try:
                    info = path.stat()
                except OSError:
                    continue
                entry = FileEntry(path, info.st_size, info.st_mtime)
                for match in matches:
                    grouped[match].append(entry)
            cache[directory] = grouped
        return list(cache[directory][pattern])

    return scan_files


def scan(config: Config, keys: Optional[Iterable[str]] = None) -> dict[str, CategoryReport]:
    """Discover files for *keys* (default: all categories) under *config*."""
    wanted = set(keys) if keys is not None else set(_CATEGORY_FNS)
    scan_files = _shared_recursive_scanner(config, wanted)
    shared_categories = {
        "partial-downloads", "restructure-manifests", "misplaced-manifests",
        "db-backups", "ledblinky-backups", "stale-atomic-writes",
    }
    out: dict[str, CategoryReport] = {}
    for key, fn in _CATEGORY_FNS.items():
        if key in wanted:
            if key in shared_categories:
                out[key] = fn(config, scan_files=scan_files)
            else:
                out[key] = fn(config)
    return out


# The date in the name of a backup, manifest or export, and the counter
# unique_path adds to a second one in the same second.
_NAME_DATE = re.compile(r"\d{8}_\d{6}(?:_\d+)?")


def _copies_of(path: Path) -> tuple:
    """Which file *path* is a dated copy or record of: the same for all of them.

    Backups with no date are each their own, so no other file's newer one
    pushes them out; other undated files (the caches) all count together."""
    name, dated = _NAME_DATE.subn("", path.name.casefold(), count=1)
    if dated or name.endswith(".bak"):
        return str(path.parent), name
    return ()


def filter_files(
    files: list[FileEntry],
    *,
    older_than_days: Optional[float] = None,
    keep_recent: Optional[int] = None,
    now: Optional[float] = None,
) -> list[FileEntry]:
    """Apply --older-than and --keep-recent to a category's file list.

    ``older_than_days`` keeps only entries with mtime older than the cutoff.
    ``keep_recent`` keeps the N newest by mtime of each original file
    (:func:`_copies_of`) *after* the older-than filter, excluding them from
    deletion (i.e. the return value is what to delete).
    """
    out = list(files)
    if older_than_days is not None:
        cutoff = (now if now is not None else time.time()) - older_than_days * 86400
        out = [f for f in out if f.mtime <= cutoff]
    if keep_recent is not None and keep_recent > 0:
        out.sort(key=lambda f: f.mtime, reverse=True)
        kept: dict[tuple, int] = {}
        older = []
        for f in out:
            original = _copies_of(f.path)
            kept[original] = kept.get(original, 0) + 1
            if kept[original] > keep_recent:
                older.append(f)
        out = older
    return out


@dataclass
class RemovalResult:
    removed: list[Path] = field(default_factory=list)
    failed: list[tuple[Path, str]] = field(default_factory=list)
    bytes_freed: int = 0

    @property
    def count_removed(self) -> int:
        return len(self.removed)


def remove(entries: Iterable[FileEntry], *, dry_run: bool = True) -> RemovalResult:
    """Delete *entries* unless *dry_run* is true.

    Returns a :class:`RemovalResult` describing the action that was (or
    would have been) performed. In dry-run mode, ``removed`` lists every
    path that would have been deleted but no filesystem change occurs.
    """
    result = RemovalResult()
    for entry in entries:
        if dry_run:
            result.removed.append(entry.path)
            result.bytes_freed += entry.size
            continue
        try:
            entry.path.unlink()
        except FileNotFoundError:
            continue
        except OSError as e:
            result.failed.append((entry.path, str(e)))
            continue
        result.removed.append(entry.path)
        result.bytes_freed += entry.size
    return result


def prune_empty_dirs(roots: Iterable[Path]) -> int:
    """Remove now-empty directories under each root. Returns count removed."""
    pruned = 0
    for root in roots:
        if not root.exists() or not root.is_dir():
            continue
        # Walk bottom-up so child dirs are removed before parents.
        for sub in sorted(
            (p for p in root.rglob("*") if p.is_dir()),
            key=lambda p: len(p.parts),
            reverse=True,
        ):
            try:
                sub.rmdir()
                pruned += 1
            except OSError:
                pass
        try:
            root.rmdir()
            pruned += 1
        except OSError:
            pass
    return pruned


# `format_size` is re-exported at the top of this module from
# `spindoctor._utils.format_bytes` — same implementation, single source.
