"""Every change that can still be undone, whichever command made it.

Each command that moves, replaces or edits files leaves a record of what it
did, and its own ``--undo`` reads it. :func:`list_records` reads the records of
all of them, and :func:`steps` says what undoing one brings back. Nothing here
changes a file: ``spindoctor undo`` hands the record to the command it is from.
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Callable, Iterable, Optional

from . import _undo

# Kind: the folder of its records, or a word for those kept with the ROMs.
MIGRATION, CURATION, EDIT, RENAME, IMPORT, THEMES, PLAY_TIMES = (
    "migrations", "curation", "edits", "renames", "media_imports", "themes", "play-times")
MISPLACED, LAYOUT, PATHS = "misplaced", "folder-layout", "fixed-paths"
# The list with the entries of a record, and the texts each of them has.
_ENTRIES = {
    MIGRATION: ("moves", ("src", "dest")), CURATION: ("moves", ("src", "dest")), EDIT: ("games", ("game",)),
    RENAME: ("moves", ("src", "dest")), IMPORT: ("imports", ("src", "dest")), THEMES: ("swaps", ("target", "backup")),
    PLAY_TIMES: ("files", ("path", "backup")), MISPLACED: ("moves", ("src", "dest")), LAYOUT: ("moves", ("src", "dest")),
    PATHS: ("changes", ("file", "key", "old", "new")),
}


@dataclass
class UndoRecord:
    """One run that can be undone. Archiving extra copies leaves a record for
    each system, and one run's records go together."""
    name: str                       # what ``spindoctor undo`` takes
    kind: str
    what: str                       # "Rename Orbit Runner to Orbit Runner (USA)"
    when: str                       # "2026-12-31 14:43:05"
    paths: "list[Path]"
    count: int = 0                  # files, or games for an edit
    systems: "list[str]" = field(default_factory=list)      # the ones that can be undone alone
    undone: bool = False            # the record stays after an undo
    damaged: str = ""               # why it can't be read
    run: str = ""                   # the run that left it, with the records of other systems

    @property
    def time(self) -> float:
        try:
            return datetime.strptime(self.when, "%Y-%m-%d %H:%M:%S").timestamp()
        except ValueError:
            return 0.0


# What a run that left a record of each kind did, for one too damaged to say more.
_KINDS = {
    MIGRATION: "Move the library", CURATION: "Archive extra copies", EDIT: "Edit info", RENAME: "Rename a game",
    IMPORT: "Add media", THEMES: "Theme pack", PLAY_TIMES: "Fix lost play times", MISPLACED: "Move misplaced games",
    LAYOUT: "Change folder layout", PATHS: "Fix paths",
}


def _when(path: Path, data: dict) -> str:
    # A damaged record still has the time in its name, or its folder's.
    named = re.findall(r"\d{8}_\d{6}", f"{path.parent.name} {path.name}")
    try:
        made = datetime.strptime(str(data.get("timestamp") or "".join(named[-1:])), "%Y%m%d_%H%M%S")
    except ValueError:
        try:
            made = datetime.fromtimestamp(path.stat().st_mtime)
        except OSError:
            return ""
    return made.strftime("%Y-%m-%d %H:%M:%S")


def _files(number: int) -> str:
    return f"{number} file{'' if number == 1 else 's'}"


def _what(kind: str, data: dict, count: int) -> str:
    from ._findings import named

    system = str(data.get("system") or "")
    if kind == MIGRATION:
        verb = "Copy" if data.get("keep_source") else "Move"
        return f"{verb} the library to {data.get('target_root') or 'another folder'}"
    if kind == PATHS:
        old, new = next(iter(data.get("paths") or ()), ("", ""))
        return f"Fix paths: {old} to {new}" if old else _KINDS[kind]
    if kind == CURATION:
        return f"{_KINDS[kind]}, {system or 'one system'}"
    if kind == EDIT:
        return f"Edit info, {system}: {count} game{'' if count == 1 else 's'}"
    if kind == RENAME:
        return f"{'Clone' if data.get('clone') else 'Rename'} {data.get('old_name') or 'a game'} " \
               f"{'as' if data.get('clone') else 'to'} {data.get('new_name') or 'another name'}"
    if kind == IMPORT:
        label = str(data.get("label") or "")
        name = ("Put in generated media" if label.startswith("generate-media")
                else "Fix videos" if label == "check-videos" else "Add media")
        systems = {str(e.get("system") or "") for e in data.get("imports") or ()} - {""}
        return f"{name}, {named(sorted(systems))}" if systems else name
    if kind == THEMES:
        scopes = {str(e.get("target_scope") or "") for e in data.get("swaps") or ()} - {""}
        return f"Theme pack, {named(sorted(scopes))}" if scopes else "Theme pack"
    return f"{_KINDS[kind]}, {system}" if kind == LAYOUT else _KINDS[kind]


def _read(kind: str, path: Path) -> Optional[UndoRecord]:
    """The record at *path*; None when its run changed nothing."""
    key, fields = _ENTRIES[kind]
    name = f"{kind}/{path.parent.name if kind in (THEMES, PLAY_TIMES) else path.name}"
    if kind in (MISPLACED, LAYOUT):
        name = str(path)        # kept with the ROMs, not in SpinDoctor's folder
    try:
        data = _undo.read_record(path, key, fields)
    except ValueError as exc:
        return UndoRecord(name, kind, f"{_KINDS[kind]} (damaged record)", _when(path, {}), [path],
                          damaged=str(exc))
    except OSError:
        return None             # undone, or its drive went, since the folder was listed
    entries = data.get(key) or []
    count = len(entries) + len(data.get("creates") or []) if kind == LAYOUT else len(entries)
    if kind == PATHS:           # a file can have several changes, and our own settings are one more
        count = len({entry["file"] for entry in entries}) + bool(data.get("settings"))
    if not count and kind != RENAME:    # a game without files still has a new name
        return None
    record = UndoRecord(name, kind, _what(kind, data, count), _when(path, data), [path], count)
    if kind == THEMES:
        left = [e for e in entries if not e.get("undone")]
        record.undone = not left
        record.systems = sorted({str(e.get("target_scope") or "") for e in left} - {""})
    elif kind == PLAY_TIMES:
        record.undone = all(e.get("undone") for e in entries)
    elif kind == CURATION:
        record.systems = [str(data.get("system") or "")]
        record.run = str(data.get("run") or "")
    return record


def _curation_runs(records: "Iterable[UndoRecord]") -> "list[UndoRecord]":
    """One record for each run, which can hold one for each system."""
    from ._findings import named

    runs: "dict[str, UndoRecord]" = {}
    for record in records:
        first = runs.setdefault(record.run or record.name, record)
        if first is not record:
            first.paths += record.paths
            first.count += record.count
            first.systems += record.systems
            first.what = f"Archive extra copies, {named(first.systems)}"
    return list(runs.values())


def list_records(roms_dir: str = "", *, own_folder: bool = True) -> "list[UndoRecord]":
    """Every record, newest first. Some are kept with the ROMs, under
    *roms_dir*: "" leaves those out, for a drive that may be asleep.
    Without *own_folder* only those are read."""
    from . import curate, edit, fix_paths, media_scan, migrate, misplaced, organize, play_time_fix, themes

    found: "list[UndoRecord]" = []

    def add(kind: str, paths: Callable[[], Iterable[Path]], gather=list) -> None:
        try:
            listed = list(paths())
        except OSError:
            return              # one folder that can't be read must not hide the others
        found.extend(gather(record for record in (_read(kind, path) for path in listed) if record))

    if own_folder:
        add(MIGRATION, migrate.list_manifests)
        add(PATHS, fix_paths.list_records)
        add(CURATION, curate.list_manifests, _curation_runs)
        add(EDIT, edit.list_edit_manifests)
        add(RENAME, edit.list_rename_manifests)
        add(IMPORT, media_scan.list_manifests)
        add(THEMES, themes.list_manifests)
        add(PLAY_TIMES, play_time_fix.list_records)
    if roms_dir:
        roms = Path(roms_dir)
        add(MISPLACED, lambda: misplaced.list_misplaced_manifests(roms))
        add(LAYOUT, lambda: organize.list_manifests(roms))
    return sorted(found, key=lambda record: (record.when, record.name), reverse=True)


def find_record(name: str, roms_dir: str = "") -> Optional[UndoRecord]:
    """The record *name* is the name, the file name or the path of."""
    def same(a, b) -> bool:
        return os.path.normcase(os.path.abspath(os.path.expanduser(str(a)))) == os.path.normcase(str(b))

    records = list_records(roms_dir)
    for record in records:
        places = record.paths + ([record.paths[0].parent] if record.kind in (THEMES, PLAY_TIMES) else [])
        if name == record.name or any(same(name, place) for place in places):
            return record
    # A run of several systems goes by the name of any of its records.
    short = name.replace("\\", "/").rpartition("/")[2]
    return next((r for r in records if any(p.name == short for p in r.paths) or r.name.endswith("/" + short)), None)


def steps(record: UndoRecord, system: str = "") -> "list[str]":
    """What undoing *record* brings back, a line for each file; with *system*,
    only that system's. Files that can't come back, or that were changed since
    and stay, are named as such."""
    lines: "list[str]" = []
    for path in record.paths:
        key, fields = _ENTRIES[record.kind]
        data = _undo.read_record(path, key, fields)
        if record.kind == CURATION and system and str(data.get("system") or "").casefold() != system.casefold():
            continue
        entries = data.get(key) or []
        if record.kind == EDIT:
            for entry in entries:
                for name, values in (entry.get("changes") or {}).items():
                    lines.append(f"{entry['game']}: {name} is {values[0] or 'empty'} again, not {values[1] or 'empty'}")
        elif record.kind == PATHS:
            lines += [f"{e['file']}: {e['key']} is {e['old']} again, not {e['new']}" for e in entries]
            if data.get("settings"):
                lines.append("SpinDoctor's settings use the old folders again")
        elif record.kind == THEMES:
            lines += [f"Put back {e['target']}" for e in entries if not e.get("undone")
                      and (not system or str(e.get("target_scope") or "").casefold() == system.casefold())]
        elif record.kind == PLAY_TIMES:
            from . import play_time_fix
            lines += play_time_fix.undo_steps(data)
        elif record.kind == IMPORT:
            lines += _import_steps(data)
        else:
            lines += _move_steps(record.kind, data)
    return lines


def _there(path: str) -> bool:
    return os.path.lexists(path)


def _import_steps(data: dict) -> "list[str]":
    from .media_scan import changed_since_import

    lines = []
    for entry in data.get("imports") or []:
        dest, replaced = entry["dest"], bool(entry.get("backup"))
        if dest not in (data.get("pending") or []) and changed_since_import(entry):
            lines.append(f"Stays, because it was changed since: {dest}")
        elif entry.get("action") == "move":
            lines.append(f"Move {dest} back to {entry['src']}" + (", and put back the file it replaced" if replaced else ""))
        elif replaced:
            lines.append(f"Put back the file that was at {dest}")
        else:
            lines.append(f"Take out {dest}" + ("" if _there(dest) else " (it is gone already)"))
        lines += [f"Put back {other.get('path')}" for other in entry.get("also_replaced") or ()]
    return lines


def _move_steps(kind: str, data: dict) -> "list[str]":
    lines = []
    copies = bool(data.get("clone") or data.get("keep_source"))
    for entry in data.get("moves") or []:
        src, dest = entry["src"], entry["dest"]
        if src == dest:
            continue            # a file whose text was changed, not its place
        if not _there(dest) and not (dest in (data.get("pending") or []) and _there(src)):
            lines.append(f"Can't come back, because it isn't there: {dest}")
        elif copies:
            lines.append(f"Delete the copy {dest}")
        else:
            lines.append(f"Move {dest} back to {src}")
    lines += [f"Delete {made.get('path')}" for made in data.get("creates") or ()]
    if kind == RENAME:
        old, new = data.get("old_name"), data.get("new_name")
        lines.insert(0, f"Take {new} off the wheel" if data.get("clone") else f"The wheel lists {old} again, not {new}")
    if kind == MIGRATION and data.get("path_changes"):
        files = len({change.get("file") for change in data["path_changes"]})
        lines.append(f"The paths in {files} settings file{'' if files == 1 else 's'} of the cabinet are the old ones again")
    if kind == MIGRATION and data.get("config_before"):
        lines.append("SpinDoctor's settings use the old folders again")
    return lines
