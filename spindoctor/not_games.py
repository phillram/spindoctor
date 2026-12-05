"""Wheel entries that aren't games, which ``spindoctor test`` and
``generate-media record`` never launch.

A maintenance wheel such as Toolkit lists entries that act on the cabinet
itself: SpinDoctor's own ``install-tools`` helpers (Shut Down Cabinet,
Restart Cabinet, Refresh All, …) and hand-made ones that shut Windows down,
restart it or leave the frontend.  RocketLauncher starts them like games,
usually through PCLauncher, so launching one to test or record it does what
it says: recording such a wheel would restart or switch off the PC.

:class:`NotGames` says why an entry is one of those:

- its PCLauncher program is one of the helpers' ``.bat`` files, or reads as
  a power action: ``shutdown.exe``, ``Restart PC.bat``, or any program given
  ``shutdown`` or ``restart`` as its ``Parameters``;
- its PCLauncher program is never the game itself, by the start of its file
  name (:data:`spindoctor.rocketlauncher.NOT_GAME_PROGRAMS`): an uninstaller
  (Inno Setup's ``unins000.exe``, whose "remove completely?" box has Yes as its
  default button, so a key the recorder plays could uninstall the game), an
  installer, a runtime installer or a crash handler.  The reason names the
  ``pc-fix-exe`` command that points the entry at the game;
- its name or title is a helper's name, however it is written
  (``shutdown_cabinet``, ``ShutDownCabinet`` and "Shut Down Cabinet" are all
  Shut Down Cabinet);
- its name or title reads as a power action on the cabinet ("Exit To
  Windows", "Restart PC", "System Shutdown"), or, for a PCLauncher entry, is
  a power word alone ("Shutdown", "Reboot", "Exit").

Only RocketLauncher's INIs are read.
"""
from __future__ import annotations

import re
from pathlib import Path, PureWindowsPath
from typing import Optional

from .rl_rom_paths import _RomLookup
from .rocketlauncher import NOT_GAME_PROGRAMS
from .toolkit_helpers import ALL_NAMES

NOT_A_GAME = "not a game"

_PCLAUNCHER_MODULE = "pclauncher.ahk"

# What a power action does, with or without the space ("shutdown", "power off") ...
_VERBS = (r"shut ?down|power ?(?:off|down)|turn off|switch off|restart|reboot|exit|quit|close|"
          r"log ?(?:off|out)|sign ?out|hibernate")
# ... and what to: "Restart PC", "Exit To Windows", "Cabinet Shutdown".
_TARGETS = (r"cabinet|arcade|pc|computer|windows|system|machine|hyper ?spin|front ?end|desktop|"
            r"explorer|rocket ?launcher")
_POWER = re.compile(rf"(?:{_VERBS})(?: (?:the|to|my))? (?:{_TARGETS})|(?:{_TARGETS}) (?:{_VERBS})")
_BARE = re.compile(rf"(?:{_VERBS})")
# A power word on its own in a program's parameters (``restart``, ``/shutdown``),
# not part of another word (``-norestart``).
_POWER_WORD = re.compile(r"(?<![a-z0-9])(?:shut ?down|power ?off|restart|reboot|log ?off|hibernate)(?![a-z0-9])")
_SCRIPTS = (".bat", ".cmd")
# Prefixes of NOT_GAME_PROGRAMS that also start ordinary words, as a game's
# program can ("Installation01.exe", "Redistricting.exe"), so they count only
# as a whole word: followed by nothing, a digit or sign, a capital
# ("SetupReg.exe", "InstallEOSServices.bat") or "er" ("Installer.exe").
# The others start no word a game's name would.
_WHOLE_WORD = ("setup", "install", "redist")


def _words(text: str) -> str:
    """*text* as lower-case words: camel case, ``_``, ``-`` and ``.`` split
    it, and bracketed tags such as ``(USA)`` are dropped."""
    text = re.sub(r"[(\[][^)\]]*[)\]]", " ", text or "")
    text = re.sub(r"(?<=[a-z])(?=[A-Z])", " ", text)
    return " ".join(re.sub(r"[^A-Za-z0-9]+", " ", text).lower().split())


def _compact(text: str) -> str:
    return _words(text).replace(" ", "")


#: Every name install-tools has written, compacted, to the name itself.
_HELPER_NAMES: dict = {_compact(name): name for name in ALL_NAMES}


def not_a_game(why: str) -> str:
    """The reason a plan gives an entry that isn't a game."""
    return f"{NOT_A_GAME}: {why}"


def title_reason(name: str, title: str = "", *, pclauncher: bool = False) -> str:
    """Why the entry *name* (its database name) with the title *title* (its
    description) isn't a game, judged by those alone; "" when it may be one.
    A power word alone counts only for a *pclauncher* entry: "Exit" and
    "ReBoot" are also real games' names."""
    for text in (title, name):
        words = _words(text)
        if not words:
            continue
        helper = _HELPER_NAMES.get(words.replace(" ", ""))
        if helper:
            return f'named like SpinDoctor\'s "{helper}" helper'
        if _POWER.fullmatch(words) or (pclauncher and _BARE.fullmatch(words)):
            return "a power action (shut down, restart or exit)"
    return ""


def _word_ends(stem: str, at: int) -> bool:
    """Whether the word *stem* starts with ends at *at*, or at an "er" there."""
    if stem[at:at + 2].lower() == "er":
        at += 2
    after = stem[at:at + 1]
    return not after.isalpha() or (after.isupper() and not stem[:at].isupper())


def program_kind(application: str) -> str:
    """What the PCLauncher program *application* is when it is never the game
    itself, judged by the start of its file name ("an uninstaller" for Inno
    Setup's ``unins000.exe``); "" when it may be the game."""
    app = (application or "").strip().strip('"').strip()
    if not app or "://" in app:
        return ""
    stem = PureWindowsPath(PureWindowsPath(app).name).stem
    low = stem.lower()
    for prefix, kind in NOT_GAME_PROGRAMS.items():
        if low.startswith(prefix) and (prefix not in _WHOLE_WORD or _word_ends(stem, len(prefix))):
            return kind
    return ""


def fix_exe_command(system: str, game: str) -> str:
    """The command that shows (and, with ``--apply``, sets) the program a
    PCLauncher entry should start."""
    return f'spindoctor pc-fix-exe "{system}" "{game}"'


def program_reason(application: str, parameters: str = "", *, system: str = "", game: str = "") -> str:
    """Why a PCLauncher entry that runs *application* with *parameters*
    isn't a game; "" when it may be one.  For a program that is never the
    game (:func:`program_kind`), *system* (whose settings PCLauncher reads)
    and *game* (the entry's database name) add the command that fixes it."""
    app = (application or "").strip().strip('"').strip()
    if not app:
        return ""
    file = PureWindowsPath(app).name
    stem, suffix = PureWindowsPath(file).stem, PureWindowsPath(file).suffix.lower()
    if suffix in _SCRIPTS:
        helper = _HELPER_NAMES.get(_compact(stem))
        if helper:
            return f'it runs SpinDoctor\'s "{helper}" helper ({file})'
    kind = program_kind(app)
    if kind:
        fix = (f"; point it at the game's own program with {fix_exe_command(system, game)}"
               if system and game else "")
        return f"it runs {kind} ({file}) instead of the game{fix}"
    words = _words(stem)
    if _POWER.fullmatch(words) or _BARE.fullmatch(words) or _POWER_WORD.search(_words(parameters)):
        shown = f"{file} {(parameters or '').strip()}".strip()
        return f"it runs a power action ({shown})"
    return ""


class NotGames:
    """Tells which wheel entries aren't games.  *look* is the caller's
    RocketLauncher lookup, so each settings file is read once."""

    def __init__(self, look: _RomLookup):
        self.look = look
        self._overrides: dict = {}

    def _pclauncher(self, system: str, name: str) -> Optional[tuple]:
        """``(module, settings system)`` when RocketLauncher starts *system*'s
        entry *name* through PCLauncher, else None."""
        key = system.lower()
        if key not in self._overrides:
            self._overrides[key] = self.look.game_overrides(system)
        src, _other = self.look.game_source(system, name, self._overrides[key])
        if src is None or src.stops:
            return None
        module: Optional[Path] = self.look.module_file(src, name)
        if module is None or module.name.lower() != _PCLAUNCHER_MODULE:
            return None
        return module, src.system

    def why(self, system: str, name: str, title: str = "") -> str:
        """Why *system*'s entry *name* (its database name; *title* its
        description) isn't a game; "" when it may be one."""
        pc = self._pclauncher(system, name)
        if pc is not None:
            # PCLauncher reads each key with moduleIni.Read(dbName, key): the
            # game's own <System>\<game>.ini, then <System>.ini, then PCLauncher.ini.
            module, settings = pc
            app, _ini = self.look.module_setting(module, settings, name, [name], "Application")
            params, _ini = self.look.module_setting(module, settings, name, [name], "Parameters")
            why = program_reason(app, params, system=settings, game=name)
            if why:
                return why
        return title_reason(name, title, pclauncher=pc is not None)
