"""Scan a folder of local media and audit it against HyperSpin databases.

The inverse of ``orphan_media`` — given a directory full of art the
user already has on disk (downloaded packs, custom wheels, EmuMovies
dumps) figure out which files correspond to known games and would be
useful to import. Each scanned file is bucketed as:

* ``matched``      — names a known game whose slot is empty (importable)
* ``replacement``  — names a known game whose slot is already filled
* ``unmatched``    — no fuzzy match in the database
* ``unknown_type`` — couldn't determine media type from path/extension

``import_media`` then copies / moves / symlinks the matched files into
the right HyperSpin slots, writing a JSON manifest so the operation
can be undone with ``--undo``.
"""
from __future__ import annotations

import functools
import json
import os
import shutil
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Callable, Iterable, Optional

from . import mediafiles
from .config import CONFIG_DIR, Config, MEDIA_TYPES
from .database import load_database
from .media import MEDIA_DIR_MAP, MEDIA_EXTENSIONS, MEDIA_SEARCH_EXTENSIONS
from .placeholders import PlaceholderIndex, forget, is_placeholder, list_files, listed_as, relist
from .romutils import _find_best_normalized_match, normalize
from ._utils import copy_replace, hash_stream, move_no_replace, numbered_path_key, unique_path, win_safe_stem
from ._undo import begin_step, checkpoint, complete_step, finish_undo, undo_entries


MANIFEST_DIR = CONFIG_DIR / "media_imports"
MANIFEST_PREFIX = "import-"


# ─── type detection ───────────────────────────────────────────────────────────

# Folder hints (case-insensitive) → canonical media type from MEDIA_TYPES.
_FOLDER_HINTS: dict[str, str] = {
    "wheel": "wheel",
    "wheels": "wheel",
    "logo": "wheel",
    "logos": "wheel",
    "snap": "snap",
    "snaps": "snap",
    "screenshot": "snap",
    "screenshots": "snap",
    "background": "background",
    "backgrounds": "background",
    "artwork": "background",
    "artworks": "background",
    "box": "artwork",
    "boxart": "artwork",
    "boxes": "artwork",
    "cabinet": "artwork",
    "cabinets": "artwork",
    "title": "title",
    "titles": "title",
    "fade": "fade",
    "fades": "fade",
    "fadein": "fade",
    "fadeout": "fade",
    "artwork4": "fade",
    "video": "video",
    "videos": "video",
    "trailer": "trailer",
    "trailers": "trailer",
    "theme": "theme",
    "themes": "theme",
    "sound": "sound",
    "sounds": "sound",
}
_FOLDER_HINTS.update({parts[-1].lower(): kind for kind, parts in MEDIA_DIR_MAP.items()})

# Extensions we recognize as media. Anything else is ignored entirely.
_IMAGE_EXTS = set(MEDIA_SEARCH_EXTENSIONS["wheel"])
_VIDEO_EXTS = set(MEDIA_SEARCH_EXTENSIONS["video"])
_SOUND_EXTS = set(MEDIA_SEARCH_EXTENSIONS["sound"])
_THEME_EXTS = set(MEDIA_SEARCH_EXTENSIONS["theme"])

_ALL_KNOWN_EXTS = _IMAGE_EXTS | _VIDEO_EXTS | _SOUND_EXTS | _THEME_EXTS


def _nonempty(path: Path) -> bool:
    """Return True when *path* exists as a file with at least 1 byte of content."""
    try:
        return path.stat().st_size > 0
    except OSError:
        return False


def holds_no_media(path: Path) -> bool:
    """Whether *path* is a file whose name says video or picture but that
    holds neither (:mod:`spindoctor.mediafiles`): a scraper's ``NOMEDIA``
    text, a few bytes.  Nothing is lost by replacing it."""
    return path.is_file() and not mediafiles.check_file(path).counts


def _detect_type_from_path(path: Path) -> Optional[str]:
    """Walk the path components looking for a folder-name hint.

    The deepest (rightmost) hint wins, so ``Wheels/Sub/foo.png`` still
    reads as a wheel and ``Snaps/Wheels/foo.png`` (rare but possible)
    reads as a wheel.
    """
    found: Optional[str] = None
    for part in path.parts:
        hit = _FOLDER_HINTS.get(part.lower())
        if hit is not None:
            found = hit
    return found


def _detect_type_from_extension(path: Path) -> Optional[str]:
    """Fallback when no folder hint is present — infer from extension only.

    Images are ambiguous (wheel/snap/title/etc.), so they return None
    unless we have a folder hint. Videos default to ``video``, audio
    to ``sound``, ``.zip``/``.swf`` to ``theme``.
    """
    ext = path.suffix.lower()
    if ext in _VIDEO_EXTS:
        return "video"
    if ext in _SOUND_EXTS:
        return "sound"
    if ext in _THEME_EXTS:
        return "theme"
    return None


def detect_media_type(path: Path) -> Optional[str]:
    """Return one of ``MEDIA_TYPES`` or None if undetectable."""
    if path.suffix.lower() not in _ALL_KNOWN_EXTS:
        return None
    return _detect_type_from_path(path) or _detect_type_from_extension(path)


# ─── scanning ─────────────────────────────────────────────────────────────────

@dataclass
class LocalMediaFile:
    path: Path
    media_type: Optional[str]  # None means unknown_type
    size: int = 0


def scan_local_media(
    source_dir: Path,
    recursive: bool = True,
) -> list[LocalMediaFile]:
    """Walk *source_dir* and return one ``LocalMediaFile`` per media file.

    Files whose extension isn't recognized at all are silently skipped
    (they're not media). Files we recognize but can't classify are
    returned with ``media_type=None`` so the caller can bucket them as
    ``unknown_type``.
    """
    src = Path(source_dir)
    if not src.exists() or not src.is_dir():
        return []
    iterator = src.rglob("*") if recursive else src.iterdir()
    out: list[LocalMediaFile] = []
    for p in iterator:
        if not p.is_file():
            continue
        if p.suffix.lower() not in _ALL_KNOWN_EXTS:
            continue
        try:
            size = p.stat().st_size
        except OSError:
            size = 0
        out.append(LocalMediaFile(
            path=p,
            media_type=detect_media_type(p),
            size=size,
        ))
    out.sort(key=lambda f: str(f.path).lower())
    return out


# ─── matching ─────────────────────────────────────────────────────────────────

@dataclass
class ScanMatch:
    local: LocalMediaFile
    system: str
    game_name: Optional[str] = None
    score: float = 0.0
    target_path: Optional[Path] = None  # destination if imported
    target_exists: bool = False         # slot already filled
    bucket: str = "unmatched"           # matched | replacement | unmatched | unknown_type
    # Files of another name in the same place that go once this one is in,
    # with *overwrite* only: a still a video replaces.  Kept for undo.
    also_replaces: tuple = ()


@dataclass
class MediaScanReport:
    source_dir: Path
    matched: list[ScanMatch] = field(default_factory=list)
    replacement: list[ScanMatch] = field(default_factory=list)
    unmatched: list[ScanMatch] = field(default_factory=list)
    unknown_type: list[ScanMatch] = field(default_factory=list)

    @property
    def total(self) -> int:
        return (
            len(self.matched) + len(self.replacement)
            + len(self.unmatched) + len(self.unknown_type)
        )

    def all(self) -> list[ScanMatch]:
        return [*self.matched, *self.replacement,
                *self.unmatched, *self.unknown_type]


def _media_target_path(
    config: Config,
    system_name: str,
    game_name: str,
    media_type: str,
    source_ext: str,
    output_dir: Optional[Path] = None,
) -> Path:
    """Compute the HyperSpin slot path for *media_type*.

    Mirrors ``MediaDownloader.media_path`` but we keep the source
    extension when it differs from the canonical extension (e.g. a
    .jpg wheel still drops in as ``Mario.jpg``).
    """
    base = (output_dir / "Media") if output_dir else config.media_dir
    parts = MEDIA_DIR_MAP.get(media_type, (media_type.capitalize(),))
    canonical_ext = MEDIA_EXTENSIONS.get(media_type, "")
    ext = source_ext.lower() or canonical_ext
    return base / system_name / Path(*parts) / f"{win_safe_stem(game_name)}{ext}"


def _occupied_slot(
    target: Path,
    media_type: str,
    standins: PlaceholderIndex,
    listing: Optional[dict[str, Path]] = None,
) -> Optional[Path]:
    """Find real content in the slot, regardless of the incoming extension.

    Replacements keep the occupied filename, which HyperSpin resolves by
    content, so changing image formats cannot leave competing slot files.
    """
    extensions = dict.fromkeys((target.suffix, *MEDIA_SEARCH_EXTENSIONS.get(media_type, ())))
    for ext in extensions:
        candidate = target.with_suffix(ext)
        if listing is not None:
            candidate = listing.get(candidate.name.casefold())
            if candidate is None:
                continue
        if (_nonempty(candidate) and not standins.is_placeholder(candidate)
                and not holds_no_media(candidate)):
            return candidate
    return None


def match_to_database(
    scan_results: Iterable[LocalMediaFile],
    system_name: str,
    config: Config,
    types: Optional[Iterable[str]] = None,
    output_dir: Optional[Path] = None,
) -> MediaScanReport:
    """Match each scanned file against games in *system_name*'s DB.

    *types*, if given, restricts which media types are considered;
    files of any other type are ignored entirely (not bucketed).
    """
    files = list(scan_results)
    src_dir = Path(files[0].path).parent if files else Path(".")
    report = MediaScanReport(source_dir=src_dir)
    standins = PlaceholderIndex()
    folders: dict[Path, dict[str, Path]] = {}

    db = load_database(system_name, config.databases_dir)
    games = db.games()
    names = list(games)
    candidates = [(name, normalize(name)) for name in names]
    # A file named after a game is that game.  normalize() drops every (...)
    # and [...] tag, so games that differ only in one ("Game (1991)" and
    # "Game (1995)", a hack's "(PRG0)" and "(PRG1)") share a normalized key,
    # and the first would take the other's file too.
    by_name: dict[str, str] = {}
    for name in names:
        by_name.setdefault(name.casefold(), name)
    exact = {}
    for candidate, normalized in candidates:
        exact.setdefault(normalized, candidate)
    matches = {}

    type_filter = set(types) if types else None
    threshold = config.match_threshold

    for f in files:
        if f.media_type is None:
            report.unknown_type.append(ScanMatch(
                local=f, system=system_name, bucket="unknown_type",
            ))
            continue
        if type_filter and f.media_type not in type_filter:
            continue

        stem = f.path.stem
        if stem not in matches:
            normalized = normalize(stem)
            named = stem if stem in games else by_name.get(stem.casefold())
            if named is not None and threshold <= 1.0:
                matches[stem] = (named, 1.0)
            elif normalized in exact and threshold <= 1.0:
                matches[stem] = (exact[normalized], 1.0)
            else:
                matches[stem] = _find_best_normalized_match(normalized, candidates, threshold=threshold)
        match = matches[stem]
        if match is None:
            report.unmatched.append(ScanMatch(
                local=f, system=system_name, bucket="unmatched",
            ))
            continue

        game_name, score = match
        target = _media_target_path(
            config, system_name, game_name, f.media_type,
            f.path.suffix, output_dir=output_dir,
        )
        if target.parent not in folders:
            try:
                folders[target.parent] = {p.name.casefold(): p for p in target.parent.iterdir()}
            except OSError:
                folders[target.parent] = {}
        occupied = _occupied_slot(target, f.media_type, standins, folders[target.parent])
        target_has_content = occupied is not None
        if occupied is not None:
            target = occupied
        sm = ScanMatch(
            local=f, system=system_name,
            game_name=game_name, score=score,
            target_path=target, target_exists=target_has_content,
        )
        if target_has_content:
            sm.bucket = "replacement"
            report.replacement.append(sm)
        else:
            sm.bucket = "matched"
            report.matched.append(sm)

    return report


def merge_reports(reports: Iterable[MediaScanReport]) -> MediaScanReport:
    """Combine per-system reports into one. Source dir from the first."""
    reports = list(reports)
    if not reports:
        return MediaScanReport(source_dir=Path("."))
    out = MediaScanReport(source_dir=reports[0].source_dir)
    for r in reports:
        out.matched.extend(r.matched)
        out.replacement.extend(r.replacement)
        out.unmatched.extend(r.unmatched)
        out.unknown_type.extend(r.unknown_type)
    return out


# ─── import (copy / move / link) + manifest ──────────────────────────────────

@dataclass
class ImportResult:
    imported: list[tuple[Path, Path]] = field(default_factory=list)
    skipped: list[tuple[Path, str]] = field(default_factory=list)
    manifest_path: Optional[Path] = None
    # Set when the manifest on disk couldn't be brought up to date: which
    # how many files it lacks, and why.  Undo leaves those files in place.
    record_error: str = ""
    # Videos that came in with the H.264 flag HyperSpin shows black
    # (spindoctor.videoflags): the ones it was cleared in, and a warning for
    # each one left as it was.
    videos_cleared: list[Path] = field(default_factory=list)
    video_warnings: list[str] = field(default_factory=list)
    # Files taken out because a file of another name replaced them
    # (ScanMatch.also_replaces), kept for undo; and the ones that couldn't
    # be, with why: they stay beside the new file.
    also_replaced: list[Path] = field(default_factory=list)
    left_beside: list[tuple[Path, str]] = field(default_factory=list)


def _clear_video_flags(result: ImportResult, target: Path, config: Config) -> None:
    """Clear the flag HyperSpin shows black in a video just put in: a copy,
    or a file moved in.  A link points at the user's own file, which isn't
    changed: that one gets a warning."""
    from .media import _maybe_fix_video_flags
    from .videoflags import EXTENSIONS, shows_black

    if target.suffix.lower() not in EXTENSIONS:
        return
    if target.is_symlink():
        if shows_black(target):
            result.video_warnings.append(
                f"{target.name} will play black in HyperSpin (its H.264 header sets constraint_set5): it is "
                "a link to your own file, which SpinDoctor doesn't change; import it with --action copy")
        return
    cleared, warning = _maybe_fix_video_flags(target, getattr(config, "ffmpeg_path", "") or "")
    if cleared:
        result.videos_cleared.append(target)
    if warning:
        result.video_warnings.append(warning)


def _do_action(src: Path, dest: Path, action: str) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    if action == "copy":
        shutil.copy2(src, dest)
    elif action == "move":
        shutil.move(str(src), str(dest))
    elif action == "link":
        # Symlink — fall back to copy on platforms / FS that reject it.
        try:
            dest.symlink_to(src.resolve())
        except (OSError, NotImplementedError):
            shutil.copy2(src, dest)
    else:
        raise ValueError(f"unknown action: {action}")


def import_media(
    report: MediaScanReport,
    config: Config,
    action: str = "copy",
    overwrite: bool = False,
    include_replacements: bool = False,
    output_dir: Optional[Path] = None,
    manifest_dir: Optional[Path] = None,
    label: str = "",
) -> ImportResult:
    """Import the ``matched`` (and optionally ``replacement``) entries.

    Writes a JSON manifest under ``~/.spindoctor/media_imports/`` so a
    subsequent ``undo_import`` call can reverse the operation.  *label* goes
    into the manifest, for callers that look for their own.

    A target that holds no picture or video at all (:func:`holds_no_media`,
    such as a scraper's ``NOMEDIA`` text) is replaced like a stand-in.

    A target that is only a stand-in (:mod:`spindoctor.placeholders`) is
    replaced without *overwrite*, after a backup like any overwritten file.
    Whatever was there, the stand-in lists stop naming an imported file; the
    manifest keeps their entries, and undo puts them back.

    With *overwrite*, the files a match names in ``also_replaces`` (a still
    in the place a video goes) are backed up the same way and taken out once
    the new file is in; undo puts them back.

    The manifest also says what each file put in holds (size and SHA1), so
    undo can tell it from one that took its place later.

    The manifest is saved whole before and after each file.  Until the first
    save works nothing is imported, and a failure raises; after that, a save
    that fails (another program holding the file) doesn't stop the run: the
    next save catches the manifest up.  If the last one fails too,
    ``record_error`` says how many files undo won't find.
    """
    if action not in {"copy", "move", "link"}:
        raise ValueError(f"unknown action: {action!r}")

    result = ImportResult()
    items: list[ScanMatch] = list(report.matched)
    if include_replacements:
        items.extend(report.replacement)

    manifest_entries: list[dict] = []
    out_dir = (manifest_dir or MANIFEST_DIR).absolute()
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    manifest_path = unique_path(out_dir / f"{MANIFEST_PREFIX}{stamp}.json")
    data = {
        "timestamp": stamp,
        "source_dir": str(report.source_dir.absolute()),
        "action": action,
        "output_dir": str(output_dir.absolute()) if output_dir else "",
        "imports": manifest_entries,
    }
    if label:
        data["label"] = label
    saved_upto = 0      # data["imports"] entries in the manifest on disk
    unsaved: Optional[OSError] = None

    def save(step, *args) -> None:
        nonlocal saved_upto, unsaved
        try:
            step(manifest_path, data, *args)
        except OSError as exc:
            if result.manifest_path is None:
                raise   # no manifest on disk yet: nothing goes in without one
            unsaved = exc
        else:
            saved_upto, unsaved = len(data["imports"]), None

    seen_targets = set()
    folder_lists: dict[Path, list[Path]] = {}   # each target folder's stand-in lists, looked up once
    for sm in items:
        if sm.target_path is None:
            result.skipped.append((sm.local.path, "no target path"))
            continue
        # Preserve symlink identity while making recovery independent of cwd.
        source = sm.local.path.absolute()
        target = sm.target_path.absolute()
        occupied = _occupied_slot(target, sm.local.media_type or "", PlaceholderIndex())
        if occupied is not None:
            target = occupied
        slot = (target.parent, target.stem.casefold(), sm.local.media_type)
        if slot in seen_targets:
            result.skipped.append((sm.local.path, f"duplicate target: {target}"))
            continue
        if source.resolve() == target.resolve():
            result.skipped.append((sm.local.path, "source is target"))
            continue
        if target.is_dir():
            result.skipped.append((sm.local.path, f"target is a directory: {target}"))
            continue
        if ((_nonempty(target) or target.is_symlink()) and not overwrite
                and not is_placeholder(target) and not holds_no_media(target)):
            result.skipped.append((sm.local.path, f"exists: {target}"))
            continue
        lists = folder_lists.get(target.parent)
        if lists is None:
            lists = folder_lists[target.parent] = list_files(target.parent)
        entry = {
            "src": str(source),
            "dest": str(target),
            "system": sm.system,
            "game": sm.game_name or "",
            "media_type": sm.local.media_type or "",
            "action": action,
            "overwrote": target.exists() or target.is_symlink(),
            # The stand-in list entries naming the target: real media is
            # there once it's in, and an undo puts them back.
            "placeholders": listed_as(target, lists),
        }
        if entry["overwrote"]:
            backup_dir = manifest_path.with_suffix(".files")
            backup = backup_dir / str(len(manifest_entries))
            # Finish the backup before recording an intent to overwrite.
            try:
                backup_dir.mkdir(parents=True, exist_ok=True)
                shutil.copy2(target, backup, follow_symlinks=False)
            except (OSError, shutil.Error) as e:
                try:
                    backup.unlink()
                except OSError:
                    pass
                result.skipped.append((sm.local.path, f"backup failed: {e}"))
                continue
            entry["backup"] = str(backup)
        others = [Path(p).absolute() for p in sm.also_replaces] if overwrite else []
        others = [p for p in others if os.path.normcase(str(p)) != os.path.normcase(str(target))
                  and (p.is_file() or p.is_symlink())]
        if others:
            # As above: their backups are made before the intent is recorded.
            backup_dir = manifest_path.with_suffix(".files")
            copies = [backup_dir / f"{len(manifest_entries)}.{n}" for n in range(1, len(others) + 1)]
            try:
                backup_dir.mkdir(parents=True, exist_ok=True)
                for other, copy in zip(others, copies):
                    shutil.copy2(other, copy, follow_symlinks=False)
            except (OSError, shutil.Error) as e:
                for made in copies + ([Path(entry["backup"])] if entry.get("backup") else []):
                    try:
                        made.unlink()
                    except OSError:
                        pass
                result.skipped.append((sm.local.path, f"backup failed: {e}"))
                continue
            entry["also_replaced"] = [{"path": str(o), "backup": str(c)} for o, c in zip(others, copies)]
        save(begin_step, "imports", entry)
        result.manifest_path = manifest_path
        seen_targets.add(slot)
        try:
            if target.is_symlink():
                target.unlink()
            _do_action(source, target, action)
        except (OSError, shutil.Error) as e:
            result.skipped.append((sm.local.path, f"{action} failed: {e}"))
            continue
        _clear_video_flags(result, target, config)
        try:
            entry["content"] = _content(target)
        except OSError:
            pass    # undo then treats it like a file from an older record
        result.imported.append((sm.local.path, target))
        if entry.get("also_replaced"):
            # Now that the new file is in, the ones it replaces go.  One that
            # can't stays beside it and leaves the record: undo has nothing to put back.
            taken = []
            for other in entry["also_replaced"]:
                try:
                    Path(other["path"]).unlink()
                except OSError as e:
                    result.left_beside.append((Path(other["path"]), str(e)))
                    try:
                        Path(other["backup"]).unlink()
                    except OSError:
                        pass
                    continue
                taken.append(other)
                result.also_replaced.append(Path(other["path"]))
            entry["also_replaced"] = taken
        if entry["placeholders"]:
            try:
                forget(target, lists)
            except OSError:
                pass    # the list goes on naming it; only its size then tells the two apart
        save(complete_step, entry)
    if unsaved is not None:
        save(checkpoint)    # one more try before saying the record lags behind
    if unsaved is not None:
        # An entry saved as pending is still undone; only later ones are lost.
        done = {str(dest) for _src, dest in result.imported}
        missing = sum(1 for e in data["imports"][saved_upto:] if e["dest"] in done)
        if missing:
            result.record_error = (f"Couldn't save the undo record {manifest_path.name} ({unsaved}); "
                                   f"undo won't take out the last {missing} file(s).")
    return result


def _content(path: Path) -> dict:
    """What *path* holds, to tell later whether it is still that file."""
    if path.is_symlink():
        return {"link": os.readlink(path)}
    with open(path, "rb") as fh:
        sha1, _crc, size = hash_stream(fh)
    return {"size": size, "sha1": sha1, "mtime_ns": path.stat().st_mtime_ns}


def _holds(path: Path, content: dict) -> bool:
    if path.is_symlink() or "link" in content:
        return path.is_symlink() and os.readlink(path) == content.get("link")
    return path.stat().st_size == content.get("size") and _content(path)["sha1"] == content.get("sha1")


def _in_slot(entry: dict) -> str:
    """What is at an import record entry's destination now:

    * ``"gone"``: nothing
    * ``"imported"``: the file the import put there
    * ``"restored"``: the file it replaced
    * ``"changed"``: another file, or the imported one changed since
    * ``"unknown"``: a file the record can't tell from the imported one (made
      by an older version, or the import stopped halfway)
    """
    src, dest = Path(entry["src"]), Path(entry["dest"])
    action = entry.get("action", "copy")
    backup = Path(entry["backup"]) if entry.get("backup") else None
    if not (dest.exists() or dest.is_symlink()):
        return "gone"
    content = entry.get("content")
    if action != "restore-backup":
        if content:
            # Size and time alone settle most files: a batch can be gigabytes of video.
            if ("link" not in content and not dest.is_symlink()
                    and (dest.stat().st_size, dest.stat().st_mtime_ns) == (content.get("size"), content.get("mtime_ns"))):
                return "imported"
            if _holds(dest, content):
                return "imported"
        elif action == "move":
            return "unknown"
        elif dest.is_symlink():
            if action == "link" and os.path.realpath(dest) == os.path.realpath(src):
                return "imported"
        elif src.is_file() and _holds(dest, _content(src.resolve())):
            return "imported"
    if backup is not None and (backup.exists() or backup.is_symlink()) and _holds(dest, _content(backup)):
        return "restored"
    return "changed" if content or action == "restore-backup" else "unknown"


def _taken(path: Path, backup: Path) -> bool:
    """Whether another file than *backup* is at *path*."""
    return (path.exists() or path.is_symlink()) and not _holds(path, _content(backup))


def _undo_fills(entry: dict, other: Optional[dict], pending: bool) -> bool:
    """Whether undoing the import record *entry* now changes what is at its
    destination or, with *other* from its ``also_replaced``, at that path.
    *pending*: the import stopped there, so undo may refuse it."""
    if other is not None:
        path, backup = Path(other["path"]), Path(other["backup"])
        return not (path.exists() or path.is_symlink()) and (backup.exists() or backup.is_symlink())
    there = _in_slot(entry)
    if there == "gone" and entry.get("backup") and entry.get("action") != "move":
        backup = Path(entry["backup"])
        return backup.exists() or backup.is_symlink()
    return there == "imported" or (there == "unknown" and not pending)


def _newer_imports(manifest_path: Path) -> Callable[[Path], str]:
    """A function that names the import, made after the one in *manifest_path*,
    that has to be undone first for a path: its file is there now, or its undo
    puts one back there (its record's name, or ``""``)."""
    def place(path) -> str:
        return os.path.normcase(os.path.normpath(str(path)))

    @functools.lru_cache(maxsize=None)
    def later() -> dict:
        found: dict[str, list] = {}
        manifests = list_manifests(manifest_path.parent)
        for other in reversed(manifests[manifests.index(manifest_path) + 1:] if manifest_path in manifests else []):
            try:
                data = json.loads(other.read_text(encoding="utf-8"))
                for entry in data.get("imports", []):
                    if entry["src"]:
                        pending = entry["dest"] in (data.get("pending") or ())
                        for also in (None, *(entry.get("also_replaced") or ())):
                            path = entry["dest"] if also is None else also["path"]
                            found.setdefault(place(path), []).append((other.name, entry, also, pending))
            except (OSError, ValueError, AttributeError, KeyError, TypeError):
                continue
        return found

    return lambda path: next((name for name, *undo in later().get(place(path), ())
                              if _undo_fills(*undo)), "")


def _slot_state(entry: dict, newer_import: Callable[[Path], str]) -> tuple[str, str]:
    """:func:`_in_slot`, and the newer import to undo first (see
    :func:`_newer_imports`), if that is why it is ``"changed"``."""
    # Whatever is there: the newer import may hold the same file, or have moved
    # this one's away, and its undo would bring this one's back for good.
    newer = newer_import(Path(entry["dest"]))
    return ("changed" if newer else _in_slot(entry)), newer


def can_undo(manifest_path: Path) -> bool:
    """Whether :func:`undo_import` would do something: not when an earlier
    undo only left files alone that are still changed."""
    newer_import = _newer_imports(manifest_path)

    def stays(entry: dict) -> bool:
        there, _newer = _slot_state(entry, newer_import)
        if there == "gone" and entry.get("action") == "move":
            return True     # no file to move back
        if there == "restored" or (there == "gone" and not entry.get("backup")):
            # Only files it replaced under another name can be left to put back.
            return any(_taken(Path(r["path"]), Path(r["backup"])) for r in entry.get("also_replaced") or ())
        return there == "changed"

    try:
        entries = json.loads(manifest_path.read_text(encoding="utf-8")).get("imports")
        return not entries or any(not (entry.get("left_alone") and stays(entry)) for entry in entries)
    except (OSError, ValueError, AttributeError, KeyError, TypeError):
        return True     # the undo says what is wrong with it


def changed_since_import(entry: dict) -> bool:
    """Whether :func:`undo_import` would leave the file at *entry*'s
    destination alone: it isn't the one the import put there."""
    try:
        return _in_slot(entry) == "changed"
    except OSError:
        return False


def undo_import(manifest_path: Path) -> dict:
    """Reverse the import described by *manifest_path*.

    For ``copy``/``link`` actions the destination is removed. For
    ``move`` the file is moved back to its original location.  The files it
    replaced, under its own name or another (``also_replaced``), come back.

    A file that took the imported one's place since, or was changed, is left
    alone, and its path is in ``summary["kept"]``.  It stays in the record, so
    it can be undone once a newer import is, or the imported file is back.
    A file the record can't tell from the imported one is taken out but never
    deleted.  Such a file,
    and one the import replaced that can't come back because its place is
    taken, go to ``<manifest>.kept`` beside the manifest.  ``summary["notes"]``
    says all of it; both keys are only there when there is something to say.
    """
    data = json.loads(manifest_path.read_text(encoding="utf-8"))
    summary: dict = {"reverted": 0, "errors": []}
    completed = set()
    kept_dir = manifest_path.with_suffix(".kept")
    newer_import = _newer_imports(manifest_path)
    set_aside = moved_back = 0

    def note(text: str) -> None:
        summary.setdefault("notes", []).append(text)

    def keep_place(entry: dict, path: Path) -> Path:
        folder = kept_dir / str(entry.get("system") or "") / str(entry.get("media_type") or "")
        folder.mkdir(parents=True, exist_ok=True)
        return unique_path(folder / path.name)

    def leave(entry: dict, path: Path, backup: Optional[Path], newer: str) -> None:
        """Say that *path* stays as it is, with a copy of its *backup* aside
        unless undoing the *newer* import first brings its place back."""
        entry["left_alone"] = True
        if newer:
            note(f"left alone, as a newer import replaced it: {path}. "
                 f"Undo {newer} first, then this import again.")
            return
        where = ""
        if backup is not None:
            copies = entry.setdefault("kept", {})
            place = Path(copies.get(str(path)) or "")
            if not (place.is_file() or place.is_symlink()):
                place = keep_place(entry, path)
                shutil.copy2(backup, place, follow_symlinks=False)
                copies[str(path)] = str(place)
            where = f" (a copy of the file the import replaced is in {place})"
        note(f"left alone, as it was changed or replaced since the import: {path}{where}")

    def put_back(entry: dict, backup: Path, path: Path) -> None:
        """*backup* at *path* again, unless another file is there now."""
        if _taken(path, backup):
            leave(entry, path, backup, newer_import(path))
        else:
            copy_replace(backup, path, follow_symlinks=False)

    entries = list(undo_entries(data, "imports", completed, summary["errors"]))
    folder_lists: dict[Path, list[Path]] = {}   # as in import_media
    for entry in reversed(entries):
        src = Path(entry["src"])
        dest = Path(entry["dest"])
        action = entry.get("action", "copy")
        try:
            backup = Path(entry["backup"]) if entry.get("backup") else None
            if backup is not None and not (backup.exists() or backup.is_symlink()):
                raise FileNotFoundError(f"missing import backup: {backup}")
            others = [(Path(r["path"]), Path(r["backup"])) for r in entry.get("also_replaced") or ()]
            for _other, copy in others:
                if not (copy.exists() or copy.is_symlink()):
                    raise FileNotFoundError(f"missing import backup: {copy}")
            there, newer = _slot_state(entry, newer_import)
            entry.pop("left_alone", None)
            if there == "changed":
                leave(entry, dest, backup, newer)
                for other, copy in others if not newer else ():
                    put_back(entry, copy, other)
                summary.setdefault("kept", []).append(dest)
                continue
            if action == "move" and there != "restored":
                if there == "gone":
                    summary["errors"].append(f"missing during undo: {dest}")
                    continue
                move_no_replace(dest, src)
                moved_back += there == "unknown"
                if backup is not None or others or "placeholders" in entry:
                    # A failed backup or list restore must retry only that
                    # restore, not move the imported file a second time.
                    entry["action"] = "restore-backup"
                    data["imports"] = [item for item in data["imports"] if item["dest"] not in completed]
                    data["pending"] = [item for item in data.get("pending", []) if item not in completed]
                    checkpoint(manifest_path, data)
            elif there == "unknown":
                shutil.move(str(dest), str(keep_place(entry, dest)))
                set_aside += 1
            elif there == "imported" and backup is None:
                # copy / link: just remove the destination
                dest.unlink()
            if backup is not None and there != "restored":
                # Retain the backup until all undo work succeeds, so retrying
                # a failed manifest checkpoint cannot consume the only copy.
                copy_replace(backup, dest, follow_symlinks=False)
            for other, copy in others:
                put_back(entry, copy, other)
        except OSError as e:
            entry.pop("left_alone", None)
            summary["errors"].append(f"could not revert {dest}: {e}")
            continue
        if "placeholders" in entry:
            # The stand-in lists name the file again as they did before the
            # import (records from older versions don't say: left alone).
            lists = folder_lists.get(dest.parent)
            if lists is None:
                lists = folder_lists[dest.parent] = list_files(dest.parent)
            try:
                relist(dest, entry["placeholders"], lists)
            except OSError as e:
                entry.pop("left_alone", None)
                summary["errors"].append(f"could not put {dest.name} back in its stand-in list: {e}")
                continue
        summary["reverted"] += 1
        if not entry.get("left_alone"):
            completed.add(entry["dest"])
    if set_aside or moved_back:
        why = ("The import's record doesn't say what it put in (an older SpinDoctor made it, or the import "
               "stopped halfway), so undo can't tell whether a file was replaced since: ")
        if set_aside:
            note(f"{why}{set_aside} file(s) it couldn't check were moved to {kept_dir}, not deleted. "
                 "Delete that folder once nothing in it is missed.")
        if moved_back:
            note(f"{why}{moved_back} file(s) it couldn't check were moved back to where the import took them from.")
    left_alone = any(entry.get("left_alone") for entry in entries)
    finish_undo(manifest_path, data, "imports", completed, summary["errors"], left_alone)
    if not summary["errors"] and not left_alone:
        backup_dir = manifest_path.with_suffix(".files")
        if backup_dir.is_dir():
            try:
                shutil.rmtree(backup_dir)
            except OSError as exc:
                summary["errors"].append(f"Could not remove import backups {backup_dir}: {exc}")
    return summary


def list_manifests(manifest_dir: Optional[Path] = None) -> list[Path]:
    out_dir = manifest_dir or MANIFEST_DIR
    if not out_dir.exists():
        return []
    return sorted(out_dir.glob(f"{MANIFEST_PREFIX}*.json"), key=numbered_path_key)


def find_latest_manifest(manifest_dir: Optional[Path] = None) -> Optional[Path]:
    """The newest import that undo can do something for."""
    return next((m for m in reversed(list_manifests(manifest_dir)) if can_undo(m)), None)


# ─── CSV reporting ────────────────────────────────────────────────────────────

def report_to_rows(report: MediaScanReport) -> list[dict]:
    """Flatten a report into CSV-ready rows."""
    rows: list[dict] = []
    for sm in report.all():
        rows.append({
            "bucket": sm.bucket,
            "source": str(sm.local.path),
            "media_type": sm.local.media_type or "",
            "system": sm.system,
            "game": sm.game_name or "",
            "score": f"{sm.score:.2f}" if sm.score else "",
            "target": str(sm.target_path) if sm.target_path else "",
        })
    return rows


def write_csv_report(report: MediaScanReport, csv_path: Path) -> None:
    import csv
    csv_path.parent.mkdir(parents=True, exist_ok=True)
    rows = report_to_rows(report)
    fields = ["bucket", "source", "media_type", "system",
              "game", "score", "target"]
    with open(csv_path, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fields)
        w.writeheader()
        for r in rows:
            w.writerow(r)


# ─── public list of valid media types (re-exported for CLI choice) ────────────

VALID_MEDIA_TYPES = list(MEDIA_TYPES)


__all__ = [
    "LocalMediaFile",
    "ScanMatch",
    "MediaScanReport",
    "ImportResult",
    "MANIFEST_DIR",
    "VALID_MEDIA_TYPES",
    "detect_media_type",
    "scan_local_media",
    "match_to_database",
    "merge_reports",
    "import_media",
    "undo_import",
    "list_manifests",
    "find_latest_manifest",
    "report_to_rows",
    "write_csv_report",
]
