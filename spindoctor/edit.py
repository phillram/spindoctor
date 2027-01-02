"""Batch metadata editing and atomic game rename / clone.

Two related features that share infrastructure:

* **Batch edit** — set / clear / append / prepend metadata fields (genre,
  year, manufacturer, rating, description) across many games in one shot
  with simple filters.  Replaces the most painful HyperHQ workflow.
* **Rename / clone** — change a game's identity in one atomic operation
  that updates the ROM file, the database ``<game>`` entry, every media
  slot (wheel/snap/video/theme/...) and any RocketLauncher per-game files.
  Disc sheets (``.cue``, ``.gdi``, ``.m3u``) then name the renamed files.
  A rename also edits what else names the game: :mod:`spindoctor.rename_refs`.
  ``clone`` is the same plan but copies instead of renaming, so users can
  stand up a hack/translation alongside the original.

Both produce a JSON manifest under ``~/.spindoctor/`` (``edits/`` or
``renames/``) so the action can be reversed with one command, mirroring
:mod:`spindoctor.misplaced` and :mod:`spindoctor.curate`.
"""
from __future__ import annotations

import filecmp
import fnmatch
import json
import os
import re
import shutil
import tempfile
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime
from pathlib import Path
from typing import Iterable, Optional

from .config import CONFIG_DIR, Config, get_rom_extensions
from .database import _LETTER_STOP_ATTRS, GameEntry, load_database
from .discs import rename_in_sheet, sheet_target
from .media import MEDIA_DIR_MAP, MEDIA_EXTENSIONS
from .rocketlauncher import (
    _read_system_default_emulator,
    _read_windows_text_with_encoding,
    _win_safe_stem,
    guess_emulator,
)
from ._text import decode_windows_text
from ._utils import (
    _WIN_FILENAME_FORBIDDEN,
    atomic_write_bytes,
    move_no_replace,
    numbered_path_key,
    unique_path,
    win_safe_folder,
)
from ._undo import (
    begin_step, checkpoint, complete_step, finish_undo, pack_bytes, undo_entries, unpack_bytes,
)


EDIT_DIR = CONFIG_DIR / "edits"
RENAME_DIR = CONFIG_DIR / "renames"
EDIT_MANIFEST_PREFIX = "edit-"
RENAME_MANIFEST_PREFIX = "rename-"

# Editable metadata fields. Description doubles as the display name field
# used by HyperSpin wheels. ``players`` is modeled on ``GameEntry`` and
# emitted as ``<players>N</players>`` when non-empty.
EDITABLE_FIELDS: tuple[str, ...] = (
    "description",
    "genre",
    "year",
    "manufacturer",
    "rating",
    "players",
)

# Search-by-image, snap, video, theme — same set audit.check_media looks at.
ALL_MEDIA_TYPES: tuple[str, ...] = tuple(MEDIA_DIR_MAP.keys())

# Image / video / sound extension probes used when a slot's stored
# extension differs from the canonical one in MEDIA_EXTENSIONS.
_PROBE_EXTS: dict[str, tuple[str, ...]] = {
    "wheel":      (".png", ".jpg", ".jpeg"),
    "background": (".jpg", ".jpeg", ".png"),
    "artwork":    (".png", ".jpg", ".jpeg"),
    "title":      (".png", ".jpg", ".jpeg"),
    "snap":       (".png", ".jpg", ".jpeg"),
    "fade":       (".png", ".jpg", ".jpeg"),
    "video":      (".mp4", ".avi", ".flv", ".mkv"),
    "trailer":    (".mp4", ".avi", ".flv", ".mkv"),
    "sound":      (".mp3", ".wav", ".ogg"),
    "theme":      (".zip", ".swf"),
}


# ─── batch edit dataclasses ───────────────────────────────────────────────────


@dataclass
class EditFilter:
    """Filter criteria for selecting games out of one system's database."""
    system: str
    name_pattern: Optional[str] = None
    genre: Optional[str] = None
    year_range: Optional[tuple[int, int]] = None
    manufacturer: Optional[str] = None
    missing_field: Optional[str] = None


@dataclass
class EditChange:
    """One mutation applied to a metadata field."""
    field: str
    value: str = ""
    mode: str = "set"  # set | clear | append | prepend

    def __post_init__(self) -> None:
        if self.mode not in ("set", "clear", "append", "prepend"):
            raise ValueError(
                f"EditChange.mode must be set/clear/append/prepend, got {self.mode!r}"
            )
        if self.field not in EDITABLE_FIELDS:
            raise ValueError(
                f"EditChange.field must be one of {EDITABLE_FIELDS}, got {self.field!r}"
            )


@dataclass
class EditResult:
    """Outcome of editing a single game."""
    game_name: str
    field_changes: dict[str, tuple[str, str]] = field(default_factory=dict)
    skipped: bool = False
    reason: str = ""
    # Undo only: fields left alone because they no longer hold what the edit
    # wrote, as (value now, value before the edit).
    changed_since: dict[str, tuple[str, str]] = field(default_factory=dict)


# ─── filter helpers ───────────────────────────────────────────────────────────


def _year_int(value: str) -> Optional[int]:
    """Pull a 4-digit year out of a string like "1986" or "(c) 1986"."""
    if not value:
        return None
    m = re.search(r"(19|20)\d{2}", value)
    if not m:
        return None
    try:
        return int(m.group(0))
    except ValueError:
        return None


def parse_year_range(spec: str) -> tuple[int, int]:
    """Parse "1980-1989", "1986", "1980-" or "-1989" into an inclusive range."""
    spec = (spec or "").strip()
    if not spec:
        raise ValueError("year range is empty")
    if "-" in spec:
        lo_s, _, hi_s = spec.partition("-")
        lo_s, hi_s = lo_s.strip(), hi_s.strip()
        lo = int(lo_s) if lo_s else 0
        hi = int(hi_s) if hi_s else 9999
    else:
        lo = hi = int(spec)
    if lo > hi:
        raise ValueError(f"year range inverted: {spec}")
    return (lo, hi)


def parse_filter_clause(clause: str) -> tuple[str, str]:
    """Split a ``key=value`` filter clause; raises on malformed input."""
    if "=" not in clause:
        raise ValueError(f"filter must be key=value, got {clause!r}")
    key, _, value = clause.partition("=")
    key = key.strip().lower()
    value = value.strip()
    if not key:
        raise ValueError(f"filter has empty key: {clause!r}")
    return key, value


def build_filter(system: str, clauses: Iterable[str]) -> EditFilter:
    """Translate ``--filter k=v`` strings into an :class:`EditFilter`."""
    f = EditFilter(system=system)
    for clause in clauses:
        key, value = parse_filter_clause(clause)
        if key == "name":
            f.name_pattern = value
        elif key == "genre":
            f.genre = value
        elif key == "manufacturer":
            f.manufacturer = value
        elif key == "year":
            f.year_range = parse_year_range(value)
        elif key == "missing":
            field_name = value.lower()
            if field_name not in EDITABLE_FIELDS:
                raise ValueError(
                    f"--filter missing={value!r} not in {EDITABLE_FIELDS}"
                )
            f.missing_field = field_name
        else:
            raise ValueError(
                f"unknown filter key {key!r}; "
                f"expected one of name/genre/manufacturer/year/missing"
            )
    return f


def genre_matches(genre: Optional[str], wanted: str) -> bool:
    """The whole genre, ignoring case; ``*`` and ``?`` wildcards are allowed
    (``Shoot*`` matches "Shooter" and "Shooter / Flying")."""
    have = (genre or "").strip().lower()
    want = wanted.strip().lower()
    if "*" in want or "?" in want:
        return fnmatch.fnmatchcase(have, want)
    return have == want


def _matches(filters: EditFilter, game: GameEntry) -> bool:
    if filters.name_pattern:
        pat = filters.name_pattern
        target = (game.description or game.name)
        if not (
            fnmatch.fnmatchcase(game.name, pat)
            or fnmatch.fnmatchcase(target, pat)
            or fnmatch.fnmatchcase(game.name.lower(), pat.lower())
            or fnmatch.fnmatchcase(target.lower(), pat.lower())
        ):
            return False
    if filters.genre and not genre_matches(game.genre, filters.genre):
        return False
    if filters.manufacturer and (
        filters.manufacturer.lower() not in (game.manufacturer or "").lower()
    ):
        return False
    if filters.year_range:
        y = _year_int(game.year)
        lo, hi = filters.year_range
        if y is None or y < lo or y > hi:
            return False
    if filters.missing_field:
        current = getattr(game, filters.missing_field, "") or ""
        if current.strip():
            return False
    return True


def find_matching_games(config: Config, filters: EditFilter) -> list[GameEntry]:
    """Return every game in *filters.system* matching all clauses."""
    db = load_database(filters.system, config.databases_dir)
    return [g for g in db.games().values() if _matches(filters, g)]


# ─── batch edit apply / undo ──────────────────────────────────────────────────


def _current_value(game: GameEntry, field_name: str) -> str:
    return getattr(game, field_name, "") or ""


def _apply_change(current: str, change: EditChange) -> str:
    if change.mode == "set":
        return change.value
    if change.mode == "clear":
        return ""
    if change.mode == "append":
        if not current:
            return change.value
        sep = "" if current.endswith((" ", ",")) else " "
        return f"{current}{sep}{change.value}"
    if change.mode == "prepend":
        if not current:
            return change.value
        return f"{change.value} {current}"
    return current  # unreachable — guarded in __post_init__


def plan_batch_edit(
    games: list[GameEntry],
    changes: list[EditChange],
) -> dict[str, dict[str, tuple[str, str]]]:
    """Compute per-game, per-field ``(before, after)`` for *games*.

    Pure function — does not mutate the games or touch disk.  Skips fields
    not present on :class:`GameEntry` (e.g. ``players``) so an upcoming
    schema extension can use the same plan code.
    """
    plan: dict[str, dict[str, tuple[str, str]]] = {}
    for game in games:
        per_game: dict[str, tuple[str, str]] = {}
        for change in changes:
            if not hasattr(game, change.field):
                continue
            before = _current_value(game, change.field)
            after = _apply_change(before, change)
            if before == after:
                continue
            per_game[change.field] = (before, after)
        if per_game:
            plan[game.name] = per_game
    return plan


def apply_batch_edit(
    config: Config,
    system: str,
    games: list[GameEntry],
    changes: list[EditChange],
    output_dir: Optional[Path] = None,
    manifest_dir: Optional[Path] = None,
) -> tuple[list[EditResult], Optional[Path]]:
    """Apply *changes* to each of *games* and persist the database.

    Writes a single ``.bak`` (the database's own ``save`` mechanism) and a
    JSON manifest under ``~/.spindoctor/edits/`` recording each game's
    before-snapshot so :func:`undo_batch_edit` can restore them.
    """
    if not games or not changes:
        return [], None
    return _apply_edit_plan(
        config, system, games, plan_batch_edit(games, changes),
        [{"field": c.field, "value": c.value, "mode": c.mode} for c in changes],
        output_dir=output_dir, manifest_dir=manifest_dir,
    )


def _apply_edit_plan(
    config: Config,
    system: str,
    games: list[GameEntry],
    plan: dict[str, dict[str, tuple[str, str]]],
    manifest_changes: list[dict],
    output_dir: Optional[Path] = None,
    manifest_dir: Optional[Path] = None,
) -> tuple[list[EditResult], Optional[Path]]:
    """Write *plan* (game → field → (before, after)) and its undo manifest."""
    db = load_database(system, config.databases_dir)
    db.ensure_writable()

    results: list[EditResult] = []
    manifest_entries: list[dict] = []
    for game in games:
        per_game = plan.get(game.name)
        if not per_game:
            results.append(EditResult(
                game_name=game.name, skipped=True, reason="no field changes",
            ))
            continue
        live = db.get(game.name)
        if live is None:
            results.append(EditResult(
                game_name=game.name, skipped=True, reason="missing in database",
            ))
            continue

        before_snapshot = {
            f: getattr(live, f, "") or ""
            for f in EDITABLE_FIELDS if hasattr(live, f)
        }

        for field_name, (_before, after) in per_game.items():
            setattr(live, field_name, after)
        db.update_game(live)

        results.append(EditResult(
            game_name=game.name,
            field_changes=per_game,
        ))
        manifest_entries.append({
            "game": game.name,
            "before": before_snapshot,
            "changes": {k: list(v) for k, v in per_game.items()},
        })

    if not manifest_entries:
        return results, None

    out_dir = manifest_dir or EDIT_DIR
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    manifest_path = unique_path(out_dir / f"{EDIT_MANIFEST_PREFIX}{stamp}.json")
    checkpoint(manifest_path, {
        "timestamp": stamp,
        "system": system,
        "db_output": output_dir is not None,
        "db_path": str(output_dir / "Databases" / system / f"{system}.xml"
                       if output_dir is not None else db.xml_path),
        "changes": manifest_changes,
        "games": manifest_entries,
    })
    # Recovery must exist before replacing the database, not afterward.
    _tmp = config.effective_atomic_tmp_dir
    if output_dir is not None:
        target = output_dir / "Databases" / system / f"{system}.xml"
        db.save(output_path=target, tmp_dir=_tmp)
    else:
        _bak_dir = Path(config.backup_dir) if getattr(config, "backup_dir", "") else None
        db.save(backup_dir=_bak_dir, tmp_dir=_tmp)
    return results, manifest_path


def _value_as_read(game_name: str, field_name: str, written: str) -> str:
    """What the database gives back for a field saved as *written*: no outer
    spaces, and the game's name for an empty description."""
    return written.strip() or (game_name if field_name == "description" else "")


def undo_batch_edit(
    manifest_path: Path,
    config: Config,
) -> list[EditResult]:
    """Put back the fields the edit in *manifest* changed.

    A field changed again since (by hand or by another command) keeps its
    value: the result's ``changed_since`` says so, and the manifest stays with
    only those fields, so it can still be undone once the later change is.
    The manifest's ``before`` holds every editable field of the game, so the
    fields to restore are the ones its ``changes`` name.
    """
    data = json.loads(manifest_path.read_text(encoding="utf-8"))
    system = data.get("system", "")
    if not system:
        raise ValueError(f"manifest missing 'system': {manifest_path}")

    if data.get("db_output") and data.get("db_path"):
        from .database import HyperspinDatabase
        db = HyperspinDatabase(system, Path(data["db_path"]))
        db.load()
    else:
        db = load_database(system, config.databases_dir)
    results: list[EditResult] = []
    left: list[dict] = []
    for entry in data.get("games", []):
        name = entry.get("game", "")
        changes = entry.get("changes") or {}
        live = db.get(name)
        if live is None:
            results.append(EditResult(
                game_name=name, skipped=True, reason="missing in database",
            ))
            continue
        reverted: dict[str, tuple[str, str]] = {}
        changed_since: dict[str, tuple[str, str]] = {}
        for field_name, (prior, after) in changes.items():
            if not hasattr(live, field_name):
                continue
            current = _current_value(live, field_name)
            if current == prior:
                continue
            if current != _value_as_read(name, field_name, after):
                changed_since[field_name] = (current, prior)
                continue
            reverted[field_name] = (current, prior)
            setattr(live, field_name, prior)
        if reverted:
            db.update_game(live)
        if changed_since:
            left.append({**entry, "changes": {f: changes[f] for f in changed_since}})
        results.append(EditResult(
            game_name=name, field_changes=reverted, changed_since=changed_since,
            skipped=not reverted,
            reason="" if reverted else
                   "changed since the edit" if changed_since else "no changes to revert",
        ))

    if any(r.field_changes for r in results):
        db.save(tmp_dir=config.effective_atomic_tmp_dir)
    try:
        if left:
            checkpoint(manifest_path, {**data, "games": left})
        else:
            manifest_path.unlink()
    except OSError:
        pass
    return results


# ─── batch edit from a CSV ────────────────────────────────────────────────────


def read_edit_csv(path: Path) -> tuple[list[tuple[int, str, dict[str, str]]], list[str]]:
    """Read a ``batch-edit --from-csv`` file: ``(rows, problems)``.

    The first line names the columns: ``game`` (the database name) and one
    column per field in :data:`EDITABLE_FIELDS`, in any case.  *rows* are
    ``(line, game, {field: value})``; empty cells are left out, so they leave
    the field as it is.  Comma, tab or semicolon separated; UTF-8 (with or
    without BOM), else Windows-1252.  *problems* is what stops the edit: no
    ``game`` column, a column that isn't a field or is there twice, a value
    under a column with no name, a row with values but no game name, a value
    with a line break.
    """
    import csv
    import io

    data = path.read_bytes()
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = data.decode("cp1252", errors="replace")
    first = text.split("\n", 1)[0]
    delimiter = ","
    if "," not in first:
        delimiter = "\t" if "\t" in first else (";" if ";" in first else ",")
    reader = csv.reader(io.StringIO(text, newline=""), delimiter=delimiter)
    header = [h.strip() for h in next(reader, [])]
    problems: list[str] = []
    game_col: Optional[int] = None
    columns: dict[int, str] = {}
    for i, name in enumerate(header):
        low = name.lower()
        if low == "game":
            if game_col is None:
                game_col = i
            else:
                problems.append(f"{path.name}: column 'game' is there twice")
        elif not name:
            continue
        elif low in EDITABLE_FIELDS:
            if low in columns.values():
                problems.append(f"{path.name}: column {low} is there twice")
            else:
                columns[i] = low
        else:
            problems.append(f"{path.name}: column {name!r} isn't a field batch-edit knows "
                            f"({', '.join(EDITABLE_FIELDS)})")
    if game_col is None:
        problems.append(f"{path.name}: the first line has no 'game' column "
                        "(the game's name in the database)")
        return [], problems
    if not columns and not problems:
        problems.append(f"{path.name}: the first line names no field beside 'game' "
                        f"({', '.join(EDITABLE_FIELDS)})")
    rows: list[tuple[int, str, dict[str, str]]] = []
    for row in reader:
        line = reader.line_num
        if not any(cell.strip() for cell in row):
            continue
        if any(cell.strip() for i, cell in enumerate(row)
               if i >= len(header) or not header[i]):
            problems.append(f"{path.name} line {line}: a value under a column with no name")
        game = row[game_col].strip() if game_col < len(row) else ""
        if not game:
            problems.append(f"{path.name} line {line}: no game name")
            continue
        values: dict[str, str] = {}
        for i, field_name in columns.items():
            value = row[i].strip() if i < len(row) else ""
            if "\n" in value or "\r" in value:
                problems.append(f"{path.name} line {line}: the {field_name} of {game} "
                                "has a line break")
            elif value:
                values[field_name] = value
        rows.append((line, game, values))
    return rows, problems


def plan_csv_edit(
    games: dict[str, GameEntry],
    rows: list[tuple[int, str, dict[str, str]]],
) -> tuple[dict[str, dict[str, tuple[str, str]]], dict[str, int],
           list[tuple[int, str]], list[str]]:
    """Match *rows* from :func:`read_edit_csv` to *games* (name → entry).

    Returns ``(plan, matched, unknown, problems)``: the plan as
    :func:`plan_batch_edit` gives it, each matched game's CSV line, the
    ``(line, game)`` rows naming no game, and the games with two rows.
    A row's game is the database name as written, else the one name that
    differs from it only in case; nothing else is guessed.  Two rows for one
    game are a problem, not "the later one wins".
    """
    by_lower: dict[str, list[str]] = {}
    for name in games:
        by_lower.setdefault(name.lower(), []).append(name)
    plan: dict[str, dict[str, tuple[str, str]]] = {}
    matched: dict[str, int] = {}
    unknown: list[tuple[int, str]] = []
    problems: list[str] = []
    for line, game, values in rows:
        name: Optional[str] = game if game in games else None
        if name is None:
            same = by_lower.get(game.lower(), [])
            name = same[0] if len(same) == 1 else None
        if name is None:
            unknown.append((line, game))
            continue
        if name in matched:
            problems.append(f"line {line}: {name} has a row already (line {matched[name]}); "
                            "give each game one row")
            continue
        matched[name] = line
        per_game: dict[str, tuple[str, str]] = {}
        for field_name, after in values.items():
            before = _current_value(games[name], field_name)
            if before != after:
                per_game[field_name] = (before, after)
        if per_game:
            plan[name] = per_game
    return plan, matched, unknown, problems


def apply_csv_edit(
    config: Config,
    system: str,
    games: list[GameEntry],
    plan: dict[str, dict[str, tuple[str, str]]],
    source: str,
    output_dir: Optional[Path] = None,
    manifest_dir: Optional[Path] = None,
) -> tuple[list[EditResult], Optional[Path]]:
    """Write a :func:`plan_csv_edit` plan, as :func:`apply_batch_edit` does.

    The manifest's ``changes`` name each field the CSV changed, with mode
    ``csv`` and the CSV's file name (*source*); ``--undo`` reads only its
    per-game before-snapshot, as for any batch edit.
    """
    if not games or not plan:
        return [], None
    fields = [f for f in EDITABLE_FIELDS if any(f in p for p in plan.values())]
    return _apply_edit_plan(
        config, system, games, plan,
        [{"field": f, "value": source, "mode": "csv"} for f in fields],
        output_dir=output_dir, manifest_dir=manifest_dir,
    )


# ─── manifest helpers ─────────────────────────────────────────────────────────


def list_edit_manifests() -> list[Path]:
    if not EDIT_DIR.exists():
        return []
    return sorted(EDIT_DIR.glob(f"{EDIT_MANIFEST_PREFIX}*.json"), key=numbered_path_key)


def list_rename_manifests() -> list[Path]:
    if not RENAME_DIR.exists():
        return []
    return sorted(RENAME_DIR.glob(f"{RENAME_MANIFEST_PREFIX}*.json"), key=numbered_path_key)


def edit_manifest_summary(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"timestamp": "", "system": "", "games": 0, "changes": 0}
    return {
        "timestamp": data.get("timestamp", ""),
        "system": data.get("system", ""),
        "games": len(data.get("games", [])),
        "changes": len(data.get("changes", [])),
    }


def rename_manifest_summary(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"timestamp": "", "system": "", "old": "", "new": "", "moves": 0, "clone": False}
    return {
        "timestamp": data.get("timestamp", ""),
        "system": data.get("system", ""),
        "old": data.get("old_name", ""),
        "new": data.get("new_name", ""),
        "moves": len(data.get("moves", [])),
        "clone": bool(data.get("clone")),
    }


# ─── rename / clone ───────────────────────────────────────────────────────────


@dataclass
class RenameOperation:
    """High-level user intent for a rename or clone."""
    system: str
    old_rom_name: str
    new_rom_name: str
    old_display_name: str = ""
    new_display_name: str = ""
    keep_original: bool = False  # True → clone instead of rename


@dataclass
class FileChange:
    """One concrete file move/copy or DB edit produced by a rename plan."""
    kind: str  # rom | sheet | media | db | rl-pclauncher | rl-module | names
    src: Optional[Path]
    dest: Optional[Path]
    media_type: str = ""
    note: str = ""
    ini_old_section: str = ""  # rl-pclauncher, rl-module: section header to replace
    ini_new_section: str = ""  # rl-pclauncher, rl-module: replacement section header
    # rom, sheet: what was renamed in the ROM folder *sheet_root* (old path in it
    # -> new name), when *dest* is a disc sheet that names it. Its lines are
    # relative to *sheet_at*, where it was before.
    sheet_names: dict[str, str] = field(default_factory=dict)
    sheet_root: Optional[Path] = None
    sheet_at: Optional[Path] = None
    name_edit: str = ""  # names: how the file names the game (rename_refs)


@dataclass
class RenamePlan:
    """The full set of changes a rename or clone would make."""
    op: RenameOperation
    file_changes: list[FileChange] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)     # what keeps its name, and why
    warnings: list[str] = field(default_factory=list)  # what the new name may break
    problems: list[str] = field(default_factory=list)  # what couldn't be renamed
    manifest: Optional[Path] = None                    # the undo record, once files may have moved

    @property
    def is_clone(self) -> bool:
        return self.op.keep_original


def _scan_media_for_game(
    media_base: Path,
    system: str,
    game_name: str,
) -> list[tuple[str, Path]]:
    """Walk every known media slot and return ``(media_type, path)`` for hits."""
    sys_dir = media_base / system
    if not sys_dir.exists():
        return []
    folder_name, game_name = win_safe_folder(game_name), _win_safe_stem(game_name)
    found: list[tuple[str, Path]] = []
    for media_type, segments in MEDIA_DIR_MAP.items():
        slot_dir = sys_dir / Path(*segments)
        if not slot_dir.exists():
            continue
        for ext in _PROBE_EXTS.get(media_type, (MEDIA_EXTENSIONS.get(media_type, ""),)):
            candidate = slot_dir / f"{game_name}{ext}"
            if candidate.exists():
                found.append((media_type, candidate))
        # Themes can be folders too
        if media_type == "theme":
            theme_folder = slot_dir / folder_name
            if theme_folder.is_dir():
                found.append(("theme", theme_folder))
    return found


def _pclauncher_ini_for(
    rl_dir: Optional[Path],
    system: str,
    game_name: str,
) -> Optional[Path]:
    if not rl_dir:
        return None
    candidate = rl_dir / "Modules" / "PCLauncher" / system / f"{_win_safe_stem(game_name)}.ini"
    return candidate if candidate.exists() else None


def _rewrite_pclauncher_section(ini_path: Path, old_section: str, new_section: str) -> None:
    """Replace the ``[old_section]`` header in *ini_path* with ``[new_section]``.

    Only the exact section header line is touched; all other content is left
    verbatim.  No-ops if the file does not exist or the header is not found.
    """
    if not ini_path.exists():
        return
    text, encoding = _read_windows_text_with_encoding(ini_path)
    old_header = f"[{old_section}]"
    new_header = f"[{new_section}]"
    lines = text.splitlines(keepends=True)
    rewritten = []
    replaced = False
    for line in lines:
        if not replaced and line.strip().lstrip("\ufeff") == old_header:
            prefix = "\ufeff" if line.startswith("\ufeff") else ""
            rewritten.append(prefix + new_header + ("\r\n" if line.endswith("\r\n") else "\n"))
            replaced = True
        else:
            rewritten.append(line)
    if replaced:
        atomic_write_bytes(ini_path, "".join(rewritten).encode(encoding, errors="surrogateescape"))


def _sheet_after_rename(data: bytes, sheet: Path, root: Path, names: dict[str, str]) -> bytes:
    """*data* of the disc sheet at *sheet*, naming what *names* renamed in *root*
    by its new name.  Raises ``UnicodeEncodeError`` when its encoding can't hold one."""
    new_names = {old.casefold(): new for old, new in names.items()}

    def new_name(reference: str) -> Optional[str]:
        target = Path(os.path.normpath(sheet_target(sheet, reference)))
        try:
            inside = target.relative_to(root).parts
        except ValueError:
            return None
        # Names and the separators between them, by turns.
        pieces = re.split(r"([\\/]+)", reference)
        changed = False
        for depth in range(len(inside), 0, -1):
            at = len(pieces) - 1 - 2 * (len(inside) - depth)
            if at < 0 or pieces[at].casefold() != inside[depth - 1].casefold():
                break
            new = new_names.get("/".join(inside[:depth]).casefold())
            if new is not None:
                pieces[at], changed = new, True
        return "".join(pieces) if changed else None

    text, encoding = decode_windows_text(data)
    return rename_in_sheet(text, sheet.suffix, new_name).encode(encoding, errors="surrogateescape")


def _plan_sheets(root: Path, changes: list[FileChange], *, clone: bool) -> None:
    """Have every disc sheet that names a file *changes* renames name the new one.

    That is the game's own sheet, and for a rename also a playlist or sheet
    beside it: a clone leaves the original files where those look for them.
    """
    names = {ch.src.relative_to(root).as_posix(): ch.dest.name for ch in changes if ch.src and ch.dest}
    moving = {ch.src: ch for ch in changes}
    paths = [(ch.src, ch.dest) for ch in changes if ch.src and ch.dest]
    for folder, new_folder in list(paths):
        if folder.is_dir():
            paths += [(p, new_folder / p.name) for p in sorted(folder.iterdir()) if p not in moving]
    if names and not clone:
        paths += [(p, p) for p in sorted(root.iterdir()) if p not in moving]
    for src, dest in paths:
        if src.suffix.lower() not in (".cue", ".gdi", ".m3u") or not src.is_file():
            continue
        try:
            before = src.read_bytes()
            after = _sheet_after_rename(before, src, root, names)
        except UnicodeEncodeError as exc:
            raise ValueError(
                f"{src.name} names files this renames, but it is saved as {exc.encoding}, which "
                f"can't hold the new name; save it as UTF-8 first") from exc
        except (OSError, UnicodeDecodeError):
            continue
        if after == before:
            continue
        change = moving.get(src)
        if change is None:
            change = FileChange(kind="sheet", src=dest, dest=dest, note="edit")
            changes.append(change)
        change.note += "; updates the file names in it"
        change.sheet_names, change.sheet_root, change.sheet_at = names, root, src


def _other_game_named(db, name: str, renamed: str = "") -> Optional[str]:
    """A game called *name* in any capitals, other than *renamed*: HyperSpin and
    Windows take both for the same name."""
    return next((g for g in db.games() if g.casefold() == name.casefold() and g != renamed), None)


def _same_file(src: Path, dest: Path) -> bool:
    """Whether *dest* is *src* in other capitals, which Windows finds as the same file."""
    if str(src) == str(dest) or src.parent != dest.parent or src.name.casefold() != dest.name.casefold():
        return False
    try:
        return os.path.samefile(src, dest)
    except OSError:
        return False


def _rom_changes(folder: Path, old: str, new: str, *, clone: bool, setup) -> tuple[list[FileChange], list[str]]:
    """The game's files and folder directly in *folder*, and a note for each that
    keeps its name because *setup* (the wheel's PCLauncher settings) starts it there."""
    changes: list[FileChange] = []
    notes: list[str] = []

    def stays(path: Path) -> bool:
        if clone or not setup.names_path(old, path.name):
            return False
        needed = setup.found_by_name(old)
        if needed is not None and (needed == path or path in needed.parents):
            raise ValueError(
                f"the game's PCLauncher settings start it from {path}, and RocketLauncher also looks for "
                f"{needed.name} by the game's name, so it would not start under a new one. Set Skipchecks to "
                f"Rom Only for {setup.system} in RocketLauncherUI, then rename it")
        notes.append(f"{path} keeps its name: the game's PCLauncher settings start it from there.")
        return True

    def named(where: Path) -> list[Path]:
        return [p for p in sorted(where.iterdir())
                if os.path.normcase(p.stem) == os.path.normcase(old) and p.is_file()]

    for path in named(folder) if folder.exists() else []:
        if not stays(path):
            changes.append(FileChange(kind="rom", src=path, dest=folder / f"{new}{path.suffix}",
                                      note="copy" if clone else "move"))
    own = folder / old
    if own.is_dir() and not stays(own):
        # RocketLauncher looks for <folder>\<game>\<game>.<type>, so the file in
        # it takes the new name too. A program's files, and a game's data files,
        # know each other by name.
        inside = sorted(own.iterdir())
        types = _rom_types(setup)
        ours = named(own) if not clone and not any(p.suffix.lower() == ".exe" for p in inside) else []
        renamed, left = False, []
        for path in sorted(ours, key=lambda p: p.suffix.lower() not in types):
            if path.suffix.lower() not in types:
                if not renamed:
                    break       # what goes with the ROM is called what the ROM is
                if not _SAVE_TYPES.fullmatch(path.suffix):
                    left.append(path.name)
                    continue
            by = _named_by(path, inside)
            if by is None:
                changes.append(FileChange(kind="rom", src=path, dest=own / f"{new}{path.suffix}", note="move"))
                renamed = True
            else:
                notes.append(f"{path} keeps its name, because {by.name} beside it names it. "
                             "If the game doesn't start after this, undo the rename.")
        if left:
            notes.append(f"These keep their names in {folder / new}: {', '.join(left)}. "
                         "Rename any that the game needs under its new name.")
        changes.append(FileChange(kind="rom", src=own, dest=folder / new,
                                  note="copytree" if clone else "move"))
    return changes, notes


# Disc images, and the files an emulator finds by the image's name.
_DISC_FILES = (".cue", ".bin", ".iso", ".img", ".gdi", ".chd", ".m3u", ".cdi",
               ".ccd", ".sub", ".sbi", ".mds", ".mdf")


# What an emulator keeps for a game under its ROM's name: saves, memory cards,
# save states, and the cheats and patches it loads.
_SAVE_TYPES = re.compile(r"\.(?:srm|sav|sra|eep|fla|mpk|mcr|mcd|mc|ps2|brm|bkr|bcr|rtc|dsv|nv|nvr|state\d*|cht|ips|bps|ups)",
                         re.IGNORECASE)


def _rom_types(setup) -> set[str]:
    """The types a file with the game's name in the game's own folder can have as its ROM."""
    source = setup.look.source(setup.system) if setup.look else None
    return {*get_rom_extensions(setup.system), *_DISC_FILES,
            *(f".{ext.lower().lstrip('.')}" for ext in (source.exts if source else ()))}


def _named_by(path: Path, files: Iterable[Path]) -> Optional[Path]:
    """The one of *files* that names *path*. A disc sheet doesn't count, as it gets
    the new name, and neither does a checksum list, as no game reads it."""
    name = path.name.casefold()
    for other in files:
        if other == path or other.suffix.lower() in (".cue", ".gdi", ".m3u", ".sfv", ".md5", ".sha1"):
            continue
        try:
            if not other.is_file() or other.stat().st_size > 1_000_000:
                continue
            data = other.read_bytes().replace(b"\0", b"")   # UTF-16 too
        except OSError:
            continue
        if any(name in data.decode(encoding, "replace").casefold() for encoding in ("utf-8", "cp1252")):
            return other
    return None


def _other_wheels(config: Config, system: str, folder: Path, game: str) -> list[str]:
    """The other wheels that list *game* and have RocketLauncher look for it in *folder*."""
    from .audit import RomPathIndex
    from .curate import _listed_names

    out = []
    for other in RomPathIndex(config).users(folder):
        try:
            if other.casefold() != system.casefold() and game.casefold() in _listed_names(other, config):
                out.append(other)
        except (OSError, ValueError):   # a database that can't be read names no games
            continue
    return out


def _rom_folders_elsewhere(config: Config, system: str, game: str, new_name: str) -> tuple[list[Path], str]:
    """The folders that hold *game*'s ROM when the wheel's own doesn't have it at
    its top, or why the ROM can't be renamed."""
    from .audit import RomPathIndex, find_system_roms

    roms_root = Path(config.roms_dir) / system
    index = RomPathIndex(config)
    found = find_system_roms(system, config, [game], index).roms.get(game)
    if found is not None and index.look is not None and index.look.modules_dir() in found.path.parents:
        return [], ""   # its launcher INI, which takes the new name below
    if found is not None and found.path.stem.casefold() == game.casefold():
        files = [found.path]
    else:
        types = {*get_rom_extensions(system), *_DISC_FILES}
        files = [p for p in sorted(roms_root.rglob("*")) if p.stem.casefold() == game.casefold()
                 and p.suffix.lower() in types and p.is_file()] if roms_root.is_dir() else []
    folders: list[Path] = []
    for path in files:
        folder = path.parent
        if folder.name.casefold() == game.casefold() and folder != roms_root:
            folder = folder.parent
        others = [s for s in index.users(folder) if s.casefold() != system.casefold()]
        if others and folder != roms_root:
            return [], f"{path} is in a folder that {', '.join(others)} also uses"
        if folder not in folders:
            folders.append(folder)
    if not folders and find_system_roms(system, config, [new_name], index).roms.get(new_name) is not None:
        return [], ""   # renamed already, for another wheel with the same ROM folder
    return folders, "" if folders else f"no file named '{game}' was found for {system}"


def _mame_warning(config: Config, system: str, new_name: str) -> str:
    emulator = (_read_system_default_emulator(system, Path(config.rocketlauncher_dir))
                if config.rocketlauncher_dir else "") or guess_emulator(system)
    if "mame" not in emulator.lower():
        return ""
    return (f"MAME knows a game by the name of its zip file, so it won't start one called '{new_name}' "
            "unless that is a MAME name too. To change only the title HyperSpin shows, keep the name and "
            "edit the description.")


def plan_rename(
    config: Config,
    system: str,
    old_name: str,
    new_name: str,
    *,
    clone: bool = False,
    new_display_name: str = "",
) -> RenamePlan:
    """Build a :class:`RenamePlan` enumerating every file move / DB edit.

    Pure read-only — this is what ``--dry-run`` shows the user.  ``apply``
    consumes the plan to actually do the work.
    """
    if not old_name or not new_name:
        raise ValueError("old_name and new_name are both required")
    if old_name == new_name:
        raise ValueError("old_name and new_name are identical")

    db = load_database(system, config.databases_dir)
    db.ensure_writable()
    existing = db.get(old_name)
    if existing is None:
        raise ValueError(f"{old_name!r} not in {system} database")
    taken = _other_game_named(db, new_name, "" if clone else old_name)
    if taken is not None:
        raise ValueError(f"{system} already has a game called {taken!r}"
                         + ("" if taken == new_name else " (capitals don't count)"))

    op = RenameOperation(
        system=system,
        old_rom_name=old_name,
        new_rom_name=new_name,
        old_display_name=existing.description or "",
        new_display_name=new_display_name or "",
        keep_original=clone,
    )
    plan = RenamePlan(op=op)
    mame = _mame_warning(config, system, new_name)
    if mame:
        plan.warnings.append(mame)

    # 1) ROM file (or per-game folder).
    from .pc_setup import NOT_SET_UP, PcSetup
    setup = PcSetup(system, config)
    roms_root = Path(config.roms_dir) / system
    changes, plan.notes = _rom_changes(roms_root, old_name, new_name, clone=clone, setup=setup)
    _plan_sheets(roms_root, changes, clone=clone)
    # A game PCLauncher starts has its program in its settings: no ROM to rename.
    if not changes and not clone and (setup.state(old_name) == NOT_SET_UP or setup.found_by_name(old_name)):
        folders, why_not = _rom_folders_elsewhere(config, system, old_name, new_name)
        for folder in folders:
            here, notes = _rom_changes(folder, old_name, new_name, clone=clone, setup=setup)
            _plan_sheets(folder, here, clone=clone)
            changes += here
            plan.notes += notes
        if why_not:
            plan.problems.append(f"The ROM was not renamed: {why_not}. The game can't start "
                                 f"until its ROM is named '{new_name}' too.")

    others = _other_wheels(config, system, roms_root, old_name) if changes and not clone else []
    if others:
        plan.warnings.append(f"'{old_name}' is also on {', '.join(others)}, with the same ROM. "
                             "It won't start from there until you rename it there too.")

    # RocketLauncher finds a ROM by the database name, so the file can't take a
    # cleaned-up name the way media does. Windows would read "/" as a folder and
    # ":" as a hidden stream of another file. PC games have no ROM file to
    # rename, so their names may keep these characters.
    bad = [ch for ch in _WIN_FILENAME_FORBIDDEN if ch in new_name]
    if changes and bad:
        raise ValueError(
            f"{new_name!r} can't be used as a file name on Windows; "
            f"remove {' '.join(bad)}"
        )

    # 2) DB entry.
    changes.append(FileChange(
        kind="db",
        src=None,
        dest=None,
        note=f"clone {old_name!r} -> {new_name!r}" if clone
             else f"rename {old_name!r} -> {new_name!r}",
    ))

    # 3) Media files.
    if config.hyperspin_dir:
        for media_type, src in _scan_media_for_game(
            config.media_dir, system, old_name
        ):
            dest = src.parent / (win_safe_folder(new_name) if src.is_dir()
                                 else _win_safe_stem(new_name) + src.suffix)
            changes.append(FileChange(
                kind="media",
                src=src,
                dest=dest,
                media_type=media_type,
                note="copy" if clone else "move",
            ))

    # 4) RocketLauncher PCLauncher INI.
    rl_dir = Path(config.rocketlauncher_dir) if config.rocketlauncher_dir else None
    ini = _pclauncher_ini_for(rl_dir, system, old_name)
    if ini is not None and rl_dir is not None:
        safe_new = _win_safe_stem(new_name)
        target = ini.parent / f"{safe_new}.ini"
        changes.append(FileChange(
            kind="rl-pclauncher",
            src=ini,
            dest=target,
            note="copy" if clone else "move",
            ini_old_section=old_name,
            ini_new_section=new_name,
        ))

    if clone and any(ch.src is not None and ch.src == ch.dest and ch.kind != "sheet"
                     for ch in changes):
        raise ValueError("clone names resolve to the same file after Windows filename sanitization")

    # 5) Everything else that names the game. A clone is another game: it starts
    # without favorites, play statistics and the rest.
    if not clone:
        from . import rename_refs

        if rl_dir is not None and rl_dir.is_dir():
            from .launchscreen import media_dir

            follow: list[FileChange] = []
            for kind in ("Fade", "Bezels"):
                folder = media_dir(rl_dir) / kind / system
                if (folder / win_safe_folder(old_name)).is_dir():
                    follow.append(FileChange(
                        kind="media", src=folder / win_safe_folder(old_name),
                        dest=folder / win_safe_folder(new_name), media_type=f"RocketLauncher {kind.lower()}",
                        note="move"))
            for module in rename_refs.module_folders(rl_dir):
                ini = module / system / f"{_win_safe_stem(old_name)}.ini"
                if ini.is_file() and not any(ch.src == ini for ch in changes):
                    follow.append(FileChange(
                        kind="rl-module", src=ini, dest=ini.with_name(f"{_win_safe_stem(new_name)}.ini"),
                        note="move", ini_old_section=old_name, ini_new_section=new_name))
            for ch in follow:
                if ch.dest != ch.src and ch.dest.exists() and not _same_file(ch.src, ch.dest):
                    plan.notes.append(f"{ch.src} keeps its name: there is a '{ch.dest.name}' already, which stays.")
                else:
                    changes.append(ch)
        edits, both, cant = rename_refs.find_name_edits(config, system, old_name, new_name)
        changes += [FileChange(kind="names", src=edit.path, dest=edit.path, note=edit.what, name_edit=edit.how)
                    for edit in edits]
        plan.notes += both
        plan.problems += cant
    plan.file_changes = changes
    return plan


def _move_or_copy(src: Path, dest: Path, *, clone: bool) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    if clone:
        if src.is_dir():
            shutil.copytree(src, dest)
        else:
            shutil.copy2(src, dest)
    else:
        shutil.move(str(src), str(dest))


def _why_statistics_wait(edits: Iterable[str]) -> str:
    """Why the play statistics can't get another name for a game now, or ""."""
    from ._testrun import ActiveRunError, refuse_during_test_run
    from .statsclear import rocketlauncher_running

    if "statistics" not in edits:
        return ""
    if rocketlauncher_running():
        return ("RocketLauncher is running, and would write this game's play statistics back under the "
                "name it has now. Close it, then try again.")
    try:
        # Its recovery compares the statistics with those from before the test.
        refuse_during_test_run("rename a game that has play statistics")
    except ActiveRunError as exc:
        return str(exc)
    return ""


def apply_rename(
    plan: RenamePlan,
    config: Config,
    output_dir: Optional[Path] = None,
    manifest_dir: Optional[Path] = None,
) -> tuple[list[FileChange], Optional[Path]]:
    """Execute *plan*: file moves/copies then DB edit, then write manifest.

    A file that only names the game and can't be edited is left, and added to
    ``plan.problems``.
    """
    op = plan.op
    clone = op.keep_original
    applied: list[FileChange] = []
    manifest_moves: list[dict] = []

    # 1) Pre-flight: refuse to overwrite anything.
    # Allow src == dest (in-place edit of a launcher section or disc sheet).
    for ch in plan.file_changes:
        if clone and ch.src is not None and ch.src == ch.dest and ch.kind != "sheet":
            raise ValueError("refusing to clone a file onto itself")
        if (ch.dest is not None and ch.dest != ch.src
                and (ch.dest.exists() or ch.dest.is_symlink())
                and not _same_file(ch.src, ch.dest)):
            raise FileExistsError(
                f"refusing to overwrite existing target: {ch.dest}"
            )
    wait = _why_statistics_wait(ch.name_edit for ch in plan.file_changes)
    if wait:
        raise RuntimeError(wait)

    # Validate the DB before moving files, but save it last.
    db = load_database(op.system, config.databases_dir)
    db.ensure_writable()
    existing = db.get(op.old_rom_name)
    if existing is None:
        raise RuntimeError(
            f"database changed under us: {op.old_rom_name!r} no longer present"
        )
    if _other_game_named(db, op.new_rom_name, "" if clone else op.old_rom_name) is not None:
        raise RuntimeError(f"database changed under us: {op.new_rom_name!r} now exists")

    out_dir = manifest_dir or RENAME_DIR
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    manifest_path = unique_path(out_dir / f"{RENAME_MANIFEST_PREFIX}{stamp}.json")
    data = {
        "timestamp": stamp,
        "system": op.system,
        "old_name": op.old_rom_name,
        "new_name": op.new_rom_name,
        "old_display_name": op.old_display_name,
        "new_display_name": op.new_display_name,
        "clone": clone,
        "moves": manifest_moves,
        "db_before": asdict(existing),
        "db_state": "untouched",
    }
    checkpoint(manifest_path, data)
    plan.manifest = manifest_path

    # 2) Files first, DB last. Persist intent before even a partial copy.
    db_change: Optional[FileChange] = None
    roms_root = Path(config.roms_dir) / op.system
    for ch in plan.file_changes:
        if ch.kind == "db":
            db_change = ch
            continue
        assert ch.src is not None and ch.dest is not None
        if str(ch.src) == str(ch.dest) and ch.kind not in ("rl-pclauncher", "rl-module", "sheet", "names"):
            # Shared sanitized media names need no copy or undo entry.
            continue
        entry = {
            "kind": ch.kind,
            "src": str(ch.src),
            "dest": str(ch.dest),
            "media_type": ch.media_type,
            "clone": clone,
        }
        if ch.kind == "names":
            problem = _edit_name(ch, entry, op, manifest_path, data)
            if problem:
                plan.problems.append(problem)
            else:
                applied.append(ch)
            continue
        if ch.sheet_names:
            sheet_before = ch.src.read_bytes()
            sheet_root = ch.sheet_root or roms_root
            sheet_at = ch.sheet_at or ch.dest
            entry["sheet_before"] = pack_bytes(sheet_before)
            entry["sheet_names"] = ch.sheet_names
            entry["sheet_root"] = str(sheet_root)
            entry["sheet_at"] = str(sheet_at)
        begin_step(manifest_path, data, "moves", entry)
        if str(ch.src) != str(ch.dest):
            _move_or_copy(ch.src, ch.dest, clone=clone)
        if ch.sheet_names:
            atomic_write_bytes(ch.dest, _sheet_after_rename(
                sheet_before, sheet_at, sheet_root, ch.sheet_names))
        if ch.kind in ("rl-pclauncher", "rl-module") and ch.ini_old_section and ch.ini_new_section:
            _rewrite_pclauncher_section(ch.dest, ch.ini_old_section, ch.ini_new_section)
        if clone and ch.src != ch.dest:
            entry["made"] = _stamps(ch.dest)
        complete_step(manifest_path, data, entry)
        applied.append(ch)

    # 3) DB edit.
    renamed = replace(
        existing,
        name=op.new_rom_name,
        description=op.new_display_name or existing.description or op.new_rom_name,
        enabled=existing.enabled or "Yes",
        extra_attrs=dict(existing.extra_attrs),
    )
    if clone:
        # The letter-jump marker stays with the original: no second stop.
        db.upsert_copy(renamed, was=existing)
    else:
        db.rename_game(op.old_rom_name, renamed)

    # Use explicit output_dir only — do NOT fall back to config.output_dir.
    out_root = output_dir
    _tmp = config.effective_atomic_tmp_dir
    data["db_state"] = "pending"
    data["db_output"] = out_root is not None
    data["db_path"] = str(
        out_root / "Databases" / op.system / f"{op.system}.xml"
        if out_root is not None else db.xml_path
    )
    checkpoint(manifest_path, data)
    if out_root is not None:
        target = out_root / "Databases" / op.system / f"{op.system}.xml"
        target.parent.mkdir(parents=True, exist_ok=True)
        db.save(output_path=target, tmp_dir=_tmp)
    else:
        _bak_dir = Path(config.backup_dir) if getattr(config, "backup_dir", "") else None
        db.save(backup_dir=_bak_dir, tmp_dir=_tmp)

    if db_change is not None:
        applied.append(db_change)

    data["db_state"] = "applied"
    checkpoint(manifest_path, data)
    return applied, manifest_path


def _edit_name(ch: FileChange, entry: dict, op: RenameOperation, manifest_path: Path, data: dict) -> str:
    """Put the new name in *ch*'s file, or say why it kept the old one."""
    from .rename_refs import edited

    begun = False
    try:
        before = ch.src.read_bytes()
        after = edited(before, ch.name_edit, op.old_rom_name, op.new_rom_name, op.system)
        entry["name_edit"] = ch.name_edit
        entry["name_before"] = pack_bytes(before)
        begin_step(manifest_path, data, "moves", entry)
        begun = True
        atomic_write_bytes(ch.dest, after)
    except (OSError, ValueError, LookupError) as exc:
        if begun:
            data["moves"].remove(entry)
            complete_step(manifest_path, data, entry)
        return f"{ch.src} still has the old name ({exc})."
    complete_step(manifest_path, data, entry)
    return ""


def _restore_name(entry: dict, old: str, new: str, system: str) -> str:
    """Put the old name back in a file :func:`_edit_name` changed: its exact bytes,
    or only the name when it was written again since. Returns what happened."""
    from .rename_refs import NameTaken, edited, why_copy_stays

    path, how = Path(entry["dest"]), entry["name_edit"]
    wait = _why_statistics_wait([how])
    if wait:
        raise OSError(wait)
    before = unpack_bytes(entry["name_before"])
    try:
        current = path.read_bytes()
    except FileNotFoundError:
        return "gone since: nothing to put back"
    try:
        renamed = edited(before, how, old, new, system)
        if current != renamed:
            stays = why_copy_stays(current, renamed, old, new) if how == "module-section" else ""
            if stays:
                return f"left as is: {stays}"
            before = edited(current, how, new, old, system, undo=True)
    except NameTaken:
        return f"left as is: it has settings for both '{old}' and '{new}' now"
    except (ValueError, LookupError) as exc:
        raise OSError(f"{path}: {exc}") from exc
    if current != before:
        atomic_write_bytes(path, before)
    return "restored"


def _restore_sheet(entry: dict) -> None:
    """Put back the disc sheet a rename edited: its exact bytes, or only the
    old file names when it was edited again since."""
    sheet, root, names = Path(entry["dest"]), Path(entry["sheet_root"]), entry["sheet_names"]
    # An older manifest doesn't say where the sheet was: it read from there too.
    sheet_at = Path(entry.get("sheet_at") or sheet)
    before = unpack_bytes(entry["sheet_before"])
    current = sheet.read_bytes()
    if current == before:
        return
    if current != _sheet_after_rename(before, sheet_at, root, names):
        def moved(path: str) -> str:
            parts = path.split("/")
            return "/".join(names.get("/".join(parts[:i + 1]), part) for i, part in enumerate(parts))

        back = {moved(old): old.rsplit("/", 1)[-1] for old in names}
        before = _sheet_after_rename(current, root / moved(sheet_at.relative_to(root).as_posix()), root, back)
    atomic_write_bytes(sheet, before)


def _renamed_on(manifest_path: Path, config: Config, system: str, name: str) -> str:
    """What *name* is called now, when a rename that can still be undone changed it since."""
    try:
        db = load_database(system, config.databases_dir)
        if db.get(name) is not None:
            return ""
        for path in manifest_path.parent.glob(f"{RENAME_MANIFEST_PREFIX}*.json"):
            try:
                later = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if (path != manifest_path and isinstance(later, dict) and not later.get("clone")
                    and (later.get("system"), later.get("old_name")) == (system, name)
                    and db.get(later.get("new_name", "")) is not None):
                return later["new_name"]
    except (OSError, ValueError):
        pass    # the undo itself says what is wrong
    return ""


def _same_content(a: Path, b: Path) -> bool:
    if a.is_dir() and b.is_dir():
        names = {p.name for p in a.iterdir()}
        return names == {p.name for p in b.iterdir()} and all(_same_content(a / n, b / n) for n in names)
    return a.is_file() and b.is_file() and filecmp.cmp(a, b)


def _stamps(path: Path) -> dict[str, list[int]]:
    """``{place in *path*: [size, time it was written]}`` of its files."""
    files = sorted(p for p in path.rglob("*") if p.is_file()) if path.is_dir() else [path]
    return {p.relative_to(path).as_posix(): [(info := p.stat()).st_size, info.st_mtime_ns] for p in files}


def _copy_changed(entry: dict, old_name: str, new_name: str) -> bool:
    """Whether a clone's copy no longer holds what the clone wrote. Without
    the stamps of an older record, also when its original is gone or changed,
    as then nothing tells."""
    src, dest = Path(entry["src"]), Path(entry["dest"])
    if entry.get("made") == _stamps(dest):
        return False
    if entry.get("sheet_before"):
        return dest.read_bytes() != _sheet_after_rename(
            unpack_bytes(entry["sheet_before"]), Path(entry.get("sheet_at") or dest),
            Path(entry["sheet_root"]), entry["sheet_names"])
    if entry.get("kind") == "rl-pclauncher" and src.is_file():
        with tempfile.TemporaryDirectory() as tmp:
            written = Path(tmp) / dest.name
            shutil.copyfile(src, written)
            _rewrite_pclauncher_section(written, old_name, new_name)
            return written.read_bytes() != dest.read_bytes()
    return not _same_content(src, dest)


def _entry_from(before: dict) -> GameEntry:
    return GameEntry(**{k: v for k, v in before.items() if k in GameEntry.__dataclass_fields__})


def _entry_edits(data: dict, live: GameEntry) -> dict[str, tuple[str, str]]:
    """What was edited in the renamed or cloned entry *live* since:
    ``{field: (value now, value the rename or clone gave it)}``."""
    before = data.get("db_before") or {}
    written = {
        **{f: before.get(f) or "" for f in (*EDITABLE_FIELDS, "cloneof", "crc")},
        "description": data.get("new_display_name") or before.get("description") or live.name,
        "enabled": before.get("enabled") or "Yes",
    }
    return {f: (getattr(live, f), value) for f, value in written.items()
            if before and (getattr(live, f) or "").strip() != value.strip()}


CHANGED_SINCE = ("kept", "edited since")


def undo_rename(
    manifest_path: Path,
    config: Config,
) -> list[FileChange]:
    """Reverse a rename or clone, preserving unfinished work for retry.

    What was changed since stays: the fields of a renamed entry, a clone's
    changed media, and a whole clone with a changed ROM, disc sheet, or
    launcher file. Each gets a note that starts with one of
    :data:`CHANGED_SINCE`, and files that stay keep the manifest.
    """
    data = json.loads(manifest_path.read_text(encoding="utf-8"))
    system = data.get("system", "")
    old_name = data.get("old_name", "")
    new_name = data.get("new_name", "")
    is_clone = bool(data.get("clone"))
    later = _renamed_on(manifest_path, config, system, new_name)
    if later:
        return [FileChange(kind="db", src=None, dest=None, note=(
            f"restore failed: {new_name!r} was renamed to {later!r} since. Undo that rename first. "
            "Nothing was changed"))]

    reversed_changes: list[FileChange] = []
    completed = set()
    errors: list[str] = []
    half_copied = set(data.get("pending", []))     # by a clone that was killed

    # Reverse file moves last-first so we mirror the apply order.
    entries = list(undo_entries(data, "moves", completed, errors))
    kept: set[str] = set()
    if is_clone:
        for entry in entries:
            src, dest, kind = Path(entry["src"]), Path(entry["dest"]), entry.get("kind", "")
            if str(src) == str(dest) or entry["dest"] in half_copied or not dest.exists():
                continue
            try:
                if not _copy_changed(entry, old_name, new_name):
                    continue
            except (OSError, UnicodeError) as exc:
                return [FileChange(kind=kind, src=dest, dest=src, note=f"restore failed: {exc}. Nothing was changed")]
            kept.add(entry["dest"])
            reversed_changes.append(FileChange(
                kind=kind, src=dest, dest=src,
                note="kept, as it was changed since" if entry.get("made")
                else "kept, as it isn't the same as the original any more" if src.exists()
                else f"kept, as its original {src.name} is gone or renamed, so undo can't tell whether it was changed"))
        if any(entry["dest"] in kept and entry.get("kind") != "media" for entry in entries):
            return [*reversed_changes, FileChange(
                kind="db", src=None, dest=None,
                note=f"kept all of {new_name!r}, its entry and its other files too. To remove it anyway, delete "
                     "the files named above and undo again (if the original was renamed, undo that first)")]
    # The names in other files go back last, and like the database only with the files.
    files_left = bool(errors)
    for entry in sorted(reversed(entries), key=lambda e: e.get("kind") == "names"):
        src = Path(entry["src"])
        dest = Path(entry["dest"])
        kind = entry.get("kind", "")
        if entry["dest"] in kept:
            continue
        try:
            if kind == "names":
                if files_left:
                    continue
                note = _restore_name(entry, old_name, new_name, system)
                completed.add(entry["dest"])
                reversed_changes.append(FileChange(kind=kind, src=dest, dest=src, note=note))
                continue
            in_place = str(src) == str(dest)
            if in_place and (kind not in ("rl-pclauncher", "rl-module", "sheet")
                             or (kind == "sheet" and not dest.exists())):
                # Older manifests recorded unchanged, shared media as copies.
                # A playlist deleted since has no names to put back.
                completed.add(entry["dest"])
                continue
            if not dest.exists():
                if is_clone and not in_place and dest.parent.is_dir():
                    completed.add(entry["dest"])        # deleted by hand since
                    continue
                raise FileNotFoundError(f"missing during undo: {dest}")
            if is_clone and not in_place:
                # The clone copied — undo by deleting the copies.
                if dest.is_dir():
                    shutil.rmtree(dest)
                else:
                    dest.unlink()
                note = "deleted clone copy"
            else:
                recased = _same_file(dest, src)
                if not in_place and not recased and (src.exists() or src.is_symlink()):
                    raise FileExistsError(f"Destination already exists: {src}")
                if kind in ("rl-pclauncher", "rl-module"):
                    # Rewrite before moving, so a failed edit remains retryable
                    # at the manifest's destination path.
                    _rewrite_pclauncher_section(dest, new_name, old_name)
                if entry.get("sheet_before"):
                    _restore_sheet(entry)
                if recased:
                    os.rename(dest, src)
                elif not in_place:
                    move_no_replace(dest, src)
                note = "restored"
            completed.add(entry["dest"])
            reversed_changes.append(FileChange(kind=kind, src=dest, dest=src, note=note))
        except (OSError, UnicodeError) as exc:
            note = f"restore failed: {exc}"
            errors.append(note)
            files_left = files_left or kind != "names"
            reversed_changes.append(FileChange(kind=kind, src=dest, dest=src, note=note))

    # DB undo runs only once every file move succeeded, so a retry finishes
    # file work first instead of leaving the DB pointing at missing files.
    if not errors and data.get("db_state") != "untouched":
        try:
            if data.get("db_output") and data.get("db_path"):
                from .database import HyperspinDatabase
                db = HyperspinDatabase(system, Path(data["db_path"]))
                db.load()
            else:
                db = load_database(system, config.databases_dir)
            live = db.get(new_name)
            edits = _entry_edits(data, live) if live else {}
            before = data.get("db_before") or {}
            notes = []
            if is_clone or not before:
                db.remove_game(new_name)
                notes = [f"edited since, and removed with the clone's entry: {f} {now!r}"
                         for f, (now, _then) in edits.items()]
            elif live is None:
                if db.get(old_name) is None:
                    db.upsert_copy(_entry_from(before))
            elif _other_game_named(db, old_name, new_name) is not None:
                raise ValueError(f"{system} has a new entry named {old_name!r}; remove or rename that one first")
            else:
                # From the entry as it is now, so what was edited since stays.
                was = _entry_from(before)
                db.rename_game(new_name, replace(
                    live, name=old_name,
                    description=live.description if "description" in edits else was.description,
                    enabled=live.enabled if "enabled" in edits else was.enabled,
                    extra_attrs={**live.extra_attrs, **{k: v for k, v in was.extra_attrs.items()
                                                        if k in _LETTER_STOP_ATTRS}},
                ))
                notes = [f"kept the {f} {now!r}, as it was changed after the rename (before: {before.get(f) or ''!r})"
                         for f, (now, _then) in edits.items()]
            db.save(tmp_dir=config.effective_atomic_tmp_dir)
            data["db_state"] = "untouched"      # for a later undo of the files that stay
            reversed_changes.append(FileChange(
                kind="db", src=None, dest=None,
                note=f"reverted DB {new_name!r} -> {old_name!r}",
            ))
            reversed_changes += [FileChange(kind="db", src=None, dest=None, note=note) for note in notes]
        except (OSError, ValueError) as exc:
            note = f"DB restore failed: {exc}"
            errors.append(note)
            reversed_changes.append(FileChange(kind="db", src=None, dest=None, note=note))

    previous_errors = len(errors)
    finish_undo(manifest_path, data, "moves", completed, errors, left_alone=bool(kept))
    for error in errors[previous_errors:]:
        reversed_changes.append(FileChange(
            kind="manifest", src=None, dest=manifest_path, note=f"undo failed: {error}",
        ))
    return reversed_changes


# ─── CSV report ───────────────────────────────────────────────────────────────


def write_edit_report(
    games: list[GameEntry],
    changes: list[EditChange],
    out_path: Path,
) -> Path:
    """Write a CSV preview: one row per (game, field) that would change."""
    return write_plan_report(plan_batch_edit(games, changes), out_path)


def write_plan_report(
    plan: dict[str, dict[str, tuple[str, str]]],
    out_path: Path,
) -> Path:
    """Write *plan* as :func:`write_edit_report`'s CSV preview."""
    return _write_report(out_path, ["game", "field", "before", "after"], _plan_rows(plan))


def write_systems_report(
    plans: dict[str, dict[str, dict[str, tuple[str, str]]]],
    out_path: Path,
) -> Path:
    """:func:`write_plan_report` for *plans* (system → plan), with a ``system`` column."""
    return _write_report(out_path, ["system", "game", "field", "before", "after"],
                         ([system, *row] for system, plan in plans.items() for row in _plan_rows(plan)))


def write_games_report(
    games: dict[str, list[GameEntry]],
    out_path: Path,
    *,
    with_system: bool,
) -> Path:
    """What *games* (system → games) have now in each field. Without the
    system's column, ``batch-edit --from-csv`` reads it back."""
    lead = ["system"] if with_system else []
    return _write_report(
        out_path, [*lead, "game", *EDITABLE_FIELDS],
        ([*([system] if with_system else []), game.name, *(_current_value(game, f) for f in EDITABLE_FIELDS)]
         for system, listed in games.items() for game in listed))


def _plan_rows(plan: dict[str, dict[str, tuple[str, str]]]) -> Iterable[list[str]]:
    for game_name, fields in plan.items():
        for field_name, (before, after) in fields.items():
            yield [game_name, field_name, before, after]


def _write_report(out_path: Path, header: list[str], rows: Iterable[list[str]]) -> Path:
    import csv

    out_path.parent.mkdir(parents=True, exist_ok=True)
    with out_path.open("w", encoding="utf-8", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(header)
        writer.writerows(rows)
    return out_path
