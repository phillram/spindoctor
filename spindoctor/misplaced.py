"""Detect ROMs that are likely in the wrong system folder.

A ROM is *misplaced* when the containing system can't use its extension,
e.g. a ``.nes`` file inside the ``snes`` folder. A file is left alone when

* the extension is in the system's own list, or, for a system without one, in
  ``Rom_Extension`` of the emulator RocketLauncher starts for that wheel (one
  RetroArch entry lists every console's, so it can't overrule a real list),
* the wheel's database lists a game of that name,
* SpinDoctor doesn't know what the system takes (no list, no emulator), or
* the system holds PC games, whose folders contain any kind of file.

The scanner suggests the wheels on this cabinet that do take the extension.

When the user passes ``--apply`` to the CLI, ``apply_moves`` relocates
each misplaced ROM that has exactly one such wheel and writes a JSON
manifest so the change can be undone with ``--undo``.
"""
from __future__ import annotations

import json
import shutil
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Iterable, Optional

from .config import Config, ROM_EXTENSIONS, get_rom_extensions, get_system_overrides
from ._utils import move_no_replace, numbered_path_key, unique_path
from ._undo import begin_step, complete_step, finish_undo, undo_entries


MANIFEST_PREFIX = "_spindoctor-misplaced-"


# Generic container extensions that match many systems and don't tell us
# anything about the actual platform — exclude from "misplaced" reasoning
# because their presence is never wrong on its own.
_GENERIC_EXTS = {".zip", ".7z", ".rar", ".bin", ".cue", ".iso", ".img", ".chd"}

# Programs, shortcuts and settings (Sinden_border.exe, desktop.ini) are no ROMs.
_NOT_ROMS = {".exe", ".bat", ".cmd", ".lnk", ".url", ".ini"}


@dataclass
class MisplacedRom:
    path: Path
    current_system: str
    extension: str
    suggested_systems: list[str] = field(default_factory=list)
    reason: str = "extension"


def _own_extensions(system_name: str) -> set[str]:
    """The extensions listed for *system_name* itself, in lower case. Empty when
    :func:`get_rom_extensions` has only its default list, a guess, to offer."""
    exts = get_rom_extensions(system_name)
    return set() if exts is ROM_EXTENSIONS["default"] else {e.lower() for e in exts}


def _systems_that_take(ext: str, known_systems: Iterable[str], current: str) -> list[str]:
    """The systems a file with extension *ext* could belong to.

    With *known_systems*, only those: a move has to end up in a real wheel's
    folder. Without, every name in the built-in table and the overrides.
    """
    known = sorted((s for s in known_systems if s != current), key=str.lower)
    if known:
        return [s for s in known if ext in _own_extensions(s) and not _holds_programs(s)]
    matches = {key for key, exts in ROM_EXTENSIONS.items()
               if key != "default" and ext in (e.lower() for e in exts)}
    matches.update(name for name in get_system_overrides() if ext in _own_extensions(name))
    matches.discard(current)
    return sorted(matches, key=str.lower)


def _holds_programs(system_name: str, emulator: Optional[str] = None) -> bool:
    """A wheel of PC games: its folders hold whatever each game installed."""
    from .audit import keeps_title_case

    return keeps_title_case(system_name) or (emulator or "").strip().lower() == "pclauncher"


def find_misplaced_in_system(
    system_name: str,
    config: Config,
    known_systems: Iterable[str] = (),
) -> list[MisplacedRom]:
    """Walk a system's ROM folder and flag every file the system can't use
    (the module docstring says what is left alone).

    Generic container extensions (``.zip``, ``.bin``, ``.iso``, …) that
    could legitimately belong to almost any platform are skipped — those
    are ambiguous on inspection alone and would only create false noise.
    """
    from .database import load_database
    from .rocketlauncher import _read_system_default_emulator, read_rl_rom_extensions

    roms_dir = Path(config.roms_dir) / system_name
    if not roms_dir.exists():
        return []

    rl_dir = Path(config.rocketlauncher_dir) if config.rocketlauncher_dir else None
    emulator = _read_system_default_emulator(system_name, rl_dir) if rl_dir else None
    if _holds_programs(system_name, emulator):
        return []
    expected = _own_extensions(system_name)
    if emulator and not expected:
        expected = {f".{e.strip().lstrip('.')}"
                    for e in read_rl_rom_extensions(system_name, rl_dir) or ()}
    if not expected:
        return []
    recursive = bool(get_system_overrides().get(system_name, {}).get("recursive_scan"))
    iterator = roms_dir.rglob("*") if recursive else roms_dir.iterdir()

    games: Optional[set[str]] = None
    suggestions: dict[str, list[str]] = {}
    known_systems = tuple(known_systems)
    misplaced: list[MisplacedRom] = []
    for path in iterator:
        if not path.is_file():
            continue
        ext = path.suffix.lower()
        if not ext or ext in expected or ext in _GENERIC_EXTS or ext in _NOT_ROMS:
            continue
        if ext not in suggestions:
            suggestions[ext] = _systems_that_take(ext, known_systems, system_name)
        # If no other system owns this extension, it's probably noise
        # (a .txt, .nfo, screenshot...) and shouldn't be reported.
        if not suggestions[ext]:
            continue
        if games is None:
            games = ({name.lower() for name in load_database(system_name, config.databases_dir).games()}
                     if config.hyperspin_dir else set())
        if path.stem.lower() in games:
            continue
        misplaced.append(
            MisplacedRom(
                path=path,
                current_system=system_name,
                extension=ext,
                suggested_systems=list(suggestions[ext]),
                reason="extension",
            )
        )
    misplaced.sort(key=lambda m: (m.extension, m.path.name.lower()))
    return misplaced


# ─── apply / undo ─────────────────────────────────────────────────────────────

@dataclass
class MoveResult:
    moved: list[tuple[Path, Path]] = field(default_factory=list)
    skipped: list[tuple[Path, str]] = field(default_factory=list)


def apply_moves(
    items: Iterable[MisplacedRom],
    config: Config,
    manifest_dir: Optional[Path] = None,
) -> tuple[MoveResult, Optional[Path]]:
    """Move each *items* entry into its suggested system's folder.

    Items with no suggestion, with more than one, or whose target already
    exists are skipped (with a reason). Returns a ``MoveResult`` and the manifest path so a
    subsequent ``--undo`` can reverse the change.
    """
    result = MoveResult()
    manifest_entries: list[dict] = []
    roms_root = Path(config.roms_dir)

    out_dir = manifest_dir or roms_root
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    manifest_path = unique_path(out_dir / f"{MANIFEST_PREFIX}{stamp}.json")
    data = {"timestamp": stamp, "moves": manifest_entries}
    for item in items:
        if not item.suggested_systems:
            result.skipped.append((item.path, "no suggested system"))
            continue
        if len(item.suggested_systems) > 1:
            result.skipped.append((item.path, "more than one wheel takes it: "
                                   + ", ".join(item.suggested_systems)))
            continue
        target_system = item.suggested_systems[0]
        target_dir = roms_root / target_system
        target_path = target_dir / item.path.name
        if target_path.exists():
            result.skipped.append((item.path, f"target exists: {target_path}"))
            continue
        entry = {
            "src": str(item.path),
            "dest": str(target_path),
            "from_system": item.current_system,
            "to_system": target_system,
        }
        begin_step(manifest_path, data, "moves", entry)
        try:
            target_dir.mkdir(parents=True, exist_ok=True)
            shutil.move(str(item.path), str(target_path))
        except OSError as e:
            result.skipped.append((item.path, f"move failed: {e}"))
            continue
        result.moved.append((item.path, target_path))
        complete_step(manifest_path, data, entry)

    if not manifest_entries:
        return result, None

    return result, manifest_path


def undo_moves(manifest_path: Path) -> dict:
    """Reverse the moves described by *manifest_path*. Returns a summary."""
    data = json.loads(manifest_path.read_text(encoding="utf-8"))
    summary = {"reverted": 0, "errors": []}
    completed = set()
    entries = list(undo_entries(data, "moves", completed, summary["errors"]))
    for entry in reversed(entries):
        src = Path(entry["src"])
        dest = Path(entry["dest"])
        try:
            if not dest.exists():
                summary["errors"].append(f"missing during undo: {dest}")
                continue
            move_no_replace(dest, src)
            summary["reverted"] += 1
            completed.add(entry["dest"])
        except OSError as e:
            summary["errors"].append(f"could not revert {dest} → {src}: {e}")
    finish_undo(manifest_path, data, "moves", completed, summary["errors"])
    return summary


def list_misplaced_manifests(roms_dir: Path) -> list[Path]:
    """The records :func:`apply_moves` left in *roms_dir*, oldest first."""
    if not roms_dir.exists():
        return []
    return sorted(roms_dir.glob(f"{MANIFEST_PREFIX}*.json"), key=numbered_path_key)


def find_latest_misplaced_manifest(roms_dir: Path) -> Optional[Path]:
    manifests = list_misplaced_manifests(roms_dir)
    return manifests[-1] if manifests else None
