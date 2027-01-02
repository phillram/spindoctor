"""HyperSpin frontend theme inventory + replacement.

Two halves:

1. **Scan** (read-only) — :func:`scan_frontend_art` walks the HyperSpin
   install and returns one :class:`ThemeAsset` per overlay file found
   under ``Media/Frontend/Images/`` and per-system
   ``Media/<system>/Images/{Special A,Special B}``. These are the
   folders HyperHQ → Special A/B writes into and the most common
   place "controller hint glyph" art lives.

2. **Apply** (read-write) — :func:`plan_apply` takes a source folder
   of replacement images (e.g. a community "PS Buttons" pack), walks
   it, and matches each source file to every existing target by
   filename. :func:`apply_plan` performs the swaps with a manifest
   under ``~/.spindoctor/themes/`` so the Undo Center / CLI ``--undo``
   can reverse the whole run later.

Out of scope: editing embedded glyphs inside ``.swf`` Flash theme
zips. Those need a SWF authoring tool — :func:`has_swf_themes` flags
the case so callers can warn instead of silently doing nothing.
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

from .config import CONFIG_DIR, Config
from .media_scan import _content, _holds
from ._undo import checkpoint
from ._utils import copy_replace, numbered_path_key, unique_path


# Where every applied swap drops its manifest + originals. Mirrors the
# layout of `migrations/`, `curation/`, etc. — one folder per run, each
# folder self-contained so a corrupted entry can't poison the others.
THEMES_DIR = CONFIG_DIR / "themes"
_MANIFEST_FILENAME = "manifest.json"


# Canonical extensions HyperSpin uses for overlay art. Other formats
# (.bmp, .gif) work but aren't community standard — we surface them
# anyway when found, just labeled "image".
_OVERLAY_EXTS = {".png", ".jpg", ".jpeg", ".bmp", ".gif"}

# Filename keywords commonly found in controller-glyph art. Used by
# the optional --keyword filter (and the GUI's filter box) to narrow
# a multi-thousand-file scan down to "things that probably look like
# controller buttons". Lowercased; substring match.
KNOWN_GLYPH_KEYWORDS: tuple[str, ...] = (
    "xbox", "x360", "xbone", "xbox360",
    "playstation", "ps3", "ps4", "ps5", "ps2", "psx", "dualshock",
    "switch", "joycon", "joy-con",
    "arcade", "button", "stick", "joystick",
    "nintendo", "nes", "snes", "n64",
    "controller", "gamepad", "pad",
    "specialA", "special_a", "specialB", "special_b",
    "hint", "overlay",
)


@dataclass(frozen=True)
class ThemeAsset:
    """One overlay file with everything the scanner / GUI needs to render it.

    ``scope`` distinguishes universal frontend art ("Frontend") from
    per-system Special A/B overlays so the GUI can group by it. ``kind``
    is the lowercased file extension without the dot — used by the
    image-viewer fallback to decide whether to even try opening.
    """
    path: Path
    scope: str          # "Frontend" or system name
    bucket: str         # "Frontend / Images" or "Special A" / "Special B"
    kind: str           # extension sans dot ("png", "swf", …)
    size_bytes: int
    modified: datetime


def _safe_iterdir(d: Path) -> Iterable[Path]:
    """Yield direct children of *d* without raising on missing dirs.

    The scanner walks several optional locations — most cabinets won't
    have every one populated. Bubbling FileNotFoundError up to the
    caller would force them to wrap each call in a try/except, which
    is just noise.
    """
    try:
        yield from d.iterdir()
    except (FileNotFoundError, NotADirectoryError, PermissionError):
        return


def _collect_files(directory: Path, scope: str, bucket: str) -> list[ThemeAsset]:
    """Return one :class:`ThemeAsset` per overlay-extension file in *directory*.

    Recursive — many cabinets organize Special A art into per-game
    sub-folders, and we want those too. Skips dotfiles and anything
    without an :data:`_OVERLAY_EXTS` extension.
    """
    out: list[ThemeAsset] = []
    if not directory.exists():
        return out
    for path in directory.rglob("*"):
        if not path.is_file() or path.name.startswith("."):
            continue
        ext = path.suffix.lower()
        if ext not in _OVERLAY_EXTS:
            continue
        try:
            stat = path.stat()
        except OSError:
            continue
        out.append(ThemeAsset(
            path=path,
            scope=scope,
            bucket=bucket,
            kind=ext.lstrip("."),
            size_bytes=stat.st_size,
            modified=datetime.fromtimestamp(stat.st_mtime),
        ))
    return out


def scan_frontend_art(config: Config) -> list[ThemeAsset]:
    """Collect every Frontend / Special A / Special B overlay file.

    Order: Frontend universal art first, then per-system buckets
    sorted by system name. Within a bucket, files come out in
    ``rglob`` order (the OS's directory traversal). Callers that need
    a specific sort apply it themselves — sorting is a display
    concern, not a scanner concern.
    """
    if not config.hyperspin_dir:
        return []
    media = Path(config.hyperspin_dir) / "Media"
    out: list[ThemeAsset] = []

    # Universal frontend art — covers the bottom-of-screen hint
    # graphics on the Main Menu and falls back to per-system overrides
    # when those aren't set.
    out.extend(_collect_files(
        media / "Frontend" / "Images",
        scope="Frontend", bucket="Frontend / Images",
    ))

    # Per-system Special A/B buckets. We list every system folder we
    # see under Media/, not just ones in the Main Menu — extra noise
    # is cheaper than missing a folder the user actually cares about.
    for system_dir in sorted(_safe_iterdir(media)):
        if not system_dir.is_dir() or system_dir.name == "Frontend":
            continue
        for bucket_label in ("Special A", "Special B"):
            out.extend(_collect_files(
                system_dir / "Images" / bucket_label,
                scope=system_dir.name, bucket=bucket_label,
            ))
    return out


def filter_assets(
    assets: Iterable[ThemeAsset],
    *,
    system: Optional[str] = None,
    keyword: Optional[str] = None,
) -> list[ThemeAsset]:
    """Return *assets* narrowed by an optional system + filename keyword.

    *system* matches ``ThemeAsset.scope`` exactly (case-sensitive — the
    on-disk folder names are the source of truth). *keyword* is a
    case-insensitive substring match against the filename, useful for
    "show me everything that might be Xbox glyphs" via ``"xbox"``.
    """
    out = list(assets)
    if system:
        out = [a for a in out if a.scope == system]
    if keyword:
        kw = keyword.lower()
        out = [a for a in out if kw in a.path.name.lower()]
    return out


def has_swf_themes(config: Config) -> bool:
    """Quick heuristic: are any frontend overlays embedded inside SWFs?

    Used by the CLI / GUI to surface a "your glyphs may live inside
    `default.zip` (Flash) — SpinDoctor can't edit those" warning when
    a scan returns no PNG hits. Looks at the Main Menu themes folder
    only; per-system theme zips are a different concern (per-game
    art, not frontend overlays).
    """
    if not config.hyperspin_dir:
        return False
    main_themes = (Path(config.hyperspin_dir) / "Media" / "Main Menu"
                   / "Themes")
    if not main_themes.exists():
        return False
    return any(p.suffix.lower() in {".swf", ".zip"}
               for p in _safe_iterdir(main_themes))


# ─── Apply / undo ─────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class SwapPlan:
    """One source→target swap. Filename-based matching, so a single
    source file can produce multiple :class:`SwapPlan` entries (e.g.
    ``select.png`` exists under several systems' Special A folders)."""
    source: Path
    target: Path
    target_scope: str
    target_bucket: str


@dataclass
class ApplyResult:
    """Outcome of :func:`apply_plan`. Counts plus a manifest pointer
    so the caller can surface "view manifest" / "undo" links."""
    swapped: int = 0
    skipped: list[tuple[Path, str]] = field(default_factory=list)
    manifest_path: Optional[Path] = None


@dataclass
class PackCreateResult:
    """Outcome of :func:`create_pack`."""
    files_copied: int = 0
    bytes_copied: int = 0
    skipped: list[tuple[Path, str]] = field(default_factory=list)
    output_dir: Optional[Path] = None


def _enumerate_source_pack(source_dir: Path) -> dict[str, Path]:
    """Map lowercase filename → source Path for every overlay-extension
    file in *source_dir* (recursively).

    Filename collisions across sub-folders pick the first one found
    by ``rglob`` — community packs almost never have collisions, and
    the alternative (refusing to apply on collision) is more annoying
    than helpful in practice.
    """
    out: dict[str, Path] = {}
    for path in source_dir.rglob("*"):
        if not path.is_file() or path.name.startswith("."):
            continue
        ext = path.suffix.lower()
        if ext not in _OVERLAY_EXTS:
            continue
        out.setdefault(path.name.lower(), path)
    return out


def plan_apply(
    config: Config,
    source_dir: Path,
    *,
    target: Optional[str] = None,
    systems: Optional[list[str]] = None,
) -> list[SwapPlan]:
    """Build the list of swaps for replacing frontend art with *source_dir*.

    *target* narrows the candidate pool (single scope):

    * ``None`` or ``"all"`` — every Frontend / Special A / Special B file.
    * ``"frontend"`` — only the universal ``Media/Frontend/Images``
      bucket. Useful when a pack is generic (no per-system art).
    * any other string — treated as a system name; only that system's
      Special A/B folders are considered.

    *systems* accepts a list of system names (e.g. ``["MAME", "Sega
    Naomi"]``). When provided it overrides *target* for the system-name
    filtering step: only those systems' Special A/B folders are
    considered. Useful for applying a pack to several wheels at once
    without touching the universal Frontend bucket.

    Each match is one :class:`SwapPlan`. A source file with no matching
    target name is dropped silently (the source pack just has spare
    files that don't apply to this cabinet).
    """
    sources = _enumerate_source_pack(source_dir)
    if not sources:
        return []

    all_targets = scan_frontend_art(config)
    # Community packs commonly use Images/Special A, which is not our
    # scope/bucket layout. Only a matching cabinet scope establishes identity.
    structured = any(
        (source_dir / t.scope / t.bucket.replace(" / ", "/")).is_dir()
        for t in all_targets
    )

    if systems:
        wanted = {name.casefold() for name in systems}
    elif target and target.lower() != "all":
        wanted = {target.casefold()}
    else:
        wanted = None
    targets = [t for t in all_targets if wanted is None or t.scope.casefold() in wanted]

    plans: list[SwapPlan] = []
    for t in targets:
        # A pack exported by create_pack carries scope and bucket identity.
        # Prefer that exact location over a generic filename-only community pack.
        scoped = source_dir / t.scope / t.bucket.replace(" / ", "/") / t.path.name
        src = (scoped if scoped.is_file() else None) if structured else sources.get(t.path.name.lower())
        if src is None:
            continue
        plans.append(SwapPlan(
            source=src,
            target=t.path,
            target_scope=t.scope,
            target_bucket=t.bucket,
        ))
    return plans


def scopes_without_art(config: Config, names: Iterable[str]) -> list[str]:
    """The *names* (systems, or "frontend") no frontend art is filed under:
    misspelled ones, and systems with no Special A or Special B pictures.
    :func:`plan_apply` finds nothing for them."""
    names = list(names)
    if not names:
        return []
    known = {a.scope.casefold() for a in scan_frontend_art(config)}
    return [n for n in names if n.casefold() not in known]


def apply_plan(
    plans: Iterable[SwapPlan],
    *,
    manifest_dir: Optional[Path] = None,
) -> ApplyResult:
    """Execute *plans*, backing up every overwritten file under a
    timestamped manifest folder.

    For each plan: copy ``target`` to ``<manifest_dir>/<run>/backup/...``
    preserving the original's relative path under ``Media/``, add the
    swap to the JSON manifest at the run's root, then put ``source`` in
    ``target``'s place. :func:`undo_plan` can reverse the run later (or
    :func:`spindoctor.cli.undo` via the Undo Center), also one that was
    killed halfway: a swap is in the manifest before it happens, and
    undoing one that didn't happen puts back the file that is there.

    On any I/O error the target stays as it was and the failed entry
    leaves the manifest. Callers see a non-zero ``skipped`` count and
    can re-run with the failures fixed.
    """
    base = manifest_dir or THEMES_DIR
    base.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    run_dir = unique_path(base / f"theme-apply-{stamp}")
    run_dir.mkdir()
    backup_root = run_dir / "backup"

    result = ApplyResult()
    swap_records: list[dict] = []
    manifest_path = run_dir / _MANIFEST_FILENAME
    data = {"timestamp": stamp, "swaps": swap_records}

    plans_list = list(plans)
    for p in plans_list:
        recorded = len(swap_records)
        try:
            # Mirror the on-disk relative path under backup/ so we can
            # walk it back the same way during undo. Using the bytes
            # under "Media/" as the key keeps the path portable
            # between Windows and POSIX.
            try:
                rel = p.target.relative_to(p.target.anchor)
            except ValueError:
                rel = Path(p.target.name)
            backup = backup_root / rel
            backup.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(p.target, backup)
            swap_records.append({
                "source": str(p.source),
                "target": str(p.target),
                "backup": str(backup),
                "target_scope": p.target_scope,
                "target_bucket": p.target_bucket,
                # What the target holds once swapped, so undo can tell it
                # from a file that took its place later.
                "installed": _content(Path(os.path.realpath(p.source))),
            })
            checkpoint(manifest_path, data)
            copy_replace(p.source, p.target)
        except OSError as exc:
            result.skipped.append((p.target, str(exc)))
            del swap_records[recorded:]
            continue
        result.swapped += 1

    if swap_records:
        if result.skipped:
            try:
                checkpoint(manifest_path, data)
            except OSError:
                pass    # the one on disk also lists a swap that failed: undoing it changes nothing
        result.manifest_path = manifest_path
    else:
        # No swaps applied — clean up the run folder so we don't litter
        # ~/.spindoctor with empty manifests. Every target is still the
        # file its backup was made from.
        try:
            shutil.rmtree(run_dir)
        except OSError:
            pass
    return result


def _in_place(entry: dict, target: Path, backup: Path) -> str:
    """What is at a swap's *target* now: ``"gone"``, ``"original"`` (the file
    the swap replaced), ``"installed"`` (the pack's), ``"changed"`` (another
    file since), or ``"unknown"`` when an older record doesn't say what was
    installed and the pack's file is gone or isn't the same any more."""
    real = Path(os.path.realpath(target))   # a swap writes through a link
    if not real.exists():
        return "gone"
    if _holds(real, _content(backup)):
        return "original"
    installed = entry.get("installed")
    if installed:
        return "installed" if _holds(real, installed) else "changed"
    source = Path(entry.get("source") or "")
    if source.is_file() and _holds(real, _content(Path(os.path.realpath(source)))):
        return "installed"
    return "unknown"


def _newer_runs(manifest_path: Path) -> Callable[[Path], str]:
    """A function that names the run, made after the one in *manifest_path*,
    whose picture is at a path now (its folder's name, or ``""``)."""
    def place(path) -> str:
        return os.path.normcase(os.path.realpath(path))

    @functools.lru_cache(maxsize=None)
    def later() -> dict:
        found: dict[str, list] = {}
        manifests = list_manifests(manifest_path.parent.parent)
        for other in manifests[:manifests.index(manifest_path)] if manifest_path in manifests else []:
            try:
                for entry in json.loads(other.read_text(encoding="utf-8")).get("swaps", []):
                    if not entry.get("undone"):
                        found.setdefault(place(entry["target"]), []).append(
                            (other.parent.name, entry, Path(entry["backup"])))
            except (OSError, ValueError, AttributeError, KeyError, TypeError):
                continue
        return found

    return lambda path: next((name for name, entry, backup in later().get(place(path), ())
                              if _in_place(entry, path, backup) == "installed"), "")


def _state(entry: dict, newer_run: Callable[[Path], str]) -> tuple[str, str]:
    """:func:`_in_place` for a swap, and the newer run whose picture is there
    (see :func:`_newer_runs`), if that is why it is ``"changed"``."""
    target = Path(entry["target"])
    there = _in_place(entry, target, Path(entry["backup"]))
    # An older record can take a newer run's picture for its own.
    unsure = there == "changed" or (there in ("installed", "unknown") and not entry.get("installed"))
    newer = newer_run(target) if unsure else ""
    return ("changed" if newer else there), newer


def _restore_swaps(manifest_path: Path, system: Optional[str] = None) -> dict:
    data = json.loads(manifest_path.read_text(encoding="utf-8"))
    newer_run = _newer_runs(manifest_path)
    result: dict = {"restored": 0, "errors": []}
    kept_dir = manifest_path.with_suffix(".kept")
    unknown = 0

    def note(text: str) -> None:
        result.setdefault("notes", []).append(text)

    def keep(entry: dict, path: Path) -> Path:
        folder = kept_dir / str(entry.get("target_scope") or "") / str(entry.get("target_bucket") or "").replace(" / ", "/")
        folder.mkdir(parents=True, exist_ok=True)
        place = unique_path(folder / Path(entry["target"]).name)
        shutil.copy2(path, place)
        return place

    # Last first: where two system folders are one real folder, the second
    # swap's backup is the first one's picture.
    for entry in reversed(data.get("swaps", [])):
        if entry.get("undone") or (system is not None and entry.get("target_scope") != system):
            continue
        backup = Path(entry["backup"])
        target = Path(entry["target"])
        if not backup.exists():
            result["errors"].append(f"backup file missing, cannot restore: {target}")
            continue
        try:
            there, newer = _state(entry, newer_run)
            if there == "changed":
                if newer:
                    note(f"left alone, as a newer run put another picture there: {target}. "
                         f"Undo {newer} first, then this run again.")
                else:
                    if not (entry.get("kept") and Path(entry["kept"]).exists()):
                        entry["kept"] = str(keep(entry, backup))
                    note(f"left alone, as it was changed or replaced since the swap: {target} "
                         f"(a copy of the file the swap replaced is in {entry['kept']})")
                entry["left_alone"] = True
                result.setdefault("kept", []).append(target)
                continue
            if there == "unknown":
                keep(entry, target)
                unknown += 1
            if there != "original":
                target.parent.mkdir(parents=True, exist_ok=True)
                copy_replace(backup, target)
            result["restored"] += 1
            entry["undone"] = True
        except OSError as exc:
            result["errors"].append(f"could not restore {target}: {exc}")
    if unknown:
        note("This swap was made by an older SpinDoctor, which didn't record what it put in, so undo can't tell "
             f"whether {unknown} file(s) were replaced since. What was there is now in {kept_dir}, not deleted. "
             "Delete that folder once nothing in it is missed.")
    try:
        checkpoint(manifest_path, data)
    except OSError as exc:
        result["errors"].append(f"Could not mark the swap as undone: {exc}")
    return result


def undo_plan(manifest_path: Path) -> dict:
    """Put back the files the run in *manifest_path* replaced.

    Returns ``{"restored": int, "errors": list[str]}``, with missing backups
    and files that cannot be restored in ``errors``.  A file changed or
    replaced since the run stays: its path is in ``"kept"`` and the one the
    run replaced goes to ``manifest.kept`` beside the manifest.  ``"notes"``
    says so; both keys are only there when there is something to say.

    What is done is marked in the manifest and never done again
    (:func:`is_undone`); what failed, or was left alone, can be tried again.
    """
    return _restore_swaps(manifest_path)


def is_undone(manifest_path: Path) -> bool:
    """Whether every swap of the run in *manifest_path* was undone."""
    try:
        swaps = json.loads(manifest_path.read_text(encoding="utf-8")).get("swaps")
        return bool(swaps) and all(entry.get("undone") for entry in swaps)
    except (OSError, ValueError, AttributeError):
        return False


def _can_undo(manifest_path: Path) -> bool:
    """Whether undoing the run in *manifest_path* would do something: not when
    an earlier undo only left files alone that are still changed."""
    newer_run = _newer_runs(manifest_path)
    try:
        swaps = json.loads(manifest_path.read_text(encoding="utf-8")).get("swaps")
        return not swaps or any(
            not e.get("undone") and not (e.get("left_alone") and _state(e, newer_run)[0] == "changed")
            for e in swaps)
    except (OSError, ValueError, AttributeError, KeyError, TypeError):
        return True     # the undo says what is wrong with it


def list_manifests(manifest_dir: Optional[Path] = None) -> list[Path]:
    """Return every existing theme-apply manifest, newest first.

    Used by the CLI's ``--list-manifests`` flag and the GUI's "List
    manifests" button — the same shape every other reversible
    SpinDoctor command exposes.
    """
    base = manifest_dir or THEMES_DIR
    if not base.exists():
        return []
    out: list[Path] = []
    for run_dir in base.iterdir():
        if not run_dir.is_dir():
            continue
        manifest = run_dir / _MANIFEST_FILENAME
        if manifest.exists():
            out.append(manifest)
    # By the time in the folder's name: an undo writes to the manifest.
    out.sort(key=lambda p: numbered_path_key(p.parent), reverse=True)
    return out


def find_latest_manifest(manifest_dir: Optional[Path] = None) -> Optional[Path]:
    """The newest run from :func:`list_manifests` that undo can do something
    for, or ``None`` when there is none."""
    return next((m for m in list_manifests(manifest_dir) if _can_undo(m)), None)


def undo_plan_system(manifest_path: Path, system: str) -> dict:
    """Restore only the files belonging to *system* from *manifest_path*.

    Like :func:`undo_plan` but scoped to a single ``target_scope`` so
    a multi-system swap can be partially reversed — e.g. roll back
    "Sega Naomi" without touching every other wheel the pack touched.

    Returns what :func:`undo_plan` does.
    """
    return _restore_swaps(manifest_path, system)


def list_systems_in_manifest(manifest_path: Path) -> list[str]:
    """Return the unique system names (``target_scope`` values) recorded
    in *manifest_path*, sorted alphabetically.

    Used by the GUI's per-system revert picker to populate a dropdown
    without parsing the JSON twice.
    """
    try:
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    scopes: set[str] = set()
    for entry in data.get("swaps", []):
        scope = entry.get("target_scope", "")
        if scope:
            scopes.add(scope)
    return sorted(scopes)


def create_pack(
    config: Config,
    output_dir: Path,
    *,
    target: Optional[str] = None,
) -> PackCreateResult:
    """Snapshot the cabinet's current Frontend / Special A / Special B art
    into a directory tree shaped like a community pack.

    Walks the same folders :func:`scan_frontend_art` covers and copies
    each overlay file to::

        <output_dir>/<scope>/<bucket>/<filename>

    where ``scope`` is ``"Frontend"`` or the system name, and ``bucket``
    is ``"Frontend/Images"``, ``"Special A"``, or ``"Special B"``. The
    resulting tree is accepted by :func:`plan_apply` (and its CLI
    counterpart ``theme-apply``) so users can back up, share, or
    migrate their art alongside a library migration.

    *target* narrows which art is snapshotted:

    * ``None`` / ``"all"`` — everything (default).
    * ``"frontend"`` — only ``Media/Frontend/Images``.
    * any other string — only that system's Special A/B buckets.
    """
    assets = scan_frontend_art(config)
    if target and target.lower() not in ("", "all"):
        if target.lower() == "frontend":
            assets = [a for a in assets if a.scope == "Frontend"]
        else:
            assets = [a for a in assets if a.scope == target]

    output_dir.mkdir(parents=True, exist_ok=True)
    result = PackCreateResult(output_dir=output_dir)

    for asset in assets:
        # "Frontend / Images" → "Frontend/Images"; "Special A" stays as-is.
        bucket_path = asset.bucket.replace(" / ", "/")
        dest_dir = output_dir / asset.scope / bucket_path
        dest = dest_dir / asset.path.name
        try:
            dest_dir.mkdir(parents=True, exist_ok=True)
            shutil.copy2(asset.path, dest)
            result.files_copied += 1
            result.bytes_copied += asset.size_bytes
        except OSError as exc:
            result.skipped.append((asset.path, str(exc)))

    return result
