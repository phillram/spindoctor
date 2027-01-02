"""RocketLauncher system INI and HyperSpin Main Menu XML generation."""
from __future__ import annotations

import configparser
import os
import re
import shutil
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path, PureWindowsPath
from typing import Callable, Collection, Optional

from .config import Config, get_rom_extensions, get_system_overrides
from .mainmenu import _main_menu_path, add_system, load_main_menu, save_main_menu
from . import video_box
from ._bundled import copy_media, find_media, read_media
from ._utils import atomic_write_bytes
from ._text import (
    read_editable_text,
    read_windows_text as _read_windows_text,
    read_windows_text_with_encoding as _read_windows_text_with_encoding,
    write_windows_text,
)
from .toolkit_helpers import replaced_by as _toolkit_replaced_by


# System names that generate-config must never overwrite.
# These are either SpinDoctor-managed synthetic PCLauncher wheels whose
# settings are written by fav/recent/stats rebuild, or HyperSpin's own
# internal pseudo-system that is not a real emulated platform.
# Allowing generate-config to process them writes incorrect RetroArch
# settings (guess_emulator falls back to RetroArch for unknown names)
# which breaks the wheels on the next RL launch.
SKIP_GENERATE_CONFIG: frozenset[str] = frozenset({
    "Favorites",
    "Recently Played",
    "Most Played",
    "Recompiled",
    "Main Menu",
})


EMULATOR_MAP: dict[str, str] = {
    # ── Arcade / MAME ──────────────────────────────────────────────────────────
    "mame": "MAME",
    "arcade": "MAME",
    "cps1": "MAME",
    "cps2": "MAME",
    "cps3": "MAME",
    "neogeo": "MAME",
    "neo geo": "MAME",
    "naomi": "MAME",
    "atomiswave": "MAME",
    "triforce": "MAME",
    "zinc": "ZiNc",
    # ── Nintendo ───────────────────────────────────────────────────────────────
    "nes": "RetroArch",
    "nintendo entertainment system": "RetroArch",
    "famicom": "RetroArch",
    "snes": "RetroArch",
    "super nintendo": "RetroArch",
    "super famicom": "RetroArch",
    "n64": "Project64",
    "nintendo 64": "Project64",
    "gba": "RetroArch",
    "game boy advance": "RetroArch",
    "gameboy": "RetroArch",
    "game boy": "RetroArch",
    "game boy color": "RetroArch",
    "gbc": "RetroArch",
    "gamecube": "Dolphin",
    "nintendo gamecube": "Dolphin",
    "wii": "Dolphin",
    "nintendo wii": "Dolphin",
    "wiiware": "Dolphin",
    "nintendo wiiware": "Dolphin",
    "nintendo ds": "RetroArch",
    "nds": "RetroArch",
    "nintendo 3ds": "RetroArch",
    "3ds": "RetroArch",
    # ── Sega ───────────────────────────────────────────────────────────────────
    "genesis": "RetroArch",
    "mega drive": "RetroArch",
    "sega genesis": "RetroArch",
    "master system": "RetroArch",
    "sega master system": "RetroArch",
    "game gear": "RetroArch",
    "sega game gear": "RetroArch",
    "sega cd": "RetroArch",
    "32x": "RetroArch",
    "sega 32x": "RetroArch",
    "dreamcast": "Demul",
    "sega dreamcast": "Demul",
    "saturn": "SSF",
    "sega saturn": "SSF",
    # ── Sony ───────────────────────────────────────────────────────────────────
    "psx": "RetroArch",
    "playstation": "RetroArch",
    "ps2": "PCSX2",
    "playstation 2": "PCSX2",
    "psp": "RetroArch",
    "playstation portable": "RetroArch",
    # ── Atari ──────────────────────────────────────────────────────────────────
    "atari 2600": "RetroArch",
    "atari 7800": "RetroArch",
    "atari lynx": "RetroArch",
    "atari jaguar": "RetroArch",
    "atari st": "RetroArch",
    # ── NEC ────────────────────────────────────────────────────────────────────
    "turbografx": "RetroArch",
    "turbografx-16": "RetroArch",
    "pc engine": "RetroArch",
    "turbografx cd": "RetroArch",
    "pc engine cd": "RetroArch",
    # ── 3DO ────────────────────────────────────────────────────────────────────
    "3do": "RetroArch",
    "panasonic 3do": "RetroArch",
    "3do interactive multiplayer": "RetroArch",
    # ── LaserDisc / Daphne-based ───────────────────────────────────────────────
    # These systems use a Daphne-family emulator.  The emulator name must match
    # the section header in Global Emulators.ini exactly — some cabinets use
    # "Daphne Singe" or "Daphne Singe (WoW Action Max)" for ALG / WoW Action
    # Max.  Use `config system set --emulator` to override when that is the
    # case.  All Daphne-family emulators share the same ROM folder; see
    # EMULATOR_FAMILY_FOLDERS below for the shared-path fallback logic.
    "daphne": "Daphne",
    "action max": "Daphne",
    "american laser games": "Daphne",
    "wow action max": "Daphne",
    # ── Other older/misc consoles ──────────────────────────────────────────────
    "neo geo cd": "RetroArch",
    "neogeo cd": "RetroArch",
    "wonderswan": "RetroArch",
    "wonderswan color": "RetroArch",
    "colecovision": "RetroArch",
    "intellivision": "RetroArch",
    "entex adventure vision": "RetroArch",
    "adventure vision": "RetroArch",
    "vectrex": "RetroArch",
    "commodore 64": "RetroArch",
    "c64": "RetroArch",
    "amiga": "RetroArch",
    "amiga cd32": "RetroArch",
    "fairchild channel f": "RetroArch",
    "channel f": "RetroArch",
    # ── PC / Windows / Steam / Arcade-PC ──────────────────────────────────────
    # PCLauncher reads a per-game INI to find the actual executable.
    "pc": "PCLauncher",
    "pc games": "PCLauncher",
    "windows": "PCLauncher",
    "windows games": "PCLauncher",
    "steam": "PCLauncher",
    "steam games": "PCLauncher",
    "doujin": "PCLauncher",
    "doujin games": "PCLauncher",
    "taito type x": "PCLauncher",
    "taito type x2": "PCLauncher",
    "taito type x3": "PCLauncher",
    "nesica": "PCLauncher",
}


# Emulator family → canonical ROM folder name under roms_dir.
#
# When a system's own ROM folder (roms_dir/<system_name>) doesn't exist,
# generate-config falls back to roms_dir/<canonical_folder> when the
# system's guessed (or existing) emulator name starts with a key in this
# table.  This is the generic equivalent of the MAME-variant keyword logic:
# instead of matching "MAME" in the system name we match the emulator name.
#
# Use case: "Daphne", "American Laser Games" (Daphne Singe), and
# "WoW Action Max" (Daphne Singe (WoW Action Max)) all share game content
# from one directory.  When generate-config runs for "American Laser Games"
# and J:\Games\American Laser Games doesn't exist, it falls back to
# J:\Games\Daphne rather than writing a phantom path.
#
# Key:   emulator name prefix, lower-case
# Value: subfolder name under roms_dir to use as the shared ROM location
EMULATOR_FAMILY_FOLDERS: dict[str, str] = {
    "daphne": "Daphne",
}


def _get_emulator_family_folder(emulator_name: str) -> Optional[str]:
    """Return the canonical shared ROM folder for *emulator_name*, or ``None``.

    Checks :data:`EMULATOR_FAMILY_FOLDERS` by lower-case prefix match so that
    variant names like ``"Daphne Singe"`` and ``"Daphne Singe (WoW Action Max)"``
    both match the ``"daphne"`` key and return ``"Daphne"``.
    MAME variants are handled by a separate keyword check in
    :func:`generate_rl_system_ini` and intentionally have no entry here.
    """
    emu_lower = emulator_name.lower()
    for prefix, canonical in EMULATOR_FAMILY_FOLDERS.items():
        if emu_lower.startswith(prefix):
            return canonical
    return None


def guess_emulator(system_name: str) -> str:
    ovr = get_system_overrides().get(system_name, {})
    if isinstance(ovr.get("emulator"), str) and ovr["emulator"]:
        return ovr["emulator"]
    mapped = EMULATOR_MAP.get(system_name.lower())
    if mapped:
        return mapped
    # System names that contain "MAME" (e.g. "MAME (Vector)", "MAME Atari
    # Classics") are sub-catalogs of the main MAME library and always use
    # the MAME emulator.
    if re.search(r"\bmame\b", system_name, re.IGNORECASE):
        return "MAME"
    return "RetroArch"


# Default executable names per emulator — used when generating
# Global Emulators.ini.  Users can edit the file afterward; spindoctor
# refuses to overwrite an existing file unless --overwrite-global is set.
EMULATOR_EXECUTABLES: dict[str, str] = {
    "MAME": "mame.exe",
    "RetroArch": "retroarch.exe",
    "Project64": "Project64.exe",
    "PCSX2": "pcsx2.exe",
    "Dolphin": "Dolphin.exe",
    "Demul": "demul.exe",
    "PCLauncher": "PCLauncher.exe",
}

EMULATOR_EXTENSIONS: dict[str, str] = {
    "MAME": "zip|7z",
    "RetroArch": "zip|7z|nes|sfc|smc|md|bin|gba|gb|gbc|n64|z64",
    "Project64": "z64|n64|v64|zip",
    "PCSX2": "iso|bin|img",
    "Dolphin": "iso|gcm|gcz|wbfs|ciso|rvz",
    "Demul": "chd|cdi|gdi|cue",
    # PCLauncher "ROMs" are always per-game INI files stored under
    # Modules/PCLauncher/<system>/<game>.ini — true for both synthetic
    # wheels (Favorites, Recently Played, Most Played) and real
    # PC/Windows/Steam systems.  The actual application (.exe/.lnk/etc.)
    # is referenced inside the INI, not used directly as the ROM file.
    "PCLauncher": "ini",
}

# Correction table for emulator window titles used as PCLauncher's ``FadeTitle=`` key.
#
# **Why FadeTitle is needed alongside AppWaitExe:**
# PCLauncher.ahk v2.2.7 source (lines 214-224) shows that when ``AppWaitExe``
# is set *without* ``FadeTitle``, PCLauncher waits for the AppWaitExe process
# to start (correct) but then tries to find that process's window by PID
# (``WinWait ahk_pid <PID>``). DirectX emulators running in exclusive
# fullscreen — or those that create their game window in a child process —
# don't produce a Win32 window detectable by PID. The wait times out after
# ~30 s: "There was an error waiting for the window ahk_pid XXXX".
#
# Setting ``FadeTitle`` causes PCLauncher to skip the PID-based window search
# entirely (the ``If !FadeTitle`` block at line 215 is bypassed). It instead
# waits for a window whose title *contains* the FadeTitle value — which works
# even when the window is owned by a child process. ``AppWaitExe.WaitClose()``
# then handles exit detection cleanly (the process disappearing when the user
# quits the game).
#
# **Default behavior (no entry needed for most emulators):**
# ``_get_fade_title`` falls back to the emulator's registered name when it is
# not found in this table.  AHK ``WinWait`` uses case-insensitive partial
# matching, so "Supermodel" matches "Supermodel 3.1 UI", "Model 2" matches
# "Sega Model 2 Emulator", and so on.  This means FadeTitle works
# automatically for any emulator whose window title contains its registered
# name — which is the overwhelming majority.
#
# **Add an entry here only when the emulator name does NOT appear in the
# window title at all** — e.g. if an emulator registered as "Zinc" actually
# shows "Drunken Muppets Arcade" as its window title.  The ``emulator_window_titles``
# field in :class:`~spindoctor.config.Config` provides user-level overrides
# with the same semantics (user entries take precedence over this table).
EMULATOR_WINDOW_TITLES: dict[str, str] = {
    "ZiNc": "ZiNc",           # window title: "ZiNc 1.1 (C)1997-2005 Drunken Muppets ..."
                               # name and title match so this is a no-op, but kept as a
                               # documented example of the correction format.
    "Dolphin Ishiiruka": "Dolphin",  # Qt-based builds (5.0+) title their window
                                     # "Dolphin 5.0-NNNNN | ... | FPS: ..." — the
                                     # "Ishiiruka" fork name no longer appears.
    "Daphne": "SDL_app",  # Daphne is an SDL 1.2 app that never sets a window caption,
                          # so SDL fills in its built-in default title, "SDL_app", for
                          # every game — the emulator name "Daphne" never appears in it.
                          # Without this entry, FadeTitle=Daphne never matches, so
                          # PCLauncher's loading overlay never clears when Daphne is
                          # launched from a synthetic wheel (Favorites/Recently Played/
                          # Most Played) — the game plays audibly behind a frozen
                          # "Loading Complete" screen. Confirmed stable across every
                          # Daphne 1.0.x build (the emulator has been unmaintained
                          # since 2013, so this isn't expected to drift).
}

# Safety timeout (seconds) for FadeTitle window detection.
# If the emulator's window hasn't appeared within this many seconds of
# PCLauncher launching the Application, PCLauncher errors out.  This prevents
# an infinite hang if the emulator crashes before showing a window.
# 300 s (5 min) is the maximum wait — PCLauncher proceeds the instant the
# window appears, so fast-loading games are not delayed.
_FADE_TITLE_TIMEOUT = 300


# ─── Global Emulators.ini ─────────────────────────────────────────────────────

def generate_global_emulators_ini(
    config: Config,
    output_base: Optional[Path] = None,
    overwrite: bool = False,
) -> tuple[Optional[Path], str]:
    """Generate ``RocketLauncher/Settings/Global Emulators.ini``.

    Returns ``(path, status)`` where status is one of
    ``"created"``, ``"skipped-exists"``, ``"overwritten"``.

    By default does not overwrite an existing file (RL UI / users may have
    customized it).  Pass ``overwrite=True`` to replace it.
    """
    rl_base = output_base or (
        Path(config.rocketlauncher_dir) if config.rocketlauncher_dir else None
    )
    if not rl_base:
        raise ValueError(
            "rocketlauncher_dir not configured. "
            "Run: spindoctor config set rocketlauncher_dir <path>  "
            "or pass --output-dir."
        )

    settings_dir = rl_base / "Settings"
    settings_dir.mkdir(parents=True, exist_ok=True)
    ini_path = settings_dir / "Global Emulators.ini"

    if ini_path.exists() and not overwrite:
        return ini_path, "skipped-exists"

    # Distinct emulators referenced by EMULATOR_MAP
    emulators = sorted(set(EMULATOR_MAP.values()))
    emulators_root = (
        Path(config.emulators_dir) if config.emulators_dir else Path("Emulators")
    )

    lines: list[str] = [
        "; Generated by SpinDoctor.",
        "; Edit paths here once; per-system Settings/<System>.ini will reference",
        "; these emulators by name (RocketLauncher hierarchy).",
        "",
    ]
    for emu in emulators:
        exe = EMULATOR_EXECUTABLES.get(emu, f"{emu}.exe")
        ext = EMULATOR_EXTENSIONS.get(emu, "zip|7z")
        emu_dir = emulators_root / emu
        lines.extend([
            f"[{emu}]",
            f"Emu_Path={emu_dir / exe}",
            f"Rom_Extension={ext}",
            "",
        ])

    status = "overwritten" if ini_path.exists() else "created"
    ini_path.write_text("\n".join(lines), encoding="utf-8")
    return ini_path, status


# ─── RocketLauncher INI ───────────────────────────────────────────────────────

def detect_rl_layout(settings_dir: Path, system_name: str) -> str:
    """Return which RocketLauncher settings layout a system currently uses.

    RocketLauncher supports two layouts for per-system emulator routing:

    - ``"folder"`` — ``Settings/<system>/Emulators.ini`` exists.  RL reads
      ``Default_Emulator`` from the ``[ROMS]`` section.  This is the layout
      produced by HyperHQ and used by cabinets that have per-game override
      folders alongside the system-level ``Emulators.ini``.

    - ``"flat"``   — ``Settings/<system>.ini`` exists (no sub-folder).  RL
      reads ``Default_Emulator`` from the ``[Settings]`` section.

    - ``"new"``    — neither file exists yet (first run for this system).
      ``generate_rl_system_ini`` will write both so the cabinet works
      regardless of which layout RL happens to prefer.

    The check is done in folder-first order because a cabinet that has both
    files almost certainly grew from HyperHQ (folder layout), and the
    folder-layout ``Emulators.ini`` is what RL actually reads in that case.
    """
    if (settings_dir / system_name / "Emulators.ini").exists():
        return "folder"
    if (settings_dir / f"{system_name}.ini").exists():
        return "flat"
    return "new"


def _is_absolute_path(p: str) -> bool:
    """True for POSIX absolute (/foo) and Windows absolute (C:\\foo) paths.

    ``pathlib.Path.is_absolute()`` returns ``False`` for Windows drive-letter
    paths when running on macOS/Linux, so we check both forms.
    """
    return Path(p).is_absolute() or bool(re.match(r"^[A-Za-z]:[/\\]", p))


def _with_rom_path(text: str, section: str, new_rom_path: str) -> str:
    """*text* with ``Rom_Path`` in ``[section]`` set to *new_rom_path*.

    The key keeps its spelling and spacing.  Other sections change only where
    they repeat the old value, as the settings SpinDoctor used to write do in
    the emulator's section; a different folder there is somebody's own.
    """
    text, changes = set_pclauncher_keys(text, section, {"Rom_Path": new_rom_path})
    old = changes[0][1] if changes else None
    if not old:
        return text
    return re.sub(
        r"(?im)^([ \t]*rom_path[ \t]*=[ \t]*)([^\r\n]*)",
        lambda m: m.group(1) + new_rom_path if m.group(2).strip() == old else m.group(0),
        text,
    )


def _update_rom_path_in_ini(
    ini_path: Path, new_rom_path: str, backup: Optional[Callable[[Path], object]] = None,
) -> bool:
    """Point a system's settings file at *new_rom_path*, everything else kept.

    *backup* is called with the file just before it changes; a file that
    already has the value is neither backed up nor written.  Returns ``False``
    when the file has no ``Rom_Path``.
    """
    settings = _read_rl_ini(ini_path)
    section = next((s for s in ("ROMS", "Settings") if "rom_path" in settings.get(s.lower(), {})), None)
    if section is None:
        return False
    text = read_editable_text(ini_path)
    new_text = _with_rom_path(text, section, new_rom_path)
    if new_text != text:
        if backup is not None:
            backup(ini_path)
        write_windows_text(ini_path, new_text)
    return True


def _rom_path_dir(element: str, rl_base: Path) -> Path:
    """Return the folder one ``Rom_Path`` element points at.

    RocketLauncher resolves a relative element (``..\\Games\\MAME``) from its
    own root folder, so relative elements are joined onto *rl_base*.
    """
    if _is_absolute_path(element):
        return Path(element)
    return rl_base / element


def _rom_path_element_is_dir(element: str, rl_base: Path) -> bool:
    """True when one ``Rom_Path`` element points at an existing folder."""
    try:
        return _rom_path_dir(element, rl_base).is_dir()
    except (OSError, ValueError):
        return False


def _rebase_rom_path_element(
    element: str, roms_dir: Path, system_name: Optional[str] = None
) -> Optional[str]:
    """Move one ``Rom_Path`` element under *roms_dir*, keeping its subfolders.

    The element's old ROM root is swapped for *roms_dir*: with ``roms_dir``
    set to ``E:\\Games``, ``J:\\Games\\Sega Dreamcast\\roms`` becomes
    ``E:\\Games\\Sega Dreamcast\\roms``.  Tails are tried longest first and the
    first one that exists under *roms_dir* wins, so an element is never rebased
    onto a folder that isn't there.  Returns ``None`` when no tail exists.

    When the element contains a folder named *system_name*, no tail shorter
    than the one starting at that folder is tried.  Otherwise a generic
    subfolder name could match an unrelated top-level folder: with only
    ``E:\\Games\\Sony Playstation`` and ``E:\\Games\\_Gun Games`` present,
    ``J:\\Games\\Sony Playstation\\_Gun Games`` must not become
    ``E:\\Games\\_Gun Games``.

    The element is parsed with ``PureWindowsPath`` because RocketLauncher INIs
    always hold Windows paths, whatever OS SpinDoctor itself runs on.
    """
    pure = PureWindowsPath(element)
    parts = list(pure.parts[1:] if pure.anchor else pure.parts)
    # Only the folders after the last ".." are below the old ROM root.
    while ".." in parts:
        parts = parts[parts.index("..") + 1:]
    last = len(parts)
    if system_name:
        folded = [part.casefold() for part in parts]
        if system_name.casefold() in folded:
            last = folded.index(system_name.casefold()) + 1
    for i in range(last):
        candidate = roms_dir.joinpath(*parts[i:])
        try:
            if candidate.is_dir():
                return str(candidate)
        except (OSError, ValueError):
            pass
    return None


def _same_rom_dir(a: str, b: str, rl_base: Path) -> bool:
    """True when Rom_Path elements *a* and *b* name the same existing folder."""
    try:
        return _rom_path_dir(a, rl_base).samefile(_rom_path_dir(b, rl_base))
    except (OSError, ValueError):
        return False


def _rebase_rom_path_value(
    current: str, roms_dir: Path, rl_base: Path, system_name: Optional[str] = None
) -> Optional[str]:
    """Plan the new value of an existing ``Rom_Path=`` line.

    *current* may list several folders separated by ``|`` (e.g. a system's
    base folder plus its ``\\MultiDisc`` and ``\\_Gun Games`` subfolders).
    Each element is handled on its own:

    - rebased under *roms_dir* when the same subfolders exist there (see
      :func:`_rebase_rom_path_element`), which is how a ROM-drive move is
      picked up without dropping subfolders;
    - otherwise kept as written, whether or not it still exists, so no
      configured folder silently disappears from the value.

    Returns *current* unchanged when no element needs to move, the rebased
    value when at least one does, or ``None`` when no element exists and none
    could be rebased.  On ``None`` the caller falls back to the path derived
    from ``roms_dir`` (the pre-existing behavior).
    """
    elements = [e.strip() for e in current.split("|") if e.strip()]
    planned: list[str] = []
    usable = False
    for element in elements:
        rebased = _rebase_rom_path_element(element, roms_dir, system_name)
        if rebased is not None and not _same_rom_dir(rebased, element, rl_base):
            planned.append(rebased)
            usable = True
        else:
            planned.append(element)
            if rebased is not None or _rom_path_element_is_dir(element, rl_base):
                usable = True
    if not usable:
        return None
    if planned == elements:
        return current
    return "|".join(planned)


@dataclass
class RlIniPlan:
    """What happens to one RocketLauncher settings file of a system."""
    path: Path                # the file to write: the live one, or its copy in a staging folder
    source: Optional[Path]    # the file its settings come from; None for a new one
    emulator: str             # its Default_Emulator
    current: Optional[str]    # its Rom_Path now, None without one
    rom_path: str             # its Rom_Path afterwards
    old_text: str
    text: str
    note: str = ""            # why it is kept
    warning: str = ""

    @property
    def changes(self) -> bool:
        return self.source is None or self.text != self.old_text

    @property
    def result(self) -> Path:
        """The file that holds the settings afterwards: one that needs no
        change isn't copied to the staging folder."""
        return self.path if self.changes or self.source is None else self.source


def _write_rl_ini(plan: RlIniPlan, backup: Optional[Callable[[Path], object]] = None) -> None:
    """Write *plan*, after *backup* of the file it changes, if it changes one."""
    if not plan.changes:
        return
    if backup is not None and plan.path.exists():
        backup(plan.path)
    write_windows_text(plan.path, plan.text, source=plan.source)


def _rl_ini_source(system_name: str, rl_dirs) -> "Optional[tuple[Path, str]]":
    """``(settings file, its Rom_Path section)`` of *system_name* in the first
    of *rl_dirs* that has one, or None."""
    for rl_dir in rl_dirs:
        settings = rl_dir / "Settings"
        layout = detect_rl_layout(settings, system_name)
        if layout == "folder":
            return settings / system_name / "Emulators.ini", "ROMS"
        if layout == "flat":
            return settings / f"{system_name}.ini", "Settings"
    return None


def names_pclauncher_folder(rom_path: str, system_name: str) -> bool:
    """True when a ``Rom_Path`` names ``Modules\\PCLauncher\\<system>``, the folder
    with one INI per game that ``add-pc-system`` writes: those games aren't
    found through the folder they are installed in."""
    want = ("modules", "pclauncher", system_name.casefold())
    return any(
        tuple(part.casefold() for part in PureWindowsPath(element.strip()).parts[-3:]) == want
        for element in rom_path.split("|")
    )


def _uses_pclauncher_placeholders(system_name: str, *rl_dirs: Path) -> bool:
    """True when a PCLauncher system should get the placeholder-INI layout.

    That layout (``Rom_Path=Modules\\PCLauncher\\<system>``,
    ``Rom_Extension=ini``, written by :func:`generate_synthetic_system_ini`)
    only works when the per-game placeholder INIs exist.  It is also used for
    a brand-new system, where there are no existing settings to preserve, and
    never for a system whose settings start another emulator.
    """
    source = _rl_ini_source(system_name, rl_dirs)
    if source is None:
        return True
    emulator = _rl_ini_value(source[0], source[1], "Default_Emulator")
    if emulator.lower() not in ("", "pclauncher"):
        return False
    for rl_dir in rl_dirs:
        try:
            if any(p.is_file() for p in (rl_dir / "Modules" / "PCLauncher" / system_name).glob("*.ini")):
                return True
        except OSError:
            pass
    return False


def _derived_rom_path(system_name: str, config: Config, existing_emulator: str = "") -> Path:
    """Where *system_name*'s games are under ``roms_dir``.

    ``roms_dir/<system>``, unless that folder isn't there and the system
    shares one that is: MAME variants ("MAME (Vector)", "MAME Atari Classics")
    never have a folder of their own, and some emulators keep every system's
    games in one (see :func:`_get_emulator_family_folder`).
    """
    roms_dir = Path(config.roms_dir)
    natural = roms_dir / system_name
    if natural.exists():
        return natural
    for name, emulator in ((system_name, guess_emulator(system_name)), (existing_emulator, existing_emulator)):
        mame = "MAME" if re.search(r"\bmame\b", name, re.IGNORECASE) else None
        for shared in (mame, _get_emulator_family_folder(emulator)):
            if shared and (roms_dir / shared).exists():
                return roms_dir / shared
    return natural


def _kept_or_moved_rom_path(
    system_name: str, config: Config, rl_dir: Path, emulator: str, current: str,
) -> "tuple[Optional[str], str]":
    """``(new Rom_Path, why it stays)`` for an existing settings file: the path
    is None when the file is left as it is."""
    if not config.roms_dir:
        return None, "roms_dir not set"
    derived = _derived_rom_path(system_name, config, emulator)
    if not current:
        if emulator.lower() == "pclauncher":
            return None, "PCLauncher needs no Rom_Path"
        return (str(derived), "") if derived.exists() else (None, f"{derived} not found")
    here = _rom_path_element_is_dir(current, rl_dir)
    if here and not (Path(config.roms_dir) / system_name).exists():
        # A wheel whose games live elsewhere, such as a MAME variant that
        # shares J:\Games\MAME.
        return None, "custom path"
    if here and not _is_absolute_path(current) and re.search(r"\bmame\b", emulator, re.IGNORECASE):
        return None, "MAME emulator"
    moved = _rebase_rom_path_value(current, Path(config.roms_dir), rl_dir, system_name)
    if moved == current:
        return None, "existing paths"
    return moved or str(derived), ""


def plan_rl_system_ini(
    system_name: str, config: Config, output_base: Optional[Path] = None,
) -> "list[RlIniPlan]":
    """What :func:`generate_rl_system_ini` writes, without writing it."""
    live = Path(config.rocketlauncher_dir) if config.rocketlauncher_dir else output_base
    out = output_base or live
    if not out or not live:
        raise ValueError(
            "rocketlauncher_dir not configured. "
            "Run: spindoctor config set rocketlauncher_dir <path>  "
            "or pass --output-dir."
        )
    guess = guess_emulator(system_name)
    override = get_system_overrides().get(system_name, {}).get("rom_path")
    override = override if isinstance(override, str) else ""
    extensions = "|".join(ext.lstrip(".") for ext in get_rom_extensions(system_name))
    source = _rl_ini_source(system_name, (out, live))

    if guess == "PCLauncher" and _uses_pclauncher_placeholders(system_name, out, live):
        return _plan_synthetic_inis(system_name, out, live)

    if source is None:
        rom_path = override or str(_derived_rom_path(system_name, config))
        plans = []
        for name, section in ((Path(system_name) / "Emulators.ini", "ROMS"),
                              (Path(f"{system_name}.ini"), "Settings")):
            # No [<emulator>] section: RocketLauncher reads Emu_Path from the
            # first file that has one, so one without it here would hide the
            # emulator set up in Global Emulators.ini.
            text, _changes = set_pclauncher_keys("", section, {
                "Default_Emulator": guess, "Rom_Path": rom_path, "Rom_Extension": extensions})
            plans.append(RlIniPlan(out / "Settings" / name, None, guess, None, rom_path, "", text))
        return plans

    ini, section = source
    old_text = read_editable_text(ini)
    values = _read_rl_ini(ini).get(section.lower())
    emulator = (values or {}).get("default_emulator", "")
    current = (values or {}).get("rom_path", "")
    path = out / "Settings" / (Path(system_name) / ini.name if section == "ROMS" else Path(ini.name))
    plan = RlIniPlan(path, ini, emulator or guess, current or None, current, old_text, old_text)

    if emulator.lower() == "pclauncher" and guess != "PCLauncher":
        # A wheel of the user's own, such as Toolkit, that the guess knows nothing about.
        plan.note = "PCLauncher wheel"
        return [plan]
    if guess == "PCLauncher" and emulator.lower() in ("", "pclauncher"):
        plan.warning = (
            f"no per-game INIs in {live / 'Modules' / 'PCLauncher' / system_name}, so its "
            "RocketLauncher settings are kept and only Rom_Path is rebased."
        )
    if values is None:
        rom_path: Optional[str] = override or str(_derived_rom_path(system_name, config))
    elif override:
        rom_path = override
    else:
        rom_path, plan.note = _kept_or_moved_rom_path(system_name, config, live, emulator, current)
    if rom_path is None or rom_path == current:
        return [plan]
    plan.rom_path = rom_path
    if current:
        plan.text = _with_rom_path(old_text, section, rom_path)
    else:
        add = {"Rom_Path": rom_path} if emulator else {"Default_Emulator": guess, "Rom_Path": rom_path}
        if values is None:
            add["Rom_Extension"] = extensions
        plan.text, _changes = set_pclauncher_keys(old_text, section, add)
    return [plan]


def generate_rl_system_ini(
    system_name: str,
    config: Config,
    output_base: Optional[Path] = None,
    backup: Optional[Callable[[Path], object]] = None,
) -> list[Path]:
    """Write RocketLauncher per-system settings INI file(s).

    **For existing files** only ``Rom_Path`` is updated in-place.  Every other
    key — ``Default_Emulator``, ``Emu_Path``, ``Module``,
    ``Pause_Save_State_Keys``, ``Rom_Extension``, and any other emulator section
    — is preserved exactly as written by HyperHQ / RLUI.

    This is intentional: ``generate-config`` is a *ROM-path updater*, not a
    full emulator reconfiguration tool.  Overwriting ``Default_Emulator`` with
    SpinDoctor's best-guess emulator name breaks systems that use emulators not
    in SpinDoctor's built-in map (e.g. SSF for Sega Saturn, Mednafen for
    TurboGrafx-16).  Adding a bare ``[<Emulator>]`` section without ``Emu_Path``
    causes RocketLauncher to stop its emulator-path lookup at the per-system
    file and report "Could not find an Emu_path" instead of falling back to
    ``Global Emulators.ini`` where the path is defined.

    The existing ``Rom_Path`` is rebased rather than replaced (see
    :func:`_rebase_rom_path_value`): each ``|``-separated element keeps its
    subfolders when it moves under ``roms_dir``, and elements with nothing to
    move onto are kept.  The file is left untouched when nothing needs to
    move.  Only when no element exists or can be rebased is the value replaced
    with the path derived from ``roms_dir``.  A file with no ``Rom_Path`` gets one added when the system
    has a folder under ``roms_dir``.

    **For new systems** (neither file exists) both folder-layout and flat-layout
    files are written from the template so the cabinet works regardless of which
    layout RocketLauncher prefers.

    **PCLauncher systems** get the placeholder-INI layout of
    :func:`generate_synthetic_system_ini` only when
    ``Modules/PCLauncher/<system>/`` holds per-game INIs or the system is new.
    Otherwise their existing files are updated in place like any other system.

    With *output_base*, a staging folder, the files written there start from
    the staged copy, else from the live file, so copying them in later changes
    nothing but the ``Rom_Path``.  A system that needs no change isn't staged.

    *backup* is called with each existing file just before it changes.
    Returns the settings files (one or two), written or kept.
    """
    plans = plan_rl_system_ini(system_name, config, output_base)
    for plan in plans:
        if plan.warning:
            import sys
            print(f"WARNING: {system_name}: {plan.warning}", file=sys.stderr)
        _write_rl_ini(plan, backup)
    return [plan.result for plan in plans]


def _plan_synthetic_inis(system_name: str, out: Path, live: Path) -> "list[RlIniPlan]":
    """What :func:`generate_synthetic_system_ini` writes under *out* for a wheel
    whose per-game INIs are (or will be) in *live*."""
    from .rl_rom_paths import _resolve_rom_path  # imports this module

    pclauncher_dir = live / "Modules" / "PCLauncher" / system_name
    plans = []
    for name, main in ((Path(system_name) / "Emulators.ini", "ROMS"), (Path(f"{system_name}.ini"), "Settings")):
        path = out / "Settings" / name
        source = next((p for p in (path, live / "Settings" / name) if p.exists()), None)
        old_text = text = read_editable_text(source) if source is not None else ""
        settings = _read_rl_ini(source) if source is not None else {}
        for section in (main, "PCLauncher"):
            have = settings.get(section.lower(), {})
            values: dict[str, Optional[str]] = {}
            if section == main and have.get("default_emulator", "").lower() != "pclauncher":
                values["Default_Emulator"] = "PCLauncher"
            if not any(_resolve_rom_path(e.strip(), live) == pclauncher_dir
                       for e in have.get("rom_path", "").split("|")):
                values["Rom_Path"] = str(pclauncher_dir)
            if "ini" not in [e.strip().lstrip(".").lower() for e in have.get("rom_extension", "").split("|")]:
                values["Rom_Extension"] = "ini"
            text, _changes = set_pclauncher_keys(text, section, values)
        current = settings.get(main.lower(), {}).get("rom_path") or None
        plans.append(RlIniPlan(path, source, "PCLauncher", current, str(pclauncher_dir), old_text, text))
    return plans


def generate_synthetic_system_ini(
    system_name: str,
    rocketlauncher_dir: Path,
    rom_path_root: Optional[Path] = None,
    backup: Optional[Callable[[Path], object]] = None,
) -> Path:
    """Write RocketLauncher system settings for a synthetic PCLauncher wheel.

    Synthetic systems (Favorites, Recently Played, Most Played) store per-game
    INIs under Modules/PCLauncher/<system>/ — so that directory is the
    Rom_Path, and the extension is "ini".

    Two files are written to cover both layout variants found in the wild:

    1. ``Settings/<system>.ini`` (flat layout) — RL reads ``Default_Emulator``
       from the ``[Settings]`` section here.
    2. ``Settings/<system>/Emulators.ini`` (folder layout) — RL reads
       ``Default_Emulator`` from the ``[ROMS]`` section and ``Rom_Extension``
       from the ``[PCLauncher]`` emulator section.

    **Rom_Extension must appear in every section RL may consult:**

    RL v1.2 reads ``Rom_Extension`` from the emulator section (``[PCLauncher]``)
    first.  When no ``[PCLauncher]`` section exists in the system file, RL falls
    back to the ``[PCLauncher]`` section in ``Global Emulators.ini``.  If that
    global section also lacks ``Rom_Extension=ini``, RL uses its built-in default
    extension list (``zip|rar|7z|lha|…``) and cannot find the placeholder INIs::

        Cannot find Rom 1942 in any Rom_Paths provided:
            "…\\Modules\\PCLauncher\\Favorites"
        with any provided Rom_Extension: "zip|rar|7z|lha|lzh|gzip|tar|"

    Therefore both files explicitly carry ``[PCLauncher]`` with
    ``Rom_Extension=ini`` so RL reads the correct value from the system file
    regardless of what the cabinet's ``Global Emulators.ini`` contains.

    ``Rom_Path`` names *rom_path_root*'s PCLauncher folder (default:
    *rocketlauncher_dir*).  Files written to a staging folder pass the live
    RocketLauncher folder, so once copied in they don't send RocketLauncher
    to the staging folder for the games.

    An existing file keeps everything but those keys, and *backup* is called
    with it just before it changes.
    """
    for plan in _plan_synthetic_inis(system_name, rocketlauncher_dir, rom_path_root or rocketlauncher_dir):
        _write_rl_ini(plan, backup)
    return rocketlauncher_dir / "Settings" / f"{system_name}.ini"


def turn_off_wheel_statistics(system_name: str, rocketlauncher_dir: Path) -> Optional[Path]:
    """Set ``Statistics_Enabled=false`` for a wheel of shortcuts to other systems.

    A game on such a wheel (Favorites, Recently Played, Most Played) runs in a
    second RocketLauncher.  Both close when the game does and both save play
    statistics, the global file included, at the same moment.  On a real
    cabinet that left statistics files run into each other.  The
    second one still counts the play under the game's own system, and
    SpinDoctor never reads the wheel's own counts.

    Only that key of ``Settings/<system>/RocketLauncher.ini`` changes;
    RocketLauncher fills in any other key itself.  Returns the file's path if
    it was written, None if statistics were off already.
    """
    path = rocketlauncher_dir / "Settings" / system_name / "RocketLauncher.ini"
    if _rl_ini_value(path, "Statistics", "Statistics_Enabled").lower() == "false":
        return None
    exists = path.exists()
    text, _ = set_pclauncher_keys(read_editable_text(path) if exists else "",
                                  "Statistics", {"Statistics_Enabled": "false"})
    if exists:
        write_windows_text(path, text)
    else:
        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_bytes(path, text.encode("ascii"))
    return path


# ─── HyperSpin system settings INI ───────────────────────────────────────────

# Minimal HyperSpin system settings template.  ``hyperlaunch=true`` in
# ``[exe info]`` is the critical key: without it HyperSpin shows
# "Cannot find <system>.ini" when the user tries to open the sub-wheel
# because it cannot find the correct launch configuration.
#
# ``parents_only=false`` prevents the wheel from hiding games that are
# not flagged as "parent" ROMs in the database (most synthetic-wheel
# entries are not tagged that way).
#
# ``[sounds]`` holds the values HyperHQ gives every wheel.  ``Wheel Click.mp3``
# alone isn't enough: ``wheel_click`` is the setting that turns it on.
_HYPERSPIN_SYSTEM_INI_TEMPLATE = (
    "[exe info]\n"
    "hyperlaunch=true\n"
    "\n"
    "[filters]\n"
    "parents_only=false\n"
    "\n"
    "[sounds]\n"
    "game_sounds=false\n"
    "wheel_click=true\n"
)


def write_hyperspin_system_ini(
    system_name: str,
    hyperspin_dir: Path,
) -> Optional[Path]:
    """Write a minimal HyperSpin system settings INI if one does not exist.

    HyperSpin requires ``<hyperspin_dir>/Settings/<system>.ini`` to be
    present when a wheel is opened as a sub-menu.  If the file is absent,
    HyperSpin reports "Cannot find <system>.ini" and the wheel never loads.

    The function only writes the file if it is **missing** — existing files
    (user-customized or created by HyperHQ) are left untouched.

    Returns the path that was written, or ``None`` if the file already existed.
    """
    settings_dir = hyperspin_dir / "Settings"
    ini_path = settings_dir / f"{system_name}.ini"
    if ini_path.exists():
        return None
    settings_dir.mkdir(parents=True, exist_ok=True)
    ini_path.write_text(_HYPERSPIN_SYSTEM_INI_TEMPLATE, encoding="utf-8")
    return ini_path


def lacks_wheel_click(system_name: str, hyperspin_dir: Path) -> bool:
    """Whether *system_name* is one of SpinDoctor's own wheels and its HyperSpin
    settings INI exists without a ``wheel_click`` setting."""
    ini_path = hyperspin_dir / "Settings" / f"{system_name}.ini"
    return (system_name in _NAVIGATE_SOUND_ASSETS and ini_path.is_file()
            and _with_wheel_click(read_editable_text(ini_path)) is not None)


def add_missing_wheel_click(system_name: str, hyperspin_dir: Path) -> Optional[Path]:
    """Turn the wheel click on in an INI an older SpinDoctor wrote without it.

    Only for SpinDoctor's own wheels, and only when ``[sounds]`` has no
    ``wheel_click`` at all: a value that is there, on or off, is the user's.
    Nothing else in the file changes.  Returns the path changed, or ``None``.
    Raises ``OSError`` or ``UnicodeError`` when the file can't be read or written.
    """
    if not lacks_wheel_click(system_name, hyperspin_dir):
        return None
    ini_path = hyperspin_dir / "Settings" / f"{system_name}.ini"
    write_windows_text(ini_path, _with_wheel_click(read_editable_text(ini_path)))
    return ini_path


def _with_wheel_click(text: str) -> Optional[str]:
    """*text* with ``wheel_click=true`` in ``[sounds]``; None if it has the key."""
    lines = text.splitlines(keepends=True)
    eol = "\n" if "\n" in text and "\r\n" not in text else "\r\n"
    header: Optional[int] = None
    in_sounds = False
    for i, line in enumerate(lines):
        stripped = line.strip()
        if stripped.startswith("[") and "]" in stripped:
            in_sounds = stripped[1:stripped.index("]")].strip().lower() == "sounds"
            if in_sounds and header is None:
                header = i
        elif in_sounds and stripped.partition("=")[0].strip().lower() == "wheel_click":
            return None
    if lines and not lines[-1].endswith(("\n", "\r")):
        lines[-1] += eol
    if header is not None:
        lines.insert(header + 1, f"wheel_click=true{eol}")
    else:
        if lines and lines[-1].strip():
            lines.append(eol)
        lines.append(f"[sounds]{eol}game_sounds=false{eol}wheel_click=true{eol}")
    return "".join(lines)


# ─── Bundled synthetic-wheel media assets ────────────────────────────────────
#
# Each dict maps an exact HyperSpin system name to the bundled asset filename
# under ``spindoctor/assets/``.  Filenames use underscores (no spaces) so they
# survive any filesystem that rejects spaces in filenames.
#
# All three install functions share the same contract:
#   • Only write when the destination is **absent** — user files are never clobbered.
#   • Return (dest_path, status) where status ∈ {installed, skipped, no_asset, dry_run}.

_WHEEL_ART_ASSETS: dict[str, str] = {
    "Favorites":       "wheel_art_Favorites.png",
    "Most Played":     "wheel_art_Most_Played.png",
    "Recently Played": "wheel_art_Recently_Played.png",
    "Recompiled":      "wheel_art_Recompiled.png",
}

# System background image — displayed behind the game list while browsing.
# HyperSpin path: Media\<SystemName>\Images\Backgrounds\<SystemName>.png
_BACKGROUND_ASSETS: dict[str, str] = {
    "Favorites":       "bg_Favorites.png",
    "Most Played":     "bg_Most_Played.png",
    "Recently Played": "bg_Recently_Played.png",
    "Recompiled":      "bg_Recompiled.png",
}

# Background music — plays while the user browses the wheel (active browsing,
# not attract-mode idle).  HyperSpin path: Media\Main Menu\Sound\<SystemName>.*
# (extension preserved from the source file — HyperSpin accepts .mp3 and .wav)
_MUSIC_ASSETS: dict[str, str] = {
    "Favorites":       "music_Favorites.mp3",
    "Most Played":     "music_Most_Played.mp3",
    "Recently Played": "music_Recently_Played.mp3",
    "Recompiled":      "music_Recompiled.mp3",
}

# Attract-mode video — static-frame MP4 containing the background image and
# looped music at a multiple of the music duration.  HyperSpin plays this
# video for the system's slot during attract-mode rotation on the Main Menu,
# then advances to the next system when playback ends.
# HyperSpin path: Media\Main Menu\Video\<SystemName>.mp4
# Durations: 120 s each (4x the 30 s bundled music track), all four wheels.
# Must stay H.264 Main Profile / Level 4.0 / <=1920x1080 / no B-frames —
# Windows 7's Adobe AIR runtime can't decode High Profile or Level 5.0+
# (video silently drops while audio keeps playing); separately, B-frames at
# this video's low 2fps force a multi-frame decoder reorder buffer that
# delays the first displayed frame by a second or more, even when the
# profile/level are otherwise compatible. See docs/synthetic-wheel-media.md's
# "Required video format" section.
_VIDEO_ASSETS: dict[str, str] = {
    "Favorites":       "video_Favorites.mp4",
    "Most Played":     "video_Most_Played.mp4",
    "Recently Played": "video_Recently_Played.mp4",
    "Recompiled":      "video_Recompiled.mp4",
}

# HyperSpin theme zip — controls where HyperSpin renders the video slot when
# the system is selected on the Main Menu.
# Without a theme zip HyperSpin may not show the attract-mode video at all.
#
# Design: zip contains only Theme.xml (no Info.txt, no SWF files) — exact
# structure of the reference Favorites.zip provided by the cabinet owner.
# The <video> element is full-screen: w="1024" h="768" x="512" y="384"
# with forceaspect="both", which stretches the video to fill the box (the
# bundled videos are 16:9, the box's shape on a 16:9 screen).
#
# HyperSpin path: Media\Main Menu\Themes\<SystemName>.zip
_THEME_ASSETS: dict[str, str] = {
    "Favorites":       "theme_Favorites.zip",
    "Most Played":     "theme_Most_Played.zip",
    "Recently Played": "theme_Recently_Played.zip",
    "Recompiled":      "theme_Recompiled.zip",
}

# Navigate sound — plays on every left/right cursor move while browsing the
# game list inside a synthetic wheel.
# HyperSpin path: Media\<SystemName>\Sound\Wheel Click.mp3
# (per-system Sound folder, not Media\Main Menu\Sound which is for the top-level
# wheel browsing music — a separate HyperSpin concept).
_NAVIGATE_SOUND_ASSETS: dict[str, str] = {
    "Favorites":       "navigate_sound.mp3",
    "Most Played":     "navigate_sound.mp3",
    "Recently Played": "navigate_sound.mp3",
    "Recompiled":      "navigate_sound.mp3",
}


# The formats a wheel's own file can have in each place (HyperSpin plays
# <name>.flv before <name>.mp4, and shows a .swf for a picture, video or theme).
_WHEEL_ART_FORMATS = (".png", ".swf")
_PICTURE_FORMATS = (".png", ".jpg", ".jpeg", ".swf")
_VIDEO_FORMATS = (".mp4", ".flv", ".swf", ".png", ".jpg")
_SOUND_FORMATS = (".mp3", ".wav")
_THEME_FORMATS = (".zip", ".swf")


def _install_asset(
    src: Path,
    dest: Path,
    dry_run: bool,
    formats: Collection[str] = (),
) -> tuple[Optional[Path], str]:
    """Copy *src* to *dest*.  Shared by all bundled-asset installers.

    A file that is there stays, and ``(that file, "skipped")`` comes back:
    *dest* itself, or its name with one of the other *formats* HyperSpin shows
    in that place (a ``.flv`` beside the ``.mp4``, a ``.jpg`` background).

    Dry-run behavior: never writes; returns ``"dry_run"`` when the file
    would be installed.
    """
    for there in (dest, *(dest.with_name(dest.stem + ext) for ext in formats)):
        if there.exists() or there.is_symlink():
            return there, "skipped"
    if dry_run:
        return dest, "dry_run"
    dest.parent.mkdir(parents=True, exist_ok=True)
    copy_media(src, dest)
    return dest, "installed"


def _resolve_asset(
    registry: dict[str, str],
    system_name: str,
) -> Optional[Path]:
    """Return the bundled asset (see :func:`find_media`), or None if not registered."""
    filename = registry.get(system_name)
    return find_media(filename) if filename else None


def install_system_wheel_art(
    hyperspin_dir: Path,
    system_name: str,
    *,
    dry_run: bool = False,
) -> tuple[Optional[Path], str]:
    """Copy the bundled Main Menu wheel art for *system_name* to HyperSpin.

    Destination::

        <hyperspin_dir>/Media/Main Menu/Images/Wheel/<system_name>.png

    A picture that is there is never replaced.

    Returns ``(dest_path, status)`` where *status* ∈
    ``{"installed", "skipped", "no_asset", "dry_run"}``.
    """
    src = _resolve_asset(_WHEEL_ART_ASSETS, system_name)
    if src is None:
        return None, "no_asset"
    dest = hyperspin_dir / "Media" / "Main Menu" / "Images" / "Wheel" / f"{system_name}.png"
    return _install_asset(src, dest, dry_run, _WHEEL_ART_FORMATS)


def _toolkit_art(hyperspin_dir: Path, system_name: str, helper) -> "tuple[Optional[Path], Path]":
    """The bundled logo for an `install-tools` helper (None if there's none) and
    where it goes: ``<hyperspin_dir>/Media/<system>/Images/Wheel/<name>.png``."""
    dest = hyperspin_dir / "Media" / system_name / "Images" / "Wheel" / f"{helper.name}.png"
    return find_media(f"toolkit_{helper.key}.png"), dest


def install_toolkit_wheel_art(hyperspin_dir: Path, system_name: str, helper) -> "tuple[Optional[Path], str]":
    """Copy a helper's bundled wheel logo to the wheel it was added to.

    Art already there is kept (the wheel may have its own).  Returns
    ``(dest, status)`` with *status* ``"installed"``, ``"skipped"`` or
    ``"no_asset"``.
    """
    src, dest = _toolkit_art(hyperspin_dir, system_name, helper)
    if src is None:
        return None, "no_asset"
    return _install_asset(src, dest, dry_run=False)


def remove_toolkit_wheel_art(hyperspin_dir: Path, system_name: str, helper, *, apply: bool) -> Optional[Path]:
    """The helper's wheel logo, removed when *apply*, if it's still SpinDoctor's.

    Only a file byte for byte the same as the bundled logo goes; art someone
    replaced it with stays.  Returns the path it removed (or would), else None.
    """
    src, dest = _toolkit_art(hyperspin_dir, system_name, helper)
    try:
        if src is None or not dest.is_file() or dest.read_bytes() != read_media(src):
            return None
        if apply:
            dest.unlink()
    except OSError:
        return None
    return dest


def _toolkit_video(hyperspin_dir: Path, system_name: str, name: str, asset: str) -> "tuple[Optional[Path], Path]":
    """A bundled Toolkit video (None if there's none) and where it goes:
    ``<hyperspin_dir>/Media/<system>/Video/<name>.mp4``."""
    dest = hyperspin_dir / "Media" / system_name / "Video" / f"{name}.mp4"
    return find_media(asset), dest


def _install_toolkit_video(src: "Optional[Path]", dest: Path) -> "tuple[Optional[Path], str]":
    if src is None:
        return None, "no_asset"
    # A still or an .flv means the wheel has its own, too.
    return _install_asset(src, dest, False, _VIDEO_FORMATS)


def _remove_toolkit_video(src: "Optional[Path]", dest: Path, *, apply: bool) -> Optional[Path]:
    try:
        if src is None or not dest.is_file():
            return None
        video = read_media(src)
        if dest.stat().st_size != len(video) or dest.read_bytes() != video:
            return None
        if apply:
            dest.unlink()
    except OSError:
        return None
    return dest


def install_toolkit_video(hyperspin_dir: Path, system_name: str, helper) -> "tuple[Optional[Path], str]":
    """Copy a helper's bundled video to the wheel it was added to.

    A video or still already there for the entry is kept.  Returns
    ``(dest, status)`` like :func:`install_toolkit_wheel_art`.
    """
    return _install_toolkit_video(
        *_toolkit_video(hyperspin_dir, system_name, helper.name, f"toolkit_{helper.key}.mp4"))


def remove_toolkit_video(hyperspin_dir: Path, system_name: str, helper, *, apply: bool) -> Optional[Path]:
    """The helper's video, removed when *apply*, if it's still SpinDoctor's
    byte for byte.  Returns the path it removed (or would), else None."""
    return _remove_toolkit_video(
        *_toolkit_video(hyperspin_dir, system_name, helper.name, f"toolkit_{helper.key}.mp4"), apply=apply)


def _toolkit_menu_video(hyperspin_dir: Path, system_name: str) -> "tuple[Optional[Path], Path]":
    # The video says TOOLKIT, so it's only for a wheel with that name.
    src, dest = _toolkit_video(hyperspin_dir, "Main Menu", system_name, "video_Toolkit.mp4")
    return (src if system_name.casefold() == "toolkit" else None), dest


def install_toolkit_menu_video(hyperspin_dir: Path, system_name: str) -> "tuple[Optional[Path], str]":
    """Copy the main menu's video for the Toolkit wheel, unless it has one."""
    return _install_toolkit_video(*_toolkit_menu_video(hyperspin_dir, system_name))


def remove_toolkit_menu_video(hyperspin_dir: Path, system_name: str, *, apply: bool) -> Optional[Path]:
    """The Toolkit wheel's main menu video, removed when *apply*, if it's still SpinDoctor's."""
    return _remove_toolkit_video(*_toolkit_menu_video(hyperspin_dir, system_name), apply=apply)


def install_system_background(
    hyperspin_dir: Path,
    system_name: str,
    *,
    dry_run: bool = False,
) -> tuple[Optional[Path], str]:
    """Copy the bundled background image for *system_name* to HyperSpin.

    Destination::

        <hyperspin_dir>/Media/Main Menu/Images/Backgrounds/<system_name>.png

    HyperSpin reads system-level attract-mode media from ``Media/Main Menu/``
    regardless of which system is being displayed.  This is the same directory
    as the wheel art (``Images/Wheel/``) — all system-tile assets live here.

    One that is there is never replaced.

    Returns ``(dest_path, status)`` where *status* ∈
    ``{"installed", "skipped", "no_asset", "dry_run"}``.
    """
    src = _resolve_asset(_BACKGROUND_ASSETS, system_name)
    if src is None:
        return None, "no_asset"
    dest = (
        hyperspin_dir / "Media" / "Main Menu"
        / "Images" / "Backgrounds" / f"{system_name}.png"
    )
    return _install_asset(src, dest, dry_run, _PICTURE_FORMATS)


def install_system_music(
    hyperspin_dir: Path,
    system_name: str,
    *,
    dry_run: bool = False,
) -> tuple[Optional[Path], str]:
    """Copy the bundled background music for *system_name* to HyperSpin.

    Destination::

        <hyperspin_dir>/Media/Main Menu/Sound/<system_name><ext>

    where *ext* is the source file's extension (.mp3 or .wav).  HyperSpin reads
    active-browsing audio from ``Media/Main Menu/Sound/`` — this plays while the
    user is scrolling through systems on the main menu, distinct from the
    attract-mode audio carried by the MP4 video.

    One that is there is never replaced.

    Returns ``(dest_path, status)`` where *status* ∈
    ``{"installed", "skipped", "no_asset", "dry_run"}``.
    """
    src = _resolve_asset(_MUSIC_ASSETS, system_name)
    if src is None:
        return None, "no_asset"
    dest = hyperspin_dir / "Media" / "Main Menu" / "Sound" / f"{system_name}{src.suffix}"
    return _install_asset(src, dest, dry_run, _SOUND_FORMATS)


def install_system_video(
    hyperspin_dir: Path,
    system_name: str,
    *,
    dry_run: bool = False,
) -> tuple[Optional[Path], str]:
    """Copy the bundled attract-mode video for *system_name* to HyperSpin.

    Destination::

        <hyperspin_dir>/Media/Main Menu/Video/<system_name>.mp4

    The video is a static-frame MP4 (background image + looped music) whose
    duration is a multiple of the bundled music track.  HyperSpin plays it
    during attract-mode rotation and advances to the next system when it
    ends — no global timer configuration required.

    One that is there is never replaced.

    Returns ``(dest_path, status)`` where *status* ∈
    ``{"installed", "skipped", "no_asset", "dry_run"}``.
    """
    src = _resolve_asset(_VIDEO_ASSETS, system_name)
    if src is None:
        return None, "no_asset"
    dest = hyperspin_dir / "Media" / "Main Menu" / "Video" / f"{system_name}.mp4"
    return _install_asset(src, dest, dry_run, _VIDEO_FORMATS)


def install_system_theme(
    hyperspin_dir: Path,
    system_name: str,
    *,
    dry_run: bool = False,
) -> tuple[Optional[Path], str]:
    """Copy the bundled HyperSpin theme zip for *system_name* to HyperSpin.

    Destination::

        <hyperspin_dir>/Media/Main Menu/Themes/<system_name>.zip

    The theme zip contains only ``Theme.xml`` (no ``Info.txt``, no SWF files),
    matching the reference layout provided by the cabinet owner.  The
    ``<video>`` element uses ``w="1024" h="768" x="512" y="384"``
    (full-screen, centered on HyperSpin's 1024×768 canvas) with
    ``forceaspect="both"``, which stretches the video to fill the box: the
    bundled videos are 16:9, the box's shape on a 16:9 screen.  Without a
    theme zip HyperSpin may not play the
    attract-mode audio/video for the system at all.

    One that is there is never replaced.

    Returns ``(dest_path, status)`` where *status* ∈
    ``{"installed", "skipped", "no_asset", "dry_run"}``.
    """
    src = _resolve_asset(_THEME_ASSETS, system_name)
    if src is None:
        return None, "no_asset"
    dest = hyperspin_dir / "Media" / "Main Menu" / "Themes" / f"{system_name}.zip"
    return _install_asset(src, dest, dry_run, _THEME_FORMATS)


def install_system_navigate_sound(
    hyperspin_dir: Path,
    system_name: str,
    *,
    dry_run: bool = False,
) -> tuple[Optional[Path], str]:
    """Copy the bundled navigate sound for *system_name* to HyperSpin.

    Destination::

        <hyperspin_dir>/Media/<system_name>/Sound/Wheel Click.mp3

    HyperSpin plays this file on every left/right cursor move while the user
    browses the game list inside the wheel.  Unlike ``install_system_music``
    (which targets ``Media\\Main Menu\\Sound\\`` for top-level wheel browsing),
    this file lives inside the per-system ``Sound/`` folder.

    Returns ``(dest_path, status)`` where *status* ∈
    ``{"installed", "skipped", "no_asset", "dry_run"}``.
    """
    src = _resolve_asset(_NAVIGATE_SOUND_ASSETS, system_name)
    if src is None:
        return None, "no_asset"
    dest = hyperspin_dir / "Media" / system_name / "Sound" / "Wheel Click.mp3"
    return _install_asset(src, dest, dry_run, _SOUND_FORMATS)


def install_bundled_system_assets(
    hyperspin_dir: Path,
    system_name: str,
    *,
    dry_run: bool = False,
    only: Optional[Collection[str]] = None,
) -> dict[str, tuple[Optional[Path], str]]:
    """Install all bundled media assets for *system_name* in one call.

    Runs :func:`install_system_wheel_art`, :func:`install_system_background`,
    :func:`install_system_music`, :func:`install_system_video`, and
    :func:`install_system_theme` and returns their results keyed by asset type
    so callers can report each outcome individually.

    Only what is missing is installed; the files that are there stay.

    Return value::

        {
            "wheel_art":      (Path | None, status),
            "background":     (Path | None, status),
            "music":          (Path | None, status),
            "video":          (Path | None, status),
            "theme":          (Path | None, status),
            "navigate_sound": (Path | None, status),
        }

    Each *status* ∈ ``{"installed", "skipped", "no_asset", "dry_run"}``.

    *only* limits the run to those asset keys; the others are left out of
    the result.
    """
    installers = (
        ("wheel_art",      install_system_wheel_art),
        ("background",     install_system_background),
        ("music",          install_system_music),
        ("video",          install_system_video),
        ("theme",          install_system_theme),
        ("navigate_sound", install_system_navigate_sound),
    )
    return {
        key: install(hyperspin_dir, system_name, dry_run=dry_run)
        for key, install in installers
        if only is None or key in only
    }


# ─── Blank-theme filler ───────────────────────────────────────────────────────

_VIDEO_EXTS: frozenset[str] = frozenset({".mp4", ".avi", ".flv", ".mkv"})


def _database_game_names(hyperspin_dir: Path, system_name: str) -> Optional[set]:
    """The casefolded media stems in *system_name*'s HyperSpin database, or
    None when there's no database or it can't be read."""
    from .database import find_database, load_database
    from .genmedia import media_stem
    from .rl_rom_paths import _raw_game_names

    databases = hyperspin_dir / "Databases"
    if find_database(system_name, databases) is None:
        return None
    try:
        raw = _raw_game_names(system_name, databases)
        names = {media_stem(raw.get(name, name)).casefold()
                 for name in load_database(system_name, databases).games()}
    except (OSError, ValueError):
        return None
    return names


#: What a Video folder can hold for a game, in the order one is picked for
#: the shape of a wheel's default theme: HyperSpin plays a game's ``.flv``
#: when it has an ``.mp4`` too, and shows a ``.png`` still in the video box
#: when a game has no video.
_WHEEL_MEDIA_ORDER = (".flv", ".mp4", ".avi", ".mkv", ".png")


def _plain_theme(
    template: bytes,
    box: "Optional[video_box.VideoBox]",
    made: "dict[tuple[float, float], bytes]",
) -> bytes:
    """The plain theme zip with the video box *box*: *template* itself (the
    bundled zip) when there's no box or it is the whole canvas.  *made*
    keeps the copies already made, one per box."""
    if box is None or box.whole:
        return template
    key = (box.w, box.h)
    if key not in made:
        made[key] = video_box.theme_with_box(template, box) or template
    return made[key]


def _existing_plain_theme(dest: Path, template: bytes) -> "Optional[bytes]":
    """*dest*'s bytes when it is a plain theme an earlier ``theme-fill``
    wrote (:func:`video_box.is_plain_theme`); None for any other theme.
    A zip much bigger than the plain one (a real theme, with pictures)
    isn't read."""
    try:
        if dest.stat().st_size > len(template) + 4096:
            return None
        data = dest.read_bytes()
    except OSError:
        return None
    return data if video_box.is_plain_theme(data, template) else None


def _write_plain_theme(src: Path, template: bytes, data: bytes, dest: Path) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    if data == template:
        shutil.copy2(src, dest)
    else:
        atomic_write_bytes(dest, data)


def fill_missing_themes(
    hyperspin_dir: Path,
    system_name: str,
    *,
    dry_run: bool = False,
    screen: "Optional[tuple[int, int]]" = None,
    refit: bool = False,
    boxes: "Optional[dict[str, video_box.VideoBox]]" = None,
) -> dict[str, str]:
    """Install a blank theme zip for every game that has a video but no theme.

    Walks ``Media/<system_name>/Video/`` for files with a recognized video
    extension, then checks ``Media/<system_name>/Themes/<game>.zip``.  When
    the zip is absent the bundled ``assets/theme_blank.zip`` is written in
    its place so HyperSpin plays the video with no other decoration.  Its
    video box is sized to the video's shape on HyperSpin's screen: the
    largest box of that shape on the 1024x768 canvas, centered, with
    ``forceaspect="both"`` (:mod:`video_box`), so a 4:3 video on a 16:9
    screen plays 4:3 with dark sides instead of a third too wide.  *screen*
    is ``(width, height)``; None reads ``[Resolution]`` from HyperSpin's
    ``Settings\\Settings.ini``.  When the screen or the video's size isn't
    known (AVI, MKV) the box is the whole canvas, the bundled zip as it is.
    Existing theme zips are never touched, except with *refit*: a plain
    theme an earlier ``theme-fill`` wrote (the bundled zip, or a copy with
    another box) whose box isn't its video's shape is written again.  Only
    videos of games in the wheel's database count: a Video folder also
    holds other files (an ``.alt`` copy, a "(cine theme)" video) that
    HyperSpin never asks a theme for.  With no readable database every
    video counts, as before.  *boxes*, when given, gets the
    :class:`video_box.VideoBox` of each theme written (or to be written).

    Returns a mapping of ``{game_name: status}`` where *status* is one of:

    * ``"installed"`` — blank theme zip written.
    * ``"skipped"`` — theme zip already exists (with *refit*: and isn't a
      plain theme, or its box is already right or the video can't be read).
    * ``"dry_run"`` — would install but *dry_run* is True.
    * ``"refitted"`` / ``"dry_run_refit"`` — a plain theme's box or look was
      (would be) updated.
    * ``"no_asset"`` — ``theme_blank.zip`` is missing from the package.
    * ``"not_a_game"`` — the video's name isn't a game in the database.
    """
    src = Path(__file__).parent / "assets" / "theme_blank.zip"
    if not src.exists():
        video_dir = hyperspin_dir / "Media" / system_name / "Video"
        return {
            p.stem: "no_asset"
            for p in sorted(video_dir.iterdir())
            if p.suffix.lower() in _VIDEO_EXTS
        } if video_dir.is_dir() else {}

    video_dir = hyperspin_dir / "Media" / system_name / "Video"
    themes_dir = hyperspin_dir / "Media" / system_name / "Themes"
    if not video_dir.is_dir():
        return {}

    if screen is None:
        screen = video_box.screen_size(hyperspin_dir)
    template = src.read_bytes()
    made: "dict[tuple[float, float], bytes]" = {}
    games = _database_game_names(hyperspin_dir, system_name)
    results: dict[str, str] = {}
    # One video per game, the one HyperSpin plays (an .flv before an .mp4),
    # so its box is the one the theme gets.
    rank = {ext: n for n, ext in enumerate(_WHEEL_MEDIA_ORDER)}
    picked: "dict[str, Path]" = {}
    for video_file in sorted(video_dir.iterdir()):
        ext = video_file.suffix.lower()
        if ext not in _VIDEO_EXTS:
            continue
        have = picked.get(video_file.stem)
        if have is None or rank[ext] < rank[have.suffix.lower()]:
            picked[video_file.stem] = video_file
    for game_name, video_file in picked.items():
        dest = themes_dir / f"{game_name}.zip"
        if games is not None and game_name.casefold() not in games:
            results[game_name] = "not_a_game"
            continue
        old = None
        if dest.exists():
            old = _existing_plain_theme(dest, template) if refit else None
            if old is None:
                results[game_name] = "skipped"
                continue
        box = video_box.box_for(video_box.media_shape(video_file, system_name), screen)
        data = _plain_theme(template, box, made)
        if old is not None and (box is None or video_box.same_theme(data, old)):
            results[game_name] = "skipped"
            continue
        if boxes is not None and box is not None:
            boxes[game_name] = box
        if dry_run:
            results[game_name] = "dry_run" if old is None else "dry_run_refit"
            continue
        _write_plain_theme(src, template, data, dest)
        results[game_name] = "installed" if old is None else "refitted"
    return results


def _wheel_media(hyperspin_dir: Path, system_name: str) -> "list[Path]":
    """One video or still per game in ``Media/<system_name>/Video`` (a
    video before a ``.png``), only games in the wheel's database when it
    can be read."""
    folder = hyperspin_dir / "Media" / system_name / "Video"
    picked: "dict[str, Path]" = {}
    try:
        files = sorted(folder.iterdir())
    except OSError:
        return []
    rank = {ext: n for n, ext in enumerate(_WHEEL_MEDIA_ORDER)}
    for path in files:
        ext = path.suffix.lower()
        if ext not in rank or not path.is_file():
            continue
        key = path.stem.casefold()
        if key not in picked or rank[ext] < rank[picked[key].suffix.lower()]:
            picked[key] = path
    games = _database_game_names(hyperspin_dir, system_name)
    return [p for key, p in picked.items() if games is None or key in games]


def fill_default_theme(
    hyperspin_dir: Path,
    system_name: str,
    *,
    dry_run: bool = False,
    screen: "Optional[tuple[int, int]]" = None,
    refit: bool = False,
    boxes: "Optional[dict[str, video_box.VideoBox]]" = None,
) -> str:
    """Install a blank console-level ``default.zip`` theme when one is absent.

    Scans ``Media/<system_name>/Themes/`` for ``default.zip`` and, when it is
    missing, writes the bundled ``assets/theme_blank.zip`` into place.  HyperSpin
    falls back to ``default.zip`` for any game in the system that has no theme of
    its own, so this gives the whole console a video/background theme in one
    file instead of one zip per game.  Its video box is sized, as in
    :func:`fill_missing_themes`, to the shape most of the wheel's videos and
    stills share (up to :data:`video_box.WHEEL_SAMPLE` read); the whole
    canvas when the wheel has none yet or the screen isn't known.  An
    existing ``default.zip`` is never overwritten, except with *refit* when
    it is a plain theme an earlier ``theme-fill`` wrote.  *boxes*, when
    given, gets ``{"default": VideoBox}``.

    Complements :func:`fill_missing_themes`, which writes a per-game
    ``<game>.zip`` for every video.

    Returns one of:

    * ``"installed"`` — blank ``default.zip`` written.
    * ``"skipped"`` — ``default.zip`` already exists.
    * ``"dry_run"`` — would install but *dry_run* is True.
    * ``"refitted"`` / ``"dry_run_refit"`` — a plain ``default.zip``'s box or
      look was (would be) updated.
    * ``"no_asset"`` — ``theme_blank.zip`` is missing from the package.
    """
    dest = hyperspin_dir / "Media" / system_name / "Themes" / "default.zip"
    if dest.exists() and not refit:
        return "skipped"
    src = Path(__file__).parent / "assets" / "theme_blank.zip"
    if not src.exists():
        return "skipped" if dest.exists() else "no_asset"
    template = src.read_bytes()
    old = None
    if dest.exists():
        old = _existing_plain_theme(dest, template)
        if old is None:
            return "skipped"
    if screen is None:
        screen = video_box.screen_size(hyperspin_dir)
    box = None
    if screen:
        shape, read = video_box.wheel_shape(_wheel_media(hyperspin_dir, system_name), system_name)
        box = video_box.box_for(shape, screen, read)
    data = _plain_theme(template, box, {})
    if old is not None and (box is None or video_box.same_theme(data, old)):
        return "skipped"
    if boxes is not None and box is not None:
        boxes["default"] = box
    if dry_run:
        return "dry_run" if old is None else "dry_run_refit"
    _write_plain_theme(src, template, data, dest)
    return "installed" if old is None else "refitted"


# ─── HyperSpin Main Menu XML ──────────────────────────────────────────────────

def _read_main_menu_entries(path: Path) -> list[tuple[str, dict]]:
    """Return ``(name, attributes)`` for each <game> in Main Menu.xml (or []).

    The attributes are everything but ``name`` (``enabled="False"`` on a
    hidden wheel, ``exe="true"`` on a Search entry), so a rewrite can put
    them back.  A legacy ``<enabled>No</enabled>`` child from older
    SpinDoctor builds comes back as ``enabled="False"``, the form HyperSpin
    reads on the Main Menu.

    Raises :class:`~spindoctor.database.DatabaseParseError` for a file that
    can't be parsed (a ``&`` typed into it by hand is enough): taken as an
    empty menu, its next writer would replace every wheel on it.
    """
    from .database import DatabaseParseError

    if not path.exists():
        return []
    try:
        tree = ET.parse(path)
    except ET.ParseError as exc:
        raise DatabaseParseError(f"Failed to parse {path}: {exc}") from exc
    entries: list[tuple[str, dict]] = []
    for g in tree.getroot().findall("game"):
        name = (g.get("name") or "").strip()
        if not name:
            continue
        attrs = {k: v for k, v in g.attrib.items() if k != "name"}
        legacy = g.find("enabled")
        if ("enabled" not in attrs and legacy is not None
                and (legacy.text or "").strip().lower() in ("no", "false", "0", "off")):
            attrs["enabled"] = "False"
        entries.append((name, attrs))
    return entries


def _read_main_menu_systems(path: Path) -> list[str]:
    """Return current <game name="..."/> entries from Main Menu.xml (or [])."""
    return [name for name, _attrs in _read_main_menu_entries(path)]


def plan_hs_main_menu(
    systems: list[str],
    config: Config,
    output_base: Optional[Path] = None,
) -> tuple[list[str], list[str], dict[str, dict]]:
    """``(wheels, dropped, attributes)`` that :func:`generate_hs_main_menu` would write.

    *dropped* are the wheels the menu lists now and won't any more.  A staging
    folder with no Main Menu of its own starts from the live one.
    """
    from .database import HyperspinDatabase

    source = _main_menu_path(config, output_base)
    if output_base is not None and not source.exists():
        source = _main_menu_path(config)
    existing = _read_main_menu_entries(source)

    # Synthetic wheels are excluded from generate-config's systems list
    # (SKIP_GENERATE_CONFIG) but must not be dropped from Main Menu.xml.
    # "Main Menu" is in SKIP_GENERATE_CONFIG but is never an entry in its
    # own XML, so we exclude it from the preserve set.
    _preserve = SKIP_GENERATE_CONFIG - {"Main Menu"}

    # "mame" on the menu is the MAME folder's wheel: HyperSpin and Windows
    # don't tell capitals apart.  One with exe="true" starts a program, such as
    # Search: it has no database or game folder to find.
    keep = {s.lower() for s in systems} | {s.lower() for s in _preserve} | {
        s.lower() for s, attrs in existing if attrs.get("exe", "").strip().lower() == "true"}
    ordered = [s for s, _attrs in existing if s.lower() in keep]
    dropped = [s for s, _attrs in existing if s.lower() not in keep]
    # A wheel commented out in the file is off the menu on purpose.
    menu_file = HyperspinDatabase("Main Menu", source, enabled_as_attribute=True)
    listed = {s.lower() for s in ordered} | {s.lower() for s in menu_file.commented_out_names()}
    ordered += [s for s in systems if s.lower() not in listed]
    return ordered, dropped, dict(existing)


def generate_hs_main_menu(
    systems: list[str],
    config: Config,
    output_base: Optional[Path] = None,
    *,
    backup: bool = True,
) -> Path:
    """Sync Databases/Main Menu/Main Menu.xml to match *systems*, the whole cabinet's.

    For one system use :func:`upsert_main_menu_system`: this drops the others.

    Preserves the existing wheel order when the file already exists:
    - entries still present in *systems* keep their current positions
    - newly-discovered systems are appended at the end (in the order
      they appear in *systems*, which is typically alphabetical)
    - entries no longer in *systems* are dropped

    Synthetic wheels (Favorites, Recently Played, Most Played) that are
    already in the XML are always preserved, even though they are not
    included in the *systems* list passed by generate-config (those
    systems are managed by fav/recent/stats rebuild, not by generate-config).
    Without this, generate-config would silently remove them on every run.

    When the file doesn't exist yet the order of *systems* is used as-is.
    The file is written by :func:`spindoctor.mainmenu.save_main_menu`, which
    keeps everything else in it and backs it up (*backup*: off when the caller
    did).
    """
    ordered, dropped, _listed = plan_hs_main_menu(systems, config, output_base)
    menu = load_main_menu(config, output_base)
    menu.entries = [e for e in menu.entries if e.system not in dropped]
    for name in ordered:
        add_system(menu, name)
    return save_main_menu(menu, config, output_base, backup=backup)


def upsert_main_menu_system(
    system_name: str,
    config: Config,
    output_base: Optional[Path] = None,
    *,
    backup: bool = True,
) -> tuple[Path, bool]:
    """Add *system_name* to Main Menu.xml without disturbing other entries.

    Returns ``(path, added)`` where ``added`` is False if the system was
    already listed, in any capitals.  The new one goes last, and
    :func:`spindoctor.mainmenu.save_main_menu` keeps everything else in the
    file (header, comments, maker, year, hidden wheels) and backs it up
    (*backup*: off when the caller did).

    With *output_base*, a staging folder with no Main Menu of its own yet
    starts from the live one, so the staged file lists every wheel, not just
    this one.  When the system is already listed, nothing is written and the
    file that lists it is returned.
    """
    menu = load_main_menu(config, output_base)
    if not add_system(menu, system_name):
        return menu.xml_path, False
    return save_main_menu(menu, config, output_base, backup=backup), True


# ─── System database stubs ────────────────────────────────────────────────────

def generate_system_db_stubs(
    systems: list[str],
    config: Config,
    output_base: Optional[Path] = None,
) -> list[Path]:
    """Create empty database XMLs for systems that don't have one yet."""
    from .database import HyperspinDatabase

    created = []
    db_base = output_base / "Databases" if output_base else config.databases_dir

    for sys_name in systems:
        xml_path = db_base / sys_name / f"{sys_name}.xml"
        if xml_path.exists():
            continue
        xml_path.parent.mkdir(parents=True, exist_ok=True)
        db = HyperspinDatabase(sys_name, xml_path)
        db.load()
        db.save(backup=False)
        created.append(xml_path)

    return created


# ─── PCLauncher per-game INIs ─────────────────────────────────────────────────

# Characters Windows forbids in filenames.
from ._utils import win_safe_stem as _win_safe_stem

# Lowercase stem-prefixes of programs that are never the game itself, and
# what each is: Inno Setup's ``unins000.exe``, ``setup.exe``, the Visual C++,
# DirectX and .NET installers games bring along, crash handlers.
# ``spindoctor test`` and ``generate-media record`` never launch a PCLauncher
# entry whose program is one (:mod:`spindoctor.not_games`).
NOT_GAME_PROGRAMS: dict[str, str] = {
    "unins": "an uninstaller", "uninst": "an uninstaller",
    "setup": "an installer", "install": "an installer",
    "vc_redist": "a runtime installer", "vcredist": "a runtime installer",
    "dxsetup": "a runtime installer", "dxwebsetup": "a runtime installer",
    "directx": "a runtime installer", "dotnet": "a runtime installer",
    "redist": "a runtime installer", "_commonredist": "a runtime installer",
    "crashpad": "a crash handler", "crashreport": "a crash handler",
    "unitycrashhandler": "a crash handler",
}

# Lowercase stem-prefixes that identify non-game executables (uninstallers,
# setup helpers, redistributables, etc.).  Used by list_exe_candidates and
# _pick_best_exe to separate "recommended" launches from noise: the programs
# above, and helpers that aren't the game but may start it or run beside it.
_EXE_EXCLUSION_PREFIXES: tuple[str, ...] = tuple(NOT_GAME_PROGRAMS) + (
    "helper", "updater", "cef",
    # NW.js / Electron runtimes bundle chromedriver alongside the real launcher
    "chromedriver", "nwjc", "nacl_irt",
)


# Words that mark such a program wherever they stand in its name: "KeyConfig.exe",
# "Rocket Knight-Uninstall.exe", "activation.exe"; cmdow hides a batch file's window.
_HELPER_WORDS = frozenset((
    "activation", "cfg", "cmdow", "config", "configuration", "editor", "install", "installer",
    "keyconfig", "patcher", "settings", "setup", "uninstall", "uninstaller", "updater",
))


def _name_words(name: str) -> set[str]:
    """``"KeyConfig_x64"`` → ``{"key", "config", "x"}``."""
    return {w.lower() for w in re.findall(r"[A-Z]?[a-z]+|[A-Z]+(?![a-z])", name)}


def is_helper_program(stem: str, title: str = "") -> bool:
    """True for a program in a game's folder that isn't the game, by its name.

    A word that is in the game's *title* too doesn't count ("Level Editor Quest").
    """
    return (stem.lower().startswith(_EXE_EXCLUSION_PREFIXES)
            or bool((_name_words(stem) & _HELPER_WORDS) - _name_words(title)))


def _pclauncher_ini_text(game_name: str, executable) -> str:
    """Render the PCLauncher per-game INI body for *game_name* pointing at *executable*.

    PCLauncher.ahk looks up ``[<game_name>]`` sections and reads ``Application=``.
    *executable* may be any path-like (str, Path, PureWindowsPath).  We
    leave the path string verbatim so Windows-style paths produced from a
    macOS/Linux dev box (or vice-versa) round-trip without mangling.
    """
    return (
        f"[{game_name}]\n"
        f"Application={executable}\n"
        f"WorkingFolder={executable.parent}\n"
    )


def list_exe_candidates(game_dir: Path, title_hint: str = "") -> list:
    """Return .exe/.ahk/.bat files in *game_dir* and every subdirectory, recommended first.

    Sort priority (ascending = better):
    1. File type: non-excluded .exe → .ahk → .bat → excluded .exe.
    2. Depth relative to *game_dir* — shallower files first (0 = top-level).
    3. Stem similarity to *title_hint* — exact match, partial match, no match.
    4. File name alphabetically.
    """
    if not game_dir.is_dir():
        return []
    hint_norm = re.sub(r"[^a-z0-9]", "", title_hint.lower())

    def _sort_key(p: Path) -> tuple:
        ext = p.suffix.lower()
        is_excluded_exe = ext == ".exe" and is_helper_program(p.stem, title_hint)
        if ext == ".exe" and not is_excluded_exe:
            type_rank = 0
        elif ext == ".ahk":
            type_rank = 1
        elif ext == ".bat":
            type_rank = 2
        else:
            type_rank = 3  # excluded .exe
        depth = len(p.relative_to(game_dir).parts) - 1  # 0 = directly in game_dir
        stem_norm = re.sub(r"[^a-z0-9]", "", p.stem.lower())
        if stem_norm == hint_norm:
            similarity = 0
        elif hint_norm and (stem_norm in hint_norm or hint_norm in stem_norm):
            similarity = 1
        else:
            similarity = 2
        return (type_rank, depth, similarity, p.name.lower())

    candidates: list = []
    for glob in ("*.exe", "*.ahk", "*.bat"):
        candidates.extend(p for p in game_dir.rglob(glob) if p.is_file())
    return sorted(candidates, key=_sort_key)


def _pick_best_exe(game_dir: Path, title_hint: str = "") -> Optional[Path]:
    """Return the most-likely launcher in *game_dir*, or None.

    Delegates to :func:`list_exe_candidates` and returns the first entry
    that is no helper (:func:`is_helper_program`).  For PCLauncher systems that
    use .ahk or .bat launchers the caller should verify the auto-detected
    path makes sense; use --exe / Browse to override when needed.
    """
    for p in list_exe_candidates(game_dir, title_hint):
        if not is_helper_program(p.stem, title_hint):
            return p
    return None


def _resolve_pclauncher_exe(rom_path, title: str):
    """Return the best Application= path for a PC game.

    When *rom_path* is already a ``.exe`` it is returned as-is (preserving
    whatever path type was passed — ``PureWindowsPath``, ``Path``, or ``str``).

    For non-exe ROMs (.lnk, .zip, webcache, …) the function first checks
    whether a game-named subdirectory exists alongside the ROM file (e.g.
    ``PC Games/Hades/`` next to ``PC Games/Hades.lnk``); if so it uses
    :func:`_pick_best_exe` to scan that subdirectory recursively.

    If no game-named subdirectory is found, the parent directory is searched
    *non-recursively* — it is typically a system-level folder (e.g.
    ``PC Games/``) and a recursive scan would cross into sibling game folders.

    Falls back to *rom_path* when no ``.exe`` is found.

    Avoids converting *rom_path* through ``Path()`` when the suffix already
    matches ``.exe`` — that conversion would mangle Windows-style backslash
    paths on macOS/Linux.
    """
    try:
        suffix = rom_path.suffix.lower()      # PurePath / Path
    except AttributeError:
        import os as _os
        suffix = _os.path.splitext(str(rom_path))[1].lower()
    if suffix == ".exe":
        return rom_path

    parent = Path(rom_path).parent
    stem = Path(str(rom_path)).stem

    # Look for a game-named subdirectory first (e.g. "Hades/" next to "Hades.lnk").
    # Scan it recursively — depth-sorted so the main exe rises to the top.
    game_subdir = parent / stem
    if game_subdir.is_dir():
        best = _pick_best_exe(game_subdir, title)
        if best is not None:
            return best

    # Fall back: scan the parent directory non-recursively only.  The parent is
    # usually a system folder; rglob would reach into sibling game directories.
    for p in sorted(parent.glob("*.exe")):
        if p.is_file() and not is_helper_program(p.stem, title):
            return p

    return rom_path


def _with_pclauncher_program(text: str, section: str, new_exe) -> tuple[str, list]:
    """*text* with *new_exe* as the program of ``[section]``, and the changes, as
    :func:`set_pclauncher_keys` gives them. Every other key stays."""
    now = read_pclauncher_section(text, section) or {}
    values: dict = {"Application": str(new_exe)}
    # Without one, PCLauncher starts the program in its own folder.
    if "workingfolder" in now or not now.get("application"):
        values["WorkingFolder"] = str(new_exe.parent)
    return set_pclauncher_keys(text, section, values)


def rewrite_pclauncher_application(
    ini_path: Path, section: str, new_exe: Path,
    backup: Optional[Callable[[Path], object]] = None,
) -> bool:
    """Set ``Application=`` and ``WorkingFolder=`` in *section* of *ini_path*.

    Only those two keys are modified or added; all other keys (``FadeTitle=``,
    etc.) survive verbatim, and so do line endings.  If *section* is not found
    in the file, it is appended.  *backup* gets the file's path before it is
    written.  Returns ``True`` when the file was actually changed, ``False``
    when it was unchanged or missing.
    """
    if not ini_path.exists():
        return False
    text, encoding = _read_windows_text_with_encoding(ini_path)
    text, changes = _with_pclauncher_program(text, section, new_exe)
    if not changes:
        return False
    if backup is not None:
        backup(ini_path)
    atomic_write_bytes(ini_path, text.encode(encoding, errors="surrogateescape"))
    return True


def pclauncher_program_change(ini_path: Path, section: str, rom_path, title: str) -> Optional[tuple[str, str]]:
    """The program *ini_path* has for a game and the one overwriting it sets, or
    None when it stays as it is."""
    if _starts_without_program(ini_path, section):
        return None
    text, _encoding = _read_windows_text_with_encoding(ini_path)
    new_exe = _resolve_pclauncher_exe(rom_path, title)
    if not _with_pclauncher_program(text, section, new_exe)[1]:
        return None
    return (read_pclauncher_section(text, section) or {}).get("application", ""), str(new_exe)


def _starts_without_program(ini_path: Path, section: str) -> bool:
    """True when Steam, Origin, a disc image, or an address such as
    ``steam://...`` starts the game of *ini_path*: a program set there would
    take its place."""
    from .pc_setup import _ADDRESS

    values = read_pclauncher_section(_read_windows_text_with_encoding(ini_path)[0], section) or {}
    program = (values.get("application") or "").strip().strip('"')
    return bool(_ADDRESS.match(program)) or not program and bool(
        values.get("steamid") or values.get("discimage")
        or values.get("origingame", "").lower() not in ("", "false"))


# The per-game keys RocketLauncher's PCLauncher module reads (PCLauncher.ahk
# 2.2.x), in its own spelling.  RocketLauncher reads them through the Windows
# profile API, so case doesn't matter on disk.
PCLAUNCHER_KEYS: tuple[str, ...] = (
    "Application", "AppWaitExe", "DiscImage", "DXWndGame", "DXWndMaximizeWindow",
    "ExitMethod", "FadeTitle", "FadeTitleWaitTillActive", "FadeTitleTimeout",
    "FadeInExitSleep", "HideConsole", "OriginGame", "Parameters",
    "PostLaunch", "PostLaunchParameters", "PostLaunchSleep",
    "PostExit", "PostExitParameters", "PostExitSleep",
    "PreLaunch", "PreLaunchParameters", "PreLaunchMode", "PreLaunchSleep",
    "SteamID", "WorkingFolder",
    "BezelTopOffset", "BezelBottomOffset", "BezelLeftOffset", "BezelRightOffset",
    "BezelFixedResMode", "HideWindowTitleBar", "HideWindowBorder", "HideWindowMenuBar",
    "HideDecoratorsAfterWindowMove", "HideWindowBorderFirst", "Fullscreen",
)

# PCLauncher's ExitMethod values (its CloseProcess label).  Anything else, an
# AppWaitExe method without AppWaitExe, or "WinClose Application" without
# FadeTitle falls back to its default: close the first window the program
# opened.
PCLAUNCHER_EXIT_METHODS: tuple[str, ...] = (
    "InGame", "Process Close AppWaitExe", "WinClose AppWaitExe",
    "Process Close Application", "WinClose Application", "Send Alt+F4",
)


def pclauncher_key(name: str) -> Optional[str]:
    """PCLauncher's spelling of the key *name* (any case), or None."""
    wanted = name.strip().lower()
    for key in PCLAUNCHER_KEYS:
        if key.lower() == wanted:
            return key
    return None


def pclauncher_exit_method(value: str) -> Optional[str]:
    """PCLauncher's spelling of the ExitMethod *value* (any case), or None."""
    wanted = " ".join(value.split()).lower()
    for method in PCLAUNCHER_EXIT_METHODS:
        if method.lower() == wanted:
            return method
    return None


def _ini_section_name(line: str) -> Optional[str]:
    """The section a ``[name]`` header line opens, as the profile API reads it."""
    stripped = line.lstrip("\ufeff").strip()
    if stripped.startswith("[") and "]" in stripped:
        return stripped[1:stripped.rindex("]")].strip()
    return None


# One ``key = value`` line: (everything up to the value, the key, the value).
_INI_KEY_LINE = re.compile(r"^(\s*([^=;\[\s][^=]*?)\s*=\s*)(.*?)\s*$")


def _ini_key_match(line: str):
    body = line.rstrip("\r\n").lstrip("\ufeff")
    if body.lstrip().startswith(";"):
        return None
    return _INI_KEY_LINE.match(body)


def read_pclauncher_section(text: str, section: str) -> Optional[dict]:
    """``{key in lower case: value}`` of the first ``[section]`` in *text*.

    A key's first line wins, as RocketLauncher reads it; ``;`` comment lines
    are skipped.  None when the section isn't there.
    """
    found = in_section = False
    values: dict = {}
    for line in text.splitlines():
        name = _ini_section_name(line)
        if name is not None:
            if in_section:
                break
            in_section = found = name.lower() == section.lower()
            continue
        m = _ini_key_match(line) if in_section else None
        if m:
            values.setdefault(m.group(2).lower(), m.group(3))
    return values if found else None


def set_pclauncher_keys(
    text: str,
    section: str,
    values: dict[str, Optional[str]],
) -> tuple[str, list[tuple[str, Optional[str], Optional[str]]]]:
    """Set or take out keys in ``[section]`` of a PCLauncher INI's *text*.

    *values* maps a key (PCLauncher's spelling) to its new value, or to None
    to take the key out.  A key that is there changes in its own line, the
    key as written and the spacing before the value kept; one taken out goes
    with any later line of it in the section (otherwise RocketLauncher would
    read that one).  A new key goes after the section's last line, before the
    blank lines that end it, and a missing section is added at the end of the
    file.  Every other line, the file's newlines and comments stay as they are.

    Returns ``(new_text, changes)``: ``(key, old, new)`` for each key that
    changes, old or new None when the key isn't, or won't be, there.
    """
    newline = "\r\n" if "\r\n" in text else ("\n" if "\n" in text else "\r\n")
    lines = text.splitlines(keepends=True)
    start = end = None          # the section's header line, and the line after it
    for i, line in enumerate(lines):
        name = _ini_section_name(line)
        if name is None:
            continue
        if start is not None:
            end = i
            break
        if name.lower() == section.lower():
            start = i
    if start is None:
        add = [(key, value) for key, value in values.items() if value is not None]
        if not add:
            return text, []
        prefix, body = text, text.lstrip("\ufeff")
        if body and not body.endswith(("\n", "\r")):
            prefix += newline
        if body.strip():
            prefix += newline
        block = [f"[{section}]"] + [f"{key}={value}" for key, value in add]
        return prefix + newline.join(block) + newline, [(key, None, value) for key, value in add]
    if end is None:
        end = len(lines)

    wanted = {key.lower(): key for key in values}
    seen: set = set()
    changes: list = []
    out = lines[:start + 1]
    for line in lines[start + 1:end]:
        m = _ini_key_match(line)
        lower = m.group(2).lower() if m else None
        if lower not in wanted:
            out.append(line)
            continue
        key = wanted[lower]
        new = values[key]
        if lower in seen:
            if new is not None:
                out.append(line)        # RocketLauncher reads only the first
            continue
        seen.add(lower)
        if new is None:
            changes.append((key, m.group(3), None))
        elif m.group(3) != new:
            changes.append((key, m.group(3), new))
            out.append(m.group(1) + new + line[len(line.rstrip("\r\n")):])
        else:
            out.append(line)
    missing = [(key, value) for key, value in values.items()
               if key.lower() not in seen and value is not None]
    if missing:
        at = len(out)
        while at > start + 1 and not out[at - 1].strip():
            at -= 1
        if not out[at - 1].endswith(("\n", "\r")):
            out[at - 1] += newline
        for offset, (key, value) in enumerate(missing):
            out.insert(at + offset, f"{key}={value}{newline}")
            changes.append((key, None, value))
    out.extend(lines[end:])
    return "".join(out), changes


def _tails_after_system(path: str, system_name: str) -> list[tuple]:
    """What follows each folder of *path* that is named like the system."""
    parts = PureWindowsPath(path).parts
    names = [part.casefold() for part in parts]
    want = [part.casefold() for part in PureWindowsPath(system_name).parts]
    return [parts[i + len(want):] for i in range(len(parts)) if names[i:i + len(want)] == want]


def _is_in(path: str, folder: str) -> bool:
    return PureWindowsPath(folder) in (PureWindowsPath(path), *PureWindowsPath(path).parents)


def _under(folder: str, tail: tuple) -> str:
    return folder.rstrip("\\/") + "\\" + "\\".join(tail) if tail else folder


def _repathed(old: str, system_name: str, new_folder: str) -> Optional[str]:
    """*old* as it is now that *new_folder* is the system's game folder.

    None when that can't be told: no folder in *old* is named like the system,
    several are and none of them fits, or this game is still where it was.
    """
    if _is_in(old, new_folder):
        return old
    tails = _tails_after_system(old, system_name)
    there = [tail for tail in tails if os.path.exists(Path(new_folder, *tail))]
    if not there and (len(tails) != 1 or _is_absolute_path(old) and os.path.exists(old)):
        return None
    return _under(new_folder, (there or tails)[0])


def repath_rom_path(rom_path: str, system_name: str, new_folder: str, rl_base: Path) -> Optional[str]:
    """*rom_path* with the system's old game folder replaced by *new_folder*.

    The folder of a wheel's PCLauncher INIs stays, as RocketLauncher finds
    these games through the INIs, and so does every other ROM folder. None when
    there are several and it can't be told which one moved.
    """
    elements = [element.strip() for element in rom_path.split("|")]
    others = [element for element in elements if not names_pclauncher_folder(element, system_name)]
    moved = {}
    for element in others:
        if _is_in(element, new_folder):
            moved[element] = element
            continue
        for tail in _tails_after_system(element, system_name):
            if tail and Path(new_folder, *tail).is_dir():
                moved[element] = _under(new_folder, tail)
                break
    if len(others) == 1:
        moved.setdefault(others[0], new_folder)
    elif others and not moved:
        gone = [element for element in others if _tails_after_system(element, system_name)
                and not _rom_path_element_is_dir(element, rl_base)]
        if len(gone) != 1:
            return None
        moved[gone[0]] = new_folder
    return "|".join(dict.fromkeys(moved.get(element, element) for element in elements))


def repath_pclauncher_system_ini(
    system_ini: Path,
    system_name: str,
    new_rom_path: str,
    apply: bool = False,
) -> tuple:
    """Move the game paths of a PCLauncher INI to *new_rom_path*.

    When a system's game folder moves to a new drive (e.g. from
    ``D:\\Arcade\\Games\\Taito Type X`` to ``J:\\Games\\Taito Type X``),
    this rewrites every ``[GameName]`` section's ``Application=`` and
    ``WorkingFolder=`` so the path is rooted under *new_rom_path*. PCLauncher
    starts the program from ``WorkingFolder``, so one left on the old drive
    would stop the game. *system_ini* is the system's INI or that of one game.

    The game-relative suffix (e.g. ``Arcana Heart 3\\CleanLaunch.ahk``) is
    what follows the folder named ``<system_name>`` in the current path.

    Returns a 2-tuple ``(changes, skipped)`` where:
      - *changes*: list of ``(game_name, old_path, new_path)`` for every entry
        that would change (or changed when *apply* is ``True``).
      - *skipped*: list of ``(game_name, old_path)`` for games whose
        ``Application=`` can't be moved: see :func:`_repathed`.

    Caller is responsible for making a backup of *system_ini* before calling
    with ``apply=True``.
    """
    if not system_ini.exists():
        return [], []

    text, encoding = _read_windows_text_with_encoding(system_ini)
    lines = text.splitlines(keepends=True)
    found: dict = {}        # line number: (game, old path, new path)
    skipped: dict = {}
    game = ""
    for number, line in enumerate(lines):
        name = _ini_section_name(line)
        if name is not None:
            game = name
            continue
        setting = _INI_KEY_LINE.match(line)
        if not game or not setting or setting.group(2).lower() not in ("application", "workingfolder"):
            continue
        old_path = setting.group(3)
        bare = old_path.strip('"')
        if not bare:
            continue
        new_path = _repathed(bare, system_name, new_rom_path)
        if new_path is None:
            if setting.group(2).lower() == "application":
                skipped[game] = old_path
        elif new_path != bare:
            found[number] = (game, old_path, old_path.replace(bare, new_path))

    # A game that stays keeps its folder too.
    found = {number: change for number, change in found.items() if change[0] not in skipped}
    if apply and found:
        for number, (_game, _old, new_path) in found.items():
            setting = _INI_KEY_LINE.match(lines[number])
            lines[number] = setting.group(1) + new_path + lines[number][setting.end(3):]
        atomic_write_bytes(system_ini, "".join(lines).encode(encoding, errors="surrogateescape"))
    return sorted(found.values(), key=lambda change: change[0]), sorted(skipped.items())


def read_pclauncher_ini_application_path(
    ini_path: Path,
    section_name: Optional[str] = None,
) -> str:
    """Return the Application= value from the ``[<game_name>]`` section of a per-game
    PCLauncher INI, or '' if not found.

    *section_name* overrides the section to search for.  When omitted the
    function falls back to ``ini_path.stem`` — which is correct only when
    the HyperSpin dbName and the INI filename stem are identical.  Pass the
    actual dbName (which may contain colons) so stale-detection works even
    when the filename had those characters stripped.

    INIs written in the old ``[Settings] / ApplicationPath=`` format return
    '' so they are treated as stale and regenerated on the next
    ``--overwrite-pclauncher`` run.
    """
    try:
        game_name = (section_name if section_name else ini_path.stem).lower()
        in_game_section = False
        for line in ini_path.read_text(encoding="utf-8", errors="replace").splitlines():
            stripped = line.strip()
            if stripped.startswith("[") and "]" in stripped:
                section = stripped[1:stripped.index("]")].lower()
                in_game_section = (section == game_name)
            elif in_game_section and stripped.lower().startswith("application="):
                return stripped.split("=", 1)[1].strip()
    except OSError:
        pass
    return ""


def pclauncher_settings_text(executable, parameters: str = "") -> str:
    """Render a ``[Settings]``-format PCLauncher INI that launches *executable*.

    Unlike ``[exe info]``, this format does not require ``fadetitle`` or a
    monitored process — PCLauncher launches the exe and returns immediately.

    Used for synthetic-wheel per-game INIs that invoke ``RocketLauncher.exe
    -p HyperSpin``: RL handles the HyperSpin fade/unfade itself via the
    ``-p HyperSpin`` flag, so PCLauncher does not need to monitor any window.
    """
    exe = Path(executable)
    return (
        "[Settings]\n"
        f"ApplicationPath={exe}\n"
        f"ApplicationParameters={parameters}\n"
        f"StartIn={exe.parent}\n"
    )


def _read_rl_ini(path: Path) -> dict[str, dict[str, str]]:
    """Parse a RocketLauncher INI the way RocketLauncher reads it.

    Returns ``{section: {key: value}}`` with section and key names lower-cased:
    RL goes through the Windows profile API, so ``[ROMS]`` == ``[Roms]`` and
    ``Rom_Path`` == ``rom_path``; a repeated section adds to the first one and
    the first occurrence of a key wins.  A section name runs to the last
    ``]`` on its line, so ``[Name [!]]`` and ``[ROMS] ; note`` both read as
    expected.  Unlike ``configparser`` this tolerates a BOM, UTF-16 and ANSI
    files (see :func:`_read_windows_text`), duplicate keys and sections, and
    the ``<!--Paste ... Output Below Here-->`` lines RL tools leave in
    ``Games.ini`` and module INIs.  A missing or unreadable file reads as ``{}``.
    """
    out: dict[str, dict[str, str]] = {}
    try:
        text = _read_windows_text(path)
    except OSError:
        return out
    cur: Optional[dict[str, str]] = None
    for line in text.splitlines():
        s = line.strip()
        if s.startswith("[") and "]" in s:
            cur = out.setdefault(s[1:s.rindex("]")].strip().lower(), {})
        elif cur is not None and "=" in s and not s.startswith((";", "#", "<")):
            key, value = s.split("=", 1)
            cur.setdefault(key.strip().lower(), value.strip())
    return out


def _rl_ini_value(path: Path, section: str, key: str) -> str:
    """One value from a RocketLauncher INI, read the way RocketLauncher reads it
    (:func:`_read_rl_ini`): section and key names match case-insensitively
    (``[Roms]`` is ``[ROMS]``) and the first occurrence of a key wins.
    configparser gets both wrong, and raises on the duplicate keys
    RocketLauncher tolerates.  A missing or unreadable file, section or key
    reads as ``""``.
    """
    return _read_rl_ini(path).get(section.lower(), {}).get(key.lower(), "")


def _cached_rl_ini(path: Path, cache: Optional[dict] = None) -> dict[str, dict[str, str]]:
    if cache is None:
        return _read_rl_ini(path)
    if path not in cache:
        cache[path] = _read_rl_ini(path)
    return cache[path]


def _read_system_default_emulator(source_system: str, rocketlauncher_dir: Path,
                                  ini_cache: Optional[dict] = None) -> str:
    """Return the Default_Emulator name configured for *source_system* in RL's settings.

    Checks folder layout (``Settings/<system>/Emulators.ini`` → ``[ROMS]``) first,
    then flat layout (``Settings/<system>.ini`` → ``[Settings]``).
    Returns an empty string if neither file exists or the key is not set.
    """

    settings_dir = rocketlauncher_dir / "Settings"

    # Folder layout: Settings/<system>/Emulators.ini → [ROMS] Default_Emulator
    val = _cached_rl_ini(settings_dir / source_system / "Emulators.ini", ini_cache).get("roms", {}).get("default_emulator", "")
    if val:
        return val

    # Flat layout: Settings/<system>.ini → [Settings] Default_Emulator
    val = _cached_rl_ini(settings_dir / f"{source_system}.ini", ini_cache).get("settings", {}).get("default_emulator", "")
    if val:
        return val

    return ""


def _read_emulator_exe(emulator_name: str, rocketlauncher_dir: Path,
                       ini_cache: Optional[dict] = None, system: str = "") -> str:
    """Return the bare exe filename for *emulator_name*, from the settings of the
    wheel *system* or ``Global Emulators.ini`` (:func:`_read_emulator_emu_path`).

    Tries ``Emu_Path`` and ``Emulator_Application_Path`` keys (cabinet installations
    vary).  Falls back to the ``EMULATOR_EXECUTABLES`` dict when neither file has
    an entry for the emulator.

    Returns an empty string if the emulator is completely unknown.
    """

    from pathlib import PureWindowsPath

    path_str = _read_emulator_emu_path(emulator_name, rocketlauncher_dir, ini_cache, system)
    if path_str:
        return PureWindowsPath(path_str).name
    return EMULATOR_EXECUTABLES.get(emulator_name, "")


def _read_emulator_emu_path(emulator_name: str, rocketlauncher_dir: Path,
                            ini_cache: Optional[dict] = None, system: str = "") -> str:
    """Return the raw ``Emu_Path`` string for *emulator_name*.

    As RocketLauncher does, it comes from the first file with an
    ``[<emulator>]`` section: the settings of the wheel *system*
    (``Settings/<system>/Emulators.ini``, else ``Settings/<system>.ini``), then
    ``Global Emulators.ini``.

    Unlike :func:`_read_emulator_exe` (which returns only the bare filename), this
    returns the full path exactly as recorded — absolute (``D:\\Emulators\\...``) or
    relative (``..\\Emulators\\...``, resolved by RocketLauncher against its own
    directory).  Callers that want to verify the emulator binary exists on disk use
    this; returns an empty string if the emulator has no path entry.
    """
    settings = rocketlauncher_dir / "Settings"
    inis = [settings / system / "Emulators.ini", settings / f"{system}.ini"] if system else []
    section: dict[str, str] = {}
    for ini in (*inis, settings / "Global Emulators.ini"):
        section = _cached_rl_ini(ini, ini_cache).get(emulator_name.lower(), {})
        if section:
            break
    for key in ("emu_path", "emulator_application_path", "emulator_path"):
        path_str = section.get(key, "")
        if path_str:
            return path_str
    return ""


def _read_pclauncher_game_exe(
    source_system: str, source_rom: str, rocketlauncher_dir: Path
) -> str:
    """Return the bare exe name from a per-game PCLauncher INI.

    For source systems that are themselves PCLauncher-based (e.g. "PC Games"),
    the game's actual executable is recorded in
    ``Modules/PCLauncher/<source_system>/<source_rom>.ini`` under
    ``ApplicationPath=``.

    Only returns a value when ``ApplicationPath`` ends in ``.exe`` — shortcuts
    (``.lnk``), batch files (``.bat``), and URL launchers (``.url``) are not
    process names and cannot be used as ``AppWaitExe``.

    Returns an empty string if the INI is absent, unreadable, or the path is
    not a plain executable.
    """
    from pathlib import PureWindowsPath

    game_ini = (
        rocketlauncher_dir / "Modules" / "PCLauncher" / source_system / f"{source_rom}.ini"
    )
    if not game_ini.exists():
        return ""
    try:
        cp = configparser.RawConfigParser()
        cp.read_string(game_ini.read_text(encoding="utf-8", errors="replace"))
        for section in cp.sections():
            for key in ("ApplicationPath", "applicationpath", "Application", "application"):
                if cp.has_option(section, key):
                    path_str = cp.get(section, key).strip()
                    if path_str:
                        name = PureWindowsPath(path_str).name
                        if name.lower().endswith(".exe"):
                            return name
    except Exception:
        pass
    return ""


def _get_app_wait_exe(
    source_system: str, rocketlauncher_dir: Path, source_rom: str = "",
    ini_cache: Optional[dict] = None,
) -> str:
    """Return the ``AppWaitExe=`` value for a PCLauncher entry targeting *source_system*.

    PCLauncher.ahk monitors the launched process via one of two mechanisms:

    1. **Window wait** (default): waits for a window owned by the Application's PID.
       RL#2 in standalone mode (no ``-p HyperSpin``) never creates a visible window,
       so this times out after ~30 s with "error waiting for window ahk_pid XXXX".

    2. **AppWaitExe** (explicit): tells PCLauncher to monitor a named exe instead of
       waiting for a window.  When set, PCLauncher polls for that process to exit,
       which works regardless of whether a window is present.

    For non-PCLauncher source systems (e.g. MAME, RetroArch) the emulator exe
    is resolved via RL's settings files and the ``EMULATOR_EXECUTABLES`` table.

    For PCLauncher-based source systems (e.g. "PC Games"), the actual game exe
    is read from ``Modules/PCLauncher/<source_system>/<source_rom>.ini``.  Only
    ``.exe`` paths are usable — shortcuts (``.lnk``), batch files (``.bat``),
    and URL launchers (``.url``) are not process names, so those entries omit
    ``AppWaitExe`` and fall back to PCLauncher's standard process-exit detection.

    *source_rom* is only needed (and used) when *source_system* resolves to
    PCLauncher; pass it whenever the ROM name is known.
    """
    emulator = _read_system_default_emulator(source_system, rocketlauncher_dir, ini_cache)
    if not emulator:
        emulator = guess_emulator(source_system)

    if emulator == "PCLauncher":
        return _read_pclauncher_game_exe(source_system, source_rom, rocketlauncher_dir)

    return _read_emulator_exe(emulator, rocketlauncher_dir, ini_cache, source_system)


def _get_fade_title(
    source_system: str,
    rocketlauncher_dir: Path,
    extra: "dict[str, str] | None" = None,
    ini_cache: Optional[dict] = None,
) -> str:
    """Return the ``FadeTitle=`` window-title fragment for *source_system*'s emulator.

    Looks up the system's configured emulator name (from RL settings) first in
    *extra* (user-supplied overrides from :attr:`~spindoctor.config.Config.emulator_window_titles`),
    then falls back to the built-in :data:`EMULATOR_WINDOW_TITLES` table.
    Returns an empty string when the emulator is unknown or PCLauncher-based.

    *extra* values take precedence so users can override a built-in entry or
    add support for any emulator not yet in the built-in table — without
    editing source code.

    See the :data:`EMULATOR_WINDOW_TITLES` docstring for why ``FadeTitle``
    is necessary alongside ``AppWaitExe`` to avoid the 30-second
    "waiting for window ahk_pid" error from PCLauncher.ahk.
    """
    emulator = _read_system_default_emulator(source_system, rocketlauncher_dir, ini_cache)
    if not emulator or emulator == "PCLauncher":
        return ""
    merged: dict[str, str] = {**EMULATOR_WINDOW_TITLES, **(extra or {})}
    # Fall back to the emulator name itself: AHK WinWait uses case-insensitive
    # partial matching, so "Supermodel" matches "Supermodel 3.1 UI", etc.
    # This makes FadeTitle work for any emulator automatically — EMULATOR_WINDOW_TITLES
    # only needs entries where the name genuinely doesn't appear in the window title.
    return merged.get(emulator, emulator)


def ensure_rl_game_exe(rocketlauncher_dir: Path) -> Path:
    """Ensure ``RocketLauncherGame.exe`` exists as a copy of ``RocketLauncher.exe``.

    **Why a renamed copy?**  ``RocketLauncher.exe`` is a compiled AutoHotkey
    script that uses ``#SingleInstance`` to prevent two instances of the *same*
    executable from running simultaneously.  AHK's single-instance mutex is
    keyed to the executable's full path, so a copy under a different filename
    has a unique identity and is not affected by the restriction.

    When a game is launched from a synthetic wheel (Favorites, Recently Played,
    Most Played), the launch chain is:

        HyperSpin → RL#1 (``RocketLauncher.exe``, loads PCLauncher module)
                  → ``PCLauncher.exe``
                  → RL#2 (``RocketLauncher.exe``, should launch the emulator)

    RL#2 detects RL#1 already running under the same executable path and
    exits immediately due to ``#SingleInstance`` — before opening the log
    file, before loading the emulator module, before launching anything.
    PCLauncher's ``AppWaitExe`` timer runs out waiting for an emulator process
    that will never appear.

    Using ``RocketLauncherGame.exe`` as RL#2 bypasses the conflict entirely:
    both instances run freely, RL#2 loads the emulator module normally, and
    the emulator appears within seconds.

    Returns the path to ``RocketLauncherGame.exe``.  If ``RocketLauncher.exe``
    is missing or the copy cannot be written (permissions, network share issue),
    falls back to returning ``RocketLauncher.exe`` so callers are not broken.
    """
    import shutil

    src = rocketlauncher_dir / "RocketLauncher.exe"
    dst = rocketlauncher_dir / "RocketLauncherGame.exe"
    if not src.exists():
        return src  # nothing to copy; caller falls back gracefully
    try:
        src_stat = src.stat()
        # Recreate the copy if it is absent or has a different size (which
        # indicates a RL update replaced the original since the last refresh).
        if not dst.exists() or dst.stat().st_size != src_stat.st_size:
            shutil.copy2(src, dst)
    except OSError:
        return src  # copy failed; fall back to the original
    return dst


def write_pclauncher_system_ini(
    system_name: str,
    entries: list,
    rocketlauncher_dir: Path,
    rl_exe: Optional[Path] = None,
    extra_window_titles: "dict[str, str] | None" = None,
) -> Path:
    """Write the system-level PCLauncher INI that PCLauncher.ahk reads.

    PCLauncher.ahk locates game configuration by reading
    ``Modules/PCLauncher/<SystemName>.ini`` and looking up ``[<game_name>]``
    sections within it.  Per-game placeholder files in the same-named
    subdirectory are used only by RocketLauncher for ROM discovery and are
    not read by PCLauncher.ahk.

    *entries* is a list of ``(target_name, source_system, source_rom)`` tuples.
    Each entry produces::

        [<target_name>]
        Application=<RocketLauncherGame.exe>
        Parameters=-s "<source_system>" -r "<source_rom>"
        WorkingFolder=<rocketlauncher_dir>
        AppWaitExe=<emulator.exe>   ← present when source emulator can be resolved

    *rl_exe* — path to the RocketLauncher executable to use as ``Application=``.
    Callers should pass the result of :func:`ensure_rl_game_exe` so that RL#2
    runs under a different filename and bypasses AHK's ``#SingleInstance``
    mutex.  Defaults to ``rocketlauncher_dir/RocketLauncher.exe`` when omitted.

    **Why no ``-p HyperSpin``:** RL#1 (launched by HyperSpin for the
    Favorites/Recently Played/Most Played wheel) already owns the HyperSpin IPC
    pipe.  Without ``-p HyperSpin``, RL#2 runs in standalone mode: it launches
    the emulator, waits for it to exit, then returns.  PCLauncher (inside RL#1)
    detects RL#2's exit and returns control to RL#1, which handles the
    fade-back to HyperSpin normally.

    **Why ``AppWaitExe`` + ``FadeTitle``:**
    RL#2 in standalone mode never creates a visible window under its own PID.
    Without ``FadeTitle``, PCLauncher.ahk (source lines 214-224) waits for a
    window owned by the AppWaitExe PID — but many DirectX emulators run in
    exclusive fullscreen or create their game window in a child process, so the
    PID-based wait always fails after ~30 s ("error waiting for window
    ahk_pid XXXX") even though the game is running.

    Setting ``FadeTitle`` bypasses that PID-based search: PCLauncher finds the
    window by *title* instead (which works regardless of child-process
    hierarchy).  ``AppWaitExe.WaitClose()`` then handles exit detection cleanly.
    ``FadeTitleTimeout`` caps the start-up wait so PCLauncher doesn't hang
    forever if the emulator crashes before showing a window.

    Returns the path of the written file.
    """
    rl_exe = rl_exe or (rocketlauncher_dir / "RocketLauncher.exe")
    system_ini = rocketlauncher_dir / "Modules" / "PCLauncher" / f"{system_name}.ini"
    lines: list[str] = []
    ini_cache: dict = {}
    for target_name, source_system, source_rom in entries:
        app_wait_exe = _get_app_wait_exe(source_system, rocketlauncher_dir, source_rom, ini_cache)
        fade_title = _get_fade_title(source_system, rocketlauncher_dir, extra_window_titles, ini_cache)
        lines.append(f"[{target_name}]")
        lines.append(f"Application={rl_exe}")
        lines.append(f'Parameters=-s "{source_system}" -r "{source_rom}"')
        lines.append(f"WorkingFolder={rocketlauncher_dir}")
        if app_wait_exe:
            lines.append(f"AppWaitExe={app_wait_exe}")
        if fade_title:
            lines.append(f"FadeTitle={fade_title}")
            lines.append(f"FadeTitleTimeout={_FADE_TITLE_TIMEOUT}")
        lines.append("")
    system_ini.parent.mkdir(parents=True, exist_ok=True)
    system_ini.write_text("\n".join(lines), encoding="utf-8")
    return system_ini


def generate_pclauncher_inis(
    system_name: str,
    title_to_path: dict,
    config: Config,
    output_base: Optional[Path] = None,
    overwrite: bool = False,
    title_to_section: Optional[dict] = None,
    keep_dir: Optional[Path] = None,
    backup: Optional[Callable[[Path], object]] = None,
    problems: Optional[list[str]] = None,
) -> tuple[Path, list[Path], list[Path]]:
    """Write per-game PCLauncher INIs for *system_name*.

    Each INI lives at
    ``<RL>/Modules/PCLauncher/<system>/<stem>.ini`` and tells the
    PCLauncher AHK module which executable to actually launch when
    HyperSpin asks RocketLauncher to run the game.

    *title_to_section* maps a folder-derived title (which may have had
    Windows-invalid characters stripped) to the exact HyperSpin dbName that
    PCLauncher.ahk uses when looking up the ``[<section>]`` header.  When a
    mapping is provided the INI **filename** uses the Windows-safe stem while
    the **section header** uses the original dbName (e.g. filename
    ``Submachine Legacy.ini`` but section ``[Submachine: Legacy]``).  This
    ensures PCLauncher finds the correct section when the game name contains
    colons or other characters that are invalid in Windows filenames.

    Returns ``(module_dir, written_paths, skipped_paths)``.  Existing INIs
    are left alone unless *overwrite* is set so user edits survive a
    re-run of ``add-pc-system``.  *overwrite* sets only the program and its
    folder in them, after *backup* was called with the path; one that is
    right already counts as skipped.  When the INIs are staged (*output_base*),
    *keep_dir* is the live ``Modules/PCLauncher/<system>`` folder: an INI
    already there counts as existing too, so no fresh copy of it is staged
    to be copied over it later.

    An INI that can't be written adds a line to *problems* and the rest are
    written; without *problems* the error is raised.
    """
    rl_base = output_base or (
        Path(config.rocketlauncher_dir) if config.rocketlauncher_dir else None
    )
    if not rl_base:
        raise ValueError(
            "rocketlauncher_dir not configured. "
            "Run: spindoctor config set rocketlauncher_dir <path>  "
            "or pass --output-dir."
        )

    module_dir = rl_base / "Modules" / "PCLauncher" / system_name
    module_dir.mkdir(parents=True, exist_ok=True)

    _sec = title_to_section or {}
    written: list[Path] = []
    skipped: list[Path] = []
    for title, exe_path in sorted(title_to_path.items()):
        stem = _win_safe_stem(title)
        ini_path = module_dir / f"{stem}.ini"
        section = _sec.get(title, title)
        live_ini = keep_dir / ini_path.name if keep_dir is not None else None
        there = next((p for p in (ini_path, live_ini) if p is not None and p.exists()), None)
        if there is not None and not overwrite:
            skipped.append(there)
            continue
        try:
            # If the "rom" RL found is not an exe (e.g. webcache.zip from a GOG
            # install), resolve the real game executable from the same folder.
            resolved = _resolve_pclauncher_exe(exe_path, title)
            if there is None:
                ini_path.write_text(_pclauncher_ini_text(section, resolved), encoding="utf-8")
            elif _starts_without_program(there, section):
                skipped.append(there)
                continue
            else:
                if there != ini_path:
                    shutil.copyfile(there, ini_path)
                if not rewrite_pclauncher_application(
                        ini_path, section, resolved, backup if there == ini_path else None):
                    skipped.append(ini_path)
                    continue
        except OSError as exc:
            if problems is None:
                raise
            problems.append(f"{ini_path}: {exc.strerror or exc}")
            continue
        written.append(ini_path)
    return module_dir, written, skipped


# ─── Toolkit module-INI helper ────────────────────────────────────────────────

# The tool entries install-tools writes are listed in toolkit_helpers, which
# needs nothing from cli.py.

def strip_toolkit_sections(text: str, names) -> "tuple[str, list[str]]":
    """*text* without its ``[<name>]`` sections for *names*, and the names found.

    Section names match the way RocketLauncher reads them: ignoring case and
    the spaces around them, running to the last ``]`` on the line.  Every
    other line comes back exactly as it was, newlines included.
    """
    wanted = {n.lower() for n in names}
    kept: list[str] = []
    found: list[str] = []
    dropping = False
    for line in text.splitlines(keepends=True):
        stripped = line.strip()
        if stripped.startswith("[") and "]" in stripped:
            section = stripped[1:stripped.rindex("]")].strip()
            dropping = section.lower() in wanted
            if dropping:
                found.append(section)
        if not dropping:
            kept.append(line)
    return "".join(kept), found


def write_toolkit_module_ini(
    system_name: str,
    tool_entries: "list[tuple[str, Path]]",
    rocketlauncher_dir: Path,
) -> Path:
    """Write or update the PCLauncher module INI for a Toolkit-style wheel.

    PCLauncher.ahk reads ``Modules/PCLauncher/<system>.ini`` and looks up
    ``[<game_name>]`` sections to find ``Application=``, ``FadeTitle=``, etc.
    Without an entry here PCLauncher errors: "You have not set up <game> in
    RocketLauncherUI yet, so PCLauncher does not know what exe, FadeTitle,
    and/or SteamID to watch for."

    *tool_entries* is a list of ``(tool_name, bat_path)`` pairs.  Each bat
    is launched directly — no recursive RocketLauncher call — so no
    ``FadeTitle`` or ``AppWaitExe`` is needed; PCLauncher will track the
    ``cmd.exe`` PID of the running batch.

    Only the sections for *tool_entries* (and the old names they replace, if
    those are SpinDoctor's) are replaced; they go at the end.  Everything else, including helpers an
    earlier run installed and this one didn't pick, stays byte for byte,
    in the file's own encoding and newlines.
    """
    from .toolkit_status import not_own

    module_ini = rocketlauncher_dir / "Modules" / "PCLauncher" / f"{system_name}.ini"
    base = read_editable_text(module_ini) if module_ini.exists() else ""
    newline = "\n" if base and "\r\n" not in base else "\r\n"
    names = [name for name, _bat in tool_entries]
    old_names = _toolkit_replaced_by(names)
    others = not_own(old_names, {bat.parent for _name, bat in tool_entries}, module_ini)
    replaced = names + [name for name in old_names if name not in others]
    base, _found = strip_toolkit_sections(base, replaced)
    if base and not base.endswith("\n"):
        base += newline
    sections = "".join(
        f"[{tool_name}]{newline}"
        f"Application={bat_path}{newline}"
        f"WorkingFolder={bat_path.parent}{newline}"
        f"{newline}"
        for tool_name, bat_path in tool_entries
    )
    write_windows_text(module_ini, base + sections)
    return module_ini


# ─── ROM extension helpers ────────────────────────────────────────────────────

def read_rl_rom_extensions(
    system_name: str,
    rocketlauncher_dir: Optional[Path],
) -> Optional[set[str]]:
    """Return the configured ``Rom_Extension`` set for *system_name* from RL settings.

    Resolution order:
    1. Read the default emulator for the system from ``Settings/<system>/Emulators.ini``
       (folder layout) or ``Settings/<system>.ini`` (flat layout).
    2. Look up that emulator's ``Rom_Extension`` value in ``Global Emulators.ini``.
    3. Fall back to :data:`EMULATOR_EXTENSIONS` keyed by the guessed emulator name.

    Returns ``None`` when *rocketlauncher_dir* is not provided, the files cannot be
    read, or no extension list can be resolved.
    """
    if not rocketlauncher_dir:
        return None


    emulator = _read_system_default_emulator(system_name, rocketlauncher_dir)
    if not emulator:
        emulator = guess_emulator(system_name)

    global_ini = rocketlauncher_dir / "Settings" / "Global Emulators.ini"
    if emulator:
        ext_str = _rl_ini_value(global_ini, emulator, "Rom_Extension")
        if ext_str:
            return {e.lower() for e in ext_str.split("|") if e.strip()}

    if emulator and emulator in EMULATOR_EXTENSIONS:
        return {e.lower() for e in EMULATOR_EXTENSIONS[emulator].split("|") if e.strip()}

    return None


