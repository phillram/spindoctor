"""RetroArch as RocketLauncher's RetroArch module starts it.

The module (``RetroArch.ahk`` 2.x) gives each game a core: ``LibRetro_Core``
under the game's section, then the system's, in the module's INI files
(:meth:`spindoctor.rl_rom_paths._RomLookup.module_setting`), else the
module's own default for the system, from the table at its top.  It loads
``cores\\<core>.dll`` from the folder ``Emu_Path`` names and stops the game
when that file isn't there.  It then starts RetroArch with ``-c`` and the
first of ``<ConfigFolder>\\<System>.cfg``, ``<ConfigFolder>\\<core>.cfg``
and ``retroarch.cfg`` beside the program that exists.

A config loaded with ``-c`` replaces RetroArch's own, and every setting it
has no line for takes RetroArch's factory value.  A config written by an
older RetroArch has no lines for the hotkeys added since, and several of
their factory keys are letters a keyboard encoder sends: on a real cabinet
the panel's buttons then slowed the game down and started netplay.  Which
hotkeys a RetroArch has is read from its program, which holds each hotkey's
setting name as a string of its own.

Used by ``doctor``'s "RetroArch cores and hotkeys" check
(:func:`spindoctor.health.check_retroarch_cores_hotkeys`).  Read only.
"""
from __future__ import annotations

import difflib
import mmap
import re
from pathlib import Path
from typing import Optional

from ._text import read_windows_text
from .boot_intros import _read_ra_cfg

# The module's system table, an AutoHotkey continuation section:
#   mTypeVar:="
#   ( LTrim
#   <System>|<ID>|<default core>[|<MAME system>]
#   )"
_TABLE_BLOCK = re.compile(r'mTypeVar\s*:=\s*"\s*\([^\r\n]*\r?\n(.*?)^[ \t]*\)\s*"', re.I | re.M | re.S)

# RetroArch's hotkeys that have a factory key: (setting name after "input_",
# the key as RetroArch writes it, what the hotkey does).  The keys are those
# RetroArch 1.22 writes into a config of its own.  The last three are the
# names older versions use instead (2015-2018 builds: slowmotion became
# hold_slowmotion, netplay_flip_players netplay_game_watch).  Quit
# (input_exit_emulator, Escape) is left out: an Exit button is meant to quit.
FACTORY_HOTKEYS: tuple[tuple[str, str, str], ...] = (
    ("hold_slowmotion", "e", "slow motion (hold)"),
    ("netplay_game_watch", "i", "netplay play/watch"),
    ("rewind", "r", "rewind"),
    ("reset", "h", "reset"),
    ("hold_fast_forward", "l", "fast forward (hold)"),
    ("toggle_fast_forward", "space", "fast forward"),
    ("pause_toggle", "p", "pause"),
    ("frame_advance", "k", "frame advance"),
    ("toggle_fullscreen", "f", "full screen"),
    ("shader_next", "m", "next shader"),
    ("shader_prev", "n", "previous shader"),
    ("shader_toggle", "comma", "shaders on/off"),
    ("cheat_index_plus", "y", "next cheat"),
    ("cheat_index_minus", "t", "previous cheat"),
    ("cheat_toggle", "u", "cheat on/off"),
    ("netplay_player_chat", "tilde", "netplay chat"),
    ("menu_toggle", "f1", "menu"),
    ("save_state", "f2", "save state"),
    ("fps_toggle", "f3", "frame rate on screen"),
    ("load_state", "f4", "load state"),
    ("desktop_menu_toggle", "f5", "desktop menu"),
    ("state_slot_decrease", "f6", "previous state slot"),
    ("state_slot_increase", "f7", "next state slot"),
    ("screenshot", "f8", "screenshot"),
    ("audio_mute", "f9", "mute"),
    ("grab_mouse_toggle", "f11", "grab mouse"),
    ("game_focus_toggle", "scroll_lock", "game focus"),
    ("volume_up", "add", "volume up"),
    ("volume_down", "subtract", "volume down"),
    ("slowmotion", "e", "slow motion"),
    ("netplay_flip_players", "i", "netplay player swap"),
    ("movie_record_toggle", "o", "movie recording"),
)

# A player's RetroPad controls, as in input_player<N>_<control> (keyboard lines).
_PAD_CONTROLS = (
    "b", "y", "select", "start", "up", "down", "left", "right", "a", "x", "l", "r", "l2", "r2", "l3", "r3",
    "l_x_plus", "l_x_minus", "l_y_plus", "l_y_minus", "r_x_plus", "r_x_minus", "r_y_plus", "r_y_minus",
    "turbo", "gun_trigger", "gun_offscreen_shot", "gun_aux_a", "gun_aux_b", "gun_aux_c", "gun_start",
    "gun_select", "gun_dpad_up", "gun_dpad_down", "gun_dpad_left", "gun_dpad_right",
)
_PLAYER_LINE = re.compile(r"input_player(\d+)_(%s)" % "|".join(_PAD_CONTROLS))


def module_systems(module: Path) -> Optional[dict[str, tuple[str, str, str]]]:
    """``{system lower-cased: (system as the table writes it, ID, default core)}``
    from a RetroArch module's system table, read field by field as the module
    does (a copy of the module may put anything in the ID and core fields).
    Systems with no default core are left out: the module stops them before
    it reads ``LibRetro_Core``.  None when *module* can't be read, or isn't a
    module that reads ``LibRetro_Core`` and loads cores from ``cores\\``
    beside ``Emu_Path`` (it is then left alone)."""
    try:
        text = read_windows_text(module)
    except OSError:
        return None
    low = text.lower()
    block = _TABLE_BLOCK.search(text)
    if '"libretro_core"' not in low or "\\cores\\" not in low or block is None:
        return None
    systems: dict[str, tuple[str, str, str]] = {}
    for line in block.group(1).splitlines():
        fields = [f.strip() for f in line.split("|")] + ["", ""]
        if fields[0] and fields[2]:
            # AutoHotkey object keys ignore case, and a later line replaces an earlier one.
            systems[fields[0].lower()] = (fields[0], fields[1], fields[2])
    return systems or None


def closest_core(core: str, installed: list[str], preferred: list[tuple[str, str]]) -> tuple[str, str]:
    """``(installed core, why)`` closest to the missing *core*, or ``("", "")``.

    *installed* are the core names in the cores folder (no ``.dll``);
    *preferred* are ``(core, why)`` to offer first when installed (the core
    the rest of the wheel gets, the module's default).  Otherwise a core of
    the same family (one name starts with the other, ``_`` aside: bsnes for
    bsnes_mercury_balanced) or a close spelling."""
    have = {c.lower(): c for c in installed}
    for name, why in preferred:
        if name and name.lower() in have and name.lower() != core.lower():
            return have[name.lower()], why

    def stem(name: str) -> str:
        low = name.lower()
        return (low[:-len("_libretro")] if low.endswith("_libretro") else low).replace("_", "")

    # Names this short (gw, vba) start too many others to make a family.
    want = stem(core)
    family = [c for c in installed if c.lower() != core.lower() and min(len(stem(c)), len(want)) >= 4
              and (stem(c).startswith(want) or want.startswith(stem(c)))]
    if family:
        return min(family, key=lambda c: (abs(len(stem(c)) - len(want)), c.lower())), "same core family"
    near = difflib.get_close_matches(want, [stem(c) for c in installed], n=1, cutoff=0.75)
    if near:
        return next(c for c in installed if stem(c) == near[0]), "closest name"
    return "", ""


def known_hotkeys(program: Path) -> Optional[frozenset[str]]:
    """The :data:`FACTORY_HOTKEYS` names the RetroArch *program* has.

    RetroArch holds each hotkey's setting name (without ``input_``) as a
    string of its own, so a name is there as ``\\0<name>\\0``; a renamed or
    newer hotkey isn't.  None when the program can't be read or holds none of
    the names (then which hotkeys it has can't be told)."""
    try:
        with open(program, "rb") as fh, mmap.mmap(fh.fileno(), 0, access=mmap.ACCESS_READ) as data:
            found = frozenset(name for name, _key, _what in FACTORY_HOTKEYS
                              if data.find(b"\0" + name.encode("ascii") + b"\0") >= 0)
    except (OSError, ValueError):  # ValueError: an empty file can't be mapped
        return None
    return found or None


def read_cfg(path: Path) -> dict[str, str]:
    """A RetroArch config's ``key = "value"`` lines (the first of a key wins);
    {} when it can't be read."""
    try:
        return _read_ra_cfg(path)
    except ValueError:  # undecodable text
        return {}


def hotkey_enable(cfg: dict[str, str]) -> str:
    """The ``input_enable_hotkey*`` line that makes every hotkey wait for a
    held key or button, or "" when there is none (RetroArch's factory
    setting: hotkeys work on their own)."""
    for suffix in ("", "_btn", "_axis", "_mbtn"):
        value = cfg.get(f"input_enable_hotkey{suffix}", "").strip()
        if value and value.lower() != "nul":
            return f'input_enable_hotkey{suffix} = "{value}"'
    return ""


def player_keys(cfg: dict[str, str]) -> dict[str, str]:
    """``{key: "player <N> <control>"}`` for the keyboard keys *cfg* gives a
    player's controls (the first control of a key wins)."""
    out: dict[str, str] = {}
    for name, value in cfg.items():
        m = _PLAYER_LINE.fullmatch(name)
        key = value.strip().lower()
        if m and key and key != "nul":
            out.setdefault(key, f"player {m.group(1)} {m.group(2).replace('_', ' ')}")
    return out


def unset_hotkeys(cfg: dict[str, str], known: frozenset[str]) -> list[tuple[str, str, str]]:
    """The :data:`FACTORY_HOTKEYS` entries the running RetroArch has (*known*)
    that *cfg* has no ``input_<name>`` line for: RetroArch gives each its
    factory key."""
    return [hk for hk in FACTORY_HOTKEYS if hk[0] in known and f"input_{hk[0]}" not in cfg]


def key_text(key: str) -> str:
    """A RetroArch key name for display: ``e`` -> ``E``, ``space`` -> ``Space``."""
    return key.upper() if len(key) == 1 else key.replace("_", " ").title()
