"""Every copy SpinDoctor made before it changed something, and what each is a copy of.

Three kinds can be put back on their own: the ``.bak`` copy of one file (``backup
sidecar restore``), what a reset of the favorites or play statistics deleted
(``scrub-restore``), and LEDBlinky's files (``backup restore --include
ledblinky``). Nothing here changes a file.
"""
from __future__ import annotations

import json
import os
import re
from collections import defaultdict
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path, PureWindowsPath
from typing import Iterator, Optional

from . import config as _config
from .backup import COMPLETE, INCOMPLETE, UNCHECKED, describe_backup, is_sidecar_of, list_backups
from .config import Config
from .scrub import MANIFEST

FILE, RESET, LEDBLINKY = "file", "reset", "ledblinky"
_COPY = re.compile(r"(?P<name>.+)\.(?P<when>\d{8}_\d{6})(?:_\d+)?\.bak", re.I)
_RESET = re.compile(r"(?P<kind>scrub|before-restore)-(?P<when>\d{8}_\d{6})(?:_\d+)?", re.I)


@dataclass
class SavedCopy:
    kind: str
    path: Path
    what: str
    when: Optional[datetime]
    size_bytes: int = 0
    # What FILE is a copy of. None when that isn't clear: two files have its name, or none has.
    file: Optional[Path] = None


def _time(stamp: str) -> Optional[datetime]:
    with suppress(ValueError):
        return datetime.strptime(stamp, "%Y%m%d_%H%M%S")
    return None


def _walk(folder: Path, depth: int) -> Iterator["tuple[Path, list[str]]"]:
    """*folder* and the folders up to *depth* levels below it, each with the
    names of its files. A linked folder isn't entered."""
    pending = [(os.fspath(folder), depth)]
    while pending:
        here, left = pending.pop()
        files = []
        try:
            with os.scandir(here) as entries:
                for entry in entries:
                    with suppress(OSError):
                        if not entry.is_dir(follow_symlinks=False):
                            files.append(entry.name)
                        elif left:
                            pending.append((entry.path, left - 1))
        except OSError:
            continue
        yield Path(here), files


class _Cabinet:
    """Finds the file each copy is of, and its name in plain words."""

    def __init__(self, config: Config) -> None:
        def folder(value: str) -> Optional[Path]:
            return Path(value) if value else None

        self.config = config
        self.hyperspin, self.rocketlauncher = folder(config.hyperspin_dir), folder(config.rocketlauncher_dir)
        self.ledblinky, self.emulators = folder(config.ledblinky_dir), folder(config.emulators_dir)
        self.databases = config.databases_dir if self.hyperspin else None
        self.mame = Path(config.mame_executable).parent if config.mame_executable else None
        self.startup = self._startup_script()
        self._names: "dict[Path, dict[str, list[str]]]" = {}
        self._emulator_folders: "Optional[dict[str, list[Path]]]" = None

    def _startup_script(self) -> Optional[Path]:
        from .startup_script import find

        with suppress(OSError, ValueError):
            return find(self.config.hyperspin_dir).path
        return None

    # -- where copies are ----------------------------------------------------
    def beside(self) -> "list[tuple[Path, int]]":
        """Folders with files SpinDoctor edits, and how many levels below them to look."""
        found = []
        if self.hyperspin and self.databases:
            found += [(self.hyperspin, 0), (self.hyperspin / "Settings", 0), (self.databases, 1)]
        if self.startup:
            found.append((self.startup.parent, 0))
        if self.rocketlauncher:
            # Not its Media, which can hold a hundred thousand pictures.
            found += [(self.rocketlauncher, 0)]
            found += [(self.rocketlauncher / name, 3) for name in ("Settings", "Modules", "Profiles")]
        if self.ledblinky:
            found.append((self.ledblinky, 1))
        if self.emulators:
            found.append((self.emulators, 3))
        if self.mame:
            found.append((self.mame, 1))
        return found

    # -- which file a copy is of ---------------------------------------------
    def _files_named(self, folder: Path, name: str) -> "list[Path]":
        """The files in *folder* called *name*, with or without their extension."""
        if folder not in self._names:
            names: "dict[str, list[str]]" = defaultdict(list)
            with suppress(OSError):
                for entry in os.listdir(folder):
                    if not entry.lower().endswith(".bak"):
                        for known_as in {entry.lower(), os.path.splitext(entry)[0].lower()}:
                            names[known_as].append(entry)
            self._names[folder] = names
        return [folder / n for n in self._names[folder].get(name.lower(), ())]

    def _pick(self, copy: Path, folders) -> Optional[Path]:
        """The one file in *folders* that *copy* is of; None for none, or for several."""
        name = _COPY.fullmatch(copy.name).group("name")
        found = [f for folder in dict.fromkeys(folders) for f in self._files_named(folder, name)
                 if f.is_file() and is_sidecar_of(f, copy)]
        whole = [f for f in found if f.name.lower() == name.lower()]
        found = whole or found
        if len(found) > 1 and _starts_with(copy, b"MZ"):
            found = [f for f in found if f.suffix.lower() == ".exe"]
        return found[0] if len(found) == 1 else None

    def _taken(self, copy: Path, folders) -> bool:
        name = _COPY.fullmatch(copy.name).group("name")
        return any(self._files_named(folder, name) for folder in folders)

    def _gone(self, copy: Path, folder: Path) -> Optional[Path]:
        """What *copy*, of a file that isn't in *folder* any more, was called there."""
        name = _COPY.fullmatch(copy.name).group("name")
        if not folder.is_dir():
            return None
        for suffix in ("", ".xml", ".ini"):
            file = folder / (name + suffix)
            if (suffix or file.suffix.lower() in (".xml", ".ini", ".cfg")) and is_sidecar_of(file, copy):
                if suffix and not _starts_with(copy, b"<" if suffix == ".xml" else b"["):
                    continue
                return file
        return None

    def original(self, copy: Path) -> Optional[Path]:
        """The file *copy* is of; None when that isn't certain."""
        root = Path(self.config.backup_dir) if self.config.backup_dir else None
        try:
            area, *below = copy.parent.relative_to(root).parts if root else ("",)
        except ValueError:
            area, below = "", []
        area = area.lower()
        name = _COPY.fullmatch(copy.name).group("name")
        if area == "hyperspin" and not below and self.hyperspin and self.databases:
            folders = [self.databases / name, self.hyperspin / "Settings", self.hyperspin]
            folders += [self.startup.parent] if self.startup else []
            with suppress(OSError):
                folders += [Path(e.path) for e in os.scandir(self.databases) if e.is_dir()]
            home = self.databases / name
        elif area == "rocketlauncher" and self.rocketlauncher:
            folders = [self.rocketlauncher.joinpath(*below)]
            if len(below) == 1:     # some writers keep only the name of the file's folder
                folders += [self.rocketlauncher / part / below[0] for part in ("Settings", "Modules")]
                folders += [self.databases / below[0]] if self.databases else []
            home = next((f for f in folders if f.is_dir()), folders[0])
        elif area == "ledblinky" and not below and self.ledblinky:
            folders = [folder for folder, _files in _walk(self.ledblinky, 1)]
            home = self.ledblinky
        elif area == "emulators" and len(below) == 1:
            folders = self._emulators_named(below[0])
            home = folders[0] if len(folders) == 1 else None
        elif root and (area or copy.parent == root):
            return None
        else:
            folders, home = [copy.parent], copy.parent
        found = self._pick(copy, folders)
        if found is None and home is not None and not self._taken(copy, folders):
            return self._gone(copy, home)
        return found

    def _emulators_named(self, name: str) -> "list[Path]":
        if self._emulator_folders is None:
            self._emulator_folders = found = defaultdict(list)
            for top in dict.fromkeys(f for f in (self.emulators, self.mame) if f):
                for folder, _files in _walk(top, 3):
                    if folder not in found[folder.name.lower()]:
                        found[folder.name.lower()].append(folder)
        return self._emulator_folders.get(name.lower(), [])

    # -- what it is, in words ------------------------------------------------
    def what(self, file: Path) -> str:
        if self.startup and file == self.startup:
            return "HyperSpin's Startup Script"
        for folder, name in ((self.databases, ""), (self.rocketlauncher, "RocketLauncher"),
                             (self.ledblinky, "LEDBlinky"), (self.emulators, "Emulators"),
                             (self.hyperspin, "HyperSpin")):
            try:
                below = file.relative_to(folder) if folder else None
            except ValueError:
                continue
            if below is None:
                continue
            if name:
                if name == "HyperSpin" and len(below.parts) == 2 and below.parts[0].lower() == "settings":
                    return "HyperSpin settings" if file.stem.lower() == "settings" else f"{file.stem} wheel settings"
                return f"{name}: {below}"
            if len(below.parts) == 2 and file.stem.lower() == below.parts[0].lower():
                return "Main Menu" if file.stem.lower() == "main menu" else f"{file.stem} game list"
            return f"Game list: {below}"
        return str(file)


def _starts_with(path: Path, start: bytes) -> bool:
    with suppress(OSError):
        with open(path, "rb") as stream:
            return stream.read(64).lstrip(b"\xef\xbb\xbf \t\r\n").startswith(start)
    return False


def _copies_of_files(config: Config) -> "list[SavedCopy]":
    cabinet = _Cabinet(config)
    places = cabinet.beside()
    if config.backup_dir:
        root = Path(config.backup_dir)
        places += [(root / "HyperSpin", 0), (root / "LEDBlinky", 0), (root / "RocketLauncher", 4),
                   (root / "Emulators", 1)]
    found: "dict[str, SavedCopy]" = {}
    for top, depth in places:
        for folder, files in _walk(top, depth):
            for name in files:
                match = _COPY.fullmatch(name)
                path = folder / name
                key = os.path.normcase(os.path.abspath(path))
                if match is None or key in found:
                    continue
                file = cabinet.original(path)
                size = 0
                with suppress(OSError):
                    size = path.stat().st_size
                found[key] = SavedCopy(FILE, path, cabinet.what(file) if file else match.group("name"),
                                       _time(match.group("when")), size, file)
    return list(found.values())


def _listed(names: "list[str]") -> str:
    return " and ".join(names) if len(names) < 3 else f"{', '.join(names[:-1])}, and {names[-1]}"


def _reset_parts(files: list) -> str:
    """What is in a backup of a reset, in words."""
    parts, wheels = {}, {}
    for entry in files:
        below = PureWindowsPath(str(entry.get("backup") or "")).parts if isinstance(entry, dict) else ()
        if below == ("favorites.json",):
            parts["your favorites"] = 0
        elif below[:1] == ("stats",):
            parts["the play statistics"] = 1
        elif below[:1] == ("hs_favorites",):
            parts["HyperSpin's own favorites"] = 2
        elif below[:1] == ("wheels",) and len(below) > 2:
            wheels[below[2]] = None
    names = sorted(parts, key=parts.get) + [f"the {wheel} wheel" for wheel in wheels]
    text = _listed(names)
    return text[:1].upper() + text[1:]


def _resets(config: Config) -> "list[SavedCopy]":
    """What a reset of the favorites or play statistics deleted."""
    folders = [Path(config.backup_dir)] if config.backup_dir else []
    found = []
    for top in dict.fromkeys([*folders, _config.CONFIG_DIR / "backups"]):
        try:
            names = os.listdir(top)
        except OSError:
            continue
        for name in names:
            match, folder = _RESET.fullmatch(name), top / name
            if match is None:
                continue
            try:
                files = json.loads((folder / MANIFEST).read_text(encoding="utf-8"))["files"]
                what = _reset_parts(files)
            except (OSError, ValueError, KeyError, TypeError):
                continue            # not one of these, or damaged: it can't be put back
            if not what:
                continue
            size = 0
            for _here, _folders, inside in os.walk(folder):
                for file in inside:
                    with suppress(OSError):
                        size += os.path.getsize(os.path.join(_here, file))
            if match.group("kind").lower() != "scrub":
                what += " (from before a restore)"
            found.append(SavedCopy(RESET, folder, what, _time(match.group("when")), size))
    return found


def _ledblinky_backups(config: Config) -> "list[SavedCopy]":
    """Backups of LEDBlinky alone: made on its page, or by a restore of its files."""
    folders = [config.backup_dir, os.path.dirname(config.ledblinky_dir) if config.ledblinky_dir else ""]
    found = []
    for top in dict.fromkeys(Path(f) for f in folders if f):
        with suppress(OSError):
            for root in list_backups(top):
                entry = describe_backup(root)
                if entry["components"] != ["ledblinky"] or entry["status"] not in (COMPLETE, UNCHECKED, INCOMPLETE):
                    continue
                what = "LEDBlinky's files"
                if entry["label"] == "before-restore":
                    what += " (from before a restore)"
                elif entry["label"]:
                    what += f" ({entry['label']})"
                when = None
                with suppress(ValueError):
                    when = datetime.fromisoformat(entry["timestamp"])
                found.append(SavedCopy(LEDBLINKY, root, what, when, entry["size_bytes"]))
    return found


def saved_copies(config: Config) -> "list[SavedCopy]":
    """Every copy that can undo one change, newest first."""
    found = _copies_of_files(config) + _resets(config) + _ledblinky_backups(config)
    return sorted(found, key=lambda c: (c.when or datetime.min, str(c.path)), reverse=True)
