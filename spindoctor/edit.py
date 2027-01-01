"""Batch metadata editing and atomic game rename / clone.

Two related features that share infrastructure:

* **Batch edit** — set / clear / append / prepend metadata fields (genre,
  year, manufacturer, rating, description) across many games in one shot
  with simple filters.  Replaces the most painful HyperHQ workflow.
* **Rename / clone** — change a game's identity in one atomic operation
  that updates the ROM file, the database ``<game>`` entry, every media
  slot (wheel/snap/video/theme/...) and any RocketLauncher per-game files.
  Disc sheets (``.cue``, ``.gdi``, ``.m3u``) then name the renamed files.
  ``clone`` is the same plan but copies instead of renaming, so users can
  stand up a hack/translation alongside the original.

Both produce a JSON manifest under ``~/.spindoctor/`` (``edits/`` or
``renames/``) so the action can be reversed with one command, mirroring
:mod:`spindoctor.misplaced` and :mod:`spindoctor.curate`.
"""
from __future__ import annotations

import base64
import fnmatch
import json
import os
import re
import shutil
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime
from pathlib import Path
from typing import Iterable, Optional

from .config import CONFIG_DIR, Config
from .database import GameEntry, load_database
from .discs import rename_in_sheet, sheet_target
from .media import MEDIA_DIR_MAP, MEDIA_EXTENSIONS
from .rocketlauncher import _win_safe_stem
from .rocketlauncher import _read_windows_text_with_encoding
from ._text import decode_windows_text
from ._utils import (
    _WIN_FILENAME_FORBIDDEN,
    atomic_write_bytes,
    move_no_replace,
    numbered_path_key,
    unique_path,
    win_safe_folder,
)
from ._undo import begin_step, checkpoint, complete_step, finish_undo, undo_entries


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
    kind: str  # rom | sheet | media | db | rl-pclauncher
    src: Optional[Path]
    dest: Optional[Path]
    media_type: str = ""
    note: str = ""
    ini_old_section: str = ""  # rl-pclauncher: section header to replace
    ini_new_section: str = ""  # rl-pclauncher: replacement section header
    # rom, sheet: the ROM folder's old entry names -> new ones, when *dest* is a
    # disc sheet that names them.
    sheet_names: dict[str, str] = field(default_factory=dict)


@dataclass
class RenamePlan:
    """The full set of changes a rename or clone would make."""
    op: RenameOperation
    file_changes: list[FileChange] = field(default_factory=list)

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
    """*data* of the disc sheet *sheet*, naming *root*'s entries by their new
    *names*.  Raises ``UnicodeEncodeError`` when its encoding can't hold one."""
    new_names = {old.casefold(): new for old, new in names.items()}

    def new_name(reference: str) -> Optional[str]:
        target = Path(os.path.normpath(sheet_target(sheet, reference)))
        try:
            inside = target.relative_to(root).parts
        except ValueError:
            return None
        # Names and the separators between them, by turns.
        pieces = re.split(r"([\\/]+)", reference)
        at = len(pieces) + 1 - 2 * len(inside)
        if not inside or at < 0 or pieces[at].casefold() != inside[0].casefold():
            return None
        pieces[at] = new_names.get(inside[0].casefold(), pieces[at])
        return "".join(pieces)

    text, encoding = decode_windows_text(data)
    return rename_in_sheet(text, sheet.suffix, new_name).encode(encoding, errors="surrogateescape")


def _plan_sheets(root: Path, changes: list[FileChange], *, clone: bool) -> None:
    """Have every disc sheet that names a file *changes* renames name the new one.

    That is the game's own sheet, and for a rename also a playlist or sheet
    beside it: a clone leaves the original files where those look for them.
    """
    names = {ch.src.name: ch.dest.name for ch in changes if ch.src and ch.dest}
    moving = {ch.src: ch for ch in changes}
    paths = [(ch.src, ch.dest) for ch in changes if ch.src and ch.dest]
    for folder, new_folder in list(paths):
        if folder.is_dir():
            paths += [(p, new_folder / p.name) for p in sorted(folder.iterdir())]
    if names and not clone:
        paths += [(p, p) for p in sorted(root.iterdir()) if p not in moving]
    for src, dest in paths:
        if src.suffix.lower() not in (".cue", ".gdi", ".m3u") or not src.is_file():
            continue
        try:
            before = src.read_bytes()
            after = _sheet_after_rename(before, dest, root, names)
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
        change.sheet_names = names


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
    existing = db.get(old_name)
    if existing is None:
        raise ValueError(f"{old_name!r} not in {system} database")
    if db.get(new_name) is not None:
        raise ValueError(f"target name already exists in DB: {new_name!r}")

    op = RenameOperation(
        system=system,
        old_rom_name=old_name,
        new_rom_name=new_name,
        old_display_name=existing.description or "",
        new_display_name=new_display_name or "",
        keep_original=clone,
    )
    changes: list[FileChange] = []

    # 1) ROM file (or per-game folder).
    roms_root = Path(config.roms_dir) / system
    rom_candidates = [
        p for p in roms_root.iterdir()
        if os.path.normcase(p.stem) == os.path.normcase(old_name)
    ] if roms_root.exists() else []
    rom_folder = roms_root / old_name if (roms_root / old_name).is_dir() else None

    for rom_path in rom_candidates:
        if rom_path.is_file():
            target = roms_root / f"{new_name}{rom_path.suffix}"
            changes.append(FileChange(
                kind="rom",
                src=rom_path,
                dest=target,
                note="copy" if clone else "move",
            ))
    if rom_folder is not None:
        target = roms_root / new_name
        changes.append(FileChange(
            kind="rom",
            src=rom_folder,
            dest=target,
            note="copytree" if clone else "move",
        ))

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

    _plan_sheets(roms_root, changes, clone=clone)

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
    return RenamePlan(op=op, file_changes=changes)


def _move_or_copy(src: Path, dest: Path, *, clone: bool) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    if clone:
        if src.is_dir():
            shutil.copytree(src, dest)
        else:
            shutil.copy2(src, dest)
    else:
        shutil.move(str(src), str(dest))


def apply_rename(
    plan: RenamePlan,
    config: Config,
    output_dir: Optional[Path] = None,
    manifest_dir: Optional[Path] = None,
) -> tuple[list[FileChange], Optional[Path]]:
    """Execute *plan*: file moves/copies then DB edit, then write manifest."""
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
                and (ch.dest.exists() or ch.dest.is_symlink())):
            raise FileExistsError(
                f"refusing to overwrite existing target: {ch.dest}"
            )

    # Validate the DB before moving files, but save it last.
    db = load_database(op.system, config.databases_dir)
    db.ensure_writable()
    existing = db.get(op.old_rom_name)
    if existing is None:
        raise RuntimeError(
            f"database changed under us: {op.old_rom_name!r} no longer present"
        )
    if db.get(op.new_rom_name) is not None:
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

    # 2) Files first, DB last. Persist intent before even a partial copy.
    db_change: Optional[FileChange] = None
    roms_root = Path(config.roms_dir) / op.system
    for ch in plan.file_changes:
        if ch.kind == "db":
            db_change = ch
            continue
        assert ch.src is not None and ch.dest is not None
        if ch.src == ch.dest and ch.kind not in ("rl-pclauncher", "sheet"):
            # Shared sanitized media names need no copy or undo entry.
            continue
        entry = {
            "kind": ch.kind,
            "src": str(ch.src),
            "dest": str(ch.dest),
            "media_type": ch.media_type,
            "clone": clone,
        }
        if ch.sheet_names:
            sheet_before = ch.src.read_bytes()
            entry["sheet_before"] = base64.b64encode(sheet_before).decode("ascii")
            entry["sheet_names"] = ch.sheet_names
            entry["sheet_root"] = str(roms_root)
        begin_step(manifest_path, data, "moves", entry)
        if ch.src != ch.dest:
            _move_or_copy(ch.src, ch.dest, clone=clone)
        if ch.sheet_names:
            atomic_write_bytes(ch.dest, _sheet_after_rename(
                sheet_before, ch.dest, roms_root, ch.sheet_names))
        if ch.kind == "rl-pclauncher" and ch.ini_old_section and ch.ini_new_section:
            _rewrite_pclauncher_section(ch.dest, ch.ini_old_section, ch.ini_new_section)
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
    if not clone:
        db.remove_game(op.old_rom_name)
    # A letter-jump marker stays with the list (remove_game passes it on),
    # so the renamed or cloned entry doesn't add a second stop.
    db.upsert_copy(renamed, was=existing)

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


def _restore_sheet(entry: dict) -> None:
    """Put back the disc sheet a rename edited: its exact bytes, or only the
    old file names when it was edited again since."""
    sheet, root, names = Path(entry["dest"]), Path(entry["sheet_root"]), entry["sheet_names"]
    before = base64.b64decode(entry["sheet_before"])
    current = sheet.read_bytes()
    if current == before:
        return
    if current != _sheet_after_rename(before, sheet, root, names):
        before = _sheet_after_rename(current, sheet, root, {new: old for old, new in names.items()})
    atomic_write_bytes(sheet, before)


def undo_rename(
    manifest_path: Path,
    config: Config,
) -> list[FileChange]:
    """Reverse a rename or clone, preserving unfinished work for retry."""
    data = json.loads(manifest_path.read_text(encoding="utf-8"))
    system = data.get("system", "")
    old_name = data.get("old_name", "")
    new_name = data.get("new_name", "")
    is_clone = bool(data.get("clone"))

    reversed_changes: list[FileChange] = []
    completed = set()
    errors: list[str] = []

    # Reverse file moves last-first so we mirror the apply order.
    entries = list(undo_entries(data, "moves", completed, errors))
    for entry in reversed(entries):
        src = Path(entry["src"])
        dest = Path(entry["dest"])
        kind = entry.get("kind", "")
        try:
            if src == dest and (kind not in ("rl-pclauncher", "sheet")
                                or (kind == "sheet" and not dest.exists())):
                # Older manifests recorded unchanged, shared media as copies.
                # A playlist deleted since has no names to put back.
                completed.add(entry["dest"])
                continue
            if not dest.exists():
                raise FileNotFoundError(f"missing during undo: {dest}")
            if is_clone and src != dest:
                # The clone copied — undo by deleting the copies.
                if dest.is_dir():
                    shutil.rmtree(dest)
                else:
                    dest.unlink()
                note = "deleted clone copy"
            else:
                if src != dest and (src.exists() or src.is_symlink()):
                    raise FileExistsError(f"Destination already exists: {src}")
                if kind == "rl-pclauncher":
                    # Rewrite before moving, so a failed edit remains retryable
                    # at the manifest's destination path.
                    _rewrite_pclauncher_section(dest, new_name, old_name)
                if entry.get("sheet_before"):
                    _restore_sheet(entry)
                if src != dest:
                    move_no_replace(dest, src)
                note = "restored"
            completed.add(entry["dest"])
            reversed_changes.append(FileChange(kind=kind, src=dest, dest=src, note=note))
        except (OSError, UnicodeError) as exc:
            note = f"restore failed: {exc}"
            errors.append(note)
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
            db.remove_game(new_name)
            if not is_clone:
                before = data.get("db_before") or {}
                if before:
                    db.upsert_copy(GameEntry(**{
                        k: v for k, v in before.items()
                        if k in GameEntry.__dataclass_fields__
                    }))
            db.save(tmp_dir=config.effective_atomic_tmp_dir)
            reversed_changes.append(FileChange(
                kind="db", src=None, dest=None,
                note=f"reverted DB {new_name!r} -> {old_name!r}",
            ))
        except (OSError, ValueError) as exc:
            note = f"DB restore failed: {exc}"
            errors.append(note)
            reversed_changes.append(FileChange(kind="db", src=None, dest=None, note=note))

    previous_errors = len(errors)
    finish_undo(manifest_path, data, "moves", completed, errors)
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
    import csv

    out_path.parent.mkdir(parents=True, exist_ok=True)
    with out_path.open("w", encoding="utf-8", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(["game", "field", "before", "after"])
        for game_name, fields in plan.items():
            for field_name, (before, after) in fields.items():
                writer.writerow([game_name, field_name, before, after])
    return out_path
