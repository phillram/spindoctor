"""Change the folder that paths start with, in every settings file that names it.

``fix-paths`` does this for a library that was moved by hand, or whose drive
letter changed. ``migrate`` does it for the folders it moves. Covered are the
INI files of HyperSpin, RocketLauncher, and LEDBlinky, and SpinDoctor's own
``config.json``.

Only whole folder names match (``D:\\Arcade`` isn't in ``D:\\Arcade2``), in any
case and with either slash. Everything else in a file keeps its exact bytes.
"""
from __future__ import annotations

import os
import re
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Callable, Iterable, Iterator, NamedTuple, Optional

from . import config as _config
from ._errors import humanize_oserror
from ._text import decode_windows_text
from ._undo import checkpoint, finish_undo, read_record
from ._utils import atomic_write_bytes, numbered_path_key, unique_path

RECORD_PREFIX = "fix-paths-"
OUR_SETTINGS = "SpinDoctor's settings"

Pairs = Iterable["tuple[str, str]"]      # (old folder, new folder)


class Change(NamedTuple):
    """One value of an INI file."""
    file: str
    line: int       # from 1
    section: str
    key: str
    old: str
    new: str


class Setting(NamedTuple):
    """One value of ``config.json``."""
    where: tuple      # the keys that lead to it
    old: str
    new: str

    @property
    def name(self) -> str:
        return " > ".join(str(part) for part in self.where)


@dataclass
class PathPlan:
    pairs: list[tuple[str, str]]
    changes: list[Change] = field(default_factory=list)
    settings: list[Setting] = field(default_factory=list)
    # What stays as it is, and why.
    left_alone: list[str] = field(default_factory=list)
    # Files that couldn't be read, and programs whose folder isn't there.
    unread: list[str] = field(default_factory=list)
    missing: list[str] = field(default_factory=list)
    # {file to change: its place in the backup}
    kept_as: dict[str, str] = field(default_factory=dict)

    @property
    def files(self) -> list[str]:
        return list(dict.fromkeys(change.file for change in self.changes))


# ─── folders ──────────────────────────────────────────────────────────────────


def _is_windows(path: str) -> bool:
    return bool(re.match(r"[A-Za-z]:|\\\\", path))


def _drive_root(path: str) -> str:
    return path[:2] + "\\" if re.fullmatch(r"[A-Za-z]:[\\/]*", path) else ""


def whole_folder(typed: str) -> str:
    """The folder or drive the user typed, in one spelling: ``e:`` is ``e:\\``.

    Raises ``ValueError`` when it isn't a full path.
    """
    from .migrate import target_folder

    path = str(target_folder(typed))
    if re.match(r"[A-Za-z]:|[\\/]{2}", path):
        path = path.replace("/", "\\")
    path = _drive_root(path) or path.rstrip("\\/")
    if not path or not (_is_windows(path) or Path(path).is_absolute()):
        raise ValueError(f'"{typed}" isn\'t a full folder path. Give one such as D:\\Arcade, or a drive such as D:')
    return path


def _parts(folder: str) -> list[str]:
    return [part.casefold() for part in re.split(r"[\\/]+", folder) if part]


def _is_inside(path: str, folder: str) -> bool:
    inner, outer = _parts(path), _parts(folder)
    return inner[:len(outer)] == outer


def path_mapper(pairs: Pairs) -> Callable[[str], str]:
    """A function that changes every path in a text that starts with an old folder of *pairs*."""
    # (folder, what it becomes), the deepest first: the first that fits wins.
    wanted = [(old, new) for old, new in pairs]
    # Moved into itself (D:\ to D:\Arcade): what names the new place is right already.
    wanted += [(new, new) for old, new in wanted if _is_inside(new, old)]
    wanted.sort(key=lambda pair: (-len(_parts(pair[0])), pair[0] != pair[1]))
    if not wanted:
        return lambda text: text

    def pattern(folder: str) -> str:
        names = r"[\\/]+".join(re.escape(part) for part in re.split(r"[\\/]+", folder) if part)
        if _drive_root(folder):
            return rf"(?<![A-Za-z0-9_]){names}[\\/]+"       # not "D:" alone, which can be a disc drive
        start = (r"(?<![A-Za-z0-9_])" if re.match(r"[A-Za-z]:", folder)
                 else r"(?<![\w.:\\/*?-])" + (r"[\\/]{2}" if folder.startswith(("\\\\", "//")) else r"[\\/]"))
        return rf'{start}{names}(?:[\\/]+|(?=\s*(?:$|[|;"])))'

    find = re.compile("|".join(f"({pattern(old)})" for old, _new in wanted), re.IGNORECASE)

    def replaced(match) -> str:
        old, new = wanted[match.lastindex - 1]
        text = match.group()
        if old == new:
            return text
        slashes = text[len(text.rstrip("\\/")):]
        if "/" in text and "\\" not in text and _is_windows(new):
            new = new.replace("\\", "/")
        return new.rstrip("\\/") + slashes if slashes else new

    return lambda text: find.sub(replaced, text)


# ─── settings files ───────────────────────────────────────────────────────────


class _Root(NamedTuple):
    name: str
    before: str         # the folder as SpinDoctor's settings have it
    folder: str         # where it is now


def _roots(config, to_new: Callable[[str], str], missing: list[str]) -> list[_Root]:
    found = []
    for name, folder, holds in (("HyperSpin", config.hyperspin_dir, "Settings"),
                                ("RocketLauncher", config.rocketlauncher_dir, "Settings"),
                                ("LEDBlinky", config.ledblinky_dir, "Settings.ini")):
        if not folder:
            continue
        places = list(dict.fromkeys((to_new(folder), folder)))
        now = next((place for place in places if os.path.exists(os.path.join(place, holds))), None)
        if now is None:
            missing.append(f"{name}: no {holds} in {' or '.join(places)}, so its settings weren't checked")
        else:
            found.append(_Root(name, folder, now))
    return found


def _settings_files(root: _Root, to_new: Callable[[str], str]) -> Iterator[tuple[Path, str]]:
    """(file, its place in the backup) for the INI files of *root* that can hold paths."""
    from .rl_rom_paths import _RomLookup

    folder = Path(root.folder)

    def moved(path: Path) -> Path:
        new = Path(to_new(str(path)))
        return new if new.exists() else path

    if root.name == "LEDBlinky":
        files = [folder / "Settings.ini"]
    elif root.name == "HyperSpin":
        files = [*sorted(folder.glob("Settings/*.ini")), *sorted(folder.glob("Menu/*/Settings.ini"))]
        script = _startup_script(folder, moved)
        if script:
            files.append(script)
    else:
        modules = moved(_RomLookup(folder).modules_dir())
        files = [*sorted(folder.glob("Settings/*.ini")), *sorted(folder.glob("Settings/*/*.ini")),
                 *sorted(modules.glob("*/*.ini")), *sorted(modules.glob("*/*/*.ini"))]
    for path in files:
        try:
            inside = path.relative_to(folder)
        except ValueError:      # a Modules or Startup Script folder somewhere else
            inside = Path("Elsewhere", *path.parts[1:])
        yield path, str(Path(root.name, inside))


def _startup_script(hyperspin: Path, moved: Callable[[Path], Path]) -> Optional[Path]:
    """The INI of HyperSpin's Startup Script, also when HyperSpin still names its old place."""
    from .rocketlauncher import _read_rl_ini

    program = _read_rl_ini(hyperspin / "Settings" / "Settings.ini").get("startup program", {})
    exe = program.get("executable", "").strip().strip('"')
    if not exe:
        return None
    path = Path(exe)
    if not path.is_absolute():
        path = hyperspin / (program.get("working_directory", "").strip().strip('"') or ".") / path
    ini = moved(path.with_suffix(".ini"))
    return ini if ini.is_file() else None


class _Value(NamedTuple):
    number: int         # of its line, from 0
    section: str
    key: str
    text: str
    match: object


def _read(path: Path) -> tuple[str, list[str], str]:
    """(byte order mark, lines, encoding). Raises ``ValueError`` when writing them could change other bytes."""
    raw = path.read_bytes()
    try:
        text, encoding = decode_windows_text(raw)
    except UnicodeDecodeError as exc:
        raise ValueError("it is damaged") from exc
    if "\0" in text or text.encode(encoding, errors="surrogateescape") != raw:
        raise ValueError("it isn't a plain text file")
    mark = "\ufeff" if text.startswith("\ufeff") else ""
    return mark, text[len(mark):].split("\n"), encoding


def _values(lines: list[str]) -> Iterator[_Value]:
    from .rocketlauncher import _ini_key_match, _ini_section_name

    section = ""
    for number, line in enumerate(lines):
        name = _ini_section_name(line)
        if name is not None:
            section = name
            continue
        match = _ini_key_match(line)
        if match and not match.group(2).startswith(("#", "//")):
            yield _Value(number, section, match.group(2), match.group(3), match)


def _rewrite(path: Path, changes: list[Change]) -> int:
    """Make *changes* in one file, each where its old value still is. Returns how many were made."""
    mark, lines, encoding = _read(path)
    values = list(_values(lines))
    done: set[int] = set()
    for change in changes:
        there = [v for v in values if v.number not in done and v.text == change.old
                 and v.key.casefold() == change.key.casefold() and v.section.casefold() == change.section.casefold()]
        if not there:
            continue
        value = min(there, key=lambda v: abs(v.number + 1 - change.line))
        line = lines[value.number]
        lines[value.number] = value.match.group(1) + change.new + line[value.match.end(3):]
        done.add(value.number)
    if done:
        try:
            payload = (mark + "\n".join(lines)).encode(encoding, errors="surrogateescape")
        except UnicodeEncodeError as exc:
            raise ValueError("the new folder has a letter that this file can't hold") from exc
        atomic_write_bytes(path, payload)
    return len(done)


# ─── what to change, and what not ─────────────────────────────────────────────


class _LeftAlone:
    """Collects the paths that stay as they are, in groups with one reason each."""

    def __init__(self, plan: PathPlan):
        self._new = [new for _old, new in plan.pairs]
        self._drives = {old[0].casefold() for old, _new in plan.pairs if _drive_root(old)}
        self._elsewhere: dict[str, list] = {}
        self._relative: list[str] = []
        self._dead: list[str] = []
        self._letters: list[str] = []

    def note(self, text: str, where: str, base: str) -> None:
        from .rocketlauncher import _is_absolute_path

        for part in (p.strip().strip('"') for p in text.split("|")):
            if _is_absolute_path(part) or part.startswith("\\\\"):
                if not any(_is_inside(part, new) for new in self._new):
                    names = [name for name in re.split(r"[\\/]+", part) if name]
                    top = "\\".join(names[:2]) if _is_windows(part) else "/" + "/".join(names[:2])
                    top = "\\\\" + top if part.startswith("\\\\") else top
                    self._elsewhere.setdefault(top.casefold(), [top, 0, part, where])[1] += 1
            elif re.match(r"\.{1,2}[\\/]", part):
                self._relative.append(part)
                if not os.path.exists(os.path.join(base, part.split('"')[0].replace("\\", os.sep))):
                    self._dead.append(f"{part} in {where}")
            elif re.fullmatch(r"[A-Za-z]:", part) and part[0].casefold() in self._drives:
                self._letters.append(f"{part} in {where}")

    def lines(self) -> list[str]:
        said = []
        for top, count, first, where in sorted(self._elsewhere.values(), key=lambda group: -group[1]):
            gone = "" if top.startswith("\\\\") or os.path.exists(top) else ", which isn't there now"
            said.append(f"{top}{gone}: {count} path(s), such as {first} in {where}. It isn't one of the old folders.")
        if self._relative:
            said.append(f"Paths such as {self._relative[0]}: {len(self._relative)}. They count from the program's own "
                        "folder, so they stay right while the folders keep their places beside each other.")
        if self._dead:
            said.append(f"{len(self._dead)} of those lead to nothing, such as {self._dead[0]}. "
                        "Change the ones you use in RocketLauncherUI or HyperHQ.")
        if self._letters:
            said.append(f"Only a drive letter: {len(self._letters)}, such as {self._letters[0]}. "
                        "It can be a disc drive, so check it yourself.")
        return said


def _relative_fixer(root: _Root, to_new: Callable[[str], str]) -> Callable[[str], str]:
    """Changes the relative paths in a text that stop working when the folders of a move are in place."""
    from .rocketlauncher import _is_absolute_path

    base = to_new(root.before)

    def place(folder: str, path: str) -> str:
        return os.path.normpath(os.path.join(folder, path.replace("\\", os.sep)))

    def fixed(part: str) -> str:
        path = part.strip().strip('"')
        if not re.search(r"[\\/]", path) or _is_absolute_path(path) or path.startswith("\\"):
            return part
        before, now = place(root.before, path), place(base, path)
        target = to_new(before)
        if (os.path.normcase(target) == os.path.normcase(now) or (to_new(now) == now and os.path.exists(now))
                or not (os.path.exists(before) or os.path.exists(target))):
            return part
        new = target
        with suppress(ValueError):      # it is on another drive
            new = os.path.relpath(target, base)
        return part.replace(path, new.replace(os.sep, "\\") if "\\" in path and not os.path.isabs(new) else new)

    return lambda text: "|".join(fixed(part) for part in text.split("|"))


def _strings(value, where=()) -> Iterator[tuple[tuple, str]]:
    if isinstance(value, dict):
        for key, item in value.items():
            yield from _strings(item, where + (key,))
    elif isinstance(value, list):
        for number, item in enumerate(value):
            yield from _strings(item, where + (number,))
    elif isinstance(value, str):
        yield where, value


def plan_paths(config, pairs: Pairs, *, moving: bool = False, relative: bool = False) -> PathPlan:
    """What naming the new folders of *pairs* changes. Only reads.

    *moving* leaves out SpinDoctor's settings, which ``migrate`` changes itself;
    *config* then holds the folders from before the move. *relative* also finds
    the relative paths that stop working once all of *pairs* are in place.
    """
    plan = PathPlan([(old, new) for old, new in pairs])
    to_new = path_mapper(plan.pairs)
    left = _LeftAlone(plan)
    seen: set[str] = set()
    for root in _roots(config, to_new, plan.missing):
        fix_relative = _relative_fixer(root, to_new) if relative else None
        for path, kept_as in _settings_files(root, to_new):
            same = os.path.normcase(os.path.abspath(path))
            if same in seen:
                continue
            seen.add(same)
            try:
                _mark, lines, _encoding = _read(path)
            except (OSError, ValueError) as exc:
                plan.unread.append(f"{path}: {_why(exc)}")
                continue
            for value in _values(lines):
                mapped = to_new(value.text)
                new = fix_relative(mapped) if fix_relative else mapped
                if new != value.text:
                    plan.changes.append(Change(str(path), value.number + 1, value.section, value.key, value.text, new))
                    plan.kept_as[str(path)] = kept_as
                if new == mapped:
                    left.note(new, str(path), root.folder)
    if not moving:
        for where, text in _strings(config.to_dict()):
            new = to_new(text)
            if new != text:
                plan.settings.append(Setting(where, text, new))
            left.note(new, OUR_SETTINGS, "")
    plan.left_alone = left.lines()
    return plan


def _why(exc: Exception) -> str:
    return humanize_oserror(exc) if isinstance(exc, OSError) else str(exc)


# ─── change them ──────────────────────────────────────────────────────────────


def back_up(plan: PathPlan, config) -> Optional[Path]:
    """Copy every file *plan* changes into one new folder, which ``scrub-restore`` can put back.

    Raises ``OSError`` when that fails: then nothing may be changed.
    """
    from .scrub import BackupFile
    from .scrub import back_up as copy_files

    files = [BackupFile(Path(path), Path(plan.kept_as[path])) for path in plan.files]
    if plan.settings and _config.CONFIG_FILE.exists():
        files.append(BackupFile(_config.CONFIG_FILE, Path(_config.CONFIG_FILE.name)))
    if not files:
        return None
    to_new = path_mapper(plan.pairs)
    places = [config.backup_dir, to_new(config.backup_dir)] if config.backup_dir else []
    folder = next((Path(p) for p in places if os.path.isdir(p)), _config.CONFIG_DIR / "backups")
    return copy_files(files, folder / f"old-paths-{_stamp()}")[0]


def change_files(changes: list[Change]) -> tuple[int, list[str]]:
    """Make *changes*. Returns how many were made, and why any file wasn't changed."""
    by_file: dict[str, list[Change]] = {}
    for change in changes:
        by_file.setdefault(change.file, []).append(change)
    done, failed = 0, []
    for path, wanted in by_file.items():
        try:
            done += _rewrite(Path(path), wanted)
        except (OSError, ValueError) as exc:
            failed.append(f"{path}: {_why(exc)}")
    return done, failed


def _change_settings(settings: list[Setting]) -> int:
    """Save each of *settings* whose old value is still there. Returns how many were."""
    if not settings:
        return 0
    data = _config.load_config().to_dict()
    now, done = dict(_strings(data)), 0
    for where, old, new in settings:
        if now.get(tuple(where)) != old:
            continue
        holder = data
        for key in where[:-1]:
            holder = holder[key]
        holder[where[-1]] = new
        done += 1
    if done:
        _config.save_config(_config.Config.from_dict(data))
    return done


@dataclass
class Result:
    values: int = 0         # paths changed in INI files, and in how many files
    files: int = 0
    settings: int = 0       # values of config.json changed
    failed: list[str] = field(default_factory=list)
    record: Optional[Path] = None
    backup: Optional[Path] = None


def apply_paths(plan: PathPlan, config) -> Result:
    """Back up, write the undo record, then change what *plan* lists.

    A file that can't be changed doesn't stop the rest. Raises ``OSError`` when
    nothing was changed because the backup or the record couldn't be made.
    """
    from . import migrate

    _config.refuse_unreadable_config()
    result = Result(backup=back_up(plan, config))
    stamp = _stamp()
    result.record = unique_path(migrate.MIGRATIONS_DIR / f"{RECORD_PREFIX}{stamp}.json")
    checkpoint(result.record, {
        "timestamp": stamp,
        "paths": [list(pair) for pair in plan.pairs],
        "backup": str(result.backup or ""),
        "changes": [change._asdict() for change in plan.changes],
        "settings": [setting._asdict() for setting in plan.settings],
    })
    result.values, result.failed = change_files(plan.changes)
    result.files = len(plan.files) - len(result.failed)
    try:
        result.settings = _change_settings(plan.settings)
    except OSError as exc:
        result.failed.append(f"{OUR_SETTINGS}: {_why(exc)}")
    if not result.values and not result.settings:
        with suppress(OSError):
            result.record.unlink()      # it would undo nothing
        result.record = None
    return result


def _stamp() -> str:
    return datetime.now().strftime("%Y%m%d_%H%M%S")


# ─── undo ─────────────────────────────────────────────────────────────────────


def reversed_changes(entries: list[dict], places: Callable[[str], list[str]] = lambda file: [file]) -> list[Change]:
    """The changes that take back the recorded *entries*, in each of the *places* a file can be now."""
    return [Change(place, entry.get("line", 1), entry.get("section", ""), entry["key"], entry["new"], entry["old"])
            for entry in entries for place in places(entry["file"])]


def undo_paths(record: Path) -> Result:
    """Take back the run in *record*. A value that was changed again since stays as it is.

    Files that can't be changed stay in the record, for the next undo.
    """
    data = read_record(record, "changes", ("file", "key", "old", "new"))
    _config.refuse_unreadable_config()
    result = Result()
    failed_files = set()
    for path in dict.fromkeys(entry["file"] for entry in data["changes"]):
        done, failed = change_files(reversed_changes([e for e in data["changes"] if e["file"] == path]))
        result.values += done
        if failed:
            result.failed += failed
            failed_files.add(path)
    settings = [Setting(tuple(s["where"]), s["new"], s["old"]) for s in data.get("settings", [])]
    try:
        result.settings = _change_settings(settings)
        data["settings"] = []
    except OSError as exc:
        result.failed.append(f"{OUR_SETTINGS}: {_why(exc)}")
    data["changes"] = [dict(entry, dest=entry["file"]) for entry in data["changes"]]
    finish_undo(record, data, "changes", {e["file"] for e in data["changes"]} - failed_files, result.failed)
    return result


def list_records() -> list[Path]:
    """The records of ``fix-paths`` runs, oldest first."""
    from . import migrate

    return sorted(migrate.MIGRATIONS_DIR.glob(f"{RECORD_PREFIX}*.json"), key=numbered_path_key)


def fix_command(pairs: Pairs) -> str:
    """The command line that changes *pairs*."""
    def typed(folder: str) -> str:
        return folder[:2] if _drive_root(folder) else f'"{folder}"'     # a \" wouldn't end the quotes

    return "spindoctor fix-paths " + " ".join(f"--from {typed(old)} --to {typed(new)}" for old, new in pairs)
