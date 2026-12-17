"""AHK keymapper profiles that stop a launch, or that RocketLauncher never loads.

RocketLauncher's AHK keymapper loads one profile per launch from
``Profiles\\AHK``: the first that exists of ``<System>\\<game>.ahk``,
``<System>\\<emulator>.ahk``, ``<System>.ahk`` and ``_Default.ahk``, where the
game is its database name, the emulator its ``Emulators.ini`` section and the
system the wheel (or the system a ``Games.ini`` ``System=`` names).

Two mistakes only show when someone plays:

* **A hotkey defined twice.**  AutoHotkey refuses a whole script that defines
  the same hotkey twice under the same ``#If`` condition ("Duplicate
  hotkey").  With the Internal method the profile is appended to the game's
  launch script, so that script never starts and RocketLauncher waits for it
  with no time limit, its error box behind the frontend.  With the External
  method ``AhkLauncher.exe`` shows the error and the profile doesn't load.
* **A name that matches nothing.**  RocketLauncher looks only for those exact
  names, so a profile in a folder named after no wheel (a renamed wheel), or
  named after no game or emulator on its wheel (a renamed or removed game, a
  typo), never loads, and nothing says so.

``duplicate_hotkeys`` reads one profile; ``unloaded_profiles`` sorts a whole
``Profiles\\AHK`` folder by what each name matches.
"""
from __future__ import annotations

import difflib
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional

from ._ahk import iter_ahk_code_lines
from .database import find_database
from .keymapper_hotkeys import _NOT_FOR_GAMES, _is_remap
from .ledblinky_profiles import _ini_value
from .rl_rom_paths import _wheel_games
from .rocketlauncher import _read_rl_ini

# ``#If``, ``#IfWinActive``, ``#IfWinNotExist``...: the condition the hotkeys
# below it are variants of.  ``#IfTimeout`` and the like don't match.
_CONTEXT_RE = re.compile(r"#If(Win(?:Not)?(?:Active|Exist))?(?=[ \t,]|$)[ \t]*,?[ \t]*(.*)$", re.I)
_COMBO_RE = re.compile(r"([^\s&]+)[ \t]+&[ \t]+([^\s&]+)")
_UP_RE = re.compile(r"(.*\S)[ \t]+up", re.I)
# A key name (``a``, ``F1``, ``Numpad0``, ``vk41``, ``Volume_Up``) or one symbol (``,``, ``/``).
_KEY_RE = re.compile(r"\w+|[^\w\s]")
_MODIFIERS = {"!": "alt", "^": "ctrl", "+": "shift", "#": "win"}


@dataclass(frozen=True)
class Definition:
    """One hotkey a profile defines: where, and how AutoHotkey tells it apart."""

    line: int
    text: str
    #: ``(context, identity)``: AutoHotkey refuses a second definition of the same one.
    nature: tuple


@dataclass(frozen=True)
class DuplicateHotkey:
    """A hotkey a profile defines more than once under the same ``#If`` condition."""

    hotkey: str
    lines: tuple[int, ...]


def _identity(lhs: str) -> Optional[tuple]:
    """What AutoHotkey 1.1 compares to find a duplicate, for the part before ``::``.

    As ``Hotkey::FindHotkeyByTrueNature`` does: the modifiers (``^`` and
    ``<^`` differ, ``^!`` is ``!^``), ``*``, key-up, and the key's own name,
    case ignored.  ``~`` and ``$`` don't make a hotkey another one.  Key names
    are compared as written, as AutoHotkey does: ``Enter`` and ``Return``, or
    ``vk41`` and ``a``, are two hotkeys.  None when *lhs* isn't a hotkey.
    """
    lhs = lhs.strip()
    up = _UP_RE.fullmatch(lhs)
    if up:
        lhs = up.group(1)
    combo = _COMBO_RE.fullmatch(lhs)
    if combo:
        prefix, suffix = (part.lstrip("~$").lower() for part in combo.groups())
        if not (_KEY_RE.fullmatch(prefix) and _KEY_RE.fullmatch(suffix)):
            return None
        return ("&", prefix, suffix, bool(up))
    star, mods, side, i = False, [], "", 0
    # The last character is always the key: "^+::" is Ctrl and the + key.
    while i < len(lhs) - 1 and lhs[i] in "~*$!^+#<>":
        char = lhs[i]
        if char == "*":
            star = True
        elif char in "<>":
            side = "l" if char == "<" else "r"
            i += 1
            continue
        elif char in _MODIFIERS:
            mods.append(side + _MODIFIERS[char])
        side = ""
        i += 1
    key = lhs[i:]
    if not _KEY_RE.fullmatch(key):
        return None
    return ("key", star, frozenset(mods), key.lower(), bool(up))


def hotkey_definitions(text: str) -> list[Definition]:
    """Every hotkey an AHK profile defines, in file order.

    A remap (``a::b``) is AutoHotkey's pair of wildcard hotkeys ``*a`` and
    ``*a up``, so it clashes with another remap of ``a`` or a ``*a::``, not
    with a plain ``a::``.  Hotstrings, block comments and continuation
    sections are skipped.
    """
    out: list[Definition] = []
    context: Optional[tuple[str, str]] = None
    continuation = False
    for number, code in iter_ahk_code_lines(text):
        stripped = code.strip()
        if continuation:
            continuation = not stripped.startswith(")")
            continue
        if stripped.startswith("(") and ")" not in stripped:
            continuation = True
            continue
        found = _CONTEXT_RE.fullmatch(stripped)
        if found:
            condition = found.group(2).strip()
            context = ((found.group(1) or "").lower(), condition) if condition else None
            continue
        if stripped.startswith(":") or "::" not in stripped:
            continue
        lhs, rest = stripped.split("::", 1)
        identity = _identity(lhs)
        if identity is None:
            continue
        rest = rest.strip()
        if identity[0] == "key" and not identity[4] and rest and _is_remap(rest):
            _, _, mods, key, _ = identity
            out.append(Definition(number, stripped, (context, ("key", True, mods, key, False))))
            out.append(Definition(number, stripped, (context, ("key", True, mods, key, True))))
        else:
            out.append(Definition(number, stripped, (context, identity)))
    return out


def duplicate_hotkeys(text: str) -> list[DuplicateHotkey]:
    """Hotkeys an AHK profile defines twice, each listed once with its lines."""
    by_nature: dict[tuple, list[Definition]] = {}
    for definition in hotkey_definitions(text):
        by_nature.setdefault(definition.nature, []).append(definition)
    out: list[DuplicateHotkey] = []
    seen: set[tuple[int, ...]] = set()
    for definitions in by_nature.values():
        lines = tuple(sorted({d.line for d in definitions}))
        if len(definitions) < 2 or lines in seen:
            continue   # a remap's down and up halves share their lines
        seen.add(lines)
        out.append(DuplicateHotkey(definitions[0].text.split("::", 1)[0].strip(), lines))
    return sorted(out, key=lambda d: d.lines)


# ── which names RocketLauncher looks for ─────────────────────────────────────

@dataclass
class ProfileTree:
    """The ``.ahk`` files of a ``Profiles\\AHK`` folder, by where they sit."""

    #: ``Profiles\\AHK\\<name>.ahk``.
    top: list[Path] = field(default_factory=list)
    #: Folder name as on disk -> its ``.ahk`` files.
    folders: dict[str, list[Path]] = field(default_factory=dict)
    #: Folder name as on disk -> ``.ahk`` files in its subfolders, which RocketLauncher never reads.
    deeper: dict[str, list[Path]] = field(default_factory=dict)

    def all(self) -> list[Path]:
        return self.top + [p for files in self.folders.values() for p in files]


def profile_tree(ahk_dir: Path) -> ProfileTree:
    tree = ProfileTree()
    if not ahk_dir.is_dir():
        return tree
    for entry in sorted(ahk_dir.iterdir(), key=lambda p: p.name.lower()):
        if entry.is_file() and entry.suffix.lower() == ".ahk":
            tree.top.append(entry)
        elif entry.is_dir():
            files, deeper = [], []
            for path in sorted(entry.rglob("*"), key=lambda p: str(p).lower()):
                if path.is_file() and path.suffix.lower() == ".ahk":
                    (files if path.parent == entry else deeper).append(path)
            if files:
                tree.folders[entry.name] = files
            if deeper:
                tree.deeper[entry.name] = deeper
    return tree


@dataclass
class SystemNames:
    """What a ``Profiles\\AHK\\<System>`` file can be named after, lower-cased.

    Each name maps to whether a wheel players can reach launches it.
    """

    games: dict[str, bool] = field(default_factory=dict)
    #: Emulators its games launch with.
    emulators: dict[str, bool] = field(default_factory=dict)
    #: Emulator sections that exist but no game launches with.
    other_emulators: set[str] = field(default_factory=set)
    #: Its database is there to read (else game names can't be judged).
    readable: bool = True
    #: Lower-cased game name -> as the database has it, for suggestions.
    spelled: dict[str, str] = field(default_factory=dict)


def ahk_method(settings: Path, system: str) -> str:
    """``Keymapper_AHK_Method`` for *system*, lower-cased: ``internal``, ``external`` or off.

    The wheel's ``RocketLauncher.ini`` first; missing or ``use_global`` means
    ``Global RocketLauncher.ini``'s.  Missing everywhere is off, as in
    RocketLauncher.
    """
    key = ("Keymapper", "Keymapper_AHK_Method")
    method = _ini_value(settings / system / "RocketLauncher.ini", *key)
    if method is None or method.strip().lower() == "use_global":
        method = _ini_value(settings / "Global RocketLauncher.ini", *key)
    return (method or "").strip().lower()


def _mark(names: dict[str, bool], name: str, reachable: bool) -> None:
    if name:
        names[name] = names.get(name, False) or reachable


class SystemIndex:
    """The systems RocketLauncher can be given, with their games and emulators.

    The wheels are the Main Menu's (*hidden* ones too), plus every system a
    wheel's ``Games.ini`` sends games to with ``System=``: RocketLauncher then
    reads that system's settings and its ``Profiles\\AHK\\<System>`` folder.
    """

    def __init__(self, settings: Path, databases_dir: Optional[Path], wheels: list[str], hidden: set[str]):
        self.settings = settings
        self.databases_dir = databases_dir
        self.wheels = {w.lower(): w for w in wheels}
        self.hidden = {h.lower() for h in hidden}
        self.systems = dict(self.wheels)
        #: system -> the wheels whose games borrow it with ``System=``.
        self.borrowers: dict[str, set[str]] = {}
        self._overrides: dict[str, dict[str, tuple[str, str]]] = {}
        self._games: dict[str, Optional[dict[str, str]]] = {}
        self._names: dict[str, SystemNames] = {}
        for wheel in self.wheels:
            for emulator_and_system in self.overrides(wheel).values():
                other = emulator_and_system[1]
                if other and other.lower() != wheel:
                    self.systems.setdefault(other.lower(), other)
                    self.borrowers.setdefault(other.lower(), set()).add(wheel)

    def overrides(self, key: str) -> dict[str, tuple[str, str]]:
        """``Games.ini``: lower-cased game -> ``(Emulator=, System=)``."""
        if key not in self._overrides:
            ini = _read_rl_ini(self.settings / self.systems.get(key, key) / "Games.ini")
            self._overrides[key] = {game: (keys.get("emulator", "").strip(), keys.get("system", "").strip())
                                    for game, keys in ini.items()}
        return self._overrides[key]

    def wheel_games(self, key: str) -> Optional[dict[str, str]]:
        """A wheel's games, ``{lower: as written}``; ``{}`` for a system that is no
        wheel, None when its database can't be found."""
        if key not in self._games:
            if key not in self.wheels or self.databases_dir is None:
                self._games[key] = {}
            elif find_database(self.wheels[key], self.databases_dir) is None:
                self._games[key] = None
            else:
                games, _ = _wheel_games(self.wheels[key], self.databases_dir)
                self._games[key] = {g.lower(): g for g in games}
        return self._games[key]

    def reachable(self, key: str) -> bool:
        """Whether a wheel players can reach launches games as *key*."""
        if key in self.wheels and key not in self.hidden:
            return True
        return any(w not in self.hidden for w in self.borrowers.get(key, ()))

    def names_of(self, key: str) -> SystemNames:
        if key in self._names:
            return self._names[key]
        names = self._names[key] = SystemNames()
        own = self.wheel_games(key)
        if own is None:
            names.readable = False
            return names
        system = self.systems[key]
        emulators_ini = _read_rl_ini(self.settings / system / "Emulators.ini")
        default = emulators_ini.get("roms", {}).get("default_emulator", "").strip().lower()
        seen = key in self.wheels and key not in self.hidden
        overrides = self.overrides(key) if key in self.wheels else {}
        for game, spelled in own.items():
            emulator, other = overrides.get(game, ("", ""))
            if other and other.lower() != key:
                continue   # it loads its profile from the other system's folder
            _mark(names.games, game, seen)
            names.spelled[game] = spelled
            _mark(names.emulators, emulator.lower() or default, seen)
        for wheel in sorted(self.borrowers.get(key, ())):
            games = self.wheel_games(wheel) or {}
            for game, (emulator, other) in self.overrides(wheel).items():
                if other.lower() == key and game in games:
                    _mark(names.games, game, wheel not in self.hidden)
                    names.spelled[game] = games[game]
                    _mark(names.emulators, emulator.lower() or default, wheel not in self.hidden)
        sections = set(emulators_ini) | set(_read_rl_ini(self.settings / "Global Emulators.ini"))
        names.other_emulators = sections - {"roms"} - set(names.emulators)
        return names


@dataclass(frozen=True)
class Unloaded:
    """Profiles RocketLauncher never loads, and why."""

    #: ``folder`` (no wheel has the folder's name), ``wheel`` (a top-level file
    #: no wheel has the name of), ``name`` (no game or emulator on the wheel),
    #: ``waiting`` (an emulator no game uses), ``off`` (the wheel's AHK
    #: keymapper is off) or ``deep`` (in a subfolder).
    kind: str
    #: The folder (or top-level file's) name as on disk.
    system: str
    paths: tuple[Path, ...]
    #: Whether a wheel players can reach is involved (else the finding is INFO).
    reachable: bool = True
    #: ``{file name: closest name}`` where one is close.
    closest: tuple[tuple[str, str], ...] = ()
    #: For ``folder``: ``(wheel, how many of its files are named after its games)``.
    matches: Optional[tuple[str, int]] = None


def _closest(name: str, candidates: dict[str, str]) -> str:
    """The name in *candidates* (``{lower: as written}``) closest to *name*, if one is close."""
    found = difflib.get_close_matches(name.lower(), list(candidates), n=1, cutoff=0.8)
    return candidates[found[0]] if found else ""


def unloaded_profiles(
    tree: ProfileTree,
    systems: dict[str, str],
    reachable: Callable[[str], bool],
    names_of: Callable[[str], SystemNames],
    ahk_on: Callable[[str], bool],
    wheel_games: Callable[[str], Optional[dict[str, str]]],
) -> list[Unloaded]:
    """Profiles in *tree* that no launch can load.

    *systems* maps each lower-cased system name RocketLauncher can be given
    (wheels, ``System=`` targets) to its name; *reachable* says whether
    players can reach one; *names_of* lists a system's games and emulators;
    *ahk_on* whether its AHK keymapper is on; *wheel_games* a wheel's games,
    ``{lower: name}``, for telling which wheel a stray folder's files belong to.
    """
    out: list[Unloaded] = []
    for path in tree.top:
        stem = path.stem.lower()
        if stem == "_default" or stem in _NOT_FOR_GAMES:
            continue
        if stem not in systems:
            near = _closest(stem, systems)
            out.append(Unloaded("wheel", path.stem, (path,), closest=((path.name, near),) if near else ()))
        elif not ahk_on(stem):
            out.append(Unloaded("off", systems[stem], (path,), reachable(stem)))

    for folder, files in tree.folders.items():
        key = folder.lower()
        if key not in systems:
            out.append(Unloaded("folder", folder, tuple(files), matches=_belongs_to(files, systems, wheel_games)))
            continue
        system, seen = systems[key], reachable(key)
        if not ahk_on(key):
            out.append(Unloaded("off", system, tuple(files), seen))
            continue
        names = names_of(key)
        if not names.readable:
            continue
        stray, waiting, closest = [], [], []
        for path in files:
            stem = path.stem.lower()
            if stem in names.games or stem in names.emulators:
                continue
            if stem in names.other_emulators:
                waiting.append(path)
                continue
            stray.append(path)
            near = _closest(stem, names.spelled)
            if near:
                closest.append((path.name, near))
        if stray:
            out.append(Unloaded("name", system, tuple(stray), seen, tuple(closest)))
        if waiting:
            out.append(Unloaded("waiting", system, tuple(waiting), seen))

    for folder, files in tree.deeper.items():
        out.append(Unloaded("deep", folder, tuple(files), reachable(folder.lower()) if folder.lower() in systems else True))
    return out


def _belongs_to(files: list[Path], systems: dict[str, str],
                wheel_games: Callable[[str], Optional[dict[str, str]]]) -> Optional[tuple[str, int]]:
    """The wheel most of a stray folder's files are named after games of, if any."""
    best: Optional[tuple[str, int]] = None
    stems = {p.stem.lower() for p in files}
    for key, system in systems.items():
        hits = len(stems & set(wheel_games(key) or {}))
        if hits * 2 >= len(stems) and hits and (best is None or hits > best[1]):
            best = (system, hits)
    return best
