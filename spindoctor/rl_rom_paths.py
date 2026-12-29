"""Where RocketLauncher looks for a system's ROM files.

RocketLauncher finds a game through the system's ``Rom_Path`` (``|``-separated
folders; relative ones resolve from the RocketLauncher folder) and its
``Rom_Extension`` list, as ``<folder>\\<name>.<ext>`` or
``<folder>\\<name>\\<name>.<ext>``, with the game's name exactly as the
database XML writes it.  Shared by the ``doctor`` ROM paths check
(:mod:`spindoctor.health`) and ``audit`` (:mod:`spindoctor.audit`), so both
look for a wheel's games exactly where RocketLauncher does.  The ``doctor``
Casual Games check also follows the search to the file RocketLauncher settles
on (:meth:`_RomLookup.pick`) and reads module settings the way RocketLauncher's
modules do (:meth:`_RomLookup.module_setting`).
"""
from __future__ import annotations

import hashlib
import os
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path, PureWindowsPath
from typing import Optional

from .database import find_database, load_database
from .rocketlauncher import _read_rl_ini


# RocketLauncher's default 7z_Extensions (RocketLauncher.ini [7z]).  With
# 7z_Enabled=true RL puts these in front of every emulator's Rom_Extension,
# PCLauncher's too -- which is why its "Cannot find Rom" error can quote
# "zip|rar|7z|lha|lzh|gzip|tar|" for an emulator that sets no extension.
_RL_7Z_DEFAULT_EXTENSIONS = "zip|rar|7z|lha|lzh|gzip|tar"

# Skipchecks values (Settings/<System>/RocketLauncher.ini) under which
# RocketLauncher never looks for the ROM file, so a missing one isn't an error.
_RL_SKIP_ROM_CHECKS = ("rom only", "rom and emu")


def _split_rom_extensions(value: str) -> list[str]:
    """``"zip|7z | .chd"`` → ``["zip", "7z", "chd"]`` (lower-cased, de-duplicated)."""
    exts: list[str] = []
    for part in value.split("|"):
        ext = part.strip().lstrip(".").lower()
        if ext and ext not in exts:
            exts.append(ext)
    return exts


def _resolve_rom_path(element: str, rl_dir: Path) -> Optional[Path]:
    """Resolve one ``Rom_Path`` element to a local folder.

    Relative elements are resolved against the RocketLauncher root, as RL does.
    Returns None when the element can't be checked on this OS (an absolute
    Windows drive path while running on POSIX), mirroring ``health._resolve_emu_path``.
    """
    if Path(element).is_absolute():
        return Path(os.path.normpath(element))
    pw = PureWindowsPath(element)
    if pw.drive:
        return Path(element) if os.name == "nt" else None
    if not pw.parts:
        return None
    return Path(os.path.normpath(rl_dir / Path(*pw.parts)))


@dataclass
class _RomSource:
    """Where RocketLauncher looks for one group of games: the Rom_Path folders
    from one system's settings, and the extensions RL tries with one emulator.

    An empty *exts* means RL doesn't look for these games' files: *stops* then
    says why RL gives up before looking (no ``Rom_Extension``, no emulator
    section), or is blank for PCLauncher, which needs no extension."""
    system: str
    ini: Path
    folders: list[tuple[str, Optional[Path]]]  # (Rom_Path element, resolved folder)
    exts: list[str]
    emulator: str = ""
    ext_where: str = ""  # where the extensions come from, e.g. "[MAME] in <file>"
    stops: str = ""
    stop_fix: str = ""
    # The [<emulator>] section RL reads Emu_Path and Module from ("" = none found)
    emu_where: str = ""
    emu_path: str = ""
    module: str = ""

    def missing_folders(self) -> list[str]:
        """Rom_Path elements whose folder doesn't exist, for display."""
        out = []
        for element, folder in self.folders:
            if folder is not None and not folder.is_dir():
                out.append(element if element == str(folder) else f"{element} ({folder})")
        return out

    def checkable(self) -> bool:
        """False when a Rom_Path element can't be checked on this OS."""
        return all(folder is not None for _el, folder in self.folders)


@dataclass
class _RomPick:
    """The file RocketLauncher's ROM search settles on for one game: the
    ``Rom_Path`` *folder* it was found in, and RL's ``romPath`` (the file's
    folder), ``romName`` and extension.  *by_ext* means it was only matched by
    its extension (``Rom_Match_Extension``), so ``romName`` is that file's name,
    not the game's."""
    folder: Path
    rom_dir: Path
    rom_name: str
    ext: str
    by_ext: bool


# How deep the Rom_Match_Extension search follows subfolders (a guard against
# folder loops through junctions; RocketLauncher itself has no limit).
_MATCH_EXT_MAX_DEPTH = 32


class _RomLookup:
    """Settings and folder listings shared by every wheel in one run.

    Wheels share settings (``Games.ini`` ``System=`` overrides) and ROM folders
    (several MAME wheels point at one 36,000-file folder), so each settings
    file is parsed once and each folder is listed once with ``os.scandir``;
    games are then looked up case-insensitively in memory.
    """

    def __init__(self, rl_dir: Path):
        self.rl_dir = rl_dir
        self.settings_dir = rl_dir / "Settings"
        self.global_emus_ini = self.settings_dir / "Global Emulators.ini"
        self.global_emus = _read_rl_ini(self.global_emus_ini)
        self._systems: dict[str, Optional[tuple[Path, str, dict[str, dict[str, str]]]]] = {}
        self._sources: dict[tuple[str, str], Optional[_RomSource]] = {}
        self._listings: dict[str, Optional[tuple[dict[str, str], dict[str, str]]]] = {}
        self._launch: dict[str, tuple[str, bool]] = {}
        self._rl_inis: dict[str, dict[str, dict[str, str]]] = {}
        self._mame_names: Optional[dict[str, str]] = None
        self._by_ext: dict[str, dict[str, Path]] = {}
        self._modules_dir: Optional[Path] = None

    def system(self, system: str) -> Optional[tuple[Path, str, dict[str, dict[str, str]]]]:
        """``(settings file, Rom_Path section, parsed file)`` for *system*: folder
        layout ``Settings/<System>/Emulators.ini`` ``[ROMS]`` first, then flat
        ``Settings/<System>.ini`` ``[Settings]``; None when neither exists."""
        key = system.lower()
        if key not in self._systems:
            found = None
            for ini, section in (
                (self.settings_dir / system / "Emulators.ini", "roms"),
                (self.settings_dir / f"{system}.ini", "settings"),
            ):
                data = _read_rl_ini(ini)
                if section in data:
                    found = (ini, section, data)
                    break
            self._systems[key] = found
        return self._systems[key]

    def source(self, system: str, emulator: str = "") -> Optional[_RomSource]:
        """Rom_Path folders and the extensions RL tries for *system*'s games
        launched with *emulator* (blank → the system's Default_Emulator)."""
        key = (system.lower(), emulator.lower())
        if key in self._sources:
            return self._sources[key]
        found = self.system(system)
        src = None
        if found is not None:
            ini, section, data = found
            sec = data[section]
            emu = (emulator or sec.get("default_emulator", "")).strip()
            low = emu.lower()
            folders = [
                (el.strip(), _resolve_rom_path(el.strip(), self.rl_dir))
                for el in sec.get("rom_path", "").split("|") if el.strip()
            ]
            # RocketLauncher 1.x reads every emulator key from the first file
            # with an [<emulator>] section -- this system's Emulators.ini, else
            # Global Emulators.ini -- and never Rom_Extension from [ROMS].  The
            # flat (HyperLaunch-era) layout keeps it in [Settings] instead.
            emu_sec: Optional[dict[str, str]] = None
            where = ""
            if low and low in data:
                emu_sec, where = data[low], f"[{emu}] in {ini}"
            elif low and low in self.global_emus:
                emu_sec, where = self.global_emus[low], f"[{emu}] in {self.global_emus_ini}"
            raw = emu_sec.get("rom_extension", "") if emu_sec is not None else ""
            if section == "settings" and sec.get("rom_extension"):
                raw, where = sec["rom_extension"], f"[Settings] in {ini}"
            exts = _split_rom_extensions(raw)
            src = _RomSource(system, ini, folders, exts, emu, where)
            if emu_sec is not None:
                src.emu_where = where
                src.emu_path = emu_sec.get("emu_path", "").strip().strip('"')
                src.module = emu_sec.get("module", "").strip().strip('"')
            if not sec.get("default_emulator", "").strip():
                # RL demands a Default_Emulator before it reads a game's
                # Games.ini Emulator=, so a blank one stops every game.
                src.stops = "no Default_Emulator is set"
                src.stop_fix = f"Set Default_Emulator in {ini}"
            elif emu_sec is None and not raw:
                src.stops = (f"there is no [{emu}] section in {ini} or {self.global_emus_ini} "
                             f'("Could not locate a section called [{emu}]")')
                src.stop_fix = (f"Add an [{emu}] section, with Emu_Path and Rom_Extension, "
                                f"to {self.global_emus_ini}")
            elif not exts and low != "pclauncher":
                # PCLauncher needs no extension: with none, RL just doesn't look.
                src.stops = f'{where} has no Rom_Extension ("Could not find a Rom_Extension for {emu}")'
                src.stop_fix = f"Add Rom_Extension=<extensions> to {where}"
                if section == "roms" and sec.get("rom_extension"):
                    src.stop_fix += f" (RocketLauncher doesn't read the Rom_Extension under [ROMS] in {ini})"
            if not src.stops and self.rl_setting(system, "7z", "7z_enabled", "false").lower() == "true":
                # RL adds each 7z_Extensions entry its list doesn't already
                # contain (a substring test on the "|"-joined list), in front.
                joined = "|".join(exts)
                seven = _split_rom_extensions(
                    self.rl_setting(system, "7z", "7z_extensions", _RL_7Z_DEFAULT_EXTENSIONS))
                added = [e for e in seven if e not in joined]
                # RL adds them as "<ext>|", so a list that was empty ends in an
                # empty entry: RL then also tries "<name>.", and Windows drops
                # the dot, matching a file or folder named exactly like the game.
                src.exts = added + (exts if exts or not added else [""])
        self._sources[key] = src
        return src

    def rl_setting(self, system: str, section: str, key: str, default: str,
                   file: str = "RocketLauncher") -> str:
        """A RocketLauncher.ini setting as RL's ``RIniLoadVar`` reads it: the
        system's own ``Settings/<System>/RocketLauncher.ini`` value unless it is
        missing or ``use_global``, then ``Global RocketLauncher.ini``, then
        *default*.  *file* ``"Pause"`` reads ``Pause.ini`` and ``Global
        Pause.ini`` the same way.  *section* and *key* are lower-case."""
        value = self._rl_ini(self.settings_dir / system / f"{file}.ini").get(section, {}).get(key)
        if value is None or value.lower() == "use_global":
            value = self._rl_ini(self.settings_dir / f"Global {file}.ini").get(section, {}).get(key)
        return default if value is None else value

    def _rl_ini(self, path: Path) -> dict[str, dict[str, str]]:
        """``_read_rl_ini``, parsed once per run."""
        key = os.path.normcase(str(path))
        if key not in self._rl_inis:
            self._rl_inis[key] = _read_rl_ini(path)
        return self._rl_inis[key]

    def listing(self, folder: Path) -> Optional[tuple[dict[str, str], dict[str, str]]]:
        """``({lower-cased file name: real name}, {lower-cased subfolder: real
        name})`` of *folder*, listed once per run; None when it can't be listed."""
        key = os.path.normcase(str(folder))
        if key not in self._listings:
            files: dict[str, str] = {}
            subdirs: dict[str, str] = {}
            try:
                with os.scandir(folder) as it:
                    for entry in it:
                        try:
                            if entry.is_dir():
                                subdirs[entry.name.lower()] = entry.name
                            else:
                                files[entry.name.lower()] = entry.name
                        except OSError:
                            continue
                self._listings[key] = (files, subdirs)
            except OSError:
                self._listings[key] = None
        return self._listings[key]

    def find_in(
        self, folder: Path, name: str, wanted: list[str], match_exts: Optional[list[str]] = None,
    ) -> Optional[Path]:
        """RL's own lookup in one folder: the file it would launch for *name*,
        ``<folder>\\<name>.<ext>`` or ``<folder>\\<name>\\<name>.<ext>``, or None.
        *name* is lower-cased and *wanted* holds the lower-cased
        ``<name>.<ext>`` file names in ``Rom_Extension`` order (just ``<name>``
        for the empty extension, which a ``<name>`` folder also satisfies).
        With *match_exts* (RL's ``Rom_Match_Extension=true``) any file with one
        of those extensions anywhere under ``<folder>\\<name>\\`` also counts."""
        lst = self.listing(folder)
        if lst is None:
            return None
        hit = next((lst[0][w] for w in wanted if w in lst[0]), None)
        if hit is not None:
            return folder / hit
        sub = lst[1].get(name)
        if sub is None:
            return None
        if name in wanted:
            return folder / sub
        inner = self.listing(folder / sub)
        hit = next((inner[0][w] for w in wanted if w in inner[0]), None) if inner else None
        if hit is not None:
            return folder / sub / hit
        if match_exts:
            suffixes = tuple(f".{ext}" for ext in match_exts)
            for root, _dirs, files in os.walk(folder / sub):
                hit = next((f for f in files if f.lower().endswith(suffixes)), None)
                if hit is not None:
                    return Path(root) / hit
        return None

    def found_in(
        self, folder: Path, name: str, wanted: list[str], match_exts: Optional[list[str]] = None,
    ) -> bool:
        """Whether :meth:`find_in` finds *name* in *folder*."""
        return self.find_in(folder, name, wanted, match_exts) is not None

    def find(self, src: _RomSource, names: list[str]) -> Optional[Path]:
        """The file RL launches for a game under any of *names* through *src*, or
        None, honoring the ``Rom_Match_Extension`` of the system the settings
        belong to."""
        folders = [f for _el, f in src.folders if f is not None]
        match_exts = src.exts if self.launch_settings(src.system)[1] else None
        for name in names:
            low = name.lower()
            wanted = [f"{low}.{ext}" if ext else low for ext in src.exts]
            for f in folders:
                hit = self.find_in(f, low, wanted, match_exts)
                if hit is not None:
                    return hit
        return None

    def found(self, src: _RomSource, names: list[str]) -> bool:
        """Whether RL finds a game under any of *names* through *src* (:meth:`find`)."""
        return self.find(src, names) is not None

    def exists(self, path: Path) -> bool:
        """Whether *path* is there, file or folder (as AutoHotkey's ``FileExist``
        sees it), looked up case-insensitively in its folder's cached listing."""
        lst = self.listing(path.parent)
        low = path.name.lower()
        return lst is not None and (low in lst[0] or low in lst[1])

    def pick(self, src: _RomSource, name: str) -> Optional[_RomPick]:
        """The file RocketLauncher's ``CheckPaths`` settles on for the game
        *name* (the database name exactly as written) through *src*, or None.

        RL's own order: each ``Rom_Path`` folder, and in it each extension in
        turn, as ``<folder>\\<name>.<ext>``, then ``<folder>\\<name>\\<name>.<ext>``,
        then, with ``Rom_Match_Extension=true``, the first ``*.<ext>`` file
        anywhere under ``<folder>\\<name>\\`` (that folder's files before its
        subfolders'), whose name RL then takes as ``romName``."""
        match = self.launch_settings(src.system)[1]
        low = name.lower()
        for _el, folder in src.folders:
            lst = self.listing(folder) if folder is not None else None
            if lst is None:
                continue
            sub = lst[1].get(low)
            inner = self.listing(folder / sub) if sub is not None else None
            for ext in src.exts:
                want = f"{low}.{ext}" if ext else low
                if want in lst[0] or want in lst[1]:
                    return _RomPick(folder, folder, name, ext, False)
                if inner is not None and (want in inner[0] or want in inner[1]):
                    return _RomPick(folder, folder / sub, name, ext, False)
                hit = self._first_by_ext(folder / sub, ext) if match and sub is not None else None
                if hit is not None:
                    stem = hit.name[:-len(ext) - 1] if ext else hit.name
                    return _RomPick(folder, hit.parent, stem, ext, True)
        return None

    def _first_by_ext(self, folder: Path, ext: str) -> Optional[Path]:
        """The first file AutoHotkey's ``Loop, <folder>\\*.<ext>,,1`` returns:
        *folder* is walked once per run and the first file of each extension
        kept, in the order NTFS lists them (by name, ignoring case), files
        before subfolders."""
        key = os.path.normcase(str(folder))
        if key not in self._by_ext:
            first: dict[str, Path] = {}

            def walk(here: Path, depth: int) -> None:
                try:
                    with os.scandir(here) as it:
                        entries = sorted(it, key=lambda e: e.name.upper())
                except OSError:
                    return
                subdirs = []
                for entry in entries:
                    try:
                        is_dir = entry.is_dir()
                    except OSError:
                        continue
                    if is_dir:
                        subdirs.append(entry.name)
                    else:
                        dot = entry.name.rfind(".")
                        first.setdefault(entry.name[dot + 1:].lower() if dot >= 0 else "",
                                         here / entry.name)
                if depth < _MATCH_EXT_MAX_DEPTH:
                    for sub in subdirs:
                        walk(here / sub, depth + 1)

            walk(folder, 0)
            self._by_ext[key] = first
        return self._by_ext[key].get(ext.lower())

    def launch_settings(self, system: str) -> tuple[str, bool]:
        """``(Skipchecks, Rom_Match_Extension)`` from ``Settings/<System>/RocketLauncher.ini``
        ``[Settings]``.  RL reads Skipchecks from the system file only;
        Rom_Match_Extension falls back to ``Global RocketLauncher.ini``."""
        key = system.lower()
        if key not in self._launch:
            sec = self._rl_ini(self.settings_dir / system / "RocketLauncher.ini").get("settings", {})
            match = self.rl_setting(system, "settings", "rom_match_extension", "false")
            self._launch[key] = (sec.get("skipchecks", ""), match.lower() == "true")
        return self._launch[key]

    def skips_rom_check(self, system: str) -> bool:
        """``Skipchecks=Rom Only`` / ``Rom and Emu``: RL never looks for the ROM."""
        return self.launch_settings(system)[0].lower() in _RL_SKIP_ROM_CHECKS

    def game_overrides(self, system: str) -> dict[str, tuple[str, str]]:
        """``Games.ini``: lower-cased game → (Emulator=, System=) overrides."""
        ini = _read_rl_ini(self.settings_dir / system / "Games.ini")
        return {
            game: (keys.get("emulator", ""), keys.get("system", ""))
            for game, keys in ini.items()
        }

    def game_source(
        self, system: str, name: str, overrides: Optional[dict[str, tuple[str, str]]] = None,
    ) -> tuple[Optional[_RomSource], str]:
        """``(source, borrowed system)`` RL uses for one of *system*'s games.

        A ``Games.ini`` ``Emulator=`` picks another emulator's extensions; a
        ``System=`` naming another system makes RL read that system's settings
        instead, and the second item is then that system's name (else "").
        The source is None when the settings it needs don't exist.
        *overrides* is :meth:`game_overrides`, read once per wheel."""
        if overrides is None:
            overrides = self.game_overrides(system)
        emu, other = overrides.get(name.lower(), ("", ""))
        if other and other.lower() != system.lower():
            return self.source(other, emu), other
        return self.source(system, emu) or self.source(system), ""

    def modules_dir(self) -> Path:
        """RL's Modules folder: ``Modules_Path`` in ``Settings/RocketLauncher.ini``
        (relative to the RocketLauncher folder), else ``Modules``. Worked out
        once per run, like the file it comes from: every game asks."""
        if self._modules_dir is None:
            raw = self._rl_ini(self.settings_dir / "RocketLauncher.ini").get("settings", {}).get("modules_path", "")
            folder = _resolve_rom_path(raw.strip().strip('"'), self.rl_dir) if raw.strip() else None
            self._modules_dir = folder if folder is not None else self.rl_dir / "Modules"
        return self._modules_dir

    def emulator_problems(self, src: _RomSource, game: str) -> list[tuple[str, str]]:
        """``(problem, fix)`` pairs for what RL needs besides the ROM to launch
        *game* through *src*: the emulator program (``Emu_Path``) and its
        module.  Empty when they are there, or when *src* has no emulator
        section (``source`` already reports that as a stop).

        RL skips the program check with ``Skipchecks=Rom and Emu``, and
        PCLauncher needs no ``Emu_Path``.  The module is :meth:`module_file`'s."""
        if not src.emu_where:
            return []
        out: list[tuple[str, str]] = []
        skip = self.launch_settings(src.system)[0].lower()
        pc = src.emulator.lower() == "pclauncher"
        if skip != "rom and emu":
            if src.emu_path:
                program = _resolve_rom_path(src.emu_path, self.rl_dir)
                if program is not None and src.system.lower() != "pclauncher" and not program.is_file():
                    out.append((f"emulator not found: {program}", f"Fix Emu_Path in {src.emu_where}"))
            elif not pc:
                out.append((f"no Emu_Path for {src.emulator}", f"Set Emu_Path in {src.emu_where}"))
        path = self.module_file(src, game)
        if path is not None and not path.is_file():
            out.append((f"RocketLauncher module not found: {path}",
                        f"Install the {src.emulator} module, or fix Module= in {src.emu_where}"))
        return out

    def module_file(self, src: _RomSource, game: Optional[str] = None) -> Optional[Path]:
        """The module RL runs for *game* (its database name) through *src*: a
        game module in ``Modules\\Game Modules\\<game>\\<game>.ahk`` when there
        is one, else ``Module=`` (a ``.\\x`` or ``C:\\x`` path is used as is,
        anything else is relative to ``Modules\\<emulator>``), else
        ``<emulator>.ahk``.  Without *game*, the emulator's module.  None when
        it can't be resolved on this OS."""
        modules = self.modules_dir()
        if game:
            games = self.listing(modules / "Game Modules")
            sub = games[1].get(game.lower()) if games is not None else None
            inner = self.listing(modules / "Game Modules" / sub) if sub is not None else None
            if inner is not None and f"{game.lower()}.ahk" in inner[0]:
                return modules / "Game Modules" / sub / inner[0][f"{game.lower()}.ahk"]
        module = src.module or f"{src.emulator}.ahk"
        if module[1:2] in ("\\", ":"):
            return _resolve_rom_path(module, self.rl_dir)
        return Path(os.path.normpath(modules / src.emulator / Path(*PureWindowsPath(module).parts)))

    def module_setting(
        self, module: Path, system: str, game: str, sections: list[str], key: str,
    ) -> tuple[str, Optional[Path]]:
        """A module setting as ``moduleIni.Read(sections, key)`` returns it in a
        RocketLauncher 1.x module: ``(value, file it came from)``, or ``("", None)``.

        RL's ``RIniFile`` looks through ``<module folder>\\<System>\\<game>.ini``
        (named after the database name), then ``<module folder>\\<System>.ini``,
        then ``<module folder>\\<module name>.ini``, and in each file through
        *sections* in turn, returning the first value that isn't blank."""
        folder = module.parent
        per_game = self.listing(folder / system)
        name = f"{game.lower()}.ini"
        inis = [folder / system / per_game[0][name]] if per_game is not None and name in per_game[0] else []
        inis += [folder / f"{system}.ini", folder / f"{module.stem}.ini"]
        for ini in inis:
            data = self._rl_ini(ini)
            for section in sections:
                value = data.get(section.lower(), {}).get(key.lower(), "")
                if value:
                    return value, ini
        return "", None

    def mame_rom_names(self) -> dict[str, str]:
        """Lower-cased alternate name → ``MameRomName`` from the RL MAME module INI."""
        if self._mame_names is None:
            ini = _read_rl_ini(self.rl_dir / "Modules" / "MAME" / "MAME.ini")
            self._mame_names = {
                sec: keys["mameromname"] for sec, keys in ini.items()
                if keys.get("mameromname")
            }
        return self._mame_names


_WHEEL_GAMES: dict[tuple, tuple[list[str], dict[str, str]]] = {}


def _wheel_games(system: str, databases_dir: Path) -> tuple[list[str], dict[str, str]]:
    """The wheel's database names, plus ``{name: raw name}`` for names whose XML
    ``name`` attribute has leading or trailing spaces (:func:`_raw_game_names`).

    Parsed once per database file and content: about ten health checks ask
    for every wheel. Keyed on the bytes, not the date, which FAT and exFAT
    drives keep to 2 seconds. Each caller gets its own copy."""
    key = None
    xml_path = find_database(system, databases_dir)
    if xml_path is not None:
        try:
            with open(xml_path, "rb") as fh:
                key = (os.path.normcase(str(xml_path)), hashlib.blake2b(fh.read(), digest_size=16).digest())
        except OSError:
            pass
    found = _WHEEL_GAMES.get(key) if key is not None else None
    if found is None:
        try:
            games = list(load_database(system, databases_dir).games().keys())
        except Exception:  # noqa: BLE001 — DB integrity is check_databases' job
            return [], {}
        found = (games, (_raw_game_names(system, databases_dir) if games else {}))
        if key is not None:
            _WHEEL_GAMES[key] = found
    return list(found[0]), dict(found[1])


def _raw_game_names(system: str, databases_dir: Path) -> dict[str, str]:
    """``{name: raw name}`` for database names whose XML ``name`` attribute has
    leading or trailing spaces.  ``load_database`` strips names, but RL gets the
    attribute exactly as written, so a game named ``"Some Hack V2 "`` launches
    ``Some Hack V2 .nes``."""
    raw: dict[str, str] = {}
    xml_path = find_database(system, databases_dir)
    if xml_path is None:
        return raw
    try:
        with open(xml_path, "rb") as fh:
            root = ET.parse(fh).getroot()
    except Exception:  # noqa: BLE001 — names stay stripped, as loaded
        return raw
    for g in root.findall("game"):
        name = g.get("name") or ""
        if name.strip() and name != name.strip():
            raw[name.strip()] = name
    return raw
